"""CHARTS-EMAIL-CODE DIC-2026 — código por correo para entrar a MB Charts.

Verifica: apagado por defecto no cambia nada; con el modo correo el panel exige
el código; el código sirve una sola vez, vence y 5 fallos bloquean; la
inactividad (2 h) y el tope (12 h) se revisan solo al abrir el panel; el
WebSocket de un gráfico ya abierto no se corta por tiempo.
"""
import re
import time
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from simulator import email_unlock as eu, trading_lock
from .factories import make_user


def _code_from_outbox():
    return re.search(r"\b(\d{6})\b", mail.outbox[-1].body).group(1)


class EmailCodeModuleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user()
        self.user.email = "trader@example.com"
        self.user.save()

    def test_send_emails_a_six_digit_code_and_stores_only_a_hash(self):
        ok, err = eu.send_code(self.user)
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(mail.outbox[-1].to, ["trader@example.com"])
        code = _code_from_outbox()
        stored = cache.get(eu._k(self.user.pk, "hash"))
        self.assertNotIn(code, stored)
        self.assertEqual(len(stored), 64)

    def test_correct_code_works_once(self):
        eu.send_code(self.user)
        code = _code_from_outbox()
        self.assertEqual(eu.verify_code(self.user, code), (True, None))
        self.assertFalse(eu.verify_code(self.user, code)[0])

    def test_wrong_code_rejected_and_five_failures_lock(self):
        eu.send_code(self.user)
        code = _code_from_outbox()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(4):
            self.assertFalse(eu.verify_code(self.user, wrong)[0])
        ok, err = eu.verify_code(self.user, wrong)
        self.assertFalse(ok)
        self.assertTrue(eu.is_locked(self.user))
        self.assertFalse(eu.verify_code(self.user, code)[0])  # ni el bueno sirve bloqueado

    def test_non_numeric_code_rejected(self):
        eu.send_code(self.user)
        self.assertFalse(eu.verify_code(self.user, "abcdef")[0])
        self.assertFalse(eu.verify_code(self.user, "")[0])

    def test_cooldown_and_send_cap(self):
        self.assertTrue(eu.send_code(self.user)[0])
        ok, err = eu.send_code(self.user)
        self.assertFalse(ok)
        self.assertEqual(len(mail.outbox), 1)
        cache.delete(eu._k(self.user.pk, "cooldown"))
        cache.set(eu._k(self.user.pk, "sent"), eu.SEND_MAX, 600)
        self.assertFalse(eu.send_code(self.user)[0])

    def test_user_without_email_cannot_request(self):
        self.user.email = ""
        self.user.save()
        ok, err = eu.send_code(self.user)
        self.assertFalse(ok)
        self.assertEqual(len(mail.outbox), 0)

    def test_mail_failure_gives_generic_error_and_stores_nothing(self):
        with mock.patch("simulator.email_unlock.send_mail", side_effect=OSError("smtp")):
            ok, err = eu.send_code(self.user)
        self.assertFalse(ok)
        self.assertEqual(err, eu.GENERIC_SEND_ERROR)
        self.assertFalse(eu.has_pending(self.user))

    def test_mask_email(self):
        self.assertEqual(eu.mask_email("naffer@email.com"), "n***r@email.com")
        self.assertEqual(eu.mask_email(""), "")


@override_settings(TRADING_EMAIL_CODE=True)
class EmailModeFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user()
        self.user.email = "trader@example.com"
        self.user.save()
        self.client.force_login(self.user)

    def _unlock(self):
        self.client.post(reverse("simulator:trading_unlock"), {"action": "send"})
        return self.client.post(reverse("simulator:trading_unlock"),
                                {"action": "verify", "code": _code_from_outbox()})

    def test_panel_redirects_to_unlock_when_locked(self):
        resp = self.client.get("/dashboard/v2/")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, reverse("simulator:trading_unlock"))

    def test_unlock_page_offers_to_send_the_code(self):
        resp = self.client.get(reverse("simulator:trading_unlock"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "t***r@example.com")

    def test_full_flow_unlocks_and_returns_to_panel(self):
        self.client.get("/dashboard/v2/")           # guarda el "next"
        resp = self._unlock()
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, "/dashboard/v2/")
        sess = self.client.session
        self.assertEqual(str(sess[trading_lock.SESSION_KEY]), str(self.user.pk))
        self.assertIn(trading_lock.AT_KEY, sess)
        self.assertIn(trading_lock.SEEN_KEY, sess)

    def test_wrong_code_does_not_unlock(self):
        self.client.post(reverse("simulator:trading_unlock"), {"action": "send"})
        code = _code_from_outbox()
        wrong = "000000" if code != "000000" else "111111"
        resp = self.client.post(reverse("simulator:trading_unlock"), {"action": "verify", "code": wrong})
        self.assertEqual(resp.status_code, 400)
        self.assertNotIn(trading_lock.SESSION_KEY, self.client.session)

    def _set_times(self, at_ago, seen_ago):
        s = self.client.session
        now = time.time()
        s[trading_lock.AT_KEY] = now - at_ago
        s[trading_lock.SEEN_KEY] = now - seen_ago
        s.save()

    def test_idle_for_over_two_hours_asks_for_code_again(self):
        self._unlock()
        self._set_times(at_ago=3 * 3600, seen_ago=2 * 3600 + 60)
        resp = self.client.get("/dashboard/v2/")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, reverse("simulator:trading_unlock"))

    def test_max_twelve_hours_even_with_activity(self):
        self._unlock()
        self._set_times(at_ago=12 * 3600 + 60, seen_ago=10)
        resp = self.client.get("/dashboard/v2/")
        self.assertEqual(resp.status_code, 302)

    def test_recent_activity_keeps_panel_open_and_refreshes_clock(self):
        self._unlock()
        self._set_times(at_ago=5 * 3600, seen_ago=1800)
        resp = self.client.get("/dashboard/v2/")
        self.assertNotEqual(resp.url if resp.status_code == 302 else "", reverse("simulator:trading_unlock"))
        self.assertLess(time.time() - self.client.session[trading_lock.SEEN_KEY], 30)

    def test_open_socket_is_never_cut_by_time(self):
        self._unlock()
        self._set_times(at_ago=20 * 3600, seen_ago=20 * 3600)
        scope = {"user": self.user, "session": mock.Mock(session_key=self.client.session.session_key)}
        self.assertTrue(trading_lock.socket_trading_unlocked(scope))


class EmailModeOffTests(TestCase):
    def test_off_by_default(self):
        with mock.patch.dict("os.environ", {"TRADING_EMAIL_CODE": "false", "TRADING_2FA_REQUIRED": "false"}):
            self.assertFalse(trading_lock.email_mode())
            self.assertFalse(trading_lock.enabled())

    @override_settings(TRADING_2FA_REQUIRED=True)
    def test_authy_path_still_used_when_email_mode_off(self):
        cache.clear()
        user = make_user()
        self.client.force_login(user)
        resp = self.client.get(reverse("simulator:trading_unlock"))
        self.assertNotContains(resp, "Enviarme el código")
