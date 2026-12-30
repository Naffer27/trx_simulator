from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from simulator.models import PammSuccessFee
from . import payments, services
from .models import SubscriptionPolicy
from .persistent import ROLES
from .rehearsal import seed


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class StrategySheetTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pool, cls.users = seed(dict.fromkeys(ROLES, "ensayo"))

    def setUp(self):
        self.sheet = reverse("local_risk:strategy", args=[self.pool.pk])
        self.customer = reverse("inversion", args=[self.pool.pk])
        self.actor = self.users["inversor-a"]
        self.client.force_login(self.users["revisor"])
        self.assertContains(self.client.get(self.sheet), "Ficha de Atlas FX")
        self.assertEqual(self.client.post(self.sheet, {"action": "tarifa", "public-previous": 0,
                                                       "public-percent": "50"}).status_code, 302)
        self.old = PammSuccessFee.current("atlas")
        self.due = (timezone.now()+timedelta(days=1)).replace(second=0, microsecond=0)
        self.schedule = {"action": "programar", "schedule-previous": self.old.pk, "schedule-percent": "30",
                         "schedule-effective_at": self.due.strftime("%Y-%m-%dT%H:%M")}

    def gate(self, state, previous=0):
        self.client.force_login(self.users["revisor"])
        return self.client.post(self.sheet, {"action": "aportes", "gate-previous": previous, "gate-accepting": state})

    def test_pause_boundary_and_signed_lots(self):
        self.assertEqual(self.client.post(self.sheet, self.schedule).status_code, 302)
        future = PammSuccessFee.objects.get(percent=30)
        self.assertEqual(future.effective_at, self.due)
        payments.submit(self.actor, "deposit", 1000, uuid4())
        data = {"action": "request", "period": 2, "kind": "aporte", "value": 200, "key": uuid4(), "fee_version": self.old.pk}
        self.client.force_login(self.actor)
        with patch("django.utils.timezone.now", return_value=self.due-timedelta(seconds=1)):
            self.assertEqual(self.client.post(self.customer, data).status_code, 302)
        self.assertEqual(self.gate("paused").status_code, 302)
        gate = SubscriptionPolicy.current("atlas")
        self.assertTrue(SubscriptionPolicy.is_open("oro"))
        self.client.force_login(self.actor)
        with patch("django.utils.timezone.now", return_value=self.due):
            self.assertNotContains(self.client.get(self.customer), '<option value="aporte">')
            self.assertContains(self.client.post(self.customer, {**data, "key": uuid4()}),
                                "están pausados", status_code=400)
            self.assertEqual(self.client.post(self.customer, data).status_code, 302)
            self.assertEqual(self.client.post(self.customer, {**data, "kind": "rescate", "key": uuid4(), "value": 1}).status_code, 302)
            self.actor.wallet.refresh_from_db()
            self.assertEqual(self.actor.wallet.available_balance, 800)
            self.assertEqual(self.gate("open", gate.pk).status_code, 302)
            self.client.force_login(self.actor)
            second = {**data, "key": uuid4()}
            self.assertContains(self.client.post(self.customer, second), "Revisa la tarifa", status_code=400)
            second["fee_version"] = future.pk
            self.assertEqual(self.client.post(self.customer, second).status_code, 302)
            self.assertEqual(self.client.post(self.customer, second).status_code, 302)
        self.actor.wallet.refresh_from_db()
        self.assertEqual(self.actor.wallet.available_balance, 600)
        self.assertEqual(list(self.pool.movements.filter(period=2,kind="aporte").order_by("pk")
                              .values_list("fee_version__percent",flat=True)), [Decimal(50), Decimal(30)])
        # The two deposits were simulated tomorrow. Keep the ledger chronological.
        with patch("django.utils.timezone.now", return_value=self.due + timedelta(seconds=1)):
            services.prepare(self.pool.pk, self.users["operador"], 2, 16000, 16000)
            services.approve(self.pool.pk, self.users["revisor"], 2)
        self.assertEqual(set(self.pool.lots.filter(wallet=self.actor.wallet, fee_version__isnull=False)
                             .values_list("fee_version__percent", flat=True)), {Decimal(50), Decimal(30)})

    def test_withdraw_only_a_future_version_and_reschedule(self):
        self.client.post(self.sheet, self.schedule)
        first = PammSuccessFee.objects.get(percent=30)
        data = {"action": "retirar_programacion", "version": first.pk}
        self.assertEqual(self.client.post(self.sheet, data).status_code, 302)
        first.refresh_from_db()
        self.assertEqual(first.withdrawn_by, self.users["revisor"])
        self.assertEqual(PammSuccessFee.current("atlas", at=self.due).pk, self.old.pk)
        self.assertEqual(self.client.post(self.sheet, self.schedule).status_code, 302)
        second = PammSuccessFee.current("atlas", at=self.due)
        self.assertNotEqual(second.pk, first.pk)
        self.assertEqual(self.client.post(self.sheet, data).status_code, 400)
        with patch("django.utils.timezone.now", return_value=self.due):
            self.assertEqual(self.client.post(self.sheet, {**data, "version": second.pk}).status_code, 400)
        self.assertEqual(PammSuccessFee.current("atlas", at=self.due).pk, second.pk)

    def test_only_owner_and_stale_forms(self):
        past = (timezone.now()-timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        self.assertEqual(self.client.post(self.sheet, {**self.schedule, "schedule-effective_at": past}).status_code, 400)
        self.assertEqual(self.client.post(self.sheet, self.schedule).status_code, 302)
        self.assertEqual(self.client.post(self.sheet, self.schedule).status_code, 400)
        self.assertEqual(PammSuccessFee.objects.filter(strategy="atlas").count(), 2)
        self.assertEqual(self.gate("paused").status_code, 302)
        self.assertEqual(self.gate("open").status_code, 400)
        for name in ("operador", "inversor-a"):
            self.client.force_login(self.users[name])
            self.assertEqual(self.client.post(self.sheet, self.schedule).status_code, 302)
            self.assertEqual(self.client.post(reverse("fee_settings",args=[self.pool.pk]),self.schedule).status_code, 403)
        self.assertFalse(SubscriptionPolicy.is_open("atlas"))
