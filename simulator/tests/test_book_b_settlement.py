"""Book B settlement invariants. Only test accounts opt in to the new policy."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from threading import Barrier
from unittest import skipUnless
from unittest.mock import AsyncMock, patch

from django.db import connection, connections, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse

from simulator import margin_policy
from simulator.book_b_reporting import ledger_trace
from simulator.broker_ledger import create_broker_counterparty_entry
from simulator.broker_pnl import calculate_broker_pnl
from simulator.models import BrokerLedger, LedgerEntry, Position, Trade
from .factories import make_account, make_position, make_user
from .staff_session import staff_session
from .test_balance_negative_guard import _close
from .test_close_path_concurrency_parity import _consumer, _pos_entry, _run
from .test_daemon_scan import _eur_prices, _scan

PRODUCTS = ("ECN", "RETAIL", "STANDARD", "CRYPTO")
PROFILES = ("DEMO", *PRODUCTS)


class Scope(SimpleTestCase):
    def test_default_and_invalid_policy(self):
        self.assertTrue(margin_policy.enabled("DEMO"))
        for value in (None, True, "ECN", ["ECN"], frozenset({"ECN", "FUNDED"})):
            with self.settings(BBOOK_PROTECTED_PRODUCTS=value):
                self.assertFalse(any(map(margin_policy.enabled, PRODUCTS)))
        with self.settings(BBOOK_PROTECTED_PRODUCTS=frozenset({"ECN"})):
            self.assertTrue(margin_policy.enabled("ECN"))
            for kind in ("STANDARD", "CHALLENGE", "FUNDED", "PAMM", "other", None):
                self.assertFalse(margin_policy.enabled(kind))

    def test_deployment_has_no_real_products(self):
        self.assertFalse(any(map(margin_policy.enabled, PRODUCTS)))

    def test_sort_net_of_costs(self):
        self.assertLess(margin_policy.settlement_key(1, 0, 2),
                        margin_policy.settlement_key(5, 6, 1))


@override_settings(BBOOK_PROTECTED_PRODUCTS=frozenset(PRODUCTS))
class ProtectedClose(TransactionTestCase):
    def setUp(self):
        self.user = make_user()
        staff_session(self.client, make_user(username="desk09", is_staff=True, is_superuser=True))

    def pair(self, kind, balance=100, limit=70, qty="0.10", avg="1.100"):
        a = make_account(user=self.user, account_type=kind, balance=D(balance),
                         stopout_level_snapshot=limit, margin_call_level_snapshot=100)
        return a, make_position(account=a, avg_price=D(avg), qty=D(qty))

    def chart(self, a, *positions):
        c = _consumer(a.pk, float(a.balance), [_pos_entry(p) for p in positions],
                      account_type=a.account_type)
        c.account["stopout_level"] = _run(c._db_read_account(a.pk))["stopout_level"]
        c._has_closed_positions = lambda: False
        c._last_db_sync = 10**12
        return c

    def admin_close(self, a, px):
        res = self.client.post(reverse("admin:simulator_tradingaccount_dealing_desk", args=[a.pk]),
                               {"action": "force_close", "price": str(px)})
        self.assertEqual(res.status_code, 302)

    def check_books(self, a, balance, count=1):
        a.refresh_from_db()
        self.assertEqual(a.balance, D(balance))
        self.assertFalse(Position.objects.filter(account=a).exists())
        self.assertEqual(Trade.objects.filter(account=a).count(), count)
        scope = "demo" if a.account_type == "DEMO" else "real"
        trace = ledger_trace(scope, a.pk)
        self.assertEqual(trace["final_difference"], 0)
        self.assertTrue(all(row.trace_difference == 0 for row in trace["page_obj"]))
        net = calculate_broker_pnl(account_id=a.pk, account_scope=scope)
        self.assertEqual(net.broker_net_pnl + a.balance, a.initial_balance)
        self.assertEqual(net.counterpart_entry_count, count)
        self.assertEqual(net.missing_counterpart_count, 0)

    def test_75_closes(self):
        for kind in PROFILES:
            for via in ("charts", "worker", "admin"):
                for amount in (30, 0, -30, -100, -150):
                    with self.subTest(kind=kind, via=via, pnl=amount):
                        a, p = self.pair(kind)
                        px = float(D("1.10") + D(amount) / 10000)
                        if via == "charts":
                            c = self.chart(a, p)
                            _run(c._db_close_position_atomic(
                                _pos_entry(p), px, "stopout", amount, 100+amount, 100+amount))
                        elif via == "worker":
                            _close(a, p, amount, px)
                        else:
                            self.admin_close(a, px)
                        tr = Trade.objects.get(account=a)
                        self.assertEqual(tr.profit_loss, D(amount))
                        self.check_books(a, max(100+amount, 0))
                        with transaction.atomic():
                            create_broker_counterparty_entry(tr, a, D(amount), "retry")
                        rows = BrokerLedger.objects.filter(source_trade=tr)
                        self.assertEqual(rows.filter(revenue_type=BrokerLedger.REV_COUNTERPARTY_PNL).count(), 1)
                        offsets = rows.filter(revenue_type=BrokerLedger.REV_ADJUSTMENT)
                        if amount < -100:
                            offset = offsets.get()
                            self.assertEqual(offset.amount, -50)
                            self.assertEqual(offset.source_ledger.amount, 50)
                            self.assertEqual(offset.source_ledger.meta["trade_id"], tr.pk)
                        else:
                            self.assertFalse(offsets.exists())

    def test_30_trigger_decisions(self):
        for kind in PROFILES:
            for limit, level in ((70,60), (70,70), (40,45), (50,49), (50,50), (50,60)):
                with self.subTest(kind=kind, threshold=limit, level=level):
                    a, p = self.pair(kind, 11*level, limit, "0.50")
                    c = self.chart(a, p)
                    c._do_retail_liquidation = AsyncMock()
                    _run(c._recalc_account_and_push())
                    self.assertAlmostEqual(c.account["margin_used"], 1100)
                    expected = int(level < limit)
                    self.assertEqual(c._do_retail_liquidation.await_count, expected)
                    with patch("simulator.tasks._read_cached_price", side_effect=_eur_prices(1.1,1.1)):
                        self.assertEqual(_scan()["closed"], expected)
                    self.assertEqual(Trade.objects.filter(account=a).count(), expected)
                    Position.objects.filter(account=a).delete()

    def test_30_batch_settlements(self):
        for kind in PROFILES:
            for via in ("worker", "charts", "admin"):
                for first, second in (("1.115", "1.094"), ("1.094", "1.115")):
                    with self.subTest(kind=kind, via=via, first=first):
                        a, p = self.pair(kind, avg=first)
                        q = make_position(account=a, avg_price=D(second))
                        if via == "worker":
                            with patch("simulator.tasks._read_cached_price", return_value=(1.1, 1.1)):
                                self.assertEqual(_scan()["closed"], 2)
                        elif via == "admin":
                            self.admin_close(a, "1.1")
                        else:
                            _run(self.chart(a, p, q)._do_retail_liquidation())
                        self.check_books(a, 10, count=2)
                        self.assertFalse(BrokerLedger.objects.filter(
                            source_account=a, revenue_type=BrokerLedger.REV_ADJUSTMENT).exists())

    def test_close_cost_and_retry(self):
        a, p = self.pair("ECN")
        with patch("simulator.crypto_runtime.close_fee", return_value=D("2.33")):
            _close(a, p, -150, 1.085)
            self.assertTrue(_close(a, p, -150, 1.085)["already_closed"])
        self.check_books(a, 0)
        self.assertEqual(BrokerLedger.objects.get(
            source_account=a, revenue_type=BrokerLedger.REV_ADJUSTMENT).amount, D("-52.33"))

    def test_missing_offset_rolls_back(self):
        a, p = self.pair("STANDARD")
        with patch.object(BrokerLedger.objects, "create", side_effect=RuntimeError("offset")):
            with self.assertRaises(RuntimeError):
                _close(a, p, -150, 1.085)
        a.refresh_from_db()
        self.assertEqual(a.balance, 100)
        self.assertTrue(Position.objects.filter(pk=p.pk).exists())
        self.assertFalse(Trade.objects.filter(account=a).exists())
        self.assertFalse(BrokerLedger.objects.filter(source_account=a).exists())
        self.assertFalse(LedgerEntry.objects.filter(account=a).exists())

    def test_credit_failure_never_books_an_early_loss(self):
        a, p = self.pair("ECN", avg="1.115")
        q = make_position(account=a, avg_price=D("1.094"))
        with patch("simulator.tasks._read_cached_price", return_value=(1.1, 1.1)), \
                patch("simulator.tasks._close_position_sync", return_value={"ok": False}) as close:
            self.assertEqual(_scan()["closed"], 0)
            self.assertEqual(close.call_count, 1)
        c = self.chart(a,p,q)
        c._db_close_position_atomic = AsyncMock(side_effect=RuntimeError("retry"))
        _run(c._do_retail_liquidation())
        self.assertEqual(c._db_close_position_atomic.await_count, 1)
        self.assertEqual(Position.objects.filter(account=a).count(), 2)
        with patch("simulator.tasks._read_cached_price", return_value=(1.1,1.1)):
            self.assertEqual(_scan()["closed"], 2)
        self.check_books(a, 10, count=2)

    @skipUnless(connection.vendor=="postgresql", "Requires PostgreSQL row locks")
    def test_postgresql_race_one_offset(self):
        a, p = self.pair("ECN")
        c = self.chart(a, p)
        gate = Barrier(2, timeout=10)
        def close(chart):
            try:
                gate.wait()
                if chart:
                    return _run(c._db_close_position_atomic(_pos_entry(p), 1.085, "stopout", -150, -50, -50))
                return _close(a, p, -150, 1.085)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(close, [True, False]))
        self.assertEqual(sum(bool(r.get("already_closed")) for r in results), 1)
        self.check_books(a, 0)
        self.assertEqual(BrokerLedger.objects.filter(
            source_account=a, revenue_type=BrokerLedger.REV_ADJUSTMENT).count(), 1)
