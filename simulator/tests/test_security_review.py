import base64
import csv
import io
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pyotp
from django.test import TestCase, override_settings
from django.urls import reverse

from simulator import security_review
from simulator.models import OwnerRoot, TOTPDevice
from .factories import make_user
from .staff_session import staff_session


@override_settings(STAFF_ACCESS_ENFORCED=True, TOTP_STAFF_REQUIRED=True,
                   TOTP_ADMIN_TREASURY_REQUIRED=True, INTERACTIVE_SESSION_ENABLED=False)
class SecurityReviewTests(TestCase):
    def setUp(self):
        self.owner = make_user(is_staff=True, is_superuser=True, email="only-owner45@example.invalid")
        OwnerRoot.objects.create(user=self.owner, established_by="test")
        self.center = reverse("admin:money_security_review")
        self.csv = reverse("admin:money_security_evidence")

    def test_owner_menu_navigation_and_report(self):
        staff_session(self.client, self.owner)
        index = self.client.get(reverse("admin:index"))
        self.assertContains(index, f'href="{self.center}"')
        page = self.client.get(self.center)
        for key in (security_review.TITLE, "50 %", "605", "32 de 32", self.csv,
                    "Revisión independiente pendiente"):
            self.assertContains(page, key)
        self.assertIn("no-store", page["Cache-Control"])

    def test_export_tracks_32_original_ids_only(self):
        staff_session(self.client, self.owner)
        response = self.client.get(self.csv)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("attachment", response["Content-Disposition"])
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))[1:]
        self.assertEqual([r[0] for r in rows], ["MB45-%03d" % n for n in range(1, 33)])
        self.assertEqual(len({r[2] for r in rows}), 32)
        self.assertTrue(all(r[5] == "Pendiente" for r in rows))
        self.assertTrue(all(not v.startswith(("=", "-", "+", "@")) for r in rows for v in r))
        self.assertNotIn(self.owner.email.encode(), response.content)

    def test_menu_and_both_routes_only_for_owner(self):
        for su in (False, True):
            staff_session(self.client, make_user(is_staff=True, is_superuser=su))
            self.assertNotContains(self.client.get(reverse("admin:index")), self.center)
            for url in (self.center, self.csv):
                self.assertEqual(self.client.get(url).status_code, 403)

    def test_anonymous_and_unverified_sessions_cannot_read(self):
        for url in (self.center, self.csv):
            self.client.logout()
            self.assertEqual(self.client.get(url).status_code, 302)
            staff_session(self.client, self.owner, verified=False)
            self.assertRedirects(self.client.get(url), reverse("simulator:totp_verify"),
                                 fetch_redirect_response=False)

    def test_both_routes_read_only(self):
        staff_session(self.client, self.owner)
        for url in (self.center, self.csv):
            self.assertEqual(self.client.post(url, {"progress": 100}).status_code, 405)

    def test_incomplete_or_missing_snapshot_does_not_claim_progress(self):
        staff_session(self.client, self.owner)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "absent"
            with patch.object(security_review, "EVIDENCE", path):
                for data in (None, b'{"tests":999}', b"x" * 66000):
                    if data:
                        path.write_bytes(data)
                    page = self.client.get(self.center)
                    self.assertContains(page, "Sin evidencia verificable")
                    self.assertNotContains(page, "50 %")
                    self.assertNotContains(page, self.csv)
                    self.assertEqual(self.client.get(self.csv).status_code, 503)

    def test_login_with_code_returns_to_security_review(self):
        seed = pyotp.random_base32()
        TOTPDevice.objects.create(user=self.owner, confirmed=True,
                                  secret="b64:" + base64.b64encode(seed.encode()).decode())
        password = secrets.token_urlsafe(24)
        self.owner.set_password(password)
        self.owner.save(update_fields=["password"])
        login = reverse("simulator:login")
        self.assertContains(self.client.get(login, {"next": self.center}, secure=True),
                            f'name="next" value="{self.center}"')
        prompt = self.client.post(login, {"username": self.owner.username, "password": password,
                                          "next": self.center}, secure=True)
        self.assertRedirects(prompt, "/login/2fa/", fetch_redirect_response=False)
        target = self.client.post(prompt.url, {"code": pyotp.TOTP(seed).now()}, secure=True)
        self.assertRedirects(target, self.center, fetch_redirect_response=False)
        self.assertContains(self.client.get(target.url, secure=True), security_review.TITLE)
