"""Withdrawal regression tests with synthetic users, local mail and stubbed HTTPS."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal as D
from threading import Barrier
from unittest.mock import patch

from django.db import connections
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from simulator.luma_withdrawals import LumaManualAdapter
from simulator.models import (
    PayoutAttempt, ProviderCostRecord, TOTPDevice, WalletTransaction, WithdrawalRequest,
)
from simulator.payout_orchestrator import (
    _apply_lookup_outcome, reconcile_processing_payout_attempts, reconcile_unknown_payout_attempts,
)
from simulator.tests.factories import make_user, make_wallet
from simulator.wallet_ledger import debit_wallet
from simulator.staff_access import SESSION_KEY, revision


def verified_staff_request(request):
    TOTPDevice.objects.get_or_create(user=request.user, defaults={"secret": "synthetic", "confirmed": True})
    request.session = {"2fa_verified": True, SESSION_KEY: revision(request.user.pk)}


def login_verified_staff(client, user):
    from .test_staff_2fa_enforcement import _set_2fa_verified
    TOTPDevice.objects.get_or_create(user=user, defaults={"secret": "synthetic", "confirmed": True})
    client.force_login(user)
    _set_2fa_verified(client)


@override_settings(LUMA_API_KEY="fixture", LUMA_API_BASE="https://luma.invalid",
                   PAYOUT_PROCESSING_AGED_RECONCILE_SECONDS=60)
class LumaRecoveryTests(TransactionTestCase):
    def setUp(self):
        self.user = make_user()
        self.wallet = make_wallet(self.user, initial_balance=D("20"))
        self.wr = WithdrawalRequest.objects.create(
            user=self.user, amount_usd=D("20"), fee_rate=D("1.5"), fee_amount=D(".30"),
            net_amount=D("19.70"), crypto_currency="usdttrc20", wallet_address="synthetic-destination",
            status=WithdrawalRequest.STATUS_PROCESSING,
            debit_tx=debit_wallet(self.wallet.pk, D("20"), WalletTransaction.TX_WITHDRAW, note="test"),
        )
        self.attempt = PayoutAttempt.objects.create(
            withdrawal_request=self.wr, provider="luma_manual", attempt_number=1,
            idempotency_key=f"fixture-{self.wr.pk}", requested_amount_usd=D("19.70"),
            requested_asset="usdttrc20", destination_address=self.wr.wallet_address,
            provider_amount=D("19.70"), status=PayoutAttempt.STATUS_UNKNOWN, submitted_at=timezone.now(),
        )
        self.ref = f"money-withdrawal-{self.wr.pk}"
        self.data = dict(id=self.ref, customer_id=f"money-user:{self.user.pk}", currency="USDT",
                         network="USDT_TRC20", destination=self.wr.wallet_address, gross="20",
                         broker_fee="0.30", net="19.70", luma_fee="0.20", merchant_retained="0.10",
                         status="REQUESTED", safe_refund=False, chain_verified=False, tx_hash="")
        self.get = self.enter_patch("simulator.luma_withdrawals.requests.get")
        self.get.return_value.status_code = 200
        self.get.return_value.json.return_value = self.data
        self.post = self.enter_patch("simulator.luma_withdrawals.requests.post")
        self.email = self.enter_patch("simulator.tasks.send_email_async.delay")

    def enter_patch(self, target):
        stub = patch(target)
        self.addCleanup(stub.stop)
        return stub.start()

    def tearDown(self):
        self.post.assert_not_called()

    def age(self):
        PayoutAttempt.objects.filter(pk=self.attempt.pk).update(updated_at=timezone.now()-timedelta(hours=2))

    def reconcile(self):
        self.age()
        return reconcile_processing_payout_attempts()

    def check_bound(self):
        self.wr.refresh_from_db()
        self.attempt.refresh_from_db()
        self.assertEqual(self.wr.np_payout_id, self.ref)
        self.assertEqual(self.attempt.provider_reference, self.ref)
        self.assertEqual(self.wr.crypto_amount, D("19.70"))

    def test_response_lost_then_completed_once(self):
        self.assertEqual(reconcile_unknown_payout_attempts()["resolved"], 1)
        self.check_bound()
        self.assertEqual(self.reconcile()["still_processing"], 1)
        self.email.assert_not_called()
        self.data.update(status="COMPLETED", chain_verified=True, tx_hash="a"*64)
        self.assertEqual(self.reconcile()["resolved"], 1)
        self.assertEqual(self.reconcile()["checked"], 0)
        self.check_bound()
        self.assertEqual(self.wr.status, "completed")
        self.assertEqual(self.attempt.confirmed_amount, D("19.70"))
        self.assertEqual(ProviderCostRecord.objects.count(), 1)
        self.email.assert_called_once()
        self.assertIn("a"*64, self.email.call_args.kwargs["message"])

    def test_response_lost_then_rejected_once(self):
        reconcile_unknown_payout_attempts()
        self.data.update(status="REJECTED", safe_refund=True)
        self.assertEqual(self.reconcile()["resolved"], 1)
        self.assertEqual(self.reconcile()["checked"], 0)
        self.check_bound()
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, D("20"))
        self.assertEqual(self.attempt.status, "failed")
        self.email.assert_called_once()
        self.assertIn("devueltos", self.email.call_args.kwargs["subject"])

    def test_first_lookup_already_terminal(self):
        self.data.update(status="COMPLETED", chain_verified=True, tx_hash="b"*64)
        self.assertEqual(reconcile_unknown_payout_attempts()["resolved"], 1)
        self.check_bound()
        self.assertEqual(self.wr.status, "completed")

    def test_refund_requires_positive_consistent_evidence(self):
        self.get.return_value.status_code = 404
        self.assertEqual(reconcile_unknown_payout_attempts()["resolved"], 0)
        self.get.return_value.status_code = 200
        for change in (dict(status="REJECTED"), dict(status="FAILED", safe_refund=True, tx_hash="c"*64),
                       dict(status="REJECTED", safe_refund=True, chain_verified=True),
                       dict(status="COMPLETED", tx_hash="d"*64), dict(status="COMPLETED", chain_verified=True),
                       dict(status="COMPLETED", safe_refund=True, chain_verified=True, tx_hash="e"*64),
                       dict(id="different"), dict(destination="wrong"), dict(net="19.90"),
                       dict(status="NOT_RESERVED", safe_refund=True, customer_id="other")):
            with self.subTest(change=change):
                self.get.return_value.json.return_value = {**self.data, **change}
                self.assertEqual(reconcile_unknown_payout_attempts()["resolved"], 0)
        self.wallet.refresh_from_db()
        self.attempt.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, 0)
        self.assertEqual(self.attempt.status, "unknown")
        self.assertFalse(self.attempt.provider_reference)
        self.email.assert_not_called()

    def test_changed_reference_between_lookup_and_apply(self):
        self.data.update(status="FAILED", safe_refund=True)
        result = LumaManualAdapter().lookup_payout(self.attempt)
        WithdrawalRequest.objects.filter(pk=self.wr.pk).update(np_payout_id="other")
        self.assertFalse(_apply_lookup_outcome(self.attempt.pk, result, from_label="UNKNOWN"))
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, 0)
        self.email.assert_not_called()

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_reject_only_one_refund_and_notice(self):
        gate = Barrier(2)
        self.data.update(status="REJECTED", safe_refund=True)
        result = LumaManualAdapter().lookup_payout(self.attempt)
        def worker():
            try:
                gate.wait(10)
                return _apply_lookup_outcome(self.attempt.pk, result, from_label="UNKNOWN")
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(worker) for _ in range(2)]
            self.assertCountEqual([job.result(timeout=20) for job in outcomes], [True, False])
        self.check_bound()
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, D("20"))
        self.email.assert_called_once()

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_recovery_only_one_transition(self):
        gate = Barrier(2)
        result = LumaManualAdapter().lookup_payout(self.attempt)
        def worker():
            try:
                gate.wait(10)
                return _apply_lookup_outcome(self.attempt.pk, result, from_label="UNKNOWN")
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(worker) for _ in range(2)]
            self.assertCountEqual([job.result(timeout=20) for job in outcomes], [True, False])
        self.check_bound()
        self.assertEqual(self.attempt.status, "processing")
        self.email.assert_not_called()

    def test_no_automatic_replay_of_historical_missing_references(self):
        PayoutAttempt.objects.filter(pk=self.attempt.pk).update(status="processing")
        self.assertEqual(self.reconcile()["checked"], 0)
        self.get.assert_not_called()
        login_verified_staff(self.client, make_user(is_staff=True, is_superuser=True))
        response = self.client.get(reverse("admin:simulator_payoutattempt_changelist"), {"luma_review":"missing"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].result_list), [self.attempt])
        self.email.assert_not_called()

    def test_rejection_requires_a_public_reason_and_preserves_private_notes(self):
        admin = make_user(is_staff=True, is_superuser=True)
        login_verified_staff(self.client, admin)
        url = reverse("admin:simulator_withdrawalrequest_changelist")
        user = make_user()
        wallet = make_wallet(user, initial_balance=D("20"))
        w = WithdrawalRequest.objects.create(
            user=user, amount_usd=D("20"), crypto_currency="usdttrc20",
            wallet_address="synthetic", admin_note="private test note",
            debit_tx=debit_wallet(wallet.pk, D("20"), WalletTransaction.TX_WITHDRAW, note="test"),
        )
        form = {"action": "reject_withdrawals", "_selected_action": [w.pk]}
        for reason in ("", "not_a_reason"):
            response = self.client.post(url, {**form, "withdraw_reason": reason})
            self.assertContains(response, "Motivo para el cliente")
            w.refresh_from_db()
            self.assertEqual(w.status, "pending")
            self.email.assert_not_called()
        response = self.client.post(url, {**form, "withdraw_reason": "destination"})
        self.assertEqual(response.status_code, 302)
        w.refresh_from_db()
        self.assertEqual(w.status, "rejected")
        self.assertIn("private test note", w.admin_note)
        self.email.assert_called_once()
        self.assertNotIn("private test note", self.email.call_args.kwargs["message"])
        self.assertIn("cartera de destino", self.email.call_args.kwargs["message"])

        self.client.post(url, {**form, "withdraw_reason": "review"})
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance, D("20"))
        self.email.assert_called_once()

    def test_missing_debit_is_not_refundable(self):
        login_verified_staff(self.client, make_user(is_staff=True, is_superuser=True))
        w = WithdrawalRequest.objects.create(user=self.user, amount_usd=D("20"),
                                             crypto_currency="usdttrc20", wallet_address="synthetic")
        self.client.post(reverse("admin:simulator_withdrawalrequest_changelist"),
                         {"action": "reject_withdrawals", "_selected_action": [w.pk], "withdraw_reason": "review"})
        self.wallet.refresh_from_db()
        w.refresh_from_db()
        self.assertEqual(w.status, "pending")
        self.assertEqual(self.wallet.available_balance, 0)
        self.email.assert_not_called()
