from decimal import Decimal
from urllib.parse import urlencode
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from simulator.models import BrokerLedger, OpsAdminProfile, OwnerRoot, PammSuccessFee, WalletTransaction
from simulator.wallet_ledger import get_or_create_wallet, reconcile_wallet
from . import payments
from .models import Pool


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ProfitSharingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user("titular", is_staff=True)
        cls.operator = users.create_user("operador", is_staff=True)
        cls.reviewer = users.create_user("revisor", is_staff=True)
        OwnerRoot.objects.create(user=cls.owner, established_by="Ensayo")
        OpsAdminProfile.objects.create(user=cls.operator, assigned_by=cls.owner)
        cls.reviewer.user_permissions.add(Permission.objects.get(content_type__app_label="pamm_wallet", codename="review_pamm_close"))
        cls.cases = []
        for suffix, trader_name in (("a", "Ana"), ("b", "Luis")):
            trader = users.create_user(trader_name)
            client = users.create_user("inversor-" + suffix)
            master_wallet, _ = get_or_create_wallet(trader)
            client_wallet, _ = get_or_create_wallet(client)
            fund = Pool.objects.create(name="Atlas FX " + suffix, strategy_key="atlas", master=master_wallet,
                                       execution_account="cuenta-" + suffix)
            fund.members.add(client_wallet)
            cls.cases.append((fund, trader, client))

    def editor(self, fund, client):
        return reverse("local_risk:profit_sharing") + "?" + urlencode(
            {"trader": fund.master_id, "cuenta": fund.pk, "cliente": client.wallet.pk})

    def post_as(self, user, url, data, status=302):
        self.client.force_login(user)
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, status, response.content[:250])
        return response

    def client_rate(self, fund, client, percent, previous=0):
        self.post_as(self.owner, self.editor(fund, client), {
            "action": "cliente", "client-previous": previous, "client-percent": percent})
        return fund.client_fees.latest("pk")

    def contract(self, fund, client, percent, period=1, previous=0, status=302):
        self.post_as(self.owner, self.editor(fund, client), {
            "action": "contrato", "contract-previous": previous, "contract-percent": percent,
            "contract-reference": "Acuerdo " + fund.execution_account, "contract-from_period": period}, status)
        return fund.master_contracts.latest("pk")

    def subscription(self, fund, client, amount):
        self.client.force_login(client)
        url = reverse("aporte", args=[fund.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        data = {"action": "request", "value": amount, "period": fund.next_period, "key": str(uuid4()),
                "fee_version": page.context["fee_version"], "client_fee": page.context["client_fee"]}
        return url, data

    def prepare(self, fund, gross):
        self.post_as(self.operator, reverse("ops", args=[fund.pk]), {
            "action": "prepare", "period": fund.next_period, "gross": gross, "free_cash": gross})

    def approve(self, fund):
        url = reverse("ops", args=[fund.pk])
        data = {"action": "approve", "period": fund.next_period}
        self.post_as(self.operator, url, data, 403)
        self.post_as(self.reviewer, url, data)
        counts = (BrokerLedger.objects.count(), WalletTransaction.objects.count())
        self.post_as(self.reviewer, url, data)
        self.assertEqual((BrokerLedger.objects.count(), WalletTransaction.objects.count()), counts)
        period = fund.periods.get(number=fund.next_period)
        self.assertEqual((period.prepared_by, period.approved_by), (self.operator, self.reviewer))
        fund.refresh_from_db()
        return period

    def test_two_signed_accounts_net_capital_and_ledger(self):
        for (fund, trader, client), (rate, share, net, trader_fee, broker_fee) in zip(
                self.cases, [(30, 60, 10700, 180, 120), (25, 40, 10750, 100, 150)]):
            self.client_rate(fund, client, rate)
            agreed = self.contract(fund, client, share)
            payments.submit(client, "deposit", 10000, uuid4())
            url, data = self.subscription(fund, client, 10000)
            self.post_as(client, url, data)
            self.prepare(fund, 0)
            self.approve(fund)
            self.prepare(fund, 11000)
            self.client.force_login(self.reviewer)
            draft = self.client.get(reverse("ops", args=[fund.pk]))
            self.assertContains(draft, f"Contrato aplicado</dt><dd>#{agreed.pk}")
            self.assertContains(draft, "Confirmar con segunda firma")
            self.assertNotContains(draft, "Guardar versión del contrato")
            self.contract(fund, client, 15, period=2, previous=agreed.pk, status=400)
            self.contract(fund, client, 15, period=3, previous=agreed.pk)
            period = self.approve(fund)
            self.assertEqual(period.statement["contract"], agreed.pk)
            receipt = period.statement["investors"][str(client.wallet.pk)]
            self.assertEqual((Decimal(receipt["value"]), Decimal(receipt["fee"])), (net, trader_fee + broker_fee))
            self.assertEqual((period.fee_entry.wallet_id, period.fee_entry.amount), (trader.wallet.pk, trader_fee))
            self.assertEqual((period.broker_fee_entry.amount, period.broker_fee_entry.meta["pool"]), (broker_fee, fund.pk))
            self.assertEqual(fund.equity, net)
            self.assertTrue(reconcile_wallet(client.wallet.pk)["ok"])
            self.assertEqual(reconcile_wallet(trader.wallet.pk)["stored"], trader_fee)
            ledger = self.client.get(reverse("pamm_fee_ledger", args=[fund.pk]))
            posted = ledger.context["entries"][0]
            self.assertEqual((posted["master"], posted["broker"], posted["difference"]), (trader_fee, broker_fee, 0))
            self.client.force_login(client)
            mine = self.client.get(reverse("inversion", args=[fund.pk]))
            self.assertEqual(mine.context["value"], net)
            self.assertContains(mine, format(net, ",").replace(",", ".") + ",00")
            self.assertNotContains(mine, "Contrato aplicado")
        self.assertEqual(BrokerLedger.objects.filter(revenue_type=BrokerLedger.REV_PAMM_SUCCESS_FEE).count(), 2)

    def test_permissions_account_scope_and_effective_client_versions(self):
        fund, trader, client = self.cases[0]
        other, _, other_client = self.cases[1]
        editor = self.editor(fund, client)
        write = {"action": "cliente", "client-previous": 0, "client-percent": 30}
        for user in (self.operator, self.reviewer, trader, client):
            denied = self.post_as(user, editor, write)
            self.assertIn("/login/", denied.url)
        for user in (self.owner, self.operator, self.reviewer, trader, client):
            self.post_as(user, reverse("fee_settings", args=[fund.pk]),
                         {"action": "tarifa", "public-previous": 0, "public-percent": 90}, 403)
        self.assertFalse(PammSuccessFee.objects.exists())
        self.assertFalse(fund.client_fees.exists())
        self.post_as(self.owner, self.editor(fund, other_client), write, 404)
        wrong_trader = editor.replace(f"trader={fund.master_id}&", f"trader={other.master_id}&")
        self.post_as(self.owner, wrong_trader, write, 404)
        self.post_as(self.reviewer, reverse("ops", args=[fund.pk]), {
            "action": "prepare", "period": 1, "gross": 0, "free_cash": 0}, 403)
        other.members.add(client.wallet)
        rule = self.client_rate(fund, client, 30)
        url, old = self.subscription(fund, client, 100)
        _, other_terms = self.subscription(other, client, 100)
        self.assertEqual(other_terms["client_fee"], 0)
        payments.submit(client, "deposit", 200, uuid4())
        self.post_as(client, url, old)
        self.post_as(self.owner, editor, write, 400)
        self.client_rate(fund, client, "", previous=rule.pk)
        self.post_as(client, url, old)
        self.post_as(client, url, {**old, "key": uuid4()}, 400)
        url, general = self.subscription(fund, client, 100)
        self.post_as(client, url, general)
        self.prepare(fund, 0)
        self.approve(fund)
        self.assertEqual(sorted(lot.accepted_percent for lot in fund.lots.all()), [20, 30])
        self.prepare(fund, 220)
        signed = self.approve(fund)
        self.assertEqual(Decimal(signed.statement["fee"]), 5)

    def test_comparison_uses_effective_terms_and_matches_signed_split(self):
        for (fund, _, client), (rate, share, expected) in zip(
                self.cases, [(30, 60, (700, 180, 120)), (25, 40, (750, 100, 150))]):
            self.client_rate(fund, client, rate)
            current = self.contract(fund, client, share)
            self.contract(fund, client, 10, period=3, previous=current.pk)
            response = self.client.get(self.editor(fund, client))
            self.assertContains(response, "Reparto simulado por cuenta")
            row = response.context["preview"]
            self.assertEqual((row["net"], row["trader_fee"], row["broker_fee"]), expected)
            self.assertEqual(row["period"], 1)
        self.assertEqual(len(response.context["rows"]), 4)
        rule = fund.client_fees.latest("pk")
        self.client_rate(fund, client, "", previous=rule.pk)
        rows = self.client.get(self.editor(fund, client)).context["rows"]
        inherited = next(row for row in rows if row["selected"])
        self.assertEqual((inherited["rate"], inherited["net"]), (20, 800))
        self.assertEqual(len([row for row in rows if row["selected"]]), 1)
        response = self.client.get(reverse("local_risk:profit_sharing"), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["preview"]["wallet"])

    def test_admin_calculator_and_both_save_actions_are_owner_only(self):
        fund, trader, client = self.cases[0]
        staff = get_user_model().objects.create_user("admin-sin-titularidad", is_staff=True, is_superuser=True)
        url = self.editor(fund, client)
        for user in (self.operator, self.reviewer, trader, client, staff):
            self.client.force_login(user)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login/", response.url)
            for data in ({"action": "cliente", "client-percent": 60, "client-previous": 0},
                         {"action": "contrato", "contract-percent": 80, "contract-previous": 0,
                          "contract-from_period": 1, "contract-reference": "Contrato"}):
                response = self.client.post(url, data)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/login/", response.url)
        self.assertFalse(fund.master_contracts.exists())
        self.assertFalse(fund.client_fees.exists())
