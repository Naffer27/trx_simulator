from simulator.tests.staff_session import staff_session
from fractions import Fraction

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from simulator.models import OwnerRoot, TOTPDevice
from simulator.pamm_demo import OPENING, Stake, close_period, demo_close
from simulator.pamm_demo_views import MASTER_GROUP


class DemoAccountingTests(SimpleTestCase):
    def test_example_reconciles_cash_units_and_master_fee(self):
        close = demo_close()
        self.assertEqual(sum(s.units * s.high_water for s in OPENING), 16000)
        self.assertEqual((close.nav, close.gross, close.pool, close.master_wallet),
                         (110, 17600, 17300, 300))
        self.assertEqual([(r.net, r.fee) for r in close.rows], [(10800, 200), (5400, 100), (1100, 0)])
        self.assertEqual(sum(r.net for r in close.rows), close.pool)
        self.assertEqual(close.pool + close.master_wallet, close.gross)
        self.assertEqual(sum(r.next_stake.units for r in close.rows) * close.nav, close.pool)
        self.assertEqual(close.rows[-1].net + close.master_wallet, 1400)

    def test_replay_and_next_unchanged_close_do_not_duplicate_fee(self):
        first = demo_close()
        self.assertEqual(first, demo_close())
        flat = close_period(tuple(r.next_stake for r in first.rows), first.pool)
        self.assertEqual((flat.nav, flat.pool, flat.master_wallet), (110, 17300, 0))

    def test_loss_and_recovery_keep_each_high_water_mark(self):
        loss = close_period(OPENING, 14400)
        self.assertEqual((loss.nav, loss.master_wallet, loss.rows[-1].net), (90, 0, 900))
        stakes = tuple(row.next_stake for row in loss.rows)
        self.assertTrue(all(s.high_water == 100 for s in stakes))
        recovery = close_period(stakes, 16000)
        self.assertEqual((recovery.nav, recovery.master_wallet), (100, 0))

    def test_entry_at_new_price_pays_only_on_its_gain(self):
        positions = (Stake("A", Fraction(100), Fraction(100)), Stake("B", Fraction(10), Fraction(110)))
        close = close_period(positions, 110 * 112)
        self.assertEqual([r.fee for r in close.rows], [240, 4])

    def test_half_cent_per_participant_preserves_cash(self):
        close = close_period((Stake("A", Fraction(1), Fraction(100)),), Fraction("100.025"))
        self.assertEqual(close.master_wallet, Fraction("0.01"))
        self.assertEqual(close.pool + close.master_wallet, close.gross)


ROUTES = ("pamm_explorar", "pamm_inversion", "pamm_master", "pamm_ops")


@override_settings(APP_ENV="development", PAMM_ENABLED=True, TOTP_STAFF_REQUIRED=False,
                   INTERACTIVE_SESSION_ENABLED=False, STATIC_URL="/static/",
                   STORAGES={"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                             "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class DemoPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.investor = users.create_user(username="demo-investor")
        cls.master = users.create_user(username="demo-master")
        cls.master.groups.add(Group.objects.create(name=MASTER_GROUP))
        cls.owner = users.create_user(username="demo-ops", is_staff=True)
        OwnerRoot.objects.create(user=cls.owner, established_by="test")
        cls.staff = users.create_user(username="other-staff", is_staff=True, is_superuser=True)

    def url(self, name):
        return reverse("simulator:" + name)

    def test_flag_and_environment_hide_all_routes_even_from_owner(self):
        for user in (None, self.owner):
            if user:
                staff_session(self.client, user)
            for environment, enabled in (("development", False), ("staging", True), ("production", True)):
                with self.settings(APP_ENV=environment, PAMM_ENABLED=enabled):
                    for name in ROUTES:
                        with self.subTest(user=user, env=environment, route=name):
                            self.assertEqual(self.client.get(self.url(name)).status_code, 404)

    def test_roles_and_navigation(self):
        for name in ROUTES:
            self.assertEqual(self.client.get(self.url(name)).status_code, 302)
        self.client.force_login(self.investor)
        page = self.client.get(self.url("pamm_explorar"))
        self.assertContains(page, self.url("pamm_inversion"))
        self.assertNotContains(page, self.url("pamm_master"))
        self.assertNotContains(page, self.url("pamm_ops"))
        self.assertEqual(self.client.get(self.url("pamm_master")).status_code, 403)
        self.client.force_login(self.master)
        self.assertContains(self.client.get(self.url("pamm_master")), "$300,00")
        self.assertEqual(self.client.get(self.url("pamm_ops")).status_code, 302)
        staff_session(self.client, self.staff)
        self.assertEqual(self.client.get(self.url("pamm_ops")).status_code, 403)

    def test_four_screens_read_only_and_no_financial_tables(self):
        staff_session(self.client, self.owner)
        with CaptureQueriesContext(connection) as captured:
            for name in ROUTES:
                page = self.client.get(self.url(name))
                self.assertContains(page, "Simulación local")
                self.assertContains(page, self.url("pamm_ops"))
                self.assertEqual(self.client.post(self.url(name)).status_code, 405)
        for entry in captured:
            sql = entry["sql"].lower()
            self.assertNotRegex(sql, r"^\s*(update|insert|delete|replace)\b")
            self.assertNotRegex(sql, r"(wallet|ledger|tradingaccount|trade\x22|deposit|withdrawal|kycprofile|position\x22)")

    def test_quote_full_redemption_and_invalid_inputs(self):
        self.client.force_login(self.investor)
        url = self.url("pamm_inversion")
        for side in ("aporte", "retiro"):
            self.assertContains(self.client.get(url, {"movimiento": side, "importe": "110"}), "1,000000 unidades")
        self.assertContains(self.client.get(url, {"movimiento": "retiro", "importe": "10800"}), "98,181818 unidades")
        self.assertContains(self.client.get(url, {"movimiento": "retiro", "importe": "10800.01"}), "supera")
        for amount in ("0", "-1", "1.001", "NaN"):
            self.assertContains(self.client.get(url, {"movimiento": "aporte", "importe": amount}), 'class="errorlist')

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_ops_respects_staff_second_factor(self):
        self.client.force_login(self.owner)
        TOTPDevice.objects.create(user=self.owner, confirmed=True, secret="fixture")
        self.assertRedirects(self.client.get(self.url("pamm_ops")), self.url("totp_verify"),
                             fetch_redirect_response=False)

    def test_ops_distinguishes_live_routing_requirement_from_demo(self):
        staff_session(self.client, self.owner)
        response = self.client.get(self.url("pamm_ops"))
        self.assertContains(response, "<dt>Ejecución de órdenes en esta demo</dt><dd>Desactivada</dd>", html=True)
        self.assertContains(response, "<dt>Ruta exigida para PAMM real</dt><dd>A-Book con proveedor externo</dd>", html=True)
        self.assertContains(response, "<dt>Conexión a liquidez real</dt><dd>Pendiente de integración</dd>", html=True)

    def test_ops_statement_and_replay(self):
        staff_session(self.client, self.owner)
        url = self.url("pamm_ops")
        for run in range(2):
            page = self.client.get(url, {"vista": "cierre"})
            self.assertContains(page, "Fondo $17.300,00 + billetera $300,00 = $17.600,00.")
