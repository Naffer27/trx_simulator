from datetime import date, datetime, timedelta, timezone as tz
from decimal import Decimal as D
from unittest.mock import patch

from django.db import connection, DatabaseError
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from simulator import owner_finance as finance
from simulator.broker_economic_adjustment import create_broker_economic_adjustment
from simulator.models import (BrokerLedger as L, FundedPayoutRequest, IBCommissionAdjustment,
                              IBCommissionObligation, OwnerRoot, WithdrawalRequest)
from simulator.tests.factories import (make_account, make_broker_ledger as post,
                                       make_challenge_enrollment, make_user, make_trade, make_wallet)
from simulator.tests.test_funded_economics import _make_fpr
from simulator.tests.test_provider_cost_normalization import _make_cost_record, _make_credited_ib_obligation
from simulator.tests.test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified
from simulator.tests.test_withdrawal_economics import _make_wr


def signed(client, user):
    _make_totp_device(user)
    client.force_login(user)
    _set_2fa_verified(client)


def overview():
    now = timezone.now()
    return finance.report("today", now.date(), now.date(), now)


def closed(account, gain, mode="B_BOOK"):
    trade = make_trade(account, profit_loss=-D(gain), exit_price=D("1.1"))
    trade.closed_at = timezone.now()
    trade.save(update_fields=["closed_at"])
    if mode:
        return post(L.REV_COUNTERPARTY_PNL, gain, account, trade, meta={"book_mode": mode})


class Totals(TestCase):
    def setUp(self):
        self.real = make_account(account_type="ECN")

    def test_breakdown(self):
        closed(self.real, "40.20")
        closed(self.real, "-12.50")
        post(L.REV_COMMISSION, "5.30", self.real)
        post(L.REV_SPREAD, "1.00", self.real)
        L.objects.create(revenue_type=L.REV_PROVIDER_COST, amount=D("-1.50"), source_provider_cost=_make_cost_record())
        paid = _make_credited_ib_obligation(D("8"))
        IBCommissionObligation.objects.filter(pk=paid.pk).update(credited_at=timezone.now())
        IBCommissionAdjustment.objects.create(
            obligation=paid, referral=paid.referral, amount=D("3"), reason="test",
            adjustment_type=IBCommissionAdjustment.TYPE_REVERSAL,
            status=IBCommissionAdjustment.ST_EXECUTED, executed_at=timezone.now())
        with self.assertNumQueries(6):
            data = overview()
        self.assertEqual(data["count"], 7)
        self.assertEqual(data["raw"], "27.50")
        self.assertEqual(data["costs"]["label"], "−$6.50")
        self.assertEqual(data["daily"][0]["book"]["label"], "$27.70")
        self.assertEqual(data["missing"], 0)

    def test_mixed_scopes(self):
        for kind in ("DEMO", "CHALLENGE", "FUNDED"):
            acc = make_account(account_type=kind)
            closed(acc, "10000")
            post(L.REV_SPREAD, "99", acc)
        post(L.REV_PAMM_SUCCESS_FEE, "930", meta={"source": "pamm_rehearsal"})
        post(L.REV_COMMISSION, "190", make_account(account_type="ECN", currency="EUR"))
        post(L.REV_COMMISSION, "19")
        post(L.REV_SPREAD, "1.80", self.real)
        self.assertEqual(overview()["raw"], "1.80")
        self.assertEqual(overview()["review"], 2)

    def test_unconfirmed_and_missing_never_imputed(self):
        closed(self.real, "1000", "UNCONFIRMED")
        closed(self.real, "-15", None)
        closed(self.real, "1.30")
        data = overview()
        self.assertEqual((data["missing"], data["review"], data["raw"]), (1, 1, "1.30"))

    def test_different_account_or_amount_excluded(self):
        item = closed(self.real, "100")
        L.objects.filter(pk=item.pk).update(amount=D("110"))
        other = closed(self.real, "300")
        L.objects.filter(pk=other.pk).update(source_account=make_account(account_type="ECN"))
        self.assertEqual(overview()["review"], 2)
        self.assertEqual(overview()["raw"], "0.00")

    def test_no_ledger_no_profit(self):
        make_wallet(make_user(), D("5000"))
        self.assertEqual(overview()["daily"], [])
        self.assertEqual(overview()["raw"], "0.00")

    def test_revenue_cash_sources(self):
        user = make_user()
        make_wallet(user, D("900"))
        wr = _make_wr(user, fee_amount=D("2"), net_amount=D("198"),
                      fee_rate=D("1"), status=WithdrawalRequest.STATUS_COMPLETED)
        L.objects.create(revenue_type=L.REV_WITHDRAW_FEE, source_withdrawal=wr, amount=D("2"))
        L.objects.create(revenue_type=L.REV_CHALLENGE_FEE, amount=D("20"),
                         source_challenge_enrollment=make_challenge_enrollment())
        fpr, _ = _make_fpr(make_user(), status=FundedPayoutRequest.ST_COMPLETED)
        L.objects.create(revenue_type=L.REV_FUNDED_PROFIT_SHARE, amount=fpr.broker_cut,
                         source_account=fpr.funded_account, source_funded_payout=fpr)
        self.assertEqual(D(overview()["raw"]), fpr.broker_cut + D("22"))

    def test_adjustments_once(self):
        create_broker_economic_adjustment(amount=D("-10"), actor=make_user(is_staff=True),
                                          reason="Ensayo interno de corrección", idempotency_key="finance-test-01")
        self.assertEqual(overview()["raw"], "-10.00")

    def test_pending_and_foreign_ib_excluded(self):
        paid = _make_credited_ib_obligation(D("32"))
        self.assertEqual(overview()["undated"], 1)
        IBCommissionObligation.objects.filter(pk=paid.pk).update(status="APPROVED", credited_at=None)
        self.assertEqual(overview()["raw"], "0.00")
        IBCommissionObligation.objects.filter(pk=paid.pk).update(
            status="CREDITED", credited_at=timezone.now(), currency="EUR")
        self.assertEqual(overview()["review"], 1)
        self.assertEqual(overview()["raw"], "0.00")

    def test_reversal_on_its_execution_day(self):
        paid = _make_credited_ib_obligation(D("10"))
        IBCommissionObligation.objects.filter(pk=paid.pk).update(credited_at=timezone.now()-timedelta(days=2))
        IBCommissionAdjustment.objects.create(
            obligation=paid, referral=paid.referral, amount=D("7"), reason="test",
            adjustment_type=IBCommissionAdjustment.TYPE_REVERSAL,
            status=IBCommissionAdjustment.ST_EXECUTED, executed_at=timezone.now())
        self.assertEqual(overview()["raw"], "7.00")

    def test_dates_and_negative_days(self):
        now = datetime(2026, 2, 1, 4, tzinfo=tz.utc)
        for delta, amount in ((-1, "5.21"), (0, "-9.76"), (1, "100.00")):
            item = closed(self.real, amount)
            L.objects.filter(pk=item.pk).update(created_at=now.replace(hour=0)+timedelta(days=delta))
        data = finance.report("custom", date(2026, 1, 31), now.date(), now)
        self.assertEqual(data["raw"], "-4.55")
        self.assertEqual(data["today"]["label"], "−$9.76")
        self.assertEqual(data["month"], data["today"])
        self.assertEqual(sum(i["value"] for i in data["daily"]), D("-4.55"))

    def test_periods(self):
        today = date(2026, 1, 1)
        self.assertEqual(finance.window({"period": "week"}, today)[1], date(2025, 12, 29))
        self.assertEqual(finance.window({"period": "month"}, today)[1], today)
        self.assertEqual(finance.window({"period": "year"}, today)[1], today)
        for args in ({"period": "all"}, {"period": "custom"},
                     {"period": "custom", "start": "2026-01-02", "end": "2026-01-01"},
                     {"period": "custom", "start": "2022-01-01", "end": "2026-01-01"}):
            with self.assertRaises(ValueError):
                finance.window(args, today)


@override_settings(TOTP_STAFF_REQUIRED=False)
class Access(TestCase):
    def setUp(self):
        self.url = reverse("simulator:owner_finance")
        self.owner = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner, established_by="test")

    def test_anon(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_no_implicit_access(self):
        for user in (make_user(is_staff=True, is_superuser=True), make_user(is_staff=True)):
            signed(self.client, user)
            with patch.object(finance, "report") as run:
                self.assertEqual(self.client.get(self.url).status_code, 403)
                run.assert_not_called()

    def test_owner_needs_both_factors(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        _set_2fa_verified(self.client)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_no_mutation(self):
        signed(self.client, self.owner)
        self.assertEqual(self.client.post(self.url).status_code, 405)

    def test_owner_html(self):
        signed(self.client, self.owner)
        real = make_account(account_type="STANDARD")
        closed(real, "48.30")
        response = self.client.get(self.url)
        self.assertContains(response, "$48.30")
        self.assertContains(response, "Libro B")
        self.assertNotContains(response, real.user.username)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.client.get(self.url, {"period": "custom"}).status_code, 400)

    def test_visible_failure(self):
        signed(self.client, self.owner)
        with patch.object(finance, "report", side_effect=DatabaseError("private")):
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, 503)
            self.assertNotContains(response, "$0.00", status_code=503)
            self.assertNotContains(response, "private", status_code=503)

    def test_nav_matches_route(self):
        url = reverse("admin:brokerrevsnap_control")
        signed(self.client, self.owner)
        self.assertContains(self.client.get(url), self.url)
        signed(self.client, make_user(is_staff=True, is_superuser=True))
        self.assertNotContains(self.client.get(url), self.url)


class Snapshot(TransactionTestCase):
    def test_postgres_read_only_snapshot(self):
        user = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=user, established_by="fixture")
        signed(self.client, user)
        url = reverse("simulator:owner_finance")
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url, {"period": "month"})
        self.assertEqual(response.status_code, 200)
        if connection.vendor == "postgresql":
            sql = [q["sql"] for q in ctx]
            self.assertTrue(any("REPEATABLE READ, READ ONLY" in q for q in sql))
            self.assertFalse(any("simulator_brokerledger" in q and q.startswith(
                ("INSERT", "UPDATE", "DELETE")) for q in sql))
