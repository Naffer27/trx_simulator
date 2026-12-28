"""Synthetic journal only. Never request a valuation, call a provider or credit a wallet."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as tz
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.contrib import admin
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pamm_config import real_accounting as journal
from pamm_config.models import RealPammClose as Close
from simulator import partner_pamm, partner_reports
from simulator.models import BrokerLedger, OwnerRoot, PartnerPolicyVersion, Wallet
from simulator.tests.factories import make_user, make_account, make_broker_ledger as post
from simulator.tests.test_owner_finance import signed


def receipt(n=1, **values):
    return dict(dict(close_id=f"private-close-{n}", fund_id="private-fund", period=n,
                     receipt=f"private-proof-{n}", source="pamm_real", scope="REAL", currency="USD",
                     book="A", status="APPROVED", reconciled=True, approved_at=timezone.now(),
                     broker_cents=1205, manager_cents=4011, net_cents=14785,
                     fee_cents=5216, gross_cents=20001), **values)


def loss(n=2, **values):
    return receipt(n, broker_cents=0, manager_cents=0, net_cents=-7523, fee_cents=0,
                   gross_cents=-7523, **values)


class JournalTests(TestCase):
    def test_same_receipt_once_and_reject_conflicts(self):
        a = receipt()
        self.assertTrue(journal.record_close(**a))
        self.assertFalse(journal.record_close(**a))
        for changes in (dict(period=2), dict(net_cents=1, gross_cents=5217),
                        dict(close_id="another", receipt="new-proof"),
                        dict(close_id="new-close", period=4)):
            with self.assertRaises(ValueError):
                journal.record_close(**{**a, **changes})
        self.assertEqual(Close.objects.count(), 1)
        self.assertFalse(BrokerLedger.objects.exists())
        self.assertFalse(Wallet.objects.exists())

    def test_only_final_reconciled_real_usd(self):
        for changes in (dict(scope="DEMO"), dict(book="B"), dict(book="HYBRID"),
                        dict(source="pamm_rehearsal"), dict(status="PENDING"), dict(currency="EUR"),
                        dict(receipt=""), dict(reconciled=1), dict(reconciled=False), dict(fund_id=" "),
                        dict(close_id="x/y"), dict(period=True), dict(period=0),
                        dict(approved_at=datetime(2020, 1, 1)),
                        dict(approved_at=timezone.now()+timedelta(hours=1))):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                journal.record_close(**receipt(**changes))
        self.assertEqual(journal.read_snapshot()["count"], 0)

    def test_no_rounding_inconsistent_or_excess_fees(self):
        for changes in (dict(broker_cents=1205.0), dict(manager_cents=Decimal("40.11")),
                        dict(net_cents=14784), dict(gross_cents=0), dict(fee_cents=5215),
                        dict(manager_cents=-1, broker_cents=5217), dict(net_cents=2**63),
                        dict(net_cents=-6000, gross_cents=-784)):
            with self.assertRaises(ValueError):
                journal.record_close(**receipt(**changes))

    def test_journal_not_editable_or_registered_for_admin(self):
        journal.record_close(**receipt())
        obj = Close.objects.get()
        self.assertNotIn(Close, admin.site._registry)
        self.assertEqual(Close._meta.default_permissions, ())
        for attempt in (obj.save, obj.delete, Close.objects.all().delete,
                        lambda: Close.objects.update(period=9),
                        lambda: Close.objects.bulk_create([obj])):
            with self.assertRaises(ValueError):
                attempt()
        self.assertEqual(Close.objects.get().period, 1)

    def test_one_isolated_read_for_all_funds_no_account_queries(self):
        for n in range(1, 11):
            journal.record_close(**receipt(n))
        with CaptureQueriesContext(connection) as sql:
            data = partner_pamm.real_summary()
        self.assertEqual(len(sql), 1)
        self.assertIn(Close._meta.db_table, sql[0]["sql"])
        self.assertNotIn("JOIN", sql[0]["sql"])
        self.assertEqual(data["periods"][-1]["broker"], "$120.50")
        self.assertNotIn("private-", str(data))


class ConcurrentReceipts(TransactionTestCase):
    def test_same_receipt_in_parallel(self):
        data = receipt()
        if connection.vendor != "postgresql":
            self.assertTrue(journal.record_close(**data))
            self.assertFalse(journal.record_close(**data))
            return
        sync = Barrier(2)
        def record(_):
            try:
                sync.wait(timeout=10)
                return journal.record_close(**data)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(record, range(2)), [True, False])
        self.assertEqual(Close.objects.count(), 1)


@override_settings(STAFF_ACCESS_ENFORCED=True, TOTP_STAFF_REQUIRED=True)
class FinancePanels(TestCase):
    def setUp(self):
        self.owner = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner, established_by="test")
        signed(self.client, self.owner)
        self.owner_url = reverse("simulator:owner_finance")
        self.partner_url = reverse("simulator:partner_dashboard")
        self.demo = self.enterContext(patch.object(partner_pamm, "trial", side_effect=AssertionError))

    def tearDown(self):
        self.demo.assert_not_called()
        self.assertFalse(PartnerPolicyVersion.objects.exists())

    def test_empty_is_not_an_income_or_disconnection(self):
        for url in (self.owner_url, self.partner_url):
            r = self.client.get(url)
            self.assertContains(r, "Contabilidad conectada")
            self.assertContains(r, 'id="pamm-real"')
            self.assertNotContains(r, "Fuente pendiente de conexión")
            self.assertIn("no-store", r.headers["Cache-Control"])
        self.assertFalse(Close.objects.exists())

    def test_split_once_excluding_rehearsal_raw_and_investor_capital(self):
        journal.record_close(**receipt())
        post(BrokerLedger.REV_PAMM_SUCCESS_FEE, "12.05", meta={"source": "pamm_real"})
        post(BrokerLedger.REV_PAMM_SUCCESS_FEE, "900", meta={"source": "pamm_rehearsal"})
        post(BrokerLedger.REV_COMMISSION, "5.00", make_account(account_type="ECN"))
        with patch.object(journal, "read_snapshot", wraps=journal.read_snapshot) as reader:
            owner = self.client.get(self.owner_url)
            socios = self.client.get(self.partner_url, {"scope": "real"})
            self.assertEqual(reader.call_count, 2)
        for panel in (owner, socios):
            for value in ("$17.05", "$12.05", "$40.11", "$147.85", "$200.01"):
                self.assertContains(panel, value)
            self.assertNotContains(panel, "private-")
            self.assertNotContains(panel, "$900.00")
        self.assertEqual(owner.context["count"], 2)
        self.assertEqual(owner.context["raw"], "17.05")
        self.assertEqual(owner.context["daily"][0]["value"], Decimal("17.05"))
        self.assertCountEqual([r["amount"]["label"] for r in owner.context["movements"]], ["$12.05", "$5.00"])

    def test_loss_shown_without_broker_movement(self):
        journal.record_close(**loss())
        r = self.client.get(self.owner_url)
        self.assertContains(r, "−$75.23")
        self.assertEqual(r.context["pamm"]["count"], 1)
        self.assertEqual(r.context["count"], 0)
        self.assertEqual(r.context["movements"], [])

    def test_selected_period_day_and_month_by_approval_utc(self):
        journal.record_close(**receipt(1, approved_at=datetime.fromisoformat("2020-03-01T00:30:00+01:00")))
        journal.record_close(**loss(2, approved_at=datetime.fromisoformat("2020-03-01T00:00:00+00:00")))
        r = self.client.get(self.owner_url, dict(period="custom", start="2020-02-29", end="2020-02-29"))
        self.assertEqual(r.context["pamm"]["count"], 1)
        self.assertEqual(r.context["raw"], "12.05")
        self.assertEqual(r.context["month"]["label"], "$0.00")
        self.assertNotContains(r, "−$75.23")
        self.assertEqual(r.context["movements"][0]["at"].hour, 23)

    def test_page_boundaries_and_ties(self):
        at = timezone.now()
        account = make_account(account_type="ECN")
        for n in range(1, 26):
            journal.record_close(**receipt(n, approved_at=at))
            row = post(BrokerLedger.REV_SPREAD, "1.00", account)
            BrokerLedger.objects.filter(pk=row.pk).update(created_at=at)
        amounts = []
        for page in (1, 2, 3):
            r = self.client.get(self.owner_url, {"page": page})
            self.assertEqual(r.context["pages"], 3)
            amounts.extend(m["amount"]["label"] for m in r.context["movements"])
        self.assertEqual(amounts, ["$1.00"] * 25 + ["$12.05"] * 25)

    def test_unavailable_never_replaced_by_practice_or_partial_pamm(self):
        journal.record_close(**receipt())
        with patch.object(journal, "read_snapshot", side_effect=ValueError("private-source")):
            for url in (self.owner_url, self.partner_url):
                response = self.client.get(url)
                self.assertContains(response, "Resultado parcial")
                self.assertNotContains(response, "$12.05")
                self.assertNotContains(response, "private-source")
        self.assertEqual(Close.objects.count(), 1)

    def test_finance_alone_cannot_infer_pamm_amount(self):
        journal.record_close(**receipt())
        cards = partner_reports.cards("real", {"finance_real"}, pamm=partner_pamm.real_statement(timezone.now()))
        self.assertNotIn("$12.05", str(cards))
        self.assertIn("$0.00", str(cards))

    def test_no_real_reads_in_demo(self):
        with patch.object(journal, "read_snapshot") as read:
            for url, query in ((self.owner_url, {"account_scope":"demo"}), (self.partner_url, {"scope":"demo"})):
                self.assertNotContains(self.client.get(url, query), 'id="pamm-real"')
            read.assert_not_called()
