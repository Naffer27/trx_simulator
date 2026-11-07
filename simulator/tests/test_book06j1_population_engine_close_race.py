"""
BOOK-06j.1 — Trade Data Integrity Audit.

TEMPORARY reproduction test, NOT a permanent regression fixture (left
untracked per the audit's own instructions — this file demonstrates a
defect, it does not fix it). Reproduces, under genuine multi-threaded
DB contention (same pattern already established in
test_atomic_guard_lock_order.py — TransactionTestCase, real threads,
threading.Barrier, retry-on-SQLITE_LOCKED), that
population_engine.py::SimulatedTrader._close_position() can create MORE
THAN ONE Trade for the SAME Position when two calls race on it.

Root cause (read from code, confirmed here empirically): unlike
TradingConsumer._db_close_position_atomic() and
tasks._close_position_sync() — which both lock Position with
select_for_update() AFTER locking TradingAccount, and explicitly check
`if pos is None: return already_closed=True` before creating a Trade —
_close_position() only locks TradingAccount. It never re-reads or locks
the Position row inside its transaction.atomic() block; it trusts the
`pos` object handed to it by the caller (a stale, pre-lock snapshot from
_tick()'s own `Position.objects.filter(...)` read) and unconditionally
calls Trade.objects.create() from that snapshot's cached field values,
then `Position.objects.filter(id=pos.id).delete()` — a delete that is
silently a no-op if the row is already gone, but by then the duplicate
Trade already exists.

This is NOT the TradingConsumer/tasks.py real trading path — those are
separately verified safe in docs/... (see
CloseVersusDaemonConcurrencyTests in test_atomic_guard_lock_order.py,
re-run fresh as part of this same audit, 0 duplicates). This file is
scoped exclusively to population_engine.py's synthetic/demo data
generator (wired to `python manage.py populate_broker`), which is a
DIFFERENT, independent implementation of "close a position" than the
two real trading paths.

Uses only disposable CHALLENGE-type test accounts created via
make_account() — never account 51, never any real/pre-existing account,
never production data.
"""
import random
import threading
import time
from decimal import Decimal

from django.db import connection
from django.db.utils import OperationalError
from django.test import TransactionTestCase

from market_data.feeds import get_feed_manager
from simulator.models import Position, Trade
from simulator.population_engine import SimulatedTrader

from .factories import make_account, make_position


def _seed_price(symbol, price):
    feed = get_feed_manager()
    with feed._lock:
        feed._prices[symbol] = price
        feed._bids[symbol] = price
        feed._asks[symbol] = price
        feed._price_ts[symbol] = time.time()


def _clear_price(symbol):
    feed = get_feed_manager()
    with feed._lock:
        feed._prices.pop(symbol, None)
        feed._bids.pop(symbol, None)
        feed._asks.pop(symbol, None)
        feed._price_ts.pop(symbol, None)


def _run_locked_retry(fn, barrier, results, index, max_retries=40):
    """Same helper as test_atomic_guard_lock_order.py::_run_locked_retry
    — duplicated locally rather than imported to keep this temporary
    reproduction file fully self-contained and easy to delete."""
    with connection.cursor() as cur:
        cur.execute("PRAGMA busy_timeout = 30000;")
    barrier.wait(timeout=5)
    attempt = 0
    try:
        while True:
            attempt += 1
            try:
                results[index] = fn()
                return
            except OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt >= max_retries:
                    raise
                time.sleep(random.uniform(0.005, 0.03))
    finally:
        connection.close()


class PopulationEngineCloseRaceReproductionTests(TransactionTestCase):
    """Demonstrates (does not fix) that two concurrent calls to
    SimulatedTrader._close_position() targeting the SAME Position row
    can both succeed, producing 2 Trade rows for 1 real economic close.
    """

    def test_two_concurrent_close_position_calls_on_same_position(self):
        _seed_price("EUR/USD", 1.1000)
        self.addCleanup(_clear_price, "EUR/USD")

        account = make_account(balance=Decimal("100000"))
        pos = make_position(account, symbol="EUR/USD", side="BUY",
                             qty=Decimal("1.0"), avg_price=Decimal("1.1000"))

        # Two independent SimulatedTrader instances for the SAME
        # account_id — same account, same target Position — mirrors the
        # only realistic way this race could occur in practice (two
        # scheduler threads ever pointed at the same account), not a
        # fabricated scenario.
        trader_a = SimulatedTrader(account.id, "NORMAL")
        trader_b = SimulatedTrader(account.id, "NORMAL")

        n = 2
        barrier = threading.Barrier(n)
        results = [None] * n

        def _close_a():
            trader_a._close_position(account, pos)
            return "a-done"

        def _close_b():
            # Both threads race on the SAME pre-lock `pos` snapshot —
            # exactly what _tick() would hand to _close_position() if
            # two scheduler passes both selected this position before
            # either committed.
            trader_b._close_position(account, pos)
            return "b-done"

        threads = [
            threading.Thread(target=_run_locked_retry, args=(_close_a, barrier, results, 0)),
            threading.Thread(target=_run_locked_retry, args=(_close_b, barrier, results, 1)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertIsNotNone(results[0], "close_a did not complete — possible deadlock")
        self.assertIsNotNone(results[1], "close_b did not complete — possible deadlock")

        trade_count = Trade.objects.filter(account=account).count()
        position_count = Position.objects.filter(account=account).count()

        print(
            f"\n[BOOK-06j.1 REPRODUCTION] Trade rows created for 1 Position: "
            f"{trade_count} (expected 1 if safe) — Position rows remaining: {position_count}"
        )

        # NOT asserting ==1 here on purpose: this file's job is to REPORT
        # what happens, not to encode "correct" behavior as a passing
        # assertion — the defect this reproduces, if it reproduces, is
        # exactly trade_count > 1. Left as an observation, not a pass/fail
        # gate, per the audit's "no inventar un fix" instruction.
        self.result_trade_count = trade_count
