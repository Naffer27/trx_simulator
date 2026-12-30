"""Global Ops customer cards, independent of scoped trading history."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.urls import reverse
from .test_staff_access import employee
from .test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified
from django.utils import timezone

from simulator.models import EmailVerification, Wallet, WalletTransaction
from simulator.ops_history import _url
from simulator.reporting_scope import ACCOUNT_SCOPES
from simulator.tests.factories import make_account, make_user
from simulator.tests.test_crm_metrics import legacy, luma
from simulator.tests.test_register_clean import _VALID_REGISTER


class OpsCustomersTests(TestCase):
    def setUp(self):
        self.admin = make_user(is_staff=True, is_superuser=True)
        _make_totp_device(self.admin)
        self.client.force_login(self.admin)
        _set_2fa_verified(self.client)
        self.ops = reverse("simulator:ops_panel")

    def cards(self, scope="real"):
        response = self.client.get(self.ops, {"account_scope": scope})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("customer_summary_error", response.context)
        self.assertIn("no-store", response["Cache-Control"])
        cards = response.context["customer_summary"]
        for card in cards:
            self.assertContains(response, card["url"])
        return {c["key"]: c for c in cards}

    def check_lists(self, scope, expected):
        cards = self.cards(scope)
        self.assertEqual(set(cards), set(expected))
        for key, ids in expected.items():
            self.assertEqual(cards[key]["count"], len(ids), key)
            detail = self.client.get(cards[key]["url"])
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(detail.context["page"].paginator.count, len(ids))
            self.assertEqual({row["pk"] for row in detail.context["rows"]}, ids, key)
            self.assertEqual(detail.context["ops_url"], f"{self.ops}?account_scope={scope}#ops-customers")
            self.assertIn("no-store", detail["Cache-Control"])

    def test_registration_is_visible_before_verification_and_before_opening_an_account(self):
        self.client.logout()
        with patch("simulator.tasks.send_email_async.delay") as mail:
            result = self.client.post(reverse("simulator:register"), _VALID_REGISTER)
            self.assertEqual(result.status_code, 302)
            self.assertTrue(any("Nuevo usuario registrado" in x.kwargs["subject"] for x in mail.call_args_list))
        user = get_user_model().objects.get(username=_VALID_REGISTER["username"])
        self.client.force_login(self.admin)
        _set_2fa_verified(self.client)
        ids = {user.pk}
        self.check_lists("real", dict(new=ids, unassigned=ids, pending=ids, funded=set(), real=set(), demo=set()))
        EmailVerification.objects.filter(user=user).update(verified=True)
        self.assertEqual(self.cards()["pending"]["count"], 0)
        make_account(user, account_type="DEMO")
        self.assertEqual(self.cards()["unassigned"]["count"], 0)
        self.assertEqual(self.cards()["demo"]["count"], 1)
        self.assertEqual(self.client.get(self.ops).context["new_users_7d"], 0)

    def test_overlapping_customers_count_once_in_each_card_and_all_scopes(self):
        both, demo, prop = [make_user() for _ in range(3)]
        new = make_user(email_verified=False)
        make_user(is_staff=True)
        get_user_model().objects.filter(pk=prop.pk).update(date_joined=timezone.now()-timedelta(days=8))
        for kind in ("DEMO", "ECN", "STANDARD"):
            make_account(both, account_type=kind)
        make_account(demo, account_type="DEMO")
        make_account(prop, account_type="CHALLENGE")
        legacy(both, age=1)
        legacy(both, age=1)
        luma(both, age=1)
        expected = dict(new={both.pk, demo.pk, new.pk}, unassigned={new.pk}, real={both.pk},
                        demo={both.pk, demo.pk}, pending={new.pk}, funded={both.pk})
        for scope in ACCOUNT_SCOPES:
            self.check_lists(scope, expected)

    def test_first_deposit_requires_confirmed_external_credit(self):
        confirmed, ignored = make_user(), make_user()
        luma(confirmed, age=1)
        luma(ignored, age=1, linked=False)
        luma(ignored, age=1, status="WAITING")
        legacy(ignored, age=1, credited=False)
        legacy(ignored, age=1, confirmed_amount_usd=0)
        wallet, _ = Wallet.objects.get_or_create(user=ignored)
        WalletTransaction.objects.create(wallet=wallet, tx_type="TRANSFER_IN", amount=10, balance_after=10)
        card = self.cards()["funded"]
        self.assertEqual(card["count"], 1)
        self.assertEqual(self.client.get(card["url"]).context["rows"][0]["pk"], confirmed.pk)

    def test_permissions_are_enforced_on_direct_urls_too(self):
        urls = {k: c["url"] for k, c in self.cards().items()}
        viewer = employee("can_view_ops")
        self.client.force_login(viewer)
        _set_2fa_verified(self.client)
        self.assertEqual(self.cards(), {})
        self.assertEqual(self.client.get(urls["new"]).status_code, 403)
        viewer.user_permissions.add(Permission.objects.get(content_type__app_label="auth", codename="view_user"))
        self.client.force_login(viewer)
        _set_2fa_verified(self.client)  # New permission, new session.
        self.assertEqual(set(self.cards()), {"new"})
        for key in ("real", "demo", "unassigned", "pending", "funded"):
            self.assertEqual(self.client.get(urls[key]).status_code, 403)
        viewer.user_permissions.add(Permission.objects.get(content_type__app_label="simulator", codename="view_deposit"))
        self.client.force_login(viewer)
        _set_2fa_verified(self.client)  # New permission, new session.
        self.assertEqual(self.client.get(urls["funded"]).status_code, 403)
        self.assertEqual(self.client.get(_url("real", "customers", "invalid")).status_code, 404)
        self.assertEqual(self.client.get(_url("invalid", "customers", "new")).status_code, 404)

    def test_get_only_and_pagination(self):
        get_user_model().objects.bulk_create([get_user_model()(username=f"customer-{n}") for n in range(51)])
        url = self.cards("demo")["unassigned"]["url"]
        self.assertEqual(self.client.post(url).status_code, 405)
        first = self.client.get(url)
        last = self.client.get(url + "&page=2")
        self.assertEqual(first.context["page"].paginator.count, 51)
        self.assertEqual(len(last.context["rows"]), 1)
        self.assertNotIn(last.context["rows"][0]["pk"], [r["pk"] for r in first.context["rows"]])

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_direct_drilldown_keeps_two_factor(self):
        session = self.client.session
        session.pop("2fa_verified", None)
        session.save()
        self.assertRedirects(self.client.get(_url("real", "customers", "new")),
                             reverse("simulator:totp_verify"), fetch_redirect_response=False)

    def test_failure_never_looks_like_zero(self):
        with patch("simulator.ops_history._customer_summary", side_effect=OperationalError("test")), \
                self.assertLogs("simulator.ops_history"):
            response = self.client.get(self.ops)
        self.assertContains(response, "Resumen de clientes no disponible")
        self.assertNotContains(response, "data-customer=")
        self.assertTrue(response.context["history_links"]["users"]["new"])
