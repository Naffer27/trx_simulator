# simulator/tests/test_ops_book_flow_and_analysis.py
"""
Ops — "Flujo Libro A / Libro B" panel, "Libro" column, and the extended
"Análisis de cuenta" (duration, hour of day, funds vs balance). All read-only.
"""
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from simulator.models import InternalTransfer, RoutingDecision, Trade, TradingAccount
from simulator.ops_account_view import _fmt_duration
from simulator.tests.factories import make_account, make_trade, make_user, make_wallet

OPS_URL = reverse("simulator:ops_panel")


def _detail(pk):
    return reverse("simulator:ops_account_detail", args=[pk])


def _closed_at(account, pl, opened, closed):
    t = make_trade(account, exit_price=Decimal("1.2"), profit_loss=Decimal(str(pl)))
    Trade.objects.filter(pk=t.pk).update(opened_at=opened, closed_at=closed)
    return t


class BookFlowPanelTests(TestCase):
    def setUp(self):
        self.staff = make_user(is_staff=True)
        self.client.force_login(self.staff)
        self.owner = make_user()
        self.demo = make_account(self.owner, account_type="DEMO", tier=None,
                                 balance=Decimal("100000"))

    def _get(self):
        r = self.client.get(OPS_URL, {"account_scope": "demo"})
        self.assertEqual(r.status_code, 200)
        return r

    def test_empty_state_says_no_data_and_defaults_to_book_b(self):
        r = self._get()
        self.assertFalse(r.context["book_flow"]["has_data"])
        self.assertContains(r, "Flujo Libro A / Libro B")
        self.assertContains(r, "Shadow Mode apagado")
        row = r.context["scoped_accounts"][0]
        self.assertEqual(row["book"], "Libro B (por defecto)")

    def test_counts_by_book_and_accounts_on_both_sides(self):
        other = make_account(self.owner, account_type="DEMO", tier=None,
                             balance=Decimal("1000"))
        RoutingDecision.objects.create(book="INTERNAL", reason_code="X", account=self.demo)
        RoutingDecision.objects.create(book="INTERNAL", reason_code="X", account=other)
        RoutingDecision.objects.create(book="HEDGE", reason_code="Y", account=other)
        f = self._get().context["book_flow"]
        self.assertTrue(f["has_data"])
        self.assertEqual(f["decisions_b"], 2)
        self.assertEqual(f["decisions_a"], 0)
        self.assertEqual(f["unconfirmed"], 1)
        self.assertEqual(f["accounts_b"], 2)
        self.assertEqual(f["accounts_a"], 0)
        self.assertEqual(f["accounts_unconfirmed"], 1)
        self.assertEqual(f["accounts_both"], 0)

    def test_column_shows_latest_book_per_account(self):
        RoutingDecision.objects.create(book="INTERNAL", reason_code="X", account=self.demo)
        RoutingDecision.objects.create(book="HEDGE", reason_code="Y", account=self.demo)
        row = {r["pk"]: r for r in self._get().context["scoped_accounts"]}[self.demo.pk]
        self.assertEqual(row["book"], "Ruta sin confirmar")

    def test_panel_is_read_only(self):
        RoutingDecision.objects.create(book="INTERNAL", reason_code="X", account=self.demo)
        before = (RoutingDecision.objects.count(), TradingAccount.objects.get(pk=self.demo.pk).balance)
        self._get()
        after = (RoutingDecision.objects.count(), TradingAccount.objects.get(pk=self.demo.pk).balance)
        self.assertEqual(before, after)


class ExtendedAnalysisTests(TestCase):
    def setUp(self):
        self.staff = make_user(is_staff=True)
        self.client.force_login(self.staff)
        self.owner = make_user()
        self.acc = make_account(self.owner, account_type="STANDARD", tier=None,
                                balance=Decimal("1100"))

    def test_duration_format(self):
        self.assertEqual(_fmt_duration(None), "—")
        self.assertEqual(_fmt_duration(45), "45 s")
        self.assertEqual(_fmt_duration(300), "5 min")
        self.assertEqual(_fmt_duration(7500), "2 h 05 min")

    def test_durations_hours_and_win_loss_split(self):
        base = timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)
        _closed_at(self.acc, "10", base, base + timedelta(minutes=10))   # win 10 min
        _closed_at(self.acc, "-5", base, base + timedelta(minutes=30))   # loss 30 min
        a = self.client.get(_detail(self.acc.pk)).context["a"]
        self.assertEqual(a["duration_avg_win"], "10 min")
        self.assertEqual(a["duration_avg_loss"], "30 min")
        self.assertEqual(a["duration_avg"], "20 min")
        by_hour = {r["label"]: r for r in a["by_hour"]}
        self.assertEqual(sum(r["n"] for r in a["by_hour"]), 2)
        self.assertTrue(all(r["n"] >= 1 for r in by_hour.values()))

    def test_no_transfers_shows_empty_funds_note(self):
        r = self.client.get(_detail(self.acc.pk))
        self.assertFalse(r.context["funds"]["has_transfers"])
        self.assertContains(r, "Sin transferencias wallet")

    def test_funds_vs_balance_from_completed_transfers(self):
        wallet = make_wallet(self.owner)
        mk = lambda d, amt, st: InternalTransfer.objects.create(
            wallet=wallet, trading_account=self.acc, direction=d, amount=Decimal(amt), status=st)
        mk(InternalTransfer.DIR_TO_ACCOUNT, "1000", InternalTransfer.ST_COMPLETED)
        mk(InternalTransfer.DIR_TO_WALLET, "100", InternalTransfer.ST_COMPLETED)
        mk(InternalTransfer.DIR_TO_ACCOUNT, "999", InternalTransfer.ST_FAILED)  # ignored
        r = self.client.get(_detail(self.acc.pk))
        f = r.context["funds"]
        self.assertEqual(f["net_funded"], Decimal("900"))
        self.assertEqual(f["result_vs_funded"], Decimal("200"))
        self.assertEqual(len(r.context["funds_bars"]), 2)
        self.assertContains(r, "Balance contra aportes")

    def test_detail_page_does_not_write(self):
        before = TradingAccount.objects.get(pk=self.acc.pk).balance
        self.client.get(_detail(self.acc.pk))
        self.assertEqual(TradingAccount.objects.get(pk=self.acc.pk).balance, before)
