"""PostgreSQL regression tests. All responses are synthetic, never a live PSP."""
import hashlib
import hmac
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import requests
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from simulator import psp
from simulator.luma_controls import LumaPolicy
from simulator.luma_payments import create_quote, activate_quote, LumaError
from simulator.luma_recovery import recover_deposits
from simulator.models import Deposit, WalletTransaction, PSPRoute, PSPIntent
from simulator.payout_providers import ProviderError
from simulator.payout_routing import new_withdrawal_adapter
from .factories import make_user, make_wallet, make_challenge_product
from .test_audit02_payments_trail import _ipn_body
from .test_mixed_deposits import MixedDepositTests as _Mixed
from .test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified

receipt = _Mixed.payload
del _Mixed
D = Decimal
SETTINGS = dict(PSP_DEPOSIT_PROVIDER="nowpayments", LUMA_PAYMENTS_ENABLED=False,
                LUMA_USD_PER_USDT="1", LUMA_DEPOSIT_MAX_USDT="50", LUMA_UNIQUE_DEPOSITS_ENABLED=False,
                LUMA_FEE_PERCENT="0", LUMA_PROJECT_SLUG="money", LUMA_WEBHOOK_SECRET="x" * 36,
                LUMA_API_KEY="offline", LUMA_API_BASE="https://treasury.invalid",
                NEW_WITHDRAWAL_PROVIDER="luma_manual")


def response(amount, currency, pk, callback):
    return dict(payment_id=f"test-{pk}", payment_status="waiting", pay_currency="btc",
                pay_address="fixture", pay_amount="0.00035", order_id=str(pk))


def policy(channel="deposit", paused=True, ceiling=None):
    return PSPRoute.objects.create(pk=channel+"-1", channel=channel, revision=1,
        primary="luma", reserve="nowpayments", actor=1, reason="Ensayo", paused=paused, ceiling=ceiling)


@override_settings(**SETTINGS)
class PSPTests(TestCase):
    def setUp(self):
        self.client = Client(REMOTE_ADDR="192.0.2.24")
        self.u = make_user()
        self.wallet = make_wallet(self.u)
        self.client.force_login(self.u)
        self.url = reverse("simulator:deposit")
        self.form = {"amount_usd": "25", "crypto_currency": "btc",
                     "psp_form": self.client.get(self.url).context["psp_form"]}

    def post(self, **changes):
        return self.client.post(self.url, {**self.form, **changes})

    @patch("simulator.nowpayments.create_payment", side_effect=response)
    def test_repeat_form_unique_and_another_intent(self, send):
        first = self.post()
        self.assertEqual(first.status_code, 302)
        self.assertEqual(first.url, self.post().url)
        self.assertEqual(PSPIntent.objects.get().state, "linked")
        self.assertEqual(self.post(amount_usd="26").status_code, 409)
        self.assertEqual(Deposit.objects.count(), 1)
        self.assertEqual(send.call_count, 1)
        self.assertNotEqual(first.url, self.post(psp_form=psp.form_token(self.u)).url)
        self.assertEqual(send.call_count, 2)
        self.assertFalse(WalletTransaction.objects.exists())

    def test_missing_and_cross_user_form(self):
        for token in ("", "other", psp.form_token(make_user()), psp.form_token(self.u, make_challenge_product())):
            self.assertEqual(self.post(psp_form=token).status_code, 409)
        self.assertFalse(Deposit.objects.exists())

    @override_settings(PSP_DEPOSIT_PROVIDER="")
    @patch("simulator.nowpayments.create_payment")
    def test_no_accidental_fallback(self, send):
        self.assertEqual(self.post().status_code, 503)
        send.assert_not_called()

    @patch("simulator.nowpayments.create_payment")
    def test_timeout_blocks_replay_and_late_notification_once(self, send):
        send.side_effect = requests.Timeout()
        first = self.post()
        self.assertContains(self.client.get(first.url), "referencia")
        self.assertEqual(first.url, self.post().url)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(PSPIntent.objects.get().state, "review")
        dep = Deposit.objects.get()
        self.assertEqual(dep.status, "pending")
        policy()
        self.assertEqual(self.post().status_code, 503)
        with patch("simulator.nowpayments.verify_ipn_signature", return_value=True):
            for _ in range(2):
                result = self.client.post("/deposit/callback/", _ipn_body("ref-a", "finished", str(dep.pk), "25"),
                                          content_type="application/json")
                self.assertEqual(result.status_code, 200)
        self.assertEqual(PSPIntent.objects.get().state, "notified")
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, D(25))

    @patch("simulator.nowpayments.create_payment")
    def test_early_notification_retains_final_state(self, send):
        def arrive(amount, currency, pk, callback):
            with patch("simulator.nowpayments.verify_ipn_signature", return_value=True):
                self.client.post("/deposit/callback/", _ipn_body(f"test-{pk}", "finished", str(pk), "25"),
                                 content_type="application/json")
            return response(amount, currency, pk, callback)
        send.side_effect = arrive
        self.post()
        self.assertTrue(Deposit.objects.get().credited)
        self.assertEqual(Deposit.objects.get().status, "finished")
        self.assertEqual(PSPIntent.objects.get().state, "notified")

    @patch("simulator.nowpayments.create_payment", side_effect=response)
    def test_conflicting_reference_quarantined(self, send):
        self.post()
        d = Deposit.objects.get()
        with patch("simulator.nowpayments.verify_ipn_signature", return_value=True):
            r = self.client.post("/deposit/callback/", _ipn_body("unrelated", "finished", str(d.pk), "25"),
                                 content_type="application/json")
        self.assertEqual(r.status_code, 409)
        self.assertFalse(Deposit.objects.get().credited)

    @patch("simulator.nowpayments.create_payment", return_value={"payment_id":"incomplete"})
    def test_incomplete_reply_kept_in_review(self, send):
        self.post()
        self.assertEqual(PSPIntent.objects.get().state, "review")
        self.assertFalse(Deposit.objects.get().credited)

    @patch("simulator.nowpayments.create_payment", side_effect=response)
    def test_shared_cap_and_lower_manual_cap(self, send):
        self.assertEqual(self.post(amount_usd="50.01").status_code, 409)
        policy(paused=False, ceiling=D("24.99"))
        self.assertEqual(self.post().status_code, 409)
        self.assertEqual(self.post(amount_usd="24.99").status_code, 302)
        self.assertEqual(send.call_count, 1)

    @patch("simulator.nowpayments.create_payment")
    def test_no_rate_or_missing_ceiling(self, send):
        with self.settings(LUMA_USD_PER_USDT="0"):
            self.assertEqual(self.post().status_code, 409)
        with self.settings(LUMA_DEPOSIT_MAX_USDT="0"):
            self.assertEqual(self.post().status_code, 409)
        send.assert_not_called()

    @patch("simulator.nowpayments.create_payment", side_effect=response)
    def test_challenge_duplicate_and_pause_independent(self, send):
        product = make_challenge_product()
        url = reverse("simulator:challenge_purchase", args=[product.pk])
        data = {"crypto_currency":"btc", "psp_form":self.client.get(url).context["psp_form"]}
        r = self.client.post(url, data)
        self.assertEqual(r.url, self.client.post(url, data).url)
        self.assertEqual(send.call_count, 1)
        policy("challenge")
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertEqual(self.post().status_code, 302)
        self.assertEqual(send.call_count, 2)

    def test_withdraw_pause_and_no_backup(self):
        with patch.dict(os.environ, {"LUMA_PILOT_USER_IDS": str(self.u.pk)}):
            w = SimpleNamespace(user=self.u)
            policy("withdraw")
            with self.assertRaises(ProviderError):
                new_withdrawal_adapter(w)
            with self.settings(NEW_WITHDRAWAL_PROVIDER="nowpayments"), self.assertRaises(ProviderError):
                new_withdrawal_adapter(w)
        self.assertFalse(WalletTransaction.objects.exists())

    def test_luma_admission_and_recheck(self):
        with self.settings(LUMA_PAYMENTS_ENABLED=True):
            q = create_quote(self.u,"22")
            policy(paused=False, ceiling=D("21"))
            with self.assertRaises(LumaError):
                activate_quote(q.pk,self.u)
            with self.assertRaises(LumaError):
                create_quote(self.u,"21.01")
            self.assertEqual(create_quote(self.u,"21").credit_usd, D(21))

    def test_signed_luma_receipt_during_pause_and_recovery(self):
        with self.settings(LUMA_PAYMENTS_ENABLED=True):
            q = create_quote(self.u,"25")
            payload = receipt(self,q)
        policy()
        LumaPolicy.objects.create(deposit=D(50),withdraw=D(25),reason="test",recover=True,since=timezone.now())
        self.assertNotEqual(recover_deposits(), {"enabled":False})
        body = json.dumps(payload).encode()
        ts = str(int(time.time()))
        signature = hmac.new(b"x"*36, ts.encode()+b"."+body, hashlib.sha256).hexdigest()
        def post(sig):
            return self.client.post("/payments/luma/notification/",body,content_type="application/json",
                                    HTTP_X_TREASURY_SIGNATURE=sig)
        self.assertEqual(post("").status_code, 401)
        with self.settings(LUMA_RECEIPTS_ENABLED=False):
            self.assertEqual(post("").status_code, 503)
            self.assertEqual(recover_deposits(), {"enabled":False})
        for expected in ["credited","duplicate"]:
            self.assertEqual(post(f"t={ts},v1={signature}").json()["result"], expected)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, D(25))


    @patch("simulator.nowpayments.create_payment", side_effect=response)
    def test_switch_requires_explicit_permission_and_return_preserves_receipts(self, send):
        # Two external interfaces, only local fake responses. Never submit funds.
        with self.settings(LUMA_PAYMENTS_ENABLED=True):
            first = create_quote(self.u, "20")
            payload = receipt(self, first)
            self.assertRedirects(self.client.get(self.url), "/payments/luma/", fetch_redirect_response=False)
        with self.settings(PSP_DEPOSIT_PROVIDER=""):
            self.assertEqual(self.post().status_code, 503)
            send.assert_not_called()
        self.assertEqual(self.post().status_code, 302)
        dep = Deposit.objects.get()
        from simulator.luma_payments import settle_receipt
        self.assertEqual(settle_receipt(payload), "credited")
        self.assertEqual(settle_receipt(payload), "duplicate")
        with self.settings(LUMA_PAYMENTS_ENABLED=True):
            self.assertRedirects(self.client.get(self.url), "/payments/luma/", fetch_redirect_response=False)
            with patch("simulator.nowpayments.verify_ipn_signature", return_value=True):
                for _ in range(2):
                    r = self.client.post("/deposit/callback/", _ipn_body(f"test-{dep.pk}", "finished",
                                         str(dep.pk), "25"), content_type="application/json")
                    self.assertEqual(r.status_code, 200)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, D("45.00"))
        self.assertEqual(send.call_count, 1)
        self.assertEqual(PSPIntent.objects.get().state, "notified")

    @patch("simulator.nowpayments.create_payment")
    def test_stale_price_cannot_charge(self, send):
        p = make_challenge_product()
        url = reverse("simulator:challenge_purchase", args=[p.pk])
        token = self.client.get(url).context["psp_form"]
        p.price_usd += D("1")
        p.save()
        self.assertEqual(self.client.post(url, {"crypto_currency":"btc","psp_form":token}).status_code,409)
        send.assert_not_called()

    @patch("simulator.nowpayments.create_payment")
    def test_luma_timeout_stays_on_original_route(self, send):
        with self.settings(LUMA_PAYMENTS_ENABLED=True):
            q = create_quote(self.u,"20")
            with patch("simulator.luma_payments.requests.post", side_effect=requests.Timeout()) as api:
                for _ in range(2):
                    with self.assertRaises(LumaError):
                        activate_quote(q.pk,self.u)
            self.assertEqual(api.call_count,2)
            self.assertEqual(api.call_args_list[0], api.call_args_list[1])
            send.assert_not_called()
            self.assertFalse(WalletTransaction.objects.exists())


@override_settings(**SETTINGS)
class PSPAdminTests(TestCase):
    def setUp(self):
        self.user = make_user(is_staff=True, is_superuser=True)
        _make_totp_device(self.user)
        self.client.force_login(self.user)
        _set_2fa_verified(self.client)
        self.url = reverse("admin:simulator_psproute_changelist")
        self.data = dict(channel="deposit", revision="0", amount="20", scenario="switch",
                         primary="luma", reserve="nowpayments", do="test")

    def post(self, **data):
        return self.client.post(self.url, {**self.data, **data})

    def test_superuser_only(self):
        staff = make_user(is_staff=True)
        _make_totp_device(staff)
        self.client.force_login(staff)
        _set_2fa_verified(self.client)
        self.assertIn(self.client.get(self.url).status_code, (302,403))
        self.assertIn(self.post(do="save", agree="on", reason="test").status_code, (302,403))
        self.assertFalse(PSPRoute.objects.exists())

    def test_csrf(self):
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.user)
        _set_2fa_verified(c)
        self.assertEqual(c.post(self.url, self.data).status_code,403)

    def test_dry_run(self):
        with patch("simulator.nowpayments.create_payment") as np, patch("requests.sessions.Session.request") as net:
            for channel in ("deposit","challenge","withdraw"):
                for mode in ("switch","repeat","timeout"):
                    r = self.post(channel=channel,scenario=mode)
                    self.assertContains(r, "Pagos reales 0")
                    self.assertContains(r, "Confirmaciones 3" if mode=="switch" else "Confirmaciones 1")
            self.assertContains(self.post(reserve=""), "Sin respaldo elegido")
            self.assertContains(self.post(paused="on"), "Ninguna solicitud nueva")
            self.assertContains(self.post(amount="30",ceiling="25"), "excede el máximo")
            net.assert_not_called()
            np.assert_not_called()
        self.assertFalse(PSPRoute.objects.exists())
        self.assertFalse(Deposit.objects.exists())
        self.assertFalse(WalletTransaction.objects.exists())

    def test_revision_stale_post_and_restore_preview(self):
        data=dict(do="save",reason="Ensayo",agree="on",ceiling="25",paused="on")
        self.assertEqual(self.post(**data).status_code,302)
        self.assertContains(self.post(**data),"versión cambió")
        self.assertEqual(self.post(**{**data, "revision":"1", "paused":""}).status_code,302)
        r=self.client.get(self.url+"?channel=deposit&restore=deposit-1")
        self.assertTrue(r.context["form"].initial["paused"])
        self.assertFalse(psp.rule("deposit").paused)
        self.assertEqual(PSPRoute.objects.count(),2)
        self.assertEqual(psp.source("deposit"),"nowpayments")

    def test_invalid_options(self):
        for params in [dict(reserve="luma"),dict(ceiling="-1"),dict(channel="withdraw",ceiling="5"),
                       dict(primary="unknown"),dict(reason=""),dict(agree="")]:
            self.assertEqual(self.post(**{"do":"save","agree":"on","reason":"test",**params}).status_code,200)
        self.assertFalse(PSPRoute.objects.exists())


@override_settings(**SETTINGS)
class PSPParallel(TransactionTestCase):
    def test_concurrent_checkout(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires independent PostgreSQL transactions")
        user=make_user()
        token=psp.form_token(user)
        start=Barrier(2)
        def enter(_):
            try:
                req=SimpleNamespace(user=user,POST={"psp_form":token})
                start.wait(timeout=5)
                dep, first=psp.claim(req,D("25"),"btc")
                if first:
                    psp.dispatch(dep,"https://fixture.invalid/notify")
                return dep.pk, first
            finally:
                connections.close_all()
        with patch("simulator.nowpayments.create_payment",side_effect=response) as send:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(enter,range(2)))
            self.assertEqual(send.call_count,1)
        self.assertEqual(len({pk for pk,_ in results}),1)
        self.assertEqual(sum(first for _,first in results),1)
        self.assertEqual(Deposit.objects.count(),1)
        self.assertEqual(PSPIntent.objects.get().state,"linked")
