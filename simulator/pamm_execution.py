"""Execution contract for the PAMM pool's external A-Book account.

A venue adapter translates market orders and venue reports. The client ID
identifies one instruction within the pool account. After an uncertain
acknowledgement, look up that ID before deciding whether to retry.
"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Protocol


@dataclass(frozen=True)
class PoolMarketOrder:
    pool_account: str
    client_order_id: str
    symbol: str
    side: Literal["buy", "sell"]
    quantity_units: Decimal


@dataclass(frozen=True)
class VenueOrderReport:
    client_order_id: str
    venue_order_id: str | None
    status: Literal["pending", "partially_filled", "filled", "rejected", "cancelled", "unknown"]
    filled_units: Decimal
    average_fill_price: Decimal | None


class PammABookAdapter(Protocol):
    # A static integration label for Ops. Reading it must not contact the venue.
    integration_label: str

    def submit_market_order(self, order: PoolMarketOrder) -> VenueOrderReport:
        """Submit to the external pool account, preserving the client order ID."""
        ...

    def lookup_order(self, pool_account: str, client_order_id: str) -> VenueOrderReport:
        """Reconcile with the venue. An uncertain result must remain unknown."""
        ...


class PammExecutionUnavailable(RuntimeError):
    """No external execution service is available for this pool."""


class _DisconnectedABook:
    integration_label = "Pendiente de integración"

    def submit_market_order(self, order: PoolMarketOrder) -> VenueOrderReport:
        raise PammExecutionUnavailable("PAMM requiere un proveedor A-Book conectado.")

    def lookup_order(self, pool_account: str, client_order_id: str) -> VenueOrderReport:
        raise PammExecutionUnavailable("PAMM requiere un proveedor A-Book conectado.")


def get_pamm_a_book_adapter() -> PammABookAdapter:
    """Only a venue-specific external adapter belongs here; never the internal book."""
    return _DisconnectedABook()
