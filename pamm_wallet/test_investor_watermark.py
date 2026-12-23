from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse

from simulator.models import BrokerLedger, PammSuccessFee, WalletTransaction
from simulator.wallet_ledger import reconcile_wallet
from . import gold_settlement, payments, services, watermarks
from .models import Pool
from .persistent import ROLES
from .rehearsal import seed


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class InvestorWatermarkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.other, cls.users = seed(dict.fromkeys(ROLES, "ensayo"))
        cls.a = cls.users["inversor-a"]
        cls.pool = Pool.objects.create(name="Atlas FX", strategy_key="atlas", execution_account="hwm-prueba",
                                       master=cls.users["master"].wallet)
        cls.pool.members.add(cls.a.wallet, cls.users["inversor-b"].wallet)

    def rate(self, percent):
        return PammSuccessFee.objects.create(strategy="atlas", percent=percent, author=self.users["revisor"])

    def subscribe(self, cash, rate):
        payments.submit(self.a, "deposit", cash, uuid4())
        return services.request_movement(self.pool.pk, self.a, self.pool.next_period, "aporte", cash,
                                         uuid4(), accepted_version=rate.pk)

    def close(self, gross):
        n = self.pool.next_period
        services.prepare(self.pool.pk, self.users["operador"], n, gross, gross)
        period = services.approve(self.pool.pk, self.users["revisor"], n)
        self.pool.refresh_from_db()
        return period

    def proof(self, period):
        return period.statement["investors"][str(self.a.wallet.pk)]

    def test_two_rates_after_loss_html_ledger_and_replay(self):
        self.pool.master_contracts.create(master=self.pool.master, share_percent=50, from_period=1,
            reference="Contrato de ensayo", author=self.users["revisor"])
        self.subscribe(10000, self.rate(50))
        self.close(0)
        self.subscribe(2000, self.rate(30))
        trough = self.proof(self.close(8000))
        self.assertEqual((Fraction(trough["peak"]), trough["value"]), (12000, "10000.00"))
        recovery = self.proof(self.close(11000))
        self.assertEqual((recovery["value"], Fraction(recovery["peak"]), Decimal(recovery["fee"])),
                         ("11000.00", 12000, 0))
        self.assertEqual(Decimal(self.proof(self.close(12000))["fee"]), 0)
        paid = self.close(13000)
        r = self.proof(paid)
        self.assertEqual((r["gross"], Fraction(r["opening_peak"]), Decimal(r["fee"]), r["value"], Fraction(r["peak"])),
                         ("13000.00", 12000, 460, "12540.00", 12540))
        self.assertEqual([(Fraction(p["rate"]), Fraction(p["base"]), Decimal(p["fee"])) for p in r["parts"]],
                         [(50, 800, 400), (30, 200, 60)])
        self.assertEqual((paid.fee_entry.amount, paid.broker_fee_entry.amount), (230, 230))
        self.assertEqual(paid.broker_fee_entry.meta["period"], paid.pk)
        self.assertTrue(reconcile_wallet(self.pool.master_id)["ok"])
        self.assertTrue(reconcile_wallet(self.a.wallet.pk)["ok"])
        self.assertEqual(self.a.wallet.transactions.filter(note__contains="comisión").count(), 0)
        counts = (WalletTransaction.objects.count(), BrokerLedger.objects.count())
        services.approve(self.pool.pk, self.users["revisor"], paid.number)
        self.assertEqual((WalletTransaction.objects.count(), BrokerLedger.objects.count()), counts)
        self.client.force_login(self.a)
        personal = self.client.get(reverse("inversion", args=[self.pool.pk]))
        for value in ("$460,00", "$400,00", "$60,00", "$12.540,00", "$12.000,00"):
            self.assertContains(personal, value)
        self.assertEqual(self.client.get(reverse("pamm_fee_ledger", args=[self.pool.pk])).status_code, 403)
        self.client.force_login(self.users["inversor-b"])
        self.assertNotContains(self.client.get(reverse("inversion", args=[self.pool.pk])), "$460,00")
        self.client.force_login(self.users["operador"])
        self.assertContains(self.client.get(reverse("ops", args=[self.pool.pk])), "$460,00")
        ledger = self.client.get(reverse("pamm_fee_ledger", args=[self.pool.pk]))
        entry = next(e for e in ledger.context["entries"] if e["period"].pk == paid.pk)
        self.assertEqual((entry["fee"], entry["master"], entry["broker"], entry["difference"]), (460,230,230,0))
        self.assertEqual(Decimal(self.proof(self.close(12540))["fee"]), 0)
        self.assertEqual((WalletTransaction.objects.count(), BrokerLedger.objects.count()), counts)

    def test_each_investor_sees_only_their_own_signed_receipt(self):
        b = self.users["inversor-b"]
        self.subscribe(4000, self.rate(50))
        second_rate = self.rate(30)
        payments.submit(b, "deposit", 2000, uuid4())
        services.request_movement(self.pool.pk, b, self.pool.next_period, "aporte", 2000,
                                  uuid4(), accepted_version=second_rate.pk)
        self.close(0)
        signed = self.close(6600)
        for user, fee, peak, other_fee, other_peak in (
            (self.a, "$200,00", "$4.200,00", "$60,00", "$2.140,00"),
            (b, "$60,00", "$2.140,00", "$200,00", "$4.200,00"),
        ):
            with self.subTest(investor=user.username):
                self.client.force_login(user)
                view = self.client.get(reverse("inversion", args=[self.pool.pk]))
                self.assertContains(view, f"Período {signed.number} · Comisión {fee}")
                self.assertContains(view, f"<dt>Máximo único por inversor</dt><dd>{peak}</dd>")
                self.assertNotContains(view, f"Período {signed.number} · Comisión {other_fee}")
                self.assertNotContains(view, other_peak)
                self.assertTrue(all(m.wallet.user_id == user.pk for m in view.context["movements"]))
                self.assertTrue(all(t.wallet.user_id == user.pk for t in view.context["entries"]))
                for name in ("ops", "pamm_fee_ledger"):
                    self.assertEqual(self.client.get(reverse(name, args=[self.pool.pk])).status_code, 403)

    def test_individual_share_uses_only_units_in_the_last_signed_close(self):
        b = self.users["inversor-b"]
        url = reverse("inversion", args=[self.pool.pk])
        self.client.force_login(self.a)
        self.assertContains(self.client.get(url), "Pendiente del primer cierre")
        rate = self.rate(30)
        self.subscribe(400, rate)
        self.subscribe(600, rate)
        payments.submit(b, "deposit", 3000, uuid4())
        services.request_movement(self.pool.pk, b, 1, "aporte", 3000, uuid4(), accepted_version=rate.pk)
        self.close(0)

        def verify(user, other, share, other_share, value, other_value, period):
            self.client.force_login(user)
            response = self.client.get(url, {"wallet_id": other.wallet.pk})
            self.assertContains(response, "Participación individual")
            self.assertContains(response, f"<strong>{share} %</strong>")
            self.assertContains(response, f"Del fondo al último cierre firmado · Período {period}")
            self.assertContains(response, value)
            self.assertNotContains(response, f"<strong>{other_share} %</strong>")
            self.assertNotContains(response, other_value)
            self.assertNotContains(response, other.username)
            self.assertTrue(all(m.wallet_id == user.wallet.pk for m in response.context["movements"]))
            self.assertTrue(all(t.wallet_id == user.wallet.pk for t in response.context["entries"]))

        verify(self.a, b, "25,00", "75,00", "$1.000,00", "$3.000,00", 1)
        verify(b, self.a, "75,00", "25,00", "$3.000,00", "$1.000,00", 1)
        self.subscribe(500, rate)
        services.request_movement(self.pool.pk, b, 2, "rescate", 75, uuid4())
        services.prepare(self.pool.pk, self.users["operador"], 2, 4000, 4000)
        verify(self.a, b, "25,00", "75,00", "$1.000,00", "$3.000,00", 1)
        verify(b, self.a, "75,00", "25,00", "$3.000,00", "$1.000,00", 1)
        services.approve(self.pool.pk, self.users["revisor"], 2)
        verify(self.a, b, "66,67", "33,33", "$1.500,00", "$750,00", 2)
        verify(b, self.a, "33,33", "66,67", "$750,00", "$1.500,00", 2)

        self.pool.refresh_from_db()
        services.request_movement(self.pool.pk, self.a, 3, "rescate", 100, uuid4())
        self.close(2250)
        for user, share in ((self.a, "0,00"), (b, "100,00")):
            self.client.force_login(user)
            self.assertContains(self.client.get(url), f"<strong>{share} %</strong>")
        services.request_movement(self.pool.pk, b, 4, "rescate", 100, uuid4())
        self.close(750)
        self.assertContains(self.client.get(url), "Sin unidades en el fondo")

    def test_new_cash_at_high_and_partial_exit(self):
        self.subscribe(6100, self.rate(50))
        self.close(0)
        self.subscribe(2000, self.rate(30))
        self.close(6100)
        earned = self.proof(self.close(8910))
        self.assertEqual([Decimal(v["fee"]) for v in earned["parts"]], [305,60])
        self.assertEqual((earned["value"], Fraction(earned["peak"])), ("8545.00",8545))
        services.request_movement(self.pool.pk,self.a,self.pool.next_period,"rescate",50,uuid4())
        half = self.proof(self.close(8545))
        self.assertEqual((half["value"],Fraction(half["peak"]),Decimal(half["fee"])),
                         ("4272.50",Fraction("4272.50"),0))

    def test_full_redemption_and_reentry_start_a_new_peak_and_preserve_receipts(self):
        self.subscribe(2000, self.rate(50))
        self.close(0)
        self.subscribe(1000, self.rate(30))
        self.close(2000)
        profitable = self.close(3300)
        original = self.proof(profitable)
        self.assertEqual((original["value"], original["fee"]), ("3170.00", "130.00"))

        wallet = self.a.wallet
        wallet.refresh_from_db()
        cash_before = wallet.available_balance
        exit_period = self.pool.next_period
        exit_key = uuid4()
        exit_request = services.request_movement(self.pool.pk, self.a, exit_period, "rescate", 100, exit_key)
        exited = self.close(3170)
        zero = self.proof(exited)
        self.assertEqual((Fraction(zero["opening_peak"]), Fraction(zero["peak"]), zero["value"], zero["fee"]),
                         (3170, 0, "0.00", "0.00"))
        self.assertFalse(self.pool.lots.filter(wallet=wallet).exists())

        self.assertEqual(services.request_movement(self.pool.pk, self.a, exit_period, "rescate", 100, exit_key), exit_request)
        services.approve(self.pool.pk, self.users["revisor"], exit_period)
        wallet.refresh_from_db()
        exit_request.refresh_from_db()
        self.assertEqual(exit_request.entry.amount, 3170)
        self.assertEqual(wallet.available_balance, cash_before + 3170)
        self.assertEqual(wallet.transactions.filter(note=exit_request.entry.note).count(), 1)

        new_rate = self.rate(25)
        key = uuid4()
        reentry_period = self.pool.next_period

        def request_reentry():
            return services.request_movement(self.pool.pk, self.a, reentry_period, "aporte", 1000, key,
                                             accepted_version=new_rate.pk)

        subscription = request_reentry()
        reentered = self.close(0)
        self.assertEqual(request_reentry(), subscription)
        services.approve(self.pool.pk, self.users["revisor"], reentry_period)
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance, cash_before + 2170)
        self.assertEqual(self.pool.lots.get(wallet=wallet).fee_version_id, new_rate.pk)
        new = self.proof(reentered)
        self.assertEqual((Fraction(new["opening_peak"]), Fraction(new["peak"]), Decimal(new["value"]), Decimal(new["fee"])),
                         (0, 1000, 1000, 0))
        self.assertTrue(reconcile_wallet(wallet.pk)["ok"])
        # Earning more than the new peak, but less than the old one, uses only the new tariff.
        earned = self.proof(self.close(1100))
        self.assertEqual([(part["rate"], part["fee"]) for part in earned["parts"]], [("25.00", "25.00")])
        self.assertEqual((earned["value"], Fraction(earned["peak"])), ("1075.00", 1075))
        profitable.refresh_from_db()
        self.assertEqual(self.proof(profitable), original)

    def test_earlier_floating_gain_stays_with_the_vintage_that_earned_it(self):
        self.subscribe(10000, self.rate(50))
        self.close(0)
        second = self.subscribe(2000, self.rate(30))
        opened = gold_settlement.open_statement(self.pool,Decimal(11000),Decimal(11000),[second])
        before, new = opened["lots"][0], opened["subscriptions"][0]
        rows = [SimpleNamespace(wallet_id=self.a.wallet.pk,high_water=r["high"]) for r in (before,new)]
        counts = [Fraction(r["units"]) for r in (before,new)]
        self.assertEqual(sum(n*Fraction(row.high_water) for n,row in zip(counts,rows)),12000)
        self.assertEqual(watermarks.fee_bases(rows,counts,110,110,shared=True),[1000,0])
        self.assertEqual(watermarks.fee_bases(rows,counts,105,110,shared=True),[Fraction(4500,11),0])
        self.assertEqual(watermarks.fee_bases(rows,counts,121,110,shared=True),[2100,200])

    def test_admin_switch_takes_effect_after_an_accepted_movement(self):
        self.subscribe(10000,self.rate(50))
        url = reverse("local_risk:strategy", args=[self.pool.pk])
        data = {"action":"maximo", "hwm-period":2, "hwm-previous":0, "hwm-mode":"lot"}
        self.client.force_login(self.a)
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.assertFalse(self.pool.watermark_rules.exists())
        self.client.force_login(self.users["revisor"])
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.assertTrue(watermarks.investor_method(self.pool))
        self.assertEqual(self.close(0).statement["hwm_method"],"investor")
        self.assertFalse(watermarks.investor_method(self.pool))
        self.assertNotIn("hwm_method",self.close(10000).statement)

    def test_preexisting_draft_and_other_strategies_keep_their_method(self):
        with override_settings(PAMM_INVESTOR_HWM_STRATEGIES=()):
            self.subscribe(10000,self.rate(50))
            self.close(0)
            draft = services.prepare(self.pool.pk,self.users["operador"],2,9000,9000)
        self.assertNotIn("hwm_method",draft.statement)
        self.assertFalse(watermarks.investor_method(self.pool))
        services.approve(self.pool.pk,self.users["revisor"],2)
        self.pool.refresh_from_db()
        self.assertTrue(watermarks.investor_method(self.pool))
        self.other.strategy_key="oro"
        self.other.save(update_fields=["strategy_key"])
        self.assertFalse(watermarks.investor_method(self.other))


from . import test_redemption_pricing as pricing_tests


class FixedQuoteInvestorMarkTests(pricing_tests.GoldPortalCase):
    config = pricing_tests.RedemptionPricingTests.config
    mark = pricing_tests.RedemptionPricingTests.mark
    redeem = pricing_tests.RedemptionPricingTests.redeem

    def test_signed_receipt_includes_fixed_redemption_and_only_the_retained_peak(self):
        # PostgreSQL does not rewind sequences on a test rollback.
        self.enterContext(override_settings(PAMM_INVESTOR_HWM_STRATEGIES=(self.pool.fee_strategy,)))
        self.config("request")
        self.mark(2200,"oro-ensayo")
        self.redeem("request")
        quote = self.pool.movements.get(kind="rescate").redemption_quote
        self.assertEqual(quote["hwm_method"],"investor")
        self.mark(1950,"oro-corte")
        self.prepare(2)
        self.approve(2)
        self.approve(2)
        signed = self.pool.periods.get(number=2).statement
        mark = signed["investors"][str(self.wallets["inversor-a"].pk)]
        self.assertEqual(Fraction(mark["peak"]),4000)
        self.assertEqual(Decimal(mark["fee"]),Decimal(quote["fee"]))
        self.assertEqual(sum(Fraction(p["base"]) for p in mark["parts"]),
                         sum(Fraction(p["fee_base"]) for p in quote["parts"]))
        self.assertEqual(sum(Decimal(c["gross"]) for c in signed["investors"].values()),Decimal(signed["gross"]))
