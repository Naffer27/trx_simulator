"""Synthetic PostgreSQL/SQLite fixtures only. The real key registry stays empty."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal as D
from threading import Barrier
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.db import connection, connections, DatabaseError
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from simulator import partner_pamm
from simulator.models import Wallet, BrokerLedger, TradingAccount
from simulator.pamm_execution import PammExecutionUnavailable
from simulator.tests.factories import make_user
from simulator.tests.staff_session import staff_session
from simulator.tests.test_pamm_real_accounting import receipt
from . import rehearsal as lab, settlement as engine, real_accounting as ledger
from .models import CloseProof, RealPammClose, ReviewEvent, FundPlan, OrderTicket
from .test_real_books import setup_pair


def fixture(**kw):
    values = dict(fund="PAPER", master="OFFLINE", first_period=2, revision=1, interval_days=1,
                  first_cut=timezone.now()-timedelta(minutes=30), author=1,
                  instruments=engine.parse_instruments("EURUSD 100000 0.01 4 0.01"))
    return FundPlan.objects.create(**{**values, **kw})


def positive(plan):
    doc = lab.statement(plan, [], idle=False)
    doc.update(scope="REAL", orders=[
        dict(id="a", ref="x", state="filled", symbol="EURUSD", account=plan.master,
             units="0.01", contract="100000", book="A", side="buy", cash=0, cost=50),
        dict(id="b", ref="y", state="filled", symbol="EURUSD", account=plan.master,
             units="0.01", contract="100000", book="A", side="sell", cash=10100, cost=50)])
    for order in doc["orders"]:
        order["at"] = plan.first_cut.isoformat()
    doc["distribution"] = fixture_distribution()
    return doc


def fixture_distribution():
    return dict(opening=[dict(lot="first", member=1, capital=60000, peak=60000, contract="T1", rate=2000, manager=7500),
                         dict(lot="second", member=2, capital=40000, peak=40000, contract="T1", rate=2000, manager=7500)],
                bridge=[], joins=[])


from .fee_fixtures import register


class Keys:
    def prepare(self, *, register_terms=True):
        self.plan = fixture()
        self.secrets = {k: Ed25519PrivateKey.generate() for k in engine.ROLES}
        self.keys = {k: signer.public_key().public_bytes_raw() for k, signer in self.secrets.items()}
        self.doc = positive(self.plan)
        if register_terms:
            register(self.plan, self.doc["distribution"]["opening"])
        self.trust = {(self.plan.fund, 1): self.keys}

    def sign(self, doc):
        return {k: signer.sign(engine.canonical(doc)).hex() for k, signer in self.secrets.items()}

    def post(self, doc):
        with patch.object(engine, "_TRUST", self.trust):
            return engine.accept(doc, self.sign(doc))


class SignedStatements(Keys, TestCase):
    def setUp(self):
        self.prepare()

    def test_unconfigured_and_rehearsal_isolation(self):
        with self.assertRaises(ValueError):
            engine.accept(self.doc, self.sign(self.doc))
        with self.assertRaises(ValueError):
            self.post(lab.statement(self.plan, [], idle=True))
        self.assertFalse(RealPammClose.objects.exists())

    def test_every_signer_required_and_content_bound(self):
        for k in engine.ROLES:
            sig = self.sign(self.doc)
            sig[k] = "00"
            with self.assertRaises(ValueError):
                engine.verify(self.plan, self.doc, sig, self.keys)
        with self.assertRaises(ValueError):
            engine.verify(self.plan, self.doc, self.sign(self.doc), dict.fromkeys(engine.ROLES,self.keys["statement"]))
        with self.assertRaises(ValueError):
            engine.verify(self.plan, dict(self.doc, receipt="replacement"), self.sign(self.doc), self.keys)

    def test_cents_execution_side_flags_and_identity(self):
        for change in [dict(master="other"), dict(currency="EUR"), dict(fund="other"), dict(approved=1),
                       dict(book="B"), dict(book="HYBRID"), dict(available=109999), dict(gross_cents=9999),
                       dict(broker_cents=501), dict(net_cents=8001), dict(held=1), dict(flat=False),
                       dict(complete=False), dict(revision=2), dict(period=3), dict(orders=[]),
                       dict(configuration="other")]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.post(dict(self.doc, **change))
        for bad in [dict(units="0.001"), dict(units="NaN"), dict(units="5"), dict(symbol="GOLD"),
                    dict(account="other"), dict(book="B"), dict(ref="x"), dict(state="pending"),
                    dict(side="buy"),dict(contract="1"),dict(cost=51),dict(id="a")]:
            a,b = self.doc["orders"]
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.post(dict(self.doc, orders=[a,dict(b,**bad)]))
        self.assertFalse(RealPammClose.objects.exists())

    def test_idle_period_needs_documented_zero(self):
        doc = dict(lab.statement(self.plan, [], idle=True),scope="REAL", distribution=fixture_distribution())
        with self.assertRaises(ValueError):
            self.post(dict(doc, idle_reason=""))
        self.assertTrue(self.post(doc))

    def test_rollback_and_exact_retry(self):
        with patch.object(CloseProof.objects,"create",side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.post(self.doc)
        self.assertFalse(RealPammClose.objects.exists())
        self.assertTrue(self.post(self.doc))
        self.assertFalse(self.post(self.doc))
        self.assertEqual(RealPammClose.objects.count(), 1)
        self.assertFalse(Wallet.objects.exists())
        self.assertFalse(BrokerLedger.objects.exists())

    def test_signed_correction_keeps_original_and_changes_only_current_total(self):
        self.post(self.doc)
        corrected = dict(self.doc, supersedes=engine.fingerprint(self.doc), receipt="amended",
                         broker_cents=600, manager_cents=1400, reason="Corrección por contrato")
        corrected["distribution"] = fixture_distribution()
        for lot in corrected["distribution"]["opening"]:
            lot.update(manager=7000, contract="T2")
        with self.assertRaises(ValueError):
            self.post(dict(corrected, reason=""))
        with self.assertRaisesRegex(ValueError, "rectificación"):
            self.post(corrected)
        corrected["distribution"] = fixture_distribution()
        corrected.update(gross_cents=12000, fee_cents=2400, manager_cents=1800, net_cents=9600,
                         closing=112000, available=112000)
        corrected["orders"] = [self.doc["orders"][0], dict(self.doc["orders"][1], cash=12100)]
        self.assertTrue(self.post(corrected))
        self.assertFalse(self.post(corrected))
        self.assertFalse(self.post(self.doc))
        with self.assertRaises(ValueError):
            self.post(dict(corrected, receipt="old-parent"))
        self.assertEqual(RealPammClose.objects.get().broker_cents, 500)
        self.assertEqual(CloseProof.objects.count(), 2)
        self.assertEqual(partner_pamm.real_summary()["periods"][-1]["broker"], "$6.00")

    def test_missing_scheduled_cut_hides_results(self):
        self.post(self.doc)
        report=ledger.read_snapshot(at=timezone.now()+timedelta(days=2))
        self.assertFalse(report["complete"])
        self.assertEqual(report["missing"], {"PAPER": [(3,4)]})

    def test_large_interval_without_expansion(self):
        self.assertEqual(engine.gaps([2, 10**16]),[(3, 10**16-1)])
        self.assertEqual(engine.gaps([],engine.calendar(self.plan)),[(2,2)])


@override_settings(TOTP_STAFF_REQUIRED=True, STAFF_ACCESS_ENFORCED=True)
class ControlPanel(TestCase):
    def setUp(self):
        setup_pair(self)
        self.url=reverse("admin:pamm_real_control")
        self.form=dict(action="draft", previous=0, fund="Euro", master="Master", first_cut="2021-01-02T00:00",
                       interval_days=7, first_period=1, instruments="EURUSD 100000 0.01 2 0.01\nXAUUSD 100 1 5 1")

    def test_real_gap_and_recovery_across_both_panels(self):
        for n in [2,4]:
            ledger.record_close(**receipt(n))
        for name in ("owner_finance","partner_dashboard"):
            page=self.client.get(reverse("simulator:"+name))
            self.assertContains(page,"Faltan cierres PAMM REAL")
            self.assertNotContains(page,"$24.10")
        self.assertContains(self.client.get(self.url),"Pendientes 3")
        ledger.record_close(**receipt(3))
        for name in ("owner_finance","partner_dashboard"):
            page=self.client.get(reverse("simulator:"+name))
            self.assertNotContains(page,"Faltan cierres")
            self.assertContains(page,"$36.15")

    def test_owner_drafts_no_keys_no_mode_change(self):
        for client in (self.client,self.second):
            self.assertContains(client.get(reverse("admin:index")), self.url)
            self.assertContains(client.get(self.url), "LP desconectada")
        self.assertEqual(self.second.post(self.url,self.form).status_code,403)
        for change in (dict(book="B"), dict(master="1234"), dict(interval_days=3),dict(token="a"),
                       dict(instruments="USD 1 0 1 1"), dict(instruments="USD 1 1 2 0.3"),dict(first_period=0)):
            self.assertEqual(self.client.post(self.url,dict(self.form,**change)).status_code,400)
        self.assertFalse(FundPlan.objects.exists())
        self.assertRedirects(self.client.post(self.url,self.form),self.url)
        self.assertEqual(self.client.post(self.url,self.form).status_code,400)
        self.assertRedirects(self.client.post(self.url,dict(self.form,previous=1)),self.url)
        self.assertEqual(FundPlan.objects.count(),2)
        self.assertContains(self.client.get(self.url,{"edit":FundPlan.objects.last().pk}),"Revisar EURO")
        with self.assertRaises(ValueError):
            FundPlan.objects.first().delete()

    def test_protected_and_csrf(self):
        csrf=Client(enforce_csrf_checks=True)
        staff_session(csrf, self.owner)
        self.assertEqual(csrf.post(self.url,self.form).status_code,403)
        staff_session(self.client,self.owner,verified=False)
        self.assertEqual(self.client.get(self.url).status_code,302)
        self.assertEqual(self.client.post(self.url,self.form).status_code,403)
        for user in (make_user(),make_user(is_staff=True,is_superuser=True)):
            if user.is_staff:
                staff_session(self.client,user)
            else:
                self.client.force_login(user)
            self.assertIn(self.client.get(self.url).status_code,(302,403))

    def test_incident_owner_recovery_and_audit(self):
        p=fixture()
        self.assertRedirects(self.client.post(self.url,dict(action="sample",plan=p.pk,scenario="gap")),self.url)
        e=ReviewEvent.objects.get()
        self.assertEqual(e.action,"incident")
        take=dict(action="take",event=e.pk)
        self.assertRedirects(self.second.post(self.url,take),self.url)
        self.assertEqual(self.client.post(self.url,take).status_code,400)
        resolve=dict(action="resolve",event=ReviewEvent.objects.last().pk,reason="Recuperación ensayada")
        self.assertEqual(self.client.post(self.url,resolve).status_code,403)
        self.assertRedirects(self.second.post(self.url,resolve),self.url)
        self.assertEqual(ReviewEvent.objects.last().action,"resolved")
        self.assertEqual(ReviewEvent.objects.count(),3)
        self.assertFalse(RealPammClose.objects.exists())

    def test_signed_close_to_both_panels(self):
        keys=Keys()
        keys.prepare()
        keys.post(keys.doc)
        for name in ("owner_finance","partner_dashboard"):
            page=self.client.get(reverse("simulator:"+name))
            self.assertContains(page,"$5.00")
            self.assertContains(page,"$15.00")
            self.assertContains(page,"$80.00")


class PaperTests(TestCase):
    def setUp(self):
        self.plan=fixture()

    def test_scenarios_do_not_book_anything(self):
        for name in lab.SCENARIOS:
            result=lab.sample(self.plan,name)
            self.assertEqual(result["ok"],name in ("ok","partial","late","idle","amend"),name)
            if name in ("ok","partial","late"):
                self.assertEqual(result["sent"],2)
            if name=="amend":
                self.assertNotEqual(result["original"],result["receipt"])
            if name=="offline":
                self.assertEqual(result["sent"],0)
        for model in (Wallet,TradingAccount,BrokerLedger,RealPammClose,CloseProof):
            self.assertFalse(model.objects.exists())

    def test_pause_allows_reduction_but_never_new_or_larger_position(self):
        venue=lab.PaperVenue("ok")
        def send(name,units,reduce=False):
            return lab.dispatch(venue,self.plan,2,"test-run-"+name,"EURUSD",D(units),reduce_only=reduce)
        send("buy",1)
        with patch("pamm_config.real_books.approved_mode",return_value="PAUSE"):
            with self.assertRaises(PammExecutionUnavailable):
                send("new",1)
            with self.assertRaises(ValueError):
                send("larger",-2,True)
            self.assertEqual(send("close",-1,True)[0].state,"filled")
        self.assertEqual(venue.calls,2)

    def test_unknown_and_replay_do_not_resubmit(self):
        venue=lab.PaperVenue("unknown")
        lab.dispatch(venue,self.plan,2,"test-t-buy","EURUSD",D(1))
        other=lab.PaperVenue("ok")
        row,_=lab.dispatch(other,self.plan,2,"test-t-buy","EURUSD",D(1))
        self.assertEqual(row.state,"unknown")
        self.assertEqual(other.calls,0)
        with self.assertRaises(ValueError):
            lab.dispatch(other,self.plan,2,"test-t-buy","EURUSD",D(2))
        with patch("pamm_config.real_books.approved_mode",side_effect=DatabaseError), self.assertRaises(PammExecutionUnavailable):
            lab.dispatch(other,self.plan,2,"test-t-new","EURUSD",D(1))


class Parallel(Keys,TransactionTestCase):
    def test_receipt_only_once(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL")
        self.prepare()
        barrier=Barrier(2)
        signature=self.sign(self.doc)
        def receive(_):
            try:
                barrier.wait(timeout=8)
                return engine.accept(self.doc,signature)
            finally:
                connections.close_all()
        with patch.object(engine,"_TRUST",self.trust), ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(receive,range(2)),[True,False])
        self.assertEqual(CloseProof.objects.count(),1)
