"""Regression: display watchers must not fill Channels queues during tick bursts."""
from unittest.mock import AsyncMock, patch
from asgiref.sync import async_to_sync
from channels.layers import InMemoryChannelLayer
from django.test import SimpleTestCase
from market_data.feeds import FeedManager


class WatchlistBackpressureTests(SimpleTestCase):
    def test_display_has_no_event_queue_and_trading_keeps_every_event(self):
        async def run():
            feed = FeedManager()
            layer = InMemoryChannelLayer(capacity=2)
            viewer = await layer.new_channel()
            trader = await layer.new_channel()
            with patch.object(feed, '_ensure_running'), patch.object(feed, '_stop') as stop, patch.object(feed, 'sync_position_symbol_from_db_async', new=AsyncMock()), patch.object(feed, 'has_position_ref', return_value=False):
                await feed.subscribe('ETHUSD', layer, viewer, receive_events=False)
                await feed.subscribe('ETHUSD', layer, trader)
                # A slow display does not consume any events. The trading
                # consumer still gets the entire sequence without dropped ticks.
                for n in range(500):
                    await layer.group_send(feed.group_for('ETHUSD'), {'type': 'price.tick', 'n': n})
                    self.assertEqual((await layer.receive(trader))['n'], n)
                self.assertNotIn(viewer, layer.channels)
                self.assertEqual(feed._counts['ETHUSD'], 2)
                await feed.unsubscribe('ETHUSD', layer, viewer, receive_events=False)
                stop.assert_not_called()
                self.assertEqual(feed._counts['ETHUSD'], 1)
                await feed.unsubscribe('ETHUSD', layer, trader)
                stop.assert_called_once_with('ETHUSD')
        async_to_sync(run)()

    def test_display_release_keeps_open_position_feed(self):
        async def run():
            feed = FeedManager()
            layer = InMemoryChannelLayer()
            with patch.object(feed, '_ensure_running'), patch.object(feed, '_stop') as stop, patch.object(feed, 'has_position_ref', return_value=True):
                await feed.subscribe('ETHUSD', layer, 'display', receive_events=False)
                await feed.unsubscribe('ETHUSD', layer, 'display', receive_events=False)
                stop.assert_not_called()
        async_to_sync(run)()
    def test_refresh_uses_latest_validated_quote_without_event_queue(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from simulator.watchlist_consumer import WatchlistConsumer
        async def run():
            consumer = WatchlistConsumer()
            consumer.subscribed = {'ETHUSD', 'BTCUSD'}
            consumer.feed = MagicMock()
            consumer.price_tick = AsyncMock()
            quote = SimpleNamespace(bid=1700, ask=1701, timestamp=123, source='massive')
            consumer.feed.get_validated_quote.side_effect = lambda symbol, **kw: quote if symbol == 'ETHUSD' else None
            await consumer.refresh_quotes()
            consumer.price_tick.assert_awaited_once_with({'symbol':'ETHUSD','bid':1700,'ask':1701,'time':123,'source':'massive'})
            quote.bid=1702
            quote.ask=1703
            await consumer.refresh_quotes()
            self.assertEqual(consumer.price_tick.await_args.args[0]['bid'],1702)
            for call in consumer.feed.get_validated_quote.call_args_list:
                self.assertEqual(call.kwargs, {'max_age_seconds':15})
        async_to_sync(run)()
