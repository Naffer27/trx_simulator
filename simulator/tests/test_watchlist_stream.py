import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, MagicMock
from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.test import SimpleTestCase, override_settings
from simulator.watchlist_consumer import WatchlistConsumer,display_quote

@override_settings(CHANNEL_LAYERS={'default':{'BACKEND':'channels.layers.InMemoryChannelLayer'}})
class WatchlistStreamTests(SimpleTestCase):
    def connection(self,user=None):
        c=WebsocketCommunicator(WatchlistConsumer.as_asgi(),'/ws/watchlist/7/')
        c.scope['user']=user or SimpleNamespace(is_authenticated=True,pk=12)
        c.scope['url_route']={'kwargs':{'account_id':'7'}}
        return c
    def test_anonymous_and_other_account_denied(self):
        async def run():
            c=self.connection(SimpleNamespace(is_authenticated=False))
            self.assertEqual(await c.connect(),(False,4401));await c.disconnect()
            with patch('simulator.watchlist_consumer.read_account',new=AsyncMock(return_value=None)) as read:
                c=self.connection();self.assertEqual(await c.connect(),(False,4403))
                read.assert_awaited_once_with(12,'7');await c.disconnect()
        async_to_sync(run)()
    def test_one_connection_subscribes_many_and_rejects_order_messages(self):
        feed=MagicMock();feed.subscribe=AsyncMock();feed.unsubscribe=AsyncMock();feed.get_validated_quote.return_value=None
        async def run():
            with patch('simulator.watchlist_consumer.read_account',new=AsyncMock(return_value={})),patch('simulator.watchlist_consumer.allowed_symbols',return_value={'BTCUSD','ETHUSD','SOLUSD'}),patch('simulator.watchlist_consumer.get_feed_manager',return_value=feed):
                c=self.connection();self.assertTrue((await c.connect())[0])
                await c.send_json_to({'action':'order:new','symbol':'SOLUSD'})
                self.assertEqual((await c.receive_json_from())['code'],'read_only_stream')
                self.assertEqual(feed.subscribe.await_count,3)
                await c.disconnect();self.assertEqual(feed.unsubscribe.await_count,3)
        async_to_sync(run)()
    def test_stale_and_sim_prices_hidden(self):
        account={'commercial_pricing_fields':{}}
        for age,source in [(20,'massive'),(0,'sim')]:
            self.assertIsNone(display_quote(account,{'symbol':'BTCUSD','bid':60000,'ask':60001,'time':time.time()-age,'source':source}))
    def test_versioned_prices_use_same_execution_context(self):
        event={'symbol':'SOLUSD','bid':73,'ask':73.02,'time':time.time(),'source':'massive'}
        with patch('simulator.watchlist_consumer.crypto_runtime.opening_terms',return_value=object()),patch('simulator.watchlist_consumer._get_spread_config',return_value=None),patch('simulator.crypto_spread.quote_context',return_value={'executable_bid':72.99,'executable_ask':73.03}) as context:
            q=display_quote({'commercial_pricing_fields':{}},event)
            self.assertEqual((q['bid'],q['ask']),(72.99,73.03));context.assert_called_once()
