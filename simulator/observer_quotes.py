"""Authenticated, read-only display of diagnostic prices. No execution pricing."""
import json
import os
import time
from decimal import Decimal, InvalidOperation
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

SYMBOLS = ('SOLUSD', 'LTCUSD', 'XRPUSD', 'ADAUSD', 'DOGEUSD', 'BCHUSD')

def enabled():
    return os.getenv('MONEY_CRYPTO_QUOTE_OBSERVER', '') == '1' and not (getattr(settings, 'CRYPTO_SIX_ENABLED', False) or getattr(settings, 'WATCHLIST_SIXTEEN_ENABLED', False))

def consultation_only(symbol):
    return enabled() and str(symbol).upper().replace('/', '').replace('-', '') in SYMBOLS

def safe_quote(symbol, raw, now):
    empty = {'symbol':symbol, 'readonly':True, 'fresh':False, 'bid':None, 'ask':None, 'spread':None}
    try:
        q = json.loads(raw)
        if not isinstance(q, dict):
            return empty
        if q.get('symbol') != symbol or q.get('diagnostic_only') is not True or q.get('source') != 'massive':
            return empty
        bid, ask = Decimal(str(q['bid'])), Decimal(str(q['ask']))
        stamp = float(q['provider_time'])
        if not (0 <= now - stamp <= 15) or not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask:
            return empty
        return dict(empty, fresh=True, bid=format(bid,'f'), ask=format(ask,'f'), spread=format(ask-bid,'f'), timestamp=stamp)
    except (TypeError, ValueError, KeyError, InvalidOperation, OverflowError):
        return empty

@login_required
@never_cache
@require_GET
def observer_quotes(request):
    if not enabled():
        return JsonResponse({'enabled':False,'quotes':[]})
    now=time.time()
    raw=[None]*len(SYMBOLS)
    try:
        import redis
        if settings.REDIS_URL:
            r=redis.Redis.from_url(settings.REDIS_URL,decode_responses=True,socket_connect_timeout=.3,socket_timeout=.3)
            try:
                raw=r.mget(['trx:quote-observer:'+s for s in SYMBOLS])
            finally:
                r.close()
    except Exception:
        pass
    return JsonResponse({'enabled':True,'quotes':[safe_quote(s,v,now) for s,v in zip(SYMBOLS,raw)]})
