"""Read-only, USD, booking-date dashboard. Never reconcile or generate postings here."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone as tz
from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connection, transaction
from django.db.models import Case, CharField, Count, F, Q, Sum, Value, When
from django.db.models.functions import TruncDate
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .broker_ledger import BOOK_MODE_B_BOOK
from .models import (
    BrokerLedger as Ledger, FundedPayoutRequest, IBCommissionAdjustment as Reversal,
    IBCommissionObligation as Obligation, TOTPDevice, Trade, TradingAccount, WithdrawalRequest, ProviderCostRecord,
)
from .permission_levels import is_owner_root
from .two_factor import staff_require_2fa, totp_session_verified

UTC = tz.utc
ZERO = Decimal("0.00")
REAL = TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES
PERIODS = {"today": "Hoy", "week": "Semana", "month": "Mes", "year": "Año", "custom": "Personalizado"}
# Only posted entries, never estimates, customer capital, shadow routes or floating P&L.
LINES = (
    ("book", "Libro B", "Contrapartida de operaciones cerradas"),
    ("spread", "Spreads", "Margen registrado en el libro"),
    ("commission", "Comisiones de trading", "Operaciones de cuentas reales"),
    ("challenge", "Desafíos", "Tarifas de inscripción"),
    ("funded", "Fondeo", "Participación retenida en pagos completados"),
    ("withdraw", "Retiros", "Solo la tarifa cobrada"),
    ("adjustment", "Ajustes del bróker", "Correcciones con su signo contable"),
    ("provider", "Costes de pagos", "Proveedores y red, incluidas correcciones"),
    ("ib", "Comisiones IB", "Importes acreditados a afiliados"),
    ("reversal", "Recuperaciones IB", "Reversiones y ajustes ejecutados"),
)
KEYS = tuple(k for k, *_ in LINES)
COSTS = ("provider", "ib", "reversal")


def permitted(request):
    """Single access policy for the endpoint and its navigation. No implicit superuser access."""
    user = request.user
    return (user.is_authenticated and user.is_active and user.is_staff
            and totp_session_verified(request) and is_owner_root(user)
            and TOTPDevice.objects.filter(user=user, confirmed=True).exists())


def window(params, today):
    key = params.get("period", "today")
    if key == "custom":
        raw = [params.get(k, "") for k in ("start", "end")]
        start, end = map(date.fromisoformat, raw)
        if (raw != [start.isoformat(), end.isoformat()] or start.year < 2000
                or end > today or not 0 <= (end - start).days < 366):
            raise ValueError
        return key, start, end
    starts = {"today": today, "week": today - timedelta(days=today.weekday()),
              "month": today.replace(day=1), "year": today.replace(month=1, day=1)}
    if key not in starts:
        raise ValueError
    return key, starts[key], today


def _classified():
    """Each posting belongs to at most one line, with explicit provenance for unlinked cash."""
    real = Q(source_account__account_type__in=REAL, source_account__currency="USD")
    global_usd = Q(source_account__isnull=True) | real
    funded = Q(source_account__account_type="FUNDED", source_account__currency="USD")
    return Case(
        When(Q(source_account__account_type="DEMO") | Q(revenue_type=Ledger.REV_PAMM_SUCCESS_FEE),
             then=Value("excluded")),
        When(real, revenue_type=Ledger.REV_COUNTERPARTY_PNL, meta__book_mode=BOOK_MODE_B_BOOK,
             source_trade__account_id=F("source_account_id"), source_trade__closed_at__isnull=False,
             amount=-F("source_trade__profit_loss"), then=Value("book")),
        When(real, revenue_type=Ledger.REV_SPREAD, amount__gte=0, then=Value("spread")),
        When(real, revenue_type=Ledger.REV_COMMISSION, amount__gte=0, then=Value("commission")),
        When(global_usd, revenue_type=Ledger.REV_CHALLENGE_FEE,
             source_challenge_enrollment__isnull=False, amount__gte=0, then=Value("challenge")),
        When(funded, revenue_type=Ledger.REV_FUNDED_PROFIT_SHARE, source_funded_payout__status=FundedPayoutRequest.ST_COMPLETED,
             source_funded_payout__funded_account_id=F("source_account_id"),
             amount__gte=0, then=Value("funded")),
        When(global_usd, revenue_type=Ledger.REV_WITHDRAW_FEE, source_withdrawal__status=WithdrawalRequest.STATUS_COMPLETED,
             amount__gte=0, then=Value("withdraw")),
        When(global_usd, revenue_type=Ledger.REV_PROVIDER_COST, source_provider_cost__quality=ProviderCostRecord.QUALITY_ACTUAL,
             source_provider_cost__is_final=True, source_provider_cost__usd_value__isnull=False,
             then=Value("provider")),
        When(global_usd, revenue_type=Ledger.REV_ADJUSTMENT, economic_adjustment__isnull=False,
             then=Value("adjustment")),
        When(source_account__account_type__in=("CHALLENGE", "FUNDED"), then=Value("excluded")),
        default=Value("review"), output_field=CharField(),
    )


def _bucket(qs, field, bounds):
    # Restrict past custom periods and the current comparison month separately.
    first, stop, month, until = bounds
    dates = Q(**{field + "__gte": month, field + "__lt": until})
    if first < month:
        dates |= Q(**{field + "__gte": first, field + "__lt": stop})
    return qs.filter(dates).order_by().annotate(
        day=TruncDate(field, tzinfo=UTC))


def _daily(bounds):
    days = defaultdict(lambda: defaultdict(lambda: ZERO))
    grouped = (_bucket(Ledger.objects, "created_at", bounds).annotate(line=_classified())
               .values("day", "line").annotate(value=Sum("amount"), n=Count("pk")))
    for row in grouped:
        line = row["line"]
        if line == "excluded":
            continue
        bucket = days[row["day"]]
        if line == "review":
            bucket["review"] += row["n"]
        else:
            bucket[line] += row["value"]
            bucket["posted"] += row["n"]
    # Settlement timestamps are the cash events. The initial obligation stays credited
    # even if a separate adjustment is executed in a later period.
    payments = (
        (Obligation.objects.filter(status=Obligation.ST_CREDITED), "credited_at",
         "calculated_amount", "currency", "ib", -1),
        (Reversal.objects.filter(status=Reversal.ST_EXECUTED, obligation__status=Obligation.ST_CREDITED),
         "executed_at", "amount", "obligation__currency", "reversal", 1),
    )
    for qs, stamp, field, currency, line, sign in payments:
        groups = (_bucket(qs, stamp, bounds).values("day", currency)
                  .annotate(value=Sum(field), n=Count("pk")))
        for row in groups:
            bucket = days[row["day"]]
            if row[currency] == "USD":
                bucket[line] += sign * row["value"]
                bucket["posted"] += row["n"]
            else:
                bucket["review"] += row["n"]
    # Do not impute old counterparty amounts from client profits.
    closed = Trade.objects.filter(account__account_type__in=REAL, account__currency="USD")
    missing = _bucket(closed, "closed_at", bounds).filter(
        ~Q(broker_ledger__revenue_type=Ledger.REV_COUNTERPARTY_PNL))
    for row in missing.values("day").annotate(n=Count("pk")):
        days[row["day"]]["missing"] += row["n"]
    return days


def _summarize(days, begin, end):
    values = defaultdict(lambda: ZERO)
    for stamp, parts in days.items():
        if begin <= stamp <= end:
            for key, value in parts.items():
                values[key] += value
    values["costs"] = sum((values[k] for k in COSTS), ZERO)
    values["direct"] = sum((values[k] for k in KEYS if k not in COSTS), ZERO)
    values["result"] = values["direct"] + values["costs"]
    return values


def money(value):
    return ("−" if value < 0 else "") + f"${abs(value):,.2f}"


def display(value):
    return {"label": money(value), "tone": "down" if value < 0 else "up" if value else "flat"}


def report(period, start, end, now):
    today = now.astimezone(UTC).date()
    month = today.replace(day=1)
    bounds = tuple(datetime.combine(d, time.min, UTC) for d in
                   (start, end + timedelta(days=1), month, today + timedelta(days=1)))
    days = _daily(bounds)
    undated = (Obligation.objects.filter(status=Obligation.ST_CREDITED, credited_at=None).count()
               + Reversal.objects.filter(status=Reversal.ST_EXECUTED, executed_at=None).count())
    current = _summarize(days, start, end)
    day = _summarize(days, today, today)
    mtd = _summarize(days, month, today)
    rows = [{"name": label, "hint": hint, "selected": display(current[k]),
             "today": display(day[k]), "month": display(mtd[k])} for k, label, hint in LINES]
    entries = []
    for stamp in sorted(days, reverse=True):
        if start <= stamp <= end:
            values = _summarize({stamp: days[stamp]}, stamp, stamp)
            entries.append({"date": stamp, "book": display(values["book"]),
                            "other": display(values["direct"] - values["book"]),
                            "costs": display(values["costs"]), "total": display(values["result"]),
                            "value": values["result"], "gap": values["missing"] + values["review"]})
    peak = max((abs(item["value"]) for item in entries), default=ZERO) or Decimal(1)
    for item in entries:
        item["width"] = round(abs(item["value"]) * 100 / peak)
    return {"undated": undated, "now": now, "period": period, "title": PERIODS[period], "presets": PERIODS,
            "today_date": today, "start": start, "end": end, "rows": rows, "daily": entries,
            "result": display(current["result"]), "raw": f'{current["result"]:.2f}',
            "today": display(day["result"]), "month": display(mtd["result"]),
            "costs": display(current["costs"]), "direct": display(current["direct"]),
            "count": int(current["posted"]), "review": int(current["review"]),
            "missing": int(current["missing"]), "overview_gap": bool(mtd["review"] or mtd["missing"])}


@never_cache
@staff_require_2fa
@require_GET
def dashboard(request):
    if not permitted(request):
        raise PermissionDenied
    now = timezone.now().astimezone(UTC)
    template = "simulator/owner_finance.html"
    try:
        args = window(request.GET, now.date())
    except ValueError:
        return render(request, template, {"bad_range": True}, status=400)
    try:
        nested = connection.in_atomic_block
        with transaction.atomic():
            if connection.vendor == "postgresql" and not nested:
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                    cursor.execute("SET LOCAL statement_timeout = '5s'")
            context = report(*args, now)
    except DatabaseError:
        return render(request, template, {"unavailable": True}, status=503)
    return render(request, template, context)
