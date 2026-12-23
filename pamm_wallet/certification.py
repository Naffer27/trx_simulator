"""Read the provider's sandbox account at a fixed cutoff before either signature."""
from dataclasses import dataclass
from datetime import timezone
from decimal import Decimal
from django.conf import settings
from django.utils.module_loading import import_string

from . import gold_valuation, precision, allocation, practice_carry
from .oanda_practice import ADAPTER as OANDA_PRACTICE
from simulator.pamm_execution import PammReportError, PoolValuation, reconcile_provider_cutoff


def adapter_path(pool):
    if hasattr(pool, "offer"):
        from .terminal_venue import ADAPTER
        return ADAPTER
    return getattr(settings, "PAMM_CERTIFICATION_ADAPTERS", {}).get(pool.execution_account)


def decimal_text(value):
    # Stable across equivalent provider encodings (1.0 vs 1.00), without rounding.
    whole, point, fraction = format(value, "f").partition(".")
    fraction = fraction.rstrip("0")
    return whole + point + fraction if fraction else whole


@dataclass(frozen=True)
class CertifiedCutoff:
    valuation: PoolValuation
    receipt: dict


def connect(pool):
    from .services import local_only
    local_only()
    path = adapter_path(pool)
    if not path:
        raise ValueError("Falta el conector de certificación asignado a este fondo.")
    try:
        venue = import_string(path)(pool.execution_account)
    except Exception:
        # Third-party SDK errors may contain authentication details.
        raise ValueError("No se pudo abrir el conector de certificación del fondo.") from None
    if getattr(venue, "environment", None) != "sandbox":
        raise ValueError("El proveedor debe confirmar una cuenta de certificación.")
    if not all(callable(getattr(venue, name, None)) for name in (
            "read_period_orders", "lookup_order", "read_pool_valuation")):
        raise ValueError("El conector no implementa la lectura del corte completo.")
    return venue


def read_cutoff(pool, number):
    venue = connect(pool)
    path = adapter_path(pool)
    practice = path == OANDA_PRACTICE
    mixed = practice and pool.practiceopening_set.filter(number=number).exists()
    continued = practice and practice_carry.prior_statement(pool, number) is not None
    opening = pool.equity
    if practice:
        opening = venue.opening(number)
        if continued:
            practice_carry.opening(pool, number, opening)
        elif mixed:
            allocation.verified(pool, number, opening)
        else:
            precision.opening_for(pool, number, opening)
    try:
        prior = gold_valuation.prior_position(pool, number)
        position = None
        if callable(getattr(venue, "read_gold_position", None)):
            valuation, costs, executions, position = gold_valuation.reconcile(venue, pool, number, prior)
        elif prior and Decimal(prior["ounces"]):
            raise PammReportError("Falta la valoración del oro pendiente del cierre anterior.")
        else:
            valuation, costs, executions = reconcile_provider_cutoff(venue, pool.execution_account, number, opening)
    except PammReportError as exc:
        raise ValueError(str(exc)) from None
    except Exception:
        raise ValueError("El proveedor no pudo confirmar el corte de la cuenta de certificación.") from None
    entries = [{
        "id": order.client_order_id, "venue_id": report.venue_order_id, "symbol": order.symbol,
        "side": order.side, "status": report.status, "requested": decimal_text(order.quantity_units),
        "quantity": decimal_text(report.filled_units),
        "price": decimal_text(report.average_fill_price) if report.average_fill_price is not None else None,
        "cost_usd": decimal_text(report.cost_usd),
        "cash_delta_usd": decimal_text(report.cash_delta_before_cost_usd),
    } for order, report in executions]
    receipt = {
        "source": "provider_sandbox", "adapter": path, "account": pool.execution_account, "period": number,
        "label": "Extracto de certificación conciliado", "source_reference": valuation.reference,
        "as_of": valuation.as_of.astimezone(timezone.utc).isoformat(), "events": entries,
        "cost_usd": decimal_text(costs), "free_cash": decimal_text(valuation.withdrawable_cash),
        "equity": decimal_text(valuation.equity), "opening": decimal_text(pool.equity),
    }
    if practice and pool.movements.filter(period=number, kind="rescate", cancelled=False,
                                         accepted_at__gt=valuation.as_of).exists():
        raise ValueError("El extracto es anterior a la solicitud de rescate.")
    if continued:
        receipt["allocation"] = practice_carry.split(pool, number, valuation, opening, venue.first_fill_time(number))
        receipt["label"] = "Extracto OANDA Practice · reparto por titular"
    elif mixed:
        first = venue.first_fill_time(number)
        receipt["allocation"] = allocation.distribute(pool, number, valuation, opening, first)
        receipt["label"] = "Extracto OANDA Practice · reparto según participación inicial"
    elif practice:
        receipt["treasury"] = precision.bridge(opening, valuation)
        receipt["label"] = "Extracto OANDA Practice · Tesorería de pruebas"
    if position is not None:
        receipt["gold_position"] = position
    check_instructions(pool, number, receipt)
    return CertifiedCutoff(valuation, receipt)


def check_instructions(pool, number, receipt):
    reports = {event["id"]: event for event in receipt["events"]}
    tickets = list(pool.instructions.filter(period=number))
    if receipt["adapter"] == OANDA_PRACTICE and (
            set(reports) != {t.key.hex for t in tickets} or any(t.status != "filled" for t in tickets)):
        raise ValueError("El extracto y las ejecuciones del master deben coincidir.")
    from .terminal_venue import ADAPTER, INTERNAL_ADAPTER
    for ticket in tickets:
        event = reports.get(ticket.key.hex)
        path = INTERNAL_ADAPTER if ticket.book == "B" and receipt["adapter"] == ADAPTER else receipt["adapter"]
        if (ticket.adapter != path or not event or event["side"] != ticket.side
                or event["symbol"] != ticket.symbol or event["requested"] != decimal_text(ticket.quantity)
                or ticket.filled > Decimal(event["quantity"])
                or (ticket.status in ("filled", "rejected", "cancelled") and ticket.status != event["status"])
                or (ticket.venue_id and ticket.venue_id != event["venue_id"])):
            raise ValueError("El extracto no cuadra con las instrucciones del master.")
        if ticket.book == "B":
            event["book"] = "B"
            event["book_change"] = ticket.book_change_id
