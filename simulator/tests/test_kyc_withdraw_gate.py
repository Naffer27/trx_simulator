# simulator/tests/test_kyc_withdraw_gate.py
"""
KYC gate on withdrawals — ensures only KYC-approved users can initiate
withdrawals and that the banner is shown when KYC is not approved.

WITHDRAWAL-SECURITY-EXTENSION-01 note: the withdrawal flow is now two
steps. The KYC gate itself is UNCHANGED — still checked at step 1, before
anything else — so "blocked" means "no WithdrawalEmailOTPChallenge
created" and "approved" means step 1 creates a challenge (WithdrawalRequest
+ debit only happen after the email-OTP step).

Covers:
  1.  No KYC profile → blocked, no challenge, wallet unchanged.
  2.  KYC status not_started → blocked.
  3.  KYC status pending → blocked.
  4.  KYC status rejected → blocked.
  5.  Any non-approved status → wallet balance unchanged.
  6.  Any non-approved status → no WithdrawalEmailOTPChallenge created.
  7.  KYC approved → passes gate, challenge created; completing the email
      OTP step then creates the WithdrawalRequest as PENDING.
  8.  KYC approved (full flow) → wallet debited.
  9.  Banner shown on GET when KYC not approved (no profile).
  10. Banner shown on GET when KYC pending.
  11. Banner contains /kyc/ link.
  12. Banner NOT shown when KYC approved.
  13. POST with blocked KYC → returns 200 with KYC error message.
  14. POST with blocked KYC → returns 200, not redirect.
"""
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.contrib.auth import get_user_model

from simulator.models import KYCProfile, WithdrawalEmailOTPChallenge, WithdrawalRequest, TOTPDevice
from simulator.tests.factories import make_user, make_wallet, make_verified_withdrawal_wallet
from simulator.tests.withdrawal_flow_helpers import (
    PATCH_EMAIL as _PATCH_OTP_EMAIL, configure_kyc_withdrawal_trial, full_withdraw_flow,
)

User = get_user_model()

WITHDRAW_URL = "/withdraw/"

_PATCH_RATELIMIT = patch("simulator.ratelimit.rate_check", return_value=(True, 0))
_PATCH_TOTP      = patch("simulator.two_factor.verify_totp_code", return_value=True)
_PATCH_EMAIL     = patch("simulator.tasks.send_email_async.delay")


def _make_device(user) -> TOTPDevice:
    return TOTPDevice.objects.create(
        user=user,
        secret="b64:MFSWS3TFMJPXI6TFNFXW4IDXNFXQ====",
        confirmed=True,
    )


def _wr_payload(amount="1500.00", wallet_pk=""):
    return {
        "amount_usd":      amount,
        "crypto_currency": "usdttrc20",
        "wallet_address":  str(wallet_pk),
        "otp_code":        "000000",
    }


def _set_kyc(user, status):
    kyc, _ = KYCProfile.objects.get_or_create(user=user)
    kyc.status = status
    kyc.legal_name = "Test User"
    kyc.country = "Venezuela"
    kyc.document_type = "national_id"
    kyc.save()
    return kyc


class KYCGateBlockedTests(TestCase):
    """All non-approved KYC states block the withdrawal POST."""

    def setUp(self):
        _PATCH_RATELIMIT.start()
        _PATCH_TOTP.start()
        _PATCH_EMAIL.start()
        self.user   = make_user()
        self.wallet = make_wallet(self.user, initial_balance=Decimal("5000"))
        configure_kyc_withdrawal_trial(self, self.user)
        _make_device(self.user)
        self.vw = make_verified_withdrawal_wallet(self.user)
        self.client.force_login(self.user)

    def tearDown(self):
        _PATCH_RATELIMIT.stop()
        _PATCH_TOTP.stop()
        _PATCH_EMAIL.stop()

    def _post(self):
        return self.client.post(WITHDRAW_URL, _wr_payload(wallet_pk=self.vw.pk))

    def test_no_kyc_profile_blocks_withdrawal(self):
        r = self._post()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(WithdrawalEmailOTPChallenge.objects.filter(user=self.user).count(), 0)

    def test_kyc_not_started_blocks_withdrawal(self):
        _set_kyc(self.user, KYCProfile.STATUS_NOT_STARTED)
        r = self._post()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(WithdrawalEmailOTPChallenge.objects.filter(user=self.user).count(), 0)

    def test_kyc_pending_blocks_withdrawal(self):
        _set_kyc(self.user, KYCProfile.STATUS_PENDING)
        self.assertEqual(self._post().status_code, 200)
        self.assertEqual(WithdrawalEmailOTPChallenge.objects.filter(user=self.user).count(), 0)

    def test_kyc_rejected_blocks_withdrawal(self):
        _set_kyc(self.user, KYCProfile.STATUS_REJECTED)
        self.assertEqual(self._post().status_code, 200)
        self.assertEqual(WithdrawalEmailOTPChallenge.objects.filter(user=self.user).count(), 0)

    def test_kyc_blocked_wallet_balance_unchanged(self):
        _set_kyc(self.user, KYCProfile.STATUS_PENDING)
        self._post()
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, Decimal("5000"))

    def test_no_kyc_wallet_balance_unchanged(self):
        self._post()
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, Decimal("5000"))

    def test_kyc_rejected_no_wr_created(self):
        _set_kyc(self.user, KYCProfile.STATUS_REJECTED)
        self._post()
        self.assertEqual(WithdrawalRequest.objects.filter(user=self.user).count(), 0)

    def test_kyc_blocked_returns_200_not_redirect(self):
        _set_kyc(self.user, KYCProfile.STATUS_PENDING)
        self.assertEqual(self._post().status_code, 200)

    def test_kyc_blocked_shows_kyc_in_error(self):
        _set_kyc(self.user, KYCProfile.STATUS_PENDING)
        r = self._post()
        self.assertContains(r, "KYC")


class KYCGateApprovedTests(TestCase):
    """KYC-approved users pass the gate and proceed to create WR."""

    def setUp(self):
        _PATCH_RATELIMIT.start()
        _PATCH_TOTP.start()
        _PATCH_EMAIL.start()
        self.user   = make_user()
        self.wallet = make_wallet(self.user, initial_balance=Decimal("5000"))
        configure_kyc_withdrawal_trial(self, self.user)
        _make_device(self.user)
        _set_kyc(self.user, KYCProfile.STATUS_APPROVED)
        self.vw = make_verified_withdrawal_wallet(self.user)
        self.client.force_login(self.user)

    def tearDown(self):
        _PATCH_RATELIMIT.stop()
        _PATCH_TOTP.stop()
        _PATCH_EMAIL.stop()

    def test_approved_kyc_creates_challenge(self):
        self.client.post(WITHDRAW_URL, _wr_payload(wallet_pk=self.vw.pk))
        self.assertEqual(WithdrawalEmailOTPChallenge.objects.filter(user=self.user).count(), 1)
        self.assertEqual(WithdrawalRequest.objects.filter(user=self.user).count(), 0)

    def test_approved_kyc_full_flow_creates_pending_wr_and_debits(self):
        with _PATCH_OTP_EMAIL:
            r1, r2, challenge = full_withdraw_flow(
                self.client, self.user, verified_wallet=self.vw, amount_usd=Decimal("1500.00"),
            )
        wr = WithdrawalRequest.objects.filter(user=self.user).first()
        self.assertIsNotNone(wr)
        self.assertEqual(wr.status, WithdrawalRequest.STATUS_PENDING)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, Decimal("3500.00"))


    def test_recheck_before_final_debit(self):
        from simulator.tests.withdrawal_flow_helpers import (
            fixed_otp_code, submit_withdraw_request, submit_withdraw_otp,
        )
        with fixed_otp_code() as otp:
            _, challenge = submit_withdraw_request(self.client, self.user,
                verified_wallet=self.vw, amount_usd=Decimal("25.00"))
        self.assertIsNotNone(challenge)
        _set_kyc(self.user, KYCProfile.STATUS_REJECTED)
        with patch("simulator.payout_routing.new_withdrawal_adapter") as adapter:
            submit_withdraw_otp(self.client, challenge, otp)
            adapter.assert_not_called()
        self.wallet.refresh_from_db()
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, WithdrawalEmailOTPChallenge.STATUS_EXPIRED)
        self.assertEqual(self.wallet.available_balance, Decimal("5000"))
        _set_kyc(self.user, KYCProfile.STATUS_APPROVED)
        self.client.get("/withdraw/otp/")
        self.assertFalse(WithdrawalRequest.objects.filter(user=self.user).exists())

    def test_pilot_blocks_without_permission_or_over_limit_even_if_approved(self):
        import os
        for who, amount in [("", "25.00"), (str(self.user.pk), "25.01")]:
            with patch.dict(os.environ, {"LUMA_PILOT_USER_IDS": who, "LUMA_PILOT_MAX_USDT": "25"}):
                response = self.client.post(WITHDRAW_URL, _wr_payload(amount, self.vw.pk))
                self.assertRedirects(response, WITHDRAW_URL, fetch_redirect_response=False)
        self.assertFalse(WithdrawalEmailOTPChallenge.objects.filter(user=self.user).exists())
        self.assertFalse(WithdrawalRequest.objects.filter(user=self.user).exists())


class KYCBannerTests(TestCase):
    """KYC banner is shown when KYC is not approved; hidden when approved.

    FIX-WITHDRAW-RATELIMIT-TEST-ISOLATION-01 — this class GETs the REAL
    withdraw view (@rate_limit("withdraw", limit=5, window=60,
    by="user")), which increments a real, Redis-backed, TTL'd (60s)
    counter keyed by user pk (trx:rl:withdraw:u<pk>). Redis is NOT reset
    between tests the way the DB is, and SQLite reuses small integer pks
    across tests once each test's transaction rolls back — so a large
    combined run (many other withdrawal test files creating users ahead
    of this class) can leave this class's own low-numbered pks already
    sitting near/over the 5-per-60s threshold, causing HTTP 429 instead
    of 200 (confirmed root cause, reproduced in the broader withdrawal
    regression bundle — 16/16 clean in isolation). Same pattern as
    AUDIT04B-ORDER-FLAKE-01 and FIX-DEPOSIT-CALLBACK-RATELIMIT-TEST-
    ISOLATION-01. _cleanup_withdraw_rate_limit() clears only this
    endpoint's own keys, before AND after every test, so this class can
    never leak into (or be leaked into by) any other run.
    """

    def _cleanup_withdraw_rate_limit(self):
        from simulator.ratelimit import _get_rl_redis, _RL_PREFIX
        r = _get_rl_redis()
        keys = r.keys(f"{_RL_PREFIX}withdraw:*")
        if keys:
            r.delete(*keys)

    def setUp(self):
        self._cleanup_withdraw_rate_limit()
        self.user = make_user()
        make_wallet(self.user, initial_balance=Decimal("100"))
        self.client.force_login(self.user)

    def tearDown(self):
        self._cleanup_withdraw_rate_limit()
        super().tearDown()

    def test_banner_shown_on_get_when_no_kyc(self):
        resp = self.client.get(WITHDRAW_URL)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Verificación KYC requerida")

    def test_banner_contains_kyc_link(self):
        resp = self.client.get(WITHDRAW_URL)
        self.assertContains(resp, "/kyc/")

    def test_banner_shown_for_pending_kyc(self):
        _set_kyc(self.user, KYCProfile.STATUS_PENDING)
        resp = self.client.get(WITHDRAW_URL)
        self.assertContains(resp, "Verificación KYC requerida")

    def test_banner_shown_for_rejected_kyc(self):
        _set_kyc(self.user, KYCProfile.STATUS_REJECTED)
        resp = self.client.get(WITHDRAW_URL)
        self.assertContains(resp, "Verificación KYC requerida")

    def test_banner_not_shown_for_approved_kyc(self):
        _set_kyc(self.user, KYCProfile.STATUS_APPROVED)
        resp = self.client.get(WITHDRAW_URL)
        self.assertNotIn("Verificación KYC requerida", resp.content.decode())
