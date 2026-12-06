from unittest import SkipTest
from uuid import uuid4
from django.apps import apps
from django.test import TestCase, override_settings
from django.urls import reverse

if not apps.is_installed("pamm_wallet"):
    raise SkipTest("Requiere el portal PAMM aislado.")

from .certification import read_cutoff
from .models import Pool, TerminalFill
from .persistent import ROLES
from .rehearsal import seed
from .terminal_venue import ADAPTER


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class MasterTerminalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pool, cls.users = seed(dict.fromkeys(ROLES, "test"))

    def setUp(self):
        self.client.force_login(self.users["master"])
        self.url = reverse("terminal_data", args=[self.pool.pk])
        adapters = self.settings(PAMM_CERTIFICATION_ADAPTERS={self.pool.execution_account: ADAPTER})
        adapters.enable()
        self.addCleanup(adapters.disable)

    def opening(self, **extra):
        return dict(dict(action="open", period=2, type="market", sym="EURUSD", side="buy", lots=".01", key=str(uuid4())), **extra)

    def send(self, body):
        return self.client.post(self.url, body, content_type="application/json")

    def test_ticket_position_journal_and_cutoff(self):
        screen = self.client.get(reverse("terminal"))
        self.assertContains(screen, "Registro del fondo")
        self.assertNotContains(screen, "adapter_ws.js")
        body = self.opening()
        a = self.send(body).json()
        self.assertEqual(self.send(body).json()["key"], a["key"])
        position, = a["state"]["positions"]
        self.assertEqual(position["sym"], "EURUSD")
        self.assertEqual(position["lots"], .01)
        self.assertEqual(a["state"]["quotes"][0]["bid"], a["state"]["quotes"][0]["tape"][a["state"]["minute"]%361])
        with self.assertRaises(ValueError):
            read_cutoff(self.pool, 2)
        close = dict(action="close", period=2, id=position["id"])
        exit_order = self.send(close).json()
        self.assertEqual(self.send(close).json()["key"], exit_order["key"])
        self.assertEqual(exit_order["state"]["positions"], [])
        self.assertEqual(len(exit_order["state"]["history"]), 1)
        self.assertEqual(len(read_cutoff(self.pool, 2).receipt["events"]), 2)
        self.client.force_login(self.users["operador"])
        self.assertContains(self.client.get(reverse("ops", args=[self.pool.pk])), "MB-DEMO-")
        self.assertEqual(self.send(body).status_code, 403)
        self.assertEqual(TerminalFill.objects.count(), 2)

    def test_authority_and_market_validation(self):
        for data in (dict(sym="INVALID"), dict(lots=".001"), dict(type="limit"), dict(period=1), dict(sl=2)):
            self.assertEqual(self.send(self.opening(**data)).status_code, 400)
        self.assertEqual(self.send(self.opening(lots=100)).status_code, 409)
        self.assertEqual(read_cutoff(self.pool, 2).receipt["events"][0]["status"], "rejected")
        for role in ["inversor-a", "revisor"]:
            self.client.force_login(self.users[role])
            self.assertEqual(self.client.get(reverse("terminal")).status_code, 403)
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertEqual(self.send(self.opening()).status_code, 403)

    def test_other_fund_and_unsupported_adapter(self):
        other = Pool.objects.create(name="Otro", execution_account="otro", master=self.pool.master)
        self.assertEqual(self.client.get(reverse("terminal"), {"cuenta":other.pk}).status_code, 403)
        with self.settings(PAMM_ENABLED=True):
            self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_short_in_gold_and_multiple_instruments(self):
        for sym in ("XAUUSD","GBPUSD"):
            response = self.send(self.opening(sym=sym, side="sell"))
            self.assertEqual(response.status_code, 200, response.content)
        state=self.client.get(self.url).json()
        self.assertEqual([p["side"] for p in state["positions"]], ["sell","sell"])
        self.assertEqual(self.pool.instructions.get(symbol="XAUUSD").quantity, 1)
        self.assertEqual(self.pool.instructions.get(symbol="GBPUSD").quantity, 1000)
