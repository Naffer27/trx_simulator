"""Read-only statement for a manager's fictitious master account."""
from collections import defaultdict
from datetime import timedelta, timezone as utc
from decimal import Decimal
from fractions import Fraction

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Min, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from simulator.models import Wallet

from . import daily_offers, master_market, settlement
from .participation import Ownership
from .admissions import display_name
from .models import Pool, TerminalFill
from .services import local_only
from .staff_integration import require_key
from .terminal_venue import market_for, opposite, pnl


def split(amount, weights):
    """Apportion signed cents using the same rounding order for gains and losses."""
    total = sum(weights.values())
    if not total:
        return {}
    ids = sorted(weights)
    portions = settlement.distribute_cents([abs(Fraction(amount)) * 100 * weights[i] / total for i in ids])
    sign = -1 if amount < 0 else 1
    return {i: settlement.dollars(sign * n) for i, n in zip(ids, portions)}


def by_holding(amount, holdings):
    """Use the same unit fractions, stable lot order and cumulative NAV as settlement."""
    active = [(w, Fraction(u)) for w, u in holdings if Fraction(u) > 0]
    if not active or amount < 0:
        return None
    total = sum(u for _, u in active)
    cents = settlement.distribute_cents([Fraction(amount) * 100 * u / total for _, u in active])
    values = defaultdict(Decimal)
    for (wallet, _), n in zip(active, cents):
        values[wallet] += settlement.dollars(n)
    return values


def stamp(value):
    return value.astimezone(utc.utc).strftime("%d/%m/%Y %H:%M") if value else None


def signed_history(pool):
    fees = defaultdict(Decimal)
    since = {}
    closes = []
    periods = pool.periods.filter(approved_at__isnull=False).select_related("fee_entry", "broker_fee_entry").order_by("number")
    for period in periods.iterator():
        report = period.statement
        for lot in report.get("lots", []):
            fees[lot["wallet"]] += Decimal(lot["fee"])
        for subscription in report.get("subscriptions", []):
            since.setdefault(subscription["wallet"], period.approved_at)
        closes.append(dict(number=period.number, date=stamp(period.valued_at), nav=report.get("nav"),
                           equity=report.get("equity"), fee=report.get("fee"), trader=period.fee_entry.amount if period.fee_entry_id else 0,
                           broker=period.broker_fee_entry.amount if period.broker_fee_entry_id else 0))
    return fees, since, closes


def intraday(pool, now):
    if pool.trading_account_id:
        from .native_read import intraday as native_intraday
        return native_intraday(pool, now)
    minute = int(now.timestamp() // 60)
    fills, positions, balance, equity, _ = daily_offers.book(pool, minute, display=True)
    ownership = Ownership(pool, fills)
    open_parts, realized = defaultdict(Decimal), defaultdict(Decimal)
    cash_adjustments = defaultdict(Decimal)
    closed = Decimal(0)
    midnight = daily_offers.trading_day_start(now)
    rows, history = [], []
    exits = {f.closes_id: f for f in fills if f.closes_id and not f.rejected}
    active = {f.pk for f in positions}
    for fill in reversed(fills):
        if fill.closes_id:
            if fill.rejected:
                history.append(dict(ticket=str(fill.ticket_id), symbol=fill.ticket.symbol, side="Cierre",
                                    quantity=fill.ticket.quantity, opened=stamp(fill.executed_at), state="Rechazada"))
            continue
        ticket = fill.ticket
        protection = getattr(fill, "positionprotection", None)
        exit_fill = exits.get(fill.pk)
        row = dict(ticket=str(ticket.key), symbol=ticket.symbol, side="Compra" if ticket.side=="buy" else "Venta",
                   quantity=ticket.quantity, price=fill.price if not fill.rejected else None, opened=stamp(fill.executed_at),
                   sl=protection.sl if protection else None, tp=protection.tp if protection else None,
                   period=ticket.period, state="Rechazada" if fill.rejected else "Abierta")
        if exit_fill:
            reason = protection.trigger if protection else ""
            if exit_fill.ticket.venue_id.startswith("PAMM-ADMIN-HIST-"):
                reason = "Cierre administrativo de prueba"
            if not reason:
                reason = "Margen" if hasattr(exit_fill, "stopoutexecution") else "Cierre por el trader" if exit_fill.ticket.actor_id else "Cierre registrado"
            row.update(state="Cerrada", reason=reason, exit_ticket=str(exit_fill.ticket_id), exit_price=exit_fill.price,
                       exited=stamp(exit_fill.executed_at), result=exit_fill.realized, exit_period=exit_fill.ticket.period)
            if midnight <= exit_fill.executed_at <= now:
                closed += exit_fill.realized
                end = (exit_fill.ticket.period, exit_fill.executed_at.timestamp())
                parts = ownership.parts(fill, end, exit_fill.realized, split)
                if parts is None:
                    realized = None
                elif realized is not None:
                    for wallet, amount in parts.items():
                        realized[wallet] += amount
        elif fill.pk in active:
            mark = fill.statement_mark
            result = pnl(fill, mark) if mark is not None else None
            row.update(mark=mark, result=result)
            rows.append(row)
            end = (pool.next_period, now.timestamp())
            at_cost = ownership.parts(fill, end, Decimal(0), split)
            if at_cost is None:
                cash_adjustments = None
            elif cash_adjustments is not None:
                for wallet, amount in at_cost.items():
                    cash_adjustments[wallet] += amount
            parts = ownership.parts(fill, end, result, split) if result is not None else None
            if parts is None:
                open_parts = None
            elif open_parts is not None:
                for wallet, amount in parts.items():
                    open_parts[wallet] += amount
        history.append(row)
    # A flat segment with unchanged ownership can be reconciled to the signed
    # close exactly. Never infer an opening NAV across an entry or an open position.
    if (realized is not None and not positions and balance == equity and balance - closed == pool.equity
            and not any(at[0] == pool.next_period and at[1] >= midnight.timestamp()
                        for at, _, _ in ownership.boundaries)
            and all(f.ticket.period == pool.next_period and f.executed_at >= midnight
                    for f in fills if f.pk in exits and exits[f.pk].executed_at >= midnight)):
        holdings = list(pool.lots.order_by("pk").values_list("wallet_id", "units"))
        start = by_holding(pool.equity, holdings)
        end = by_holding(balance, holdings)
        if start is not None and end is not None:
            adjusted = {w: end[w] - start[w] for w in start}
            if sum(adjusted.values()) == closed:
                realized = adjusted
    return balance, equity, closed, realized, open_parts, rows, history, cash_adjustments



def movements(pool, draft, issue):
    rows = []
    for move in pool.movements.filter(cancelled=False, settled=False).order_by("period", "pk"):
        amount = move.value if move.kind == "aporte" else (move.redemption_quote or {}).get("net")
        if draft and draft.number == move.period and move.kind == "rescate":
            amount = draft.statement.get("payouts", {}).get(str(move.pk), amount)
        status = "Reservado hasta el cierre" if move.kind == "aporte" else "Pendiente de cierre"
        if issue and move.period == issue.number:
            status = "Cierre retenido"
        if draft and move.period == draft.number:
            status = "Espera la segunda firma"
        rows.append(dict(kind="Aporte" if move.kind == "aporte" else "Rescate", wallet=move.wallet_id,
                         amount=amount, percent=move.value if move.kind == "rescate" else None, state=status,
                         date=stamp(move.accepted_at), number=move.period))
    return rows


@master_market.same_snapshot
def snapshot(pool, *, share=False):
    now = timezone.now().astimezone(utc.utc)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    offer = getattr(pool, "offer", None)
    listing = getattr(pool, "listing", None)
    daily = bool(offer and offer.status == "open")
    draft = pool.periods.filter(number=pool.next_period, approved_at__isnull=True, withdrawn_at__isnull=True).first()
    issue = pool.dailycloseissue_set.filter(number=pool.next_period).first()
    weights, peaks = defaultdict(Fraction), defaultdict(Fraction)
    holdings = []
    for wallet, units, high in pool.lots.order_by("pk").values_list("wallet_id", "units", "high_water"):
        holdings.append((wallet, units))
        weights[wallet] += Fraction(units)
        peaks[wallet] += Fraction(units) * Fraction(high)
    fees, since, closes = signed_history(pool)
    if daily:
        day = daily_offers.trading_day_start(now)
        entries = pool.movements.filter(kind="aporte", settled=True, cancelled=False).values("wallet_id").annotate(first=Min("accepted_at"))
        for entry in entries:
            if entry["first"]:
                since[entry["wallet_id"]] = min(entry["first"], since.get(entry["wallet_id"], entry["first"]))
    balance, equity, closed, realized, positions = pool.equity, pool.equity, None, {}, []
    history, open_parts, cash_adjustments = [], {}, {}
    if daily:
        balance, equity, closed, realized, open_parts, positions, history, cash_adjustments = intraday(pool, now)
    balances, equities = split(balance, weights), split(equity, weights) if equity is not None else {}
    if daily and not positions and equity is not None:
        equities = by_holding(equity, holdings) or equities
        balances = by_holding(balance, holdings) or balances
    total = sum(weights.values())
    pending = movements(pool, draft, issue)
    ids = {pool.master_id, *pool.members.values_list("pk", flat=True), *weights, *fees, *since, *(m["wallet"] for m in pending)}
    names = {wallet.pk: display_name(wallet.user) for wallet in Wallet.objects.filter(pk__in=ids).select_related("user")}
    for move in pending:
        move["name"] = names[move["wallet"]]
    rows = []
    for wallet in sorted(ids, key=lambda w: (w != pool.master_id, w)):
        units = weights[wallet]
        active = units > 0
        below = active and equity is not None and Fraction(equity) * units / total < peaks[wallet]
        cash = None
        if daily and cash_adjustments is not None:
            cash = balances.get(wallet, 0) - cash_adjustments.get(wallet, 0)
        if daily and equity is not None and open_parts is not None:
            cash = equities.get(wallet, 0) - open_parts.get(wallet, 0)
        rows.append(dict(wallet=wallet, name=names[wallet], own=wallet == pool.master_id, active=active,
                         state="Bajo su máximo" if below else "Activo" if active else "Sin inversión",
                         share=str(100 * units / total) if total else "0", balance=cash, equity=equities.get(wallet, 0) if equity is not None else None,
                         open=open_parts.get(wallet, 0) if daily and open_parts is not None else None,
                         closed=realized.get(wallet, 0) if daily and realized is not None else None, fee=fees[wallet], since=stamp(since.get(wallet))))
    yesterday = pool.periods.filter(approved_at__gte=day-timedelta(days=1), approved_at__lt=day).aggregate(value=Sum("fee_entry__amount"))["value"]
    contract = settlement.current_contract(pool, pool.next_period)
    last = pool.periods.filter(approved_at__isnull=False).order_by("-number").first()
    change = None
    if daily and equity is not None and total and last and last.fictitious_execution.get("cutoff") and last.valued_at == day:
        anchor = Fraction(last.statement["nav"])
        if anchor:
            change = str((Fraction(equity) / total / anchor - 1) * 100)
    status = ("En revisión · espera la segunda firma" if draft else issue.reason if issue else
              "Cierre automático diario a las 5:00 p. m. de Nueva York" if daily else "Pendiente de preparación del cierre")
    return dict(id=pool.pk, name=pool.name, manager=display_name(pool.master.user), code=f"PAMM-{pool.pk:04d}",
                initials="".join(s[0] for s in pool.name.split()[:2]).upper(), as_of=stamp(now), daily=daily,
                period=pool.next_period, status=status, cutoff=stamp(daily_offers.next_cutoff(pool)) if daily else None,
                balance=balance if daily else None, equity=equity, closed=closed, open=equity-balance if daily and equity is not None else None,
                yesterday=yesterday or 0, count=sum(r["active"] and not r["own"] for r in rows), investors=rows,
                positions=positions, operations=history, pending=pending, valuation_available=equity is not None, closes=closes[::-1], change=change, listing=bool(listing),
                terms=offer.terms if offer else {}, minimum=listing.minimum if listing else None,
                trader_share=contract.share_percent if contract else None, reference=offer.pk if daily else None,
                invite=offer.invite_key if daily and share else None)


@never_cache
@login_required
@require_GET
@transaction.atomic
def owner(request, pk):
    local_only()
    pool = get_object_or_404(Pool.objects.select_related("master__user"), pk=pk, master__user=request.user)
    return JsonResponse(snapshot(pool, share=True))


@never_cache
@require_GET
@transaction.atomic
def audit(request):
    local_only()
    require_key(request, "contracts")
    pk = request.GET.get("pool", "")
    pool = get_object_or_404(Pool.objects.select_related("master__user"), pk=int(pk) if pk.isascii() and pk.isdecimal() and len(pk)<19 else 0)
    return JsonResponse(snapshot(pool))
