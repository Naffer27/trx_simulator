"""Two scripted market orders on an in-memory venue. Only the local rehearsal imports this."""
from dataclasses import dataclass, replace
from decimal import Decimal

from django.utils import timezone
from simulator.pamm_execution import PammExecutionUnavailable, PoolMarketOrder, PoolValuation, VenueOrderReport

SCENARIOS = {
    "normal": "Ejecución completa",
    "flat": "Resultado neto cero para probar un rescate",
    "partial": "Ejecución parcial y completada",
    "pending": "Ejecución parcial pendiente",
    "rejected": "Orden rechazada",
    "offline": "Proveedor desconectado",
    "lost_ack": "Ejecución con confirmación perdida",
    "mismatch": "Diferencia en el extracto",
    "margin": "Efectivo libre menor que el conciliado",
}
QUANTITY = Decimal("10")
SYMBOL = "PAMM-TEST"
STATUS_LABELS = {"filled": "Ejecutada", "partially_filled": "Parcial", "rejected": "Rechazada",
                 "unknown": "Confirmación pendiente"}


class FictitiousVenue:
    integration_label = "Proveedor ficticio local"

    def __init__(self, account, period, opening, scenario):
        if scenario not in SCENARIOS:
            raise ValueError("Selecciona un escenario de prueba.")
        self.account = account
        self.period = period
        self.opening = opening
        self.scenario = scenario
        self.orders = {}
        self.reports = {}

    def check_account(self, account):
        if account != self.account or self.scenario == "offline":
            raise PammExecutionUnavailable("El proveedor ficticio no está disponible para esta cuenta.")

    def submit_market_order(self, order):
        self.check_account(order.pool_account)
        key = order.client_order_id
        if key in self.orders:
            if self.orders[key] != order:
                raise ValueError("La referencia ya identifica otra orden.")
            return self.reports[key]
        if order.symbol != SYMBOL or order.quantity_units != QUANTITY or order.side not in ("buy", "sell"):
            raise ValueError("El ensayo admite diez unidades del instrumento ficticio.")
        self.orders[key] = order
        price = Decimal("100") if order.side == "buy" else Decimal("261")
        if order.side == "sell" and self.scenario == "flat":
            price = Decimal("101")
        report = VenueOrderReport(key, f"local-{key}", "filled", QUANTITY, price)
        if self.scenario == "rejected":
            report = replace(report, status="rejected", filled_units=Decimal(0), average_fill_price=None)
        elif order.side == "buy" and self.scenario in ("partial", "pending"):
            report = replace(report, status="partially_filled", filled_units=Decimal(4))
        self.reports[key] = report
        if order.side == "buy" and self.scenario == "lost_ack":
            raise TimeoutError("Se perdió la confirmación de la orden ya recibida.")
        return report

    def lookup_order(self, pool_account, client_order_id):
        self.check_account(pool_account)
        report = self.reports.get(client_order_id)
        if report is None:
            return VenueOrderReport(client_order_id, None, "unknown", Decimal(0), None)
        if self.scenario == "partial" and report.status == "partially_filled":
            # Cumulative quantity, including the four units reported on submission.
            report = replace(report, status="filled", filled_units=QUANTITY)
            self.reports[client_order_id] = report
        return report

    def read_pool_valuation(self, pool_account, period):
        self.check_account(pool_account)
        if period != self.period:
            raise ValueError("El extracto corresponde a otro período.")
        if len(self.orders) != 2 or {o.side for o in self.orders.values()} != {"buy", "sell"} or any(
            report.status != "filled" for report in self.reports.values()
        ):
            raise PammExecutionUnavailable("El extracto final requiere las dos órdenes ejecutadas.")
        # Independent fixture for the venue statement: flat, zero margin, USD 10 in costs.
        equity = self.opening if self.scenario == "flat" else self.opening + Decimal("1600.00")
        if self.scenario == "mismatch":
            equity += Decimal("1.00")
        free = equity - Decimal("250") if self.scenario == "margin" else equity
        return PoolValuation(pool_account, period, f"ficticio:{pool_account}:{period}:{self.scenario}",
                             timezone.now(), "USD", equity, free, False)


@dataclass
class RehearsalResult:
    events: list
    reason: str = ""
    valuation: PoolValuation | None = None

    def record(self, order, report):
        self.events.append({
            "id": order.client_order_id, "side": order.side, "status": report.status,
            "display_status": STATUS_LABELS[report.status],
            "quantity": str(report.filled_units),
            "price": str(report.average_fill_price) if report.average_fill_price is not None else "",
        })


def rehearse(account, period, opening, scenario):
    venue = FictitiousVenue(account, period, opening, scenario)
    result = RehearsalResult([])
    cash = opening
    position = Decimal(0)
    if cash < Decimal("1005.00"):
        result.reason = "El saldo de apertura no cubre la compra ficticia y su coste."
        return result
    for side in ("buy", "sell"):
        key = f"{account}-{period}-{side}"
        order = PoolMarketOrder(account, key, SYMBOL, side, QUANTITY)
        try:
            try:
                report = venue.submit_market_order(order)
            except TimeoutError:
                result.record(order, VenueOrderReport(key, None, "unknown", Decimal(0), None))
                report = venue.lookup_order(account, key)
            result.record(order, report)
            if report.status == "partially_filled":
                previous = report
                report = venue.lookup_order(account, key)
                if report != previous:
                    result.record(order, report)
        except PammExecutionUnavailable as exc:
            result.reason = str(exc)
            return result
        if report.status != "filled" or report.filled_units != QUANTITY or report.average_fill_price is None:
            result.reason = "La orden fue rechazada." if report.status == "rejected" else "La orden sigue incompleta."
            return result
        signed = report.filled_units if side == "buy" else -report.filled_units
        position += signed
        cash -= signed * report.average_fill_price + Decimal("5.00")
    snapshot = venue.read_pool_valuation(account, period)
    if position or cash != snapshot.equity or cash != snapshot.withdrawable_cash:
        result.reason = "El patrimonio o el efectivo libre del extracto difieren de las ejecuciones conciliadas."
        return result
    result.valuation = replace(snapshot, reconciled=True)
    return result
