"""Read-only report projections. Historical financial rows are never repaired here."""
from decimal import Decimal
from types import SimpleNamespace

from django.core.paginator import Paginator
from django.db.models import Sum, OuterRef, Subquery, Q, DecimalField
from django.db.models.functions import TruncHour, Coalesce

from .models import BrokerLedger, LedgerEntry, TradingAccount
from .reporting_scope import scope_accounts


def revenue_curve(scoped, since, until):
    """Reconstruct a scoped revenue curve from entries, not mixed snapshots."""
    qs = scoped.exclude(revenue_type=BrokerLedger.REV_COUNTERPARTY_PNL)
    total = qs.filter(created_at__lt=since).aggregate(t=Sum("amount"))["t"] or Decimal("0")
    points = [SimpleNamespace(taken_at=since, total_revenue=total)]
    buckets = (qs.filter(created_at__gte=since, created_at__lte=until)
               .annotate(hour=TruncHour("created_at"))
               .values("hour").annotate(amount=Sum("amount")).order_by("hour"))
    for bucket in buckets:
        total += bucket["amount"]
        points.append(SimpleNamespace(taken_at=max(since, bucket["hour"]), total_revenue=total))
    points.append(SimpleNamespace(taken_at=until, total_revenue=total))
    return points


def ledger_trace(scope, account_id=None, page=1):
    accounts = scope_accounts(TradingAccount.objects.select_related("user"), scope).order_by("id")
    account = accounts.filter(pk=account_id).first() if account_id else None
    context = {"trace_accounts": accounts, "trace_account": account}
    if account is None:
        return context
    qs = LedgerEntry.objects.filter(account_id=account.pk)
    total = qs.aggregate(t=Sum("amount"))["t"] or Decimal("0")
    initial = account.initial_balance
    expected = initial + total if initial is not None else None
    # This correlated sum includes earlier pages. Filtering/pagination must
    # never reset the reconstructed running balance.
    preceding = (LedgerEntry.objects.filter(account_id=OuterRef("account_id"))
        .filter(Q(created_at__lt=OuterRef("created_at")) |
                Q(created_at=OuterRef("created_at"), pk__lte=OuterRef("pk")))
        .order_by().values("account_id").annotate(t=Sum("amount")).values("t"))
    rows = qs.annotate(movement_sum=Coalesce(Subquery(preceding), Decimal("0"),
        output_field=DecimalField(max_digits=24, decimal_places=2))).order_by("-created_at", "-id")
    page_obj = Paginator(rows, 50).get_page(page)
    for row in page_obj:
        row.reconstructed_balance = initial + row.movement_sum if initial is not None else None
        row.trace_difference = (row.balance_after - row.reconstructed_balance
                                if row.reconstructed_balance is not None else None)
    context.update(page_obj=page_obj, movement_total=total, reconstructed_final=expected,
                   final_difference=account.balance - expected if expected is not None else None)
    return context
