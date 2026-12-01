"""Diagnostic quotes only: never publishes execution prices or trade events."""
import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor

ENABLED = os.getenv('MONEY_CRYPTO_QUOTE_OBSERVER', '') == '1'
PAIRS = frozenset(('SOL-USD', 'LTC-USD', 'XRP-USD', 'ADA-USD', 'DOGE-USD', 'BCH-USD'))
_last_written = {}
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="quote_observer")

def submit(event):
    quote = decode(event)
    if quote is None:
        return
    now = time.monotonic()
    symbol = quote["symbol"]
    if now - _last_written.get(symbol, -100) < 2:
        return
    _last_written[symbol] = now
    _pool.submit(record, dict(event))

def subscription(existing):
    if not ENABLED or not existing:
        return existing
    return existing + ',' + ','.join('XQ.' + p for p in sorted(PAIRS))

def is_observation(event):
    return ENABLED and event.get('ev') == 'XQ' and event.get('pair') in PAIRS

def decode(event, now=None):
    now = time.time() if now is None else now
    if not is_observation(event):
        return None
    try:
        bid, ask, stamp = float(event['bp']), float(event['ap']), float(event['t']) / 1000
        if not all(math.isfinite(v) for v in (bid, ask, stamp)):
            return None
        if bid <= 0 or ask < bid or not 0 <= now - stamp <= 15:
            return None
        return dict(symbol=event['pair'].replace('-', ''), bid=bid, ask=ask,
                    provider_time=stamp, observed_at=now, venue=event.get('x'), source='massive', diagnostic_only=True)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None

def record(event):
    """Called on existing price-cache executor; no DB and no provider connection."""
    quote = decode(event)
    if quote is None:
        return
    symbol = quote['symbol']
    try:
        import redis
        from django.conf import settings
        url = getattr(settings, 'REDIS_URL', '')
        if not url:
            return
        client = redis.Redis.from_url(url, socket_connect_timeout=0.3, socket_timeout=0.3)
        client.setex('trx:quote-observer:' + symbol, 15, json.dumps(quote))
    except Exception:
        # Diagnostic failure must never interrupt execution quotes.
        return
