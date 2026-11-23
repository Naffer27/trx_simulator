"""A shared quote decision for opt-in crypto market and pending orders.

Raw market bid/ask remains execution authority. Broker markup uses the existing
spread engine and configured bounds. No Liquid price feed or swap is invented.
Unobserved volatility/liquidity/source health stay explicitly absent.
"""
import math
import time
from datetime import datetime, timezone
from .dynamic_spread import DynamicSpreadInputs, evaluate_dynamic_spread
from .pricing_context import build_pricing_context
from .opening_charges import PendingSpreadUnavailable


def quote_context(symbol, quote, fields, cfg):
    from market_data.feeds import _validate_quote_values
    from market_data.symbol_specs import get_spec
    from market_data.sessions import evaluate_market_session_for_symbol
    if not isinstance(quote, dict):
        raise PendingSpreadUnavailable('Validated execution quote required')
    bid, ask, ts = (float(quote[k]) for k in ('bid', 'ask', 'time'))
    if (not _validate_quote_values(symbol, bid, ask) or not math.isfinite(ts)
            or quote.get('source') in (None, '', 'sim')
            or abs(time.time() - ts) > 15):
        raise PendingSpreadUnavailable('Invalid or stale execution quote')
    from django.conf import settings
    expansion_dynamic = (getattr(settings, 'WATCHLIST_EXPANSION_TERMS_V5_ENABLED', False)
                         and symbol in ('USD/CAD', 'USD/CHF', 'NZD/USD', 'XAG/USD'))
    from market_data.expansion_catalog import SIXTEEN_SYMBOLS, FX_ELEVEN, CRYPTO_ADDITIONS
    expansion_dynamic |= ((getattr(settings, 'WATCHLIST_SIXTEEN_ENABLED', False) and symbol in SIXTEEN_SYMBOLS) or (getattr(settings, 'FX_ELEVEN_ENABLED', False) and symbol in FX_ELEVEN) or (getattr(settings, 'CRYPTO_SIX_ENABLED', False) and symbol in CRYPTO_ADDITIONS))
    dynamic = bool(expansion_dynamic or (cfg and cfg.is_dynamic))
    base = float(cfg.spread_pips) if cfg and cfg.enabled else 0.0
    markup = float(fields.get('spread_markup_pips') or 0)
    floor, ceiling = fields.get('min_spread_pips'), fields.get('max_spread_pips')
    if cfg and getattr(cfg, 'spread_bounds_enabled', getattr(cfg, 'bounds_enabled', False)):
        floor = cfg.min_spread if floor is None else floor
        ceiling = cfg.max_spread if ceiling is None else ceiling
    floor = float(floor) if floor is not None else None
    ceiling = float(ceiling) if ceiling is not None else None
    if any(not math.isfinite(x) or x < 0 for x in [base, markup]+[x for x in (floor, ceiling) if x is not None]):
        raise PendingSpreadUnavailable('Invalid spread configuration')
    if floor is not None and ceiling is not None and floor > ceiling:
        raise PendingSpreadUnavailable('Invalid spread bounds')
    state = evaluate_market_session_for_symbol(symbol, now=datetime.fromtimestamp(ts, timezone.utc)).state.value
    expiry = getattr(cfg, 'manual_expires_at', None)
    if hasattr(expiry, 'timestamp'):
        expiry = expiry.timestamp()
    inputs = DynamicSpreadInputs(symbol=symbol, base_spread_pips=base,
        account_markup_pips=markup, is_dynamic=dynamic, session_state=state,
        source_state=None, stale=False, volatility_pips=None, liquidity_score=None,
        manual_multiplier=float(cfg.manual_multiplier) if cfg and cfg.manual_multiplier is not None else None,
        manual_reason=getattr(cfg, 'manual_reason', '') or '', manual_expires_at=expiry,
        evaluated_at=ts, min_spread_pips=floor, max_spread_pips=ceiling)
    decision = evaluate_dynamic_spread(inputs)
    effective = decision.effective_after_bounds
    from market_data.expansion_catalog import CRYPTO_ADDITIONS
    pip_size = CRYPTO_ADDITIONS[symbol][3] if symbol in CRYPTO_ADDITIONS else get_spec(symbol).pip_size
    extra = effective * pip_size / 2
    result = build_pricing_context(raw_bid=bid, raw_ask=ask,
        executable_bid=bid-extra, executable_ask=ask+extra,
        base_spread_pips=base, account_markup_pips=markup,
        min_spread_pips=floor, max_spread_pips=ceiling,
        effective_before_bounds=decision.effective_before_bounds,
        effective_after_bounds=effective, dynamic_spread_enabled=dynamic,
        session_multiplier=decision.session_multiplier, source_multiplier=decision.source_multiplier,
        stale_multiplier=decision.stale_multiplier, volatility_multiplier=decision.volatility_multiplier,
        liquidity_multiplier=decision.liquidity_multiplier, manual_multiplier=decision.manual_multiplier,
        reason_codes=decision.reason_codes, decision_id=decision.decision_id,
        profile_id=fields.get('profile_id'), pricing_timestamp=ts,
        pricing_profile='crypto_spot_quote_v2')
    return result


def opening_context(account, symbol, quote, side, execution_price):
    from .commercial_pricing import resolve_commercial_pricing_fields
    from .models import BrokerSpreadConfig
    cfg = BrokerSpreadConfig.objects.filter(symbol=symbol, enabled=True).first()
    result = quote_context(symbol, quote, resolve_commercial_pricing_fields(account), cfg)
    expected = float(quote['ask' if side.lower() == 'buy' else 'bid'])
    if abs(float(execution_price)-expected) > 1e-8:
        raise PendingSpreadUnavailable('Fill must use the same validated quote')
    return result
