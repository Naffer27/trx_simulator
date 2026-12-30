"""Money demo issuance, independent of any pilot account ID."""
import json
import os
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.forms import modelform_factory
from django.test import TestCase, override_settings

from simulator.demo_terms import DEMO_SYMBOLS
from simulator.forms import TradingAccountAdminForm
from simulator.gold_demo_policy import gold_trading_allowed, gold_trading_for_account
from simulator.management.commands.seed_account_products import PRODUCTS
from simulator.models import AccountProduct, InternalTransfer, TradingAccount, WalletTransaction
from .factories import make_account, make_user, make_wallet


class AutomaticDemoTests(TestCase):
    def setUp(self):
        flags = patch.dict(os.environ, MASSIVE_GOLD_DATA_ENABLED="1",
                           GOLD_DEMO_ACCOUNT_IDS="", GOLD_REAL_TRADING_ENABLED="0")
        flags.start()
        self.addCleanup(flags.stop)
        self.user = make_user()
        self.wallet = make_wallet(self.user)
        self.client.force_login(self.user)
        self.products = [
            AccountProduct.objects.create(**dict(p, max_leverage=100, allowed_symbols=None))
            for p in PRODUCTS if p["family"] == "DEMO"
        ]
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.backup = Path(work.name) / "before.json"

    def configure(self, **kw):
        call_command("configure_demo_products", stdout=StringIO(), **kw)

    def assert_terms(self, account, amount):
        account.refresh_from_db()
        self.assertEqual(account.account_type, "DEMO")
        self.assertEqual((account.leverage, account.leverage_snapshot), (500, 500))
        self.assertEqual((account.balance, account.equity, account.initial_balance), (amount,) * 3)
        self.assertEqual(len(account.allowed_symbols_snapshot), 38)
        self.assertEqual(set(account.allowed_symbols_snapshot), DEMO_SYMBOLS)
        self.assertTrue(gold_trading_for_account(account))

    def test_catalogue_backup_idempotence_and_isolation(self):
        old = make_account(self.user, account_type="DEMO")
        real = make_account(self.user, account_type="STANDARD")
        AccountProduct.objects.create(**next(p for p in PRODUCTS if p["family"] == "REAL"))
        real_products = AccountProduct.objects.filter(family="REAL")
        old_products = list(real_products.values())
        before = list(TradingAccount.objects.order_by("pk").values())
        self.configure()
        self.assertEqual(AccountProduct.objects.filter(family="DEMO", max_leverage=100).count(), 2)
        self.configure(apply=True, backup=self.backup)
        self.configure(apply=True, backup=self.backup)
        original = json.loads(self.backup.read_text())
        self.assertEqual(len(original), 2)
        for row in original:
            self.assertEqual(row["max_leverage"], 100)
            self.assertIsNone(row["allowed_symbols"])
        self.assertEqual(before, list(TradingAccount.objects.order_by("pk").values()))
        self.assertEqual(old_products, list(real_products.values()))
        self.assertFalse(gold_trading_for_account(old))
        self.assertFalse(gold_trading_for_account(real))

    def test_requires_backup_and_respects_restrictions(self):
        with self.assertRaises(CommandError):
            self.configure(apply=True)
        self.backup.write_text("previous")
        with self.assertRaises(FileExistsError):
            self.configure(apply=True, backup=self.backup)
        self.assertEqual(self.backup.read_text(), "previous")
        AccountProduct.objects.filter(pk=self.products[0].pk).update(allowed_symbols=["EUR/USD"])
        with self.assertRaises(CommandError):
            self.configure(apply=True, backup=self.backup)
        self.assertEqual(AccountProduct.objects.filter(family="DEMO", max_leverage=100).count(), 2)

    @patch("simulator.tasks.send_email_async.delay")
    def test_both_products_and_user_balance(self, email):
        self.configure(apply=True, backup=self.backup)
        self.assertEqual(len(self.products), 2)
        for product, value in zip(self.products, ("1000.00", "100000.00")):
            self.client.post("/accounts/create/", {
                "product_id": product.pk, "demo_initial_balance": value,
                "account_type": "STANDARD", "leverage": "5000", "allowed_symbols": ["US30"],
            })
            self.assert_terms(TradingAccount.objects.get(account_product=product), Decimal(value))
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, 0)
        self.assertFalse(WalletTransaction.objects.exists())
        self.assertFalse(InternalTransfer.objects.exists())

    def test_reject_invalid_amounts(self):
        for value in ("", "0", "-5", "49.99", "999.99", "100000.01", "1000.001", "NaN", "10000000000.00"):
            self.client.post("/accounts/create/", {
                "product_id": self.products[0].pk, "demo_initial_balance": value,
            })
        self.assertFalse(TradingAccount.objects.filter(user=self.user).exists())

    def test_new_admin_demo_and_existing_real_are_separate(self):
        form_cls = modelform_factory(TradingAccount, form=TradingAccountAdminForm,
                                     fields=("account_type", "currency", "leverage", "demo_initial_balance"))
        data = dict(account_type="DEMO", currency="USD", leverage=50, demo_initial_balance="1234.56")
        self.assertFalse(form_cls({**data, "currency": "EUR"}).is_valid())
        form = form_cls(data)
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        obj.user = self.user
        obj.save()
        self.assert_terms(obj, Decimal("1234.56"))
        real = make_account(self.user, account_type="STANDARD")
        original = real.balance
        edit = form_cls(dict(data, account_type="STANDARD", leverage=100), instance=real)
        self.assertTrue(edit.is_valid(), edit.errors)
        edited = edit.save(commit=False)
        self.assertEqual(edited.leverage, 100)
        self.assertEqual(edited.balance, original)
        self.assertIsNone(edited.allowed_symbols_snapshot)

    def test_gold_requires_issued_demo_and_live_provider(self):
        symbols = sorted(DEMO_SYMBOLS)
        self.assertTrue(gold_trading_allowed(123, "DEMO", "USD", symbols))
        for typ in ("ECN", "RETAIL", "STANDARD", "CHALLENGE", "FUNDED"):
            self.assertFalse(gold_trading_allowed(123, typ, "USD", symbols))
        for bad in (None, [], {}, ["XAU/USD"], symbols + ["US30"], [None] * 38):
            self.assertFalse(gold_trading_allowed(123, "DEMO", "USD", bad))
        self.assertFalse(gold_trading_allowed(123, "DEMO", "EUR", symbols))
        with patch.dict(os.environ, MASSIVE_GOLD_DATA_ENABLED="0"):
            self.assertFalse(gold_trading_allowed(123, "DEMO", "USD", symbols))

    def test_both_languages_and_seed_defaults(self):
        self.configure(apply=True, backup=self.backup)
        for product in self.products:
            product.refresh_from_db()
            spec = next(p for p in PRODUCTS if p["code"] == product.code)
            self.assertEqual(product.max_leverage, spec["max_leverage"])
            self.assertEqual(product.allowed_symbols, spec["allowed_symbols"])
        for lang, label in (("es", "38 instrumentos"), ("en", "38 instruments")):
            self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = lang
            response = self.client.get("/accounts/open/")
            self.assertContains(response, label, count=2)
            self.assertContains(response, "1:500")
            self.assertContains(response, 'name="demo_initial_balance"')
            self.assertContains(response, "'10000.00'")


class DemoChoiceTests(TestCase):
    def setUp(self):
        self.products = [AccountProduct.objects.create(**p) for p in PRODUCTS if p["family"] == "DEMO"]
        self.user = make_user(email="demo@example.invalid")
        self.client.force_login(self.user)

    def open(self, product, amount="5200.25", leverage="200", **extra):
        from uuid import uuid4
        payload = dict(product_id=product.pk, demo_initial_balance=amount,
                       demo_leverage=leverage, opening_id=str(uuid4()))
        return self.client.post("/accounts/create/", {**payload, **extra})

    @patch("simulator.tasks.send_email_async.delay")
    def test_every_option_both_products_and_receipts(self, send):
        from simulator.models import OpeningReceipt
        for product in self.products:
            for n in (100, 200, 300, 400, 500):
                response = self.open(product, leverage=str(n), leverage_snapshot="9999")
                a = TradingAccount.objects.latest("pk")
                self.assertEqual(response.url, f"/dashboard/v2/{a.pk}/")
                self.assertEqual((a.leverage, a.leverage_snapshot), (n, n))
                self.assertEqual(a.account_product_id, product.pk)
                self.assertEqual(set(a.allowed_symbols_snapshot), DEMO_SYMBOLS)
                self.assertEqual(a.initial_balance, Decimal("5200.25"))
                self.assertEqual(OpeningReceipt.objects.get(account_id=a.pk).amount, a.initial_balance)
                self.assertIn(f"1:{n}", send.call_args.kwargs["message"])
        self.assertEqual(send.call_count, 10)
        self.assertFalse(WalletTransaction.objects.exists())
        self.assertFalse(InternalTransfer.objects.exists())

    @patch("simulator.tasks.send_email_async.delay")
    def test_limits_and_product_cap(self, send):
        p = self.products[0]
        p.max_leverage = 300
        p.save()
        for v in ("", "99", "150", "400", "500", "501", "1:200", "NaN"):
            self.open(p, leverage=v)
        for amount in ("999.99", "100000.01", "1001.123", "NaN", "Infinity", ""):
            self.open(p, amount=amount)
        self.assertFalse(TradingAccount.objects.exists())
        send.assert_not_called()
        self.open(p, leverage="300")
        self.assertEqual(TradingAccount.objects.get().leverage, 300)

    @patch("simulator.tasks.send_email_async.delay")
    def test_repeat_cannot_change_selected_ratio(self, send):
        from uuid import uuid4
        form_id = str(uuid4())
        for n in ("100", "100", "500"):
            self.open(self.products[0], leverage=n, opening_id=form_id)
        self.assertEqual(TradingAccount.objects.get().leverage, 100)
        self.assertIn("acct_error", self.client.session)
        send.assert_called_once()

    @patch("simulator.tasks.send_email_async.delay")
    def test_real_ignores_demo_fields(self, send):
        from .test_account_products_flow import _make_product
        real = _make_product(code="standard-doc", max_leverage=50)
        wallet = make_wallet(self.user, initial_balance=Decimal("2000"))
        self.client.post("/accounts/create/", {
            "product_id": real.pk, "amount": "100", "demo_initial_balance": "15000",
            "demo_leverage": "500",
        })
        account = TradingAccount.objects.get()
        self.assertEqual((account.leverage, account.leverage_snapshot), (50, 50))
        self.assertEqual(account.account_type, "STANDARD")
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance, Decimal("1900"))

    @override_settings(SITE_URL="https://moneybrokersglobal.com",
                       CHARTS_BASE_URL="https://charts.moneybrokersglobal.com",
                       EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                       TRADING_2FA_REQUIRED=True, TRADING_EMAIL_CODE=False)
    def test_free_signup_notice_and_protected_charts(self):
        from django.core import mail
        from django.urls import reverse
        from simulator.tasks import send_email_async
        from .test_register_clean import _VALID_REGISTER
        self.client.logout()
        with patch("simulator.tasks.send_email_async.delay", side_effect=send_email_async.run):
            self.client.post("/register/", _VALID_REGISTER)
            form = self.client.get("/accounts/open/")
            self.assertContains(form, 'type="radio" name="demo_leverage"', count=5)
            self.assertContains(form, 'min="1000" max="100000"')
            payload = dict(opening_id=str(form.context["demo_opening_id"]))
            response = self.open(self.products[0], leverage="400", **payload)
            self.open(self.products[0], leverage="400", **payload)
        account = TradingAccount.objects.get()
        self.assertFalse(account.user.email_verification.verified)
        sent = [m for m in mail.outbox if 'Tu cuenta Demo' in m.subject]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].to, [_VALID_REGISTER["email"]])
        self.assertEqual(response.url, reverse("simulator:dashboard_v2_account", args=[account.pk]))
        for item in ("5200.25", "1:400", "https://moneybrokersglobal.com/accounts/",
                     f"https://charts.moneybrokersglobal.com/dashboard/v2/{account.pk}/"):
            self.assertIn(item, sent[0].body)
            self.assertIn(item, sent[0].alternatives[0][0])
        self.assertRedirects(self.client.get(response.url), reverse("simulator:trading_unlock"),
                             fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse("simulator:trading_unlock")),
                            reverse("simulator:totp_setup"))

    @patch("simulator.tasks.send_email_async.delay")
    def test_own_demo_loads_desktop_and_mobile(self, send):
        url = self.open(self.products[1], amount="100000", leverage="300").url
        account = TradingAccount.objects.get()
        for ua, template in (("Desktop", "desktop_v2"), ("iPhone", "mobile"), ("Android Mobile", "mobile")):
            page = self.client.get(url, HTTP_USER_AGENT=ua)
            self.assertTemplateUsed(page, f"simulator/trade/{template}.html")
            self.assertEqual(page.context["account_id"], account.pk)
            self.assertEqual(page.context["account"].leverage, 300)
