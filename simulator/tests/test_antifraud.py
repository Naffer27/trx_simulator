"""All observations, profiles and ledger rows in these tests are fictional."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections
from django.http import HttpResponse
from django.test import Client, RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from simulator import antifraud as af
from simulator.fraud_models import FraudCase, FraudBrowser, FraudRun, FraudEvent
from simulator.models import OwnerRoot, WalletTransaction as Tx, WithdrawalRequest
from simulator.tests.factories import make_user, make_wallet, make_account
from simulator.tests.test_staff_2fa_enforcement import _set_2fa_verified, _make_totp_device


def simulate(name="combined"):
    return af.scan("sample", scenario=name, actor=9, persist=True)


class Matches(TestCase):
    def test_same_owner_and_different_networks(self):
        for name in ("single", "separate"):
            self.assertEqual(simulate(name), ([], 0))
        self.assertFalse(FraudCase.objects.exists())

    def test_priority(self):
        for name, priority in [("shared",1),("destination",2),("combined",3)]:
            rows, n = simulate(name)
            self.assertEqual((len(rows),n,rows[0].priority),(1,1,priority))
        self.assertEqual(af.overview("sample")["high"],1)
        self.assertEqual(af.overview("pilot")["total"],0)

    def test_deposit_minutes_count_and_multiple_destinations(self):
        now=timezone.now()
        dest=[(x,route,now) for x in (1,2) for route in ("A","B")]
        for minutes, count, flags in [(60,3,["rapid"]), (61,4,["frequent"]), (61,3,[])]:
            txs=[(1,1,"DEPOSIT",now-timedelta(minutes=minutes))]*count+[(1,1,"WITHDRAW",now)]
            result=list(af.detect(dest, [], txs, now))
            self.assertEqual(len(result),1)
            self.assertEqual(result[0][1],["destination"]+flags)

    def test_window_and_wallet_boundary(self):
        now=timezone.now()
        txs=[(1,1,"DEPOSIT",now),(2,2,"WITHDRAW",now)]
        records=[(1,"b",now),(2,"b",now)]
        self.assertEqual(list(af.detect([],records,txs,now))[0][1],["browser"])
        self.assertFalse(list(af.detect([], records,txs,now+timedelta(days=31))))

    def test_repeat_cannot_override_human_decision(self):
        case=simulate()[0][0]
        with self.assertRaises(ValueError):
            af.review(case.pk,0,4,"clear","shared")
        af.review(case.pk,0,4,"review","analysis")
        with self.assertRaises(ValueError):
            af.review(case.pk,1,5,"clear","insufficient")
        af.review(case.pk,1,4,"clear","shared")
        self.assertEqual(simulate()[1],0)
        self.assertEqual(FraudCase.objects.get().state,"clear")
        self.assertEqual(FraudEvent.objects.count(),3)
        with self.assertRaises(ValueError):
            af.review(case.pk,1,4,"reopen","correction")
        self.assertEqual(af.review(case.pk,2,4,"reopen","correction").state,"review")

    def test_handoff_and_escalation(self):
        case=simulate()[0][0]
        af.review(case.pk,0,2,"review","analysis")
        af.review(case.pk,1,3,"take","handoff")
        af.review(case.pk,2,3,"escalated","check")
        self.assertEqual(af.overview("sample")["escalated"],1)
        af.review(case.pk,3,3,"referred","refer")
        self.assertEqual(af.overview("sample")["pending"],0)
        self.assertEqual(FraudEvent.objects.filter(actor=3).count(),3)


@patch.dict(os.environ, MB_FRAUD_REVIEW_IDS="", MB_FRAUD_BROWSER="")
class Pilot(TestCase):
    def setUp(self):
        self.a,self.b,self.c=make_user(),make_user(),make_user()
        self.ids=f"{self.a.pk},{self.b.pk}"

    def seed(self):
        for u in (self.a,self.b,self.c):
            make_account(user=u,account_type="DEMO")
            wallet=make_wallet(u)
            for t in (Tx.TX_DEPOSIT,Tx.TX_WITHDRAW):
                Tx.objects.create(wallet=wallet,tx_type=t,amount=1 if t==Tx.TX_DEPOSIT else -1,balance_after=5)
            WithdrawalRequest.objects.create(user=u,amount_usd=1,wallet_address="fictional-trc-sensitive",
                                             crypto_currency="usdttrc20")

    def test_no_implicit_activation(self):
        with patch.object(af,'source', side_effect=AssertionError):
            call_command("scan_antifraud","--apply",stdout=StringIO())
        self.assertFalse(FraudCase.objects.exists())
        self.assertFalse(FraudRun.objects.filter(checked__isnull=False).exists())
        for bad in ("*","0","1,,2","1,evil"):
            os.environ["MB_FRAUD_REVIEW_IDS"]=bad
            with self.assertRaises(CommandError):
                call_command("scan_antifraud",stdout=StringIO())

    def test_scope_traces_and_payment_boundary(self):
        self.seed()
        os.environ["MB_FRAUD_REVIEW_IDS"]=self.ids
        def financial():
            return [list(m.objects.order_by("pk").values()) for m in (WithdrawalRequest,Tx,type(self.a))]
        before=financial()
        call_command("scan_antifraud",stdout=StringIO())
        self.assertFalse(FraudCase.objects.exists())
        self.assertFalse(FraudRun.objects.exists())
        for _ in range(2):
            call_command("scan_antifraud","--apply",stdout=StringIO())
        case=FraudCase.objects.get()
        self.assertEqual(case.profiles,[self.a.pk,self.b.pk])
        self.assertEqual(case.signals,["destination","rapid"])
        self.assertNotIn("fictional-trc-sensitive",str(list(FraudCase.objects.values()))+str(list(FraudEvent.objects.values())))
        self.assertEqual(FraudEvent.objects.count(),1)
        af.review(case.pk,0,1,"review","analysis")
        af.review(case.pk,1,1,"clear","insufficient")
        self.assertEqual(financial(),before)
        self.assertEqual(af.scan(persist=True)[1],0)
        WithdrawalRequest.objects.create(user=self.a, amount_usd=1,wallet_address="fictional-trc-sensitive",
                                         crypto_currency="usdttrc20")
        self.assertEqual(af.scan(persist=True)[1],1)
        self.assertEqual(FraudCase.objects.get().state,"new")

    def test_host_and_data_boundaries(self):
        self.seed()
        os.environ["MB_FRAUD_REVIEW_IDS"]=self.ids
        WithdrawalRequest.objects.filter(user=self.b).update(crypto_currency="btc")
        self.assertEqual(af.scan(persist=True)[1],0)
        WithdrawalRequest.objects.filter(user=self.b).update(crypto_currency="usdttrc20",wallet_address="FICTIONAL-TRC-SENSITIVE")
        self.assertEqual(af.scan(persist=True)[1],0)

    def test_scan_runs_only_after_aml_commit(self):
        self.seed()
        os.environ["MB_FRAUD_REVIEW_IDS"]=self.ids
        with self.captureOnCommitCallbacks(execute=True):
            call_command("scan_compliance",stdout=StringIO())
        self.assertFalse(FraudCase.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            call_command("scan_compliance","--apply",stdout=StringIO())
        self.assertEqual(FraudCase.objects.count(),1)

    def test_private_browser_observation(self):
        def touch(user, cookie="", verified=True, secure=True):
            r=RequestFactory().get("/home/",secure=secure, HTTP_USER_AGENT="not-for-storage", REMOTE_ADDR="192.0.2.9")
            r.user,r.session,r.COOKIES=user,{"2fa_verified":verified},{af.COOKIE:cookie}
            res=HttpResponse()
            af.browser_observation(r,res)
            return res.cookies.get(af.COOKIE)
        self.assertIsNone(touch(self.a))
        os.environ["MB_FRAUD_REVIEW_IDS"]=self.ids
        self.assertIsNone(touch(self.a))
        os.environ["MB_FRAUD_BROWSER"]="1"
        self.assertIsNone(touch(self.c))
        self.assertIsNone(touch(self.a,verified=False))
        self.assertIsNone(touch(self.a,secure=False))
        c=touch(self.a)
        self.assertTrue(c["secure"] and c["httponly"])
        self.assertIsNone(touch(self.a,c.value))
        self.assertIsNone(touch(self.b,c.value))
        self.assertEqual(FraudBrowser.objects.count(),2)
        self.assertNotIn(c.value, str(list(FraudBrowser.objects.values())))
        self.assertNotIn("192.0.2.9",str(list(FraudBrowser.objects.values())))
        self.assertEqual(af.scan(persist=True)[0][0].priority,1)
        FraudBrowser.objects.update(expires=timezone.now()-timedelta(minutes=1))
        self.assertEqual(af.scan(persist=True)[0],[])
        self.assertFalse(FraudBrowser.objects.exists())


class Desk(TestCase):
    def setUp(self):
        self.admin=make_user(is_staff=True,is_superuser=True)
        OwnerRoot.objects.create(user=self.admin,established_by="isolated-test")
        self.url=reverse('admin:simulator_fraudcase_changelist')

    def login(self, user, verified=True):
        _make_totp_device(user)
        self.client.force_login(user)
        if verified:
            _set_2fa_verified(self.client)

    def test_authorization(self):
        self.assertNotEqual(self.client.get(self.url).status_code,200)
        self.login(make_user(is_staff=True))
        self.assertEqual(self.client.post(self.url,{"action":"sample","example":"shared"}).status_code,403)
        self.login(self.admin,False)
        self.assertNotEqual(self.client.get(self.url).status_code,200)
        self.assertFalse(FraudCase.objects.exists())

    def test_csrf(self):
        self.client=Client(enforce_csrf_checks=True)
        self.login(self.admin)
        self.assertEqual(self.client.post(self.url,{"action":"sample","example":"shared"}).status_code,403)

    def test_review_and_dashboards(self):
        self.login(self.admin)
        self.assertContains(self.client.get(self.url),"Ejecutar ensayo")
        self.assertEqual(self.client.post(self.url,{"action":"sample","example":"invalid"}).status_code,400)
        r=self.client.post(self.url,{"action":"sample","example":"combined"},follow=True)
        self.assertContains(r,"Tomar caso")
        obj=FraudCase.objects.get()
        data={"decision":"review/analysis","case":str(obj.pk),"revision":0}
        self.assertEqual(self.client.post(self.url,data).status_code,302)
        self.assertEqual(self.client.post(self.url,data).status_code,400)
        self.assertEqual(self.client.get(self.url,{"scope":"pilot","case":str(obj.pk)}).status_code,400)
        self.assertContains(self.client.get(self.url,{"queue":"high"}),"En revisión")
        for name in ("ops_panel","crm_metrics"):
            page=self.client.get(reverse("simulator:"+name))
            self.assertContains(page, "Centro Antifraude")
            self.assertContains(page, "Pendientes · 1")
            self.assertNotContains(page, "A-combined")
            self.assertContains(page,self.url)
        self.assertEqual(FraudEvent.objects.count(),2)

    def test_versioned_rules_are_scoped_and_do_not_activate(self):
        self.login(self.admin)
        data=dict(action="configure",scope="sample",version=0,minutes=10,movements=7,high=4)
        self.assertEqual(self.client.post(self.url,data).status_code,302)
        self.assertEqual(self.client.post(self.url,data).status_code,400)
        self.assertEqual(af.policy("pilot").minutes,60)
        self.assertEqual(af.policy("sample").actor,self.admin.pk)
        self.assertEqual(simulate()[0][0].signals,["browser","destination"])
        self.assertEqual(FraudCase.objects.get().priority,2)
        self.assertEqual(FraudEvent.objects.get().evidence["policy"],1)
        self.assertFalse(af.pilot())
        self.assertEqual(self.client.post(self.url,{**data,"version":1,"minutes":0}).status_code,400)

    def test_get_cannot_trigger_activity(self):
        self.login(self.admin)
        self.assertEqual(self.client.get(self.url,{"action":"sample","example":"combined"}).status_code,200)
        self.assertFalse(FraudRun.objects.exists())


@skipUnless(connection.vendor=="postgresql","PostgreSQL row locks")
class Concurrency(TransactionTestCase):
    def simultaneous(self, fn):
        barrier=Barrier(2)
        def runner(n):
            try:
                barrier.wait(timeout=5)
                return fn(n)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(2) as pool:
            return sorted(pool.map(runner, [1,2]))

    def test_two_monitor_runs(self):
        self.assertEqual(self.simultaneous(lambda n:simulate()[1]),[0,1])
        self.assertEqual(FraudEvent.objects.count(),1)

    def test_conflicting_reviews(self):
        case=simulate()[0][0]
        def reviewer(n):
            try:
                af.review(case.pk,0,n,"review","analysis")
                return 1
            except ValueError:
                return 0
        self.assertEqual(self.simultaneous(reviewer),[0,1])
        self.assertEqual(FraudEvent.objects.count(),2)
