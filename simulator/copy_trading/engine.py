"""Monetary simulation in isolated COPY tables, with no broker order or wallet writer."""
from datetime import timedelta
from decimal import Decimal as D, ROUND_DOWN, ROUND_HALF_UP
import logging
from django.db import transaction
from django.utils import timezone
from market_data.symbol_specs import get_spec
from ..models import TradingAccount, LotExecutionEvent, Position
from .models import CopySource, CopyBook, CopyLink, CopyLeg, CopyRecord, CopyControl
from ..hedge_prices import valid, MAX_AGE
import json
import redis
from django.conf import settings

log = logging.getLogger(__name__)
from .quotes import SYMBOLS
from . import settlement

ZERO = D(0)


def marks(symbols):
    """Read a single timestamped quote per symbol, never fabricate a price."""
    keys = sorted(set(symbols).intersection(SYMBOLS))
    if not keys or not settings.REDIS_URL:
        return {}
    try:
        with redis.from_url(settings.REDIS_URL, socket_timeout=.4, socket_connect_timeout=.4) as store:
            raw = store.mget(["trx:copy_demo:" + s for s in keys])
    except (redis.RedisError, ValueError, OSError):
        return {}
    quotes = {}
    for symbol, payload in zip(keys, raw):
        if not payload:
            continue
        try:
            q = json.loads(payload)
            if not isinstance(q.get("source"), str) or q["source"].lower() in ("", "sim", "unknown", "none", "rest_resync"):
                continue
            mark = valid(symbol, q["bid"], q["ask"], q["source"], float(q["time"]))
            if mark and mark.bid.is_finite() and mark.ask.is_finite() and 0 < mark.bid <= mark.ask:
                quotes[symbol] = mark
        except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError):
            continue
    return quotes


def cash(n):
    return D(n).quantize(D("0.01"), rounding=ROUND_HALF_UP)


def control():
    return CopyControl.objects.filter(pk=1).first() or CopyControl(pk=1)


def record(action, *, user=0, source=0, book=0, leg=None, detail="", **values):
    if leg:
        source, book = leg.link.source_id, leg.link.book_id
    CopyRecord.objects.create(actor=user, source=source, book=book, leg=leg.pk if leg else 0,
                              action=action, detail=detail, **values)


def demo():
    return TradingAccount.objects.filter(account_type="DEMO", currency="USD")


def leaders(user):
    return demo().filter(user_id=user.pk, status="Activo", netting_mode=False)


def valid_size(symbol, lots, cap):
    if symbol not in SYMBOLS:
        return False
    spec = get_spec(symbol)
    return (lots.is_finite() and D(str(spec.min_lot)) <= lots <= min(cap, D(str(spec.max_lot)))
            and not lots % D(str(spec.lot_step)))


def terms(source, book, config, sizes, version, fee):
    if (not config.enabled or book.halted or source.owner == book.owner
            or source.state != "active" or version != source.version or fee != source.fee
            or not 0 <= fee <= config.fee_cap or not sizes
            or not all(valid_size(s, D(q), config.lot_cap) for s, q in sizes.items())):
        raise ValueError("Revisa lotes, instrumentos, aprobación y comisión antes de confirmar.")
    if not demo().filter(pk=source.account, user_id=source.owner, status="Activo", netting_mode=False).exists():
        raise ValueError("La cuenta de origen ya no está disponible.")
    link, _ = CopyLink.objects.get_or_create(book=book, source=source, defaults={
        "accepted": version, "rate": fee, "since": timezone.now(), "sizes": sizes})
    if link.rate != fee and CopyLeg.objects.filter(link=link, state="open").exists():
        raise ValueError("Cierra las copias anteriores antes de aceptar otra comisión.")
    link.active, link.since, link.sizes = True, timezone.now(), sizes
    link.rate, link.accepted = fee, version
    link.save()
    record("Aceptación", user=book.owner, source=source.pk, book=book.pk,
           detail=f"v{version} · {fee}% · {sizes} · solo nuevas operaciones")
    return link


def quote(snapshot, symbol):
    mark = snapshot.get(symbol)
    if (mark and mark.bid.is_finite() and mark.ask.is_finite() and 0 < mark.bid <= mark.ask
            and 0 <= timezone.now().timestamp() - mark.at <= MAX_AGE):
        return mark


def exit_price(leg, mark):
    return mark.bid if leg.side == "BUY" else mark.ask


def pnl(leg, price, volume):
    sign = 1 if leg.side == "BUY" else -1
    return (price - leg.entry) * sign * volume * leg.contract


def risk(book, legs, prices):
    equity, used, lots = book.balance, ZERO, ZERO
    for leg in legs:
        if leg.state != "open":
            continue
        mark = quote(prices, leg.symbol)
        if not mark:
            return None
        equity += pnl(leg, exit_price(leg, mark), leg.remaining)
        used += leg.remaining * leg.contract * mark.ask / leg.leverage
        lots += leg.remaining
    return equity, used, lots


def floor(book):
    return book.initial * (100 - book.limit) / 100


def fee_due(link):
    return cash(max(ZERO, link.gross - link.peak) * link.rate / 100)


def close(book, leg, qty, price, reason):
    link = leg.link
    if not 0 < qty <= leg.remaining:
        raise ValueError("Cantidad de cierre no válida.")
    result = cash(pnl(leg, price, qty))
    leg.remaining -= qty
    leg.net += result
    link.gross += result
    if not leg.remaining:
        leg.state = "closed"
    leg.reason = reason
    leg.save()
    fee = ZERO
    # Crystallize only after the whole strategy is flat. Peak survives pause and new terms.
    if leg.state == "closed" and not CopyLeg.objects.filter(link=link, state="open").exists():
        fee = fee_due(link)
        link.peak = max(link.peak, link.gross)
        link.fees += fee
    link.save(update_fields=["gross", "peak", "fees"])
    book.balance += result - fee
    record("Cierre" if leg.state == "closed" else "Cierre parcial", leg=leg, detail=reason,
           qty=qty, price=price, result=result, commission=fee)
    if fee:
        settlement.credit(leg, fee)


def hit(leg, px):
    side = 1 if leg.side == "BUY" else -1
    if leg.stop and (px - leg.stop) * side <= 0:
        return "Stop loss"
    if leg.target and (px - leg.target) * side >= 0:
        return "Take profit"
    return ""


def remaining_target(leg, source_qty):
    # Accumulate fractions across partial exits. Never round a close up.
    done = max(ZERO, leg.source_qty - source_qty)
    steps = (leg.lots * done / (leg.source_qty * leg.step)).to_integral_value(rounding=ROUND_DOWN)
    return min(leg.remaining, leg.lots - steps * leg.step)


def reconcile(book, leg, prices, pos, emergency):
    why = ""
    if leg.closing and leg.reason.startswith("Sin precio vigente · "):
        why = leg.reason.split(" · ", 1)[1]
    elif emergency or leg.closing:
        why = "Límite de cuenta" if emergency else "Salida solicitada"
    elif not leg.detached:
        if not pos:
            why = "Cierre del trader"
        elif pos.side != leg.side or pos.symbol != leg.symbol or pos.qty > leg.source_qty:
            why = "Origen modificado o agrupado"
        elif (leg.stop, leg.target) != (pos.sl, pos.tp):
            leg.stop, leg.target = pos.sl, pos.tp
            leg.save(update_fields=["stop", "target"])
            record("Protecciones actualizadas", leg=leg, detail=f"SL {leg.stop} · TP {leg.target}")
    mark = quote(prices, leg.symbol)
    if not mark:
        message = "Sin precio vigente" + (f" · {why}" if why else "")
        if leg.reason != message:
            leg.closing = bool(why)
            leg.reason = message
            leg.save(update_fields=["reason", "closing"])
            record("Cierre pendiente" if why else "Cotización pendiente", leg=leg, detail=message)
        return
    if leg.reason.startswith("Sin precio vigente"):
        record("Cotización recuperada", leg=leg, detail=leg.symbol)
        leg.reason = ""
        leg.save(update_fields=["reason"])
    px = exit_price(leg, mark)
    why = why or hit(leg, px)
    if why:
        close(book, leg, leg.remaining, px, why)
    elif not leg.detached:
        qty = leg.remaining - remaining_target(leg, pos.qty)
        if qty:
            close(book, leg, qty, px, "Parcial del trader")


def attempt(book, link, event, legs, prices, config):
    qty = D(link.sizes.get(event.symbol, "0"))
    leg = CopyLeg(link=link, origin=event.pk, position=event.position_id, symbol=event.symbol,
                  side=event.side, sent=event.created_at, source_qty=event.qty, lots=qty,
                  source_price=event.execution_price, state="skipped")

    def skip(why):
        leg.reason = why
        leg.save(force_insert=True)
        record("Omitida", leg=leg, detail=why, qty=qty)

    if not valid_size(event.symbol, qty, config.lot_cap):
        return skip("Instrumento excluido o lote fuera de rango")
    if not event.position_id and not event.merged:
        # Never replay an already-closed trade at a later price.
        return skip("Cerrada antes de copiar o sin referencia")
    if event.merged or event.qty <= 0 or event.side not in ("BUY", "SELL"):
        return skip("Agrupada o señal no válida")
    if not 0 <= (timezone.now() - event.created_at).total_seconds() <= MAX_AGE:
        return skip("Señal vencida")
    pos = Position.objects.filter(pk=event.position_id, account_id=event.account_id, account__account_type="DEMO",
                                  account__user_id=link.source.owner, account__netting_mode=False,
                                  symbol=event.symbol, side=event.side, qty=event.qty).first()
    if not pos or pos.opened_at < link.since:
        return skip("Operación previa o modificada")
    mark = quote(prices, leg.symbol)
    if not mark:
        return skip("Sin precio vigente")
    spec = get_spec(leg.symbol)
    leg.entry = mark.ask if leg.side == "BUY" else mark.bid
    if abs(leg.entry - event.execution_price) > event.execution_price * D(".005"):
        return skip("Desviación superior al 0,5 %")
    leg.stop, leg.target = pos.sl, pos.tp
    if hit(leg, exit_price(leg, mark)):
        return skip("Protección ya alcanzada")
    leg.contract = D(str(spec.contract_size))
    leg.step = D(str(spec.lot_step))
    leg.leverage = min(book.leverage, config.leverage, spec.max_leverage)
    leg.remaining, leg.state = qty, "open"
    cost = cash(leg.entry * leg.contract * qty * D(str(spec.commission_pct)))
    check = risk(book, legs + [leg], prices)
    if not check or check[0] - cost <= max(check[1], floor(book)) or check[2] > config.lot_cap:
        leg.remaining, leg.state, leg.entry = ZERO, "skipped", ZERO
        return skip("Margen, precio conjunto o límite de exposición")
    book.balance -= cost
    link.gross -= cost
    link.save(update_fields=["gross"])
    leg.net = -cost
    leg.save(force_insert=True)
    record("Apertura", leg=leg, qty=qty, price=leg.entry, result=-cost, detail=f"Origen #{event.pk}")
    legs.append(leg)


def brake(book, legs, prices):
    """Check the priced exposure even during a partial gap. Never price a missing leg."""
    if book.halted:
        return False
    live = [leg for leg in legs if leg.state == "open"]
    known = [leg for leg in live if quote(prices, leg.symbol)]
    state = risk(book, known, prices)
    if state is None or state[0] > max(floor(book), state[1] / 2):
        return False
    book.halted = True
    missing = sorted({leg.symbol for leg in live if leg not in known})
    detail = "Valoración parcial · falta " + ", ".join(missing) if missing else "Valoración completa"
    record("Freno de riesgo", book=book.pk, detail=detail)
    return True


@transaction.atomic
def sync_one(pk, prices):
    book = CopyBook.objects.select_for_update().get(pk=pk)
    cfg = control()
    # Book lock serializes opens/closes. Lock sources in the same order across books.
    sources = CopySource.objects.filter(pk__in=CopyLink.objects.filter(book=book).values("source_id"))
    locked = {s.pk: s for s in sources.order_by("pk").select_for_update()}
    links = {x.pk: x for x in CopyLink.objects.filter(book=book)}
    for link in links.values():
        link.source = locked[link.source_id]
    legs = list(CopyLeg.objects.filter(link__book=book, state="open").order_by("pk"))
    before = book.balance, book.halted
    brake(book, legs, prices)
    for leg in legs:
        leg.link = links[leg.link_id]
        src = leg.link.source
        source_pos = Position.objects.filter(pk=leg.position, account_id=src.account,
                     account__account_type="DEMO", account__user_id=src.owner).first() if not leg.detached else None
        reconcile(book, leg, prices, source_pos, book.halted)
    # A fee charged during reconciliation can cross the floor in this cycle.
    if brake(book, legs, prices):
        for leg in legs:
            if leg.state == "open":
                reconcile(book, leg, prices, None, True)
    for link in links.values():
        if not link.active:
            continue
        source = link.source
        if (not cfg.enabled or source.state != "active" or source.fee > cfg.fee_cap or
                source.version != link.accepted or source.fee != link.rate or book.halted or
                source.owner == book.owner or not demo().filter(pk=source.account, user_id=source.owner,
                                                          status="Activo", netting_mode=False).exists()):
            link.active = False
            link.save(update_fields=["active"])
            record("Pausa de seguridad", book=pk, source=source.pk)
            continue
        events = LotExecutionEvent.objects.filter(account_id=source.account, account__account_type="DEMO",
                     account__user_id=source.owner, created_at__gte=link.since).exclude(
                     pk__in=CopyLeg.objects.filter(link=link).values("origin")).order_by("pk")[:100]
        for event in events:
            attempt(book, link, event, legs, prices, cfg)
    if before != (book.balance, book.halted):
        book.save(update_fields=["balance", "halted"])


def sync_books(ids):
    failed = 0
    prices = marks(SYMBOLS) if ids else {}
    for pk in sorted(ids):
        try:
            sync_one(pk, prices)
        except Exception:
            failed += 1
            log.exception("COPY DEMO: ciclo pendiente en libro %s", pk)
    return failed


def tick():
    ids = set(CopyLink.objects.filter(active=True).values_list("book_id", flat=True))
    ids.update(CopyLeg.objects.filter(state="open").values_list("link__book_id", flat=True))
    failed = sync_books(ids)
    CopyControl.objects.update_or_create(pk=1, defaults={"heartbeat": timezone.now(), "faults": failed})
    return failed
