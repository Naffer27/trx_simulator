"""Regression tests for the deployment gates. No real signal or service required."""
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, SimpleTestCase, override_settings

from deploy.scripts.production_health import freshness
from simulator.tests.test_staff_access import employee, _set_2fa_verified


@override_settings(APP_ENV="production", STAFF_ACCESS_ENFORCED=True)
class DiagnosticAccessTests(TestCase):
    url = "/api/health/detail/"

    def test_without_ops_permission(self):
        self.client.force_login(employee())
        _set_2fa_verified(self.client)
        response = self.client.get(self.url)
        self.assertEqual((response.status_code, response.json()), (403, {"error": "forbidden"}))

    def test_without_second_factor(self):
        self.client.force_login(employee("can_view_ops"))
        response = self.client.get(self.url)
        self.assertEqual((response.status_code, response.json()), (403, {"error": "2fa_required"}))

    def test_authorized_observer(self):
        self.client.force_login(employee("can_view_ops"))
        _set_2fa_verified(self.client)
        response = self.client.get(self.url)
        self.assertIn(response.status_code, (200, 503))
        for key in ("db", "redis", "celery_beat", "backup", "media_backup", "offsite_backup"):
            self.assertIn(key, response.json())
        self.assertEqual(response.json()["db"]["status"], "ok")

    def test_dependency_alert_does_not_leak_into_public_health(self):
        self.client.force_login(employee("can_view_ops"))
        _set_2fa_verified(self.client)
        with self.settings(REDIS_URL="redis://example.invalid"), patch("redis.from_url", side_effect=TimeoutError):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["redis"]["status"], "error")
        response = self.client.get("/api/health/")
        self.assertEqual((response.status_code, response.json()), (200, {"status": "ok"}))


class SignalTests(SimpleTestCase):
    def test_stale_missing_and_future_signals(self):
        for state, age in (("fresh", -1), ("fresh", 101), ("stale", 1), ("missing", None), ("invalid", None)):
            self.assertEqual(freshness(SimpleNamespace(status=state, age_seconds=age,
                                                       stale_after_seconds=100)), "alert")

    def test_fresh_signal(self):
        self.assertEqual(freshness(SimpleNamespace(status="fresh", age_seconds=45,
                                                   stale_after_seconds=100)), 45)


    def test_postgresql_backup_signal(self):
        self.assertEqual(freshness(SimpleNamespace(status="ok", age_seconds=0,
                                                   stale_after_seconds=100)), 0)
