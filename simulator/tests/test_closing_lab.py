from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from simulator.close_models import advance, ClosingEvent, ClosingTrial, compare
from simulator.models import Deposit, PayoutAttempt, Wallet, WalletTransaction as Tx, WithdrawalRequest
from simulator.reconciliation import cash_totals, aging_withdrawals, pending_deposits, unmatched_credits, wallet_check
from .factories import make_user
from .test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified
from .test_withdrawal_economics import _make_attempt


def post(dep):
    if not dep.credited_at:
        dep.credited_at = timezone.now()
        dep.save(update_fields=["credited_at"])
    wallet, _ = Wallet.objects.get_or_create(user=dep.user)
    amount = dep.confirmed_amount_usd if dep.confirmed_amount_usd is not None else dep.amount_usd
    return Tx.objects.create(wallet=wallet, tx_type=Tx.TX_DEPOSIT, amount=amount, balance_after=amount, deposit=dep)


def paid(wr, when=None):
    attempt = _make_attempt(wr, status=PayoutAttempt.STATUS_COMPLETED)
    attempt.completed_at = when or timezone.now()
    attempt.save(update_fields=["completed_at"])
    return attempt


class Reconciliation(TestCase):
    def setUp(self):
        self.user = make_user()
        self.now = timezone.now()
        self.dep = Deposit.objects.create(user=self.user, amount_usd=30, confirmed_amount_usd=27,
                                          credited=True, credited_at=self.now, crypto_currency="USDT")

    def test_posting_link_in_both_directions(self):
        self.assertEqual(cash_totals()[0], 0)
        tx = post(self.dep)
        self.assertEqual(unmatched_credits(tx.wallet), 0)
        self.assertEqual(cash_totals(start=self.now)[0], 27)
        self.assertEqual(cash_totals(end=self.now)[0], 0)
        self.assertEqual(cash_totals(user_id=make_user().pk)[0], 0)
        tx.deposit = None
        tx.save(update_fields=["deposit"])
        self.assertEqual(unmatched_credits(tx.wallet), 2)
        self.assertEqual(cash_totals()[0], 0)

    def test_duplicates_and_mismatches(self):
        tx = post(self.dep)
        Tx.objects.filter(pk=tx.pk).update(amount=30)
        self.assertEqual(cash_totals()[0], 0)
        Tx.objects.filter(pk=tx.pk).update(amount=27)
        Wallet.objects.filter(pk=tx.wallet_id).update(currency="EUR")
        self.assertEqual(cash_totals()[0], 0)
        Wallet.objects.filter(pk=tx.wallet_id).update(currency="USD")
        post(self.dep)
        self.assertEqual(cash_totals()[0], 0)
        self.assertGreater(unmatched_credits(tx.wallet), 0)

    def test_wrong_owner(self):
        post(self.dep)
        Deposit.objects.filter(pk=self.dep.pk).update(user=make_user())
        self.assertEqual(cash_totals()[0], 0)

    def test_middle_drift_with_correct_total(self):
        tx = post(self.dep)
        Tx.objects.filter(pk=tx.pk).update(balance_after=Decimal("26.99"))
        Tx.objects.create(wallet=tx.wallet, tx_type=Tx.TX_DEPOSIT, amount=1, balance_after=28)
        Wallet.objects.filter(pk=tx.wallet_id).update(available_balance=28)
        result = wallet_check(tx.wallet_id)
        self.assertEqual(result["drift"], 0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["first_mismatch"], tx.pk)
        Tx.objects.filter(pk=tx.pk).update(balance_after=27)
        self.assertTrue(wallet_check(tx.wallet_id)["ok"])

    def withdrawal(self):
        return WithdrawalRequest.objects.create(user=self.user, amount_usd=20, crypto_currency="BTC",
                                                wallet_address="test-only", status=WithdrawalRequest.STATUS_COMPLETED)

    def test_payment_time(self):
        wr = self.withdrawal()
        self.assertEqual(cash_totals()[1], 0)
        paid(wr, self.now)
        self.assertEqual(cash_totals(start=self.now)[1], 20)
        self.assertEqual(cash_totals(end=self.now)[1], 0)

    def test_tasks(self):
        for status in ("failed", "expired", "refunded", "waiting"):
            Deposit.objects.create(user=self.user, amount_usd=30, status=status)
        self.assertEqual(list(pending_deposits().values_list("status", flat=True)), ["waiting"])
        wr = self.withdrawal()
        WithdrawalRequest.objects.filter(pk=wr.pk).update(
            status=WithdrawalRequest.STATUS_APPROVED, created_at=self.now-timedelta(days=4))
        cutoff = self.now-timedelta(days=2)
        self.assertTrue(aging_withdrawals(cutoff).exists())
        _make_attempt(wr, status=PayoutAttempt.STATUS_PROCESSING)
        self.assertFalse(aging_withdrawals(cutoff).exists())


class Lab(TestCase):
    def test_two_signatures_and_reopen(self):
        key = uuid4()
        case = advance(key, 1, 0, "create", "offset")
        self.assertEqual(case.report["closing"], case.report["observed"])
        self.assertEqual(case.report["pending"], 2)
        advance(key, 1, 0, "create", "offset")
        advance(key, 1, 1, "submit", reason="adjust")
        for actor, rev in ((1, 2), (2, 1)):
            with self.assertRaises(ValueError):
                advance(key, actor, rev, "approve", reason="adjust")
        case = advance(key, 2, 2, "approve", reason="adjust")
        self.assertEqual(case.stage, "closed")
        case = advance(key, 2, 3, "reopen", reason="audit")
        self.assertEqual(case.stage, "open")
        self.assertEqual(ClosingEvent.objects.count(), 4)
        self.assertFalse(Wallet.objects.exists())
        self.assertFalse(Tx.objects.exists())

    def test_blocked_cases(self):
        for scenario in ("duplicate", "late", "missing"):
            case = advance(uuid4(), 1, 0, "create", scenario)
            self.assertTrue(case.report["blocked"])
            with self.assertRaises(ValueError):
                advance(case.pk, 1, 1, "submit", reason="adjust")
        self.assertEqual(ClosingEvent.objects.count(), 3)

    def test_review(self):
        key = uuid4()
        advance(key, 1, 0, "create", "short")
        advance(key, 1, 1, "submit", reason="adjust")
        event = ClosingEvent.objects.get(revision=2)
        self.assertEqual(event.proposal, [{"ref": "D-01", "cents": -1}])
        self.assertEqual(advance(key, 2, 2, "return", reason="retry").stage, "open")
        ClosingTrial.objects.filter(pk=key).update(report=compare("ok"))
        with self.assertRaises(ValueError):
            advance(key, 1, 3, "submit", reason="match")

    def test_admin_and_export(self):
        url = reverse("admin:simulator_closingtrial_changelist")
        self.assertNotEqual(self.client.get(url).status_code, 200)
        for privileged in (False, True):
            user = make_user(is_staff=True, is_superuser=privileged)
            _make_totp_device(user)
            self.client.force_login(user)
            _set_2fa_verified(self.client)
            if not privileged:
                self.assertEqual(self.client.get(url).status_code, 403)
        self.assertContains(self.client.get(url), "Crear ensayo")
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(user)
        _set_2fa_verified(csrf)
        data = dict(id=str(uuid4()), revision=0, action="create", scenario="ok")
        self.assertEqual(csrf.post(url, data).status_code, 403)
        self.assertFalse(ClosingTrial.objects.exists())
        res = self.client.post(url, data, follow=True)
        self.assertContains(res, "Solicitar cierre")
        export = self.client.get(url, dict(item=data["id"], csv=1))
        self.assertContains(export, "ENSAYO USD")
        self.assertContains(export, "27.00")
        self.assertNotContains(export, user.username)


from django.db import connection
from django.test import TransactionTestCase
from unittest import skipUnless


@skipUnless(connection.vendor == "postgresql", "Requires database row locks")
class CompetingReviews(TransactionTestCase):
    def test_only_one_signed_closure(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connections

        key = uuid4()
        advance(key, 1, 0, "create", "ok")
        advance(key, 1, 1, "submit", reason="match")
        gate = Barrier(2)

        def close(actor):
            try:
                gate.wait(timeout=10)
                advance(key, actor, 2, "approve", reason="match")
                return True
            except ValueError:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(close, [2, 3])), [False, True])
        self.assertEqual(ClosingEvent.objects.filter(action="approve").count(), 1)
        self.assertEqual(ClosingTrial.objects.get(pk=key).stage, "closed")
