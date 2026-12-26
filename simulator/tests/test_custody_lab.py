"""Synthetic examples only. No remote calls or production fixtures."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta, timezone as tz
from decimal import Decimal as D
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection, connections, IntegrityError
from django.test import Client, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from simulator import custody_lab as lab
from simulator.custody_lab_models import CustodyTrial, CustodyEvent, CustodyPolicy
from simulator.models import Deposit, OwnerRoot, WalletTransaction, PayoutAttempt, PayoutWebhookEvent
from simulator.wallet_ledger import credit_wallet
from .factories import make_deposit, make_user, make_wallet
from .test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified


def sample(scenario="ok", asset="USDT", elapsed=0):
    cutoff=timezone.now().astimezone(tz.utc).replace(second=0,microsecond=0)-timedelta(minutes=elapsed)
    args=lab.example("MB",asset,"SIM-MB-"+asset+"-01",cutoff,scenario)
    return dict(args,cutoff=cutoff)


def record(scenario="ok",**changes):
    fields=dict(sample(scenario),entity="MB",asset="USDT",version=0,token=uuid.uuid4(),actor=1)
    fields.update(changes)
    return lab.record(**fields)


def setup_policy(**options):
    data=dict(lab.config("MB","USDT"),version=0,actor=1,entity="MB",asset="USDT",token=uuid.uuid4())
    data.update(options)
    return lab.configure(**data)


class CustodyChecks(TestCase):
    def test_short_before_any_approval(self):
        cut=record("short",own="999")
        self.assertEqual(cut.verdict,"short")
        self.assertEqual(cut.result["internal_diff"],"-2")
        self.assertEqual(cut.result["external_diff"],"-2")
        with self.assertRaises(lab.Invalid):
            lab.inspect(2,uuid.uuid4(),cut.pk,"ok")
        self.assertEqual(lab.inspect(2,uuid.uuid4(),cut.pk,"books").review,"escalated")

    def test_pending_not_counted_twice(self):
        row=record()
        self.assertEqual(row.result["pending"],"5")
        self.assertEqual(row.result["needed"],"20")
        self.assertEqual(row.verdict,"balanced")

    def test_gains_require_backing(self):
        self.assertEqual(record("profit").result["internal_diff"],"-4")

    def test_separate_client_totals(self):
        data=sample()
        data["positions"]+="\nSIM-0002,SIM-02,1,4,-1,1,1,0,0"
        cut=record(**data)
        self.assertEqual(cut.result["debt"],"26")
        self.assertEqual(len(cut.result["clients"]),2)

    def test_unassigned_amounts_require_review(self):
        p=sample()["positions"]
        self.assertEqual(record(positions=p.replace(",5,0,0,0,5,0",",5,0,0,0,4,1")).verdict,"review")

    def test_missing_never_implies_zero(self):
        cut=record("missing")
        self.assertIsNone(cut.result["actual"])
        self.assertEqual(cut.verdict,"missing")

    def test_expiry(self):
        self.assertEqual(record(**sample(elapsed=62)).verdict,"stale")

    def test_book_surplus(self):
        self.assertEqual(record(book="21").verdict,"different")
        self.assertEqual(record(book="21",external=sample()["external"][:-2]+"21").verdict,"extra")

    def test_bad_scope_and_format(self):
        for k in ["DEMO","XX","MB1"]:
            with self.assertRaises(lab.Invalid):
                record(entity=k)
        for v in ["-1","1e20","NaN","0.0000001"," 20",""]:
            with self.assertRaises(lab.Invalid):
                record(book=v)

    def test_mismatched_evidence(self):
        data=sample()
        for arg,bad in (("TRC20","ERC20"),("USDT","USD"),("MB","SB"),("01","02"),("SIM-EXT-01","X")):
            with self.assertRaises(lab.Invalid):
                record(external=data["external"].replace(arg,bad))
        with self.assertRaises(lab.Invalid):
            record(external=sample(elapsed=1)["external"])

    def test_duplicate_rows_and_client_data(self):
        rows=sample()["positions"]
        for p in [rows+"\n"+rows.splitlines()[1],rows.replace("SIM-01","customer"),
                  rows.replace("SIM-01","=2+2"), rows.replace("SIM-0001","DEMO-1")]:
            with self.assertRaises(lab.Invalid):
                record(positions=p)

    def test_double_post(self):
        row=record()
        with self.assertRaises(IntegrityError):
            record(token=row.id)
        self.assertEqual(CustodyTrial.objects.count(),1)
        self.assertEqual(CustodyEvent.objects.count(),1)

    def test_two_person_review_and_replay(self):
        row=record()
        with self.assertRaises(lab.Invalid):
            lab.inspect(1,uuid.uuid4(),row.pk,"ok")
        lab.inspect(2,uuid.uuid4(),row.pk,"ok")
        with self.assertRaises(lab.Invalid):
            lab.inspect(3,uuid.uuid4(),row.pk,"ok")
        row.refresh_from_db()
        self.assertEqual(row.review,"closed")
        self.assertEqual(CustodyEvent.objects.filter(trial=row.pk).count(),2)

    def test_cannot_approve_old_revision(self):
        row=record()
        setup_policy()
        with self.assertRaises(lab.Invalid):
            lab.inspect(2,uuid.uuid4(),row.pk,"ok")
        with self.assertRaises(lab.Invalid):
            record()

    def test_config_isolated(self):
        setup_policy(title="review",provider="external")
        self.assertEqual(lab.config("MB","USDT")["version"],1)
        self.assertEqual(lab.config("MB","USD")["version"],0)
        self.assertEqual(lab.config("SB","USDT")["version"],0)
        with self.assertRaises(lab.Invalid):
            setup_policy()

    def test_fixed_precision_bank(self):
        self.assertEqual(record(asset="EUR",**sample(asset="EUR")).verdict,"balanced")
        data=sample(asset="USD")
        data["book"]="20.111"
        with self.assertRaises(lab.Invalid):
            record(asset="USD",**data)

    def test_no_financial_access(self):
        with CaptureQueriesContext(connection) as queries:
            item=record()
            lab.inspect(3,uuid.uuid4(),item.pk,"ok")
        for q in queries.captured_queries:
            sql=q["sql"].lower()
            if "simulator_" in sql:
                self.assertIn("simulator_custody",sql)
                for name in ("wallet","tradingaccount","withdrawalrequest","lumaquote","deposit"):
                    self.assertNotIn("simulator_"+name,sql)


class CreditAndTrialRegression(TestCase):
    def test_effective_credit_matches_crm(self):
        from simulator.broker_economics_summary import broker_economics_summary
        from simulator.crm_metrics import confirmed_deposits
        user=make_user()
        wallet=make_wallet(user)
        d=make_deposit(user,amount_usd=D("30"),status=Deposit.STATUS_CONFIRMED,credited=True)
        d.confirmed_amount_usd=D("27")
        d.credited_at=timezone.now()
        d.save()
        credit_wallet(wallet.pk,D("27"),WalletTransaction.TX_DEPOSIT,deposit=d)
        make_deposit(user,amount_usd=D("30"),status=Deposit.STATUS_CONFIRMED,credited=False,payment_id="other")
        self.assertEqual(broker_economics_summary().capital_flows.deposits_total,D("27"))
        self.assertEqual(confirmed_deposits([user.pk],timezone.now())[user.pk][0][1],D("27"))

    def test_pamm_conflict_once_only_for_practice(self):
        from simulator.payout_orchestrator import _hold_conflicting_notice
        from .test_withdrawal_second_approval import _make_pending_wr
        user=make_user()
        wallet=make_wallet(user,initial_balance=D("100"))
        wr=_make_pending_wr(user,wallet,"20.00")
        attempt=PayoutAttempt.objects.create(withdrawal_request=wr,provider="pamm_trial",
            attempt_number=1,idempotency_key="SIM-01",requested_amount_usd=D("20"),
            requested_asset="usdt",destination_address="SIM-ONLY",status=PayoutAttempt.STATUS_COMPLETED)
        event=PayoutWebhookEvent.objects.create(provider="pamm_trial",event_fingerprint="a"*64,
            normalized_status=PayoutAttempt.STATUS_FAILED)
        with patch("simulator.payout_orchestrator.log_audit") as audit:
            self.assertTrue(_hold_conflicting_notice(event,attempt,None))
            self.assertTrue(_hold_conflicting_notice(event,attempt,None))
            audit.assert_called_once()
            event.provider="luma_manual"
            self.assertFalse(_hold_conflicting_notice(event,attempt,None))
        event.refresh_from_db()
        self.assertEqual(event.correlation_status,PayoutWebhookEvent.STATUS_MANUAL_REVIEW)
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance,D("80"))


class CustodyPage(TestCase):
    def setUp(self):
        self.url=reverse("admin:simulator_custodytrial_changelist")
        self.owner=make_user(is_staff=True,is_superuser=True)
        _make_totp_device(self.owner)
        self.client.force_login(self.owner)
        _set_2fa_verified(self.client)

    def post(self):
        data=lab.example("MB","USDT","SIM-MB-USDT-01",timezone.now().astimezone(tz.utc),"ok")
        return dict(data,version="0",token=str(uuid.uuid4()),action="record",entity="MB",asset="USDT",scenario="ok")

    def test_admin_and_links(self):
        self.assertContains(self.client.get(self.url),"Centro de Custodia")
        self.assertContains(self.client.get(reverse("admin:simulator_psproute_changelist")),self.url)
        OwnerRoot.objects.create(user=self.owner,established_by="test")
        for page in ("ops_panel","crm_metrics"):
            self.assertContains(self.client.get(reverse("simulator:"+page),follow=True),self.url)

    def test_post_and_no_own_approval(self):
        response=self.client.post(self.url,self.post(),follow=True)
        self.assertContains(response,"Cuadre simulado")
        row=CustodyTrial.objects.get()
        reviewed=self.client.post(self.url,dict(entity="MB",asset="USDT",scenario="ok",action="inspect",
            reason="ok",trial_id=row.pk,token=uuid.uuid4()))
        self.assertContains(reviewed,"otro superadministrador")
        row.refresh_from_db()
        self.assertEqual(row.review,"open")

    def test_protected(self):
        self.assertEqual(Client().get(self.url).status_code,302)
        self.client.force_login(make_user(is_staff=True))
        self.assertIn(self.client.get(self.url).status_code,(302,403))
        csrf=Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        _set_2fa_verified(csrf)
        self.assertEqual(csrf.post(self.url,self.post()).status_code,403)
        self.assertFalse(CustodyTrial.objects.exists())

    def test_pending_only(self):
        params=dict(lab.DEFAULT,action="configure",entity="MB",asset="USDT",scenario="ok",
                    account="SIM-MB-USDT-01",token=uuid.uuid4())
        self.client.post(self.url,dict(params,separation="approved"))
        self.assertFalse(CustodyPolicy.objects.exists())
        self.assertEqual(self.client.post(self.url,params).status_code,302)
        self.assertEqual(CustodyPolicy.objects.get().separation,"pending")

    def test_only_test_text(self):
        self.assertEqual(self.client.post(self.url,dict(self.post(),action="activate")).status_code,400)
        self.assertEqual(self.client.post(self.url,dict(self.post(),entity="real")).status_code,400)
        self.assertFalse(CustodyTrial.objects.exists())

    def test_public_copy(self):
        from django.conf import settings
        browser=Client()
        for language in ("es","en"):
            browser.cookies[settings.LANGUAGE_COOKIE_NAME]=language
            page=browser.get(reverse("simulator:landing"))
            self.assertContains(page, "Two-factor authentication" if language=="en" else "Protege tu acceso")
            for claim in ("Client funds held in segregated accounts","Fondos de clientes en cuentas segregadas",
                          "Secure &amp; Regulated","Seguro y regulado"):
                self.assertNotIn(claim,page.content.decode())


@skipUnless(connection.vendor=="postgresql","PostgreSQL locks")
class ParallelReview(TransactionTestCase):
    def test_two_reviewers_one_outcome(self):
        item=record()
        gate=Barrier(2)
        def run(actor):
            try:
                gate.wait(5)
                lab.inspect(actor,uuid.uuid4(),item.pk,"ok")
                return True
            except lab.Invalid:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(run,[2,3])),1)
        self.assertEqual(CustodyEvent.objects.filter(kind="closed").count(),1)
