from dataclasses import replace
from decimal import Decimal
from unittest import SkipTest
from unittest.mock import Mock, patch
from uuid import uuid4

from django.apps import apps
from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.utils import timezone

if not apps.is_installed("pamm_wallet"):
    raise SkipTest("Requiere el ensayo local de billeteras PAMM.")

from simulator.models import Deposit, Position, Trade, WalletTransaction, WithdrawalRequest
from simulator.pamm_execution import (
    PammABookAdapter, PammExecutionUnavailable, PoolMarketOrder, PoolValuation, VenueOrderReport,
    get_pamm_a_book_adapter,
)
from simulator.wallet_ledger import reconcile_wallet
from .fictitious_venue import FictitiousVenue, SYMBOL
from .persistent import ROLES
from .rehearsal import seed

OPS = "/staff/ops/pamm/"
VENUE = OPS + "proveedor/"


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class VenueRehearsalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pool, cls.people = seed(dict.fromkeys(ROLES, "prueba"))

    def setUp(self):
        self.browser = Client(enforce_csrf_checks=True)
        self.browser.force_login(self.people["operador"])

    def post(self, path, **form):
        self.browser.get(path)
        form["csrfmiddlewaretoken"] = self.browser.cookies[settings.CSRF_COOKIE_NAME].value
        return self.browser.post(path, form)

    def exercise(self, scenario, action="preview", period=2, revision=1):
        return self.post(VENUE, scenario=scenario, action=action, period=period, revision=revision)

    def test_orders_to_close_and_redemption_on_second_external_statement(self):
        self.assertFalse(settings.PAMM_ENABLED)
        self.assertContains(self.exercise("partial"), "Parcial")
        self.assertFalse(self.pool.periods.filter(number=2).exists())
        for _ in range(2):
            self.assertRedirects(self.exercise("partial", "prepare"), OPS)
        draft = self.pool.periods.get(number=2)
        events = draft.fictitious_execution["events"]
        self.assertEqual([(e["status"], e["quantity"]) for e in events],
                         [("partially_filled", "4"), ("filled", "10"), ("filled", "10")])
        self.assertEqual(events[0]["id"], events[1]["id"])
        self.assertEqual(draft.fictitious_execution["cost_usd"], "10.00")
        self.assertEqual((draft.gross, draft.free_cash), (17600, 17600))
        self.assertContains(self.browser.get(OPS), draft.valuation_ref)
        self.assertEqual(self.post(OPS, action="approve", period=2, revision=1).status_code, 403)
        self.browser.force_login(self.people["revisor"])
        for _ in range(2):
            self.assertRedirects(self.post(OPS, action="approve", period=2, revision=1), OPS)
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.equity, 17300)
        self.assertEqual(self.pool.master.available_balance, 300)
        self.browser.force_login(self.people["inversor-a"])
        self.assertRedirects(self.post("/pamm/inversion/", action="request", period=3,
                                     kind="rescate", value=100, key=uuid4()), "/pamm/inversion/")
        self.browser.force_login(self.people["operador"])
        self.assertRedirects(self.exercise("flat", "prepare", period=3), OPS)
        self.browser.force_login(self.people["revisor"])
        self.assertRedirects(self.post(OPS, action="approve", period=3, revision=1), OPS)
        self.pool.refresh_from_db()
        self.assertEqual((self.pool.equity, self.pool.master.available_balance), (6500, 300))
        investor_wallet = self.people["inversor-a"].wallet
        investor_wallet.refresh_from_db()
        self.assertEqual(investor_wallet.available_balance, 10800)
        for user in self.people.values():
            self.assertTrue(reconcile_wallet(user.wallet.pk)["ok"])
        for model in (Trade, Position, Deposit, WithdrawalRequest):
            self.assertFalse(model.objects.exists())

    def test_failure_scenarios_do_not_settle_or_replace_a_valid_draft(self):
        before = WalletTransaction.objects.count()
        for scenario in ("rejected", "offline", "mismatch", "pending", "margin"):
            with self.subTest(scenario=scenario):
                self.assertContains(self.exercise(scenario), "Cierre bloqueado")
                self.assertEqual(self.exercise(scenario, "prepare").status_code, 400)
                self.assertFalse(self.pool.periods.filter(number=2).exists())
        self.assertEqual(WalletTransaction.objects.count(), before)
        self.assertContains(self.exercise("lost_ack"), "Confirmación pendiente")
        self.assertRedirects(self.exercise("lost_ack", "prepare"), OPS)
        draft = self.pool.periods.get(number=2)
        self.assertEqual(draft.gross, 17600)
        self.assertEqual([e["status"] for e in draft.fictitious_execution["events"]], ["unknown","filled","filled"])
        self.assertEqual(self.exercise("flat", "prepare").status_code, 400)
        self.assertRedirects(self.post(OPS, action="withdraw_draft", period=2, revision=1, reason="Revisar parte"), OPS)
        self.assertEqual(self.exercise("normal", "prepare", revision=1).status_code, 400)
        self.assertRedirects(self.exercise("normal", "prepare", revision=2), OPS)
        self.assertEqual(self.pool.periods.filter(number=2).count(), 2)
        self.assertEqual(WalletTransaction.objects.count(), before)

    def test_access_is_local_to_ops_and_requests_require_csrf(self):
        self.assertEqual(self.browser.post(VENUE, {"scenario": "normal", "action": "prepare"}).status_code, 403)
        for name in ("master", "inversor-a"):
            self.browser.force_login(self.people[name])
            self.assertEqual(self.browser.get(VENUE).status_code, 403)
        self.browser.logout()
        self.assertEqual(self.browser.get(VENUE).status_code, 302)
        self.browser.force_login(self.people["operador"])
        with override_settings(PAMM_ENABLED=True):
            self.assertEqual(self.browser.get(VENUE).status_code, 403)

    def test_duplicate_order_and_lost_ack_have_one_venue_reference(self):
        venue = FictitiousVenue("example", 2, Decimal(16000), "lost_ack")
        order = PoolMarketOrder("example", "unique", SYMBOL, "buy", Decimal(10))
        with self.assertRaises(TimeoutError):
            venue.submit_market_order(order)
        report = venue.lookup_order("example", "unique")
        self.assertEqual(venue.submit_market_order(order), report)
        self.assertEqual(len(venue.orders), 1)
        with self.assertRaises(ValueError):
            venue.submit_market_order(replace(order, side="sell"))
        with self.assertRaises(PammExecutionUnavailable):
            venue.lookup_order("other", "unique")
        with self.assertRaises(PammExecutionUnavailable):
            get_pamm_a_book_adapter().submit_market_order(order)

    @override_settings(PAMM_REHEARSAL_ADAPTER_FACTORY="pamm_wallet.test_venue.certification_factory")
    def test_other_adapter_through_ops_uses_venue_costs_and_never_submits_on_prepare(self):
        # This independent venue books P&L on close and retains USD 100 of cash.
        # It also remembers orders across requests, even if an acknowledgement was lost.
        venue = Mock(spec=PammABookAdapter)
        venue.integration_label = "Segundo proveedor de prueba"
        account = self.pool.execution_account
        ledger = {}

        def lookup(pool_account, key):
            self.assertEqual(pool_account, account)
            return ledger.get(key, VenueOrderReport(key, None, "not_found", Decimal(0), None))

        def submit(order):
            self.assertNotIn(order.client_order_id, ledger)
            buy = order.side == "buy"
            report = VenueOrderReport(order.client_order_id, order.side, "filled", order.quantity_units,
                                      Decimal("100") if buy else Decimal("261"),
                                      Decimal(0) if buy else Decimal("1610"), Decimal("2.50"))
            ledger[order.client_order_id] = report
            if buy:
                raise TimeoutError
            return report

        venue.lookup_order.side_effect = lookup
        venue.submit_market_order.side_effect = submit
        venue.read_pool_valuation.return_value = PoolValuation(
            account, 2, "extracto-externo-2", timezone.now(), "USD", Decimal("17605"), Decimal("17505"),
            False, is_flat=True, cash_on_hold=Decimal("100"))
        with patch(f"{__name__}.certification_factory", create=True, return_value=venue) as factory:
            self.assertEqual(self.exercise("normal", "prepare").status_code, 400)
            venue.submit_market_order.assert_not_called()
            for _ in range(2):
                page = self.exercise("normal")
                self.assertContains(page, "$17.605,00")
                self.assertContains(page, "$17.505,00")
                self.assertContains(page, "$5,00")
            for _ in range(2):
                self.assertRedirects(self.exercise("normal", "prepare"), OPS)
            self.assertEqual(factory.call_args.args[0].pool_account, account)
        self.assertEqual(venue.submit_market_order.call_count, 2)
        draft = self.pool.periods.get(number=2)
        self.assertEqual(draft.fictitious_execution["cost_usd"], "5.00")
        self.assertEqual(draft.fictitious_execution["provider"], venue.integration_label)
        self.assertEqual(draft.fictitious_execution["source_reference"], "extracto-externo-2")
        self.browser.force_login(self.people["revisor"])
        self.assertRedirects(self.post(OPS, action="approve", period=2, revision=1), OPS)
        draft.refresh_from_db()
        self.assertEqual(Decimal(draft.statement["equity"]) + Decimal(draft.statement["fee"]), Decimal(17605))

    def test_partial_outage_keeps_the_same_fill_across_requests_and_approval_retries(self):
        from .models import TrialVenueOrder
        scenario = "partial_outage"
        book = TrialVenueOrder.objects.filter(pool=self.pool, period=2)
        before = WalletTransaction.objects.count()
        first = self.exercise(scenario)
        self.assertContains(first, "Cierre bloqueado")
        buy = book.get()
        self.assertEqual((buy.side, buy.initial_fill, buy.filled), ("buy", 4, 4))
        for _ in range(2):
            self.assertContains(self.exercise(scenario), "Cierre bloqueado")
            self.assertEqual(self.exercise(scenario, "prepare").status_code, 400)
        self.assertEqual(self.exercise("normal", "prepare").status_code, 400)
        self.assertEqual(self.post(OPS, action="prepare", period=2, revision=1, gross=17600, free_cash=17600).status_code, 400)
        self.assertFalse(self.pool.periods.filter(number=2).exists())
        self.assertEqual(WalletTransaction.objects.count(), before)
        self.assertEqual(self.exercise(scenario, "reconnect", period=3).status_code, 400)
        self.assertContains(self.exercise(scenario, "reconnect"), "Enviar valoración a segunda firma")
        ids = list(book.order_by("side").values_list("venue_id", flat=True))
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(ids[0], buy.venue_id)
        buy.refresh_from_db()
        self.assertEqual((buy.initial_fill, buy.filled), (4, 10))
        self.assertContains(self.exercise(scenario, "reconnect"), "Enviar valoración a segunda firma")
        for _ in range(2):
            self.assertRedirects(self.exercise(scenario, "prepare"), OPS)
        self.browser.force_login(self.people["revisor"])
        for _ in range(2):
            self.assertRedirects(self.post(OPS, action="approve", period=2, revision=1), OPS)
        self.assertEqual(list(book.order_by("side").values_list("venue_id", flat=True)), ids)
        self.assertEqual(WalletTransaction.objects.count(), before+1)
        self.assertEqual(self.pool.periods.filter(number=2, approved_by=self.people["revisor"]).count(), 1)
        self.assertContains(self.browser.get(VENUE), str(buy.venue_id))

    def test_executed_buy_with_lost_reply_is_only_looked_up_on_retry(self):
        from .models import TrialVenueOrder
        from .outage_venue import OutageVenue

        book = TrialVenueOrder.objects.filter(pool=self.pool, period=2)
        scenario = "delayed_ack"
        before = WalletTransaction.objects.count()
        with patch.object(OutageVenue, "submit_market_order", autospec=True,
                          side_effect=OutageVenue.submit_market_order) as sent:
            first = self.exercise(scenario)
            self.assertContains(first, "Cierre bloqueado")
            self.assertContains(first, "pendiente de confirmación")
            buy = book.get()
            self.assertEqual((buy.side, buy.initial_fill, buy.filled), ("buy", 10, 10))
            self.assertIsNotNone(buy.completed_at)
            self.assertEqual(sent.call_count, 1)
            self.assertEqual(self.exercise("normal", "prepare").status_code, 400)
            self.assertEqual(self.exercise(scenario, "prepare").status_code, 400)
            self.assertFalse(self.pool.periods.filter(number=2).exists())
            self.assertEqual(WalletTransaction.objects.count(), before)
            for _ in range(2):
                self.assertContains(self.exercise(scenario), str(buy.venue_id))
            for _ in range(2):
                self.assertRedirects(self.exercise(scenario, "prepare"), OPS)
            self.assertEqual([c.args[1].side for c in sent.call_args_list], ["buy", "sell"])
        draft = self.pool.periods.get(number=2)
        events = draft.fictitious_execution["events"]
        self.assertEqual([(e["side"], e["id"], e["venue_id"]) for e in events],
                         [(row.side, row.client_id, str(row.venue_id)) for row in book.order_by("side")])
        self.assertEqual(book.get(side="buy").completed_at, buy.completed_at)
        self.assertEqual(WalletTransaction.objects.count(), before)
        self.browser.force_login(self.people["revisor"])
        for _ in range(2):
            self.assertRedirects(self.post(OPS, action="approve", period=2, revision=1), OPS)
        self.assertEqual(WalletTransaction.objects.count(), before+1)
        self.assertEqual(book.count(), 2)
