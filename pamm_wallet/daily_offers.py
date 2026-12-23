"""Daily close and subscriptions for the isolated PAMM simulator."""
from decimal import Decimal as D, ROUND_FLOOR
from datetime import datetime, time, timedelta
from fractions import Fraction
from zoneinfo import ZoneInfo
import logging

from django.contrib.auth import get_user_model
from django.db import close_old_connections, transaction
from django.utils import timezone

from . import master_market, services, weekly_calendar
from .models import DailyCloseIssue, FundOffer, Period, TerminalFill
from .terminal_venue import ADAPTER, INTERNAL_ADAPTER, LEVERAGE, market_for, opposite, pnl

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
    if pool.trading_account_id:
        from .native_read import money_state
        _, equity, holdings = money_state(pool)
        floating = {str(pk): str(row[2]) for pk,row in holdings.items()}
    else:
        _, positions, _, equity, _ = book(pool, int(now.timestamp() // 60))
        floating = marked_results(positions)
    total = sum((Fraction(units) for units in pool.lots.values_list("units", flat=True)), Fraction())
    if (total and equity <= 0) or (not total and equity != 0):
        raise ValueError("El patrimonio no permite valorar las participaciones.")
    nav = Fraction(equity) / total if total else OPENING_NAV
    units = Fraction(movement.value) / nav
    movement.participation = {"units": str(units), "at": now.isoformat(), "floating": floating}
    lot = pool.lots.create(wallet_id=movement.wallet_id, units=str(units),
                     high_water=str(nav), fee_version_id=movement.fee_version_id, client_fee_id=movement.client_fee_id)
    if pool.offer.terms.get("profit_mode") == "wallet":
        movement.participation["lot_id"] = lot.pk
    pool.equity += movement.value
    pool.save(update_fields=["equity"])
    if pool.trading_account_id:
        from .native_demo import post_deposit
        post_deposit(pool, movement)
    movement.settled = True
    movement.save(update_fields=["settled", "participation"])


def next_cutoff(pool):
    return weekly_calendar.cutoff(weekly_calendar.rules_for(pool), pool.next_period)


def marked_results(positions):
    return {str(fill.pk): str(pnl(fill, fill.statement_mark)) for fill in positions}


def book(pool, minute, *, as_of=None, display=False):
    rows = list(TerminalFill.objects.filter(ticket__pool=pool).select_related("ticket", "closes__ticket", "posting", "positionprotection", "stopoutexecution").order_by("pk"))
    closed = {f.closes_id for f in rows if not f.rejected and f.closes_id}
    positions = [f for f in rows if not f.closes_id and not f.rejected and f.pk not in closed]
    current = [f for f in rows if f.ticket.period == pool.next_period]
    previous = pool.periods.filter(number=pool.next_period-1, approved_at__isnull=False).first()
    initial_float = D(previous.fictitious_execution.get("unrealized", "0")) if previous else D(0)
    balance = pool.equity - initial_float + sum((f.realized for f in current), D(0))
    floating = D(0)
    valued = True
    for fill in positions:
        ticket = fill.ticket
        try:
            quote = market_for(pool, ticket.symbol, minute, as_of=as_of)
            fill.statement_mark = quote.price(opposite(ticket.side), minute)
        except master_market.MarketUnavailable:
            if not display:
                raise
            fill.statement_mark = None
            valued = False
        else:
            floating += pnl(fill, fill.statement_mark)
    used = sum((f.price * f.ticket.quantity / LEVERAGE for f in positions), D(0))
    return rows if display else current, positions, balance, balance + floating if valued else None, used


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
        native = None
        cash_check = None
        if pool.trading_account_id:
            from simulator.models import LedgerEntry, TradingAccount
            native = TradingAccount.objects.select_for_update().get(
                pk=pool.trading_account_id, user_id=pool.master.user_id, currency="USD")
            from simulator import crypto_runtime, pnl_engine
            from .native_read import position_marks, open_allocation
            from .participation import Ownership
            if native.ledger.filter(created_at__gt=cutoff).exists():
                raise ValueError("Existen movimientos posteriores al corte ECN.")
            from django.db.models import Sum
            if offer.terms.get("profit_mode") == "wallet":
                from .wallet_distribution import check_native_cash
                cash_check = check_native_cash(native)
            else:
                posted = native.ledger.aggregate(total=Sum("amount"))["total"] or D(0)
                if native.initial_balance + posted != native.balance:
                    raise ValueError("El saldo ECN difiere de su libro.")
            rows, balance, used = [], native.balance, D(0)
            positions = position_marks(pool, as_of=cutoff.timestamp())
            marks = {str(pk): str(mark[2]) for pk, mark in positions.items()}
            wallet_open = open_allocation(pool, Ownership(pool, []), positions, cutoff)
            if wallet_open is None:
                raise ValueError("Falta el reparto del resultado abierto en el corte ECN.")
            equity = balance + sum((row[2] for row in positions.values()), D(0))
            for pos, _, _ in positions.values():
                if pos.opened_at > cutoff:
                    raise ValueError("Existe una posición posterior al corte ECN.")
                margin, _ = pnl_engine.calculate_required_margin(
                    pos.symbol, pos.avg_price, pos.qty, crypto_runtime.position_leverage(pos, native.leverage),
                    native.currency, contract_size=crypto_runtime.contract(pos))
                if margin is None:
                    raise ValueError("No se pudo verificar el margen utilizado al cierre ECN.")
                used += D(str(margin))
        else:
            rows, positions, balance, equity, used = book(pool, int(valued.timestamp() // 60), as_of=valued.timestamp())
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
                   "position_results": marks if native else marked_results(positions), "fills":[f.pk for f in rows],"contract_share":str(offer.trader_share)}
        if native:
            receipt["native_account"] = native.pk
            if cash_check is not None:
                receipt["cash_reconciliation"] = cash_check
            receipt["wallet_open"] = {str(w): str(v) for w,v in wallet_open.items()}
            receipt["native_trades"] = list(native.trade_set.filter(closed_at__gte=previous.valued_at if previous else trading_day_start(valued-timedelta(seconds=1)),
                                        closed_at__lte=cutoff).order_by("pk").values_list("pk", flat=True))
        movements = services.pending(pool, number)
        if offer.terms.get("profit_mode") == "wallet":
            from .wallet_distribution import daily_statement, open_by_lot, carry_open
            position_values = ([(p.pk, p.opened_at, amount) for p, _, amount in positions.values()] if native else
                               [(f.pk, f.executed_at, pnl(f, f.statement_mark)) for f in positions])
            per_position, floating = open_by_lot(pool, previous, position_values, cutoff)
            if sum(floating.values(), D(0)) != equity - balance:
                raise ValueError("El resultado abierto no cuadra con la valoración por aporte.")
            report = daily_statement(pool, number, equity, free, movements, floating)
            receipt["open_lots"] = carry_open(per_position, report, movements)
        else:
            report = services.cutoff_statement(pool, number, equity, free, movements, receipt)
        period = Period.objects.create(pool=pool, number=number, prepared_by=actor, gross=equity, free_cash=free,
                                       valuation_ref=f"daily-demo:{pool.pk}:{number}", valued_at=valued,
                                       statement=report, fictitious_execution=receipt)
        services.post_reconciled(pool, period, actor, report, movements, checked=None)
        if native:
            transfers = ((LedgerEntry.EV_FEE, -D(report["fee"]), "success_fee"),
                         (LedgerEntry.EV_WITHDRAW, -D(report["withdrawals"]), "redemptions"),
                         (LedgerEntry.EV_WITHDRAW, -D(report.get("wallet_profit_total", "0")), "investor_profits"),
                         (LedgerEntry.EV_DEPOSIT, D(report["deposits"]), "subscriptions"))
            for kind, change, source in transfers:
                if change:
                    native.balance += change
                    native.ledger.create(event_type=kind, amount=change, balance_after=native.balance,
                                         meta={"source": "pamm_settlement", "kind": source, "period": period.pk})
            if native.balance + (equity - balance) != pool.equity:
                raise ValueError("El cierre ECN no cuadra con las participaciones.")
            native.equity = pool.equity
            fields = ["equity"] if cash_check is not None and not any(t[1] for t in transfers) else ["balance","equity"]
            native.save(update_fields=fields)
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
