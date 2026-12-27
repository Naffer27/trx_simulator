from datetime import datetime, timedelta, timezone as tz
from decimal import Decimal as D
from unittest.mock import patch

from django.db import DatabaseError, connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from simulator import owner_finance as finance
from simulator.models import (BrokerLedger as L, IBCommissionObligation as IB, LedgerEntry,
                              LotExecutionEvent, OwnerRoot, Trade)
from simulator.tests.factories import make_account, make_broker_ledger as post, make_user
from simulator.tests.test_broker_economics_03_summary import _make_lot_event
from simulator.tests.test_owner_finance import closed, signed
from simulator.tests.test_provider_cost_normalization import _make_credited_ib_obligation


@override_settings(TOTP_STAFF_REQUIRED=False)
class FinanceViews(TestCase):
    def setUp(self):
        self.url = reverse("simulator:owner_finance")
        self.owner = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner, established_by="test")
        signed(self.client, self.owner)
        self.demo = make_account(account_type="DEMO")
        self.real = make_account(account_type="ECN", user=self.demo.user)

    def view(self, scope="demo", **params):
        return self.client.get(self.url, {"account_scope": scope, **params})

    def test_default_still_real_and_no_shared_selection(self):
        closed(self.demo, "800.00")
        closed(self.real, "-30.00")
        self.assertEqual(self.view().context["raw"], "800.00")
        for response in (self.client.get(self.url), self.view("real")):
            self.assertEqual(response.context["raw"], "-30.00")
            self.assertNotContains(response, "$800.00")
            self.assertEqual(response.context["account_scope"], "real")

    def test_demo_trading_profit_and_loss(self):
        closed(self.demo, "-40.23")
        closed(self.demo, "10.00")
        post(L.REV_COMMISSION, "9.11", self.demo)
        post(L.REV_SPREAD, "1.33", self.demo)
        response = self.view()
        self.assertContains(response, "USD virtuales")
        self.assertContains(response, "Resultado simulado")
        self.assertEqual(response.context["raw"], "-19.79")
        self.assertEqual(response.context["daily"][0]["value"], D("-19.79"))
        self.assertEqual(len(response.context["movements"]), 4)
        self.assertEqual(len(response.context["rows"]), 3)
        self.assertNotContains(response, self.demo.user.username)

    def test_payment_and_unlinked_sources_outside_demo(self):
        paid = _make_credited_ib_obligation(D("51"))
        IB.objects.filter(pk=paid.pk).update(credited_at=timezone.now())
        post(L.REV_COMMISSION, "123.45", self.real)
        post(L.REV_COMMISSION, "80.00")
        post(L.REV_ADJUSTMENT, "123456", self.demo)
        post(L.REV_PAMM_SUCCESS_FEE, "100", self.demo)
        for kind in ("CHALLENGE", "FUNDED"):
            closed(make_account(account_type=kind), "797")
        response = self.view()
        self.assertEqual(response.context["count"], 0)
        self.assertEqual(response.context["review"], 0)
        self.assertEqual(response.context["movements"], [])
        self.assertEqual(response.context["activity"]["closes"], 0)
        self.assertNotContains(response, "Comisiones IB")
        real = self.view("real")
        self.assertEqual(real.context["raw"], "72.45")
        self.assertCountEqual([m["amount"]["label"] for m in real.context["movements"]], ["−$51.00", "$123.45"])

    def test_demo_never_queries_settlements(self):
        now = timezone.now()
        with self.assertNumQueries(2):
            context = finance.report("today", now.date(), now.date(), now, account_scope="demo")
        self.assertEqual(context["undated"], 0)

    def test_invalid_scope_page_and_duplicates_do_not_query(self):
        with patch.object(finance, "report") as run:
            for raw in ("account_scope=", "account_scope=all", "account_scope=DEMO",
                        "account_scope=real&account_scope=demo", "account_scope=demo&page=-1",
                        "page=100000000", "page=2&page=1", "period=today&period=week"):
                self.assertEqual(self.client.get(self.url + "?" + raw).status_code, 400)
            run.assert_not_called()

    def test_cross_linked_or_stale_snapshot_not_counted(self):
        post(L.REV_COMMISSION, "99", self.demo, meta={"account_type": "ECN"})
        post(L.REV_SPREAD, "30", self.real, meta={"account_type": "DEMO"})
        entry = LedgerEntry.objects.create(account=self.real, event_type=LedgerEntry.EV_COMMISSION,
                                           amount=D("-5"), balance_after=D("20"))
        post(L.REV_COMMISSION, "5", self.demo, source_ledger=entry)
        post(L.REV_SPREAD, "1.25", self.demo, meta={"account_type": "DEMO"})
        self.assertEqual(self.view().context["raw"], "1.25")
        self.assertEqual(self.view().context["review"], 2)
        self.assertEqual(self.view("real").context["raw"], "0.00")

    def test_missing_and_unconfirmed_are_not_imputed(self):
        closed(self.demo, "200", None)
        closed(self.demo, "100", "UNCONFIRMED")
        closed(self.demo, "600", "A_BOOK")
        response = self.view()
        self.assertContains(response, "Revisar cobertura")
        self.assertEqual(response.context["missing"], 1)
        self.assertEqual(response.context["review"], 2)
        self.assertEqual(response.context["raw"], "0.00")
        self.assertEqual(self.view("real").context["missing"], 0)

    def test_wrong_currency_and_sign(self):
        closed(make_account(account_type="DEMO", currency="EUR"), "1555")
        post(L.REV_SPREAD, "-5", self.demo)
        item = closed(self.demo, "25")
        L.objects.filter(pk=item.pk).update(amount=D("24"))
        self.assertEqual(self.view().context["review"], 3)
        self.assertEqual(self.view().context["count"], 0)

    def test_open_and_close_separate_traders_distinct(self):
        peer = make_account(user=self.demo.user, account_type="DEMO")
        _make_lot_event(self.demo, "XAU/USD", qty=D("0.125"))
        _make_lot_event(peer, "XAU/USD", qty=D("0.015"))
        _make_lot_event(self.real, "BTC/USD", qty=D("99"))
        closed(peer, "200")
        closed(make_account(account_type="DEMO"), "150")
        a = self.view().context["activity"]
        self.assertEqual((a["traders"], a["opens"], a["closes"]), (2, 2, 2))
        self.assertEqual(a["in_lots"], D("0.14"))
        self.assertNotIn("BTC/USD", dict(a["symbols"]))
        b = self.view("real").context["activity"]
        self.assertEqual((b["traders"], b["in_lots"], b["closes"]), (1, D("99"), 0))

    def test_scope_retained_on_period_and_day_links(self):
        closed(self.demo, "17")
        response = self.view(period="week")
        self.assertContains(response, 'name="account_scope" value="demo"')
        self.assertContains(response, "?account_scope=demo&amp;period=month")
        self.assertContains(response, "?account_scope=demo&amp;period=custom&amp;start=")
        self.assertContains(response, "?account_scope=real&amp;period=week")
        self.assertContains(response, "?account_scope=demo&amp;period=week")
        self.assertContains(response, "?account_scope=demo\">← Control Center")

    def test_midnight_and_custom_dates(self):
        start = datetime(2025, 3, 1, tzinfo=tz.utc)
        for delta, amount in ((-1, "800"), (0, "9"), (86399, "1"), (86400, "100")):
            stamp = start + timedelta(seconds=delta)
            item = closed(self.demo, amount)
            L.objects.filter(pk=item.pk).update(created_at=stamp)
            Trade.objects.filter(pk=item.source_trade_id).update(closed_at=stamp)
            LotExecutionEvent.objects.filter(pk=_make_lot_event(self.demo).pk).update(created_at=stamp)
        response = self.view(period="custom", start="2025-03-01", end="2025-03-01")
        self.assertEqual(response.context["raw"], "10.00")
        self.assertEqual(response.context["activity"]["opens"], 2)
        self.assertEqual(response.context["activity"]["closes"], 2)
        self.assertEqual(len(response.context["movements"]), 2)
        self.assertContains(response, "account_scope=real&amp;period=custom&amp;start=2025-03-01&amp;end=2025-03-01")

    def test_stable_pagination_same_time(self):
        for i in range(21):
            post(L.REV_SPREAD, str(i + 1), self.demo)
        post(L.REV_COMMISSION, "1987.00", self.real)
        L.objects.all().update(created_at=timezone.now())
        first = self.view(period="month")
        self.assertContains(first, "account_scope=demo&amp;period=month&amp;page=2#movimientos")
        self.assertEqual(len(first.context["movements"]), 20)
        last = self.view(period="month", page="2")
        self.assertEqual(last.context["raw"], "231.00")
        self.assertEqual([m["amount"]["label"] for m in last.context["movements"]], ["$1.00"])
        self.assertNotContains(last, "$1,987.00")

    def test_unauthorized_demo(self):
        self.client.logout()
        self.assertEqual(self.view().status_code, 302)
        signed(self.client, make_user(is_staff=True, is_superuser=True))
        self.assertEqual(self.view().status_code, 403)
        self.client.logout()
        self.client.force_login(self.owner)
        self.assertEqual(self.view().status_code, 403)

    def test_unavailable_no_real_fallback(self):
        with patch.object(finance, "activity", side_effect=DatabaseError("private")):
            response = self.view()
            self.assertNotContains(response, "$0.00", status_code=503)
            self.assertNotContains(response, "private", status_code=503)
            self.assertContains(response, '?account_scope=demo', status_code=503)

    def test_demo_no_mutation_or_cache(self):
        closed(self.demo, "150")
        with CaptureQueriesContext(connection) as logged:
            response = self.view()
        self.assertIn("no-store", response["Cache-Control"])
        for q in logged.captured_queries:
            if any(t in q["sql"].lower() for t in ("brokerledger", "tradingaccount", "lotexecutionevent", "simulator_trade")):
                self.assertTrue(q["sql"].startswith("SELECT"))
        self.assertEqual(self.client.post(self.url + "?account_scope=demo").status_code, 405)

    def test_real_credit_and_reversal_signs(self):
        from simulator.models import IBCommissionAdjustment as Adjustment
        paid = _make_credited_ib_obligation(D("8"))
        IB.objects.filter(pk=paid.pk).update(credited_at=timezone.now())
        Adjustment.objects.create(obligation=paid, referral=paid.referral, amount=D("3"), reason="test",
                                  adjustment_type=Adjustment.TYPE_REVERSAL, status=Adjustment.ST_EXECUTED,
                                  executed_at=timezone.now())
        real = self.view("real")
        self.assertEqual(real.context["raw"], "-5.00")
        self.assertCountEqual([m["amount"]["label"] for m in real.context["movements"]], ["−$8.00", "$3.00"])
        self.assertEqual(self.view().context["movements"], [])

    def test_valid_postings_and_utc_display(self):
        linked = LedgerEntry.objects.create(account=self.demo, event_type=LedgerEntry.EV_COMMISSION,
                                            amount=D("-2"), balance_after=D("20"))
        fee = post(L.REV_COMMISSION, "2", self.demo, source_ledger=linked)
        trade = closed(self.demo, "-5.55")
        stamp = datetime(2025, 2, 1, 0, 15, tzinfo=tz.utc)
        L.objects.filter(pk=trade.pk).update(meta={"account_type": "DEMO", "book_mode": "B_BOOK"})
        L.objects.filter(pk__in=(trade.pk, fee.pk)).update(created_at=stamp)
        Trade.objects.filter(pk=trade.source_trade_id).update(closed_at=stamp)
        with timezone.override("America/Bogota"):
            response = self.view(period="custom", start="2025-02-01", end="2025-02-01")
        self.assertEqual(response.context["raw"], "-3.55")
        self.assertContains(response, "01/02/2025 00:15:00")
        self.assertEqual(response.context["count"], 2)
