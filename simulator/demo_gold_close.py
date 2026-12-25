"""Verified end-of-week gold mark for DEMO crypto pre-trade checks only.

Two independent checks on the same Massive feed: the final historical BBO
and the last minute bar must agree with each other and the local observation.
Never write a price to the feed, Redis, the database or a settlement path.
Only the reconciliation loop may request data. Orders only read the proof.
"""
import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as utc
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.utils import timezone
from market_data.contracts import OrderPolicy
from market_data.sessions import MarketSessionState
from market_data.sessions.service import evaluate_market_session_for_symbol
from market_data.symbol_specs import get_spec

log = logging.getLogger('simulator.broker_risk')
GOLD = 'XAU/USD'
_NY = ZoneInfo('America/New_York')
_REFRESH_SECONDS = 600
_MAX_AGE = 900


@dataclass(frozen=True)
class _Proof:
    close: datetime
    observed: datetime
    bid: Decimal
    ask: Decimal
    verified: datetime
    monotonic: float


_proof = None
_task = None
_next_try = 0.0


def _weekend_close(now):
    session = evaluate_market_session_for_symbol(GOLD, now=now)
    if (session.order_policy != OrderPolicy.MARKET_CLOSED
            or session.state != MarketSessionState.WEEKEND or not session.next_open_at):
        return None
    # Ask the calendar for the previous Friday's actual close, including DST.
    local = now.astimezone(_NY)
    friday = (local - timedelta(days=(local.weekday() - 4) % 7)).replace(
        hour=12, minute=0, second=0, microsecond=0)
    prior = evaluate_market_session_for_symbol(GOLD, now=friday)
    end = prior.next_close_at
    if prior.order_policy != OrderPolicy.OPEN_NORMAL or not end or not end <= now < session.next_open_at:
        return None
    after = evaluate_market_session_for_symbol(GOLD, now=end + timedelta(seconds=1))
    if after.order_policy == OrderPolicy.MARKET_CLOSED and after.next_open_at == session.next_open_at:
        return end
    return None


def _get(path, params):
    import requests
    from market_data.feeds import MASSIVE_API_KEY
    if not MASSIVE_API_KEY:
        raise ValueError('No configured quote provider')
    with requests.get('https://api.massive.com' + path, params=params,
                      headers={'Authorization': 'Bearer ' + MASSIVE_API_KEY},
                      timeout=(3, 5), allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError('Quote service unavailable')
        body = response.json(parse_float=Decimal)
        if body.get('status') != 'OK':
            raise ValueError('Unconfirmed response')
        return body


def _download(end):
    """Verify the final quote, not merely a possibly incomplete OHLC close."""
    from market_data.feeds import _validate_quote_values, _massive_sym
    if _massive_sym(GOLD) != 'C:XAUUSD':
        return None
    # Only the last hour of a regular Friday. No holiday/older-day fallback.
    stop = int(end.timestamp())
    start = stop - 3600
    quotes = _get('/v3/quotes/C:XAUUSD', {
        'timestamp.gte': start * 10**9, 'timestamp.lt': stop * 10**9,
        'order': 'desc', 'sort': 'timestamp', 'limit': 1})
    if len(quotes.get('results', ())) != 1:
        return None
    q = quotes['results'][0]
    stamp = q['participant_timestamp']
    if type(stamp) is not int or not start * 10**9 <= stamp < stop * 10**9:
        return None
    bid, ask = q['bid_price'], q['ask_price']
    if not all(type(n) in (Decimal, int) for n in (bid, ask)):
        return None
    bid, ask = Decimal(bid), Decimal(ask)
    if not _validate_quote_values(GOLD, float(bid), float(ask)):
        return None
    bars = _get(f'/v2/aggs/ticker/C:XAUUSD/range/1/minute/{start*1000}/{stop*1000-1}',
                {'sort': 'desc', 'limit': 120})
    if bars.get('ticker') != 'C:XAUUSD' or not bars.get('results') or bars.get('next_url'):
        return None
    last = bars['results'][0]
    if last['t'] != stamp // (60 * 10**9) * 60000 or last['c'] != bid:
        return None
    observed = datetime.fromtimestamp(stamp // 10**9, utc.utc).replace(
        microsecond=stamp % 10**9 // 1000)
    return _Proof(end, observed, bid, ask, timezone.now(), time.monotonic())


async def _refresh(end):
    global _proof, _next_try
    try:
        result = await asyncio.to_thread(_download, end)
        if result is None or _weekend_close(timezone.now()) != end:
            _proof = None
            _next_try = time.monotonic() + 300
            return
        _proof = result
        _next_try = time.monotonic() + _REFRESH_SECONDS
        log.info('DEMO gold archive confirmed for crypto risk only, timestamp=%s', result.observed)
    except Exception as exc:
        # Do not expose provider headers/response or retain a failed confirmation.
        _proof = None
        _next_try = time.monotonic() + 60
        log.warning('DEMO gold close unavailable (%s)', type(exc).__name__)


def schedule_refresh():
    """Called by the feed reconciliation loop, never inside an order lock."""
    global _task, _next_try
    if time.monotonic() < _next_try or (_task is not None and not _task.done()):
        return
    end = _weekend_close(timezone.now())
    if end is None:
        return
    _next_try = time.monotonic() + 60
    _task = asyncio.create_task(_refresh(end))


def for_order(account_type, order_symbol):
    """Additional evidence for an existing demo gold position. Never executable."""
    proof = _proof
    if account_type != 'DEMO' or proof is None:
        return None
    from .models import LastKnownMarketPrice
    from market_data.feeds import _massive_sym, _validate_quote_values
    try:
        now = timezone.now()
        if (get_spec(order_symbol).asset_class != 'crypto'
                or _massive_sym(GOLD) != 'C:XAUUSD'
                or evaluate_market_session_for_symbol(order_symbol, now=now).order_policy != OrderPolicy.OPEN_NORMAL
                or not 0 <= time.monotonic() - proof.monotonic < _MAX_AGE
                or not 0 <= (now - proof.verified).total_seconds() < _MAX_AGE
                or not proof.close <= proof.verified <= now
                or proof.close != _weekend_close(now)):
            return None
        row = LastKnownMarketPrice.objects.filter(symbol=GOLD).first()
        if (not row or row.source != 'massive' or not row.observed_at
                or not 0 <= (row.observed_at - proof.observed).total_seconds() <= 60
                or row.observed_at >= proof.close
                or row.bid != proof.bid or row.ask != proof.ask
                or not row.bid <= row.mid <= row.ask
                or not _validate_quote_values(GOLD, float(row.bid), float(row.ask))):
            return None
        mid = (proof.bid + proof.ask) / 2
        tolerance = Decimal(str(get_spec(GOLD).tick_size)) / 2
        if abs(row.mid - mid) > tolerance:
            return None
        return {'bid': proof.bid, 'ask': proof.ask, 'mid': mid,
                'observed_at': proof.observed, 'state': 'MARKET_CLOSED_FROZEN'}
    except (KeyError, ArithmeticError, ValueError, TypeError, AttributeError):
        return None
