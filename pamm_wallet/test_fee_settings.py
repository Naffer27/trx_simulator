from decimal import Decimal
from fractions import Fraction
from unittest.mock import patch
from uuid import uuid4

from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from simulator.models import BrokerLedger, PammSuccessFee, WalletTransaction
from simulator.pamm_demo_views import _render_preview
from . import payments, services
from .models import Pool
from .rehearsal import seed
from .gold_settlement import open_statement


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class FeeSettingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pool, cls.users = seed(dict.fromkeys(("inversor-a","inversor-b","inversor-c","master","operador","revisor"), "ensayo"))

    def config(self, action, percent, previous=0, actor="revisor", strategy="atlas"):
        self.client.force_login(self.users[actor])
        prefix = "public" if action == "tarifa" else "contract"
        data = {"action": action, prefix+"-previous": previous, prefix+"-percent": percent}
        if action == "contrato":
            data["contract-reference"] = "Contrato de prueba"
        account = self.pool
        if strategy != account.fee_strategy:
            account, _ = Pool.objects.get_or_create(strategy_key=strategy, defaults={
                "name": strategy, "execution_account": "ensayo-" + strategy, "master": self.pool.master})
        route = "local_risk:strategy" if actor == "revisor" else "fee_settings"
        return self.client.post(reverse(route, args=[account.pk]), data)

    def test_public_cards_and_internal_privacy(self):
        for who in ("inversor-a", "master", "operador"):
            self.assertEqual(self.config("tarifa", 35, actor=who).status_code, 403)
        self.assertEqual(self.config("tarifa", "12.75", strategy="oro").status_code, 302)
        self.assertEqual(self.config("contrato", "68.25").status_code, 302)
        self.assertEqual(self.config("tarifa", 101).status_code, 400)
        for strategy, expected in [("atlas","20"), ("oro","12.75"), ("cripto","20")]:
            req = RequestFactory().get("/pamm/adelanto/")
            with patch("simulator.pamm_demo_views.render", side_effect=lambda r,t,ctx:ctx):
                ctx = _render_preview(req, "explorar", strategy, set())
            self.assertEqual(ctx["fee_pct"], Decimal(expected))
            self.assertFalse("master_share" in ctx)
            self.assertEqual(ctx["close"].pool + ctx["close"].master_wallet, ctx["close"].gross)
        self.client.force_login(self.users["inversor-a"])
        self.assertEqual(self.client.get(reverse("fee_settings", args=[self.pool.pk])).status_code, 403)
        self.assertNotContains(self.client.get(reverse("inversion", args=[self.pool.pk])), "68,25")

    def test_two_vintages_partial_redemption_contract_change_and_retry(self):
        pool, a = self.pool, self.users["inversor-a"]
        self.assertEqual(self.config("tarifa", 15).status_code, 302)
        policy = PammSuccessFee.current("atlas")
        self.assertEqual(self.config("contrato", 75).status_code, 302)
        contract = pool.master_contracts.get()
        payments.submit(a, "deposit", 1000, uuid4())
        move_key = uuid4()
        self.client.force_login(a)
        url = reverse("inversion", args=[pool.pk])
        data = dict(action="request", period=2, kind="aporte", value=1000, key=move_key, fee_version=0)
        self.assertContains(self.client.post(url, data), "Revisa la tarifa", status_code=400)
        a.wallet.refresh_from_db()
        self.assertEqual(a.wallet.available_balance, 1000)
        data["fee_version"] = policy.pk
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.config("tarifa", 12, policy.pk).status_code, 302)
        self.client.force_login(a)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        services.prepare(pool.pk, self.users["operador"], 2, 16000, 16000)
        services.approve(pool.pk, self.users["revisor"], 2)
        pool.refresh_from_db()
        self.assertEqual(pool.lots.filter(wallet=a.wallet, high_water="100").count(), 2)
        m = services.request_movement(pool.pk, a, 3, "rescate", 50, uuid4())
        marked = open_statement(pool, Decimal(18700), Decimal(18000), [m])
        self.assertEqual(Decimal(marked["fee"]), Decimal("107.50"))
        self.assertEqual(sum(Fraction(x["units"]) for x in marked["lots"] if x["wallet"]==a.wallet.pk), 55)
        p = services.prepare(pool.pk, self.users["operador"], 3, 18700, 18700)
        self.assertEqual(Decimal(p.statement["fee"]), 315)
        self.assertEqual(Decimal(p.statement["withdrawals"]), Decimal("5942.50"))
        self.assertEqual(self.config("contrato", 40, contract.pk).status_code, 302)
        self.assertEqual(pool.master_contracts.latest("pk").from_period, 4)
        signed = services.approve(pool.pk, self.users["revisor"], 3)
        services.approve(pool.pk, self.users["revisor"], 3)
        self.assertEqual(signed.fee_entry.amount, Decimal("236.25"))
        self.assertEqual(signed.broker_fee_entry.amount, Decimal("78.75"))
        self.assertEqual(BrokerLedger.objects.filter(revenue_type=BrokerLedger.REV_PAMM_SUCCESS_FEE).count(), 1)
        self.assertEqual(WalletTransaction.objects.filter(note__contains="comisión master").count(), 1)

    def test_zero_client_rate_and_entire_share_to_broker(self):
        self.assertEqual(self.config("tarifa", 0).status_code, 302)
        self.assertEqual(self.config("contrato", 0).status_code, 302)
        self.client.force_login(self.users["inversor-c"])
        version = PammSuccessFee.current("atlas")
        services.request_movement(self.pool.pk, self.users["inversor-c"], 2, "aporte", 100, uuid4(), accepted_version=version.pk)
        services.prepare(self.pool.pk, self.users["operador"], 2, 17600, 17600)
        p = services.approve(self.pool.pk, self.users["revisor"], 2)
        self.assertEqual(p.broker_fee_entry.amount, 300)
        self.assertIsNone(p.fee_entry)
        services.prepare(self.pool.pk, self.users["operador"], 3, 17400, 17400)
        unchanged = services.approve(self.pool.pk, self.users["revisor"], 3)
        self.assertIsNone(unchanged.broker_fee_entry)
