from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock

from django.test import override_settings

from simulator.pamm_execution import (
    PammABookAdapter, PammExecutionUnavailable, PoolMarketOrder, PoolValuation, RehearsalContext,
    VenueOrderReport, get_pamm_a_book_adapter, order_reports, reconcile_flat_period,
)


class DisconnectedExecutionTests(TestCase):
    def test_demo_and_shadow_flags_cannot_enable_real_execution(self):
        order = PoolMarketOrder("example-pool", "example-order", "EURUSD", "buy", Decimal("1000"))
        for enabled in (False, True):
            with self.subTest(enabled=enabled), override_settings(
                PAMM_ENABLED=enabled, ROUTING_ENGINE_ENABLED=True, LIQUIDITY_ENGINE_ENABLED=True,
            ):
                adapter = get_pamm_a_book_adapter()
                with self.assertRaises(PammExecutionUnavailable):
                    adapter.submit_market_order(order)

    def test_disconnected_lookup_cannot_claim_an_order_was_filled_or_rejected(self):
        with self.assertRaises(PammExecutionUnavailable):
            get_pamm_a_book_adapter().lookup_order("example-pool", "example-order")

    def test_rehearsal_factory_cannot_be_selected_in_production(self):
        context = RehearsalContext("acct", 2, Decimal(16000), "normal")
        with override_settings(APP_ENV="production", PAMM_ENABLED=False, PAMM_LOCAL_DATABASE_DIR="/tmp",
                               PAMM_REHEARSAL_ADAPTER_FACTORY="module.that.must.not.be.imported"):
            with self.assertRaises(PammExecutionUnavailable):
                get_pamm_a_book_adapter(rehearsal=context).lookup_order("acct", "id")


class ProviderContractTests(TestCase):
    def setUp(self):
        self.venue = Mock(spec=PammABookAdapter)
        self.buy = PoolMarketOrder("pool", "buy-1", "A", "buy", Decimal(10))
        self.fill = VenueOrderReport("buy-1", "LP-1", "filled", Decimal(10), Decimal(100),
                                     Decimal(-1000), Decimal("2.00"))
        self.sell = replace(self.buy, client_order_id="sell-1", side="sell")
        self.sale = replace(self.fill, client_order_id="sell-1", venue_order_id="LP-2",
                            average_fill_price=Decimal(101), cash_delta_before_cost_usd=Decimal(1010))
        self.statement = PoolValuation("pool", 2, "reference", datetime.now(timezone.utc), "USD",
                                       Decimal(16006), Decimal(16006), False, True, Decimal(0))

    def test_unconfirmed_orders_are_never_resubmitted(self):
        for status in ("unknown", "pending", "cancelled", "rejected"):
            with self.subTest(status=status):
                report = replace(self.fill, status=status, filled_units=Decimal(0))
                self.venue.lookup_order.return_value = report
                self.assertEqual(list(order_reports(self.venue, self.buy, allow_submit=True)), [report])
        self.venue.submit_market_order.assert_not_called()

    def test_unrelated_or_incomplete_fills_block_execution(self):
        for invalid in ({"client_order_id": "other"}, {"cost_usd": None}, {"cash_delta_before_cost_usd": None},
                        {"filled_units": Decimal(12)}, {"average_fill_price": Decimal("NaN")}):
            with self.subTest(invalid=invalid), self.assertRaises(PammExecutionUnavailable):
                self.venue.lookup_order.return_value = replace(self.fill, **invalid)
                list(order_reports(self.venue, self.buy, allow_submit=True))
        self.venue.submit_market_order.assert_not_called()

    def test_flat_cutoff_compares_orders_costs_positions_and_account_statement(self):
        pair = [(self.buy, self.fill), (self.sell, self.sale)]
        self.venue.read_pool_valuation.return_value = self.statement
        def close(executions):
            return reconcile_flat_period(self.venue, "pool", 2, Decimal(16000), executions)
        self.assertEqual(close(pair), (replace(self.statement, reconciled=True), Decimal("4.00")))
        for executions in (pair * 2, [(self.buy, self.fill), (replace(self.sell, symbol="B"), self.sale)]):
            with self.assertRaises(PammExecutionUnavailable):
                close(executions)
        for invalid in ({"is_flat": False}, {"currency": "EUR"}, {"pool_account": "otra"}, {"period": 1},
                        {"cash_on_hold": None}, {"cash_on_hold": Decimal(500)}, {"equity": Decimal(16007)}):
            with self.subTest(invalid=invalid), self.assertRaises(PammExecutionUnavailable):
                self.venue.read_pool_valuation.return_value = replace(self.statement, **invalid)
                close(pair)

    def test_manifest_accounts_for_partial_cancellation_and_rejection_costs(self):
        from simulator.pamm_execution import PeriodOrderList, reconcile_provider_cutoff
        # Five bought before cancellation, five sold, and a separate rejection with a one-dollar fee.
        buy = replace(self.buy, quantity_units=Decimal(10))
        sell = replace(self.sell, quantity_units=Decimal(5))
        rejected = replace(self.buy, client_order_id="rejected")
        manifest = PeriodOrderList("pool", 2, "reference", True, (sell, rejected, buy))
        reports = {
            buy.client_order_id: replace(self.fill, status="cancelled", filled_units=Decimal(5),
                                         cash_delta_before_cost_usd=Decimal(-500)),
            sell.client_order_id: replace(self.sale, filled_units=Decimal(5), cash_delta_before_cost_usd=Decimal(505)),
            rejected.client_order_id: VenueOrderReport("rejected", "r-1", "rejected", Decimal(0), None,
                                                       Decimal(0), Decimal(1)),
        }
        self.venue.environment = "sandbox"
        self.venue.read_period_orders = Mock(return_value=manifest)
        self.venue.lookup_order.side_effect = lambda account, key: reports[key]
        self.venue.read_pool_valuation.return_value = replace(self.statement, equity=Decimal(16000), withdrawable_cash=Decimal(16000))
        nav, fees, orders = reconcile_provider_cutoff(self.venue, "pool", 2, Decimal(16000))
        self.assertTrue(nav.reconciled)
        self.assertEqual(fees, Decimal(5))
        self.assertEqual(len(orders), 3)
        self.venue.submit_market_order.assert_not_called()
        for bad in (replace(manifest, complete=False), replace(manifest, orders=(sell, sell)),
                    replace(manifest, pool_account="elsewhere"), replace(manifest, statement_reference="next")):
            self.venue.read_period_orders.return_value = bad
            with self.assertRaises(PammExecutionUnavailable):
                reconcile_provider_cutoff(self.venue, "pool", 2, Decimal(16000))

    def test_contradictory_absence_does_not_send_an_order(self):
        self.venue.lookup_order.return_value = VenueOrderReport(
            self.buy.client_order_id, None, "not_found", Decimal(0), Decimal("1.50"))
        with self.assertRaises(PammExecutionUnavailable):
            list(order_reports(self.venue, self.buy, allow_submit=True))
        self.venue.submit_market_order.assert_not_called()
