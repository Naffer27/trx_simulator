import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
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
        self.other = users.create_user("other-demo", is_staff=True, is_superuser=True)
        self.investor = users.create_user("investor-demo")
        self.url = reverse("simulator:pamm_ensayos_titular")
        self.nav = reverse("simulator:pamm_adelanto_ops")

    def test_only_designated_owner_can_read_projection(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        for user in (self.investor, self.reader, self.ops, self.other):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                with patch("simulator.pamm_owner_trials._report") as protected:
                    self.assertEqual(self.client.get(self.url).status_code, 403)
                    protected.assert_not_called()
                if user in (self.ops,self.reader):
                    self.assertNotContains(self.client.get(self.nav), self.url)
                self.assertNotContains(self.client.get(reverse("simulator:pamm_adelanto")), self.url)

    def test_owner_sees_report_and_no_write_action(self):
        self.client.force_login(self.owner)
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
            self.assertNotContains(self.client.get(reverse("simulator:pamm_adelanto")), marker)

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_registered_second_factor_is_enforced_before_reading_files(self):
        TOTPDevice.objects.create(user=self.owner, confirmed=True, secret="fixture")
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.get(self.url),reverse("simulator:totp_verify"),fetch_redirect_response=False)
