"""Read-only, USD, booking-date dashboard. Never reconcile or generate postings here."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone as tz
from decimal import Decimal
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connection, transaction
from django.db.models import Case, CharField, Count, F, Q, Sum, Value, When
from django.db.models.functions import TruncDate
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import partner_pamm
from .broker_ledger import BOOK_MODE_B_BOOK
from .models import (
    BrokerLedger as Ledger, FundedPayoutRequest, IBCommissionAdjustment as Reversal,
    IBCommissionObligation as Obligation, LotExecutionEvent, TOTPDevice, Trade, TradingAccount, WithdrawalRequest, ProviderCostRecord,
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
    ("pamm", "PAMM REAL · bróker", "Comisión conciliada por fecha de aprobación UTC"),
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


DEMO_LINES = (
    ("book", "Libro B", "Contrapartida simulada de cierres"),
    ("spread", "Spreads", "Margen registrado en práctica"),
    ("commission", "Comisiones de trading", "Cargos virtuales registrados"),
)
SCOPES = {"real": REAL, "demo": ("DEMO",)}
PAGE_SIZE = 20


def _postings(scope):
    if scope == "demo":
        return Ledger.objects.filter(source_account__account_type="DEMO",
                                     revenue_type__in=(Ledger.REV_COUNTERPARTY_PNL,
                                                       Ledger.REV_SPREAD, Ledger.REV_COMMISSION))
    if scope != "real":
        raise ValueError("account_scope")
    return Ledger.objects.exclude(source_account__account_type="DEMO")


def _classified(scope):
    """Each posting belongs to at most one line, with explicit provenance for unlinked cash."""
    real = Q(source_account__account_type__in=REAL, source_account__currency="USD")
    global_usd = Q(source_account__isnull=True) | real
    funded = Q(source_account__account_type="FUNDED", source_account__currency="USD")
    linked = Q(source_account__account_type__in=SCOPES[scope], source_account__currency="USD")
    # A fee can predate account snapshots. If present, each link must agree.
    linked &= (~Q(meta__has_key="account_type") | Q(meta__account_type__in=SCOPES[scope]))
    linked &= Q(source_trade__isnull=True) | Q(source_trade__account_id=F("source_account_id"))
    linked &= Q(source_ledger__isnull=True) | Q(source_ledger__account_id=F("source_account_id"))
    trading = (
        When(linked, revenue_type=Ledger.REV_COUNTERPARTY_PNL, meta__book_mode=BOOK_MODE_B_BOOK,
             source_trade__closed_at__isnull=False, amount=-F("source_trade__profit_loss"), then=Value("book")),
        When(linked, revenue_type=Ledger.REV_SPREAD, amount__gte=0, then=Value("spread")),
        When(linked, revenue_type=Ledger.REV_COMMISSION, amount__gte=0, then=Value("commission")),
    )
    if scope == "demo":
        return Case(*trading, default=Value("review"), output_field=CharField())
    return Case(
        When(revenue_type=Ledger.REV_PAMM_SUCCESS_FEE, then=Value("excluded")),
        *trading,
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


def _payments(scope):
    if scope == "demo":
        return ()
    return (
        (Obligation.objects.filter(status=Obligation.ST_CREDITED), "credited_at",
         "calculated_amount", "currency", "ib", -1),
        (Reversal.objects.filter(status=Reversal.ST_EXECUTED, obligation__status=Obligation.ST_CREDITED),
         "executed_at", "amount", "obligation__currency", "reversal", 1),
    )


def _daily(bounds, scope):
    days = defaultdict(lambda: defaultdict(lambda: ZERO))
    grouped = (_bucket(_postings(scope), "created_at", bounds).annotate(line=_classified(scope))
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
    for qs, stamp, field, currency, line, sign in _payments(scope):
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
    closed = Trade.objects.filter(account__account_type__in=SCOPES[scope], account__currency="USD")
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


def _include_pamm(days, statement, start, end, month, today):
    """Only the broker share is income. A zero-fee loss is still a valid split."""
    if statement is None:
        return None
    state = statement.summary["state"]
    if state not in ("ready", "empty"):
        return {"state": state}
    result = {"state": "empty", "count": 0}
    broker = manager = investors = 0
    for stamp, fee, share, net in statement.splits:
        day = stamp.date()
        selected = start <= day <= end
        if selected:
            result["count"] += 1
            broker += fee
            manager += share
            investors += net
        if selected or month <= day <= today:
            bucket = days[day]
            bucket["pamm_closes"] += 1
            if fee:
                bucket["pamm"] += Decimal(fee).scaleb(-2)
                bucket["posted"] += 1
    if result["count"]:
        result.update(state="ready", broker=partner_pamm._usd(broker), manager=partner_pamm._usd(manager),
                      investors=partner_pamm._usd(investors), gross=partner_pamm._usd(broker + manager + investors))
    return result


def report(period, start, end, now, account_scope="real", *, pamm=None):
    """PAMM is opt-in, supplied by the caller only after checking both grants."""
    demo = account_scope == "demo"
    today = now.astimezone(UTC).date()
    month = today.replace(day=1)
    bounds = tuple(datetime.combine(d, time.min, UTC) for d in
                   (start, end + timedelta(days=1), month, today + timedelta(days=1)))
    days = _daily(bounds, account_scope)
    split = None if demo else _include_pamm(days, pamm, start, end, month, today)
    pamm_gap = bool(split and split["state"] not in ("ready", "empty"))
    undated = 0 if demo else (Obligation.objects.filter(status=Obligation.ST_CREDITED, credited_at=None).count()
               + Reversal.objects.filter(status=Reversal.ST_EXECUTED, executed_at=None).count())
    current = _summarize(days, start, end)
    day = _summarize(days, today, today)
    mtd = _summarize(days, month, today)
    rows = [{"name": label, "hint": hint, "selected": display(current[k]),
             "today": display(day[k]), "month": display(mtd[k])} for k, label, hint in (DEMO_LINES if demo else LINES)]
    for row, (key, _, _) in zip(rows, DEMO_LINES if demo else LINES):
        if key == "pamm":
            for col, amounts in (("selected", current), ("today", day), ("month", mtd)):
                if not amounts["pamm_closes"]:
                    row[col] = {"label": "—", "tone": "flat"}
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
    query = {"period": period}
    if period == "custom":
        query.update(start=start.isoformat(), end=end.isoformat())
    return {"pamm": split, "pamm_gap": pamm_gap,
            "account_scope": account_scope, "demo": demo, "period_query": urlencode(query),
            "undated": undated, "now": now, "period": period, "title": PERIODS[period], "presets": PERIODS,
            "today_date": today, "start": start, "end": end, "rows": rows, "daily": entries,
            "result": display(current["result"]), "raw": f'{current["result"]:.2f}',
            "today": display(day["result"]), "month": display(mtd["result"]),
            "costs": display(current["costs"]), "direct": display(current["direct"]),
            "count": int(current["posted"]), "review": int(current["review"]),
            "missing": int(current["missing"]), "overview_gap": bool(mtd["review"] or mtd["missing"])}


def activity(first, stop, scope):
    """Opening fills include increments to an existing position. Never add both legs."""
    accounts = Q(account__account_type__in=SCOPES[scope], account__currency="USD")
    opened = LotExecutionEvent.objects.filter(accounts, created_at__gte=first, created_at__lt=stop).order_by()
    closed = Trade.objects.filter(accounts, closed_at__gte=first, closed_at__lt=stop).order_by()
    traders = opened.values("account__user_id").union(closed.values("account__user_id")).count()
    symbols = defaultdict(lambda: {"opens": 0, "closes": 0, "in_lots": ZERO, "out_lots": ZERO})
    for r in opened.values("symbol").annotate(n=Count("pk"), lots=Sum("qty")):
        symbols[r["symbol"]].update(opens=r["n"], in_lots=r["lots"])
    for r in closed.values("symbol").annotate(n=Count("pk"), lots=Sum("lot_size")):
        symbols[r["symbol"]].update(closes=r["n"], out_lots=r["lots"])
    totals = {k: sum(r[k] for r in symbols.values()) for k in ("opens", "closes", "in_lots", "out_lots")}
    ordered = sorted(symbols, key=lambda sym: (-(symbols[sym]["opens"] + symbols[sym]["closes"]), sym))
    return {"traders": traders, "symbols": [(sym, symbols[sym]) for sym in ordered], **totals}


def movements(first, stop, scope, page, *, pamm=None):
    """Same eligibility, posting dates and signs as the totals, without client identifiers."""
    labels = {k: label for k, label, _ in (DEMO_LINES if scope == "demo" else LINES)}
    fields = ("stamp", "concept", "instrument", "signed_value", "record_key")
    items = (_postings(scope).filter(created_at__gte=first, created_at__lt=stop).order_by()
             .annotate(stamp=F("created_at"), concept=_classified(scope), instrument=F("symbol"),
                       signed_value=F("amount"), record_key=F("pk"))
             .filter(concept__in=tuple(labels)).values_list(*fields))
    for qs, stamp, field, currency, line, sign in _payments(scope):
        extra = (qs.filter(**{currency: "USD", stamp + "__gte": first, stamp + "__lt": stop}).order_by()
                 .annotate(stamp=F(stamp), concept=Value(line), instrument=Value(""),
                           signed_value=F(field) if sign > 0 else -F(field), record_key=F("pk"))
                 .values_list(*fields))
        items = items.union(extra, all=True)
    offset = (page - 1) * PAGE_SIZE
    # Merge only the necessary SQL window with the exact same in-memory cut.
    # Even if every fee precedes the requested page, earlier SQL rows cannot enter it.
    extra = []
    if scope == "real" and pamm is not None:
        extra = [(stamp, "pamm", "", Decimal(fee).scaleb(-2), 0)
                 for stamp, fee, _, _ in pamm.splits if fee and first <= stamp < stop]
    skip = max(0, offset - len(extra))
    data = list(items.order_by("-stamp", "concept", "-record_key")[skip:offset + PAGE_SIZE])
    if extra:
        # SQL rows precede PAMM on timestamp ties. Keep their database ordering.
        data.extend(extra)
        data.sort(key=lambda r: r[0], reverse=True)
        data = data[offset - skip:offset - skip + PAGE_SIZE]
    return [{"at": at.astimezone(UTC), "name": labels[line],
             "symbol": symbol if line in ("book", "spread", "commission") else "",
             "amount": display(value)} for at, line, symbol, value, _ in data]


@never_cache
@staff_require_2fa
@require_GET
def dashboard(request):
    if not permitted(request):
        raise PermissionDenied
    now = timezone.now().astimezone(UTC)
    template = "simulator/owner_finance.html"
    params = request.GET
    scope = params.get("account_scope", "real")
    try:
        if any(len(params.getlist(key)) > 1 for key in ("account_scope", "period", "start", "end", "page")):
            raise ValueError
        raw_page = params.get("page", "1")
        if (scope not in SCOPES or not 1 <= len(raw_page) <= 8 or not raw_page.isascii()
                or not raw_page.isdecimal() or raw_page.startswith("0")):
            raise ValueError
        page = int(raw_page)
        args = window(params, now.date())
    except ValueError:
        safe_scope = scope if scope in SCOPES and len(params.getlist("account_scope")) <= 1 else None
        return render(request, template, {"bad_range": True, "account_scope": safe_scope}, status=400)
    try:
        nested = connection.in_atomic_block
        with transaction.atomic():
            if connection.vendor == "postgresql" and not nested:
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                    cursor.execute("SET LOCAL statement_timeout = '5s'")
            statement = partner_pamm.real_statement(now) if scope == "real" else None
            context = report(*args, now, account_scope=scope, pamm=statement)
            first = datetime.combine(args[1], time.min, UTC)
            stop = datetime.combine(args[2] + timedelta(days=1), time.min, UTC)
            pages = max(1, (context["count"] + PAGE_SIZE - 1) // PAGE_SIZE)
            page = min(page, pages)
            context.update(activity=activity(first, stop, scope), page=page, pages=pages,
                           movements=movements(first, stop, scope, page, pamm=statement) if context["count"] else [])
    except DatabaseError:
        return render(request, template, {"unavailable": True, "account_scope": scope}, status=503)
    return render(request, template, context)
