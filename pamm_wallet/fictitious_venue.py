"""Two scripted market orders on an in-memory venue. Only the local rehearsal imports this."""
from dataclasses import replace
from decimal import Decimal

from django.utils import timezone
from simulator.pamm_execution import PammExecutionUnavailable, PammReportError, PoolValuation, VenueOrderReport

SCENARIOS = {
    "normal": "Ejecución completa",
    "ib_volume": "Volumen IB con registro persistente",
    "flat": "Resultado neto cero para probar un rescate",
    "partial": "Ejecución parcial y completada",
    "partial_outage": "Ejecución parcial, caída y reconexión",
    "pending": "Ejecución parcial pendiente",
    "rejected": "Orden rechazada",
    "offline": "Proveedor desconectado",
    "delayed_ack": "Confirmación perdida y consulta posterior",
    "lost_ack": "Ejecución con confirmación perdida",
    "mismatch": "Diferencia en el extracto",
    "margin": "Efectivo libre menor que el conciliado",
}
QUANTITY = Decimal("10")
SYMBOL = "PAMM-TEST"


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
        if order.side == "buy" and self.opening < Decimal("1005.00"):
            raise PammReportError("El saldo de apertura no cubre la compra ficticia y su coste.")
        self.orders[key] = order
        price = Decimal("100") if order.side == "buy" else Decimal("261")
        if order.side == "sell" and self.scenario == "flat":
            price = Decimal("101")
        signed_cash = QUANTITY * price * (-1 if order.side == "buy" else 1)
        report = VenueOrderReport(key, f"local-{key}", "filled", QUANTITY, price, signed_cash, Decimal("5.00"))
        if self.scenario == "rejected":
            report = replace(report, status="rejected", filled_units=Decimal(0), average_fill_price=None,
                             cash_delta_before_cost_usd=Decimal(0), cost_usd=Decimal(0))
        elif order.side == "buy" and self.scenario in ("partial", "pending"):
            report = replace(report, status="partially_filled", filled_units=Decimal(4),
                             cash_delta_before_cost_usd=-4 * price, cost_usd=Decimal("2.00"))
        self.reports[key] = report
        if order.side == "buy" and self.scenario == "lost_ack":
            raise TimeoutError("Se perdió la confirmación de la orden ya recibida.")
        return report

    def lookup_order(self, pool_account, client_order_id):
        self.check_account(pool_account)
        report = self.reports.get(client_order_id)
        if report is None:
            return VenueOrderReport(client_order_id, None, "not_found", Decimal(0), None)
        if self.scenario == "partial" and report.status == "partially_filled":
            # Cumulative quantity, including the four units reported on submission.
            report = replace(report, status="filled", filled_units=QUANTITY,
                             cash_delta_before_cost_usd=-QUANTITY * report.average_fill_price, cost_usd=Decimal("5.00"))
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
                             timezone.now(), "USD", equity, free, False, is_flat=True, cash_on_hold=Decimal("0.00"))


def make_venue(context):
    if context.scenario in ("partial_outage", "delayed_ack", "ib_volume"):
        from .outage_venue import OutageVenue
        return OutageVenue(context)
    return FictitiousVenue(context.pool_account, context.period, context.opening_equity, context.scenario)


def rehearse(account, period, opening, scenario):
    """Original local rehearsal entry point; use the same configured route as Ops."""
    from .venue_rehearsal import rehearse as run_rehearsal
    return run_rehearsal(account, period, opening, scenario)
