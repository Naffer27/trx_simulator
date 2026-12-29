"""Strict Ops permissions and second factor, independent of legacy TOTP flag."""
import pyotp
from django.test import TestCase, override_settings
from django.urls import reverse

from simulator.models import TOTPDevice
from simulator.tests.factories import make_user

OPS_URL             = reverse("simulator:ops_panel")
LOGIN_URL           = reverse("simulator:login")
TOTP_VERIFY_URL     = reverse("simulator:totp_verify")
METRICS_URL         = reverse("simulator:metrics")
BROKER_MON_URL      = reverse("simulator:broker_monitoring")
SNAPSHOTS_URL       = reverse("simulator:broker_snapshots") + "?type=broker"
HEALTH_DETAIL_URL   = "/api/health/detail/"

_JSON_API_URLS = [METRICS_URL, BROKER_MON_URL, SNAPSHOTS_URL, HEALTH_DETAIL_URL]


def _make_totp_device(user, confirmed: bool = True) -> TOTPDevice:
    secret = pyotp.random_base32()
    return TOTPDevice.objects.create(
        user=user,
        secret=f"b64:{__import__('base64').b64encode(secret.encode()).decode()}",
        confirmed=confirmed,
    )


def _set_2fa_verified(client):
    session = client.session
    session["2fa_verified"] = True
    session.save()


# ── ops_panel_view — HTML view with @staff_require_2fa ────────────────────────

@override_settings(STAFF_ACCESS_ENFORCED=True)
class OpsPanel2FATests(TestCase):
    def test_anonymous_redirects_to_login(self):
        resp = self.client.get(OPS_URL)
        self.assertIn(resp.status_code, (301, 302))
        self.assertIn(LOGIN_URL, resp["Location"])

    def test_non_staff_redirects_to_login(self):
        user = make_user()
        self.client.force_login(user)
        resp = self.client.get(OPS_URL)
        self.assertIn(resp.status_code, (301, 302))
        self.assertIn(LOGIN_URL, resp["Location"])

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_staff_with_device_and_no_session_redirects_to_verify(self):
        from .test_staff_access import perm, policy
        staff = make_user(is_staff=True)
        staff.user_permissions.add(perm(policy.OPS))
        _make_totp_device(staff, confirmed=True)
        self.client.force_login(staff)
        resp = self.client.get(OPS_URL)
        self.assertIn(resp.status_code, (301, 302))
        self.assertIn(TOTP_VERIFY_URL, resp["Location"])

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_staff_with_device_and_session_verified_gets_200(self):
        from .test_staff_access import perm, policy
        staff = make_user(is_staff=True)
        staff.user_permissions.add(perm(policy.OPS))
        _make_totp_device(staff, confirmed=True)
        self.client.force_login(staff)
        _set_2fa_verified(self.client)
        resp = self.client.get(OPS_URL)
        self.assertEqual(resp.status_code, 200)

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_missing_device_requires_setup(self):
        from .test_staff_access import perm, policy
        staff = make_user(is_staff=True)
        staff.user_permissions.add(perm(policy.OPS))
        self.client.force_login(staff)
        resp = self.client.get(OPS_URL)
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("simulator:totp_setup"), resp["Location"])

    @override_settings(TOTP_STAFF_REQUIRED=False)
    def test_legacy_setting_does_not_skip_second_factor(self):
        from .test_staff_access import perm, policy
        staff = make_user(is_staff=True)
        staff.user_permissions.add(perm(policy.OPS))
        _make_totp_device(staff, confirmed=True)
        self.client.force_login(staff)
        resp = self.client.get(OPS_URL)
        self.assertEqual(resp.status_code, 302)
        self.assertIn(TOTP_VERIFY_URL, resp["Location"])


# ── JSON API views — inline 2FA enforcement ───────────────────────────────────

@override_settings(STAFF_ACCESS_ENFORCED=True)
class JsonApi2FATests(TestCase):
    """
    Tests run against each JSON staff API. setUp populates self.url_list with
    all target URLs, and each test iterates over them so coverage is uniform.
    """

    def test_anonymous_returns_403_json(self):
        for url in _JSON_API_URLS:
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 403, url)
                data = resp.json()
                self.assertEqual(data.get("error"), "forbidden")

    def test_non_staff_returns_403_json(self):
        user = make_user()
        self.client.force_login(user)
        for url in _JSON_API_URLS:
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 403, url)
                data = resp.json()
                self.assertEqual(data.get("error"), "forbidden")

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_staff_with_device_and_no_session_returns_2fa_required(self):
        from .test_staff_access import perm, policy
        staff = make_user(is_staff=True)
        staff.user_permissions.add(perm(policy.OPS))
        _make_totp_device(staff, confirmed=True)
        self.client.force_login(staff)
        for url in _JSON_API_URLS:
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 403, url)
                data = resp.json()
                self.assertEqual(data.get("error"), "2fa_required", url)

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_staff_with_device_and_session_verified_passes(self):
        from .test_staff_access import perm, policy
        staff = make_user(is_staff=True)
        staff.user_permissions.add(perm(policy.OPS))
        _make_totp_device(staff, confirmed=True)
        self.client.force_login(staff)
        _set_2fa_verified(self.client)
        for url in _JSON_API_URLS:
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertIn(resp.status_code, (200, 503), url)

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_missing_device_requires_setup(self):
        from .test_staff_access import perm, policy
        staff = make_user(is_staff=True)
        staff.user_permissions.add(perm(policy.OPS))
        self.client.force_login(staff)
        for url in _JSON_API_URLS:
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 403, url)
                self.assertEqual(resp.json()["error"], "2fa_required")

    @override_settings(TOTP_STAFF_REQUIRED=False)
    def test_legacy_setting_does_not_skip_second_factor(self):
        from .test_staff_access import perm, policy
        staff = make_user(is_staff=True)
        staff.user_permissions.add(perm(policy.OPS))
        _make_totp_device(staff, confirmed=True)
        self.client.force_login(staff)
        for url in _JSON_API_URLS:
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 403, url)
                self.assertEqual(resp.json()["error"], "2fa_required")
