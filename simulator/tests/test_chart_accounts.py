from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from simulator import trading_lock
from simulator.tests.factories import make_account, make_user


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class ChartAccountTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.url = reverse("simulator:chart_accounts")
        self.demo = make_account(self.user, account_type="DEMO", tier=None)
        self.client.force_login(self.user)

    def test_anonymous_request_has_no_catalogue(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_only_active_personal_accounts_with_scoped_urls(self):
        other = make_user()
        valid = [self.demo]
        for kind in ("ECN", "RETAIL", "STANDARD", "CRYPTO"):
            valid.append(make_account(self.user, account_type=kind, tier=None, balance=Decimal("12.30")))
        make_account(other, account_type="DEMO", tier=None)
        make_account(self.user, account_type="DEMO", tier=None, status="Suspendido")
        make_account(self.user, account_type="CHALLENGE")
        make_account(self.user, account_type="FUNDED")
        with patch.object(trading_lock, "enabled", return_value=False):
            response = self.client.get(self.url)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.json()["accounts"], [
            {"id": str(a.pk), "type": a.account_type, "balance": format(a.balance, ".2f"),
             "url": reverse("simulator:dashboard_v2_account", args=[a.pk])} for a in valid
        ])

    def test_locked_tab_does_not_overwrite_unlock_destination(self):
        session = self.client.session
        session[trading_lock.NEXT_KEY] = "/dashboard/v2/45/"
        session.save()
        with patch.object(trading_lock, "enabled", return_value=True):
            result = self.client.get(self.url)
        self.assertEqual(result.status_code, 403)
        self.assertEqual(result.json(), {"locked": True})
        self.assertEqual(self.client.session[trading_lock.NEXT_KEY], "/dashboard/v2/45/")

    def test_read_only_when_unlocked(self):
        with patch.object(trading_lock, "enabled", return_value=True), \
                patch.object(trading_lock, "is_unlocked", return_value=True):
            self.assertEqual(self.client.get(self.url).status_code, 200)
            self.assertEqual(self.client.post(self.url).status_code, 405)

    def test_explicit_chart_does_not_switch_another_tab(self):
        real = make_account(self.user, account_type="ECN", tier=None)
        session = self.client.session
        session["account_id"] = self.demo.pk
        session.save()
        for ua in ("Desktop", "iPhone", "Android Mobile"):
            with self.subTest(ua=ua):
                res = self.client.get(reverse("simulator:dashboard_v2_account", args=[real.pk]),
                                      HTTP_USER_AGENT=ua)
                self.assertEqual(res.context["account_id"], real.pk)
                self.assertContains(res, 'id="mb-current"', count=1)
                self.assertContains(res, 'id="mb-list"', count=1)
                self.assertEqual(self.client.session["account_id"], self.demo.pk)

    def test_mobile_switch_is_in_account_view_only(self):
        page = self.client.get(reverse("simulator:dashboard_v2_account", args=[self.demo.pk]),
                               HTTP_USER_AGENT="iPhone").content.decode()
        account = page.index('data-mobile-view="account" hidden>')
        self.assertLess(page.index('id="mobChartContainer"'), account)
        self.assertLess(account, page.index('id="mb-current"'))
        self.assertLess(page.index('id="mb-current"'), page.index('id="mobAcctThemeSeg"'))

    def test_foreign_account_never_opens(self):
        other = make_account(make_user(), account_type="ECN", tier=None)
        for ua in ("Desktop", "iPhone"):
            response = self.client.get(reverse("simulator:dashboard_v2_account", args=[other.pk]),
                                       HTTP_USER_AGENT=ua)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.url, reverse("simulator:accounts"))
