"""Execution contract for the PAMM pool's external A-Book account.

A venue adapter translates market orders and venue reports. The client ID
identifies one instruction within the pool account. After an uncertain
acknowledgement, look up that ID before deciding whether to retry.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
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
    status: Literal["pending", "partially_filled", "filled", "rejected", "cancelled", "unknown", "not_found"]
    filled_units: Decimal
    average_fill_price: Decimal | None
    # Cumulative settled cash effect before costs, and cumulative costs, converted to USD.
    # For a margined contract the adapter reports booked P&L, not traded notional.
    cash_delta_before_cost_usd: Decimal | None = None
    cost_usd: Decimal | None = None


@dataclass(frozen=True)
class PoolValuation:
    """Reconciled snapshot before this settlement's cash flows, in the pool currency."""
    pool_account: str
    period: int
    reference: str
    as_of: datetime
    currency: str
    equity: Decimal
    withdrawable_cash: Decimal
    reconciled: bool
    # Required for closing a flat period from execution reports.
    is_flat: bool | None = None
    cash_on_hold: Decimal | None = None


class PammABookAdapter(Protocol):
    # A static integration label for Ops. Reading it must not contact the venue.
    integration_label: str

    def read_pool_valuation(self, pool_account: str, period: int) -> PoolValuation:
        """Return a stable reference for this cutoff, net of trading costs and margin holds."""
        ...

    def submit_market_order(self, order: PoolMarketOrder) -> VenueOrderReport:
        """Submit idempotently: the same account and client ID must never create a second order."""
        ...

    def lookup_order(self, pool_account: str, client_order_id: str) -> VenueOrderReport:
        """Return not_found only for a definitive absence. Uncertain or delayed results are unknown."""
        ...


class PammExecutionUnavailable(RuntimeError):
    """No external execution service is available for this pool."""


class PammReportError(PammExecutionUnavailable):
    """A controlled validation message the local Ops panel can display."""


class _DisconnectedABook:
    integration_label = "Pendiente de integración"

    def read_pool_valuation(self, pool_account: str, period: int) -> PoolValuation:
        raise PammExecutionUnavailable("PAMM requiere una valoración conciliada del proveedor A-Book.")

    def submit_market_order(self, order: PoolMarketOrder) -> VenueOrderReport:
        raise PammExecutionUnavailable("PAMM requiere un proveedor A-Book conectado.")

    def lookup_order(self, pool_account: str, client_order_id: str) -> VenueOrderReport:
        raise PammExecutionUnavailable("PAMM requiere un proveedor A-Book conectado.")


@dataclass(frozen=True)
class RehearsalContext:
    pool_account: str
    period: int
    opening_equity: Decimal
    scenario: str


def get_pamm_a_book_adapter(*, rehearsal: RehearsalContext | None = None) -> PammABookAdapter:
    """The portal always gets the disconnected adapter. Only isolated settings select a sandbox factory."""
    if rehearsal is None:
        return _DisconnectedABook()
    from django.conf import settings
    from django.utils.module_loading import import_string

    if (not getattr(settings, "PAMM_LOCAL_DATABASE_DIR", None) or settings.APP_ENV != "development"
            or settings.PAMM_ENABLED):
        return _DisconnectedABook()
    path = getattr(settings, "PAMM_REHEARSAL_ADAPTER_FACTORY", "")
    if not path:
        return _DisconnectedABook()
    try:
        factory = import_string(path)
    except ImportError as exc:
        raise PammExecutionUnavailable("No se pudo cargar el conector de ensayo configurado.") from exc
    return factory(rehearsal)


def order_reports(venue: PammABookAdapter, order: PoolMarketOrder, *, allow_submit: bool):
    """Look up a stable ID first. An uncertain submit is only followed by a lookup."""
    if (not order.pool_account or not order.client_order_id or not order.symbol
            or order.side not in ("buy", "sell") or not order.quantity_units.is_finite() or order.quantity_units <= 0):
        raise PammReportError("La cuenta, el instrumento o la cantidad de la orden no son válidos.")

    def checked(report):
        if report.client_order_id != order.client_order_id:
            raise PammReportError("El proveedor devolvió la referencia de otra orden.")
        if (not report.filled_units.is_finite() or not 0 <= report.filled_units <= order.quantity_units
                or (report.status == "not_found" and (report.filled_units or report.venue_order_id))):
            raise PammReportError("El informe de ejecución contiene cantidades incompatibles.")
        if report.status == "filled":
            validate_fill(order, report)
        return report

    report = checked(venue.lookup_order(order.pool_account, order.client_order_id))
    if allow_submit and report.status == "not_found":
        try:
            report = checked(venue.submit_market_order(order))
        except (TimeoutError, ConnectionError):
            yield VenueOrderReport(order.client_order_id, None, "unknown", Decimal(0), None)
            report = checked(venue.lookup_order(order.pool_account, order.client_order_id))
    yield report
    if report.status in ("pending", "partially_filled"):
        update = checked(venue.lookup_order(order.pool_account, order.client_order_id))
        if (report.venue_order_id and update.venue_order_id != report.venue_order_id
                or not update.filled_units.is_finite() or update.filled_units < report.filled_units):
            raise PammReportError("Los informes sucesivos de la orden no coinciden.")
        if update != report:
            yield update


def validate_fill(order, report):
    if (not order.client_order_id or order.client_order_id != report.client_order_id or not report.venue_order_id
            or not order.symbol or order.side not in ("buy", "sell") or report.status != "filled"
            or not order.quantity_units.is_finite() or order.quantity_units <= 0
            or not report.filled_units.is_finite() or report.filled_units != order.quantity_units
            or report.average_fill_price is None or not report.average_fill_price.is_finite()
            or report.average_fill_price <= 0 or report.cash_delta_before_cost_usd is None
            or not report.cash_delta_before_cost_usd.is_finite() or report.cost_usd is None
            or not report.cost_usd.is_finite()):
        raise PammReportError("El informe de ejecución o sus costes en USD están incompletos.")


def reconcile_flat_period(venue: PammABookAdapter, account, period, opening_equity, executions):
    """Reconcile a USD period starting and ending flat, before investor cash flows."""
    positions = {}
    ids, venue_ids = set(), set()
    balance = opening_equity
    costs = Decimal("0.00")
    for order, report in executions:
        validate_fill(order, report)
        if order.pool_account != account or order.client_order_id in ids or report.venue_order_id in venue_ids:
            raise PammReportError("El cierre contiene órdenes duplicadas o de otra cuenta.")
        ids.add(order.client_order_id)
        venue_ids.add(report.venue_order_id)
        signed = report.filled_units if order.side == "buy" else -report.filled_units
        positions[order.symbol] = positions.get(order.symbol, Decimal(0)) + signed
        costs += report.cost_usd
        balance += report.cash_delta_before_cost_usd - report.cost_usd
    snapshot = venue.read_pool_valuation(account, period)
    if (snapshot.pool_account != account or snapshot.period != period or snapshot.currency != "USD"
            or not snapshot.reference.strip() or snapshot.as_of.utcoffset() is None
            or snapshot.as_of > datetime.now(timezone.utc) or snapshot.is_flat is not True
            or any(positions.values()) or not snapshot.equity.is_finite() or balance != snapshot.equity
            or snapshot.cash_on_hold is None or not snapshot.cash_on_hold.is_finite()
            or not 0 <= snapshot.cash_on_hold <= balance or not snapshot.withdrawable_cash.is_finite()
            or balance - snapshot.cash_on_hold != snapshot.withdrawable_cash):
        raise PammReportError("Las ejecuciones, el patrimonio o el efectivo libre no cuadran con el extracto.")
    return replace(snapshot, reconciled=True), costs
