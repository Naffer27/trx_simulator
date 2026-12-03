# simulator/tests/test_account_analytics.py
"""Drawdown máximo y tabla por período (solo lectura)."""
from datetime import timedelta
from decimal import Decimal

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from simulator.account_analytics import max_drawdown, period_table
from simulator.models import Trade, TradingAccount
from simulator.tests.factories import make_account, make_trade, make_user

D = Decimal


class MaxDrawdownTests(SimpleTestCase):
    def test_no_trades(self):
        r = max_drawdown(D("100"), [])
        self.assertEqual(r["abs"], D("0"))
        self.assertEqual(r["pct"], D("0"))

    def test_only_gains_has_no_drawdown(self):
        self.assertEqual(max_drawdown(D("100"), [D("10"), D("20")])["abs"], D("0"))

    def test_peak_to_trough(self):
        # 100 -> 150 -> 75: fall 75 from peak 150 = 50%
        r = max_drawdown(D("100"), [D("50"), D("-75")])
        self.assertEqual(r["abs"], D("75"))
        self.assertEqual(r["pct"], D("50"))

    def test_uses_largest_fall_not_last(self):
        # 100 -> 60 (fall 40) -> 130 -> 120 (fall 10)
        r = max_drawdown(D("100"), [D("-40"), D("70"), D("-10")])
        self.assertEqual(r["abs"], D("40"))
        self.assertEqual(r["pct"], D("40"))

    def test_zero_peak_has_no_percentage(self):
        r = max_drawdown(D("0"), [D("-10")])
        self.assertEqual(r["abs"], D("10"))
        self.assertIsNone(r["pct"])

    def test_none_pnl_treated_as_zero(self):
        self.assertEqual(max_drawdown(D("100"), [None, D("-10")])["abs"], D("10"))


class PeriodTableTests(SimpleTestCase):
    def test_windows_and_counts(self):
        now = timezone.now()
        rows = [
            {"profit_loss": D("-20"), "closed_at": now - timedelta(days=40)},
            {"profit_loss": D("30"), "closed_at": now - timedelta(days=3)},
            {"profit_loss": D("-10"), "closed_at": now - timedelta(hours=2)},
        ]
        t = {r["label"]: r for r in period_table(rows, D("100"), now)}
        self.assertEqual(t["Total"]["n"], 3)
        self.assertEqual(t["Total"]["profit"], D("0"))
        self.assertEqual(t["Día"]["n"], 1)
        self.assertEqual(t["Día"]["profit"], D("-10"))
        self.assertEqual(t["Semana"]["n"], 2)
        self.assertEqual(t["Semana"]["wins"], 1)
        self.assertEqual(t["Semana"]["losses"], 1)
        self.assertEqual(t["Mes"]["n"], 2)
        self.assertEqual(t["Trimestre"]["n"], 3)

    def test_window_starts_from_balance_at_window_start(self):
        now = timezone.now()
        rows = [
            {"profit_loss": D("-50"), "closed_at": now - timedelta(days=10)},
            {"profit_loss": D("-10"), "closed_at": now - timedelta(hours=1)},
        ]
        t = {r["label"]: r for r in period_table(rows, D("100"), now)}
        # day window starts at 50 (100-50); falls to 40 => 10 abs, 20%
        self.assertEqual(t["Día"]["dd_abs"], D("10"))
        self.assertEqual(t["Día"]["dd_pct"], D("20"))
        # total: 100 -> 50 -> 40, peak 100 => 60 abs
        self.assertEqual(t["Total"]["dd_abs"], D("60"))


class OpsDrawdownIntegrationTests(TestCase):
    def setUp(self):
        self.staff = make_user(is_staff=True)
        self.client.force_login(self.staff)
        owner = make_user()
        self.acc = make_account(owner, account_type="STANDARD", tier=None,
                                balance=D("85"))
        TradingAccount.objects.filter(pk=self.acc.pk).update(initial_balance=D("100"))

    def _closed(self, pl, ago_hours):
        t = make_trade(self.acc, exit_price=D("1.2"), profit_loss=D(str(pl)))
        Trade.objects.filter(pk=t.pk).update(
            opened_at=timezone.now() - timedelta(hours=ago_hours + 1),
            closed_at=timezone.now() - timedelta(hours=ago_hours))
        return t

    def test_page_shows_drawdown_and_periods(self):
        self._closed("20", 5)
        self._closed("-35", 2)
        r = self.client.get(reverse("simulator:ops_account_detail", args=[self.acc.pk]))
        self.assertEqual(r.status_code, 200)
        a = r.context["a"]
        # 100 -> 120 -> 85: fall 35 from peak 120
        self.assertEqual(a["drawdown"]["abs"], D("35"))
        self.assertEqual(len(a["periods"]), 6)
        self.assertContains(r, "Drawdown y resultados por período")

    def test_start_balance_falls_back_when_initial_unset(self):
        TradingAccount.objects.filter(pk=self.acc.pk).update(initial_balance=None)
        self._closed("-15", 1)
        a = self.client.get(reverse("simulator:ops_account_detail", args=[self.acc.pk])).context["a"]
        self.assertEqual(a["start_balance"], D("100"))   # 85 - (-15)

    def test_does_not_write(self):
        self._closed("-15", 1)
        before = TradingAccount.objects.get(pk=self.acc.pk).balance
        self.client.get(reverse("simulator:ops_account_detail", args=[self.acc.pk]))
        self.assertEqual(TradingAccount.objects.get(pk=self.acc.pk).balance, before)
