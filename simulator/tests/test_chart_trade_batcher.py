import asyncio
from unittest.mock import AsyncMock
from django.test import SimpleTestCase
from market_data.feeds import _ChartTradeBatcher
from simulator.tests.test_massive_crypto_trade_candles_01 import _trade_consumer


class ChartBatchTests(SimpleTestCase):
    def test_ohlcv_matches_individual_trades_across_candle_boundary(self):
        async def scenario():
            raw, batched = _trade_consumer(), _trade_consumer()
            async def emit(symbol, price, size, ts, **extra):
                await batched.price_trade(dict(symbol=symbol, price=price, size=size, time=ts, **extra))
            batch = _ChartTradeBatcher(emit)
            for ts, price, size in [(59,100,1),(59,120,2),(59,90,3),(59,110,4),(60,112,5),(60,108,6)]:
                await raw.price_trade(dict(symbol='BTCUSD',price=price,size=size,time=ts))
                batch.add('BTCUSD',price,size,ts)
                if ts == 59 and price == 110:
                    await batch.flush()
                    self.assertEqual(raw._trade_agg, batched._trade_agg)
            await batch.flush()
            self.assertEqual(raw._trade_agg, batched._trade_agg)
            self.assertIsNone(batched.bid)
            self.assertIsNone(batched.ask)
        asyncio.run(scenario())

    def test_slow_delivery_does_not_block_add_and_shutdown_drains_tail(self):
        async def scenario():
            entered, release = asyncio.Event(), asyncio.Event()
            delivered=[]
            async def emit(*args, **kwargs):
                entered.set()
                await release.wait()
                delivered.append(args)
            batch=_ChartTradeBatcher(emit, interval=.001)
            batch.add('BTCUSD',100,1,1)
            task=asyncio.create_task(batch.run())
            await entered.wait()
            for i in range(1000):
                batch.add('BTCUSD',101,1,2)
            self.assertEqual(len(batch.pending),1)
            stopping=asyncio.create_task(batch.stop(task))
            await asyncio.sleep(0)
            release.set()
            await stopping
            self.assertEqual(len(delivered),2)
            self.assertEqual(delivered[1][2],1000)
            self.assertFalse(batch.pending)
        asyncio.run(scenario())

    def test_buffer_is_bounded(self):
        batch=_ChartTradeBatcher(AsyncMock(),capacity=2)
        batch.add('BTCUSD',100,1,1)
        batch.add('BTCUSD',100,1,2)
        with self.assertRaisesRegex(RuntimeError,'chart_trade_buffer_full'):
            batch.add('BTCUSD',100,1,3)
        self.assertEqual(len(batch.pending),2)
