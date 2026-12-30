"""Regression and acceptance checks with empty isolated databases."""
from copy import deepcopy
from decimal import Decimal as D
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4
from types import SimpleNamespace
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, Client, override_settings
from django.urls import reverse
from simulator import hybrid_demo as lab
from simulator.hybrid_admin import SimulationForm
from simulator.models import (HybridRule, HybridTrial, Position, RoutingDecision, LiquidityDecision,
                              BrokerLedger, TradingAccount, Trade)
from simulator.broker_ledger import _book_mode_for_trade
from simulator.ops_book_flow import book_label, build_book_flow
from simulator.tests.factories import make_user
from .staff_session import confirm_staff_session, staff_session

DATA = dict(account='SIM-01',group='SIM-MESA',side='BUY',symbol='EUR/USD',qty='1',
            price='1.10',close_price='1.1010',scenario='full')


def data(**kw):
    form = SimulationForm({**DATA,"token":uuid4(),"baseline":0,**kw})
    assert form.is_valid(), form.errors
    return {k:v for k,v in form.cleaned_data.items() if k not in ('token','baseline')}


def rule(pct=50, scope='general', alias='', symbol='*', baseline=0, restore=None):
    return lab.publish(author=99, percent=pct, scope=scope, alias=alias,
                       symbol=symbol, baseline=baseline, restore=restore)


class RehearsalTests(TestCase):
    def test_rules(self):
        general = rule(20)
        group = rule(40,'grupo','SIM-MESA')
        acc = rule(60,'cuenta','SIM-01')
        exact = rule(100,'cuenta','SIM-01','EUR/USD')
        self.assertEqual(lab.match('SIM-01','SIM-MESA','EUR/USD'),exact)
        self.assertEqual(lab.match('SIM-01','SIM-MESA','BTCUSD'),acc)
        self.assertEqual(lab.match('SIM-02','SIM-MESA','EUR/USD'),group)
        self.assertEqual(lab.match('SIM-02','SIM-02','EUR/USD'),general)
        rule(0,'cuenta','SIM-01','EUR/USD',exact.pk,exact.pk)
        self.assertEqual(lab.match('SIM-01','SIM-MESA','EUR/USD'),acc)
        with self.assertRaises(lab.TrialError):
            rule(10,baseline=0)
        new = rule(50,baseline=general.pk)
        self.assertEqual(rule(10,baseline=new.pk,restore=new.pk).percent,20)

    def test_conservation(self):
        for pct in (0,25,50,100):
            for side in ('BUY','SELL'):
                r = lab.simulate(data(side=side),pct)
                self.assertEqual(D(r['filled']), D(pct)/100)
                self.assertEqual(D(r['b']),1-D(pct)/100)
                self.assertEqual(D(r['client']),100 if side=='BUY' else -100)
                self.assertEqual(D(r['broker'])+D(r['client']),D(r['venue_net']))
                self.assertEqual(D(r['cost']),D(40)*pct/100)
                self.assertTrue(lab.reconcile(r,r['statement']))
                bad = deepcopy(r['statement'])
                bad['closing']='2'
                with self.assertRaises(lab.TrialError):
                    lab.reconcile(r,bad)

    def test_minimum_lot_and_step(self):
        for q,p in [('0.01',50), ('0.019',0), ('1',101), ('0',100)]:
            with self.assertRaises(lab.TrialError):
                lab.split("EUR/USD",D(q),p)
        with self.assertRaises(lab.TrialError):
            lab.simulate(data(scenario="partial",filled="0.6"),50)
        with self.assertRaises(lab.TrialError):
            rule(100,'cuenta','REAL-10')

    def test_outcomes(self):
        for scenario, expected in [('reject','0'),('duplicate','0.5'),('offline','0'),('recover','0.5'),('partial','0.2')]:
            r=lab.simulate(data(scenario=scenario,filled='0.2' if scenario=='partial' else ''),50)
            self.assertEqual(D(r["filled"]),D(expected))
            self.assertEqual(D(r["pending"]),D("0.5")-D(expected))
            self.assertEqual(D(r["b"]),D("0.5"))
            self.assertEqual(D(r["residual"]),1-D(expected))
            if scenario=='offline':
                self.assertIsNone(r["broker"])
                self.assertFalse(r["confirmed"])
            if scenario=='duplicate':
                self.assertEqual(r["opening"]["duplicates"],1)

    def test_token_and_late_receipt(self):
        policy=rule()
        token=uuid4()
        payload=data(scenario="late")
        first=lab.rehearse(99,token,payload,policy.pk)
        self.assertFalse(first.result['confirmed'])
        rule(0,baseline=policy.pk)
        with patch("simulator.hybrid_demo.exercise",side_effect=AssertionError("repeat")):
            self.assertEqual(lab.rehearse(99,token,payload,policy.pk).pk,token)
            for _ in range(2):
                after=lab.recover(99,token)
                self.assertTrue(after.resolution['confirmed'])
                self.assertEqual(after.resolution['opening']['order_id'],first.result['order_id'])
            with self.assertRaises(lab.TrialError):
                lab.rehearse(99,token,data(),policy.pk)
            with self.assertRaises(lab.TrialError):
                lab.recover(1,token)
        self.assertEqual(HybridTrial.objects.count(),1)

    def test_catalogue(self):
        from market_data.expansion_catalog import conversion_dependency
        self.assertEqual(len(lab.DEMO_SYMBOLS),38)
        for symbol in sorted(lab.DEMO_SYMBOLS):
            price = {"BTCUSD":"50000","ETHUSD":"2600","BCHUSD":"310"}.get(symbol,"1.1")
            for side in ("BUY","SELL"):
                fields = dict(symbol=symbol,side=side,qty="0.2",price=price,close_price=str(D(price)+D(".01")))
                if conversion_dependency(symbol):
                    fields["rate"]="1.2"
                with self.subTest(symbol=symbol,side=side):
                    result = lab.simulate(data(**fields),50)
                    self.assertEqual(D(result["filled"]),D("0.1"))
                    self.assertTrue(lab.reconcile(result,result["statement"]))

    def test_does_not_lose_uncertain_or_conflicting_requests(self):
        p=rule()
        token=uuid4()
        with self.assertRaises(lab.TrialError):
            lab.rehearse(9,token,data(),0)
        self.assertFalse(HybridTrial.objects.exists())
        trial=lab.rehearse(9,token,data(scenario="offline"),p.pk)
        self.assertFalse(trial.result["confirmed"])
        with self.assertRaises(lab.TrialError):
            lab.recover(9,token)
        self.assertEqual(HybridTrial.objects.count(),1)

    def test_configured_provider_without_capacity(self):
        from simulator.models import LiquidityProvider
        from simulator.fix_admin import LabError
        p=LiquidityProvider.objects.create(name="Ficticio",symbols_covered=["EUR/USD"],enabled=True,
            simulated_spread_markup_pips=D("1"),max_capacity_usd=D("1000"))
        with self.assertRaises(LabError):
            lab.simulate(data(configured=True),50)
        p.max_capacity_usd=D("90000")
        p.save()
        self.assertEqual(lab.simulate(data(configured=True),50)["opening"]["provider"],p.name)

    def test_conflicting_label(self):
        route=RoutingDecision.objects.create(book='HEDGE',reason_code='TEST')
        f=build_book_flow([],unassigned=True)
        self.assertEqual((f['unconfirmed'],f['decisions_a']),(1,0))
        self.assertEqual(book_label(route.book),'Ruta sin confirmar')
        self.assertEqual(_book_mode_for_trade(SimpleNamespace(routing_decision=route)),'UNCONFIRMED')

    @override_settings(STAFF_ACCESS_ENFORCED=True)
    def test_access_and_publication(self):
        client=self.client
        url=reverse('admin:simulator_hybrid_demo')
        self.assertEqual(client.get(url).status_code,302)
        staff=make_user(is_staff=True,is_superuser=True)
        staff_session(client, staff, verified=False)
        self.assertRedirects(client.get(url), reverse("simulator:totp_verify"),
                             fetch_redirect_response=False)
        self.assertEqual(client.post(url, {}).status_code, 403)
        confirm_staff_session(client)
        self.assertContains(client.get(url),'Simular reparto')
        self.assertEqual(Client(enforce_csrf_checks=True).post(url,DATA).status_code,403)
        self.assertEqual(client.post(url,{'action':'publish','r-scope':'general','r-alias':'','r-symbol':'*',
            'r-percent':'50','r-baseline':'0'}).status_code,302)
        current=HybridRule.objects.get()
        token=uuid4()
        for _ in range(2):
            response=client.post(url,{**DATA,'baseline':current.pk,'action':'run','token':token},follow=True)
            self.assertContains(response,'Conciliado con el extracto ficticio')
        self.assertEqual(HybridTrial.objects.count(),1)
        self.assertEqual(client.post(url,{'action':'undo','key':current.pk}).status_code,302)
        self.assertIsNone(lab.match('SIM-01','SIM-MESA','EUR/USD'))
        for model in [TradingAccount,BrokerLedger,Trade,Position,RoutingDecision,LiquidityDecision]:
            self.assertFalse(model.objects.exists())


class RaceTests(TransactionTestCase):
    def test_single_order_on_two_workers(self):
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL')
        p = rule()
        token = uuid4()
        barrier = Barrier(2)
        def worker(_):
            try:
                barrier.wait(timeout=10)
                return lab.rehearse(5,token,data(),p.pk).result["opening"]["order_id"]
            finally:
                connections.close_all()
        with ThreadPoolExecutor(2) as pool:
            keys=list(pool.map(worker,range(2)))
        self.assertEqual(keys[0],keys[1])
        self.assertEqual(HybridTrial.objects.count(),1)
