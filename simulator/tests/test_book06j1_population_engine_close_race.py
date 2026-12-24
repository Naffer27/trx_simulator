"""Two synthetic closes racing on the same position must settle once."""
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
    if connection.vendor == "sqlite":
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
                if connection.vendor != "sqlite" or "locked" not in str(exc).lower() or attempt >= max_retries:
                    raise
                time.sleep(random.uniform(0.005, 0.03))
    finally:
        connection.close()


class PopulationEngineCloseRaceReproductionTests(TransactionTestCase):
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

        self.assertEqual(trade_count, 1)
        self.assertEqual(position_count, 0)
