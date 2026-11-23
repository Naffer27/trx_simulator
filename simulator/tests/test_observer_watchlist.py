import ast
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import patch, Mock, AsyncMock
from django.test import SimpleTestCase, RequestFactory
from django.template.loader import get_template
from asgiref.sync import async_to_sync
from simulator import observer_quotes as q
from simulator.consumers import TradingConsumer

class ObserverWatchlistTests(SimpleTestCase):
    def setUp(self):
        self.flag=patch.dict(os.environ,{'MONEY_CRYPTO_QUOTE_OBSERVER':'1'});self.flag.start()
        self.addCleanup(self.flag.stop)
    def quote(self,**kw):
        return json.dumps(dict(symbol='SOLUSD',bid=72.79,ask=72.8,provider_time=time.time(),source='massive',diagnostic_only=True,**kw))
    def test_decimal_precision(self):
        data=q.safe_quote('SOLUSD',self.quote(),time.time())
        self.assertEqual(data['spread'],'0.01');self.assertTrue(data['readonly'])
    def test_stale_future_corrupt_fail_closed(self):
        data=json.loads(self.quote())
        for replacement in ({'provider_time':time.time()-16},{'provider_time':time.time()+10},{'bid':'NaN'},{'ask':1},{'symbol':'BTCUSD'},{'diagnostic_only':False},{'source':'fake'}):
            self.assertFalse(q.safe_quote('SOLUSD',json.dumps(dict(data,**replacement)),time.time())['fresh'])
        for raw in (None,'{}','garbage','[]','null'):
            self.assertFalse(q.safe_quote('SOLUSD',raw,time.time())['fresh'])
    def request(self,method='get',auth=True):
        r=getattr(RequestFactory(),method)('/api/observer-quotes/')
        r.user=SimpleNamespace(is_authenticated=auth)
        return r
    def test_auth_and_read_only(self):
        self.assertEqual(q.observer_quotes(self.request(auth=False)).status_code,302)
        self.assertEqual(q.observer_quotes(self.request('post')).status_code,405)
    def test_disabled_does_not_read_redis(self):
        with patch.dict(os.environ,{'MONEY_CRYPTO_QUOTE_OBSERVER':'0'}),patch('redis.Redis.from_url') as connect:
            response=q.observer_quotes(self.request());connect.assert_not_called()
            self.assertFalse(json.loads(response.content)['enabled'])
    def test_endpoint_reads_only_observer_keys(self):
        client=Mock();client.mget.return_value=[self.quote()]+[None]*5
        with self.settings(REDIS_URL='redis://localhost'),patch('redis.Redis.from_url',return_value=client):
            response=q.observer_quotes(self.request())
        self.assertEqual(client.mget.call_args.args[0],['trx:quote-observer:'+s for s in q.SYMBOLS])
        self.assertEqual([c[0] for c in client.method_calls],['mget','close'])
        self.assertIn('no-store',response['Cache-Control'])
        self.assertEqual(len(json.loads(response.content)['quotes']),6)
    def test_cache_failure_returns_unavailable(self):
        with self.settings(REDIS_URL='redis://localhost'),patch('redis.Redis.from_url',side_effect=Exception('offline')):
            response=q.observer_quotes(self.request())
        self.assertTrue(all(not x['fresh'] for x in json.loads(response.content)['quotes']))
    def test_market_pending_rejected_before_execution(self):
        for method,kind in [('_order_new','error'),('_order_pending_new','error_pending')]:
            for symbol in q.SYMBOLS:
                for side in ('buy','sell'):
                    consumer=TradingConsumer();consumer.symbol='BTCUSD';consumer.send_json=AsyncMock()
                    async_to_sync(getattr(consumer,method))({'symbol':symbol,'side':side,'qty':'invalid'})
                    self.assertEqual(consumer.send_json.call_args.args[0]['code'],'consultation_only')
                    self.assertEqual(consumer.send_json.call_args.args[0]['type'],kind)
    def test_existing_symbols_not_blocked(self):
        for s in ('BTCUSD','ETHUSD','EUR/USD','XAU/USD'):
            self.assertFalse(q.consultation_only(s))
    def test_templates_compile(self):
        for name in ('mobile','desktop_v2','observer_watchlist'):
            get_template('simulator/trade/'+name+'.html')
