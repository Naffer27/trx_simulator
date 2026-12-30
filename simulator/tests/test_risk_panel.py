"""Read-only desk regression cases. All prices and trading accounts are synthetic."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import MagicMock, patch

from django.core import mail
from django.template.loader import render_to_string
from django.db import connections
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from simulator.admin import _compute_control_data
from simulator.broker_monitoring import full_report
from simulator.models import BrokerAuditEvent, TradingAccount
from simulator.risk_panel import risk_color, snapshot_age
from simulator.tests.factories import make_account, make_position, make_user
from .staff_session import staff_session


@override_settings(TOTP_STAFF_REQUIRED=False, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class RiskDeskTests(TestCase):
    def setUp(self):
        staff_session(self.client, make_user(is_staff=True, is_superuser=True))
        self.prices = {"EUR/USD": (D("1.10"), "FRESH")}
        resolver = patch("simulator.broker_exposure._resolve_symbol_prices",
                         side_effect=lambda symbols: {
                             s: self.prices.get(s, (None, "UNAVAILABLE")) for s in symbols})
        resolver.start()
        self.addCleanup(resolver.stop)
        self.center = reverse("admin:brokerrevsnap_control")
        self.data = reverse("admin:brokerrevsnap_control_data")
        self.feed = "/staff/ops/?fragment=risk&account_scope="

    def test_magnitude(self):
        for value, band in ((22000, "bear"), (10000, "warn"), (5000, "bull"), (0, "bull")):
            self.assertEqual(risk_color(value), band)
            self.assertEqual(risk_color(-value), band)

    def test_exposure_links_preserve_filter(self):
        for scope, destinations in (("real", ["real"]), ("demo", ["demo"]),
                                    ("prop", ["challenge", "funded"])):
            resp = self.client.get(self.center, {"account_scope": scope})
            for dest in destinations:
                target = reverse("admin:broker_live_analytics") + "?scope=" + dest
                self.assertContains(resp, target)
                self.assertEqual(self.client.get(target).context["data"]["risk_scope"], dest)

    def test_global_separate_and_panel_only(self):
        make_position(make_account(account_type="DEMO"), side="SELL", qty=D(".20"))
        real = _compute_control_data("real")
        demo = _compute_control_data("demo")
        self.assertEqual(real["ops"]["open_positions"], 0)
        self.assertEqual(real["scope_alerts"], [])
        self.assertEqual(demo["ops"]["net_exposure_usd"], -22000)
        self.assertEqual(real["broker_health"]["status"], "critical")
        self.assertEqual(BrokerAuditEvent.objects.count(), 0)
        self.assertFalse(mail.outbox)

    def test_missing_is_not_zero(self):
        make_position(make_account(account_type="ECN"), qty=D(".20"))
        self.prices.clear()
        data = _compute_control_data("real")
        self.assertFalse(data["valuation_complete"])
        self.assertTrue(data["scope_alerts"])
        self.assertIn("EUR/USD", data["risk_exposure"]["missing_symbols"])
        self.assertIsNone(data["ops"]["net_exposure_usd"])
        self.assertContains(self.client.get(self.feed + "real"), "Sin valorar")

    def test_covered_zero_is_valid(self):
        for side in ("BUY", "SELL"):
            make_position(make_account(account_type="DEMO"), qty=D(".20"), side=side)
        data = _compute_control_data("demo")
        self.assertEqual(data["ops"]["net_exposure_usd"], 0)
        self.assertEqual(data["risk_exposure"]["gross_notional"], 44000)
        self.assertTrue(data["valuation_complete"])

    def test_cache_age_expiry_and_scope(self):
        store = MagicMock()
        store.get.return_value = None
        with patch("redis.from_url", return_value=store):
            resp = self.client.get(self.data, {"account_scope": "demo"})
            self.assertIn("no-store", resp["Cache-Control"])
            _, ttl, raw = store.setex.call_args.args
            self.assertEqual(ttl, 5)
            data = json.loads(raw)
            make_position(make_account(account_type="DEMO"), qty=D(".10"))
            for seconds, scope, count in ((3, "demo", 0), (3, "real", 1), (25, "demo", 1)):
                stamp = (timezone.now() - timedelta(seconds=seconds)).isoformat()
                store.get.return_value = json.dumps(dict(data, ts=stamp, account_scope=scope))
                item = self.client.get(self.data, {"account_scope": "demo"}).json()
                self.assertEqual(item["ops"]["open_positions"], count)
                self.assertEqual(item["account_scope"], "demo")
                if not count:
                    self.assertGreaterEqual(item["snap_age_s"], 3)

    def test_invalid_time(self):
        for ts in (None, "", "2026-01-01", (timezone.now() + timedelta(days=1)).isoformat()):
            self.assertIsNone(snapshot_age({"ts": ts}))

    def test_critical_and_partial(self):
        make_position(make_account(account_type="DEMO", balance=D("180")), qty=D(".10"))

        def fail(*args, **kwargs):
            raise ValueError("incomplete metrics")

        with patch("simulator.broker_monitoring.position_metrics", new=fail):
            report = full_report("demo")
        self.assertEqual(report["alerts"]["overall_status"], "critical")
        html = render_to_string("simulator/risk_feed.html", {"broker_report": report})
        self.assertIn("Se detectó riesgo crítico", html)
        self.assertIn("Evaluación incompleta", html)

    def test_display_limit_does_not_limit_count(self):
        user = make_user()
        for _ in range(21):
            make_account(user=user, account_type="DEMO", balance=D("1000"))
        TradingAccount.objects.filter(user=user).update(equity=D("500"))
        report = full_report("demo")
        self.assertEqual(report["alerts"]["critical_equity_loss"], 21)
        self.assertEqual(len(report["concentration_risk"]), 20)
        self.assertEqual(full_report("real")["alerts"]["critical_equity_loss"], 0)
        self.assertContains(self.client.get(self.feed + "demo"), "Pérdida crítica · 21")

    def test_fragment_permissions_and_scope(self):
        self.assertEqual(self.client.get(self.feed + "invalid").status_code, 400)
        response = self.client.get(self.feed + "demo")
        self.assertContains(response, 'data-scope="demo"')
        self.assertIn("no-store", response["Cache-Control"])
        self.client.force_login(make_user(is_staff=False))
        self.assertEqual(self.client.get(self.feed + "demo").status_code, 302)
        self.client.logout()
        for target in (self.feed + "demo", self.data, self.center):
            self.assertEqual(self.client.get(target).status_code, 302)

    def observation(self):
        from simulator.broker_audit import observe_broker_alerts
        from simulator.risk_panel import _observations
        make_position(make_account(account_type="DEMO"), side="SELL", qty=D(".20"))
        self.assertGreater(observe_broker_alerts(), 0)
        self.assertEqual(observe_broker_alerts(), 0)
        return _observations().first()

    def test_recorded_while_panel_closed_then_reviewed(self):
        from simulator.models import AuditLog
        from simulator.risk_panel import REVIEW_EVENT
        event = self.observation()
        before = BrokerAuditEvent.objects.count()
        url = reverse("admin:brokerrevsnap_review", args=[event.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {"state": "closed"}).status_code, 409)
        for state in ("seen", "seen", "escalated", "closed"):
            resp = self.client.post(url, {"state": state})
            self.assertTrue(resp.json()["ok"])
            data = self.client.get(self.data, {"account_scope": "real"}).json()
            row = next(row for row in data["reviews"]["items"] if row["id"] == event.pk)
            self.assertEqual(row["state"], state)
            self.assertEqual(data["broker_health"]["status"], "critical")
        self.assertEqual(self.client.post(url, {"state": "seen"}).status_code, 409)
        actions = AuditLog.objects.filter(event_type=REVIEW_EVENT)
        self.assertEqual(actions.count(), 3)
        self.assertFalse(actions.filter(user=None).exists())
        self.assertFalse(actions.exclude(account=None).exists())
        self.assertEqual(BrokerAuditEvent.objects.count(), before)
        self.assertFalse(mail.outbox)

    def test_no_receipt_without_csrf_or_permission(self):
        from django.test import Client
        from simulator.models import AuditLog
        from simulator.risk_panel import REVIEW_EVENT
        event = self.observation()
        url = reverse("admin:brokerrevsnap_review", args=[event.pk])
        client = Client(enforce_csrf_checks=True)
        staff_session(client, make_user(is_staff=True, is_superuser=True))
        self.assertEqual(client.post(url, {"state": "seen"}).status_code, 403)
        staff_session(self.client, make_user(is_staff=True, is_superuser=False))
        self.assertEqual(self.client.post(url, {"state": "seen"}).status_code, 403)
        self.assertFalse(AuditLog.objects.filter(event_type=REVIEW_EVENT).exists())

    def test_cache_outage_and_recovery(self):
        with patch("redis.from_url", side_effect=ConnectionError("offline")):
            data = self.client.get(self.data, {"account_scope": "demo"}).json()
        self.assertEqual(data["account_scope"], "demo")
        self.assertEqual(data["ops"]["open_positions"], 0)
        self.assertTrue(data["valuation_complete"])
        self.assertEqual(self.client.get(self.data, {"risk_before": "-1"}).status_code, 400)

    def test_margin_respects_stricter_account_threshold(self):
        account = make_account(account_type="DEMO", balance=D("280"))
        make_position(account, qty=D(".10"))
        TradingAccount.objects.filter(pk=account.pk).update(
            margin_call_level_snapshot=D("300"), stopout_level_snapshot=D("260"))
        self.assertEqual(full_report("demo")["alerts"]["critical_margin_count"], 1)
        self.assertContains(self.client.get(self.feed + "demo"), "Margin call")

    def test_partial_analytics_does_not_report_green_zero(self):
        make_position(make_account(account_type="ECN"), qty=D(".20"))
        self.prices.clear()
        resp = self.client.get(reverse("admin:brokerrevsnap_analytics"), {"account_scope": "real"})
        self.assertContains(resp, "Sin valorar")
        with patch("simulator.exposure_engine.marks", return_value={}):
            desk = self.client.get(reverse("admin:broker_live_analytics"), {"scope": "real"})
        self.assertContains(desk, "Valoración incompleta")
        self.assertNotContains(desk, "Sin alertas de riesgo detectadas")
        self.assertNotContains(desk, "Sin posiciones abiertas")

    def test_scoped_account_snapshot_and_no_observer_write(self):
        make_position(make_account(account_type="DEMO", balance=D("180")), qty=D(".10"))
        self.assertContains(self.client.get(self.feed + "demo"), "Se detectó riesgo crítico")
        self.assertNotContains(self.client.get(self.feed + "real"), "Se detectó riesgo crítico")
        self.assertEqual(BrokerAuditEvent.objects.count(), 0)
        self.assertFalse(mail.outbox)


class ConcurrentReviews(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_staff_clicks_make_one_receipt(self):
        from simulator.broker_audit import EV_RISK_ALERT_OBSERVED
        from simulator.models import AuditLog
        from simulator.risk_panel import REVIEW_EVENT, review

        event = BrokerAuditEvent.objects.create(
            event_type=EV_RISK_ALERT_OBSERVED, severity="HIGH", category="RISK",
            description="Synthetic notice", actor_type="SYSTEM")
        staff = [make_user(is_staff=True, is_superuser=True) for _ in range(2)]
        start = Barrier(2)

        def confirm(user):
            try:
                request = RequestFactory().post("/review/", {"state": "seen"})
                request.user = user
                start.wait(timeout=5)
                return review(request, event.pk).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(confirm, staff)), [200, 200])
        self.assertEqual(AuditLog.objects.filter(event_type=REVIEW_EVENT).count(), 1)
