"""Read-only marks for existing positions; never execution/settlement prices.

Frozen marks must belong to the immediately preceding session and have been
observed within the existing 60-second live-price window before its close.
An open/unknown session, old week, missing rate or untrusted source fails closed.
"""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from market_data.contracts import OrderPolicy
from market_data.sessions.service import evaluate_market_session_for_symbol
from .fx_conversion import ConversionUnavailable


def closed_quote(symbol, *, now=None, row=None):
    from .models import LastKnownMarketPrice
    from market_data.feeds import _validate_quote_values

    now = now or timezone.now()
    session = evaluate_market_session_for_symbol(symbol, now=now)
    if session.order_policy != OrderPolicy.MARKET_CLOSED or session.next_open_at is None:
        raise ConversionUnavailable('Market not confirmed closed: ' + symbol)
    if row is None:
        row = LastKnownMarketPrice.objects.filter(symbol=symbol).first()
    if row is None or row.symbol != symbol or row.source not in LastKnownMarketPrice.VALID_SOURCES:
        raise ConversionUnavailable('Missing trusted closing quote: ' + symbol)
    observed = row.observed_at
    if observed is None or timezone.is_naive(observed) or observed > now:
        raise ConversionUnavailable('Invalid quote timestamp: ' + symbol)
    prior = evaluate_market_session_for_symbol(symbol, now=observed)
    close = prior.next_close_at
    if (prior.order_policy != OrderPolicy.OPEN_NORMAL or close is None
            or not 0 <= (close - observed).total_seconds() <= 60):
        raise ConversionUnavailable('Quote was not fresh at session close: ' + symbol)
    after_close = evaluate_market_session_for_symbol(symbol, now=close + timedelta(seconds=1))
    if (after_close.order_policy != OrderPolicy.MARKET_CLOSED
            or after_close.next_open_at != session.next_open_at):
        raise ConversionUnavailable('Quote belongs to an earlier session: ' + symbol)
    bid, ask, mid = (Decimal(str(v)) for v in (row.bid, row.ask, row.mid))
    if (not all(v.is_finite() and v > 0 for v in (bid, ask, mid))
            or not bid <= mid <= ask or not _validate_quote_values(symbol, float(bid), float(ask))):
        raise ConversionUnavailable('Invalid closing quote: ' + symbol)
    return {'symbol': symbol, 'bid': bid, 'ask': ask, 'mid': mid,
            'source': row.source, 'observed_at': observed.isoformat(),
            'state': 'MARKET_CLOSED_FROZEN'}


def conversion_prices_for_valuation(symbol, price):
    """Explicit opt-in only. The default financial execution API stays fresh-only."""
    from .fx_conversion import conversion_prices
    from market_data.expansion_catalog import ALL_FX_CROSSES, conversion_dependency

    try:
        return conversion_prices(symbol, price)
    except ConversionUnavailable:
        pass
    if symbol in ALL_FX_CROSSES:
        session = evaluate_market_session_for_symbol(symbol)
        if session.order_policy == OrderPolicy.MARKET_CLOSED:
            pair = conversion_dependency(symbol)
            quote = closed_quote(pair)
            return {symbol: price, pair: (quote['bid'] + quote['ask']) / 2}
    return conversion_prices(symbol, price)


def value_positions(account, positions):
    """Complete read-only account mark, with provenance; no partial totals."""
    from market_data.feeds import get_feed_manager
    from market_data.expansion_catalog import ALL_FX_CROSSES, conversion_dependency
    from . import crypto_runtime as terms, pnl_engine

    feed = get_feed_manager()
    pnl, margin = Decimal('0'), Decimal('0')
    marks, position_marks = {}, {}
    for pos in positions:
        symbol = pos.symbol
        session = evaluate_market_session_for_symbol(symbol)
        if session.order_policy == OrderPolicy.MARKET_CLOSED:
            if symbol not in marks: marks[symbol] = closed_quote(symbol)
            quote = marks[symbol]
            if symbol in ALL_FX_CROSSES:
                pair = conversion_dependency(symbol)
                if pair not in marks: marks[pair] = closed_quote(pair)
            px = quote['bid'] if pos.side.upper() == 'BUY' else quote['ask']
        else:
            quote = feed.get_validated_quote(symbol)
            if quote is None or quote.source in ('sim', '', 'unknown', None):
                raise ConversionUnavailable('Missing live valuation quote: ' + symbol)
            px = quote.bid if pos.side.upper() == 'BUY' else quote.ask
        contract = terms.contract(pos)
        result = pnl_engine.calculate_position_pnl(pos.side, pos.avg_price, px, pos.qty,
                    symbol, account.currency, contract_size=contract, allow_closed=True)
        required, error = pnl_engine.calculate_required_margin(symbol, pos.avg_price,
                    pos.qty, terms.position_leverage(pos, max(1, int(account.leverage or 50))),
                    account.currency, contract_size=contract, allow_closed=True)
        if not result.converted or result.pnl_account is None or required is None:
            raise ConversionUnavailable('Incomplete valuation: ' + symbol)
        pnl += result.pnl_account
        margin += Decimal(str(required))
        position_marks[str(pos.pk)] = {'pnl': float(result.pnl_account), 'price': float(px)}
    equity = account.balance + pnl
    return {'balance': float(account.balance), 'equity': round(float(equity), 2),
            'pnl_unreal': round(float(pnl), 2), 'upnl': round(float(pnl), 2),
            'margin_used': round(float(margin), 2), 'free_margin': round(float(equity-margin), 2),
            'margin_level': round(float(equity/margin*100), 2) if margin else None,
            'valuation_available': True, 'valuation_indicative': bool(marks),
            'valuation_reason': 'Mercado cerrado · valoración al último precio válido' if marks else '',
            'valuation_marks': [{**q, 'bid': str(q['bid']), 'ask': str(q['ask']), 'mid': str(q['mid'])}
                                for q in marks.values()],
            'position_valuations': position_marks}
