"""CHARTS-LINK DIC-2026 — link aparte de MB Charts.

Verifica: el login vuelve al destino interno (gráfico) y nunca a un sitio
externo; funciona también tras el código de Authy; los botones que abren el
gráfico usan el link aparte solo cuando CHARTS_BASE_URL está puesto (apagado
por defecto = comportamiento de siempre).
"""
import base64
from unittest.mock import patch

import pyotp
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings

from simulator.models import TOTPDevice
from simulator.safe_next import safe_next
from decimal import Decimal

from django.urls import reverse

from .factories import make_account, make_user


class SafeNextTests(TestCase):
    def setUp(self):
        self.req = RequestFactory().get("/login/")

    def test_accepts_internal_paths(self):
        self.assertEqual(safe_next(self.req, "/dashboard/v2/"), "/dashboard/v2/")
        self.assertEqual(safe_next(self.req, "/dashboard/v2/7/"), "/dashboard/v2/7/")

    def test_rejects_external_and_tricky(self):
        for bad in ("", None, "//evil.com", "https://evil.com/x", "http://evil.com",
                    "javascript:alert(1)", "/\\evil.com", "evil.com", "/ok\nSet-Cookie: x=1"):
            self.assertIsNone(safe_next(self.req, bad), bad)


@override_settings(BROKER_ACCESS_CODE="obsolete")
class LoginNextTests(TestCase):
    def setUp(self):
        p = patch("simulator.ratelimit.rate_check", return_value=(True, 0))
        p.start()
        self.addCleanup(p.stop)
        self.user = make_user(username="chartsuser", password="StrongPass!77")

    def _login(self, extra=None, url="/login/"):
        data = {"username": "chartsuser", "password": "StrongPass!77"}
        data.update(extra or {})
        return self.client.post(url, data)

    def test_login_page_keeps_next_as_hidden_field(self):
        resp = self.client.get("/login/?next=/dashboard/v2/")
        self.assertContains(resp, 'name="next" value="/dashboard/v2/"')

    def test_login_page_ignores_external_next(self):
        resp = self.client.get("/login/?next=https://evil.com")
        self.assertNotContains(resp, 'value="https://evil.com')
        self.assertNotContains(resp, 'name="next" value="https://')

    def test_login_goes_to_chart_when_next_given(self):
        resp = self._login({"next": "/dashboard/v2/"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, "/dashboard/v2/")

    def test_login_next_in_query_string_also_works(self):
        resp = self._login(url="/login/?next=/dashboard/v2/")
        self.assertEqual(resp.url, "/dashboard/v2/")

    def test_login_never_redirects_outside(self):
        resp = self._login({"next": "https://evil.com/steal"})
        self.assertEqual(resp.status_code, 302)
        self.assertNotIn("evil.com", resp.url)
        self.assertIn("/home", resp.url)

    def test_login_without_next_goes_home_as_before(self):
        resp = self._login()
        self.assertIn("/home", resp.url)


@override_settings(BROKER_ACCESS_CODE="obsolete")
class LoginNextWithAuthyTests(TestCase):
    def setUp(self):
        p = patch("simulator.ratelimit.rate_check", return_value=(True, 0))
        p.start()
        self.addCleanup(p.stop)
        self.user = get_user_model().objects.create_user("chartsotp", "otp@example.com", "StrongPass!77")
        self.raw = pyotp.random_base32()
        TOTPDevice.objects.create(
            user=self.user, confirmed=True,
            secret="b64:" + base64.b64encode(self.raw.encode()).decode())

    def test_next_survives_the_authy_step(self):
        r = self.client.post("/login/", {"username": "chartsotp", "password": "StrongPass!77",
                                          "next": "/dashboard/v2/"})
        self.assertEqual(r.url, "/login/2fa/")
        r = self.client.post("/login/2fa/", {"code": pyotp.TOTP(self.raw).now()})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.url, "/dashboard/v2/")

    def test_authy_step_without_next_goes_home(self):
        self.client.post("/login/", {"username": "chartsotp", "password": "StrongPass!77"})
        r = self.client.post("/login/2fa/", {"code": pyotp.TOTP(self.raw).now()})
        self.assertIn("/home", r.url)


class ChartsButtonsTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.account = make_account(self.user, account_type="ECN", balance=Decimal("10"))
        self.client.force_login(self.user)
        self.url = reverse("simulator:home")

    def test_off_by_default_links_stay_on_same_site(self):
        with patch.dict("os.environ", {"CHARTS_BASE_URL": ""}):
            resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertNotIn("charts.example", html)
        self.assertNotIn('target="_blank" rel="noopener" class="hx-cta"', html)
        self.assertContains(resp, f'href="/dashboard/v2/{self.account.pk}/"')

    @override_settings(CHARTS_BASE_URL="https://charts.example/")
    def test_on_links_open_the_separate_site_in_new_tab(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f'href="https://charts.example/dashboard/v2/{self.account.pk}/"')
        self.assertContains(resp, 'target="_blank" rel="noopener"')
