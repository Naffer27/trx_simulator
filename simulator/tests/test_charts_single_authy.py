"""CHARTS-LINK DIC-2026: en charts.* el Authy del login tambien abre el candado."""
from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from simulator import trading_lock as tl


def _req(host):
    return SimpleNamespace(
        user=SimpleNamespace(pk=7), session=_Session(), get_host=lambda: host
    )


class _Session(dict):
    modified = False


@override_settings(TRADING_2FA_REQUIRED=True, TRADING_EMAIL_CODE=False,
                   CHARTS_BASE_URL="https://charts.example.com")
class SingleAuthyTests(SimpleTestCase):
    def test_charts_host_unlocks(self):
        r = _req("charts.example.com")
        tl.unlock_after_totp_login(r)
        self.assertEqual(r.session.get(tl.SESSION_KEY), 7)

    def test_main_host_does_not_unlock(self):
        r = _req("example.com")
        tl.unlock_after_totp_login(r)
        self.assertNotIn(tl.SESSION_KEY, r.session)

    @override_settings(TRADING_2FA_REQUIRED=False)
    def test_lock_off_does_nothing(self):
        r = _req("charts.example.com")
        tl.unlock_after_totp_login(r)
        self.assertNotIn(tl.SESSION_KEY, r.session)

    @override_settings(TRADING_EMAIL_CODE=True)
    def test_email_mode_does_nothing(self):
        r = _req("charts.example.com")
        tl.unlock_after_totp_login(r)
        self.assertNotIn(tl.SESSION_KEY, r.session)

    @override_settings(CHARTS_BASE_URL="")
    def test_link_off_does_nothing(self):
        r = _req("charts.example.com")
        tl.unlock_after_totp_login(r)
        self.assertNotIn(tl.SESSION_KEY, r.session)
