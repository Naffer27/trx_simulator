from datetime import timedelta
from unittest import SkipTest
from unittest.mock import patch
from uuid import uuid4
from django.apps import apps
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

if not apps.is_installed("pamm_wallet"):
    raise SkipTest("Requiere el portal PAMM aislado.")

from . import books, certification
from .models import BookChange, ExecutionPosting, Pool
from .persistent import ROLES
from .rehearsal import seed
from .terminal_venue import ADAPTER


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class StrategyBookTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pool, cls.users = seed(dict.fromkeys(ROLES, "test"))

    def setUp(self):
        ctx = self.settings(PAMM_CERTIFICATION_ADAPTERS={self.pool.execution_account: ADAPTER})
        ctx.enable()
        self.addCleanup(ctx.disable)
        self.url = reverse("book_settings", args=[self.pool.pk])
        self.terminal = reverse("terminal_data", args=[self.pool.pk])

    def policy(self, role, **data):
        self.client.force_login(self.users[role])
        return self.client.post(self.url, data)

    def trade(self, **data):
        self.client.force_login(self.users["master"])
        response = self.client.post(self.terminal, dict(period=2, **data), content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def opening(self):
        return dict(action="open", type="market", sym="EURUSD", side="buy", lots=".01", key=str(uuid4()))

    def test_opening_route_survives_switch_and_replay(self):
        first = self.opening()
        position, = self.trade(**first)["state"]["positions"]
        proposal = dict(action="propose", key=uuid4(), previous=0, book="B", reason="Prueba de cambio.")
        self.assertEqual(self.policy("inversor-a", **proposal).status_code, 403)
        for _ in range(2):
            self.assertEqual(self.policy("operador", **proposal).status_code, 302)
        change = BookChange.objects.get()
        self.assertIsNone(books.active(self.pool))
        self.assertEqual(self.policy("operador", action="approve", id=change.pk).status_code, 403)
        for _ in range(2):
            self.assertEqual(self.policy("revisor", action="approve", id=change.pk).status_code, 302)
        self.trade(**first)
        for _ in range(2):
            self.trade(action="close", id=position["id"])
        second = self.opening()
        for _ in range(2):
            remaining, = self.trade(**second)["state"]["positions"]
            self.assertEqual(remaining["book"], "B")
        self.assertEqual(list(ExecutionPosting.objects.order_by("pk").values_list(
            "counterparty", "fill__ticket__book", "units")), [("venue", "A", 1000), ("venue", "A", -1000), ("house", "B", 1000)])
        self.assertEqual(self.policy("operador", action="propose", previous=change.pk, key=uuid4(),
                                     book="A", reason="Volver al proveedor").status_code, 302)
        back = BookChange.objects.latest("pk")
        self.assertEqual(self.policy("revisor", action="approve", id=back.pk).status_code, 302)
        self.trade(action="close", id=remaining["id"])
        receipt = certification.read_cutoff(self.pool, 2).receipt
        expected = {ticket.key.hex: ticket.book for ticket in self.pool.instructions.all()}
        self.assertEqual(len(expected), 4)
        self.assertEqual({e["id"]: e.get("book", "A") for e in receipt["events"]}, expected)
        self.assertEqual(sum(ExecutionPosting.objects.values_list("units", flat=True)), 0)
        self.client.force_login(self.users["revisor"])
        self.assertContains(self.client.get(reverse("local_risk:books", args=[self.pool.pk])), "Mesa interna")

    def test_scheduled_and_withdrawn_proposals(self):
        other = Pool.objects.create(name="Otra", execution_account="otra", master=self.pool.master)
        date = timezone.now() + timedelta(days=1)
        def propose(previous):
            return books.propose(self.pool.pk, self.users["operador"], uuid4(), previous, "B", "Cambio", date)
        first = propose(0)
        books.withdraw(self.pool.pk, self.users["operador"], first.pk)
        with self.assertRaises(ValueError):
            books.approve(self.pool.pk, self.users["revisor"], first.pk)
        change = propose(first.pk)
        books.approve(self.pool.pk, self.users["revisor"], change.pk)
        self.assertIsNone(books.active(self.pool))
        with patch("django.utils.timezone.now", return_value=date):
            self.assertEqual(books.active(self.pool).pk, change.pk)
            self.assertIsNone(books.active(other))
        self.assertEqual(self.policy("operador", action="approve", id="bad").status_code, 400)
