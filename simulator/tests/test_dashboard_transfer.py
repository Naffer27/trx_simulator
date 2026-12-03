"""Dashboard: wallet aparte + transferencia Desde -> A (wallet <-> cuenta real)."""
from decimal import Decimal

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from simulator import dashboard_transfer as dt
from simulator.models import InternalTransfer, LedgerEntry, TradingAccount, WalletTransaction
from simulator.tests.factories import make_account, make_user
from simulator.wallet_ledger import credit_wallet, get_or_create_wallet

D = Decimal


class _Acc:
    def __init__(self, id, account_type, balance):
        self.id, self.account_type, self.balance = id, account_type, balance


class ParseAndDirectionTests(SimpleTestCase):
    def test_parse(self):
        self.assertEqual(dt.parse_endpoint("wallet"), ("wallet", None))
        self.assertEqual(dt.parse_endpoint("acc:12"), ("account", 12))
        for bad in ("", None, "acc:", "acc:x", "acc:-1", "wallet2", "12"):
            self.assertIsNone(dt.parse_endpoint(bad), bad)

    def test_direction_errors(self):
        w, a, b = ("wallet", None), ("account", 1), ("account", 2)
        self.assertIsNone(dt.direction_error(w, a))
        self.assertIsNone(dt.direction_error(a, w))
        self.assertIsNotNone(dt.direction_error(w, w))
        self.assertIsNotNone(dt.direction_error(a, a))
        self.assertIsNotNone(dt.direction_error(a, b))
        self.assertIsNotNone(dt.direction_error(None, a))

    def test_options_only_real_accounts_wallet_first(self):
        o = dt.transfer_options(D("5"), [_Acc(1, "DEMO", D("9")), _Acc(2, "ECN", D("3")),
                                         _Acc(3, "CHALLENGE", D("1")), _Acc(4, "STANDARD", D("2"))])
        self.assertEqual([x["value"] for x in o], ["wallet", "acc:2", "acc:4"])


class TransferViewTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.ecn = make_account(self.user, account_type="ECN", balance=D("50"))
        self.demo = make_account(self.user, account_type="DEMO", balance=D("100000"))
        self.wallet, _ = get_or_create_wallet(self.user)
        credit_wallet(self.wallet.id, D("100"), WalletTransaction.TX_DEPOSIT)
        self.client.force_login(self.user)
        self.url = reverse("simulator:transfer_funds")

    def _post(self, **data):
        return self.client.post(self.url, data)

    def _wallet(self):
        self.wallet.refresh_from_db()
        return self.wallet.available_balance

    def _acc(self, a):
        a.refresh_from_db()
        return a.balance

    def test_wallet_to_account_moves_money(self):
        r = self._post(**{"from": "wallet", "to": f"acc:{self.ecn.id}", "amount": "10"})
        self.assertRedirects(r, reverse("simulator:home"), fetch_redirect_response=False)
        self.assertEqual(self._wallet(), D("90"))
        self.assertEqual(self._acc(self.ecn), D("60"))
        self.assertTrue(LedgerEntry.objects.filter(account=self.ecn, event_type=LedgerEntry.EV_DEPOSIT).exists())
        self.assertEqual(InternalTransfer.objects.filter(status=InternalTransfer.ST_COMPLETED).count(), 1)
        self.assertIn("Wallet", self.client.session["acct_success"])

    def test_account_to_wallet_moves_money(self):
        r = self._post(**{"from": f"acc:{self.ecn.id}", "to": "wallet", "amount": "20"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self._wallet(), D("120"))
        self.assertEqual(self._acc(self.ecn), D("30"))

    def test_account_to_account_is_rejected(self):
        other = make_account(self.user, account_type="STANDARD", balance=D("5"))
        self._post(**{"from": f"acc:{self.ecn.id}", "to": f"acc:{other.id}", "amount": "10"})
        self.assertEqual(self._acc(self.ecn), D("50"))
        self.assertEqual(self._acc(other), D("5"))
        self.assertIn("acct_error", self.client.session)

    def test_demo_account_cannot_receive_real_money(self):
        self._post(**{"from": "wallet", "to": f"acc:{self.demo.id}", "amount": "10"})
        self.assertEqual(self._wallet(), D("100"))
        self.assertEqual(self._acc(self.demo), D("100000"))
        self.assertIn("acct_error", self.client.session)

    def test_insufficient_wallet_changes_nothing(self):
        self._post(**{"from": "wallet", "to": f"acc:{self.ecn.id}", "amount": "500"})
        self.assertEqual(self._wallet(), D("100"))
        self.assertEqual(self._acc(self.ecn), D("50"))
        self.assertIn("acct_error", self.client.session)

    def test_cannot_overdraw_account(self):
        self._post(**{"from": f"acc:{self.ecn.id}", "to": "wallet", "amount": "999"})
        self.assertEqual(self._acc(self.ecn), D("50"))
        self.assertEqual(self._wallet(), D("100"))

    def test_invalid_amounts(self):
        for bad in ("", "0", "0.5", "-5", "abc"):
            self._post(**{"from": "wallet", "to": f"acc:{self.ecn.id}", "amount": bad})
        self.assertEqual(self._wallet(), D("100"))
        self.assertEqual(self._acc(self.ecn), D("50"))

    def test_other_users_account_is_refused(self):
        stranger = make_account(make_user(), account_type="ECN", balance=D("7"))
        self._post(**{"from": "wallet", "to": f"acc:{stranger.id}", "amount": "10"})
        self.assertEqual(self._wallet(), D("100"))
        self.assertEqual(self._acc(stranger), D("7"))

    def test_get_does_nothing(self):
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self._wallet(), D("100"))

    def test_requires_login(self):
        self.client.logout()
        r = self.client.post(self.url, {"from": "wallet", "to": f"acc:{self.ecn.id}", "amount": "10"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self._acc(self.ecn), D("50"))


class HomeTransferUiTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.ecn = make_account(self.user, account_type="ECN", balance=D("2.18"))
        self.client.force_login(self.user)

    def test_form_and_wallet_strip_render(self):
        r = self.client.get(reverse("simulator:home"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'id="hx-xfer"')
        self.assertContains(r, reverse("simulator:transfer_funds"))
        self.assertContains(r, "Balance de la wallet")
        self.assertContains(r, 'value="wallet"')
        self.assertContains(r, 'value="acc:%d"' % self.ecn.id)

    def test_no_form_without_real_accounts(self):
        TradingAccount.objects.filter(pk=self.ecn.pk).delete()
        make_account(self.user, account_type="DEMO", balance=D("100000"))
        r = self.client.get(reverse("simulator:home"))
        self.assertNotContains(r, 'id="hx-xfer"')

    def test_flash_shown_once(self):
        s = self.client.session
        s["acct_error"] = "Saldo insuficiente para esa transferencia."
        s.save()
        self.assertContains(self.client.get(reverse("simulator:home")), "Saldo insuficiente")
        self.assertNotContains(self.client.get(reverse("simulator:home")), "Saldo insuficiente")
