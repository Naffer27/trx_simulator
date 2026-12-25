# simulator/tests/test_withdrawal_second_approval.py
"""Manual approval, mock Luma HTTP, and separate historical withdrawal checks."""
import os
from types import SimpleNamespace
from django.test import override_settings
from simulator.models import TOTPDevice
from simulator.staff_access import revision, SESSION_KEY

from decimal import Decimal
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.cookie import CookieStorage
from django.test import RequestFactory, TestCase

from simulator.admin import (
    WithdrawalRequestAdmin, approve_withdrawals, first_approve_withdrawals,
)
from simulator.models import PayoutAttempt, WalletTransaction, WithdrawalRequest
from simulator.wallet_ledger import debit_wallet
from simulator.tests.factories import make_user, make_wallet


def _admin_request(admin_user):
    req = RequestFactory().post("/admin/")
    req.user = admin_user
    TOTPDevice.objects.get_or_create(user=admin_user, defaults={"confirmed": True, "secret":"synthetic"})
    req.session = {"2fa_verified": True, SESSION_KEY: revision(admin_user.pk)}
    req._messages = CookieStorage(req)
    return req


def _make_pending_wr(user, wallet, amount, required_approvals=None):
    amount = Decimal(amount)
    debit_tx = debit_wallet(wallet.id, amount, WalletTransaction.TX_WITHDRAW, note="test wr")
    wr = WithdrawalRequest.objects.create(
        user=user,
        amount_usd=amount, net_amount=amount - Decimal("1.00"),
        crypto_currency="usdttrc20",
        wallet_address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
        status=WithdrawalRequest.STATUS_PENDING,
        debit_tx=debit_tx,
        required_approvals=(required_approvals if required_approvals is not None else (2 if amount > Decimal("1000") else 1)),
    )
    return wr


def _make_admin():
    return WithdrawalRequestAdmin(WithdrawalRequest, AdminSite())


def _approve(ma, admin_user, wr):
    def reservation(url, *, json, **kwargs):
        assert url == "https://test.invalid/api/v1/withdrawals/"
        assert Decimal(json["net"]) == wr.net_amount
        return SimpleNamespace(status_code=201, json=lambda: dict(
            json, merchant_retained="0.50", luma_fee="0.50", status="CREATED"))
    with patch.dict(os.environ, {"LUMA_PILOT_USER_IDS": str(wr.user_id), "LUMA_PILOT_MAX_USDT": "5000"}), \
         override_settings(NEW_WITHDRAWAL_PROVIDER="luma_manual", LUMA_USD_PER_USDT="1",
                           LUMA_API_KEY="synthetic", LUMA_API_BASE="https://test.invalid"), \
         patch("simulator.luma_withdrawals.requests.post",side_effect=reservation) as send, \
         patch("simulator.tasks.send_email_async.delay"):
        approve_withdrawals(ma, _admin_request(admin_user), WithdrawalRequest.objects.filter(pk=wr.pk))
        return send


class RequiredApprovalsBoundaryTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.wallet = make_wallet(self.user, initial_balance=Decimal("10000"))

    def test_exactly_1000_needs_one_approval(self):
        wr = _make_pending_wr(self.user, self.wallet, "1000.00")
        self.assertEqual(wr.required_approvals, 1)

    def test_1000_01_needs_two_approvals(self):
        wr = _make_pending_wr(self.user, self.wallet, "1000.01")
        self.assertEqual(wr.required_approvals, 2)


@override_settings(STAFF_ACCESS_ENFORCED=True)
class SingleApprovalTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.wallet = make_wallet(self.user, initial_balance=Decimal("10000"))
        self.admin = make_user(is_staff=True, is_superuser=True)

    def test_required_approvals_1_processes_directly(self):
        wr = _make_pending_wr(self.user, self.wallet, "1000.00")
        ma = _make_admin()
        with patch("simulator.payout_orchestrator.submit_withdrawal_to_provider") as spy:
            spy.side_effect = lambda *a, **k: {"outcome": "processing"}
            _approve(ma, self.admin, wr)
            spy.assert_called_once()
        wr.refresh_from_db()

    def test_required_approvals_1_actually_processes_end_to_end(self):
        wr = _make_pending_wr(self.user, self.wallet, "500.00")
        ma = _make_admin()
        _approve(ma, self.admin, wr)
        wr.refresh_from_db()
        self.assertEqual(wr.status, WithdrawalRequest.STATUS_PROCESSING)
        self.assertEqual(PayoutAttempt.objects.filter(withdrawal_request=wr).count(), 1)


@override_settings(STAFF_ACCESS_ENFORCED=True)
class DualApprovalTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.wallet = make_wallet(self.user, initial_balance=Decimal("10000"))
        self.admin_a = make_user(username="admin_a", is_staff=True, is_superuser=True)
        self.admin_b = make_user(username="admin_b", is_staff=True, is_superuser=True)

    def test_approve_before_first_approval_is_blocked(self):
        wr = _make_pending_wr(self.user, self.wallet, "2500.00")
        ma = _make_admin()
        with patch("simulator.payout_orchestrator.submit_withdrawal_to_provider") as spy:
            _approve(ma, self.admin_a, wr)
            spy.assert_not_called()
        wr.refresh_from_db()
        self.assertEqual(wr.status, WithdrawalRequest.STATUS_PENDING)
        self.assertIsNone(wr.second_approved_by)

    def test_first_approve_records_without_calling_provider(self):
        wr = _make_pending_wr(self.user, self.wallet, "2500.00")
        ma = _make_admin()
        with patch("simulator.payout_orchestrator.submit_withdrawal_to_provider") as spy:
            first_approve_withdrawals(ma, _admin_request(self.admin_a), WithdrawalRequest.objects.filter(pk=wr.pk))
            spy.assert_not_called()
        wr.refresh_from_db()
        self.assertEqual(wr.first_approved_by_id, self.admin_a.id)
        self.assertIsNotNone(wr.first_approved_at)
        self.assertEqual(wr.status, WithdrawalRequest.STATUS_PENDING)

    def test_same_admin_cannot_be_both_approvers(self):
        wr = _make_pending_wr(self.user, self.wallet, "2500.00")
        ma = _make_admin()
        first_approve_withdrawals(ma, _admin_request(self.admin_a), WithdrawalRequest.objects.filter(pk=wr.pk))
        with patch("simulator.payout_orchestrator.submit_withdrawal_to_provider") as spy:
            _approve(ma, self.admin_a, wr)  # same admin tries to second-approve
            spy.assert_not_called()
        wr.refresh_from_db()
        self.assertEqual(wr.status, WithdrawalRequest.STATUS_PENDING)
        self.assertIsNone(wr.second_approved_by)

    def test_different_admin_second_approval_succeeds(self):
        wr = _make_pending_wr(self.user, self.wallet, "2500.00")
        ma = _make_admin()
        first_approve_withdrawals(ma, _admin_request(self.admin_a), WithdrawalRequest.objects.filter(pk=wr.pk))
        with patch("simulator.payout_orchestrator.submit_withdrawal_to_provider") as spy:
            spy.side_effect = lambda *a, **k: {"outcome": "processing"}
            _approve(ma, self.admin_b, wr)
            spy.assert_called_once()
        wr.refresh_from_db()
        self.assertEqual(wr.second_approved_by_id, self.admin_b.id)
        self.assertIsNotNone(wr.second_approved_at)

    def test_two_admins_end_to_end_creates_exactly_one_payout_attempt(self):
        wr = _make_pending_wr(self.user, self.wallet, "1500.00")
        ma = _make_admin()
        first_approve_withdrawals(ma, _admin_request(self.admin_a), WithdrawalRequest.objects.filter(pk=wr.pk))
        _approve(ma, self.admin_b, wr).assert_called_once()
        wr.refresh_from_db()
        self.assertEqual(wr.status, WithdrawalRequest.STATUS_PROCESSING)
        self.assertEqual(PayoutAttempt.objects.filter(withdrawal_request=wr).count(), 1)

    def test_first_approve_noop_for_required_approvals_1(self):
        wr = _make_pending_wr(self.user, self.wallet, "500.00")
        ma = _make_admin()
        first_approve_withdrawals(ma, _admin_request(self.admin_a), WithdrawalRequest.objects.filter(pk=wr.pk))
        wr.refresh_from_db()
        self.assertIsNone(wr.first_approved_by)
        # Normal approve still works for it.
        _approve(ma, self.admin_a, wr)
        wr.refresh_from_db()
        self.assertEqual(wr.status, WithdrawalRequest.STATUS_PROCESSING)


@override_settings(STAFF_ACCESS_ENFORCED=True)
class HistoricalWithdrawalRequestTests(TestCase):
    """Legacy-shaped rows (required_approvals default=1, no otp_challenge) —
    the exact shape of every WithdrawalRequest created before this block."""

    def test_legacy_btc_row_stays_pending_without_eligible_adapter(self):
        user = make_user()
        wallet = make_wallet(user, initial_balance=Decimal("1000"))
        admin_user = make_user(is_staff=True, is_superuser=True)
        # Deliberately NOT passing required_approvals — exercises the model
        # default (1), exactly like a pre-existing DB row after migration.
        debit_tx = debit_wallet(wallet.id, Decimal("100"), WalletTransaction.TX_WITHDRAW, note="legacy")
        wr = WithdrawalRequest.objects.create(
            user=user, amount_usd=Decimal("100"), crypto_currency="btc",
            wallet_address="bc1qtest000000000000000000000000000000000",
            status=WithdrawalRequest.STATUS_PENDING, debit_tx=debit_tx,
        )
        self.assertEqual(wr.required_approvals, 1)
        ma = _make_admin()
        _approve(ma, admin_user, wr).assert_not_called()
        wr.refresh_from_db()
        self.assertEqual(wr.status, WithdrawalRequest.STATUS_PENDING)
        self.assertFalse(PayoutAttempt.objects.filter(withdrawal_request=wr).exists())
