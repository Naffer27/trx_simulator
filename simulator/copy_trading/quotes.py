"""Display-only price leases. COPY publishes symbols, never accounts or orders."""
import asyncio
import logging
import time

import redis
import redis.asyncio as aioredis
from channels.layers import get_channel_layer
from django.conf import settings

SYMBOLS = ("EUR/USD", "GBP/USD", "BTCUSD", "ETHUSD", "XAU/USD")
DEMAND = "trx:copy_demo:needed:v1"
PROBE = "trx:copy_demo:probe:v1"
LEASE = 45
log = logging.getLogger(__name__)
_task = None


def renew(symbols, *, probe=False):
    names = sorted(set(symbols).intersection(SYMBOLS))
    if not names or not settings.REDIS_URL:
        return False
    try:
        with redis.from_url(settings.REDIS_URL, socket_timeout=.35, socket_connect_timeout=.35) as cache:
            return bool(cache.setex(PROBE if probe else DEMAND, LEASE, ",".join(names)))
    except (redis.RedisError, OSError, ValueError):
        return False


def requested(values):
    symbols = set()
    for data in values:
        if isinstance(data, bytes) and len(data) <= 128:
            symbols.update(data.decode("ascii", errors="replace").split(","))
    return symbols.intersection(SYMBOLS)


async def reconcile(feed, layer, held, wanted):
    # Only ever acquire/release our own display reference, just like the watchlist.
    for symbol in sorted(wanted.intersection(SYMBOLS) - held):
        await feed.subscribe(symbol, layer, "copy.prices", receive_events=False)
        held.add(symbol)
    for symbol in sorted(held - wanted):
        # The manager decrements its counter before awaiting the position guard.
        # Never decrement twice if that guard fails.
        held.remove(symbol)
        await feed.unsubscribe(symbol, layer, "copy.prices", receive_events=False)


async def watch():
    from market_data.feeds import get_feed_manager
    held = set()
    last_ok = time.monotonic()
    while True:
        try:
            async with aioredis.from_url(settings.REDIS_URL, socket_timeout=.5,
                                         socket_connect_timeout=.5) as cache:
                while True:
                    wanted = requested(await cache.mget([DEMAND, PROBE]))
                    last_ok = time.monotonic()
                    if wanted or held:
                        await reconcile(get_feed_manager(), get_channel_layer(), held, wanted)
                    await asyncio.sleep(1)
        except Exception:
            log.warning("COPY DEMO: reintentando suscripciones de precios", exc_info=True)
            if held and time.monotonic() - last_ok > LEASE:
                try:
                    await reconcile(get_feed_manager(), get_channel_layer(), held, set())
                except Exception:
                    log.exception("COPY DEMO: no se pudo liberar la suscripción")
            await asyncio.sleep(5)


def start():
    global _task
    if settings.REDIS_URL and (_task is None or _task.done()):
        _task = asyncio.get_running_loop().create_task(watch(), name="copy_display_quotes")
