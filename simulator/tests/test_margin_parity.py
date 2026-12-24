"""Practice margin boundaries, settlement conservation and concurrent closes."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from threading import Barrier
from unittest import skipUnless
from unittest.mock import AsyncMock, patch

from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.test import TransactionTestCase

from simulator import margin_policy
from simulator.broker_audit import close_reason_event_type
from simulator.models import AccountProduct, BrokerLedger, LedgerEntry, Position, Trade
from simulator.tasks import _compute_offline_equity_margin
from .factories import make_account, make_position, make_user
from .test_balance_negative_guard import _close
from .test_close_path_concurrency_parity import _consumer, _pos_entry, _run
from .test_daemon_scan import _scan, _eur_prices


class PracticeRisk(TransactionTestCase):
    def setUp(self):
        self.user = make_user()

    def pair(self, amount=100, limit=70, kind="DEMO", qty="0.10"):
        account = make_account(user=self.user, balance=D(str(amount)), account_type=kind,
                               stopout_level_snapshot=limit, margin_call_level_snapshot=100)
        position = make_position(account=account, qty=D(qty))
        return account, position

    def chart(self, account, position):
        c = _consumer(account.pk, float(account.balance), [_pos_entry(position)],
                      account_type=account.account_type)
        c.account["stopout_level"] = _run(c._db_read_account(account.pk))["stopout_level"]
        c._has_closed_positions = lambda: False
        c._last_db_sync = 10**12
        return c

    def test_thresholds_online_and_offline(self):
        for limit, level in [(70,60),(70,70),(70,69.99),(70,49),(50,60),(50,50),
                             (40,45),(None,60),(None,49),(58.33,58.33),(58.33,58.32)]:
            with self.subTest(limit=limit, level=level):
                a, p = self.pair(D(str(level))*11, limit, qty="0.5")
                equity, used, _, _ = _compute_offline_equity_margin([p], {"EUR/USD": (1.1,1.1)}, a)
                self.assertAlmostEqual(used, 1100)
                c = self.chart(a, p)
                c._do_retail_liquidation = AsyncMock()
                _run(c._recalc_account_and_push())
                self.assertAlmostEqual(c.account["equity"], equity)
                self.assertAlmostEqual(c.account["margin_used"], used)
                expected = int(level < (limit or 50))
                self.assertEqual(c._do_retail_liquidation.await_count, expected)
                with patch("simulator.tasks._read_cached_price", side_effect=_eur_prices(1.1,1.1)):
                    result = _scan()
                self.assertEqual(result["closed"], expected)
                self.assertEqual(Trade.objects.filter(account=a).count(), expected)
                if expected:
                    e = LedgerEntry.objects.get(account=a,event_type=LedgerEntry.EV_REALIZED)
                    self.assertEqual(e.meta["reason"], "daemon_stopout")
                    self.assertEqual(close_reason_event_type(e.meta["reason"]), close_reason_event_type("stopout"))
                    a.refresh_from_db()
                    self.assertEqual(a.status, "Activo")
                Position.objects.filter(account=a).delete()

    def test_no_incomplete_mark(self):
        for quote in ((None,None), (0,0), (1.1,1.0), (float("nan"), 1.1)):
            a, p = self.pair()
            with patch("simulator.tasks._read_cached_price", return_value=quote):
                self.assertEqual(_scan()["closed"], 0)
            self.assertTrue(Position.objects.filter(pk=p.pk).exists())

    def test_margin_conversion_unavailable_skips_liquidation(self):
        a, p = self.pair()
        with patch("simulator.tasks._read_cached_price", return_value=(1.1,1.1)), \
                patch("simulator.pnl_engine.calculate_required_margin", return_value=(None, "missing")):
            self.assertEqual(_scan()["closed"], 0)
        self.assertTrue(Position.objects.filter(pk=p.pk).exists())

    def test_margin_call_crossing_does_not_close(self):
        a, p = self.pair(176)
        c = self.chart(a, p)
        for balance in (220,176,176,220,176):
            c.account["balance"] = balance
            _run(c._recalc_account_and_push())
        messages = [call.args[0] for call in c.send_json.await_args_list]
        desktop = [m["message"] for m in messages if m["type"] == "info"]
        mobile = [m["margin_notice"] for m in messages if m.get("margin_notice")]
        self.assertEqual(desktop, ["Margin Call · 80.00% < 100%"]*2)
        self.assertEqual(mobile, desktop)
        self.assertFalse(Trade.objects.filter(account=a).exists())

    def test_scope_keeps_other_account_types(self):
        for kind in ("ECN", "STANDARD", "RETAIL", "CRYPTO", "CHALLENGE", "FUNDED", None):
            self.assertFalse(margin_policy.enabled(kind))
        for kind in ("ECN", "STANDARD", "RETAIL", "CRYPTO"):
            a, p = self.pair(132, 70, kind)
            with patch("simulator.tasks._read_cached_price", return_value=(1.1,1.1)):
                self.assertEqual(_scan()["closed"], 0)
            self.assertTrue(Position.objects.filter(pk=p.pk).exists())

    def test_validation(self):
        product = AccountProduct(name="Demo", product_type="DEMO", family="DEMO")
        product.full_clean()
        for call, stop, leverage in [(100,100,50),(70,90,50),(100,0,50),(0,50,50),(100,70,0)]:
            product.margin_call_level, product.stopout_level, product.max_leverage = D(call), D(stop), leverage
            with self.assertRaises(ValidationError):
                product.full_clean()

    def assert_settlement(self, a, deficit):
        a.refresh_from_db()
        self.assertEqual(a.balance, 0)
        trade = Trade.objects.get(account=a)
        self.assertEqual(trade.profit_loss, D("-150"))
        events = LedgerEntry.objects.filter(account=a).order_by("pk")
        running = D("100")
        for event in events:
            running += event.amount
            self.assertEqual(running, event.balance_after)
        self.assertEqual(running, a.balance)
        guard = events.get(event_type=LedgerEntry.EV_ADJUST, meta__reason="negative_balance_guard")
        self.assertEqual(guard.amount, deficit)
        other = BrokerLedger.objects.get(source_trade=trade, revenue_type=BrokerLedger.REV_ADJUSTMENT)
        self.assertEqual(other.amount, -deficit)
        self.assertEqual(other.source_ledger_id, guard.pk)
        self.assertEqual(sum(e.amount for e in BrokerLedger.objects.filter(source_trade=trade)), D("100"))

    def test_gap_daemon_and_retry(self):
        a, p = self.pair()
        _close(a,p,-150,1.085)
        _close(a,p,-150,1.085)
        self.assert_settlement(a,D(50))

    def test_gap_websocket(self):
        a, p = self.pair()
        c = self.chart(a,p)
        _run(c._db_close_position_atomic(_pos_entry(p),1.085,"stopout",-150,-50,-50))
        self.assert_settlement(a,D(50))

    def test_close_fee_part_of_shortfall(self):
        a, p = self.pair()
        with patch("simulator.crypto_runtime.close_fee", return_value=D("2.33")):
            _close(a,p,-150,1.085)
        self.assert_settlement(a,D("52.33"))

    def test_no_credit_when_exactly_zero(self):
        a, p = self.pair()
        _close(a,p,-100,1.09)
        a.refresh_from_db()
        self.assertEqual(a.balance, 0)
        self.assertFalse(BrokerLedger.objects.filter(source_account=a, revenue_type=BrokerLedger.REV_ADJUSTMENT).exists())

    def test_batch_gains_offset_losses_before_protection(self):
        a, p = self.pair()
        p.avg_price = D("1.115")
        p.save(update_fields=["avg_price"])
        make_position(account=a, avg_price=D("1.094"))
        with patch("simulator.tasks._read_cached_price", return_value=(1.1,1.1)):
            self.assertEqual(_scan()["closed"],2)
        a.refresh_from_db()
        self.assertEqual(a.balance, D("10"))
        self.assertFalse(BrokerLedger.objects.filter(source_account=a, revenue_type=BrokerLedger.REV_ADJUSTMENT).exists())

    def test_rollback_all_if_offset_fails(self):
        a,p = self.pair()
        with patch.object(BrokerLedger.objects, "create", side_effect=RuntimeError("offset failed")):
            with self.assertRaises(RuntimeError):
                _close(a,p,-150,1.085)
        a.refresh_from_db()
        self.assertEqual(a.balance,100)
        self.assertTrue(Position.objects.filter(pk=p.pk).exists())
        self.assertFalse(Trade.objects.filter(account=a).exists())
        self.assertFalse(LedgerEntry.objects.filter(account=a).exists())
        self.assertFalse(BrokerLedger.objects.filter(source_account=a).exists())

    @skipUnless(connection.vendor=="postgresql","Requires PostgreSQL row locks")
    def test_postgres_chart_and_worker_same_gap(self):
        a, p = self.pair()
        c = self.chart(a,p)
        gate = Barrier(2, timeout=10)

        def close(chart):
            try:
                gate.wait()
                if chart:
                    return _run(c._db_close_position_atomic(_pos_entry(p),1.085,"stopout",-150,-50,-50))
                return _close(a,p,-150,1.085)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(close,[True,False]))
        self.assertEqual(sum(bool(r.get("already_closed")) for r in results),1)
        self.assert_settlement(a,D(50))

    def test_admin_close_follows_same_journal(self):
        from django.urls import reverse
        a, p = self.pair()
        self.client.force_login(make_user(username="practice_desk", is_staff=True, is_superuser=True))
        response = self.client.post(reverse("admin:simulator_tradingaccount_dealing_desk", args=[a.pk]),
                                    {"action": "force_close", "price": "1.085"})
        self.assertEqual(response.status_code, 302)
        self.assert_settlement(a,D(50))

    def test_chart_closes_at_own_threshold_and_reports_stopout(self):
        a, p = self.pair(132)
        c = self.chart(a,p)
        _run(c._recalc_account_and_push())
        self.assertFalse(Position.objects.filter(pk=p.pk).exists())
        self.assertEqual(Trade.objects.filter(account=a).count(), 1)
        self.assertTrue(any(call.args[0].get("reason") == "stopout" for call in c.send_json.await_args_list))

    def test_effective_leverage_matches(self):
        a, p = self.pair(1000)
        for leverage in (1, 20, 50, 100, 500, 5000):
            a.leverage = leverage
            c = self.chart(a,p)
            c.account["leverage"] = leverage
            offline = _compute_offline_equity_margin([p], {"EUR/USD": (1.1,1.1)}, a)[1]
            self.assertAlmostEqual(offline, c._margin_used_total())
            from market_data.symbol_specs import get_spec
            self.assertAlmostEqual(offline, 11000/min(get_spec(p.symbol).max_leverage, leverage))
