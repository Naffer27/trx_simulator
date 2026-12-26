from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from unittest.mock import patch
from django.contrib.admin.models import LogEntry
from django.test import Client, TestCase, SimpleTestCase
from django.urls import reverse

from simulator.crypto_lab import Ledger, Rule, NETWORK, SCENARIOS, simulate
from simulator.crypto_lab_models import CryptoRule
from simulator.models import WalletTransaction, WithdrawalRequest, LumaQuote, PSPRoute, CountryRule
from .factories import make_user
from .test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified

DAY = date(2026, 12, 1)
RULE = Rule("CO", NETWORK, "allow", "allow", D(100), D(200))


def run_case(scenario="cycle", rule=RULE, **opts):
    return simulate(rule, scenario, D("20"), day=DAY, **opts)


class LabTest(SimpleTestCase):
    def test_default_review(self):
        for field in ("inbound","outbound"):
            for value in ("review","deny"):
                r=run_case(rule=replace(RULE,**{field:value}))
                self.assertTrue(r["reason"])
                self.assertEqual(r["gross"],0)

    def test_no_exit(self):
        for case in ("unknown","exit","slots"):
            r=run_case(case)
            self.assertTrue(r["reason"])
            self.assertEqual((r["deposits"],r["withdrawals"]),(0,0))

    def test_wrong_country_or_network(self):
        for code,rule in (("ES",RULE),("CO",replace(RULE,network="ETH"))):
            self.assertTrue(Ledger(rule,code,True).gate("in",D(20),DAY))

    def test_outbound_independent_of_deposit(self):
        b=Ledger(replace(RULE,inbound="deny"),"CO",True,profit=D(20),reserve=D(20))
        self.assertFalse(b.admit("a","out",D(20),DAY))
        self.assertTrue(b.admit("b","in",D(20),DAY,123))
        self.assertEqual(b.net_out,D("19.70"))

    def test_ordinary_returns_review(self):
        b=Ledger(replace(RULE,outbound="deny"),"CO",True,profit=D(25),reserve=D(25))
        self.assertIn("devolución", b.admit("a","out",D(25),DAY))
        self.assertEqual(b.balance,25)

    def test_limits_and_rollovers(self):
        b=Ledger(replace(RULE,daily=D(20),monthly=D(40)),"CO",True)
        self.assertFalse(b.admit("a","in",D(20),DAY,1))
        self.assertIn("diario", b.admit("b","in",D(20),DAY,2))
        self.assertFalse(b.admit("b","in",D(20),DAY+timedelta(days=1),2))
        self.assertIn("mensual",b.admit("c","in",D(20),DAY+timedelta(days=2),3))
        self.assertFalse(b.admit("c","in",D(20),date(2027,1,1),3))
        self.assertEqual(b.usage["in","2026-12"],40)

    def test_daily_and_monthly_inputs(self):
        self.assertEqual(run_case("volume",count=10)["withdrawals"],5)
        self.assertIn("mensual",run_case(used_month=D(181))["reason"])
        self.assertIn("diario",run_case(used_today=D(81),used_month=D(90))["reason"])

    def test_fraction_and_fee(self):
        r=run_case(suffix=9000)
        self.assertEqual((r["gross"],r["credits"],r["fraction"]),(D("20.009000"),20,D(".009")))
        self.assertEqual((r["fee"],r["net"],r["balance"],r["treasury"]),(D(".30"),D("19.70"),0,0))

    def test_reserve_not_implied_by_profit(self):
        r=simulate(RULE,"short",D(25),available=D(25),backing=D(20),day=DAY)
        self.assertEqual((r["withdrawals"],r["balance"],r["gap"],r["pending"]),(0,25,5,5))
        self.assertEqual(run_case("short",available=D(25),backing=D(20))["pending"],5)

    def test_retry_and_partial(self):
        self.assertEqual(run_case("late")["duplicates"],1)
        for case in ("partial","over","route"):
            res=run_case(case)
            self.assertTrue(res["reason"])
            self.assertEqual(res["credits"],0)
            if case!="route":
                self.assertGreater(res["unallocated"],0)

    def test_collision_and_tx_reuse(self):
        b=Ledger(RULE,"CO",True)
        self.assertFalse(b.admit("d1","in",D(20),DAY,1))
        self.assertTrue(b.admit("d2","in",D(20),DAY,1))
        self.assertFalse(b.admit("d2","in",D(20),DAY,2))
        self.assertFalse(b.receive("d1","t1",D("20.000001")))
        self.assertTrue(b.receive("d2","t1",D("20.000002")))
        self.assertTrue(b.receive("d1","t3",D("20.000001")))
        self.assertEqual(b.credits,20)
        self.assertTrue(b.admit("d1","in",D(21),DAY,1))

    def test_capacity(self):
        r=run_case("volume",count=2,suffix=9999)
        self.assertEqual(r["deposits"],1)
        self.assertIn("identificadores",r["reason"])

    def test_thousand_cycles(self):
        r=run_case("volume",count=1000,rule=replace(RULE,daily=D(20000),monthly=D(20000)))
        self.assertEqual((r["deposits"],r["withdrawals"],r["duplicates"],r["delayed"]),(1000,1000,2000,1000))
        self.assertEqual((r["net"],r["fee"],r["balance"],r["treasury"]),(19700,300,0,0))

    def test_bad_amounts(self):
        for value in ("NaN","Infinity","-1","0","1.101"):
            with self.assertRaises(ValueError):
                simulate(RULE,"cycle",D(value),day=DAY)


class LabAdminTests(TestCase):
    def setUp(self):
        self.owner=make_user(is_staff=True,is_superuser=True)
        _make_totp_device(self.owner)
        self.client.force_login(self.owner)
        _set_2fa_verified(self.client)
        self.url=reverse("admin:simulator_cryptorule_changelist")
        self.data=dict(do="simulate",country="CO",origin="CO",network=NETWORK,revision=0,
                       inbound="allow",outbound="allow",daily="100",monthly="200",reason="Ensayo",
                       scenario="cycle",amount="20",count=5,suffix=123,used_today=0,used_month=0,
                       available=25,backing=20)

    def post(self, **kw):
        return self.client.post(self.url, {**self.data,**kw})

    def test_link(self):
        self.assertContains(self.client.get(reverse("admin:simulator_psproute_changelist")),self.url)
        self.assertContains(self.client.get(self.url),"Ningún país está preautorizado")
        self.assertContains(self.client.get(self.url+"?country=CO"),"Colombia")

    def test_ensure_staff_denied(self):
        staff=make_user(is_staff=True)
        _make_totp_device(staff)
        self.client.force_login(staff)
        _set_2fa_verified(self.client)
        self.assertIn(self.client.get(self.url).status_code,(302,403))
        self.assertIn(self.post(do="save").status_code,(302,403))
        self.assertFalse(CryptoRule.objects.exists())

    def test_csrf(self):
        c=Client(enforce_csrf_checks=True)
        c.force_login(self.owner)
        _set_2fa_verified(c)
        self.assertEqual(c.post(self.url,{**self.data,"do":"save"}).status_code,403)
        self.assertFalse(CryptoRule.objects.exists())

    def test_dry_run(self):
        with patch("requests.sessions.Session.request") as send:
            for scenario,label in SCENARIOS:
                r=self.post(scenario=scenario)
                self.assertContains(r,"Resultado del ensayo")
                self.assertTrue(r.context["result"])
            send.assert_not_called()
        for model in (CryptoRule,CountryRule,WalletTransaction,WithdrawalRequest,LumaQuote,PSPRoute):
            self.assertFalse(model.objects.exists())

    def test_revisions(self):
        self.assertEqual(self.post(do="save").status_code,302)
        self.assertContains(self.post(do="save"),"Recarga la ficha")
        self.assertEqual(self.post(do="save",revision=1,inbound="deny").status_code,302)
        first=CryptoRule.objects.get(revision=1)
        r=self.client.get(self.url,{"country":"CO","restore":first.pk})
        self.assertEqual(r.context["form"].initial["inbound"],"allow")
        self.assertEqual(r.context["form"].initial["revision"],2)
        self.assertEqual(CryptoRule.objects.count(),2)
        self.assertEqual(LogEntry.objects.filter(content_type__model="cryptorule").count(),2)
        self.assertEqual(self.client.get(self.url,{"country":"ES","restore":first.pk}).status_code,403)

    def test_bad_input(self):
        for change in (dict(country="XX"),dict(network="ETC"),dict(monthly=80),dict(daily=0),
                       dict(reason=""),dict(origin="ES"),dict(inbound="anything")):
            self.assertEqual(self.post(do="save",**change).status_code,200)
        self.assertFalse(CryptoRule.objects.exists())
        for change in (dict(count=1001),dict(amount="NaN"),dict(used_today=9),dict(suffix=10000)):
            self.assertContains(self.post(**change),"Revisa el formulario")
