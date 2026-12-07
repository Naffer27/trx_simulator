from dataclasses import replace
from decimal import Decimal as D
from unittest import SkipTest
from unittest.mock import patch
from uuid import uuid4
from django.apps import apps
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

if not apps.is_installed("pamm_wallet"):
    raise SkipTest("Requiere el portal PAMM de pruebas.")

from . import stopout, terminal_venue
from .models import ExecutionPosting, Pool, StopOutExecution, StopOutPolicy
from .persistent import ROLES
from .rehearsal import seed


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class StopOutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pool, cls.users = seed(dict.fromkeys(ROLES, "prueba"))

    def setUp(self):
        self.enterContext(self.settings(PAMM_CERTIFICATION_ADAPTERS={
            self.pool.execution_account: terminal_venue.ADAPTER}))
        self.enterContext(patch.object(terminal_venue, "time", return_value=0))
        self.url = reverse("stopout_settings", args=[self.pool.pk])

    def post_rule(self, role, **fields):
        self.client.force_login(self.users[role])
        return self.client.post(self.url, dict(version=0, enabled=True, threshold=50, priority="loss") | fields)

    def trade(self, **fields):
        self.client.force_login(self.users["master"])
        result = self.client.post(reverse("terminal_data", args=[self.pool.pk]),
            dict(period=2, **fields), content_type="application/json")
        self.assertEqual(result.status_code, 200, result.content)
        return result.json()

    def test_permissions_and_stale_form(self):
        self.assertEqual(self.post_rule("operador").status_code, 403)
        self.assertEqual(self.post_rule("master").status_code, 403)
        self.assertEqual(self.post_rule("revisor", threshold="0").status_code, 400)
        self.assertEqual(self.post_rule("revisor").status_code, 302)
        self.assertEqual(self.post_rule("revisor", threshold=70).status_code, 400)
        self.assertEqual(self.post_rule("revisor", version=StopOutPolicy.objects.get().pk,
                                        enabled="", priority="margin").status_code, 302)
        self.assertFalse(StopOutPolicy.objects.latest("pk").enabled)

    def test_server_closes_only_losing_position_and_replays(self):
        self.assertEqual(self.post_rule("revisor").status_code, 302)
        for sym, qty in (("EURUSD", ".01"), ("XAUUSD", "3")):
            self.trade(action="open", sym=sym, lots=qty, key=str(uuid4()), type="market", side="buy")
        self.client.logout()
        call_command("pamm_stopout", once=True)
        self.assertFalse(StopOutExecution.objects.exists())
        gold = terminal_venue.MARKETS["XAUUSD"]
        with patch.dict(terminal_venue.MARKETS, XAUUSD=replace(gold,bid=D("2470.00"),ask=D("2470.20"))):
            with patch.object(StopOutExecution.objects, "create", side_effect=RuntimeError("fallo de escritura")):
                with self.assertRaises(RuntimeError):
                    stopout.evaluate(self.pool.pk)
            self.assertEqual(ExecutionPosting.objects.count(), 2)
            call_command("pamm_stopout", once=True)
            call_command("pamm_stopout", once=True)
            event = StopOutExecution.objects.get()
            self.assertLess(event.equity_before * 100, event.margin_before * 50)
            self.assertGreater(event.equity_after * 100, event.margin_after * 50)
            self.assertEqual(event.fill.ticket.symbol, "XAUUSD")
            self.assertIsNone(event.fill.ticket.actor_id)
            self.assertEqual(self.trade(action="close", id=event.fill.closes_id)["key"], str(event.fill.ticket.key))
            _, positions, _, _, margin = terminal_venue.TerminalVenue(self.pool.execution_account).balances()
            self.assertEqual([p.ticket.symbol for p in positions], ["EURUSD"])
            self.assertEqual(margin, event.margin_after)
            self.assertEqual(ExecutionPosting.objects.count(), 3)

    def test_exact_boundary_and_disabled_policy(self):
        self.trade(action="open", sym="XAUUSD", lots="3", key=str(uuid4()), type="market", side="buy")
        venue = terminal_venue.TerminalVenue(self.pool.execution_account)
        _, _, balance, equity, margin = venue.balances()
        Pool.objects.filter(pk=self.pool.pk).update(equity=margin / 2 - (equity - balance))
        self.assertEqual(self.post_rule("revisor").status_code, 302)
        self.assertEqual(stopout.evaluate(self.pool.pk), 0)
        Pool.objects.filter(pk=self.pool.pk).update(equity=margin / 2 - (equity - balance) - D("0.01"))
        current = StopOutPolicy.objects.latest("pk")
        self.assertEqual(self.post_rule("revisor", version=current.pk, enabled="").status_code, 302)
        call_command("pamm_stopout", once=True)
        self.assertFalse(StopOutExecution.objects.exists())
        self.post_rule("revisor", version=StopOutPolicy.objects.latest("pk").pk)
        self.assertEqual(stopout.evaluate(self.pool.pk), 1)
        self.assertEqual(StopOutExecution.objects.get().margin_after, 0)

    def test_margin_priority_can_close_a_different_position_from_loss_priority(self):
        for symbol in ("EURUSD", "XAUUSD"):
            self.trade(action="open", sym=symbol, lots="1", key=str(uuid4()), type="market", side="buy")
        self.assertEqual(self.post_rule("revisor", priority="margin", threshold=180).status_code, 302)
        eur = terminal_venue.MARKETS["EURUSD"]
        with patch.dict(terminal_venue.MARKETS, EURUSD=replace(eur, bid=D("1.05000"), ask=D("1.05010"))):
            self.assertEqual(stopout.evaluate(self.pool.pk), 1)
            event = StopOutExecution.objects.get()
            self.assertEqual(event.fill.ticket.symbol, "XAUUSD")
            self.assertEqual(event.fill.realized, D("-20"))
