"""Dashboard "Balance total real": wallet + real accounts; demo/challenge excluded."""
from decimal import Decimal

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from simulator.dashboard_balance import build_real_balance, group_accounts
from simulator.models import TradingAccount, WalletTransaction
from simulator.tests.factories import make_account, make_user
from simulator.wallet_ledger import credit_wallet, get_or_create_wallet

D = Decimal


class _Acc:
    def __init__(self, id, account_type, balance):
        self.id, self.account_type, self.balance = id, account_type, balance


class BuildRealBalanceTests(SimpleTestCase):
    def test_sums_wallet_and_real_accounts_only(self):
        r = build_real_balance(D("10"), [_Acc(1, "ECN", D("2.18")), _Acc(2, "DEMO", D("100000")),
                                         _Acc(3, "CHALLENGE", D("10000")), _Acc(4, "STANDARD", D("5"))])
        self.assertEqual(r["total"], D("17.18"))
        self.assertEqual(r["accounts_total"], D("7.18"))
        self.assertEqual([a["id"] for a in r["real_accounts"]], [1, 4])
        self.assertEqual(r["virtual_count"], 2)

    def test_handles_none_values(self):
        r = build_real_balance(None, [_Acc(1, "ECN", None)])
        self.assertEqual(r["total"], D("0"))

    def test_only_demo_gives_zero_total(self):
        r = build_real_balance(D("0"), [_Acc(1, "DEMO", D("100000"))])
        self.assertEqual(r["total"], D("0"))
        self.assertEqual(r["real_accounts"], [])


class GroupAccountsTests(SimpleTestCase):
    def test_splits_real_and_other(self):
        g = group_accounts([_Acc(1, "ECN", D("1")), _Acc(2, "DEMO", D("1")), _Acc(3, "DEMO", D("1"))])
        self.assertEqual([a.id for a in g["real"]], [1])
        self.assertEqual([a.id for a in g["other"]], [2, 3])
        self.assertEqual(g["other_label"], "Demo")

    def test_label_mentions_challenge_when_present(self):
        g = group_accounts([_Acc(1, "DEMO", D("1")), _Acc(2, "CHALLENGE", D("1"))])
        self.assertEqual(g["other_label"], "Demo y challenge")

    def test_no_accounts(self):
        g = group_accounts([])
        self.assertEqual((g["real"], g["other"]), ([], []))


class HomeRealBalanceTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.ecn = make_account(self.user, account_type="ECN", tier=None, balance=D("2.18"))
        make_account(self.user, account_type="DEMO", tier=None, balance=D("100000"))
        wallet, _ = get_or_create_wallet(self.user)
        credit_wallet(wallet.id, D("10"), WalletTransaction.TX_DEPOSIT, note="test")
        self.client.force_login(self.user)

    def test_card_shows_total_and_excludes_demo(self):
        r = self.client.get(reverse("simulator:home"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["real_balance"]["total"], D("12.18"))
        self.assertContains(r, "Balance total real")
        self.assertContains(r, "$12.18")
        self.assertContains(r, "Las cuentas demo y challenge no suman")

    def test_hero_names_the_account(self):
        r = self.client.get(reverse("simulator:home"))
        self.assertContains(r, "Balance de la cuenta #%d" % r.context["account"].id)

    def test_english(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        r = self.client.get(reverse("simulator:home"))
        self.assertContains(r, "Total real balance")
        self.assertContains(r, "Account balance #%d" % r.context["account"].id)

    def test_does_not_change_balances(self):
        before = (TradingAccount.objects.get(pk=self.ecn.pk).balance,
                  get_or_create_wallet(self.user)[0].available_balance)
        self.client.get(reverse("simulator:home"))
        after = (TradingAccount.objects.get(pk=self.ecn.pk).balance,
                 get_or_create_wallet(self.user)[0].available_balance)
        self.assertEqual(before, after)


class HomeAccountCardsTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.ecn = make_account(self.user, account_type="ECN", tier=None, balance=D("2.18"))
        self.demo = make_account(self.user, account_type="DEMO", tier=None, balance=D("100000"))
        self.client.force_login(self.user)

    def test_groups_and_cards_render(self):
        r = self.client.get(reverse("simulator:home"))
        self.assertContains(r, "Mis cuentas")
        self.assertContains(r, "Dinero tuyo")
        self.assertContains(r, "Práctica, no suma al total")
        self.assertTrue(b"$100,000.00" in r.content or b"$100000.00" in r.content)
        self.assertContains(r, "$2.18")

    def test_each_card_links_to_switch_account(self):
        r = self.client.get(reverse("simulator:home"))
        for acc in (self.ecn, self.demo):
            self.assertContains(r, reverse("simulator:switch_account", args=[acc.id]))
        self.assertContains(r, reverse("simulator:create_account"))

    def test_english(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        r = self.client.get(reverse("simulator:home"))
        self.assertContains(r, "Your money")
        self.assertContains(r, "Practice, not counted in the total")
