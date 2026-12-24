"""Versioned crypto terms: opening opts in; closing only reads stored terms.

No global symbol registry changes and no backfill of historical positions.
The feature is off by default, including after installing the schema migration.
"""
from dataclasses import replace
from decimal import Decimal
from django.conf import settings
from market_data.symbol_specs import get_spec
from .crypto_execution_terms import CryptoExecutionTerms, proposed_spot_terms


def value(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def opening_terms(account, symbol):
    from market_data.expansion_catalog import SIXTEEN_SYMBOLS, FX_ELEVEN, CRYPTO_ADDITIONS, leverage_cap
    if (((getattr(settings, 'WATCHLIST_SIXTEEN_ENABLED', False) and symbol in SIXTEEN_SYMBOLS) or (getattr(settings, 'FX_ELEVEN_ENABLED', False) and symbol in FX_ELEVEN) or (getattr(settings, 'CRYPTO_SIX_ENABLED', False) and symbol in CRYPTO_ADDITIONS))
            and value(account, 'currency', 'USD') == 'USD'
            and value(account, 'account_type') in ('ECN', 'RETAIL', 'STANDARD', 'CRYPTO')):
        leverage = max(1, min(int(value(account, 'leverage', 50)), leverage_cap(symbol)))
        if symbol in CRYPTO_ADDITIONS:
            return CryptoExecutionTerms(6, symbol, str(CRYPTO_ADDITIONS[symbol][0]),
                '0.00035', '0.00035', '0', effective_leverage=leverage)
        from .commercial_pricing import resolve_commercial_pricing_fields
        fields = (account.get('commercial_pricing_fields', {}) if isinstance(account, dict)
                  else resolve_commercial_pricing_fields(account))
        return CryptoExecutionTerms(6, symbol, '100000', str(fields.get('commission_pct') or 0),
            '0', str(fields.get('commission_per_lot') or 0), effective_leverage=leverage)

    if (getattr(settings, 'WATCHLIST_EXPANSION_TERMS_V5_ENABLED', False)
            and symbol in ('USD/CAD', 'USD/CHF', 'NZD/USD', 'XAG/USD')
            and value(account, 'currency', 'USD') == 'USD'
            and value(account, 'account_type') in ('ECN', 'RETAIL', 'STANDARD', 'CRYPTO')):
        from .commercial_pricing import resolve_commercial_pricing_fields
        fields = (account.get('commercial_pricing_fields', {}) if isinstance(account, dict)
                  else resolve_commercial_pricing_fields(account))
        cap = 200 if symbol == 'XAG/USD' else 500
        leverage = max(1, min(int(value(account, 'leverage', 50)), cap))
        return CryptoExecutionTerms(5, symbol, str(get_spec(symbol).contract_size),
            str(fields.get('commission_pct') or 0), '0',
            str(fields.get('commission_per_lot') or 0), effective_leverage=leverage)

    # Local phase-one candidate. Existing snapshots are never rewritten.
    if (getattr(settings, 'WATCHLIST_TERMS_V4_ENABLED', False)
            and symbol in ('EUR/USD', 'BTCUSD', 'XAU/USD')
            and value(account, 'currency', 'USD') == 'USD'
            and value(account, 'account_type') in ('ECN', 'RETAIL', 'STANDARD', 'CRYPTO')):
        cap = {'EUR/USD': 500, 'BTCUSD': 100, 'XAU/USD': 200}[symbol]
        leverage = max(1, min(int(value(account, 'leverage', 50)), cap))
        if symbol == 'BTCUSD':
            return replace(proposed_spot_terms(symbol), version=4, effective_leverage=leverage)
        from .commercial_pricing import resolve_commercial_pricing_fields
        fields = (account.get('commercial_pricing_fields', {}) if isinstance(account, dict)
                  else resolve_commercial_pricing_fields(account))
        return CryptoExecutionTerms(4, symbol, str(get_spec(symbol).contract_size),
            str(fields.get('commission_pct') or 0), '0',
            str(fields.get('commission_per_lot') or 0), effective_leverage=leverage)
    if (not getattr(settings, 'CRYPTO_SPOT_TERMS_V2_ENABLED', False)
            or symbol not in ('BTCUSD', 'ETHUSD')
            or value(account, 'currency', 'USD') != 'USD'
            or value(account, 'account_type') not in ('ECN', 'RETAIL', 'STANDARD', 'CRYPTO')):
        return None
    terms = proposed_spot_terms(symbol)
    if symbol == 'ETHUSD' and getattr(settings, 'ETH_AVAILABLE_MARGIN_V3_ENABLED', False):
        return replace(terms, version=3, effective_leverage=max(1, min(int(value(account, 'leverage', 50)), 100)))
    return terms


def order_spec(account, symbol):
    spec = get_spec(symbol)
    if value(account, 'account_type') == 'DEMO':
        from .demo_instruments import effective, rule_for
        return effective(spec, rule_for(account, symbol))
    terms = opening_terms(account, symbol)
    if terms is None:
        return spec
    if terms.version == 6:
        from market_data.expansion_catalog import CRYPTO_ADDITIONS
        if symbol in CRYPTO_ADDITIONS:
            _, _, tick, pip, decimals, _ = CRYPTO_ADDITIONS[symbol]
            spec = replace(spec, tick_size=tick, pip_size=pip, price_decimals=decimals)
    return replace(spec, contract_size=float(terms.contract_size), min_lot=0.01, lot_step=0.01,
                   max_lot=250 if terms.version in (4, 5, 6) else spec.max_lot,
                   max_leverage=terms.effective_leverage if terms.version in (3, 4, 5, 6) else spec.max_leverage)


def stored_terms(position):
    snapshot = value(position, 'execution_terms')
    if snapshot is None:
        return None
    if snapshot.get("version") == "demo-contract-v1":
        from .demo_instruments import DemoTerms
        terms = DemoTerms(**snapshot)
        if Decimal(terms.contract_size) <= 0 or not terms.effective_leverage > 0:
            raise ValueError("Invalid DEMO contract")
    else:
        terms = CryptoExecutionTerms(**snapshot)
    if terms.symbol != value(position, 'symbol'):
        raise ValueError('Position execution terms symbol mismatch')
    return terms


def contract(position):
    terms = stored_terms(position)
    return float(terms.contract_size) if terms else get_spec(value(position, 'symbol')).contract_size


def compatible(position, incoming):
    return value(position, 'execution_terms') == (incoming.snapshot() if incoming else None)


def close_fee(position, quantity, price):
    terms = stored_terms(position)
    if terms and terms.version == "demo-contract-v1":
        return Decimal("0")
    return terms.commission(quantity, price, closing=True) if terms else Decimal('0')


def record_close_fee(account_id, trade, amount, balance_after):
    """Mandatory entries inside the caller's position/account transaction.

    The caller holds both locks and checks the fresh remaining quantity first;
    repeated full closes never reach here. A ledger failure rolls back the close.
    """
    if not amount:
        return
    from .models import LedgerEntry, BrokerLedger
    meta = {'fee_type': 'closing_commission', 'trade_id': trade.pk,
            'execution_terms': trade.execution_terms}
    entry = LedgerEntry.objects.create(account_id=account_id,
        event_type=LedgerEntry.EV_COMMISSION, amount=-amount,
        balance_after=balance_after, meta=meta)
    BrokerLedger.objects.create(revenue_type=BrokerLedger.REV_COMMISSION,
        amount=amount, source_account_id=account_id, source_ledger=entry,
        source_trade=trade, symbol=trade.symbol,
        economic_date=trade.closed_at.date(), meta=meta)


def position_leverage(position, account_leverage):
    terms = stored_terms(position)
    if terms and terms.version in (3, 4, 5, 6, "demo-contract-v1"):
        return terms.effective_leverage
    return max(1, min(int(account_leverage), get_spec(value(position, 'symbol')).max_leverage))


def available_margin_enabled(account, symbol):
    terms = opening_terms(account, symbol)
    return bool(terms and terms.version in (3, 4, 5, 6))


def settlement_pnl(position, amount):
    """New v6 settlements use one cents value in balance, trade and both ledgers."""
    from decimal import ROUND_HALF_EVEN
    terms = stored_terms(position)
    if terms and terms.version == 6:
        return float(Decimal(str(amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_EVEN))
    return float(amount)
