"""Only fictional terms. No accounts are used as simulation inputs."""
from datetime import date, datetime, time, timezone
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from simulator.models import OwnerRoot, TOTPDevice, SwapRule
from simulator.swap_admin import RuleForm
from simulator.swap_preview import simulate
from .factories import make_user

MON = date(2026, 12, 21)
WED = date(2026, 12, 23)
FRI = date(2026, 12, 25)
OPEN = datetime(2026, 12, 20, 13, tzinfo=timezone.utc)
CUT = datetime(2026, 12, 21, 22, tzinfo=timezone.utc)


def rule(user, **overrides):
    values = dict(symbol="EUR/USD", account_type="DEMO", valid_from=MON, valid_until=date(2026, 12, 31),
                  basis="CASH", buy=D("-5"), sell=D("2.5"), zone="America/New_York", cutoff=time(17),
                  mon=1, tue=1, wed=3, thu=1, fri=1, sat=0, sun=0, exceptions={},
                  reference="Prueba ficticia", author=user)
    return SwapRule.objects.create(**{**values, **overrides})


def run_case(**overrides):
    values = dict(symbol="EUR/USD", account_type="DEMO", product="", start=MON, end=MON,
                  side="BUY", lots=D("0.20"), balance=D("1000.00"), opened=OPEN)
    return simulate(**{**values, **overrides})


class SwapTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()

    def test_long_and_short(self):
        rule(self.user)
        self.assertEqual(run_case()["total"], D("-1.00"))
        self.assertEqual(run_case(side="SELL")["total"], D(".50"))

    def test_calendar_uses_local_day_and_exception(self):
        rule(self.user, exceptions={FRI.isoformat(): 0})
        result = run_case(end=date(2026, 12, 27))
        self.assertEqual([r.factor for r in result["rows"]], [1, 1, 3, 1, 0, 0, 0])
        self.assertEqual(result["final"], D("994"))
        self.assertEqual(sum(r.delta for r in result["rows"]), result["total"])

    def test_cut_boundaries(self):
        rule(self.user)
        self.assertEqual(run_case(opened=CUT)["total"], 0)
        self.assertEqual(run_case(closed=CUT)["total"], 0)
        self.assertEqual(run_case(closed=CUT.replace(second=1))["total"], -1)

    def test_no_policy_is_not_zero(self):
        result = run_case()
        self.assertFalse(result["ready"])
        self.assertIsNone(result["total"])
        self.assertIsNone(result["final"])

    def test_demo_never_inherits_ecn(self):
        rule(self.user, account_type="ECN")
        self.assertFalse(run_case()["ready"])
        self.assertTrue(run_case(account_type="ECN")["ready"])
        self.assertFalse(run_case(account_type="ECN", symbol="XAU/USD")["ready"])

    def test_per_product_and_no_revival_after_expiry(self):
        rule(self.user)
        rule(self.user, product="vip", buy=D("-8"), valid_until=MON)
        self.assertEqual(run_case(product="VIP")["total"], D("-1.60"))
        self.assertEqual(run_case(product="other")["total"], D("-1.00"))
        result = run_case(product="vip", end=WED)
        self.assertIsNone(result["total"])
        self.assertEqual(len(result["rows"]), 2)

    def test_new_version_replaces_on_the_day_and_preserves_previous(self):
        rule(self.user)
        rule(self.user, valid_from=WED, buy=D("-1"))
        self.assertEqual(run_case(end=WED)["total"], D("-2.60"))
        self.assertEqual(run_case()["total"], D("-1.00"))

    def test_exemption_is_explicit(self):
        rule(self.user, basis="FREE", buy=None, sell=None)
        self.assertEqual(run_case()["rows"][0].status, "Exención")
        self.assertEqual(run_case()["total"], 0)

    def test_zero_is_distinct_from_exemption(self):
        rule(self.user, sell=D("0"))
        self.assertEqual(run_case(side="SELL")["rows"][0].status, "Tarifa cero")

    def test_per_point(self):
        rule(self.user, basis="POINTS", point_usd=D("1.70"))
        self.assertEqual(run_case()["total"], D("-1.70"))

    def test_annual_rate_requires_notional(self):
        rule(self.user, basis="YEAR360")
        self.assertIsNone(run_case()["total"])
        self.assertEqual(run_case(notional_per_lot=D("36000"))["total"], D("-1.00"))

    def test_365_base(self):
        rule(self.user, basis="YEAR365")
        self.assertEqual(run_case(notional_per_lot=D("36500"), side="SELL")["total"], D(".50"))

    def test_round_balance_then_derive_cents(self):
        rule(self.user, buy=D("-.055"))
        result = run_case(lots=D("1"), balance=D("1049.55"))
        self.assertEqual(result["final"], D("1049.50"))
        self.assertEqual(result["total"], D("-.05"))
        self.assertEqual(run_case(lots=D("1"), balance=D("1049.56"))["total"], D("-.06"))

    def test_no_guesses_for_missing_or_ambiguous_local_time(self):
        for day, hour in [(date(2026, 3, 8), 2), (date(2026, 11, 1), 1)]:
            rule(self.user, valid_from=day, cutoff=time(hour, 30))
            result = run_case(start=day, end=day, opened=OPEN.replace(year=2025))
            self.assertFalse(result["ready"])
            self.assertIsNone(result["rows"][0].utc)

    def test_summer_and_winter(self):
        rule(self.user, valid_from=date(2026, 1, 1))
        summer = date(2026, 7, 1)
        r = run_case(start=summer, end=summer, opened=OPEN.replace(year=2025))
        self.assertEqual(r["rows"][0].utc.hour, 21)
        self.assertEqual(run_case()["rows"][0].utc, CUT)

    def test_invalid_rules(self):
        for bad in [dict(buy=None), dict(sell=None), dict(basis="FREE"), dict(basis="POINTS"),
                    dict(zone="imaginary"), dict(valid_until=date(2025, 2, 2)), dict(symbol="BAD"),
                    dict(sun=8), dict(exceptions={"bad": 2}), dict(exceptions={"2026-12-23": True}),
                    dict(exceptions={"2025-01-02": 1}), dict(point_usd=D(5))]:
            with self.subTest(case=bad), self.assertRaises(ValidationError):
                rule(self.user, **bad)

    def test_duplicate_and_edits_denied(self):
        first = rule(self.user)
        with self.assertRaises(ValidationError):
            rule(self.user)
        first.buy = D(777)
        with self.assertRaises(ValidationError):
            first.save()
        self.assertEqual(run_case()["total"], -1)

    def test_invalid_inputs(self):
        for bad in [dict(lots=D("-1")), dict(lots=D("NaN")), dict(lots=D("Infinity")),
                    dict(lots=1.5), dict(side="both"), dict(closed=OPEN), dict(opened=OPEN.replace(tzinfo=None)),
                    dict(balance=D("0.005")), dict(end=date(2027, 2, 1))]:
            with self.subTest(case=bad), self.assertRaises(ValueError):
                run_case(**bad)

    def test_only_tariff_selects_on_repeated_preview(self):
        rule(self.user)
        with CaptureQueriesContext(connection) as queries:
            a = run_case(end=WED)
            b = run_case(end=WED)
        self.assertEqual(a, b)
        self.assertEqual(len(queries.captured_queries), 2)
        for query in queries.captured_queries:
            self.assertTrue(query["sql"].startswith("SELECT"))
            self.assertIn("simulator_swaprule", query["sql"])


@override_settings(INTERACTIVE_SESSION_ENABLED=False, TOTP_ADMIN_TREASURY_REQUIRED=False,
                   STORAGES={"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                             "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class AdminSwapTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user(is_superuser=True, is_staff=True)
        OwnerRoot.objects.create(user=cls.user, established_by="test")
        TOTPDevice.objects.create(user=cls.user, confirmed=True, secret="fixture")
        cls.url = reverse("admin:simulator_swaprule_preview")
        cls.add = reverse("admin:simulator_swaprule_add")
        cls.index = reverse("admin:simulator_swaprule_changelist")
        cls.payload = dict(symbol="EUR/USD", account_type="DEMO", start="2026-12-21", end="2026-12-23",
                           opened="2026-12-21T16:00", balance="1000.00", lots="0.20", side="BUY")
        cls.inputs = dict(symbol="EUR/USD", account_type="DEMO", valid_from="2026-12-21", valid_until="2026-12-31",
                          buy="-5", sell="2.5", basis="CASH", cutoff="17:00", zone="America/New_York",
                          mon=1, tue=1, wed=3, thu=1, fri=1, sat=0, sun=0,
                          calendar="2026-12-25=0", reference="Ensayo")

    def login(self, user=None, verify=True):
        self.client.force_login(user or self.user)
        if verify:
            session = self.client.session
            session["2fa_verified"] = True
            session.save()

    def test_requires_login(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_no_admin_link_before_migration(self):
        self.login()
        with patch.object(connection.introspection, "table_names", return_value=[]):
            self.assertNotContains(self.client.get(reverse("admin:index")), self.index)
            self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_owner_needs_two_factor(self):
        self.login(verify=False)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.get(self.add).status_code, 403)

    def test_other_superuser_not_owner(self):
        other = make_user(is_staff=True, is_superuser=True)
        TOTPDevice.objects.create(user=other, confirmed=True, secret="test")
        self.login(other)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.add, self.inputs).status_code, 403)

    def test_admin_workflow_and_signed_totals(self):
        self.login()
        self.assertContains(self.client.get(self.add), "Días por corte")
        response = self.client.post(self.add, self.inputs)
        self.assertEqual(response.status_code, 302, getattr(response, "context", ""))
        obj = SwapRule.objects.get()
        self.assertEqual(obj.author, self.user)
        self.assertEqual(obj.exceptions, {"2026-12-25": 0})
        self.assertTrue(LogEntry.objects.filter(user=self.user, object_id=str(obj.pk)).exists())
        self.assertContains(self.client.get(self.index), "Simular cortes")
        response = self.client.post(self.url, self.payload)
        self.assertContains(response, "Saldo simulado")
        self.assertEqual(response.context["result"]["total"], -5)
        self.assertTrue("no-cache" in response["Cache-Control"])
        self.assertContains(self.client.get(self.url + "?version=" + str(obj.pk)), 'value="2026-12-21"')
        self.assertEqual(self.client.get(reverse("admin:simulator_swaprule_change", args=[obj.pk])).status_code, 200)
        self.assertEqual(self.client.post(reverse("admin:simulator_swaprule_delete", args=[obj.pk])).status_code, 403)

    def test_invalid_volume_and_no_policy(self):
        self.login()
        self.assertContains(self.client.post(self.url, {**self.payload, "lots": ".004"}), "pasos")
        self.assertContains(self.client.post(self.url, self.payload), "Simulación incompleta")

    def test_calendar_rejects_duplicates_and_invalid_dates(self):
        for value in ("2026-12-25=0\n2026-12-25=1", "2026-12-99=1", "2026-12-25=-1"):
            form = RuleForm(data={**self.inputs, "calendar": value})
            self.assertFalse(form.is_valid())

    def test_csrf(self):
        self.client = Client(enforce_csrf_checks=True)
        self.login()
        self.assertEqual(self.client.post(self.url, self.payload).status_code, 403)
        self.assertEqual(self.client.post(self.add, self.inputs).status_code, 403)
        self.assertFalse(SwapRule.objects.exists())
