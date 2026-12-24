"""Isolated FIX tests. No network, real customer data or provider credentials."""
from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from market_data.expansion_catalog import conversion_dependency
from simulator.demo_terms import DEMO_SYMBOLS
from simulator.fix44 import Loopback, Message, ProtocolError, Session, Stream, encode
from simulator.fix_rehearsal import FictionalVenue, Order, SCENARIOS, run
from simulator.fix_admin import SUMMARY, LabForm, exercise
from simulator.models import LiquidityInstrumentRule, LiquidityProvider, OwnerRoot
from simulator.tests.factories import make_user

DEFAULT = dict(symbol="EUR/USD", qty="1", side="BUY", price="1.10", scenario="recover")


class SessionTests(SimpleTestCase):
    def test_fragmentation_and_concatenation(self):
        wire = encode([(35, "0")])
        self.assertEqual(wire[:16], b"8=FIX.4.4\x019=5\x0135")
        self.assertEqual(int(wire[-4:-1]), sum(wire[:-7]) % 256)
        for cut in range(len(wire)):
            reader = Stream()
            self.assertEqual(reader.feed(wire[:cut]), [])
            self.assertEqual(reader.feed(wire[cut:]+wire), [((35, "0"),)]*2)
            self.assertFalse(reader.buffer)

    def test_bad_frames(self):
        raw = encode([(35,"A"), (98,0), (108,30)])
        for case in (raw.replace(b"4.4", b"4.2"), raw.replace(b"35=A", b"35=Z"),
                     raw.replace(b"9=17", b"9=16"), b"8=FIX.4.4\x019=9999\x01"):
            with self.subTest(frame=case), self.assertRaises(ProtocolError):
                Stream().feed(case)

    def test_soh_injection_and_oversize(self):
        for value in ("A\x011=REAL", "", "x"*129, "español"):
            with self.assertRaises(ProtocolError):
                encode([(35,value)])

    def test_logon_heartbeat_and_logout(self):
        link = Loopback()
        with self.assertRaises(ProtocolError):
            link.client.send("D")
        link.login()
        self.assertTrue(link.client.connected and link.venue.connected)
        link.logout()
        self.assertFalse(link.client.connected or link.venue.connected)
        self.assertEqual([row[2] for row in link.trace], list("AA1055"))

    def test_bad_peer_and_bad_logon_rejected(self):
        link = Loopback()
        for sender, interval in [("OTHER", 30), ("MB_DEMO", 0)]:
            wire = Session(sender, "LP_TEST").send("A", [(98,0), (108,interval)])
            with self.assertRaises(ProtocolError):
                link.venue.accept(Stream().feed(wire)[0])
            self.assertEqual(link.venue.next_in, 1)

    def test_gapfill_for_skipped_admin_message(self):
        link = Loopback()
        link.login()
        link.exchange(link.venue, "0", drop=True)
        link.exchange(link.venue, "0")
        self.assertEqual(link.gaps, 1)
        self.assertIn("4", [x[2] for x in link.trace])
        self.assertFalse(link.recovered)
        self.assertEqual(link.client.next_in, link.venue.next_out)

    def test_bad_sequence_stops(self):
        link = Loopback()
        link.login()
        wire = link.venue.send("0")
        link.deliver(link.venue, wire)
        with self.assertRaises(ProtocolError):
            link.deliver(link.venue, wire)
        with self.assertRaises(ProtocolError):
            list(link.venue.resend(Message("2", 9, ((7,"4"), (16,"5")))))

    def test_replay_must_match_original(self):
        link = Loopback()
        link.login()
        link.exchange(link.venue, "8", [(17,"T1")])
        seq = link.venue.next_out-1
        request = Message("2", 3, ((7,str(seq)), (16,"0")))
        self.assertIsNone(link.deliver(link.venue, next(link.venue.resend(request))))
        kind, _, ts = link.venue.journal[seq]
        link.venue.journal[seq] = (kind, [(17,"alterado")], ts)
        with self.assertRaises(ProtocolError):
            link.deliver(link.venue, next(link.venue.resend(request)))


class ExecutionTests(SimpleTestCase):
    def simulate(self, scenario, **override):
        args = dict(symbol="XAU/USD", side="SELL", lots=D("1.25"), contract=D(100),
                    bid=D(2300), ask=D("2300.2"), scenario=scenario)
        return run(**dict(args, **override))

    def test_reports_and_limits(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario):
                r = self.simulate(scenario, partial=D(".4") if scenario=="partial" else None)
                self.assertEqual(r["units"], 125)
                self.assertEqual(r["filled"]+r["remaining"], D("1.25"))
                self.assertEqual(r["filled"], {"reject":0, "partial":D(".4"), "offline":0}.get(scenario,D("1.25")))
                self.assertEqual(r["confirmed"], scenario!="offline")
                self.assertEqual(r["duplicates"], int(scenario=="duplicate"))
                self.assertEqual(r["recovered"], int(scenario=="recover"))
                self.assertEqual(sum(row[2]=="D" for row in r["trace"]), 1)
                self.assertEqual(r["price"], D(2300))

    def test_invalid_snapshot_and_partial(self):
        for params in ({"bid":D(2400)}, {"ask":D(0)}, {"side":"x"}, {"contract":D(0)}):
            with self.assertRaises(ProtocolError):
                self.simulate("full", **params)
        for qty in (None, D(-1), D(0), D(2)):
            with self.assertRaises(ProtocolError):
                self.simulate("partial", partial=qty)

    def test_same_execution_id_different_data(self):
        o = Order("A","EUR/USD","1",D(1),D(2))
        v = FictionalVenue("EUR/USD",D(1),D(2))
        msg = Message("D",1,((11,"A"),(55,"EUR/USD"),(54,"1"),(60,"test"),(38,"1"),(40,"1")))
        v.accept(msg)
        with self.assertRaises(ProtocolError):
            v.accept(msg)
        def report(state, cum):
            return Message("8",1,tuple((k,str(x)) for k,x in v.report(state,D(cum))))
        o.apply(report("0",0))
        full = report("2",1)
        def altered(**kw):
            return replace(full,fields=tuple((k,kw.get(str(k),val)) for k,val in full.fields))
        for tag in (11,37,55,54,38,39,14,151,31,32,6):
            with self.assertRaises(ProtocolError):
                o.apply(altered(**{str(tag):"3"}))
        self.assertEqual(o.cum,0)
        self.assertTrue(o.apply(full))
        self.assertFalse(o.apply(full))
        with self.assertRaises(ProtocolError):
            o.apply(altered(**{"14":"0"}))
        self.assertEqual(o.cum,1)

    def test_all_symbols_and_both_sides(self):
        self.assertEqual(len(DEMO_SYMBOLS),38)
        for symbol in sorted(DEMO_SYMBOLS):
            for side in ("BUY","SELL"):
                with self.subTest(symbol=symbol, side=side):
                    price={"BTCUSD":"50000", "ETHUSD":"2600", "BCHUSD":"310"}.get(symbol,"1.1")
                    args=dict(DEFAULT, symbol=symbol, side=side, qty="0.1", price=price)
                    if conversion_dependency(symbol):
                        args["rate"]="1.2"
                    form=LabForm(args)
                    self.assertTrue(form.is_valid(),form.errors)
                    r=exercise(form.cleaned_data)
                    self.assertEqual(r["price"],D(price))
                    self.assertEqual(r["filled"],D(".1"))
                    self.assertEqual((r["recovered"],r["gaps"]),(1,1))

    def test_cross_rejects_missing_conversion(self):
        self.assertFalse(LabForm(dict(DEFAULT,symbol="EUR/JPY")).is_valid())
        self.assertFalse(LabForm(dict(DEFAULT,rate="2")).is_valid())
        self.assertFalse(LabForm(dict(DEFAULT,scenario="partial")).is_valid())
        self.assertFalse(LabForm(dict(DEFAULT,symbol="OTHER")).is_valid())
        self.assertFalse(LabForm(dict(DEFAULT,contract=100,configured=True)).is_valid())
        self.assertFalse(LabForm(dict(DEFAULT,scenario="live")).is_valid())


class AccessTests(TestCase):
    def setUp(self):
        cache.delete(SUMMARY)
        self.addCleanup(cache.delete, SUMMARY)
        self.url = reverse("admin:simulator_fix_rehearsal")
        self.staff = make_user(is_staff=True, is_superuser=True)
        self.client.force_login(self.staff)

    def test_access_and_csrf(self):
        self.assertContains(self.client.get(reverse("admin:simulator_liquidityprovider_changelist")), self.url)
        self.assertEqual(Client().get(self.url).status_code,302)
        self.assertEqual(self.client.put(self.url).status_code,405)
        csrf=Client(enforce_csrf_checks=True)
        csrf.force_login(self.staff)
        self.assertEqual(csrf.post(self.url,DEFAULT).status_code,403)
        self.client.force_login(make_user(is_staff=True))
        self.assertEqual(self.client.post(self.url,DEFAULT).status_code,403)
        self.assertIsNone(cache.get(SUMMARY))

    def test_no_writes_or_external_orders(self):
        with CaptureQueriesContext(connection) as queries:
            for scenario in SCENARIOS:
                data = dict(DEFAULT, scenario=scenario)
                if scenario=="partial":
                    data["filled"]="0.3"
                response=self.client.post(self.url,data)
                self.assertContains(response,"Ver mensajes FIX")
                self.assertEqual(response.context["result"]["scenario"],scenario)
                self.assertNotIn("order_id",cache.get(SUMMARY))
        self.assertFalse(any(q['sql'].lstrip().upper().startswith(('UPDATE ','DELETE ','INSERT ')) for q in queries))

    def test_low_price_and_unresolved_order(self):
        bad = self.client.post(self.url, dict(DEFAULT, symbol="BTCUSD", price="1.1"))
        self.assertIsNone(bad.context["result"])
        self.assertIsNone(cache.get(SUMMARY))
        r = self.client.post(self.url, dict(DEFAULT, scenario="offline")).context["result"]
        self.assertFalse(r["confirmed"])
        self.assertIsNone(r["cost"])

    def test_configured_rules(self):
        params=dict(DEFAULT,configured="on")
        self.assertIsNone(self.client.post(self.url,params).context["result"])
        lp = LiquidityProvider.objects.create(name="Reglas DEMO", enabled=True, symbols_covered=["EURUSD"],
                                              max_capacity_usd=200000)
        rule = LiquidityInstrumentRule.objects.create(provider=lp, symbol="EUR/USD",enabled=True,
            min_lots=D(".5"),step_lots=D(".5"),max_lots=2,capacity_usd=120000,spread_pips=1,commission_usd=3)
        r=self.client.post(self.url,params).context["result"]
        self.assertEqual(r["provider"],lp.name)
        self.assertEqual(r["cost"],13)
        self.assertIsNone(self.client.post(self.url,dict(params,qty=".8")).context["result"])
        rule.enabled=False
        rule.save()
        self.assertIsNone(self.client.post(self.url,params).context["result"])

    def test_ops_and_metrics_only_in_demo(self):
        OwnerRoot.objects.create(user=self.staff,established_by="test")
        self.client.post(self.url,DEFAULT)
        for name in ("ops_panel","crm_metrics"):
            url=reverse("simulator:"+name)
            self.assertContains(self.client.get(url,{"account_scope":"demo"}),"Informes recuperados 1")
            self.assertNotContains(self.client.get(url,{"account_scope":"real"}),"Prueba aislada")

    def test_cache_failure_is_not_an_execution(self):
        with patch("simulator.fix_admin.cache.set",side_effect=ValueError):
            self.assertContains(self.client.post(self.url, DEFAULT), "no se pudo compartir")
