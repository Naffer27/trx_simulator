"""Point 14. None of the reports, including saved ones, uses a client table."""
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase, SimpleTestCase, Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from simulator.financial_stress import Case, evaluate, run, quote
from simulator.models import AuditLog
from simulator.stress_admin import ScenarioForm, DEFAULTS, RUN, REVIEW
from .factories import make_user


def inputs(**values):
    form = ScenarioForm(dict(DEFAULTS, **values))
    assert form.is_valid(), form.errors
    return form.cleaned_data


class Engine(SimpleTestCase):
    def test_portfolio_is_stateless(self):
        report = run(inputs())
        self.assertEqual(report, run(inputs()))
        self.assertEqual(len(report["rows"]), 16)
        self.assertEqual(report["incomplete"], 1)
        self.assertNotIn("broker", report["rows"][11])
        self.assertEqual(report["rows"][0]["broker"], 0)
        self.assertEqual(report["rows"][13]["due"], 50000)
        self.assertEqual(report["rows"][13]["capital"], 50000)
        self.assertEqual(report["rows"][13]["liquidity"], 5000)
        self.assertEqual(report["gross"], sum(report["symbols"].values()))
        self.assertEqual(report["client"], 48000)
        self.assertEqual(report["ib"], 33*24000 + 7*11000)

    def test_one_instrument_and_extreme_counts(self):
        for sym in ("mix", "BTCUSD", "XAU/USD", "EUR/USD"):
            for n, buys in [(1,0), (2,1), (10000,9999), (501,501)]:
                cfg = inputs(symbol=sym, accounts=n, buys=buys, cluster=1, network=n)
                with self.subTest(symbol=sym, count=n):
                    for row in run(cfg)["rows"]:
                        if row["status"] != "incomplete":
                            self.assertEqual(row["accounts"], n)
                            self.assertEqual(row["balance"] + row["broker"], n*500)
                            self.assertEqual(row["broker"], -row["raw"] - row["adjustment"])
                            self.assertLessEqual(row["calls"] + row["stopouts"], n)
                            self.assertEqual(row["adjustment"] >= 0, True)

    def test_account_not_net_book_floor(self):
        cfg = inputs(symbol="EUR/USD", accounts=10, network=5, buys=5, leverage=500,
                     balance=100, fx="1.8182", spread=0, slip=0, capital=500, limit=500, cash=500)
        r = run(cfg)["rows"][-1]
        self.assertEqual(r["raw"], 0)
        self.assertEqual(r["adjustment"], 500)
        self.assertEqual(r["broker"], -500)
        self.assertEqual(r["capital"], 0)
        self.assertEqual(r["liquidity"], -250)
        self.assertEqual(r["stopouts"], 5)
        self.assertEqual(r["status"], "alert")
        self.assertIn("capital agotado", r["reason"])
        self.assertIn("límite", r["reason"])
        self.assertIn("efectivo", r["reason"])

    def test_spread_and_slip_sides(self):
        self.assertEqual(quote("XAU/USD", 0, D(100), D(25), "BUY"), (2388,2382))
        self.assertEqual(quote("XAU/USD", 0, D(100), D(25), "SELL"), (2412,2418))

    def test_strict_margin_boundary(self):
        cfg = inputs(symbol="EUR/USD", balance=110, leverage=100, buys=100)
        for shock, call, stop in [(0,0,0), (D("-.5"),100,0), (D("-.51"),0,100)]:
            r = evaluate(Case("FX", (shock,0,0)), cfg)
            self.assertEqual((r["calls"],r["stopouts"]),(call,stop))

    def test_validation(self):
        for change in (dict(accounts=0),dict(accounts=10001),dict(buys=101),
                       dict(spread=-1),dict(lots="NaN"),dict(gold="-100"),
                       dict(symbol="REAL"),dict(stop=95,call=80),
                       dict(limit=999999),dict(cluster=70),dict(network=105)):
            self.assertFalse(ScenarioForm(dict(DEFAULTS,**change)).is_valid())
        with self.assertRaises(ValueError):
            run(inputs(lots=10, balance=1))

    def test_failed_conversion(self):
        with patch("simulator.financial_stress.pnl_engine.calculate_position_pnl") as m:
            m.return_value.converted = False
            with self.assertRaises(ValueError):
                run(inputs())


@override_settings(TOTP_STAFF_REQUIRED=False)
class Admin(TestCase):
    def setUp(self):
        self.operator = make_user(is_superuser=True, is_staff=True)
        self.client.force_login(self.operator)
        self.url = reverse("admin:simulator_stress_demo")

    def test_access_and_no_account_queries(self):
        with CaptureQueriesContext(connection) as ctx:
            page = self.client.get(self.url)
            posted = self.client.post(self.url, dict(DEFAULTS,action="run"))
        for r in [page,posted]:
            self.assertContains(r, "Crisis conjunta")
            self.assertContains(r, 'name="csrfmiddlewaretoken"')
            self.assertContains(r, "Cartera ficticia")
        for q in ctx:
            for table in ("tradingaccount", "position", "wallet", "trade", "brokerledger","ledgerentry", "riskrule"):
                self.assertNotIn('"simulator_'+table+'"', q["sql"].lower())
        self.assertFalse(AuditLog.objects.filter(event_type=RUN).exists())
        self.assertContains(self.client.get(reverse("admin:simulator_riskrule_changelist")), self.url)

    def test_permissions(self):
        self.assertEqual(Client().get(self.url).status_code,302)
        self.assertEqual(self.client.put(self.url).status_code,405)
        viewer=make_user(is_staff=True)
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(self.url).status_code,403)
        for code in ["view_riskrule","view_brokersnapshot"]:
            viewer.user_permissions.add(Permission.objects.get(content_type__app_label="simulator", codename=code))
        self.assertEqual(self.client.get(self.url).status_code,200)
        self.assertEqual(self.client.post(self.url,dict(DEFAULTS,action="save")).status_code,403)

    def test_invalid_form_and_csrf(self):
        client=Client(enforce_csrf_checks=True)
        client.force_login(self.operator)
        self.assertEqual(client.post(self.url,dict(DEFAULTS,action="save")).status_code,403)
        response = self.client.post(self.url,dict(DEFAULTS,action="save",lots=8,balance=1))
        self.assertContains(response,"margen inicial")
        self.assertFalse(AuditLog.objects.filter(event_type=RUN).exists())
        self.assertEqual(self.client.get(self.url+"?report=no").status_code,404)
        other=AuditLog.objects.create(event_type="other",action="unrelated")
        self.assertEqual(self.client.get(self.url+f"?report={other.pk}").status_code,404)

    def test_immutable_report_and_dual_review(self):
        result=self.client.post(self.url,dict(DEFAULTS,action="save",scope="real",account=1234))
        entry=AuditLog.objects.get(event_type=RUN)
        self.assertIsNone(entry.account_id)
        self.assertEqual(entry.detail["scope"],"DEMO")
        self.assertNotIn("account",entry.detail["inputs"])
        self.assertRedirects(result,self.url+f"?report={entry.pk}")
        action=dict(action="approve",report=entry.pk,note="Control ficticio")
        self.assertEqual(self.client.post(self.url,action).status_code,403)
        checker=make_user(is_superuser=True,is_staff=True)
        self.client.force_login(checker)
        self.assertEqual(self.client.post(self.url,action).status_code,302)
        self.assertEqual(self.client.post(self.url,action).status_code,403)
        self.assertEqual(AuditLog.objects.filter(event_type=REVIEW).count(),1)
        with patch("simulator.stress_admin.run",side_effect=AssertionError):
            self.assertContains(self.client.get(result.url),"Informe validado")
            data=self.client.get(result.url+"&download=json").json()
        self.assertEqual(data["result"],entry.detail["result"])
        self.assertEqual(data["review"]["reviewer"],checker.pk)
