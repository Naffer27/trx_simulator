"""Record the master's instruction before contacting a certification venue."""
from decimal import Decimal, DecimalException
from uuid import UUID
from django.core.exceptions import PermissionDenied
from django.db import transaction
from simulator.pamm_execution import InstrumentLimits, PoolMarketOrder, finite, order_reports
from . import books, certification, services
from .terminal_venue import INTERNAL_ADAPTER, InternalDesk
from .models import MasterInstruction


def order_quantity(raw):
    try:
        amount = Decimal(str(raw))
        if not finite(amount) or not 0 < amount < 10**16 or amount != amount.quantize(Decimal("0.00000001")):
            raise ValueError
        return amount
    except (ValueError, DecimalException):
        raise ValueError("Introduce una cantidad positiva con hasta ocho decimales.") from None


@transaction.atomic
def reserve(pool_id, actor, number, key, symbol, side, amount, retry):
    pool = services.locked_pool(pool_id)
    if pool.master.user_id != actor.pk:
        raise PermissionDenied
    if pool.next_period != number or pool.periods.filter(number=number).exists():
        raise ValueError("El período ya no admite el envío de órdenes.")
    ticket = MasterInstruction.objects.filter(key=key).first()
    if ticket:
        if (ticket.pool_id, ticket.period, ticket.symbol, ticket.side, ticket.quantity) != (
                pool.pk, number, symbol, side, amount):
            raise ValueError("Esta referencia ya identifica otra instrucción.")
        if ticket.actor_id != actor.pk and not (ticket.actor_id is None and ticket.status == "filled" and
                pool.instructions.filter(pk=ticket.pk, terminalfill__stopoutexecution__isnull=False).exists()):
            raise ValueError("Esta referencia pertenece a otra instrucción.")
        return ticket, False
    if hasattr(pool, "offer"):
        from django.utils import timezone
        from .daily_offers import next_cutoff
        if next_cutoff(pool) <= timezone.now():
            from .models import DailyCloseIssue, TerminalFill
            reducing = (DailyCloseIssue.objects.filter(pool=pool, number=number).exists()
                        and TerminalFill.objects.filter(ticket__pool=pool, exit_key=key, closes__isnull=True,
                                                       rejected=False, exit_fill__isnull=True).exists())
            if not reducing:
                raise ValueError("El cierre está pendiente. Solo se puede cerrar una posición para liberar margen.")
        if symbol not in {s.replace("/", "") for s in pool.offer.terms["symbols"]}:
            raise ValueError("El instrumento no forma parte de la oferta aprobada.")
    if retry:
        raise ValueError("Solo se puede reintentar una instrucción existente.")
    if pool.instructions.filter(period=number, status__in=["unknown", "not_found"]).exists():
        raise ValueError("Hay una instrucción sin confirmar. Consulta su referencia antes de crear otra.")
    book, version, path = books.route(pool, key)
    venue = execution_venue(pool, path)
    validate_limits(venue, pool.execution_account, symbol, amount)
    ticket = MasterInstruction.objects.create(key=key, pool=pool, actor=actor, period=number, adapter=path,
                                             symbol=symbol, side=side, quantity=amount, book=book, book_change_id=version)
    return ticket, True


def execution_venue(pool, path):
    if path == INTERNAL_ADAPTER and books.supported(pool):
        return InternalDesk(pool.execution_account)
    if not path or path != certification.adapter_path(pool):
        raise ValueError("El conector original no está disponible.")
    return certification.connect(pool)


@transaction.atomic
def record_report(key, report):
    row = MasterInstruction.objects.select_for_update().get(key=key)
    if row.venue_id and report.venue_order_id and row.venue_id != report.venue_order_id:
        raise ValueError("El proveedor cambió la referencia de una orden existente.")
    if row.status in ("filled", "rejected", "cancelled"):
        return row
    if report.filled_units < row.filled or (row.venue_id and report.status == "not_found"):
        raise ValueError("El proveedor devolvió un estado anterior. Revisa la orden.")
    if report.venue_order_id:
        row.venue_id = report.venue_order_id
    row.status = report.status
    row.filled = report.filled_units
    row.save(update_fields=["venue_id", "status", "filled"])
    return row


def validate_limits(venue, account, symbol, quantity):
    specs = getattr(venue, "sandbox_instruments", None)
    if not callable(specs) or not callable(getattr(venue, "submit_market_order", None)):
        raise ValueError("El conector no ha habilitado órdenes del master.")
    try:
        rules = specs(account)
        limits = rules.get(symbol) if isinstance(rules, dict) else None
        valid = (isinstance(limits, InstrumentLimits) and all(finite(v) for v in (limits.minimum, limits.maximum, limits.step))
                 and 0 < limits.minimum <= quantity <= limits.maximum and limits.step > 0 and quantity % limits.step == 0)
    except Exception:
        raise ValueError("El proveedor no pudo confirmar los instrumentos de la cuenta.") from None
    if not valid:
        raise ValueError("La cantidad o el instrumento están fuera de los límites del proveedor.")


def refresh_instruction(ticket, venue, order, *, allow_submit):
    reports = order_reports(venue, order, allow_submit=allow_submit)
    while True:
        try:
            report = next(reports)
        except StopIteration:
            return ticket
        except Exception:
            raise ValueError("No se confirmó la instrucción. Consulta su referencia antes de reintentar.") from None
        ticket = record_report(ticket.key, report)


def instruct(pool, actor, number, key, symbol, side, raw_quantity, *, retry=False):
    services.local_only()
    if pool.master.user_id != actor.pk or not actor.is_active:
        raise PermissionDenied
    if side not in ("buy", "sell") or not isinstance(symbol, str) or not 0 < len(symbol) <= 80:
        raise ValueError("Selecciona un instrumento y un sentido válidos.")
    try:
        key = UUID(str(key))
    except ValueError:
        raise ValueError("La referencia de la instrucción no es válida.") from None
    quantity = order_quantity(raw_quantity)
    ticket, created = reserve(pool.pk, actor, number, key, symbol, side, quantity, retry)
    if ticket.status in ("filled", "rejected", "cancelled"):
        return ticket
    venue = execution_venue(pool, ticket.adapter)
    order = PoolMarketOrder(pool.execution_account, key.hex, symbol, side, quantity)
    ticket = refresh_instruction(ticket, venue, order, allow_submit=created)
    if retry and ticket.status == "not_found" and not ticket.venue_id and not ticket.filled:
        # Recheck limits before resubmission. Lookups still work for a delisted instrument.
        validate_limits(venue, pool.execution_account, symbol, quantity)
        ticket = refresh_instruction(ticket, venue, order, allow_submit=True)
    return ticket
