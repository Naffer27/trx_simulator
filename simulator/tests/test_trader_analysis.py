# simulator/tests/test_trader_analysis.py
"""Trader "Análisis avanzado" page: own data only, read-only."""
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from simulator.models import Trade, TradingAccount
from simulator.tests.factories import make_account, make_trade, make_user

URL = reverse("simulator:trader_analysis")
D = Decimal


def _closed(account, pl, hours_ago=2, symbol="EUR/USD"):
    t = make_trade(account, symbol=symbol, exit_price=D("1.2"), profit_loss=D(str(pl)))
    Trade.objects.filter(pk=t.pk).update(
        opened_at=timezone.now() - timedelta(hours=hours_ago + 1),
        closed_at=timezone.now() - timedelta(hours=hours_ago))
    return t


class TraderAnalysisTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.acc = make_account(self.user, account_type="STANDARD", tier=None,
                                balance=D("85"))
        TradingAccount.objects.filter(pk=self.acc.pk).update(initial_balance=D("100"))

    def test_anonymous_is_redirected(self):
        self.assertEqual(self.client.get(URL).status_code, 302)

    def test_empty_account_shows_empty_state(self):
        self.client.force_login(self.user)
        r = self.client.get(URL)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Aún no tienes operaciones cerradas")

    def test_shows_own_stats(self):
        _closed(self.acc, "20", hours_ago=5)
        _closed(self.acc, "-35", hours_ago=2, symbol="XAUUSD")
        self.client.force_login(self.user)
        r = self.client.get(URL)
        self.assertEqual(r.status_code, 200)
        a = r.context["a"]
        self.assertEqual(a["closed_count"], 2)
        self.assertEqual(a["drawdown"]["abs"], D("35"))
        self.assertContains(r, "Resultados por período")
        self.assertContains(r, "Mercado / Beneficio")
        self.assertIsNotNone(r.context["charts"]["balance"])

    def test_never_shows_another_users_trades(self):
        other = make_user()
        other_acc = make_account(other, account_type="STANDARD", tier=None,
                                 balance=D("500"))
        _closed(other_acc, "999", symbol="US30")
        _closed(self.acc, "5")
        self.client.force_login(self.user)
        r = self.client.get(URL)
        self.assertEqual(r.context["a"]["closed_count"], 1)
        self.assertEqual(r.context["a"]["total_profit"], D("5"))
        self.assertNotContains(r, "US30")

    def test_user_without_active_account_is_redirected(self):
        loner = make_user()
        self.client.force_login(loner)
        self.assertEqual(self.client.get(URL).status_code, 302)

    def test_does_not_write(self):
        _closed(self.acc, "-15")
        before = (TradingAccount.objects.get(pk=self.acc.pk).balance, Trade.objects.count())
        self.client.force_login(self.user)
        self.client.get(URL)
        after = (TradingAccount.objects.get(pk=self.acc.pk).balance, Trade.objects.count())
        self.assertEqual(before, after)

    def test_menu_links_to_page_and_history_still_exists(self):
        self.client.force_login(self.user)
        r = self.client.get(URL)
        self.assertContains(r, reverse("simulator:trader_analysis"))
        self.assertContains(r, reverse("simulator:history"))
        self.assertEqual(self.client.get(reverse("simulator:history")).status_code, 200)


class TraderAnalysisChartsTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.acc = make_account(self.user, account_type="STANDARD", tier=None,
                                balance=D("85"))
        TradingAccount.objects.filter(pk=self.acc.pk).update(initial_balance=D("100"))
        _closed(self.acc, "20", hours_ago=30, symbol="XAUUSD")
        _closed(self.acc, "-35", hours_ago=5, symbol="US30")
        _closed(self.acc, "4", hours_ago=2, symbol="US30")
        self.client.force_login(self.user)

    def test_all_chart_blocks_are_built_and_rendered(self):
        r = self.client.get(URL)
        ch = r.context["charts"]
        for key in ("balance", "summary", "market_profit", "market_count", "wl_donut",
                    "wl_avg", "side_donut", "side_profit", "dur_donut", "dur_profit",
                    "scatter", "bubbles"):
            self.assertIsNotNone(ch[key], key)
        html = r.content.decode()
        self.assertIn("taArea", html)      # area chart
        self.assertIn("stroke-dasharray", html)  # donut slices
        self.assertIn("<circle", html)       # scatter / bubbles

    def test_chart_data_matches_analysis(self):
        r = self.client.get(URL)
        a = r.context["a"]
        self.assertEqual(len(a["points"]), 3)
        self.assertEqual(sum(b["n"] for b in a["by_duration"]), 3)
        self.assertEqual(sum(c["n"] for c in a["cells"]), 3)
        self.assertEqual(r.context["charts"]["market_count"]["total"], "3")

    def test_english_cookie_translates_labels(self):
        from django.conf import settings
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        r = self.client.get(URL)
        self.assertContains(r, "Market / Profit")
        self.assertContains(r, "Winners")
        self.assertNotContains(r, ">Lunes<")
        self.assertNotContains(r, ">Martes<")

    def test_spanish_default(self):
        r = self.client.get(URL)
        self.assertContains(r, "Mercado / Beneficio")

    def test_period_labels_translated_in_english(self):
        from django.conf import settings
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        r = self.client.get(URL)
        labels = [p["label"] for p in r.context["periods"]]
        self.assertEqual(labels, ["Total", "Day", "Week", "Month", "Quarter", "Year"])


class TraderAnalysisGaugesTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.acc = make_account(self.user, account_type="STANDARD", tier=None, balance=D("85"))
        TradingAccount.objects.filter(pk=self.acc.pk).update(initial_balance=D("100"))
        _closed(self.acc, "10", hours_ago=5)
        _closed(self.acc, "-4", hours_ago=3)
        _closed(self.acc, "-1", hours_ago=2)

    def test_gauges_in_context_and_page(self):
        self.client.force_login(self.user)
        r = self.client.get(URL)
        g = r.context["gauges"]
        self.assertEqual(g["gross_win"], D("10"))
        self.assertEqual(g["gross_loss"], D("5"))
        self.assertEqual(g["pf_value"], D("2"))
        self.assertContains(r, "ta-gauge")
        self.assertContains(r, "Factor de beneficio")

    def test_gauges_english(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        self.client.force_login(self.user)
        self.assertContains(self.client.get(URL), "Profit factor")
