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

from . import daily_offers, settlement
from .admissions import display_name
from .models import Pool, TerminalFill
from .services import local_only
from .staff_integration import require_key
from .terminal_venue import MARKETS, opposite, pnl


def split(amount, weights):
    """Apportion signed cents using the same rounding order for gains and losses."""
    total = sum(weights.values())
    if not total:
        return {}
    ids = sorted(weights)
    portions = settlement.distribute_cents([abs(Fraction(amount)) * 100 * weights[i] / total for i in ids])
    sign = -1 if amount < 0 else 1
    return {i: settlement.dollars(sign * n) for i, n in zip(ids, portions)}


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


def intraday(pool, now, weights):
    minute = int(now.timestamp() // 60)
    _, positions, balance, equity, _ = daily_offers.book(pool, minute)
    rows = []
    for fill in positions:
        ticket = fill.ticket
        mark = MARKETS[ticket.symbol].price(opposite(ticket.side), minute)
        rows.append(dict(symbol=ticket.symbol, side="Compra" if ticket.side == "buy" else "Venta",
                         quantity=ticket.quantity, price=fill.price, mark=mark, result=pnl(fill, mark)))
    midnight = daily_offers.trading_day_start(now)
    trades = TerminalFill.objects.filter(ticket__pool=pool, executed_at__range=(midnight, now),
        rejected=False, closes__isnull=False).values("ticket__period").annotate(gain=Sum("realized"))
    closed = Decimal(0)
    realized = defaultdict(Decimal)
    for group in trades:
        gain = group["gain"]
        number = group["ticket__period"]
        closed += gain
        shares = weights
        if number != pool.next_period:
            report = pool.periods.get(number=number, approved_at__isnull=False).statement
            shares = defaultdict(Fraction)
            for lot in report["lots"]:
                shares[lot["wallet"]] += Fraction(lot["before"])
        for wallet, portion in split(gain, shares).items():
            realized[wallet] += portion
    return balance, equity, closed, realized, rows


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


def snapshot(pool, *, share=False):
    now = timezone.now().astimezone(utc.utc)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    offer = getattr(pool, "offer", None)
    listing = getattr(pool, "listing", None)
    daily = bool(offer and offer.status == "open")
    draft = pool.periods.filter(number=pool.next_period, approved_at__isnull=True, withdrawn_at__isnull=True).first()
    issue = pool.dailycloseissue_set.filter(number=pool.next_period).first()
    weights, peaks = defaultdict(Fraction), defaultdict(Fraction)
    for wallet, units, high in pool.lots.values_list("wallet_id", "units", "high_water"):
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
    if daily:
        balance, equity, closed, realized, positions = intraday(pool, now, weights)
    balances, equities = split(balance, weights), split(equity, weights)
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
        below = active and Fraction(equity) * units / total < peaks[wallet]
        rows.append(dict(wallet=wallet, name=names[wallet], own=wallet == pool.master_id, active=active,
                         state="Bajo su máximo" if below else "Activo" if active else "Sin inversión",
                         share=str(100 * units / total) if total else "0", balance=balances.get(wallet, 0) if daily else None, equity=equities.get(wallet, 0),
                         open=equities.get(wallet, 0)-balances.get(wallet, 0) if daily else None,
                         closed=realized.get(wallet, 0) if daily else None, fee=fees[wallet], since=stamp(since.get(wallet))))
    yesterday = pool.periods.filter(approved_at__gte=day-timedelta(days=1), approved_at__lt=day).aggregate(value=Sum("fee_entry__amount"))["value"]
    contract = settlement.current_contract(pool, pool.next_period)
    last = pool.periods.filter(approved_at__isnull=False).order_by("-number").first()
    change = None
    if daily and total and last and last.fictitious_execution.get("cutoff") and last.valued_at == day:
        anchor = Fraction(last.statement["nav"])
        if anchor:
            change = str((Fraction(equity) / total / anchor - 1) * 100)
    status = ("En revisión · espera la segunda firma" if draft else issue.reason if issue else
              "Cierre automático diario a las 5:00 p. m. de Nueva York" if daily else "Pendiente de preparación del cierre")
    return dict(id=pool.pk, name=pool.name, manager=display_name(pool.master.user), code=f"PAMM-{pool.pk:04d}",
                initials="".join(s[0] for s in pool.name.split()[:2]).upper(), as_of=stamp(now), daily=daily,
                period=pool.next_period, status=status, cutoff=stamp(daily_offers.next_cutoff(pool)) if daily else None,
                balance=balance if daily else None, equity=equity, closed=closed, open=equity-balance if daily else None,
                yesterday=yesterday or 0, count=sum(r["active"] and not r["own"] for r in rows), investors=rows,
                positions=positions, pending=pending, closes=closes[::-1], change=change, listing=bool(listing),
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
