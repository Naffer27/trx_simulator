import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pyotp
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission

from .staff_session import staff_session
from django.test import TestCase, override_settings
from django.urls import reverse

from simulator.models import OpsAdminProfile, OwnerRoot, TOTPDevice
from simulator.pamm_demo_views import OPS_PREVIEW_GROUP


@override_settings(PAMM_ENABLED=False, INTERACTIVE_SESSION_ENABLED=False)
class OwnerTrialReportTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user("owner-demo", is_staff=True)
        OwnerRoot.objects.create(user=self.owner)
        self.ops = users.create_user("operator-demo", is_staff=True)
        OpsAdminProfile.objects.create(user=self.ops, assigned_by=self.owner)
        self.reader = users.create_user("reader-demo", is_staff=True)
        self.reader.groups.add(Group.objects.create(name=OPS_PREVIEW_GROUP))
        self.reader.user_permissions.add(Permission.objects.get(
            content_type__app_label="simulator", codename="can_view_ops"))
        self.other = users.create_user("other-demo", is_staff=True, is_superuser=True)
        self.investor = users.create_user("investor-demo")
        self.url = reverse("simulator:pamm_ensayos_titular")
        self.nav = reverse("simulator:pamm_adelanto_ops")

    def test_only_designated_owner_can_read_projection(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        for user in (self.investor, self.reader, self.ops, self.other):
            with self.subTest(user=user.username):
                if user.is_staff:
                    staff_session(self.client, user)
                else:
                    self.client.force_login(user)
                with patch("simulator.pamm_owner_trials._report") as protected:
                    self.assertEqual(self.client.get(self.url).status_code, 403)
                    protected.assert_not_called()
                if user in (self.ops,self.reader):
                    self.assertNotContains(self.client.get(self.nav), self.url)
                self.assertNotContains(self.client.get(reverse("simulator:pamm_adelanto"), {"estrategia": "atlas"}), self.url)

    def test_owner_sees_report_and_no_write_action(self):
        staff_session(self.client, self.owner)
        with TemporaryDirectory() as tmp, override_settings(PAMM_OWNER_REPORT_DIR=tmp):
            self.assertContains(self.client.get(self.nav), self.url)
            marker = "Cuenta privada de ensayo"
            snapshot = dict(version=1, fund=marker, equity=26000, next_period=3, captured="2026-12-03")
            (Path(tmp)/"local.json").write_text(json.dumps(snapshot))
            page = self.client.get(self.url)
            self.assertContains(page, marker)
            self.assertContains(page, "Todavía no se ha cargado")
            self.assertIn("no-store", page.headers["Cache-Control"])
            self.assertEqual(self.client.post(self.url).status_code, 405)
            self.assertNotContains(self.client.get(reverse("simulator:pamm_adelanto"), {"estrategia": "atlas"}), marker)

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_registered_second_factor_is_enforced_before_reading_files(self):
        TOTPDevice.objects.create(user=self.owner, confirmed=True, secret="fixture")
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.get(self.url),reverse("simulator:totp_verify"),fetch_redirect_response=False)

    def test_admin_index_and_ops_offer_the_link_only_to_the_owner(self):
        for user in (self.owner, self.ops, self.reader, self.other):
            staff_session(self.client, user)
            for name in ("admin:index", "simulator:ops_panel"):
                with self.subTest(user=user.username, name=name):
                    page = self.client.get(reverse(name))
                    self.assertEqual(page.status_code, 200)
                    target = reverse("admin:pamm_trial_history") if name == "admin:index" else self.url
                    self.assertEqual(f'href="{target}"' in page.content.decode(), user == self.owner)

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_report_link_resumes_once_after_password_and_second_factor(self):
        self.owner.set_password("only-in-this-test")
        self.owner.save()
        secret = pyotp.random_base32()
        TOTPDevice.objects.create(user=self.owner, confirmed=True,
                                 secret="b64:" + base64.b64encode(secret.encode()).decode())
        self.client.get(self.url, follow=True)
        login = self.client.post(reverse("simulator:login"), {
            "username": self.owner.username, "password": "only-in-this-test"})
        self.assertRedirects(login, reverse("simulator:login_2fa"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)
        page = self.client.post(login.url, {"code": pyotp.TOTP(secret).now()}, follow=True)
        self.assertEqual(page.redirect_chain[-1], (self.url, 302))
        self.assertContains(page, "Historial del VPS de pruebas")
        self.assertNotEqual(self.client.get(reverse("simulator:home")).url, self.url)

    def test_external_next_does_not_set_a_return_destination(self):
        self.client.get(reverse("simulator:login"), {"next": "https://example.org" + self.url})
        self.assertNotIn("return_to_pamm_trials", self.client.session)
