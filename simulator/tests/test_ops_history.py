"""Regression tests for the read-only Ops → Admin history."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import OperationalError
from django.test import TestCase, override_settings
from django.urls import reverse, resolve
from .test_staff_access import employee
from .test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified
from django.utils import timezone

from simulator.luma_models import LumaQuote
from simulator.models import InternalTransfer, KYCProfile, WalletTransaction
from simulator.tests.factories import make_account, make_position, make_trade, make_user, make_wallet
from simulator.tests.test_ops_dashboard import (
    OPS_URL, _make_deposit, _make_kyc, _make_ticket, _make_withdrawal,
)


class OpsHistoryTests(TestCase):
    def setUp(self):
        self.admin = make_user(is_staff=True, is_superuser=True)
        _make_totp_device(self.admin)
        self.real = make_user()
        self.demo = make_user()
        self.other = make_user()
        self.a = make_account(self.real, account_type="STANDARD")
        make_account(self.real, account_type="ECN")
        self.b = make_account(self.real, account_type="DEMO")
        make_account(self.demo, account_type="DEMO")
        self.client.force_login(self.admin)
        _set_2fa_verified(self.client)

    def ops(self, scope="real"):
        r = self.client.get(OPS_URL, {"account_scope": scope})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.context["history_errors"])
        self.assertIn("no-store", r["Cache-Control"])
        return r

    def test_owner_with_real_and_demo_not_double_counted(self):
        for user in (self.real, self.demo, self.other):
            _make_kyc(user)
            _make_ticket(user)
            _make_withdrawal(user)
            _make_deposit(user)
        for scope, owner, payments in (("real", self.real, 1), ("demo", self.demo, 0),
                                         ("unassigned", self.other, 2)):
            r = self.ops(scope)
            ctx = r.context
            self.assertEqual(ctx["kyc_pending_count"], 1)
            self.assertEqual(ctx["open_tickets_count"], 1)
            self.assertEqual(ctx["kyc_pending"][0]["user__username"], owner.username)
            self.assertEqual(ctx["withdrawals_pending_count"], payments)
            self.assertEqual(ctx["deposits_confirmed_count"], payments)
            if scope == "demo":
                self.assertNotIn("deposits", ctx["history_links"])
                self.assertNotContains(r, "Total Confirmed Deposits")
        self.assertEqual(self.ops("prop").context["kyc_pending_count"], 0)
        self.assertEqual(self.ops("other").context["scoped_accounts_total"], 0)

    def test_admin_approval_moves_between_filters(self):
        from .test_identity import answer, signed_login
        signed_login(self.client, self.admin)
        k = _make_kyc(self.real)
        k.legal_name, k.country, k.document_type = "Prueba", "Colombia", "national_id"
        k.document_front = "kyc/documents/fixture.jpg"
        k.save()
        links = self.ops().context["history_links"]["kyc"]
        self.assertEqual(self.client.get(links["pending"]).context["page"].paginator.count, 1)
        with patch("simulator.kyc_emails.send_kyc_approved_email"):
            r = self.client.post(reverse("admin:simulator_kycprofile_changelist"), {
                **answer(k, self.admin), "confirm_kyc": "1",
                "action": "approve_kyc", "_selected_action": [k.pk], "index": "0",
            })
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.ops().context["kyc_pending_count"], 0)
        self.assertEqual(self.client.get(links["approved"]).context["rows"][0]["pk"], k.pk)

    def test_admin_lists_match_every_indicator(self):
        _make_kyc(self.real, "approved")
        _make_deposit(self.real)
        _make_deposit(self.real, False)
        q = LumaQuote.objects.create(user=self.real, network="USDT_ERC20", gross_usdt=25,
            fee_usdt=0, net_usdt=25, usd_per_usdt=1, credit_usd=25,
            credited_at=timezone.now(), status="CREDITED")
        old = LumaQuote.objects.create(user=self.real, gross_usdt=5, fee_usdt=0, net_usdt=5,
            credit_usd=5, usd_per_usdt=1, status="WAITING", expires_at=timezone.now()-timedelta(days=1))
        LumaQuote.objects.filter(pk=old.pk).update(created_at=timezone.now()-timedelta(days=3))
        for s in ("pending_support", "pending_customer", "escalated", "closed", "resolved"):
            _make_ticket(self.real, s)
        for s in ("approved", "processing", "completed", "failed", "pending", "rejected"):
            _make_withdrawal(self.real, s)
        w = make_wallet(self.real, initial_balance=Decimal("0"))
        WalletTransaction.objects.create(wallet=w, tx_type="DEPOSIT", amount=7, balance_after=7)
        WalletTransaction.objects.create(wallet=w, tx_type="CORRECTION", amount=1, balance_after=8,
                                         note="Refund — payout attempt #3 failed (test)")
        InternalTransfer.objects.create(wallet=w, trading_account=self.a, direction="WALLET_TO_ACCOUNT",
                                        amount=5, status="COMPLETED")
        t = make_trade(self.a, profit_loss=3)
        t.closed_at = timezone.now()
        t.save(update_fields=["closed_at"])
        make_trade(self.b, profit_loss=1000)
        make_position(self.a)
        response = self.ops()
        ctx = response.context
        self.assertEqual(ctx["open_tickets_count"], 3)
        self.assertEqual(ctx["withdrawals_pending_count"], 2)
        self.assertEqual(ctx["deposits_confirmed_count"], 2)
        self.assertEqual(ctx["history_late_deposits"], 1)
        self.assertEqual(ctx["trade_totals"][0]["pnl"], Decimal("3"))
        self.assertContains(response, "USDT_ERC20")
        self.assertEqual(ctx["scoped_accounts_total"], 2)
        self.assertEqual(len(ctx["history"]), 11)
        self.assertEqual(self.client.get(ctx["history_links"]["wallets"]["diff"]).context["page"].paginator.count, 1)
        self.assertContains(self.client.get(ctx["history_links"]["deposits"]["credited"]),
                            reverse("admin:simulator_deposit_luma", args=[q.pk]))
        for group in ctx["history"]:
            for label, total, url in [(group["label"], group["total"], group["url"]), *group["items"]]:
                with self.subTest(group=group["key"], label=label):
                    self.assertTrue(url)
                    self.assertContains(response, url)
                    listing = self.client.get(url)
                    self.assertEqual(listing.status_code, 200)
                    self.assertEqual(listing.context["page"].paginator.count, total)
                    for row in listing.context["rows"]:
                        self.assertEqual(resolve(row["url"]).namespace, "admin")
                        self.assertNotEqual(row["user"], self.demo.username)
        self.assertEqual(WalletTransaction.objects.count(), 2)
        self.assertEqual(self.client.get(ctx["history_links"]["ledger"]["refunds"]).context["page"].paginator.count, 1)

    def test_pagination_beyond_previews(self):
        for i in range(53):
            _make_ticket(self.real, "open")
        ctx = self.ops().context
        self.assertEqual(len(ctx["open_tickets"]), 10)
        self.assertEqual(ctx["open_tickets_count"], 53)
        url = ctx["history_links"]["support"]["all"]
        one, two = (self.client.get(url + "&page="+p).context["rows"] for p in ("1", "2"))
        self.assertEqual(len(one), 50)
        self.assertEqual(len({row["pk"] for row in one+two}), 53)

    def test_permissions_read_only_and_invalid_scope(self):
        url = self.ops().context["history_links"]["kyc"]["all"]
        self.assertEqual(self.client.post(url).status_code, 405)
        self.assertEqual(self.client.get(url.replace("real", "invalid")).status_code, 404)
        self.assertEqual(self.client.get(url.replace("/all/", "/invalid/")).status_code, 404)
        self.assertEqual(self.client.get(url.replace("/kyc/", "/deposits/").replace("real", "demo")).status_code, 404)
        self.client.force_login(employee("can_view_ops"))
        _set_2fa_verified(self.client)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotContains(self.ops(), url)
        self.client.force_login(self.demo)
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_mixed_ownership_with_prop_and_demo(self):
        make_account(self.demo, account_type="FUNDED")
        _make_kyc(self.demo)
        self.assertEqual(self.ops("demo").context["kyc_pending_count"], 0)
        self.assertEqual(self.ops("prop").context["kyc_pending_count"], 1)

    def test_deposit_links_do_not_merge_privileges(self):
        from django.contrib.auth.models import Permission
        user = employee("can_view_ops")
        user.user_permissions.add(Permission.objects.get(codename="view_deposit", content_type__app_label="simulator"))
        url = self.ops().context["history_links"]["deposits"]["all"]
        self.client.force_login(user)
        _set_2fa_verified(self.client)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotContains(self.ops(), url)

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_history_keeps_the_second_factor(self):
        from simulator.tests.factories import make_totp_device
        url = self.ops().context["history_links"]["kyc"]["all"]
        from simulator.models import TOTPDevice
        if not TOTPDevice.objects.filter(user=self.admin, confirmed=True).exists():
            make_totp_device(self.admin)
        session = self.client.session
        session.pop("2fa_verified", None)
        session.save()
        self.assertRedirects(self.client.get(url), reverse("simulator:totp_verify"),
                             fetch_redirect_response=False)

    def test_failure_is_not_a_zero(self):
        _make_kyc(self.real)
        from simulator.ops_history import Report
        original = Report.counts
        def fail_one(report):
            if report.qs.model is KYCProfile:
                raise OperationalError("synthetic")
            return original(report)
        with patch.object(Report, "counts", fail_one), self.assertLogs("simulator.ops_history"):
            r = self.client.get(OPS_URL, {"account_scope": "real"})
        self.assertIsNone(r.context["kyc_pending_count"])
        self.assertContains(r, "Datos no disponibles")
        self.assertNotContains(r, "No pending KYC")
        self.assertEqual(r.context["open_tickets_count"], 0)
