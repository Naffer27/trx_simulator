"""Money LP rehearsals use fictional data only, without external adapters."""
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib import admin
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from market_data.expansion_catalog import conversion_dependency
from market_data.symbol_specs import get_spec
from simulator import demo_instruments, fx_conversion, liquidity_engine as lp
from simulator.consumers import TradingConsumer
from simulator.crm_metrics import build_metrics
from simulator.demo_terms import DEMO_SYMBOLS
from simulator.models import (LiquidityDecision, LiquidityInstrumentRule, LiquidityLedger,
                              LiquidityProvider, RoutingDecision, Trade)
from simulator.ops_book_flow import build_book_flow
from simulator.pnl_engine import calculate_margin_notional_account_currency
from simulator.tests.factories import make_account, make_position, make_trade, make_user
from .staff_session import staff_session
from simulator.tests.test_demo_instruments import rule

RATES = {"USD/JPY": "155", "USD/CAD": "1.30", "USD/CHF": "0.90",
         "GBP/USD": "1.25", "NZD/USD": "0.60", "AUD/USD": "0.65"}


def fake_fx(symbol):
    pair = conversion_dependency(symbol)
    return pair, D(RATES[pair])


def venue(name="Simulado", **opts):
    return LiquidityProvider.objects.create(**dict({
        "name": name, "enabled": True, "symbols_covered": sorted(DEMO_SYMBOLS),
        "max_capacity_usd": D("50000000"), "simulated_spread_markup_pips": D(2),
    }, **opts))


def route(account, book="INTERNAL"):
    return RoutingDecision.objects.create(account=account, book=book, reason_code="TEST")


def decision(r):
    return LiquidityDecision.objects.create(routing_decision=r, symbol="EUR/USD", engine_version=2,
                                            simulated_cost=D("2.25"), exposure_usd=D(11000))


class PricingTests(TestCase):
    @patch.object(fx_conversion, "conversion_rate", side_effect=fake_fx)
    def test_all_instruments_in_usd_with_one_rate_per_cross(self, rate):
        p = venue()
        self.assertEqual(len(DEMO_SYMBOLS), 38)
        for symbol in sorted(DEMO_SYMBOLS):
            with self.subTest(symbol=symbol):
                spec = get_spec(symbol)
                price = D(RATES.get(symbol, "150" if spec.quote_currency == "JPY" else "1.20"))
                ref = calculate_margin_notional_account_currency(symbol, price, 1)
                self.assertTrue(ref.converted)
                rate.reset_mock()
                q = lp.valuation(symbol, 1, price)
                result = lp.price_providers([p], {}, q, "SELL", "TEST")
                self.assertEqual(result["exposure_usd"], ref.notional_account)
                self.assertEqual(rate.call_count, int(bool(conversion_dependency(symbol))))
                self.assertAlmostEqual(result["simulated_cost"], D(2) * D(str(spec.pip_size)) *
                                       D(str(spec.contract_size)) * ref.notional_account / ref.notional_quote, places=14)

    def test_yen_cap_and_gold_alias(self):
        p = venue(symbols_covered=["XAUUSD", "USDJPY"], max_capacity_usd=100000)
        q = lp.valuation("usdjpy", 1, 155)
        self.assertEqual(q.notional_usd, 100000)
        self.assertEqual(lp.price_providers([p], {}, q, "BUY", "TEST")["simulated_cost"], D(2000)/155)
        self.assertEqual(lp.select_simulated_provider([p], "XAU/USD", 99999), p)
        self.assertIsNone(lp.select_simulated_provider([p], "USDJPY", 100001))
        p.symbols_covered = "XAUUSD"
        self.assertIsNone(lp.select_simulated_provider([p], "XAUUSD", 99))

    @patch.object(fx_conversion, "conversion_rate", side_effect=fx_conversion.ConversionUnavailable)
    def test_missing_cross_never_falls_back_to_one(self, rate):
        with self.assertRaises(fx_conversion.ConversionUnavailable):
            lp.valuation("EUR/JPY", 1, 155)
        for value in (0, -1, "NaN", "Infinity"):
            with self.assertRaises(ValueError):
                lp.valuation("USD/JPY", 1, value)

    def test_limits_disabled_rules_and_all_in_cost(self):
        a, b = venue("A"), venue("B", simulated_spread_markup_pips=D("1.5"))
        r = LiquidityInstrumentRule.objects.create(provider=a, symbol="EUR/USD", enabled=True,
            spread_pips=1, commission_usd=6, max_lots=2, min_lots=D("0.5"), step_lots=D("0.5"), capacity_usd=120000)
        q = lp.valuation("EUR/USD", 1, "1.1")
        def winner(providers, quote=q):
            return lp.select_simulated_provider(providers, quote.symbol, quote.notional_usd,
                                                quote=quote, rules={a.pk: r})
        self.assertEqual(winner([a,b]), b)
        r.commission_usd = 2
        r.slippage_pips = D("0.1")
        self.assertEqual(winner([a,b]), a)
        self.assertEqual(lp.price_providers([a,b], {a.pk:r}, q, "SELL", "TEST")["simulated_cost"], 13)
        for lots in ("0.1", "0.7", "1.5", "2.5"):
            self.assertIsNone(winner([a], lp.valuation("EUR/USD", lots, "1.1")))
        r.enabled = False
        self.assertIsNone(winner([a]))

    def test_demo_custom_contract_and_frozen_position(self):
        user = make_user(is_superuser=True, is_staff=True)
        demo = make_account(user, account_type="DEMO")
        demo_instruments.publish(user, demo.pk, "ETHUSD", rule(), "Prueba", 0)
        r = route(demo)
        venue()
        before = demo.balance
        def observe(pk):
            return TradingConsumer._db_record_liquidity_decision.__wrapped__(
                None, routing_decision_uuid=r.decision_id, account_id=demo.pk, position_id=pk,
                symbol="ETHUSD", side="buy", qty="0.1", price="1800")
        self.assertEqual(observe(None).exposure_usd, 90)
        pos = make_position(demo, symbol="ETHUSD")
        pos.execution_terms = demo_instruments.DemoTerms("ETHUSD", "0.25", 10).snapshot()
        pos.save(update_fields=["execution_terms"])
        self.assertEqual(observe(pos.pk).exposure_usd, 45)
        self.assertIsNone(observe(make_position(make_account(), symbol="ETHUSD").pk))
        demo.refresh_from_db()
        self.assertEqual(demo.balance, before)
        self.assertFalse(Trade.objects.exists())


class RehearsalTests(TestCase):
    def setUp(self):
        self.staff = make_user(is_superuser=True, is_staff=True)
        staff_session(self.client, self.staff)
        self.url = reverse("admin:simulator_liquidity_preview")
        self.p = venue()

    def test_admin_normalizes_and_rejects_invalid_values(self):
        form = admin.site.get_model_admin(LiquidityProvider).get_form(None)
        data = dict(name="Ejemplo", symbols_covered='["XAUUSD","xau/usd"]',
                    enabled=True, max_capacity_usd="100000", simulated_spread_markup_pips="1")
        valid = form(data)
        self.assertTrue(valid.is_valid(), valid.errors)
        self.assertEqual(valid.cleaned_data["symbols_covered"], ["XAU/USD"])
        for invalid in ('["XXX"]', '[1]', '[]', '{"EURUSD":1}', '["X/AUUSD"]'):
            self.assertFalse(form(dict(data, symbols_covered=invalid)).is_valid())
        self.assertFalse(form(dict(data, simulated_spread_markup_pips="-1")).is_valid())

    def test_provider_edit_and_access(self):
        change = reverse("admin:simulator_liquidityprovider_change", args=[self.p.pk])
        self.assertContains(self.client.get(change), "Condiciones por instrumento")
        self.assertContains(self.client.get(reverse("admin:simulator_liquidityprovider_changelist")), self.url)
        staff_session(self.client, make_user(is_staff=True))
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_four_scenarios_without_writes(self):
        with CaptureQueriesContext(connection) as queries:
            for scenario, executed in [("full", 1), ("reject", 0), ("offline", 0), ("partial", D("0.4"))]:
                params = dict(symbol="EUR/USD", qty="1", price="1.1", side="SELL", scenario=scenario)
                if scenario == "partial":
                    params["filled"] = "0.4"
                response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 200)
                result = response.context["result"]
                self.assertEqual(result["remaining"], 1 - executed)
                self.assertEqual(result["cost"], executed * 20)
                self.assertEqual(result["uncovered"], (1-executed)*110000)
        self.assertFalse(any(q["sql"].lstrip().upper().startswith(("INSERT ", "DELETE ", "UPDATE "))
                             for q in queries))
        self.assertFalse(LiquidityDecision.objects.exists())
        self.assertEqual(self.client.post(self.url).status_code, 405)

    @patch.object(fx_conversion, "conversion_rate", side_effect=AssertionError("No feed"))
    def test_cross_rate_is_explicit_and_offline(self, rate):
        params = dict(symbol="EUR/JPY", qty=1, price=155, side="BUY", scenario="full")
        self.assertContains(self.client.get(self.url, params), "USD/JPY")
        params["rate"] = 155
        self.assertEqual(self.client.get(self.url, params).context["result"]["exposure"], 100000)
        params.update(scenario="partial", filled=1)
        self.assertIsNone(self.client.get(self.url, params).context["result"])
        rate.assert_not_called()


class ReportingTests(TestCase):
    def setUp(self):
        self.staff = make_user(is_superuser=True, is_staff=True)
        staff_session(self.client, self.staff)
        owner = make_user()
        self.a = make_account(owner, account_type="DEMO", tier=None)
        self.b = make_account(owner, account_type="ECN", tier=None)
        self.r = route(self.a)
        self.d = decision(self.r)
        route(self.b)
        route(make_account())
        route(None)

    def test_isolation_across_scopes_and_300_row_limit(self):
        for scope, n, hedges in [("demo",1,1), ("real",1,0), ("prop",1,0), ("unassigned",1,0), ("other",0,0)]:
            resp = self.client.get(reverse("simulator:ops_panel"), {"account_scope": scope})
            flow = resp.context["book_flow"]
            self.assertEqual((flow["decisions_b"],flow["liquidity"]["evaluations"],flow["hedges_simulated"]), (n,hedges,0))
        self.assertEqual(build_book_flow([])["total"], 0)
        self.assertEqual(build_book_flow([self.a.pk], visible_ids=[])["total"], 1)
        self.assertEqual(build_book_flow([self.a.pk], visible_ids=[])["current_by_account"], {})

    def test_metrics_scope_and_legacy(self):
        LiquidityDecision.objects.create(routing_decision=self.r, symbol="EUR/USD", simulated_cost=111)
        data = build_metrics(period="all", account_scope="demo")["liquidity"]
        self.assertEqual((data["cost"], data["legacy"], data["evaluations"]), (D("2.25"), 1, 2))
        self.assertEqual(build_metrics(period="all", account_scope="real")["liquidity"]["hedges"], 0)

    def test_reconciliation_detects_missing_duplicate_and_mismatch(self):
        trade = make_trade(self.a, profit_loss=D(3), exit_price=D("1.05"))
        Trade.objects.filter(pk=trade.pk).update(closed_at=timezone.now(), routing_decision=self.r)
        def report():
            return build_book_flow([self.a.pk])["liquidity"]
        self.assertEqual(report()["missing"], 1)
        def add(pnl):
            LiquidityLedger.objects.create(source_trade=trade, liquidity_decision=self.d,
                                            symbol=trade.symbol, simulated_pnl=pnl)
        add(-3)
        self.assertFalse(report()["alert"])
        add(3)
        self.assertTrue(report()["alert"])
        self.assertEqual((report()["duplicates"], report()["errors"]), (1,1))


class ProviderSetupTests(TestCase):
    def setUp(self):
        self.user = make_user(is_staff=True, is_superuser=True)
        staff_session(self.client, self.user)
        self.add_url = reverse("admin:simulator_liquidityprovider_add")
        self.data = {
            "name": "Ficticio", "max_capacity_usd": "500000", "symbols_covered": '["XAUUSD"]',
            "simulated_spread_markup_pips": "1", "enabled": "on", "_save": "1",
            "instrument_rules-TOTAL_FORMS": "1", "instrument_rules-INITIAL_FORMS": "0",
            "instrument_rules-0-symbol": "XAU/USD", "instrument_rules-0-enabled": "on",
            "instrument_rules-0-spread_pips": "1", "instrument_rules-0-slippage_pips": "0",
            "instrument_rules-0-commission_usd": "2", "instrument_rules-0-capacity_usd": "250000",
            "instrument_rules-0-min_lots": "0.01", "instrument_rules-0-max_lots": "10",
            "instrument_rules-0-step_lots": "0.01",
        }

    def test_new_provider_and_rehearsal_without_orders(self):
        self.assertEqual(self.client.post(self.add_url, self.data).status_code, 302)
        self.assertEqual(LiquidityProvider.objects.get().symbols_covered, ["XAU/USD"])
        self.assertEqual(LiquidityInstrumentRule.objects.get().commission_usd, 2)
        response = self.client.get(reverse("admin:simulator_liquidity_preview"),
            dict(scenario="full", qty="0.1", symbol="XAU/USD", price=2300, side="BUY"))
        self.assertEqual(response.context["result"]["provider"], "Ficticio")
        self.assertFalse(Trade.objects.exists())
        self.assertFalse(LiquidityLedger.objects.exists())

    def test_invalid_rule_prevents_provider_save(self):
        for key, value in [("symbol", "ETHUSD"), ("capacity_usd", 555555), ("step_lots", 0)]:
            response = self.client.post(self.add_url, {**self.data, "instrument_rules-0-"+key: value})
            self.assertEqual(response.status_code, 200)
            self.assertFalse(LiquidityProvider.objects.exists())

    def test_without_any_saved_configuration(self):
        url = reverse("admin:simulator_liquidity_preview")
        opts = dict(scenario="full", qty=1, symbol="USD/JPY", price=155, side="SELL")
        self.assertContains(self.client.get(url, opts), "Sin proveedor elegible")
        response = self.client.get(url, dict(opts, fictional="on"))
        self.assertEqual(response.context["result"]["cost"], D(2000) / 155)
        self.assertFalse(LiquidityProvider.objects.exists())

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_admin_2fa(self):
        staff_session(self.client, self.user, verified=False)
        resp = self.client.get(reverse("admin:simulator_liquidity_preview"))
        self.assertRedirects(resp, reverse("simulator:totp_verify"), fetch_redirect_response=False)
        self.assertNotIn("result", resp.context or {})
