"""Read-only observer of committed DEMO signals. No callbacks in the order path."""
from collections import defaultdict
from datetime import timedelta
from time import monotonic, sleep

from django.db import close_old_connections
from django.utils import timezone

from . import engine, quotes
from .models import CopyControl, CopyLink, CopyLeg
from ..models import LotExecutionEvent

INTERVAL = .25


def demand():
    books, symbols = defaultdict(set), set()
    for account, book, sizes in CopyLink.objects.filter(active=True).values_list(
            "source__account", "book_id", "sizes"):
        books[account].add(book)
        symbols.update(sizes)
    open_legs = list(CopyLeg.objects.filter(state="open").values_list("link__book_id", "symbol"))
    ids = {book for book, _ in open_legs}
    symbols.update(symbol for _, symbol in open_legs)
    for group in books.values():
        ids.update(group)
    return books, ids, symbols.intersection(quotes.SYMBOLS)


def signals(accounts, since):
    # The account/time index bounds the fast path. A regular full scan also
    # handles out-of-order commits, pauses, partial exits and process restarts.
    return set(LotExecutionEvent.objects.filter(account_id__in=accounts,
               account__account_type="DEMO", account__currency="USD",
               created_at__gte=since).values_list("pk", "account_id"))


def run():
    previous, renewed = set(), 0
    while True:
        close_old_connections()
        accounts, ids, symbols = demand()
        started = monotonic()
        if symbols and (symbols != previous or started >= renewed):
            if quotes.renew(symbols):
                previous, renewed = symbols, started + 10
        # Read the cursor before reconciliation so commits during the scan
        # are still picked up by the next fast pass.
        since = timezone.now() - timedelta(seconds=2)
        seen = signals(accounts, since) if accounts else set()
        failures = engine.sync_books(ids)
        CopyControl.objects.update_or_create(pk=1, defaults={"heartbeat": timezone.now(), "faults": failures})
        if not ids:
            sleep(2)
            continue
        until = started + 1
        while monotonic() < until:
            sleep(min(INTERVAL, max(0, until - monotonic())))
            if not accounts or monotonic() >= until:
                break
            fresh = signals(accounts, since) - seen
            if fresh:
                seen.update(fresh)
                target = set().union(*(accounts[account] for _, account in fresh))
                if engine.sync_books(target):
                    break
        # Bound the load if a book set already needs a full second to process.
        if monotonic() - started > 1.1:
            sleep(INTERVAL)
