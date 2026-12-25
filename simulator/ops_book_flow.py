"""Read-only routing and LP reconciliation. An A-book label is not a fill."""
from datetime import timedelta
import logging

from django.conf import settings
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery, Sum
from django.utils import timezone

from .broker_ledger import classify_route, BOOK_MODE_B_BOOK
from .models import DealingDeskDecision, LiquidityDecision, LiquidityLedger, RoutingDecision, Trade, TradingAccount

BOOK_B = "INTERNAL"
log = logging.getLogger(__name__)


def book_label(book):
    return "Libro B" if classify_route(book) == BOOK_MODE_B_BOOK else "Ruta sin confirmar"


def liquidity_summary(account_ids, now, *, unassigned=False):
    # Scope each independent source by its durable account link, not by position
    # (positions disappear on close). No imputation when a link is missing.
    scope = (Q(routing_decision__account_id__isnull=True) if unassigned else
             Q(routing_decision__account_id__in=account_ids))
    decisions = LiquidityDecision.objects.filter(scope, decided_at__lte=now)
    summary = decisions.aggregate(
        evaluations=Count("pk"),
        hedges=Count("pk", filter=Exists(DealingDeskDecision.objects.filter(
            liquidity_decision_id=OuterRef("pk"), routing_decision_id=OuterRef("routing_decision_id"),
            symbol=OuterRef("symbol"), is_simulated_hedge=True))),
        legacy=Count("pk", filter=Q(engine_version__lt=2)),
        cost=Sum("simulated_cost", filter=Q(engine_version__gte=2)),
        notional=Sum("exposure_usd", filter=Q(engine_version__gte=2)),
    )
    ledger_scope = (Q(source_trade__account_id__isnull=True) if unassigned else
                    Q(source_trade__account_id__in=account_ids))
    ledger = LiquidityLedger.objects.filter(ledger_scope, created_at__lte=now)
    invalid = (
        Q(source_trade__isnull=True) | Q(source_trade__profit_loss__isnull=True)
        | Q(liquidity_decision__routing_decision__isnull=True)
        | Q(source_trade__routing_decision__isnull=True)
        | Q(liquidity_decision__routing_decision__account_id__isnull=True)
        | ~Q(liquidity_decision__routing_decision_id=F("source_trade__routing_decision_id"))
        | ~Q(liquidity_decision__routing_decision__account_id=F("source_trade__account_id"))
        | ~Q(symbol=F("source_trade__symbol")) | ~Q(symbol=F("liquidity_decision__symbol"))
        | ~Q(simulated_pnl=-F("source_trade__profit_loss"))
    )
    summary.update(ledger.aggregate(entries=Count("pk"), errors=Count("pk", filter=invalid),
                                    trades=Count("source_trade_id", distinct=True),
                                    linked=Count("source_trade_id")))
    summary["duplicates"] = summary["linked"] - summary["trades"]
    summary["missing"] = 0
    if not unassigned:
        closes = Trade.objects.filter(account_id__in=account_ids, closed_at__lte=now)
        summary["missing"] = closes.filter(Exists(decisions.filter(
            routing_decision_id=OuterRef("routing_decision_id"),
            routing_decision__account_id=OuterRef("account_id")))).exclude(
            Exists(ledger.filter(source_trade_id=OuterRef("pk")))).count()
    summary["alert"] = bool(summary["missing"] or summary["errors"] or summary["duplicates"])
    summary["shadow"] = bool(getattr(settings, "ROUTING_ENGINE_ENABLED", False)
                             and getattr(settings, "LIQUIDITY_ENGINE_ENABLED", False))
    return summary


def report_liquidity(account_ids, now, **kwargs):
    try:
        return liquidity_summary(account_ids, now, **kwargs)
    except Exception:
        log.exception("LP report unavailable")
        return {"error": True}


def build_book_flow(account_ids=None, *, visible_ids=None, unassigned=False):
    """An empty account list always stays empty. Only visible rows need labels."""
    now = timezone.now()
    scope = TradingAccount.objects.values("pk") if account_ids is None else account_ids
    if not hasattr(scope, "query"):
        scope = tuple(scope)
    if visible_ids is None:
        visible_ids = scope
    routing = RoutingDecision.objects.filter(decided_at__lte=now)
    if unassigned:
        routing = routing.filter(account_id__isnull=True)
    elif account_ids is not None:
        routing = routing.filter(account_id__in=scope)
    recent = Q(decided_at__gte=now - timedelta(hours=24))
    b = Q(book=BOOK_B)
    # A confirmed venue ledger is not connected yet. Non-internal labels need review.
    counts = routing.aggregate(
        total=Count("pk"), decisions_b=Count("pk", filter=b), unconfirmed=Count("pk", filter=~b),
        last24_b=Count("pk", filter=b & recent), last24_unconfirmed=Count("pk", filter=~b & recent),
        accounts_b=Count("account_id", distinct=True, filter=b),
        accounts_unconfirmed=Count("account_id", distinct=True, filter=~b),
        accounts=Count("account_id", distinct=True),
    )
    latest = routing.filter(account_id=OuterRef("pk")).order_by("-decided_at", "-pk").values("book")[:1]
    current = TradingAccount.objects.filter(pk__in=visible_ids).annotate(last_book=Subquery(latest))
    liquidity = report_liquidity(scope, now, unassigned=unassigned)
    return {
        **counts, "has_data": counts["total"] > 0,
        "decisions_a": 0, "accounts_a": 0, "last24_a": 0, "accounts_both": 0,
        "hedges_simulated": liquidity.get("hedges"), "liquidity": liquidity,
        "routing_enabled": getattr(settings, "ROUTING_ENGINE_ENABLED", False),
        "current_by_account": {pk: book for pk, book in current.values_list("pk", "last_book") if book},
    }
