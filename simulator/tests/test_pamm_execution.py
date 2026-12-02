from decimal import Decimal
from unittest import TestCase

from django.test import override_settings

from simulator.pamm_execution import (
    PammExecutionUnavailable, PoolMarketOrder, get_pamm_a_book_adapter,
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
