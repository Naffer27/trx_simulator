"""Daily close and subscriptions for the isolated PAMM simulator."""
from decimal import Decimal as D, ROUND_FLOOR
from datetime import datetime, time, timedelta
from fractions import Fraction
from zoneinfo import ZoneInfo
import logging

from django.contrib.auth import get_user_model
from django.db import close_old_connections, transaction
from django.utils import timezone

from . import services, weekly_calendar
from .models import DailyCloseIssue, FundOffer, Period, TerminalFill
from .terminal_venue import ADAPTER, INTERNAL_ADAPTER, LEVERAGE, MARKETS, opposite, pnl

log = logging.getLogger(__name__)


CLOSE_ZONE = ZoneInfo("America/New_York")
CLOSE_TIME = time(17)


def trading_day_start(now):
    local = now.astimezone(CLOSE_ZONE)
    boundary = datetime.combine(local.date(), CLOSE_TIME, CLOSE_ZONE)
    return boundary if local >= boundary else boundary - timedelta(days=1)


def set_daily_calendar(pool, author, now):
    boundary = trading_day_start(now) + timedelta(days=1)
    return pool.weekly_calendars.create(from_period=pool.next_period, first_date=boundary.date(),
                                        weekday=boundary.weekday(), zone_name=CLOSE_ZONE.key,
                                        local_time=CLOSE_TIME, interval_days=1, author=author)


def invest_confirmed(pool, movement, now):
    """Called under the pool lock, after the original wallet debit."""
    from simulator.models import WalletTransaction
    from simulator.pamm_demo import OPENING_NAV
    if movement.settled:
        return
    if (movement.pool_id != pool.pk or movement.kind != "aporte" or movement.cancelled or movement.reversal_id
            or not movement.entry_id or movement.period != pool.next_period or pool.offer.status != "open"):
        raise ValueError("El aporte no corresponde al período abierto.")
    entry = movement.entry
    if (entry.wallet_id != movement.wallet_id or entry.tx_type != WalletTransaction.TX_TRANSFER_OUT
            or abs(entry.amount) != movement.value):
        raise ValueError("El cargo original no coincide con el aporte.")
    services.require_open(pool, movement.period)
    equity = book(pool, int(now.timestamp() // 60))[3]
    total = sum((Fraction(units) for units in pool.lots.values_list("units", flat=True)), Fraction())
    if (total and equity <= 0) or (not total and equity != 0):
        raise ValueError("El patrimonio no permite valorar las participaciones.")
    nav = Fraction(equity) / total if total else OPENING_NAV
    pool.lots.create(wallet_id=movement.wallet_id, units=str(Fraction(movement.value) / nav),
                     high_water=str(nav), fee_version_id=movement.fee_version_id, client_fee_id=movement.client_fee_id)
    pool.equity += movement.value
    pool.save(update_fields=["equity"])
    movement.settled = True
    movement.save(update_fields=["settled"])


def next_cutoff(pool):
    return weekly_calendar.cutoff(weekly_calendar.rules_for(pool), pool.next_period)


def book(pool, minute):
    rows = list(TerminalFill.objects.filter(ticket__pool=pool).select_related("ticket","posting").order_by("pk"))
    closed = {f.closes_id for f in rows if not f.rejected and f.closes_id}
    positions = [f for f in rows if not f.closes_id and not f.rejected and f.pk not in closed]
    current = [f for f in rows if f.ticket.period == pool.next_period]
    previous = pool.periods.filter(number=pool.next_period-1, approved_at__isnull=False).first()
    initial_float = D(previous.fictitious_execution.get("unrealized", "0")) if previous else D(0)
    balance = pool.equity - initial_float + sum((f.realized for f in current), D(0))
    floating = sum((pnl(f, MARKETS[f.ticket.symbol].price(opposite(f.ticket.side), minute)) for f in positions), D(0))
    used = sum((f.price * f.ticket.quantity / LEVERAGE for f in positions), D(0))
    return current, positions, balance, balance + floating, used


def close_one(pool_id, *, now=None):
    services.local_only()
    with transaction.atomic():
        pool = services.locked_pool(pool_id)
        offer = FundOffer.objects.get(pool=pool, status="open")
        cutoff = next_cutoff(pool)
        if not cutoff or cutoff > (now or timezone.now()):
            return False
        number = pool.next_period
        if pool.periods.filter(number=number).exists():
            raise ValueError("Existe una revisión previa de este período.")
        previous = pool.periods.filter(number=number-1,approved_at__isnull=False).first()
        last_fill = TerminalFill.objects.filter(ticket__pool=pool,ticket__period=number).order_by("-executed_at").first()
        valued = max(cutoff, previous.valued_at if previous else cutoff, last_fill.executed_at if last_fill else cutoff)
        if valued > (now or timezone.now()):
            raise ValueError("La ejecución es posterior a la hora de valoración.")
        rows, positions, balance, equity, used = book(pool, int(valued.timestamp() // 60))
        tickets = list(pool.instructions.filter(period=number))
        if len(tickets) != len(rows):
            raise ValueError("Hay órdenes sin ejecución conciliada.")
        for f in rows:
            ticket = f.ticket
            if (ticket.adapter not in (ADAPTER, INTERNAL_ADAPTER) or (f.executed_at > cutoff and not f.closes_id)
                    or ticket.status != ("rejected" if f.rejected else "filled")
                    or ticket.filled != (0 if f.rejected else ticket.quantity)):
                raise ValueError("Hay una ejecución pendiente de conciliación.")
            if not f.rejected and (not hasattr(f, "posting") or f.posting.realized_usd != f.realized
                    or f.posting.units != (ticket.quantity if ticket.side == "buy" else -ticket.quantity)):
                raise ValueError("La ejecución y el asiento del proveedor ficticio difieren.")
        free = max(D(0), equity-used).quantize(D(".01"), rounding=ROUND_FLOOR)
        if equity < 0:
            raise ValueError("El patrimonio requiere conciliación.")
        actor, _ = get_user_model().objects.get_or_create(username="pamm-cierre-automatico", defaults={"is_active": False, "password":"!"})
        if actor.is_active or actor.has_usable_password() or actor.is_staff:
            raise ValueError("El identificador del cierre automático está ocupado.")
        receipt = {"source":"daily_demo","account":pool.execution_account,"cutoff":cutoff.isoformat(),
                   "valued_at":valued.isoformat(), "unrealized":str(equity-balance),"margin":str(used),"positions":len(positions),
                   "fills":[f.pk for f in rows],"contract_share":str(offer.trader_share)}
        movements = services.pending(pool, number)
        report = services.cutoff_statement(pool, number, equity, free, movements, receipt)
        period = Period.objects.create(pool=pool, number=number, prepared_by=actor, gross=equity, free_cash=free,
                                       valuation_ref=f"daily-demo:{pool.pk}:{number}", valued_at=valued,
                                       statement=report, fictitious_execution=receipt)
        services.post_reconciled(pool, period, actor, report, movements, checked=None)
        from .control.reconcile import verify_daily
        saved = pool.periods.select_related("approved_by", "fee_entry", "broker_fee_entry").get(pk=period.pk)
        verify_daily(pool, saved, pool.movements.filter(period=number, cancelled=False).select_related("entry"))
        DailyCloseIssue.objects.filter(pool=pool,number=number).delete()
        return True


def run_due():
    ids = FundOffer.objects.filter(status="open",pool__retired_at__isnull=True).values_list("pool_id", flat=True)
    for pool_id in list(ids):
        for _ in range(32):
            try:
                if not close_one(pool_id):
                    break
            except ValueError as exc:
                with transaction.atomic():
                    pool = services.locked_pool(pool_id)
                    if next_cutoff(pool) <= timezone.now():
                        DailyCloseIssue.objects.update_or_create(pool=pool, number=pool.next_period,
                                                                 defaults={"reason": str(exc)[:360]})
                break


def worker(stop):
    while not stop.is_set():
        try:
            close_old_connections()
            run_due()
        except Exception:
            log.exception("Error al procesar el cierre diario de ensayo")
        finally:
            close_old_connections()
        stop.wait(30)
