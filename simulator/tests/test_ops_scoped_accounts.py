# simulator/tests/test_ops_scoped_accounts.py
"""
Ops Panel — "Cuentas del alcance" list (read-only).

Covers:
  1. DEMO accounts with NO open positions are listed under the DEMO scope.
  2. Open-position and trade counts are reported per account.
  3. Scope filter is respected (DEMO accounts are not listed under real, and
     real accounts are not listed under DEMO).
  4. The list is rendered in the page.
  5. The view does not write anything (account balances unchanged).
"""
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from simulator.models import TradingAccount
from simulator.tests.factories import make_account, make_position, make_user

OPS_URL = reverse("simulator:ops_panel")


class OpsScopedAccountsTests(TestCase):
    def setUp(self):
        self.staff = make_user(is_staff=True)
        self.client.force_login(self.staff)
        self.client_user = make_user()
        self.demo_empty = make_account(
            self.client_user, account_type="DEMO", tier=None, balance=Decimal("100000"))
        self.demo_open = make_account(
            self.client_user, account_type="DEMO", tier=None, balance=Decimal("150000"))
        make_position(self.demo_open)
        self.real = make_account(
            self.client_user, account_type="STANDARD", tier=None, balance=Decimal("20"))

    def _rows(self, scope):
        response = self.client.get(OPS_URL, {"account_scope": scope})
        self.assertEqual(response.status_code, 200)
        return response, {r["pk"]: r for r in response.context["scoped_accounts"]}

    def test_demo_accounts_without_positions_are_listed(self):
        _, rows = self._rows("demo")
        self.assertIn(self.demo_empty.pk, rows)
        self.assertIn(self.demo_open.pk, rows)
        self.assertNotIn(self.real.pk, rows)

    def test_open_positions_are_counted(self):
        _, rows = self._rows("demo")
        self.assertEqual(rows[self.demo_empty.pk]["open_positions"], 0)
        self.assertEqual(rows[self.demo_open.pk]["open_positions"], 1)
        self.assertEqual(rows[self.demo_empty.pk]["trades_count"], 0)

    def test_real_scope_does_not_list_demo(self):
        _, rows = self._rows("real")
        self.assertIn(self.real.pk, rows)
        self.assertNotIn(self.demo_empty.pk, rows)

    def test_total_matches_scope(self):
        response, _ = self._rows("demo")
        self.assertEqual(response.context["scoped_accounts_total"], 2)

    def test_list_is_rendered_in_page(self):
        response, _ = self._rows("demo")
        self.assertContains(response, "Cuentas del alcance")
        self.assertContains(response, f"#{self.demo_empty.pk}")

    def test_view_does_not_modify_balances(self):
        before = dict(TradingAccount.objects.values_list("pk", "balance"))
        self._rows("demo")
        after = dict(TradingAccount.objects.values_list("pk", "balance"))
        self.assertEqual(before, after)
