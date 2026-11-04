"""TRADING-LOCK NOV-2026 — candado aparte del panel de trading (autorizado por el Owner).

Verifica: apagado por defecto no cambia nada; encendido exige código de Authy
para el panel y para el WebSocket; un código usado no se reutiliza; 5 fallos bloquean.
"""
from unittest import mock

import pyotp
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import resolve, reverse

from simulator import trading_lock
from simulator.models import TOTPDevice
from simulator.two_factor import _decrypt_secret, _encrypt_secret
from .factories import make_user


def make_totp_device(user):
    """Dispositivo Authy con una clave REAL cifrada (el make_totp_device de
    factories.py guarda una clave de relleno que no se puede descifrar)."""
    return TOTPDevice.objects.create(
        user=user, secret=_encrypt_secret(pyotp.random_base32()), confirmed=True)


def _ok_view(request):
    return HttpResponse("panel")


class TradingLockDecoratorTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user()
        self.rf = RequestFactory()

    def _req(self, path="/dashboard/v2/"):
        from django.contrib.sessions.backends.db import SessionStore
        req = self.rf.get(path)
        req.user = self.user
        req.session = SessionStore()
        return req

    def test_off_by_default_passes_through(self):
        with mock.patch.dict("os.environ", {"TRADING_2FA_REQUIRED": "false"}):
            self.assertFalse(trading_lock.enabled())
            resp = trading_lock.require_trading_unlock(_ok_view)(self._req())
        self.assertEqual(resp.content, b"panel")

    @override_settings(TRADING_2FA_REQUIRED=True)
    def test_on_and_locked_redirects_to_unlock(self):
        req = self._req("/dashboard/v2/7/")
        resp = trading_lock.require_trading_unlock(_ok_view)(req)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, reverse("simulator:trading_unlock"))
        self.assertEqual(req.session[trading_lock.NEXT_KEY], "/dashboard/v2/7/")

    @override_settings(TRADING_2FA_REQUIRED=True)
    def test_on_and_unlocked_passes_through(self):
        req = self._req()
        req.session[trading_lock.SESSION_KEY] = self.user.pk
        resp = trading_lock.require_trading_unlock(_ok_view)(req)
        self.assertEqual(resp.content, b"panel")

    def test_panel_urls_are_wrapped(self):
        for path in ("/dashboard/", "/dashboard/5/", "/dashboard/alt/", "/dashboard/v2/", "/dashboard/v2/5/"):
            func = resolve(path).func
            self.assertTrue(getattr(func, "_trading_lock", False), path)


@override_settings(TRADING_2FA_REQUIRED=True)
class TradingUnlockViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user()
        self.client.force_login(self.user)

    def _code(self, device, offset=0):
        totp = pyotp.TOTP(_decrypt_secret(device.secret))
        import time
        return totp.at(int(time.time()) + offset * totp.interval)

    def test_without_authy_asks_to_activate(self):
        resp = self.client.get(reverse("simulator:trading_unlock"))
        self.assertContains(resp, "Activa Authy para operar")

    def test_correct_code_unlocks_and_returns_to_panel(self):
        device = make_totp_device(self.user)
        s = self.client.session
        s[trading_lock.NEXT_KEY] = "/dashboard/v2/"
        s.save()
        resp = self.client.post(reverse("simulator:trading_unlock"), {"code": self._code(device)})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, "/dashboard/v2/")
        self.assertEqual(self.client.session[trading_lock.SESSION_KEY], self.user.pk)

    def test_wrong_code_rejected(self):
        make_totp_device(self.user)
        resp = self.client.post(reverse("simulator:trading_unlock"), {"code": "000000"})
        self.assertEqual(resp.status_code, 400)
        self.assertNotIn(trading_lock.SESSION_KEY, self.client.session)

    def test_same_code_cannot_be_reused(self):
        device = make_totp_device(self.user)
        code = self._code(device)
        self.client.post(reverse("simulator:trading_unlock"), {"code": code})
        s = self.client.session
        s.pop(trading_lock.SESSION_KEY)
        s.save()
        resp = self.client.post(reverse("simulator:trading_unlock"), {"code": code})
        self.assertEqual(resp.status_code, 400)

    def test_five_failures_lock(self):
        device = make_totp_device(self.user)
        for _ in range(5):
            self.client.post(reverse("simulator:trading_unlock"), {"code": "000000"})
        resp = self.client.post(reverse("simulator:trading_unlock"), {"code": self._code(device)})
        self.assertEqual(resp.status_code, 429)

    def test_open_redirect_blocked(self):
        device = make_totp_device(self.user)
        s = self.client.session
        s[trading_lock.NEXT_KEY] = "https://evil.example.com/"
        s.save()
        resp = self.client.post(reverse("simulator:trading_unlock"), {"code": self._code(device)})
        self.assertEqual(resp.url, "/dashboard/")

    def test_login_counters_never_written(self):
        device = make_totp_device(self.user)
        self.client.post(reverse("simulator:trading_unlock"), {"code": "000000"})
        device.refresh_from_db()
        self.assertEqual(device.login_failures, 0)
        self.assertEqual(device.login_last_step, -1)


class TradingLockSocketTests(TestCase):
    def setUp(self):
        self.user = make_user()

    def _scope(self, unlocked):
        from django.contrib.sessions.backends.db import SessionStore
        store = SessionStore()
        if unlocked:
            store[trading_lock.SESSION_KEY] = self.user.pk
        store.create()
        return {"user": self.user, "session": store}

    @override_settings(TRADING_2FA_REQUIRED=False)
    def test_off_always_allows(self):
        self.assertTrue(trading_lock.socket_trading_unlocked(self._scope(False)))

    @override_settings(TRADING_2FA_REQUIRED=True)
    def test_on_requires_unlock(self):
        self.assertFalse(trading_lock.socket_trading_unlocked(self._scope(False)))
        self.assertTrue(trading_lock.socket_trading_unlocked(self._scope(True)))

    def test_consumer_checks_unlock_on_connect(self):
        import inspect
        from simulator.consumers import TradingConsumer
        src = inspect.getsource(TradingConsumer.connect)
        self.assertIn("_trading_unlocked()", src)
