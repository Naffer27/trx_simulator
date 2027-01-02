"""Money release checks with disposable users, devices and files only."""
import base64
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pyotp
from django.contrib import admin
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from mt5_bridge.models import Mt5Account
from simulator.models import OwnerRoot, TOTPDevice
from .factories import make_user
from .staff_session import staff_session


@override_settings(STAFF_ACCESS_ENFORCED=True, TOTP_STAFF_REQUIRED=True,
                   TOTP_ADMIN_TREASURY_REQUIRED=True, INTERACTIVE_SESSION_ENABLED=False)
class MoneyAccessTests(TestCase):
    def setUp(self):
        self.owner = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner, established_by="test")
        self.raw = pyotp.random_base32()
        self.device = TOTPDevice.objects.create(
            user=self.owner, confirmed=True,
            secret="b64:" + base64.b64encode(self.raw.encode()).decode(),
        )
        self.center = reverse("admin:money_capacity_center")

    def test_login_preserves_admin_destination_across_totp(self):
        password = secrets.token_urlsafe(24)
        self.owner.set_password(password)
        self.owner.save(update_fields=["password"])
        login = reverse("simulator:login")
        page = self.client.get(login, {"next": self.center}, secure=True)
        self.assertContains(page, f'name="next" value="{self.center}"')
        prompt = self.client.post(login, {"username": self.owner.username,
                                         "password": password, "next": self.center}, secure=True)
        self.assertRedirects(prompt, "/login/2fa/", fetch_redirect_response=False)
        response = self.client.post(prompt.url, {"code": pyotp.TOTP(self.raw).now()}, secure=True)
        self.assertRedirects(response, self.center, fetch_redirect_response=False)
        self.assertEqual(self.client.get(self.center, secure=True).status_code, 200)

    def test_pamm_reconciliation_destination_across_totp(self):
        self.center = reverse("admin:pamm_real_control")
        password = secrets.token_urlsafe(24)
        self.owner.set_password(password)
        self.owner.save(update_fields=["password"])
        login = reverse("simulator:login")
        page = self.client.get(login, {"next": self.center}, secure=True)
        self.assertContains(page, f'name="next" value="{self.center}"')
        prompt = self.client.post(login, {"username": self.owner.username,
                                         "password": password, "next": self.center}, secure=True)
        self.assertRedirects(prompt, "/login/2fa/", fetch_redirect_response=False)
        response = self.client.post(prompt.url, {"code": pyotp.TOTP(self.raw).now()}, secure=True)
        self.assertRedirects(response, self.center, fetch_redirect_response=False)
        self.assertEqual(self.client.get(self.center, secure=True).status_code, 200)

    def test_pamm_distribution_destination_across_totp(self):
        self.center = reverse("admin:pamm_distribution")
        password = secrets.token_urlsafe(24)
        self.owner.set_password(password)
        self.owner.save(update_fields=["password"])
        login = reverse("simulator:login")
        page = self.client.get(login, {"next": self.center}, secure=True)
        self.assertContains(page, f'name="next" value="{self.center}"')
        prompt = self.client.post(login, {"username": self.owner.username,
                                         "password": password, "next": self.center}, secure=True)
        self.assertRedirects(prompt, "/login/2fa/", fetch_redirect_response=False)
        response = self.client.post(prompt.url, {"code": pyotp.TOTP(self.raw).now()}, secure=True)
        self.assertRedirects(response, self.center, fetch_redirect_response=False)
        self.assertEqual(self.client.get(self.center, secure=True).status_code, 200)

    def test_pamm_fees_destination_across_totp(self):
        self.center = reverse("admin:pamm_fees")
        password = secrets.token_urlsafe(24)
        self.owner.set_password(password)
        self.owner.save(update_fields=["password"])
        login = reverse("simulator:login")
        page = self.client.get(login, {"next": self.center}, secure=True)
        self.assertContains(page, f'name="next" value="{self.center}"')
        prompt = self.client.post(login, {"username": self.owner.username,
                                         "password": password, "next": self.center}, secure=True)
        self.assertRedirects(prompt, "/login/2fa/", fetch_redirect_response=False)
        response = self.client.post(prompt.url, {"code": pyotp.TOTP(self.raw).now()}, secure=True)
        self.assertRedirects(response, self.center, fetch_redirect_response=False)
        self.assertEqual(self.client.get(self.center, secure=True).status_code, 200)

    def test_pamm_flows_destination_across_totp(self):
        self.center = reverse("admin:pamm_flows")
        password = secrets.token_urlsafe(24)
        self.owner.set_password(password)
        self.owner.save(update_fields=["password"])
        login = reverse("simulator:login")
        page = self.client.get(login, {"next": self.center}, secure=True)
        self.assertContains(page, f'name="next" value="{self.center}"')
        prompt = self.client.post(login, {"username": self.owner.username,
                                         "password": password, "next": self.center}, secure=True)
        self.assertRedirects(prompt, "/login/2fa/", fetch_redirect_response=False)
        response = self.client.post(prompt.url, {"code": pyotp.TOTP(self.raw).now()}, secure=True)
        self.assertRedirects(response, self.center, fetch_redirect_response=False)
        self.assertEqual(self.client.get(self.center, secure=True).status_code, 200)

    def test_copy_demo_destination_across_totp(self):
        self.center = reverse("admin:simulator_copysource_changelist")
        password = secrets.token_urlsafe(24)
        self.owner.set_password(password)
        self.owner.save(update_fields=["password"])
        login = reverse("simulator:login")
        page = self.client.get(login, {"next": self.center}, secure=True)
        self.assertContains(page, f'name="next" value="{self.center}"')
        prompt = self.client.post(login, {"username": self.owner.username,
                                         "password": password, "next": self.center}, secure=True)
        self.assertRedirects(prompt, "/login/2fa/", fetch_redirect_response=False)
        response = self.client.post(prompt.url, {"code": pyotp.TOTP(self.raw).now()}, secure=True)
        self.assertRedirects(response, self.center, fetch_redirect_response=False)
        self.assertEqual(self.client.get(self.center, secure=True).status_code, 200)

    def test_staff_challenge_requires_code_and_returns_to_initial_panel(self):
        self.client.force_login(self.owner)
        challenge = self.client.get(self.center, secure=True)
        self.assertRedirects(challenge, reverse("simulator:totp_verify"), fetch_redirect_response=False)
        self.assertEqual(self.client.post(self.center, {}, secure=True).status_code, 403)
        self.assertFalse(self.client.session.get("2fa_verified"))
        response = self.client.post(challenge.url, {"code": pyotp.TOTP(self.raw).now()}, secure=True)
        self.assertRedirects(response, self.center, fetch_redirect_response=False)
        self.assertEqual(self.client.get(self.center, secure=True).status_code, 200)
        self.assertNotIn("2fa_next", self.client.session)

    def test_pamm_one_link_and_both_destinations_keep_their_access_controls(self):
        ops = reverse("simulator:ops_panel")
        reports = reverse("simulator:pamm_reparto_cierres")
        preview = reverse("simulator:pamm_adelanto_ops")
        self.client.force_login(self.owner)
        for link in (reports, preview):
            self.assertRedirects(self.client.get(link), reverse("simulator:totp_verify"),
                                 fetch_redirect_response=False)
        staff_session(self.client, self.owner)
        with TemporaryDirectory() as directory, patch("simulator.pamm_staff_portal.trial") as service:
            config = Path(directory) / "test.json"
            with override_settings(PAMM_STAFF_CONFIG=config):
                page = self.client.get(ops)
                self.assertContains(page, f'href="{preview}"', count=1)
                self.assertNotContains(page, f'href="{reports}"')
                config.write_text("{}")
                page = self.client.get(ops)
                self.assertContains(page, f'href="{reports}"', count=1)
                self.assertNotContains(page, f'href="{preview}"')
                self.assertRedirects(self.client.get(preview), reports, fetch_redirect_response=False)
                service.assert_not_called()
                staff_session(self.client, make_user(is_staff=True))
                for link in (reports, preview):
                    self.assertEqual(self.client.get(link).status_code, 403)
                service.assert_not_called()

    def test_mt5_disabled_and_enabled_still_respects_model_permissions(self):
        ma = admin.site.get_model_admin(Mt5Account)
        request = RequestFactory().get("/")
        request.user = self.owner
        with override_settings(MT5_ENABLED=False):
            self.assertFalse(ma.has_module_permission(request))
            self.assertFalse(ma.has_view_permission(request))
            self.assertFalse(ma.has_change_permission(request))
        with override_settings(MT5_ENABLED=True):
            self.assertTrue(ma.has_view_permission(request))
            self.assertFalse(ma.has_add_permission(request))
            self.assertFalse(ma.has_delete_permission(request))
            request.user = make_user(is_staff=True)
            self.assertFalse(ma.has_view_permission(request))
            self.assertFalse(ma.has_change_permission(request))

    def test_staff_fixture_rejects_customers_and_unconfirmed_devices(self):
        with self.assertRaises(ValueError):
            staff_session(self.client, make_user())
        self.device.confirmed = False
        self.device.save(update_fields=["confirmed"])
        with self.assertRaises(ValueError):
            staff_session(self.client, self.owner)
