"""Only disposable Django test data, with no feed, LP or external accounts."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from threading import Barrier
import time
from unittest.mock import patch

from django.db import connection, connections
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.test.utils import CaptureQueriesContext

from simulator import hedge_demo as desk
from simulator.exposure_engine import compute_live_analytics, save_snapshot
from simulator.hedge_prices import Mark, valid
from simulator.models import (BrokerSnapshot, HedgeDesk, HedgeEvent, LedgerEntry, Position,
                              Trade, TraderScore, TradingAccount, RoutingDecision)
from simulator.ops_book_flow import build_book_flow
from .factories import make_account, make_position, make_user
from .staff_session import confirm_staff_session, staff_session
from .test_book06i_canary_preconditions_e2e import _provider, _consumer, _first_error, _run, _seed_price, _clear_price


@override_settings(REDIS_URL="")
class Rehearsal(TransactionTestCase):
    def setUp(self):
        self.user = make_user(is_staff=True, is_superuser=True)
        self.url = reverse("admin:simulator_hedge_demo")
        self.quotes = {"BTCUSD": D(60000), "ETHUSD": D(3000), "USD/JPY": D(150), "XAU/USD": D(2400)}

        def quotes(symbols):
            return {s: Mark(v, v, time.time()) for s, v in self.quotes.items() if s in symbols}
        for target, cb in [("simulator.hedge_demo.tradable", lambda s: True),
                           ("simulator.hedge_demo.marks", quotes), ("simulator.exposure_engine.marks", quotes)]:
            stub = patch(target, cb)
            stub.start()
            self.addCleanup(stub.stop)

    def pos(self, qty="1", side="BUY", symbol="BTCUSD", kind="DEMO"):
        a = make_account(account_type=kind, tier=None, balance=D("100000"))
        return make_position(a, symbol, side, D(qty), self.quotes[symbol])

    def rule(self, sym="BTCUSD", cap=100000, pct=100, limit=0, scenario="full", active=True):
        v = HedgeDesk.objects.first() or HedgeDesk()
        d = desk.configure(self.user, v.revision, "rule", symbol=sym, percent=pct, limit=limit,
                           scenario=scenario, capacity=cap)
        if active and d.paused:
            d = desk.configure(self.user, d.revision, "resume")
        return d

    def test_scope_and_zero_net(self):
        self.pos()
        self.pos(side="SELL", kind="STANDARD")
        self.pos(kind="FUNDED")
        self.assertEqual(compute_live_analytics()["net_exposure_usd"], 60000)
        self.assertEqual(compute_live_analytics("real")["net_exposure_usd"], -60000)
        with self.assertRaises(ValueError):
            compute_live_analytics("all")
        self.rule()
        self.assertEqual(D(desk.tick()["used"]), 60000)

    def test_jpy_usd(self):
        self.pos(symbol="USD/JPY")
        self.rule("USD/JPY")
        self.assertEqual(compute_live_analytics()["total_long_usd"], 100000)
        self.assertEqual(D(desk.tick()["used"]), 100000)

    def test_incomplete_valuation(self):
        self.pos()
        self.quotes.clear()
        self.assertEqual(compute_live_analytics()["unpriced"], ["BTCUSD"])
        with self.assertRaises(ValueError):
            save_snapshot()
        self.assertFalse(BrokerSnapshot.objects.exists())
        self.rule()
        self.assertTrue(desk.tick()["alert"])
        self.assertFalse(HedgeEvent.objects.filter(action="FIX").exists())

    def test_expired_and_synthetic(self):
        for shift, source in [(-3600, "live"), (120, "live"), (0, "sim"), (0, "unknown")]:
            self.assertIsNone(valid("BTCUSD", 60000, 60001, source, time.time()+shift))
        self.assertEqual(valid("BTCUSD", 60000, 60001, "test", time.time()).mid, D("60000.5"))

    def test_two_profiles_and_snapshot(self):
        for route in ["INTERNAL", "HEDGE_CANDIDATE"]:
            TraderScore.objects.create(account=self.pos().account, trader_class="NORMAL", routing_profile=route)
        s = save_snapshot()
        self.assertEqual(s.class_exposures.count(), 2)
        self.assertEqual(s.hedge_candidate_usd, 60000)
        self.assertEqual(s.internal_exposure_usd, 60000)
        self.assertEqual(s.risk_scope, "demo")

    def test_no_trade_effect(self):
        self.pos()
        self.rule()
        original = list(TradingAccount.objects.values())
        with CaptureQueriesContext(connection) as sql:
            desk.tick()
        for q in sql:
            raw = q["sql"].strip().lower()
            if raw.startswith(("insert", "delete", "update")):
                self.assertIn("simulator_hedge", raw)
            self.assertNotIn("for update of simulator_tradingaccount", raw)
        self.assertEqual(original, list(TradingAccount.objects.values()))
        self.assertFalse(Trade.objects.exists())
        self.assertFalse(LedgerEntry.objects.exists())

    def test_natural_net_and_flat(self):
        self.pos()
        self.pos(side="SELL")
        self.rule()
        self.assertEqual(D(desk.tick()["used"]), 0)
        self.assertFalse(HedgeEvent.objects.filter(action="FIX").exists())

    def test_excess(self):
        self.pos()
        self.rule(limit=24000, pct=50)
        r = desk.tick()["rows"][0]
        self.assertEqual(D(r["lots"]), D(".3"))
        self.assertEqual(D(r["residual"]), 42000)

    def test_joint_capacity(self):
        self.pos(".1")
        self.pos(".1")
        self.pos("2", symbol="ETHUSD")
        self.rule(cap=9000)
        self.rule("ETHUSD", cap=9000)
        rep = desk.tick()
        self.assertTrue(rep["alert"])
        self.assertLessEqual(D(rep["used"]), 9000)
        self.assertEqual(D(rep["rows"][0]["lots"]), D(".15"))
        self.assertEqual(D(rep["rows"][1]["lots"]), 0)

    def test_cap_reduction(self):
        self.pos()
        self.rule()
        self.assertEqual(D(desk.tick()["used"]), 60000)
        self.rule(cap=30000)
        self.assertEqual(D(desk.tick()["used"]), 30000)
        self.assertEqual(D(desk.tick()["used"]), 30000)
        self.assertEqual(HedgeEvent.objects.filter(action="FIX").count(), 2)

    def test_shared_quote(self):
        from simulator.hedge_prices import marks
        import json
        with override_settings(REDIS_URL="redis://unused"), patch("redis.from_url") as connect:
            client = connect.return_value.__enter__.return_value
            client.mget.return_value = [json.dumps(dict(bid=60000, ask=60001,
                                                         source="test", time=time.time()))]
            self.assertIn("BTCUSD", marks({"BTCUSD"}))
            client.mget.return_value = [json.dumps(dict(bid=60000, ask=60001,
                                                         source="test", time=time.time()-60))]
            self.assertFalse(marks({"BTCUSD"}))

    def test_release_before_new_orders(self):
        p = self.pos(".1")
        self.rule(cap=6000)
        self.rule("ETHUSD", cap=6000)
        desk.tick()
        self.pos("2", symbol="ETHUSD")
        p.delete()
        report = desk.tick()
        self.assertEqual([D(r["lots"]) for r in report["rows"]], [0, 2])

    def test_closed_market(self):
        self.rule()
        self.pos()
        with patch("simulator.hedge_demo.tradable", return_value=False):
            self.assertTrue(desk.tick()["alert"])
        self.assertFalse(HedgeEvent.objects.filter(action="FIX").exists())

    def test_missing_holding_blocks_increase(self):
        self.rule()
        self.pos(".1")
        desk.tick()
        self.rule("ETHUSD")
        self.pos("2", symbol="ETHUSD")
        del self.quotes["BTCUSD"]
        r = desk.tick()
        self.assertIsNone(r["used"])
        self.assertEqual(D(r["rows"][1]["lots"]), 0)

    def test_reversal_first_flattens(self):
        p = self.pos()
        self.rule()
        self.assertEqual(D(desk.tick()["rows"][0]["lots"]), 1)
        p.side = "SELL"
        p.save()
        self.assertEqual(D(desk.tick()["rows"][0]["lots"]), 0)
        self.assertEqual(D(desk.tick()["rows"][0]["lots"]), -1)
        self.rule(pct=0)
        self.assertEqual(D(desk.tick()["used"]), 0)

    def test_restart_and_duplicate(self):
        self.pos()
        self.rule(scenario="duplicate")
        for _ in range(3):
            desk.tick()
        self.assertEqual(HedgeEvent.objects.get(action="FIX").detail["duplicates"], 1)

    def test_recover(self):
        self.pos()
        self.rule(scenario="recover")
        self.assertEqual(D(desk.tick()["used"]), 60000)
        self.assertEqual(HedgeEvent.objects.get(action="FIX").detail["recovered"], 1)

    def test_not_resent(self):
        self.pos()
        self.rule(scenario="offline")
        for _ in range(2):
            self.assertTrue(desk.tick()["uncertain"])
        order_id = HedgeEvent.objects.get(action="FIX").detail["order_id"]
        with self.assertRaises(ValueError):
            desk.reconcile(self.user, "BTCUSD", order_id)
        desk.configure(self.user, 0, "pause")
        desk.reconcile(self.user, "BTCUSD", order_id)
        with self.assertRaises(ValueError):
            desk.reconcile(self.user, "BTCUSD", order_id)
        self.rule(scenario="full")
        self.assertEqual(D(desk.tick()["used"]), 60000)

    def test_partial(self):
        self.pos()
        self.rule(scenario="partial")
        self.assertEqual(D(desk.tick()["rows"][0]["lots"]), D(".5"))
        self.assertTrue(desk.tick()["alert"])
        self.assertEqual(HedgeEvent.objects.filter(action="FIX").count(), 1)

    def test_rejection(self):
        self.pos()
        self.rule(scenario="reject")
        self.assertTrue(desk.tick()["alert"])
        self.assertTrue(desk.tick()["alert"])
        self.assertEqual(HedgeEvent.objects.filter(action="FIX").count(), 1)

    def test_rollback(self):
        self.pos()
        self.rule()
        with patch.object(HedgeDesk, "save", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                desk.tick()
        self.assertFalse(HedgeEvent.objects.filter(action="FIX").exists())
        self.assertFalse(HedgeDesk.objects.get().inventory)

    def test_pause_revision(self):
        self.assertIsNone(desk.tick())
        self.assertFalse(HedgeDesk.objects.exists())
        d = self.rule(active=False)
        self.assertIsNone(desk.tick())
        with self.assertRaises(ValueError):
            desk.configure(self.user, d.revision-1, "resume")
        self.assertIsNone(desk.tick())

    @override_settings(STAFF_ACCESS_ENFORCED=True)
    def test_access(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        staff_session(self.client, self.user, verified=False)
        self.assertRedirects(self.client.get(self.url), reverse("simulator:totp_verify"),
                             fetch_redirect_response=False)
        self.assertEqual(self.client.post(self.url, {}).status_code, 403)
        confirm_staff_session(self.client)
        self.assertContains(self.client.get(self.url), "Guardar regla")
        self.assertFalse(HedgeDesk.objects.exists())
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.url, {}).status_code, 403)
        data = dict(action="rule", symbol="BTCUSD", percent=50, limit=10000,
                    capacity=50000, scenario="full", revision=0)
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.assertContains(self.client.get(self.url), "BTCUSD")
        self.assertTrue(HedgeDesk.objects.get().paused)
        self.assertEqual(self.client.get(reverse("admin:broker_take_snapshot")).status_code, 405)
        self.assertEqual(self.client.get(reverse("admin:broker_live_analytics")+"?scope=all").status_code, 403)

    def test_concurrent(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row locks")
        self.pos()
        self.rule()
        ready = Barrier(2)
        def run():
            try:
                ready.wait(10)
                return desk.tick()["used"]
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual([D(x) for x in pool.map(lambda _: run(), range(2))], [60000]*2)
        self.assertEqual(HedgeEvent.objects.filter(action="FIX").count(), 1)

    @override_settings(ROUTING_ENGINE_ENABLED=True, LIQUIDITY_ENGINE_ENABLED=True,
                       DEALING_DESK_EXPOSURE_ENABLED=False)
    def candidate_count(self, second):
        _provider(capacity="9000")
        self.addCleanup(_clear_price, "BTCUSD")
        _seed_price("BTCUSD", 60000.)
        for side in ("buy", second):
            account = make_account(account_type="DEMO", tier=None, balance=D("100000"))
            TraderScore.objects.create(account=account, routing_profile="HEDGE_CANDIDATE")
            consumer = _consumer(account.pk)
            consumer.account["account_type"] = "DEMO"
            _run(consumer._order_new({"symbol":"BTCUSD", "side":side, "qty":0.1}))
            self.assertIsNone(_first_error(consumer))
        result = build_book_flow()
        self.assertEqual(result["liquidity"]["candidates"], 2)
        self.assertFalse(RoutingDecision.objects.exclude(book="INTERNAL").exists())
        return result["hedges_simulated"]

    def test_opposed_candidate_count(self):
        self.assertEqual(self.candidate_count("sell"), 0)

    def test_same_side_capacity(self):
        self.assertEqual(self.candidate_count("buy"), 1)
