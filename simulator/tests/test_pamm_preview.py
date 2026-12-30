import hashlib
import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission

from .staff_session import staff_session
from django.db import connection
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from simulator.models import OpsAdminProfile, OwnerRoot, TOTPDevice
from simulator.pamm_demo_views import MASTER_GROUP, OPS_PREVIEW_GROUP


def _packaged_examples():
    """The production overlay retains a capped sample and a public catalog."""
    root = Path(__file__).resolve().parents[2]
    view = "simulator/pamm_demo_views.py"
    overlay = json.loads((root / "deploy/production.patch").read_bytes()).get(view)
    if not overlay:
        return False
    digest = hashlib.sha256((root / view).read_bytes()).hexdigest()
    if digest == overlay["source"]:
        return False
    manifest = json.loads((root / "deploy/production.json").read_bytes())
    if digest != manifest["files"][view]:
        raise AssertionError("Unknown PAMM preview profile")
    return True


@override_settings(APP_ENV="production", PAMM_ENABLED=False, INTERACTIVE_SESSION_ENABLED=False,
                   STORAGES={"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                             "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class InvestorPreviewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="customer-preview")
        self.url = reverse("simulator:pamm_adelanto")
        self.packaged = _packaged_examples()

    def test_preview_requires_customer_session(self):
        response = self.client.get(self.url)
        self.assertRedirects(response, reverse("simulator:login") + "?next=" + self.url,
                             fetch_redirect_response=False)

    def test_portal_links_to_read_only_preview_with_operational_demo_disabled(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("simulator:home"), follow=True)
        self.assertContains(response, f'href="{self.url}"')
        if self.packaged:
            catalog = reverse("simulator:pamm_fondos_catalogo") + "#fondos-disponibles"
            self.assertRedirects(self.client.get(self.url), catalog, fetch_redirect_response=False)
        else:
            self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertNotContains(response, 'PAMM · Demo')
        for name in ("pamm_explorar", "pamm_inversion", "pamm_master", "pamm_ops"):
            self.assertEqual(self.client.get(reverse("simulator:" + name)).status_code, 404)

    def test_customer_with_account_sees_dashboard_shortcut_and_menu_entry(self):
        from simulator.tests.factories import make_account
        make_account(self.user, account_type="DEMO", tier=None)
        self.client.force_login(self.user)
        dashboard = self.client.get(reverse("simulator:home"))
        self.assertContains(dashboard, f'href="{self.url}"', count=2)

    def test_customer_sees_only_investor_views_and_direct_urls_are_guarded(self):
        names = ("pamm_adelanto", "pamm_adelanto_inversion", "pamm_adelanto_master", "pamm_adelanto_ops")
        headings = ("Explorar estrategias PAMM", "Mis inversiones PAMM", "Panel del master", "Ops PAMM")
        urls = [reverse("simulator:" + name) for name in names]
        legacy_ops = reverse("simulator:pamm_adelanto_ops_legacy")
        for url in [*urls, legacy_ops]:
            self.assertRedirects(self.client.get(url), reverse("simulator:login") + "?next=" + url,
                                 fetch_redirect_response=False)
        self.client.force_login(self.user)
        with CaptureQueriesContext(connection) as queries:
            for private_url in [*urls[2:], legacy_ops]:
                self.assertEqual(self.client.get(private_url).status_code, 403)
            for url, heading in zip(urls[:2], headings[:2]):
                with self.subTest(panel=url):
                    page = self.client.get(url, {"estrategia": "atlas"})
                    self.assertContains(page, f"<h1>{heading}</h1>")
                    self.assertTemplateUsed(page, "simulator/base_app.html")
                    self.assertContains(page, "cifras ficticias")
                    nav = page.content.decode().split('aria-label="Paneles del adelanto PAMM">')[1].split("</nav>")[0]
                    self.assertEqual(nav.count('aria-current="page"'), 1)
                    for private_url in [*urls[2:], legacy_ops]:
                        self.assertNotContains(page, private_url)
                    self.assertNotContains(page, "Panel del master")
                    self.assertNotContains(page, "Ops PAMM")
                    for destination in urls[:2]:
                        self.assertRegex(nav, 'href="' + destination + r'(?:\?|")')
                    for route in ("pamm_explorar", "pamm_inversion", "pamm_master", "pamm_ops"):
                        self.assertNotContains(page, 'href="' + reverse("simulator:" + route) + '"')
                    for method in ("post", "put", "delete"):
                        self.assertEqual(getattr(self.client, method)(url).status_code, 405)
        for entry in queries:
            self.assertNotRegex(entry["sql"].lower(), r"simulator_(position|trade|deposit|wallettransaction|brokerledger)\b")
            self.assertTrue(entry["sql"].lstrip().upper().startswith("SELECT"))

    def test_master_only_sees_and_can_open_assigned_strategies(self):
        master = reverse("simulator:pamm_adelanto_master")
        ops = reverse("simulator:pamm_adelanto_ops")
        self.user.groups.add(Group.objects.create(name=MASTER_GROUP))
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(master).status_code, 403)
        self.user.groups.add(Group.objects.create(name=f"{MASTER_GROUP}: oro"))
        html = self.client.get(self.url, {"estrategia": "oro"})
        self.assertContains(html, f'{master}?estrategia=oro')
        self.assertNotContains(html, f'{master}?estrategia=atlas')
        self.assertNotContains(html, ops)
        self.assertContains(self.client.get(master), "Oro Swing")
        self.assertEqual(self.client.get(master, {"estrategia": "atlas"}).status_code, 403)
        self.assertEqual(self.client.get(ops).status_code, 403)

    def test_internal_menu_and_both_ops_urls_require_authorized_staff(self):
        ops = reverse("simulator:pamm_adelanto_ops")
        legacy = reverse("simulator:pamm_adelanto_ops_legacy")
        group = Group.objects.create(name=OPS_PREVIEW_GROUP)
        users = get_user_model().objects
        owner = users.create_user(username="owner", is_staff=True)
        OwnerRoot.objects.create(user=owner, established_by="test")
        admin = users.create_user(username="ops", is_staff=True)
        OpsAdminProfile.objects.create(user=admin, assigned_by=owner)
        reader = users.create_user(username="reader", is_staff=True)
        reader.groups.add(group)
        reader.user_permissions.add(Permission.objects.get(
            content_type__app_label="simulator", codename="can_view_ops"))
        staff = users.create_user(username="other-staff", is_staff=True, is_superuser=True)
        self.user.groups.add(group)
        for actor, allowed in ((owner, True), (admin, True), (reader, True), (staff, False), (self.user, False)):
            with self.subTest(actor=actor.username):
                if actor.is_staff:
                    staff_session(self.client, actor)
                else:
                    self.client.force_login(actor)
                request = RequestFactory().get(reverse("simulator:ops_panel"))
                request.user = actor
                request.session = self.client.session
                menu = render_to_string("simulator/ops_panel.html", {"request": request})
                self.assertEqual(f'href="{ops}"' in menu, allowed)
                if allowed:
                    self.assertLess(menu.index("Money Ops"), menu.index(f'href="{ops}"'))
                self.assertNotContains(self.client.get(self.url, {"estrategia": "atlas"}), 'aria-current="page">Ops PAMM')
                for path in (ops, legacy):
                    page = self.client.get(path)
                    self.assertEqual(page.status_code, 200 if allowed else 403)
                    if allowed:
                        self.assertContains(page, "Volver a Operaciones")
                        self.assertContains(page, "Cierre del período")
                        self.assertEqual(self.client.post(path).status_code, 405)

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_internal_and_bookmarked_ops_page_use_staff_second_factor(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.user.groups.add(Group.objects.create(name=OPS_PREVIEW_GROUP))
        self.user.user_permissions.add(Permission.objects.get(
            content_type__app_label="simulator", codename="can_view_ops"))
        TOTPDevice.objects.create(user=self.user, confirmed=True, secret="fixture")
        self.client.force_login(self.user)
        for name in ("pamm_adelanto_ops", "pamm_adelanto_ops_legacy"):
            self.assertRedirects(self.client.get(reverse("simulator:" + name)),
                                 reverse("simulator:totp_verify"), fetch_redirect_response=False)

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
        result = self.client.get(investor_url, {"movimiento": "retiro", "importe": "10800.01"})
        if self.packaged:
            self.assertContains(result, "El retiro supera el valor de tu participación simulada.")
            self.assertNotContains(result, "Retiro simulado")
        else:
            self.assertContains(result, "Retiro simulado")
            self.assertNotContains(result, "El retiro supera el valor de tu participación simulada.")
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        OwnerRoot.objects.create(user=self.user, established_by="test")
        staff_session(self.client, self.user)
        self.assertContains(self.client.get(ops_url), "Fondo $17.300,00 + billetera del master $300,00 = $17.600,00.")
        self.assertContains(self.client.get(ops_url, {"estrategia": "cripto"}), "Fondo $15.680,00 + billetera del master $0,00")

    def test_gold_example_privacy_and_investor_display_by_profile(self):
        users = get_user_model().objects
        owner = users.create_user(username="titular-oro", is_staff=True)
        OwnerRoot.objects.create(user=owner, established_by="test")
        operator = users.create_user(username="operador-oro", is_staff=True)
        OpsAdminProfile.objects.create(user=operator, assigned_by=owner)
        reader = users.create_user(username="lector-oro", is_staff=True)
        reader.groups.add(Group.objects.create(name=OPS_PREVIEW_GROUP))
        reader.user_permissions.add(Permission.objects.get(
            content_type__app_label="simulator", codename="can_view_ops"))
        ops = reverse("simulator:pamm_adelanto_ops")
        marker = 'id="ensayo-oro-titular"'
        staff_session(self.client, owner)
        report = self.client.get(ops)
        if self.packaged:
            self.assertNotContains(report, marker)
        else:
            self.assertContains(report, marker)
            self.assertContains(report, "4.147,70")
            self.assertContains(report, "21.515,38")
        for actor in [operator, reader]:
            staff_session(self.client, actor)
            self.assertNotContains(self.client.get(ops, {"titular": "1"}), marker)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(ops).status_code, 403)
        self.assertNotContains(self.client.get(self.url, {"estrategia":"atlas"}), marker)
        personal = self.client.get(reverse("simulator:pamm_adelanto_inversion"), {"inversor": "A"})
        if self.packaged:
            self.assertContains(personal, "Participación de ejemplo del Inversor A")
            self.assertContains(personal, "Total invertido")
            self.assertNotContains(personal, marker)
            return
        self.assertContains(personal, "Mis aportes al PAMM")
        for other in (marker, "Participación de ejemplo del Inversor A", "Total invertido", "4.147,70"):
            self.assertNotContains(personal, other)
