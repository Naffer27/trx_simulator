"""Fresh USD conversion for explicitly catalogued FX crosses only.

No REST request, synthetic price or cached historical close can settle money.
Read the in-process validated quote, or its atomic 15-second Redis snapshot.
Missing conversion blocks execution; callers must not substitute zero P&L.
"""
import json
import math
import time
from decimal import Decimal
from market_data.expansion_catalog import ALL_FX_CROSSES as FX_CROSSES, conversion_dependency

class ConversionUnavailable(ValueError):
    pass

def conversion_rate(symbol):
    pair = conversion_dependency(symbol)
    if not pair:
        raise ConversionUnavailable('Not a supported FX cross')
    from market_data.feeds import get_feed_manager, _validate_quote_values
    quote = get_feed_manager().get_validated_quote(pair, max_age_seconds=15)
    if quote is not None and quote.source not in ('sim', '', 'unknown', None) and abs(time.time()-quote.timestamp) <= 15:
        bid, ask = quote.bid, quote.ask
    else:
        from django.conf import settings
        import redis
        url = getattr(settings, 'REDIS_URL', '')
        if not url:
            raise ConversionUnavailable('Missing fresh conversion quote: ' + pair)
        try:
            client = redis.from_url(url, socket_connect_timeout=.3, socket_timeout=.3)
            raw = client.get('trx:conversion:' + pair)
            q = json.loads(raw) if raw else {}
            if q.get('source') in ('sim', '', 'unknown', None) or not math.isfinite(float(q.get('time', 0))) or abs(time.time()-float(q.get('time', 0))) > 15:
                raise ValueError('Missing/stale conversion')
            bid, ask = float(q['bid']), float(q['ask'])
        except Exception as exc:
            raise ConversionUnavailable('Missing fresh conversion quote: ' + pair) from exc
    if not _validate_quote_values(pair, bid, ask):
        raise ConversionUnavailable('Invalid conversion quote: ' + pair)
    return pair, (Decimal(str(bid)) + Decimal(str(ask))) / 2

def conversion_prices(symbol, price):
    result = {symbol: price}
    if symbol in FX_CROSSES:
        pair, rate = conversion_rate(symbol)
        result[pair] = rate
    return result

def quote_amount_usd(symbol, amount):
    if symbol not in FX_CROSSES:
        return Decimal(str(amount))
    pair, rate = conversion_rate(symbol)
    value = Decimal(str(amount))
    return value / rate if pair.startswith('USD/') else value * rate
