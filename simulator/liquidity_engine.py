"""Indicative LP quotes. No gateway, order transport, settlement or account writes.

A single USD valuation feeds both capacity checks and the cost calculation.
Only the rehearsal form may supply a fictitious cross rate.
"""
import logging
import uuid as _uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from django.db import transaction
from market_data.symbol_specs import get_spec, normalize_symbol

log = logging.getLogger("simulator.liquidity_engine")
ENGINE_VERSION = 2
SCHEMA_VERSION = 2


def canonical(symbol):
    if not isinstance(symbol, str):
        raise ValueError("Instrumento inválido")
    raw = symbol.strip().upper()
    key = normalize_symbol(raw)
    if raw not in (key, key.replace("/", "")):
        raise ValueError("Formato de instrumento inválido")
    get_spec(key)
    return key


def covered(provider):
    raw = provider.symbols_covered
    if not isinstance(raw, list):
        return set()
    result = set()
    for s in raw:
        try:
            result.add(canonical(s))
        except (ValueError, KeyError):
            continue
    return result


def number(value, *, positive=False):
    n = Decimal(str(value))
    if not n.is_finite() or n < 0 or (positive and n == 0):
        raise ValueError("Número fuera de rango")
    return n


@dataclass(frozen=True)
class Valuation:
    symbol: str
    lots: Decimal
    price: Decimal
    contract: Decimal
    pip: Decimal
    notional_usd: Decimal
    quote: str
    conversion_symbol: str
    rate: Decimal

    def pip_cost(self, pips):
        # Ratio of USD notional to quote notional, cancelling lots and contract.
        return pips * self.pip * self.notional_usd / self.price


def valuation(symbol, qty, price, *, contract_size=None, rehearsal_rate=None):
    from .pnl_engine import calculate_margin_notional_account_currency, convert_pnl_to_account_currency
    from .fx_conversion import ConversionUnavailable
    from market_data.expansion_catalog import conversion_dependency

    key = canonical(symbol)
    spec = get_spec(key)
    lots = number(abs(Decimal(str(qty))), positive=True)
    px = number(price, positive=True)
    size = number(spec.contract_size if contract_size is None else contract_size, positive=True)
    if rehearsal_rate is None:
        fx = calculate_margin_notional_account_currency(key, px, lots, contract_size=size)
        usd = fx.notional_account
    else:
        pair = conversion_dependency(key)
        if not pair:
            raise ValueError("Este instrumento no necesita conversión adicional.")
        fx = convert_pnl_to_account_currency(
            px * lots * size, key.split('/')[0], spec.quote_currency, "USD",
            conversion_prices={pair: number(rehearsal_rate, positive=True)}, conversion_symbol=key,
        )
        usd = fx.pnl_account
    if not fx.converted or usd is None or not usd.is_finite() or usd <= 0:
        raise ConversionUnavailable("Sin conversión válida a USD. No se simula la cobertura.")
    return Valuation(key, lots, px, size, number(spec.pip_size, positive=True), usd,
                     fx.quote_currency, fx.conversion_symbol or "", number(fx.conversion_rate, positive=True))


def terms(provider, symbol, rule=None):
    limit = number(provider.max_capacity_usd)
    if rule is None:
        return limit, number(provider.simulated_spread_markup_pips), Decimal(0), Decimal(0)
    if rule.provider_id != provider.pk or rule.symbol != symbol:
        raise ValueError("Condiciones de otro proveedor o instrumento")
    return (min(limit, number(rule.capacity_usd)), number(rule.spread_pips),
            number(rule.slippage_pips), number(rule.commission_usd))


def select_simulated_provider(providers, symbol: str, exposure_usd: Decimal, *, quote=None, rules=None):
    """No ORM calls. With instrument terms compare complete USD costs, not just spreads."""
    try:
        symbol = canonical(symbol)
    except (ValueError, KeyError):
        return None
    exposure_usd = number(exposure_usd)
    if rules and quote is None:
        raise ValueError("Se necesita una valoración por instrumento")
    if quote and (quote.symbol != symbol or quote.notional_usd != exposure_usd):
        raise ValueError("La valoración no corresponde a la orden")
    candidates = []
    for p in providers:
        if not p.enabled or symbol not in covered(p):
            continue
        rule = (rules or {}).get(p.pk)
        if rule and (not rule.enabled or not rule.min_lots <= quote.lots <= rule.max_lots
                     or rule.step_lots <= 0 or (quote.lots - rule.min_lots) % rule.step_lots):
            continue
        try:
            limit, spread, slip, fee = terms(p, symbol, rule)
        except (ValueError, ArithmeticError):
            continue
        if limit <= 0 or exposure_usd > limit:
            continue
        cost = quote.pip_cost(spread + slip) + fee * quote.lots if quote else spread
        candidates.append((cost, limit, p.name, p))
    return min(candidates, key=lambda item: item[:3])[-1] if candidates else None


def evaluate_simulated_hedge(*, symbol, side, qty, price, provider, routing_profile,
                             contract_size=None, quote=None, rule=None):
    key = canonical(symbol)
    q = quote or valuation(key, qty, price, contract_size=contract_size)
    if (q.symbol != key or abs(Decimal(str(qty))) != q.lots or Decimal(str(price)) != q.price
            or str(side).upper() not in ("BUY", "SELL")):
        raise ValueError("Orden y valoración incompatibles")
    limit, spread, slip, fee = terms(provider, key, rule)
    cost = q.pip_cost(spread + slip) + fee * q.lots
    return {
        "symbol": key, "side": side, "qty": Decimal(str(qty)), "price": q.price,
        "exposure_usd": q.notional_usd, "provider_id": provider.pk, "provider_name": provider.name,
        "simulated_spread": spread, "simulated_cost": cost, "routing_profile": routing_profile,
        "engine_version": ENGINE_VERSION, "schema_version": SCHEMA_VERSION,
        "inputs_snapshot": {
            "symbol": key, "side": side, "qty": str(q.lots), "price": str(q.price),
            "exposure_usd": str(q.notional_usd), "contract_size": str(q.contract),
            "quote_currency": q.quote, "conversion_symbol": q.conversion_symbol,
            "conversion_rate": str(q.rate), "pip_size": str(q.pip),
            "spread_pips": str(spread), "slippage_pips": str(slip),
            "commission_usd_per_lot": str(fee), "capacity_usd": str(limit),
            "rule_id": rule.pk if rule else None, "cost_usd": str(cost),
            "provider_name": provider.name, "routing_profile": routing_profile,
        },
    }


def price_providers(providers, rules, quote, side, profile):
    best = select_simulated_provider(providers, quote.symbol, quote.notional_usd, quote=quote, rules=rules)
    if best is None:
        return None
    return evaluate_simulated_hedge(symbol=quote.symbol, side=side, qty=quote.lots, price=quote.price,
                                    provider=best, routing_profile=profile, quote=quote, rule=rules.get(best.pk))


def demo_rules(providers, symbol):
    from .models import LiquidityInstrumentRule
    return {r.provider_id: r for r in LiquidityInstrumentRule.objects.filter(
        provider_id__in=[p.pk for p in providers], symbol=symbol)}


def record_liquidity_decision(
    *,
    routing_decision_id: int,
    symbol: str,
    exposure_usd,
    simulated_spread,
    simulated_cost,
    position_id: Optional[int] = None,
    provider_id: Optional[int] = None,
    inputs_snapshot: Optional[dict] = None,
    engine_version: int = ENGINE_VERSION,
    schema_version: int = SCHEMA_VERSION,
):
    """
    BOOK-05c — single write point for LiquidityDecision. A plain
    .create() — never raises, matches routing_engine.record_routing_
    decision()'s exact fail-open contract (nested transaction.atomic()
    so a failure here can never poison an outer atomic() block the
    caller may already be inside; any exception is logged and
    swallowed). No get_or_create, no uniqueness constraint — idempotency
    is deliberately deferred to a later block (see
    docs/BOOK_05_IMPLEMENTATION_PLAN.md, BOOK-05c approval).

    routing_decision_id must be the RoutingDecision's real primary key
    (the caller resolves this from the UUID _db_open_position_atomic()
    returns) — this function never queries RoutingDecision itself, and
    never writes to it under any circumstance (Principio rector,
    docs/BOOK_05_IMPLEMENTATION_PLAN.md): it only stores the id it was
    handed, on this row, in this table.

    Returns the created LiquidityDecision, or None if the write failed.
    """
    try:
        from .models import LiquidityDecision

        with transaction.atomic():
            decision = LiquidityDecision.objects.create(
                decision_id=_uuid.uuid4(),
                routing_decision_id=routing_decision_id,
                provider_id=provider_id,
                position_id=position_id,
                symbol=symbol,
                exposure_usd=exposure_usd,
                simulated_spread=simulated_spread,
                simulated_cost=simulated_cost,
                inputs_snapshot=inputs_snapshot or {},
                engine_version=engine_version,
                schema_version=schema_version,
            )
        log.info(
            "[liquidity_engine] decision=%s symbol=%s routing_decision_id=%s position_id=%s "
            "provider_id=%s engine_version=%s schema_version=%s",
            decision.decision_id, symbol, routing_decision_id, position_id,
            provider_id, engine_version, schema_version,
        )
        return decision
    except Exception as exc:
        log.error(
            "[liquidity_engine] FAILED to record liquidity decision symbol=%s routing_decision_id=%s: %r",
            symbol, routing_decision_id, exc, exc_info=True,
        )
        return None
