"""LOGIN-ALERT DIC-2026."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

P = "simulator.tasks.send_email_async"


@override_settings(LOGIN_ALERT_EMAIL=True, LOGIN_ALERT_COOLDOWN=600,
                   CHARTS_BASE_URL="https://charts.example.com", ALLOWED_HOSTS=["*"])
class LoginAlertTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user("ana", "ana@example.com", "pw-12345678")

    def login(self, host="example.com"):
        self.client.logout()
        return self.client.post("/login/", {"username": "ana", "password": "pw-12345678"},
                                HTTP_HOST=host)

    def test_dashboard_login_sends_one_email(self):
        with mock.patch(P + ".delay") as d:
            self.login()
        self.assertEqual(d.call_count, 1)
        kw = d.call_args.kwargs
        self.assertEqual(kw["recipient_list"], ["ana@example.com"])
        self.assertIn("panel", kw["message"])

    def test_cooldown_blocks_second_email(self):
        with mock.patch(P + ".delay") as d:
            self.login()
            self.login()
        self.assertEqual(d.call_count, 1)

    @override_settings(LOGIN_ALERT_EMAIL=False)
    def test_off_by_default_switch(self):
        with mock.patch(P + ".delay") as d:
            self.login()
        d.assert_not_called()

    def test_no_email_address_no_send(self):
        self.user.email = ""
        self.user.save()
        with mock.patch(P + ".delay") as d:
            self.login()
        d.assert_not_called()

    def test_failed_celery_never_breaks_login(self):
        with mock.patch(P + ".delay", side_effect=RuntimeError("redis")), \
             mock.patch(P + ".apply", side_effect=RuntimeError("smtp")):
            r = self.login()
        self.assertEqual(r.status_code, 302)


@override_settings(LOGIN_ALERT_EMAIL=True, CHARTS_BASE_URL="https://charts.example.com",
                   ALLOWED_HOSTS=["*"], TRADING_2FA_REQUIRED=True)
class ChartsLoginAlertTests(TestCase):
    def test_charts_login_sends_chart_email(self):
        import pyotp
        from simulator.tests.test_charts_login import _device
        cache.clear()
        user = get_user_model().objects.create_user("bob", "bob@example.com", "pw-12345678")
        secret = _device(user)
        with mock.patch(P + ".delay") as d:
            r = self.client.post("/login/", {"username": "bob", "code": pyotp.TOTP(secret).now()},
                                 HTTP_HOST="charts.example.com")
        self.assertEqual(r.status_code, 302)
        self.assertEqual(d.call_count, 1)
        self.assertIn("gráfico", d.call_args.kwargs["message"])
