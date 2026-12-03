"""CHARTS-LOGIN DIC-2026: usuario + Authy en el link aparte."""
import pyotp
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

from simulator.models import TOTPDevice
from simulator.two_factor import _encrypt_secret  # noqa: F401 (si existe)

CH = "charts.example.com"


def _device(user):
    secret = pyotp.random_base32()
    try:
        from simulator.two_factor import _encrypt_secret as enc
        stored = enc(secret)
    except Exception:
        stored = secret
    TOTPDevice.objects.create(user=user, secret=stored, confirmed=True)
    return secret


@override_settings(CHARTS_BASE_URL="https://" + CH, ALLOWED_HOSTS=["*"],
                   TRADING_2FA_REQUIRED=True, TRADING_EMAIL_CODE=False)
class ChartsLoginTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(
            "trader1", "t1@example.com", "pw-not-used-123")
        self.secret = _device(self.user)

    def post(self, ident="trader1", code=None, host=CH):
        code = code if code is not None else pyotp.TOTP(self.secret).now()
        return self.client.post("/login/", {"username": ident, "code": code}, HTTP_HOST=host)

    def test_login_page_is_charts_page_on_charts_host(self):
        r = self.client.get("/login/", HTTP_HOST=CH)
        self.assertContains(r, "Entra a tu gráfico")

    def test_main_host_keeps_normal_login(self):
        r = self.client.get("/login/", HTTP_HOST="example.com")
        self.assertNotContains(r, "Entra a tu gráfico")

    def test_username_and_code_enter_chart_with_single_authy(self):
        r = self.post()
        self.assertEqual(r.status_code, 302)
        self.assertIn("/dashboard/v2/", r["Location"])
        r2 = self.client.get(r["Location"], HTTP_HOST=CH)
        self.assertNotIn("trading/unlock", r2.get("Location", ""))  # sin segundo candado

    def test_email_also_works(self):
        self.assertEqual(self.post(ident="T1@example.com").status_code, 302)

    def test_wrong_code_generic_error(self):
        r = self.post(code="000000")
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "Usuario o código incorrecto", status_code=400)

    def test_unknown_user_same_error(self):
        r = self.post(ident="nobody")
        self.assertContains(r, "Usuario o código incorrecto", status_code=400)

    def test_user_without_authy_cannot_enter(self):
        get_user_model().objects.create_user("noauthy", "n@example.com", "x12345678")
        r = self.post(ident="noauthy", code="123456")
        self.assertEqual(r.status_code, 400)

    def test_code_cannot_be_reused(self):
        code = pyotp.TOTP(self.secret).now()
        self.assertEqual(self.post(code=code).status_code, 302)
        self.client.logout()
        self.assertEqual(self.post(code=code).status_code, 400)

    def test_locks_after_five_failures(self):
        for _ in range(5):
            self.post(code="000000")
        r = self.post()  # ni el codigo bueno entra ya
        self.assertEqual(r.status_code, 429)

    def test_next_is_honored_only_if_safe(self):
        code = pyotp.TOTP(self.secret).now()
        r = self.client.post("/login/", {"username": "trader1", "code": code,
                                         "next": "https://evil.com/"}, HTTP_HOST=CH)
        self.assertIn("/dashboard/v2/", r["Location"])
