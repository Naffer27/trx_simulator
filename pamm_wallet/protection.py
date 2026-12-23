"""Protect open fictitious PAMM positions at the executable side of Massive quotes."""
import logging
from decimal import Decimal, InvalidOperation
from time import time

from django.db import close_old_connections, transaction
from django.db.models import Q

from . import master_market, services
from .models import PositionProtection, TerminalFill
from .stopout import close_position
from .terminal_venue import ADAPTER, INTERNAL_ADAPTER

log = logging.getLogger(__name__)


def price(value):
    if value is None:
        return None
    try:
        result = Decimal(str(value))
        if (result.is_finite() and 0 < result < 10**12
                and result == result.quantize(Decimal(".00000001"))):
            return result
    except InvalidOperation:
        pass
    raise ValueError("Introduce un precio positivo con hasta ocho decimales.")


def levels(payload):
    return price(payload.get("sl")), price(payload.get("tp"))


def triggered(side, mark, sl, tp):
    long = side == "buy"
    if sl is not None and (mark <= sl if long else mark >= sl):
        return "SL"
    if tp is not None and (mark >= tp if long else mark <= tp):
        return "TP"
    return ""


def mark_for(symbol, side, minute):
    bid, ask = master_market.sides(symbol, minute)
    return bid if side == "buy" else ask


def validate(pool, symbol, side, sl, tp, minute):
    if sl is None and tp is None:
        return
    if not master_market.enabled(pool):
        raise ValueError("Esta cuenta no admite SL/TP.")
    hit = triggered(side, mark_for(symbol, side, minute), sl, tp)
    if hit:
        raise ValueError(f"El nivel de {hit} debe quedar al otro lado de la cotización de cierre actual.")


def modify(pool, payload):
    if not master_market.enabled(pool) or type(payload.get("id")) is not int:
        raise ValueError("Selecciona una posición de esta cuenta PAMM.")
    services.require_open(pool, payload["period"])
    fill = TerminalFill.objects.select_related("ticket").filter(
        pk=payload["id"], ticket__pool=pool, rejected=False, closes__isnull=True, exit_fill__isnull=True
    ).first()
    if fill is None:
        raise ValueError("La posición ya no está abierta en esta cuenta.")
    if not {"sl", "tp", "previous_sl", "previous_tp"} <= payload.keys():
        raise ValueError("Actualiza la posición antes de confirmar los niveles.")
    item = PositionProtection.objects.filter(pk=fill.pk).first()
    current = (item.sl, item.tp) if item else (None, None)
    new = levels(payload)
    if new == current:
        return
    if current != (price(payload["previous_sl"]), price(payload["previous_tp"])):
        raise ValueError("Los niveles cambiaron. Actualiza la posición antes de editarla.")
    minute = int(time() // 60)
    mark = mark_for(fill.ticket.symbol, fill.ticket.side, minute)
    if triggered(fill.ticket.side, mark, *current):
        raise ValueError("Ya se alcanzó un nivel de salida. Actualiza la posición.")
    validate(pool, fill.ticket.symbol, fill.ticket.side, *new, minute)
    if item is None:
        item = PositionProtection(fill=fill)
    item.sl, item.tp = new
    item.save()


def armed():
    return PositionProtection.objects.filter(
        Q(sl__isnull=False) | Q(tp__isnull=False), fill__exit_fill__isnull=True,
        fill__ticket__pool__offer__status="open", fill__ticket__pool__retired_at__isnull=True,
        fill__ticket__adapter__in=(ADAPTER, INTERNAL_ADAPTER),
    ).select_related("fill__ticket")


@transaction.atomic
def execute_trigger(pk):
    item = armed().filter(pk=pk).first()
    if item is None:
        return
    fill = item.fill
    pool = services.locked_pool(fill.ticket.pool_id)
    if not master_market.enabled(pool):
        return
    minute = int(time() // 60)
    hit = triggered(fill.ticket.side, mark_for(fill.ticket.symbol, fill.ticket.side, minute), item.sl, item.tp)
    if hit:
        services.require_open(pool, pool.next_period)
        close_position(pool, fill, minute, period=pool.next_period)
        item.trigger = hit
        item.save(update_fields=["trigger"])


@master_market.same_snapshot
def scan():
    services.local_only()
    for item in armed():
        fill = item.fill
        try:
            minute = int(time() // 60)
            mark = mark_for(fill.ticket.symbol, fill.ticket.side, minute)
            if triggered(fill.ticket.side, mark, item.sl, item.tp):
                execute_trigger(item.pk)
        except master_market.MarketUnavailable:
            continue
        except ValueError:
            log.exception("Error al comprobar la salida de la posición PAMM %s", fill.pk)


def worker(stop):
    while not stop.is_set():
        try:
            scan()
        except Exception:
            log.exception("Error al supervisar SL/TP de las PAMM de prueba")
        finally:
            close_old_connections()
        stop.wait(1)
