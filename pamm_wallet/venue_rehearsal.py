"""Run the two demo instructions through the selected sandbox adapter."""
from dataclasses import dataclass, field
from decimal import Decimal

from simulator.pamm_execution import (
    PammExecutionUnavailable, PammReportError, PoolMarketOrder, PoolValuation, RehearsalContext,
    get_pamm_a_book_adapter, order_reports, reconcile_flat_period,
)
from .fictitious_venue import FictitiousVenue, QUANTITY, SCENARIOS, SYMBOL

STATUS_LABELS = {
    "filled": "Ejecutada", "partially_filled": "Parcial", "rejected": "Rechazada",
    "unknown": "Confirmación pendiente", "pending": "Pendiente", "cancelled": "Cancelada",
    "not_found": "Sin registro",
}


@dataclass
class RehearsalResult:
    events: list = field(default_factory=list)
    reason: str = ""
    valuation: PoolValuation | None = None
    cost_usd: Decimal | None = None
    provider: str = ""

    def record(self, order, report):
        self.events.append({
            "id": order.client_order_id, "venue_id": report.venue_order_id,
            "side": order.side, "status": report.status,
            "display_status": STATUS_LABELS.get(report.status, "Desconocida"),
            "quantity": str(report.filled_units),
            "price": str(report.average_fill_price) if report.average_fill_price is not None else "",
            "cost_usd": str(report.cost_usd) if report.cost_usd is not None else None,
        })


def rehearse(account, period, opening, scenario, *, prepare=False):
    if scenario not in SCENARIOS:
        raise ValueError("Selecciona un escenario de prueba.")
    result = RehearsalResult()
    completed = []
    try:
        venue = get_pamm_a_book_adapter(rehearsal=RehearsalContext(account, period, opening, scenario))
        result.provider = venue.integration_label
        # The built-in fixture is recreated in memory on every request. It can replay the
        # original trace on prepare. Every other adapter can only look up existing orders then.
        allow_submit = not prepare or type(venue) is FictitiousVenue
        for side in ("buy", "sell"):
            order = PoolMarketOrder(account, f"{account}-{period}-{side}", SYMBOL, side, QUANTITY)
            for report in order_reports(venue, order, allow_submit=allow_submit):
                result.record(order, report)
            if report.status != "filled" or report.filled_units != order.quantity_units:
                if report.status == "unknown":
                    result.reason = "La ejecución está pendiente de confirmación. Vuelve a consultar la orden."
                else:
                    result.reason = "La orden fue rechazada." if report.status == "rejected" else "La orden sigue incompleta."
                return result
            completed.append((order, report))
        result.valuation, result.cost_usd = reconcile_flat_period(venue, account, period, opening, completed)
    except PammReportError as exc:
        result.reason = str(exc)
    except (PammExecutionUnavailable, TimeoutError, ConnectionError):
        # Vendor exceptions may include transport details. Show only controlled messages.
        result.reason = "El proveedor no pudo confirmar las órdenes y el extracto conciliado."
    return result
