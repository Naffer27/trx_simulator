"""One Authy check for the Charts picker and the manager's own PAMM terminal."""
from contextlib import contextmanager
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

import pyotp
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from simulator import trading_lock
from simulator.models import TOTPDevice
from simulator.two_factor import _encrypt_secret, staff_require_2fa, totp_session_verified

HOST = "charts.example.com"
REF = "11111111-2222-4333-8444-555555555555"
PICKER = "/home/pamm/accesos/"
CHART = f"/pamm/adelanto/oferta/{REF}/mb-charts/"
HAS_PORTAL = find_spec("simulator.pamm_offer_web") is not None


@override_settings(CHARTS_BASE_URL="https://" + HOST, ALLOWED_HOSTS=[HOST, "example.com"],
                   TRADING_2FA_REQUIRED=True, TRADING_EMAIL_CODE=False,
                   TOTP_STAFF_REQUIRED=True)
class ChartsPammAuthyTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client.defaults["HTTP_HOST"] = HOST
        self.user = get_user_model().objects.create_user("manager_fixture", is_staff=True)
        self.secret = pyotp.random_base32()
        self.device = TOTPDevice.objects.create(
            user=self.user, secret=_encrypt_secret(self.secret), confirmed=True)

    def enter(self, path="/dashboard/v2/"):
        r = self.client.post("/login/", {"username": self.user.username,
                             "code": pyotp.TOTP(self.secret).now(), "next": path}, secure=True)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.url, path)
        self.assertFalse(totp_session_verified(r.wsgi_request))
        self.assertTrue(trading_lock.is_unlocked(r.wsgi_request))
        return r.wsgi_request

    def gate(self, route="pamm_home_charts", host=HOST):
        req = RequestFactory().get(PICKER, HTTP_HOST=host, secure=True)
        req.resolver_match = SimpleNamespace(view_name="simulator:" + route)
        req.user = self.user
        req.session = self.client.session
        return staff_require_2fa(lambda request: HttpResponse(status=204))(req)

    def challenge(self, **kwargs):
        result = self.gate(**kwargs)
        self.assertEqual(result.status_code, 302)
        self.assertEqual(result.url, reverse("simulator:totp_verify"))

    def test_only_charts_manager_views_accept_charts_authy(self):
        self.enter()
        for route in ("pamm_home_charts", "pamm_offer_charts", "pamm_offer_chart_data"):
            self.assertEqual(self.gate(route).status_code, 204)
        for route in ("ops_panel", "pamm_offer_edit", "withdraw", "totp_disable", "admin"):
            self.challenge(route=route)
        self.challenge(host="example.com")
        self.assertFalse(self.client.session.get("2fa_verified"))

    def test_trading_flag_alone_is_insufficient(self):
        self.client.force_login(self.user)
        session = self.client.session
        session[trading_lock.SESSION_KEY] = self.user.pk
        session.save()
        self.challenge()

    def test_authy_unlock_also_works_for_an_authenticated_trader(self):
        self.client.force_login(self.user)
        result = self.client.post("/trading/unlock/", {"code": pyotp.TOTP(self.secret).now()}, secure=True)
        self.assertEqual(result.status_code, 302)
        self.assertEqual(self.gate().status_code, 204)
        self.challenge(route="ops_panel")

    def test_user_or_lock_change_invalidates_proof(self):
        self.enter()
        session = self.client.session
        session.pop(trading_lock.SESSION_KEY)
        session.save()
        self.challenge()
        self.user = get_user_model().objects.create_user("other_fixture", is_staff=True)
        TOTPDevice.objects.create(user=self.user, confirmed=True, secret=self.device.secret)
        session[trading_lock.SESSION_KEY] = self.user.pk
        session.save()
        self.challenge()

    def test_rotated_device_invalidates_proof(self):
        self.enter()
        self.device.secret = _encrypt_secret(pyotp.random_base32())
        self.device.save(update_fields=["secret"])
        self.challenge()

    def test_email_and_disabled_trading_gate_cannot_replace_authy(self):
        self.enter()
        with self.settings(TRADING_EMAIL_CODE=True):
            self.challenge()
        with self.settings(TRADING_2FA_REQUIRED=False):
            self.challenge()

    def test_client_login_does_not_grant_future_staff_access(self):
        self.user.is_staff = False
        self.user.save(update_fields=["is_staff"])
        self.enter()
        self.assertNotIn(trading_lock._CHARTS_AUTHY, self.client.session)
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.challenge()

    def test_no_charts_proof_after_main_site_trading_unlock(self):
        self.client.force_login(self.user)
        result = self.client.post("/trading/unlock/", {"code": pyotp.TOTP(self.secret).now()},
                                  secure=True, HTTP_HOST="example.com")
        self.assertEqual(result.status_code, 302)
        self.assertNotIn(trading_lock._CHARTS_AUTHY, self.client.session)
        self.challenge()

    def test_logout_requires_new_login(self):
        self.enter()
        self.client.logout()
        self.assertEqual(self.client.get("/dashboard/v2/cuentas/", secure=True).status_code, 302)
        self.client.force_login(self.user)
        self.challenge()

    def test_invalid_totp_does_not_create_proof(self):
        r = self.client.post("/login/", {"username": self.user.username,
                             "code": "invalid", "next": CHART}, secure=True)
        self.assertEqual(r.status_code, 400)
        self.assertNotIn(trading_lock.SESSION_KEY, self.client.session)
        self.assertNotIn(trading_lock._CHARTS_AUTHY, self.client.session)

    @contextmanager
    def portal(self):
        from simulator import pamm_offer_web as offers

        @contextmanager
        def session(user, *, existing_only=False):
            self.assertEqual(user.pk, self.user.pk)
            yield object()

        def read(client, path):
            if path == "/pamm/ofertas/?vista=gestor":
                return {"funds": [{"id": 17, "name": "Fondo de prueba"}]}, 200
            if path == "/pamm/ofertas/":
                return {"offers": [
                    {"pool": 17, "status": "open", "reference": REF},
                    {"pool": 17, "status": "closed", "reference": "ignored"},
                    {"pool": 18, "status": "open", "reference": "ignored"},
                ]}, 200
            self.assertEqual(path, f"/pamm/ofertas/{REF}/")
            return {"reference": REF, "status": "open", "pool": 17,
                    "trading_account_id": 42}, 200

        with patch.object(offers, "session", session), patch.object(offers, "read", read):
            yield

    @skipUnless(HAS_PORTAL, "Edition without the PAMM portal")
    def test_picker_and_native_access_with_one_login_on_both_layouts(self):
        self.enter()
        with self.portal():
            for ua in ("Mozilla/5.0 (Macintosh)", "Mozilla/5.0 (iPhone) Mobile"):
                def get(path):
                    return self.client.get(path, HTTP_USER_AGENT=ua, secure=True)
                self.assertEqual(get("/dashboard/v2/cuentas/").json()["pamm"], PICKER)
                menu = get(PICKER)
                self.assertEqual(menu.status_code, 200)
                self.assertEqual(menu["X-PAMM-Fragment"], "home-charts")
                self.assertContains(menu, "hx-pamm-card", count=1)
                self.assertContains(menu, "https://" + HOST + CHART)
                self.assertEqual(get(CHART).url, CHART + "nativo/")
                self.assertEqual(get(CHART + "datos/?acceso=1").json(),
                                 {"offer": REF, "pool": 17, "account": 42})
                self.assertNotIn("2fa_next", self.client.session)
                self.assertFalse(self.client.session.get("2fa_verified"))

    @skipUnless(HAS_PORTAL, "Edition without the PAMM portal")
    def test_direct_pamm_link_keeps_fund_and_opens_same_charts(self):
        r = self.client.get(CHART, secure=True)
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login/?next=", r.url)
        self.enter(CHART)
        with self.portal():
            self.assertEqual(self.client.get(CHART, secure=True).url, CHART + "nativo/")
            self.assertEqual(self.client.get(PICKER, secure=True).status_code, 200)

    @skipUnless(HAS_PORTAL, "Edition without the PAMM portal")
    def test_no_managed_funds_and_service_failure_remain_distinct(self):
        from simulator import pamm_offer_web as offers
        self.enter()
        with self.portal():
            with patch.object(offers, "read", return_value=({"funds": []}, 200)):
                self.assertEqual(self.client.get(PICKER, secure=True).status_code, 204)
            with patch.object(offers, "read", side_effect=offers.pilot.Unavailable):
                self.assertEqual(self.client.get(PICKER, secure=True).status_code, 503)
            with patch.object(offers, "read", return_value=({"status": "closed", "reference": REF}, 200)):
                self.assertEqual(self.client.get(CHART, secure=True).status_code, 404)
