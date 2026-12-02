from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse


@override_settings(APP_ENV="production", PAMM_ENABLED=False, INTERACTIVE_SESSION_ENABLED=False,
                   STORAGES={"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                             "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class InvestorPreviewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="customer-preview")
        self.url = reverse("simulator:pamm_adelanto")

    def test_preview_requires_customer_session(self):
        response = self.client.get(self.url)
        self.assertRedirects(response, reverse("simulator:login") + "?next=" + self.url,
                             fetch_redirect_response=False)

    def test_portal_links_to_read_only_preview_with_operational_demo_disabled(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("simulator:home"), follow=True)
        self.assertContains(response, f'href="{self.url}"')
        self.assertNotContains(response, 'PAMM · Demo')
        for name in ("pamm_explorar", "pamm_inversion", "pamm_master", "pamm_ops"):
            self.assertEqual(self.client.get(reverse("simulator:" + name)).status_code, 404)

    def test_customer_with_account_sees_dashboard_shortcut_and_menu_entry(self):
        from simulator.tests.factories import make_account
        make_account(self.user, account_type="DEMO", tier=None)
        self.client.force_login(self.user)
        dashboard = self.client.get(reverse("simulator:home"))
        self.assertContains(dashboard, f'href="{self.url}"', count=2)

    def test_preview_only_shows_sample_performance_and_cannot_process_orders(self):
        self.client.force_login(self.user)
        with CaptureQueriesContext(connection) as queries:
            page = self.client.get(self.url, {"importe": "99999", "movimiento": "aporte"})
            self.assertContains(page, "cifras ficticias")
            self.assertContains(page, "$16.000,00")
            self.assertContains(page, "$17.300,00")
            self.assertContains(page, "$300,00")
            preview = page.content.decode().split('aria-label="Adelanto PAMM">', 1)[1].split("</main>", 1)[0]
            self.assertNotIn("99999", preview)
            self.assertNotIn("<form", preview)
            self.assertTemplateUsed(page, "simulator/base_app.html")
            for route in ("pamm_explorar", "pamm_inversion", "pamm_master", "pamm_ops"):
                self.assertNotContains(page, 'href="' + reverse("simulator:" + route) + '"')
            for method in ("post", "put", "delete"):
                self.assertEqual(getattr(self.client, method)(self.url).status_code, 405)
        for entry in queries:
            self.assertNotRegex(entry["sql"].lower(), r"simulator_(position|trade|deposit|wallettransaction|brokerledger)\b")
            self.assertTrue(entry["sql"].lstrip().upper().startswith("SELECT"))
