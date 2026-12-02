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

    def test_four_read_only_previews_are_linked_for_an_ordinary_customer(self):
        names = ("pamm_adelanto", "pamm_adelanto_inversion", "pamm_adelanto_master", "pamm_adelanto_ops")
        headings = ("Explorar estrategias PAMM", "Mis inversiones PAMM", "Panel del master", "Ops PAMM")
        urls = [reverse("simulator:" + name) for name in names]
        for url in urls:
            self.assertRedirects(self.client.get(url), reverse("simulator:login") + "?next=" + url,
                                 fetch_redirect_response=False)
        self.client.force_login(self.user)
        with CaptureQueriesContext(connection) as queries:
            for url, heading in zip(urls, headings):
                with self.subTest(panel=url):
                    page = self.client.get(url)
                    self.assertContains(page, f"<h1>{heading}</h1>")
                    self.assertTemplateUsed(page, "simulator/base_app.html")
                    self.assertContains(page, "cifras ficticias")
                    nav = page.content.decode().split('aria-label="Paneles del adelanto PAMM">')[1].split("</nav>")[0]
                    self.assertEqual(nav.count('aria-current="page"'), 1)
                    for destination in urls:
                        self.assertRegex(nav, 'href="' + destination + r'(?:\?|")')
                    for route in ("pamm_explorar", "pamm_inversion", "pamm_master", "pamm_ops"):
                        self.assertNotContains(page, 'href="' + reverse("simulator:" + route) + '"')
                    for method in ("post", "put", "delete"):
                        self.assertEqual(getattr(self.client, method)(url).status_code, 405)
        for entry in queries:
            self.assertNotRegex(entry["sql"].lower(), r"simulator_(position|trade|deposit|wallettransaction|brokerledger)\b")
            self.assertTrue(entry["sql"].lstrip().upper().startswith("SELECT"))

    def test_catalog_filters_and_strategy_links(self):
        self.client.force_login(self.user)
        page = self.client.get(self.url, {"riesgo": "Medio", "orden": "drawdown"})
        self.assertContains(page, "<h2>Oro Swing</h2>")
        self.assertNotContains(page, "<h2>Atlas FX</h2>")
        self.assertContains(page, reverse("simulator:pamm_adelanto_inversion") + "?estrategia=oro")
        self.assertEqual(self.client.get(self.url, {"estrategia": "otro"}).status_code, 404)

    def test_sample_calculator_and_close(self):
        self.client.force_login(self.user)
        investor_url = reverse("simulator:pamm_adelanto_inversion")
        ops_url = reverse("simulator:pamm_adelanto_ops")
        quote = self.client.get(investor_url, {"estrategia": "oro", "movimiento": "aporte", "importe": "106"})
        self.assertContains(quote, "1,000000 unidades")
        self.assertContains(self.client.get(investor_url, {"movimiento": "retiro", "importe": "10800.01"}), "supera")
        self.assertContains(self.client.get(ops_url), "Fondo $17.300,00 + billetera del master $300,00 = $17.600,00.")
        self.assertContains(self.client.get(ops_url, {"estrategia": "cripto"}), "Fondo $15.680,00 + billetera del master $0,00")
