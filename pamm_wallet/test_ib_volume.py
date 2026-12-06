from datetime import timedelta
from fractions import Fraction
from unittest import SkipTest
from uuid import uuid4

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

if not apps.is_installed("pamm_wallet"):
    raise SkipTest("Requiere el portal de pruebas PAMM.")

from simulator.models import BrokerLedger, IBCommissionObligation, IBCommissionRule, Referral, ReferralAttribution, WalletTransaction
from .ib_volume import current_policy
from .models import IBVolumeFill, Pool
from .persistent import ROLES
from .rehearsal import seed


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class IBVolumePolicyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pool, cls.people = seed(dict.fromkeys(ROLES, "prueba"))
        # Only the test fixture changes ownership: 40 of 160 units belong to A.
        cls.pool.lots.filter(wallet=cls.people["inversor-a"].wallet).update(units="40")
        cls.pool.lots.filter(wallet=cls.people["inversor-b"].wallet).update(units="110")
        cls.ib = Referral.objects.create(user=get_user_model().objects.create_user("luis"), code="luis")
        ReferralAttribution.objects.create(referred_user=cls.people["inversor-a"], referral=cls.ib, source="session")

    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.people["revisor"])
        self.url = reverse("ib_settings", args=[self.pool.pk])
        self.venue = reverse("venue_rehearsal", args=[self.pool.pk])

    def post(self, url, **kwargs):
        self.client.get(url)
        kwargs["csrfmiddlewaretoken"] = self.client.cookies[settings.CSRF_COOKIE_NAME].value
        return self.client.post(url, kwargs)

    def rule(self, **kwargs):
        latest = self.pool.ib_policies.order_by("-pk").first()
        data = dict(previous=latest.pk if latest else 0, enabled="on", sides="both", fixed_rate="4.00",
                    funding="broker", reason="Ensayo del acuerdo")
        data.update(kwargs)
        return self.post(self.url, **data)

    def execute(self, scenario="ib_volume", action="preview"):
        return self.post(self.venue, period=2, revision=1, scenario=scenario, action=action)

    def test_access_csrf_and_zero_default(self):
        self.assertFalse(settings.PAMM_ENABLED)
        self.assertContains(self.client.get(self.url), "Apagada")
        self.assertEqual(self.client.post(self.url, {"enabled": "on"}).status_code, 403)
        for role in ("inversor-a", "master"):
            self.client.force_login(self.people[role])
            self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_login(self.people["operador"])
        self.assertNotContains(self.client.get(self.url), "Guardar nueva versión")
        self.assertEqual(self.rule().status_code, 403)
        self.assertEqual(self.execute().status_code, 200)
        self.assertFalse(IBVolumeFill.objects.exists())

    def test_partial_fill_changes_tariff_and_retry_preserves_history(self):
        balances = WalletTransaction.objects.count()
        self.assertEqual(self.rule(sides="open").status_code, 302)
        self.assertEqual(self.execute("partial_outage").status_code, 200)
        first = IBVolumeFill.objects.get()
        self.assertEqual(first.allocations[0]["share"], "1/4")
        self.assertEqual(Fraction(first.allocations[0]["amount"]), Fraction("0.40"))
        self.assertEqual(self.rule(fixed_rate="8", sides="open", funding="master").status_code, 302)
        for _ in range(2):
            self.assertEqual(self.execute("partial_outage", "reconnect").status_code, 200)
        first.refresh_from_db()
        second = IBVolumeFill.objects.exclude(pk=first.pk).get()
        self.assertEqual((first.policy.funding, second.policy.funding), ("broker", "master"))
        self.assertEqual(Fraction(second.allocations[0]["amount"]), Fraction("1.20"))
        self.assertEqual(Fraction(first.allocations[0]["amount"]), Fraction("0.40"))
        self.assertEqual(second.allocations[0]["ib_id"], self.ib.pk)
        self.assertContains(self.client.get(self.url), "luis")
        self.assertEqual(WalletTransaction.objects.count(), balances)
        self.assertFalse(IBCommissionObligation.objects.exists())
        self.assertFalse(BrokerLedger.objects.exists())

    def test_schedule_replace_disable_stale_edit_and_fund_isolation(self):
        now = timezone.now()
        self.assertEqual(self.rule().status_code, 302)
        self.assertEqual(self.rule(previous=0).status_code, 400)
        self.assertEqual(self.rule(effective_from=(now-timedelta(days=1)).isoformat()).status_code, 400)
        self.assertEqual(self.rule(fixed_rate="-1").status_code, 400)
        self.assertEqual(self.rule(fixed_rate="7", effective_from=(now+timedelta(days=1)).isoformat()).status_code, 302)
        self.assertEqual(current_policy(self.pool, timezone.now()).fixed_rate, 4)
        self.assertEqual(current_policy(self.pool, now+timedelta(days=2)).fixed_rate, 7)
        other = Pool.objects.create(name="Otro", master=self.pool.master, execution_account="otra-cuenta")
        self.assertIsNone(current_policy(other, timezone.now()))
        self.assertEqual(self.rule(enabled="").status_code, 302)
        self.assertFalse(current_policy(self.pool, now+timedelta(days=2)).enabled)
        self.assertEqual(self.pool.ib_policies.filter(replaced_by__isnull=False).count(), 1)
        self.assertEqual(self.execute().status_code, 200)
        self.assertFalse(IBVolumeFill.objects.exists())

    def test_locked_redemption_units_stop_earning_volume(self):
        self.assertEqual(self.rule().status_code, 302)
        wallet = self.people["inversor-a"].wallet
        self.pool.movements.create(wallet=wallet, period=2, key=uuid4(), kind="rescate", value=50,
                                   accepted_at=timezone.now(), redemption_quote={"parts": [{"units": "20"}]})
        self.execute()
        fill = IBVolumeFill.objects.first()
        self.assertEqual(fill.fund_units, "140")
        self.assertEqual(fill.allocations[0]["share"], "1/7")

    def test_existing_rate_and_duplicate_confirmation(self):
        rule = IBCommissionRule.objects.create(rule_type="PER_LOT", referral=self.ib, fixed_amount="6",
                                               effective_from=timezone.now()-timedelta(days=1))
        self.assertEqual(self.rule(fixed_rate="", sides="close").status_code, 302)
        for _ in range(5):
            self.assertEqual(self.execute("delayed_ack").status_code, 200)
        fill = IBVolumeFill.objects.get()
        self.assertEqual(fill.order.side, "sell")
        self.assertEqual(fill.allocations[0]["rule_id"], rule.pk)
        self.assertEqual(Fraction(fill.allocations[0]["amount"]), Fraction("1.50"))

    def test_no_deposit_or_wallet_charge_for_missing_rate(self):
        self.assertEqual(self.rule(fixed_rate="").status_code, 302)
        self.assertEqual(self.execute().status_code, 200)
        self.assertEqual(IBVolumeFill.objects.count(), 2)
        for fill in IBVolumeFill.objects.all():
            self.assertIsNone(fill.allocations[0]["amount"])
            self.assertEqual(fill.allocations[0]["issue"], "Sin tarifa vigente")

    def test_combines_two_investors_with_the_same_ib_and_excludes_master_capital(self):
        for name in ("inversor-b", "master"):
            ReferralAttribution.objects.create(referred_user=self.people[name], referral=self.ib, source="session")
        self.assertEqual(self.rule(sides="open").status_code, 302)
        for _ in range(2):
            self.assertEqual(self.execute().status_code, 200)
        fill = IBVolumeFill.objects.get()
        self.assertEqual(len(fill.allocations), 1)
        self.assertEqual(Fraction(fill.allocations[0]["lots"]), Fraction(150, 160))
        self.assertEqual(Fraction(fill.allocations[0]["amount"]), Fraction("3.75"))

    def test_two_ibs_preview_only_and_signed_close_still_reconciles(self):
        from decimal import Decimal
        second_ib = Referral.objects.create(user=get_user_model().objects.create_user("segundo-ib"), code="segundo")
        ReferralAttribution.objects.create(referred_user=self.people["inversor-b"], referral=second_ib, source="session")
        self.assertEqual(self.rule(sides="open", funding="master").status_code, 302)
        self.client.force_login(self.people["operador"])
        self.assertEqual(self.execute().status_code, 200)
        self.assertEqual(self.execute(action="prepare").status_code, 302)
        self.client.force_login(self.people["revisor"])
        resp = self.post(reverse("ops", args=[self.pool.pk]), action="approve", period=2, revision=1)
        self.assertEqual(resp.status_code, 302)
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.equity, 17300)
        self.assertEqual(self.pool.master.available_balance, Decimal("300.00"))
        fill = IBVolumeFill.objects.get()
        amounts = {item["ib_id"]: Fraction(item["amount"]) for item in fill.allocations}
        self.assertEqual(amounts, {self.ib.pk: Fraction(1), second_ib.pk: Fraction("2.75")})
