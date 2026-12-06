"""Reconcile a USD sandbox statement for a long gold position, in troy ounces."""
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from fractions import Fraction

from django.utils import timezone
from simulator.pamm_execution import (
    PammReportError, PeriodOrderList, PoolMarketOrder, PoolValuation, finite, identifier,
    order_reports, validate_terminal_order,
)

SYMBOL = "XAUUSD"


@dataclass(frozen=True)
class GoldPosition:
    account: str
    period: int
    reference: str
    as_of: datetime
    symbol: str
    quantity_unit: str
    ounces: Decimal
    entry: Decimal
    mark: Decimal
    cash: Decimal
    floating: Decimal


def prior_position(pool, number):
    prior = pool.periods.filter(number=number - 1, approved_at__isnull=False).first()
    return prior.fictitious_execution.get("gold_position") if prior else None


def reconcile(venue, pool, number, prior):
    account = pool.execution_account
    manifest = venue.read_period_orders(account, number)
    valuation = venue.read_pool_valuation(account, number)
    pos = venue.read_gold_position(account, number)
    if (not isinstance(valuation, PoolValuation) or not isinstance(manifest, PeriodOrderList)
            or not isinstance(pos, GoldPosition) or manifest.complete is not True
            or not isinstance(manifest.orders, tuple) or not identifier(valuation.reference)
            or any(x != account for x in (manifest.pool_account, valuation.pool_account, pos.account))
            or any(x != number for x in (manifest.period, valuation.period, pos.period))
            or manifest.statement_reference != valuation.reference or pos.reference != valuation.reference
            or pos.symbol != SYMBOL or pos.quantity_unit != "troy_ounce"
            or valuation.currency != "USD" or pos.as_of != valuation.as_of
            or not isinstance(valuation.as_of, datetime) or timezone.is_naive(valuation.as_of) or valuation.as_of > timezone.now()):
        raise PammReportError("La posición, las órdenes y la valoración deben pertenecer al mismo corte en USD.")
    numeric = (pos.ounces, pos.entry, pos.mark, pos.cash, pos.floating, valuation.cash_on_hold,
               valuation.equity, valuation.withdrawable_cash)
    if not all(finite(value) for value in numeric) or pos.ounces < 0 or pos.entry < 0 or pos.mark <= 0:
        raise PammReportError("Faltan cantidades, precios o margen válidos en el extracto de oro.")
    if prior:
        signed = pool.periods.get(number=number - 1, approved_at__isnull=False)
        if valuation.as_of <= signed.valued_at:
            raise PammReportError("El extracto debe ser posterior al último corte firmado.")
    quantity = Fraction(prior["ounces"]) if prior else Fraction()
    cost_basis = quantity * Fraction(prior["entry"]) if prior else Fraction()
    # The previous signed equity includes investor flows and the previous unrealized P&L.
    cash = Fraction(pool.equity) - (Fraction(prior["floating"]) if prior else 0)
    costs = Decimal(0)
    executions = []
    ids, venue_ids = set(), set()
    for order in manifest.orders:  # Provider execution order, required for average cost.
        if (not isinstance(order, PoolMarketOrder) or order.pool_account != account or order.symbol != SYMBOL
                or order.side not in ("buy", "sell") or order.client_order_id in ids):
            raise PammReportError("Orden de oro no válida, duplicada o de otra cuenta.")
        report = list(order_reports(venue, order, allow_submit=False))[-1]
        validate_terminal_order(order, report)
        if report.venue_order_id in venue_ids:
            raise PammReportError("La ejecución de oro figura dos veces.")
        ids.add(order.client_order_id)
        venue_ids.add(report.venue_order_id)
        units, price = Fraction(report.filled_units), Fraction(report.average_fill_price or 0)
        realized = Fraction()
        if order.side == "buy":
            quantity += units
            cost_basis += units * price
        elif units:
            if units > quantity:
                raise PammReportError("La venta excede las onzas abiertas del fondo.")
            basis_out = units * cost_basis / quantity
            realized = units * price - basis_out
            cost_basis -= basis_out
            quantity -= units
        if Fraction(report.cash_delta_before_cost_usd) != realized:
            raise PammReportError("El resultado realizado de la orden difiere del extracto.")
        cash += realized - Fraction(report.cost_usd)
        costs += report.cost_usd
        executions.append((order, report))
    expected_ids = {key.hex for key in pool.instructions.filter(period=number).values_list("key", flat=True)}
    if expected_ids != ids:
        raise PammReportError("La lista de órdenes del proveedor difiere de las instrucciones del master.")
    if ids or venue_ids:
        earlier = pool.periods.filter(number__lt=number, approved_at__isnull=False).values_list("fictitious_execution", flat=True)
        if any(e.get("id") in ids or e.get("venue_id") in venue_ids for receipt in earlier for e in receipt.get("events", [])):
            raise PammReportError("Una orden del corte ya se concilió en otro período.")
    floating = quantity * Fraction(pos.mark) - cost_basis
    margin = Fraction(valuation.cash_on_hold)
    expected_free = max(0, min(cash, cash + floating) - margin)
    if (Fraction(pos.ounces) != quantity or (quantity and quantity * Fraction(pos.entry) != cost_basis)
            or (not quantity and pos.entry != 0) or (valuation.is_flat is not (quantity == 0))
            or cash != Fraction(pos.cash) or floating != Fraction(pos.floating) or margin < 0
            or cash + floating != Fraction(valuation.equity) or expected_free != Fraction(valuation.withdrawable_cash)):
        raise PammReportError("La posición, el patrimonio, el margen o el efectivo libre no cuadran con el extracto.")
    details = {key: format(getattr(pos, key), "f") for key in ("ounces", "entry", "mark", "cash", "floating")}
    details["margin"] = format(valuation.cash_on_hold, "f")
    return replace(valuation, reconciled=True), costs, executions, details
