# simulator/tests/test_ops_account_detail.py
"""
Ops — "Análisis de cuenta" page (read-only).

  1. Anonymous and non-staff users cannot open it.
  2. Staff can open a DEMO account with no trades (empty state, no crash).
  3. Statistics are computed correctly from closed trades.
  4. Open positions are listed.
  5. Unknown account -> 404.
  6. The page does not modify balances or trades.
  7. The Ops "Cuentas del alcance" table links to the page.
"""
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from simulator.models import Trade, TradingAccount
from simulator.tests.factories import make_account, make_position, make_trade, make_user


def _url(pk):
    return reverse("simulator:ops_account_detail", args=[pk])


def _closed(account, pl, symbol="EUR/USD", side="BUY"):
    t = make_trade(account, symbol=symbol, trade_type=side,
                   exit_price=Decimal("1.2"), profit_loss=Decimal(str(pl)))
    Trade.objects.filter(pk=t.pk).update(closed_at=timezone.now())
    return t


class OpsAccountDetailTests(TestCase):
    def setUp(self):
        self.staff = make_user(is_staff=True)
        self.owner = make_user()
        self.demo = make_account(self.owner, account_type="DEMO", tier=None,
                                 balance=Decimal("100000"))

    def test_anonymous_is_redirected(self):
        r = self.client.get(_url(self.demo.pk))
        self.assertEqual(r.status_code, 302)

    def test_non_staff_is_redirected(self):
        self.client.force_login(self.owner)
        r = self.client.get(_url(self.demo.pk))
        self.assertEqual(r.status_code, 302)

    def test_empty_demo_account_renders(self):
        self.client.force_login(self.staff)
        r = self.client.get(_url(self.demo.pk))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "aún no tiene operaciones cerradas")
        self.assertEqual(r.context["a"]["closed_count"], 0)

    def test_statistics_from_closed_trades(self):
        _closed(self.demo, "100.00", symbol="XAUUSD", side="SELL")
        _closed(self.demo, "50.00", symbol="XAUUSD", side="SELL")
        _closed(self.demo, "-30.00", symbol="US30", side="BUY")
        self.client.force_login(self.staff)
        a = self.client.get(_url(self.demo.pk)).context["a"]
        self.assertEqual(a["closed_count"], 3)
        self.assertEqual(a["wins"], 2)
        self.assertEqual(a["losses"], 1)
        self.assertEqual(a["total_profit"], Decimal("120.00"))
        self.assertEqual(a["best"], Decimal("100.00"))
        self.assertEqual(a["worst"], Decimal("-30.00"))
        by_symbol = {r["label"]: r for r in a["by_symbol"]}
        self.assertEqual(by_symbol["XAUUSD"]["n"], 2)
        self.assertEqual(by_symbol["XAUUSD"]["profit"], Decimal("150.00"))

    def test_open_positions_are_listed(self):
        make_position(self.demo, symbol="XRPUSD", side="SELL")
        self.client.force_login(self.staff)
        r = self.client.get(_url(self.demo.pk))
        self.assertEqual(len(r.context["open_positions"]), 1)
        self.assertContains(r, "XRPUSD")

    def test_unknown_account_is_404(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(_url(999999)).status_code, 404)

    def test_page_does_not_modify_data(self):
        _closed(self.demo, "10.00")
        before_acc = dict(TradingAccount.objects.values_list("pk", "balance"))
        before_trades = list(Trade.objects.values_list("pk", "profit_loss"))
        self.client.force_login(self.staff)
        self.client.get(_url(self.demo.pk))
        self.assertEqual(before_acc, dict(TradingAccount.objects.values_list("pk", "balance")))
        self.assertEqual(before_trades, list(Trade.objects.values_list("pk", "profit_loss")))

    def test_ops_table_links_to_account_page(self):
        self.client.force_login(self.staff)
        r = self.client.get(reverse("simulator:ops_panel"), {"account_scope": "demo"})
        self.assertContains(r, _url(self.demo.pk))
