"""Punto 41. Recorrido de recuperación y navegación con la política de personal activa."""
import secrets
import time
from io import StringIO
from unittest.mock import patch

import pyotp
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from simulator.broker_audit import EV_2FA_DISABLED_EMERGENCY, EV_2FA_ENABLED
from simulator.models import BrokerAuditEvent, TOTPDevice
from simulator.staff_access import OPS, financial_roles
from .factories import make_user
from .test_staff_access import perm


@override_settings(
    STAFF_ACCESS_ENFORCED=True,
    TOTP_ADMIN_TREASURY_REQUIRED=True,
    TOTP_STAFF_REQUIRED=True,
    TOTP_ENCRYPTION_KEY=Fernet.generate_key().decode(),
)
class StaffRecoveryTests(TestCase):
    def setUp(self):
        self.user = make_user(username="mb41_staff", is_staff=True)
        self.credentials = {"username": self.user.username, "password": secrets.token_urlsafe()}
        self.user.set_password(self.credentials["password"])
        self.user.save()
        self.user.user_permissions.add(perm(OPS), perm("view_treasuryoperationrequest"))
        self.setup_url = reverse("simulator:totp_setup")
        self.verify = reverse("simulator:totp_verify")
        self.ops = reverse("simulator:ops_panel")
        self.login = reverse("simulator:login")
        self.treasury = reverse("admin:simulator_treasuryoperationrequest_changelist")
        self.client.force_login(self.user)

    def start(self, client):
        response = client.get(self.setup_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        return response.context["raw_secret"]

    def submit(self, secret, client=None):
        return (client or self.client).post(
            self.setup_url, {"secret": secret, "code": pyotp.TOTP(secret).now()}
        )

    def enroll(self):
        secret = self.start(self.client)
        old = self.client.session.session_key
        result = self.submit(secret)
        self.assertEqual(result.status_code, 302)
        self.assertNotEqual(old, self.client.session.session_key)
        self.assertTrue(self.client.session["2fa_verified"])
        device = TOTPDevice.objects.get(user=self.user, confirmed=True)
        self.assertTrue(device.secret.startswith("fernet:"))
        self.assertEqual(self.client.get(self.ops).status_code, 200)
        return secret

    def test_encrypted_recovery_invalidates_old_session_and_preserves_roles(self):
        first = self.enroll()
        old = self.client
        call_command("disable_2fa", self.user.username, confirm=True,
                     stdout=StringIO(), stderr=StringIO())
        events = BrokerAuditEvent.objects.filter(user=self.user)
        self.assertEqual(events.filter(event_type=EV_2FA_DISABLED_EMERGENCY).count(), 1)
        self.client = Client()
        self.assertEqual(self.client.post(self.login, self.credentials).status_code, 302)
        self.assertRedirects(self.client.get(self.ops), self.setup_url, fetch_redirect_response=False)
        second = self.enroll()
        self.assertNotEqual(first, second)
        self.assertEqual(events.filter(event_type=EV_2FA_ENABLED).count(), 2)
        self.assertRedirects(old.get(self.ops), self.login, fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", old.session)
        self.assertEqual(financial_roles(self.user.pk), set())
        self.client.logout()
        self.assertRedirects(self.client.post(self.login, self.credentials),
                             reverse("simulator:login_2fa"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)
        result = self.client.post(reverse("simulator:login_2fa"), {"code": pyotp.TOTP(second).now()})
        self.assertEqual(result.status_code, 302)
        self.assertTrue(self.client.session["2fa_verified"])
        self.assertEqual(self.client.get(self.ops).status_code, 200)

    def test_only_first_session_can_complete_setup(self):
        other = Client()
        other.force_login(self.user)
        pending = self.start(other)
        self.enroll()
        before = TOTPDevice.objects.get(user=self.user).secret
        self.assertEqual(self.submit(pending, other).status_code, 401)
        self.assertEqual(TOTPDevice.objects.get(user=self.user).secret, before)

    def test_enrolment_bound_to_session_and_server_secret(self):
        other = Client()
        other.force_login(self.user)
        self.start(self.client)
        response = self.submit(self.start(other))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TOTPDevice.objects.filter(user=self.user).exists())
        self.assertNotIn("2fa_verified", self.client.session)

    def test_expired_setup_requires_new_qr(self):
        secret = self.start(self.client)
        future = time.time() + 610
        with patch("django.core.signing.time.time", return_value=future):
            self.assertRedirects(self.submit(secret), self.setup_url, fetch_redirect_response=False)
        self.assertFalse(TOTPDevice.objects.filter(user=self.user).exists())

    def test_active_device_must_not_be_replaced_by_setup(self):
        self.enroll()
        original = TOTPDevice.objects.get(user=self.user).secret
        self.assertEqual(self.submit(pyotp.random_base32()).status_code, 403)
        other = Client()
        other.force_login(self.user)
        self.assertRedirects(other.get(self.setup_url), self.verify, fetch_redirect_response=False)
        self.assertEqual(self.submit(pyotp.random_base32(), other).status_code, 403)
        self.assertEqual(TOTPDevice.objects.get(user=self.user).secret, original)

    def test_filter_after_first_setup(self):
        target = self.treasury + "?status=PENDING&o=-1&p=2"
        response = self.client.get(target + "&next=ignored&q=private")
        self.assertRedirects(response, self.setup_url, fetch_redirect_response=False)
        self.assertEqual(self.client.session["2fa_next"], target)
        self.assertRedirects(self.submit(self.start(self.client)), target, fetch_redirect_response=False)
        self.assertNotIn("2fa_next", self.client.session)

    def test_invalid_or_ambiguous_filters_are_not_kept(self):
        self.client.get(self.treasury + "?status=PENDING&status=APPROVED&o=abc&p=-1&extra=ignored")
        self.assertEqual(self.client.session["2fa_next"], self.treasury)

    def test_only_local_return_paths_are_consumed_once(self):
        self.enroll()
        for url in ("https://example.invalid/", "//example.invalid/", "/%2Fexample.invalid/", "/bad%0A"):
            with self.subTest(url=url):
                session = self.client.session
                session["2fa_next"] = url
                session.save()
                self.assertRedirects(self.client.get(self.verify), reverse("simulator:home"),
                                     fetch_redirect_response=False)
                self.assertNotIn("2fa_next", self.client.session)
