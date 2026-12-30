"""Isolated web sign-up, catalogue and queue regressions, including PostgreSQL races."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.db import connection, connections, IntegrityError
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from simulator.crm_metrics import build_metrics
from simulator.forms import DuplicateRegistration, RegisterForm
from simulator.models import (
    CustomerNotice, EmailVerification, InternalTransfer, OpeningReceipt,
    TradingAccount, Wallet, WalletTransaction,
)
from simulator.onboarding import handoff
from simulator.ops_history import _customer_report
from .factories import make_user, make_wallet
from .staff_session import staff_session
from .test_account_products_flow import _make_demo_product, _make_product
from .test_register_clean import _VALID_REGISTER

User = get_user_model()
QUEUE = "simulator.tasks.send_email_async.delay"
OPEN = "/accounts/create/"


class CustomerTests(TestCase):
    def setUp(self):
        mock = patch(QUEUE)
        self.mail = mock.start()
        self.addCleanup(mock.stop)

    def sign_up(self):
        result = self.client.post("/register/", _VALID_REGISTER)
        self.assertEqual(result.status_code, 302)
        return User.objects.get(username=_VALID_REGISTER["username"])

    def demo(self):
        return {"product_id": _make_demo_product().pk, "opening_id": str(uuid4()),
                "demo_initial_balance": "1500.25"}

    def test_free_start_then_demo(self):
        user = self.sign_up()
        self.assertFalse(user.email_verification.verified)
        self.assertFalse(TradingAccount.objects.exists())
        self.assertEqual(self.mail.call_count, 2)
        self.client.post(OPEN, self.demo())
        self.assertEqual(TradingAccount.objects.get(user=user).balance, Decimal("1500.25"))
        self.assertEqual(Wallet.objects.get(user=user).available_balance, 0)
        self.assertFalse(WalletTransaction.objects.exists())
        self.assertEqual(CustomerNotice.objects.filter(state="queued").count(), 3)

    def test_two_prevalidated_forms(self):
        a = RegisterForm(_VALID_REGISTER)
        b = RegisterForm(dict(_VALID_REGISTER, username="otro", email=_VALID_REGISTER["email"].upper()))
        self.assertTrue(a.is_valid() and b.is_valid())
        a.save()
        with self.assertRaises(DuplicateRegistration):
            b.save()
        self.assertEqual(User.objects.count(), 1)

    def test_atomic_signup(self):
        with patch("simulator.views.EmailVerification.objects.create", side_effect=RuntimeError):
            result = self.client.post("/register/", _VALID_REGISTER)
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.context["form"].non_field_errors())
        for model in (User, Wallet, EmailVerification, CustomerNotice):
            self.assertFalse(model.objects.exists())
        self.mail.assert_not_called()
        self.sign_up()

    @override_settings(ADMINS=[("Registro", "avisos@example.org")])
    def test_independent_notices_after_broker_failure(self):
        self.mail.side_effect = [RuntimeError, None, None]
        self.sign_up()
        self.assertEqual(self.mail.call_args.kwargs["recipient_list"], ["avisos@example.org"])
        row = CustomerNotice.objects.get(state="pending")
        self.assertEqual(row.kind, "verify")
        self.assertEqual(handoff(row.pk), "skipped")
        CustomerNotice.objects.filter(pk=row.pk).update(due_at=timezone.now())
        for _ in range(2):
            call_command("retry_customer_notices", apply=True, stdout=StringIO())
        self.assertEqual(self.mail.call_count, 3)
        self.assertEqual(CustomerNotice.objects.filter(state="queued").count(), 2)
        self.assertEqual(User.objects.count(), 1)

    def test_manual_resend_replaces_delayed_attempt(self):
        self.mail.side_effect = [RuntimeError, None, None]
        self.sign_up()
        self.client.post(reverse("simulator:resend_verification"))
        self.assertEqual(CustomerNotice.objects.filter(kind="verify", state="cancelled").count(), 1)
        self.assertEqual(CustomerNotice.objects.filter(kind="verify", state="queued").count(), 1)

    def test_changed_recipient_cancels_old_notices(self):
        self.mail.side_effect = RuntimeError()
        user = self.sign_up()
        User.objects.filter(pk=user.pk).update(email="otro@example.org")
        CustomerNotice.objects.update(due_at=timezone.now())
        call_command("retry_customer_notices", apply=True, stdout=StringIO())
        self.assertEqual(CustomerNotice.objects.filter(state="cancelled").count(), 2)
        self.assertEqual(self.mail.call_count, 2)

    def test_pending_without_verification_and_seven_day_scope(self):
        staff = make_user(is_superuser=True, is_staff=True)
        make_user(is_staff=True)
        make_user(is_superuser=True)
        old = make_user()
        User.objects.filter(pk=old.pk).update(date_joined=timezone.now()-timedelta(days=8))
        user = self.sign_up()
        EmailVerification.objects.filter(user=user).delete()
        now = timezone.now()
        req = RequestFactory().get("/")
        req.user = staff
        counts = _customer_report(req, now).counts()
        self.assertEqual((counts["new"], counts["all"], counts["pending"]), (1, 2, 1))
        for period, state in (("7d", "new"), ("all", "all")):
            self.assertEqual(build_metrics(now=now, period=period)["totals"]["registrations"], counts[state])

    def test_profile_confirmation(self):
        user = self.sign_up()
        r = self.client.post("/profile/", {"first_name": "Ana", "last_name": "Ejemplo"}, follow=True)
        self.assertContains(r, 'class="saved-banner"')
        user.refresh_from_db()
        self.assertEqual(user.first_name, "Ana")

    @override_settings(TOTP_STAFF_REQUIRED=False)
    def test_admin_card_respects_model_permissions(self):
        user = self.sign_up()
        url = reverse("admin:auth_user_change", args=[user.pk])
        staff = make_user(is_staff=True)
        staff.user_permissions.add(Permission.objects.get(content_type__app_label="auth", codename="view_user"))
        staff_session(self.client, staff)
        denied = self.client.get(url)
        self.assertEqual(denied.status_code, 200)
        self.assertNotContains(denied, "Resumen del cliente")
        staff_session(self.client, make_user(is_staff=True, is_superuser=True))
        visible = self.client.get(url)
        self.assertContains(visible, "Resumen del cliente")
        self.assertEqual(set(dict(visible.context["mb_customer"])),
                         {"Correo", "Identidad", "DEMO", "Reales", "Fondeo", "Afiliación IB"})

    def test_each_render_has_two_distinct_fresh_ids(self):
        self.sign_up()
        ids = set()
        for _ in range(2):
            r = self.client.get("/accounts/open/")
            self.assertContains(r, 'name="opening_id"', count=2)
            for k in ("demo_opening_id", "real_opening_id"):
                ids.add(str(r.context[k]))
                self.assertContains(r, str(r.context[k]))
        self.assertEqual(len(ids), 4)

    def test_confirmation_failure_repeat_and_new_intent(self):
        self.sign_up()
        data = self.demo()
        self.mail.side_effect = RuntimeError()
        r = self.client.post(OPEN, data)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(TradingAccount.objects.count(), 1)
        self.assertEqual(CustomerNotice.objects.get(kind="account").state, "pending")
        self.mail.side_effect = None
        self.client.post(OPEN, data)
        self.client.post(OPEN, dict(data, demo_initial_balance="2500"))
        self.assertEqual(TradingAccount.objects.count(), 1)
        self.client.post(OPEN, dict(data, opening_id=str(uuid4())))
        self.assertEqual(TradingAccount.objects.count(), 2)
        CustomerNotice.objects.update(due_at=timezone.now())
        call_command("retry_customer_notices", apply=True, stdout=StringIO())
        self.assertEqual(CustomerNotice.objects.filter(kind="account", state="queued").count(), 2)

    def test_old_tab_without_token(self):
        self.sign_up()
        data = self.demo()
        data.pop("opening_id")
        for _ in range(2):
            self.client.post(OPEN, data)
        self.assertEqual(TradingAccount.objects.count(), 1)

    def test_bad_form_has_no_effect(self):
        self.sign_up()
        data = self.demo()
        for values in ({"opening_id": "invalid"}, {"demo_initial_balance": "49.99"}):
            self.client.post(OPEN, dict(data, **values))
        self.assertFalse(OpeningReceipt.objects.exists())
        self.assertFalse(TradingAccount.objects.exists())

    def test_receipt_rolls_back_with_account(self):
        self.sign_up()
        data = self.demo()
        with patch("simulator.onboarding.remember", side_effect=IntegrityError):
            self.client.post(OPEN, data)
        self.assertFalse(OpeningReceipt.objects.exists())
        self.assertFalse(TradingAccount.objects.exists())
        self.client.post(OPEN, data)
        self.assertEqual(TradingAccount.objects.count(), 1)

    def test_synthetic_wallet_one_charge_after_mail_failure(self):
        user = make_user(email="test@example.org")
        wallet = make_wallet(user, initial_balance=Decimal("50"))
        self.client.force_login(user)
        data = {"product_id": _make_product().pk, "amount": "50", "opening_id": str(uuid4())}
        self.mail.side_effect = RuntimeError()
        for _ in range(2):
            self.assertEqual(self.client.post(OPEN, data).status_code, 302)
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance, 0)
        self.assertEqual(TradingAccount.objects.get().balance, 50)
        self.assertEqual(InternalTransfer.objects.count(), 1)
        self.assertEqual(CustomerNotice.objects.get().state, "pending")


@skipUnless(connection.vendor == "postgresql", "Concurrent transactions require PostgreSQL")
class ContentionTests(TransactionTestCase):
    def race(self, fn):
        barrier = Barrier(2)
        def worker(i):
            try:
                barrier.wait(timeout=8)
                return fn(i)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(worker, range(2), timeout=25))

    @patch(QUEUE)
    def test_same_email_competing_signup(self, mail):
        def signup(i):
            data = dict(_VALID_REGISTER, username=f"candidate_{i}")
            if i:
                data["email"] = data["email"].upper()
            return Client().post("/register/", data).status_code
        self.assertCountEqual(self.race(signup), [200, 302])
        self.assertEqual([m.objects.count() for m in (User, Wallet, EmailVerification)], [1, 1, 1])
        self.assertEqual(mail.call_count, 2)

    @patch(QUEUE)
    def test_same_demo_competing_requests(self, mail):
        user = make_user(email="fake@example.org", email_verified=False, terms_accepted=False)
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(user)
        data = {"product_id": _make_demo_product().pk, "opening_id": str(uuid4())}
        self.assertEqual(self.race(lambda i: clients[i].post(OPEN, data).status_code), [302, 302])
        self.assertEqual(OpeningReceipt.objects.get().account_id, TradingAccount.objects.get().pk)
        mail.assert_called_once()

    @patch(QUEUE)
    def test_only_one_worker_resubmits(self, mail):
        user = make_user(email="fake@example.org")
        from simulator.onboarding import remember
        pk = remember(user, "staff")
        self.assertCountEqual(self.race(lambda _: handoff(pk)), ["queued", "skipped"])
        mail.assert_called_once()
