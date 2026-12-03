"""Ops — "Flujo Libro A / Libro B" (read-only).

Summarises RoutingDecision / LiquidityDecision rows for the Ops panel.
SELECT only: never writes, never calls the routing or liquidity engines.

Book mapping: the open string RoutingDecision.book == "INTERNAL" is the
B-book (house takes the other side). Any other value is treated as
A-book / hedged flow. Today the engine only emits INTERNAL, and
ROUTING_ENGINE_ENABLED is off by default, so the tables are usually empty.
"""
from datetime import timedelta

from django.db.models import Count
from django.utils import timezone

from .models import LiquidityDecision, RoutingDecision

BOOK_B = "INTERNAL"


def book_label(book):
    return "Libro B" if book == BOOK_B else "Libro A"


def build_book_flow(account_ids=None):
    """Return counters for the Ops panel.

    account_ids: optional iterable of TradingAccount pks (the scoped list)
    to also compute each account's current book.
    """
    now = timezone.now()
    since = now - timedelta(hours=24)

    total = RoutingDecision.objects.count()
    by_book = {BOOK_B: 0, "A": 0}
    accounts_by_book = {BOOK_B: set(), "A": set()}
    last24 = {BOOK_B: 0, "A": 0}

    for row in RoutingDecision.objects.values("book").annotate(n=Count("id")):
        by_book[BOOK_B if row["book"] == BOOK_B else "A"] += row["n"]
    for row in (RoutingDecision.objects.filter(decided_at__gte=since)
                .values("book").annotate(n=Count("id"))):
        last24[BOOK_B if row["book"] == BOOK_B else "A"] += row["n"]
    for acc_id, book in (RoutingDecision.objects.filter(account__isnull=False)
                         .values_list("account_id", "book").distinct()):
        accounts_by_book[BOOK_B if book == BOOK_B else "A"].add(acc_id)

    both = accounts_by_book[BOOK_B] & accounts_by_book["A"]

    current = {}
    if account_ids:
        ids = list(account_ids)
        for acc_id, book in (RoutingDecision.objects.filter(account_id__in=ids)
                             .order_by("-decided_at", "-id")
                             .values_list("account_id", "book")):
            current.setdefault(acc_id, book)

    return {
        "has_data": total > 0,
        "total": total,
        "decisions_b": by_book[BOOK_B],
        "decisions_a": by_book["A"],
        "last24_b": last24[BOOK_B],
        "last24_a": last24["A"],
        "accounts_b": len(accounts_by_book[BOOK_B]),
        "accounts_a": len(accounts_by_book["A"]),
        "accounts_both": len(both),
        "hedges_simulated": LiquidityDecision.objects.count(),
        "current_by_account": current,
    }
