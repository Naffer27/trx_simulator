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
from django.test import TestCase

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
        for product, value in zip(self.products, ("50.00", "500000.25")):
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
        for value in ("", "0", "-5", "49.99", "100.001", "NaN", "10000000000.00"):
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
