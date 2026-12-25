"""Read-only USD marks. Never seed the trading feed or fetch indicative prices."""
import json
import logging
import time
from dataclasses import dataclass
from decimal import Decimal as D

from django.conf import settings
from market_data.feeds import get_feed_manager, _validate_quote_values
from .broker_exposure import REAL_MONEY_ACCOUNT_TYPES
from .crypto_runtime import contract
from .liquidity_engine import number, valuation

SCOPES = {"demo": ("DEMO",), "real": tuple(sorted(REAL_MONEY_ACCOUNT_TYPES)),
          "challenge": ("CHALLENGE",), "funded": ("FUNDED",)}
MAX_AGE = 15
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Mark:
    bid: D
    ask: D
    at: float

    @property
    def mid(self):
        return (self.bid + self.ask) / 2


def valid(symbol, bid, ask, source, at):
    if (not source or source in ("sim", "unknown", "None") or
            not 0 <= time.time() - float(at) <= MAX_AGE or
            not _validate_quote_values(symbol, float(bid), float(ask))):
        return None
    return Mark(D(str(bid)), D(str(ask)), float(at))


def marks(symbols):
    """Use the timestamped, atomic Redis snapshot for separate workers."""
    found = {}
    feed = get_feed_manager()
    for sym in symbols:
        q = feed.get_validated_quote(sym, max_age_seconds=MAX_AGE)
        if q:
            mark = valid(sym, q.bid, q.ask, q.source, q.timestamp)
            if mark:
                found[sym] = mark
    missing = sorted(set(symbols) - found.keys())
    url = getattr(settings, "REDIS_URL", "")
    if missing and url:
        import redis
        try:
            with redis.from_url(url, socket_timeout=.4, socket_connect_timeout=.4) as store:
                raw = store.mget(["trx:conversion:" + s for s in missing])
        except (redis.RedisError, ValueError, OSError):
            log.warning("Hedge demo: shared prices unavailable")
            return found
        for sym, data in zip(missing, raw):
            if not data:
                continue
            try:
                q = json.loads(data)
                mark = valid(sym, q["bid"], q["ask"], q["source"], q["time"])
                if mark:
                    found[sym] = mark
            except (KeyError, ValueError, TypeError, ArithmeticError):
                continue
    return found


def position_usd(position, mark):
    if position.side not in ("BUY", "SELL"):
        raise ValueError("Lado inválido")
    size = number(contract(position), positive=True)
    qty = number(position.qty, positive=True)
    return valuation(position.symbol, qty, mark.mid, contract_size=size)
