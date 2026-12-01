import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch, MagicMock
from django.test import SimpleTestCase
from market_data import feeds


class BoundedPriceCacheTests(SimpleTestCase):
    def test_slow_writer_keeps_latest_snapshot_per_symbol(self):
        entered, release = threading.Event(), threading.Event()
        writes = []
        def writer(*args):
            writes.append(args)
            if len(writes) == 1:
                entered.set()
                if not release.wait(5):
                    raise AssertionError('writer release timed out')
        with ThreadPoolExecutor(max_workers=1) as pool:
            with patch.object(feeds, '_redis_write_pool', pool), patch.object(feeds, '_write_price_cache_sync', writer):
                try:
                    asyncio.run(feeds._write_price_cache('BTCUSD', 1, 2, 'massive'))
                    self.assertTrue(entered.wait(2))
                    async def burst():
                        for n in range(10000):
                            await feeds._write_price_cache('BTCUSD', n, n + 1, 'massive')
                            await feeds._write_price_cache('ETHUSD', n, n + 1, 'massive')
                    asyncio.run(burst())
                    self.assertEqual(len(feeds._price_cache_pending), 2)
                    self.assertEqual(pool._work_queue.qsize(), 0)
                finally:
                    release.set()
                    pool.shutdown(wait=True)
        self.assertEqual([(w[0], w[1]) for w in writes], [('BTCUSD', 1), ('BTCUSD', 9999), ('ETHUSD', 9999)])
        self.assertFalse(feeds._price_cache_draining)

    def test_delayed_snapshot_does_not_get_new_timestamp_or_full_ttl(self):
        client = MagicMock()
        with patch('redis.from_url', return_value=client), patch.object(feeds.time, 'time', return_value=120), patch.object(feeds, 'ACTIVE_FX_CROSSES', ('EUR/JPY',)):
            feeds._write_price_cache_sync('EUR/JPY', 160, 161, 'massive', 100)
        calls = client.pipeline.return_value.setex.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0].args[1], feeds._PRICE_CACHE_TTL - 20)

    def test_expired_snapshot_is_not_written(self):
        with patch('redis.from_url') as connect, patch.object(feeds.time, 'time', return_value=1000):
            feeds._write_price_cache_sync('BTCUSD', 1, 2, 'massive', 1)
        connect.assert_not_called()
