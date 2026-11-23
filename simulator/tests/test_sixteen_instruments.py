"""Sixteen-instrument integration on disposable accounts and synthetic quotes."""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from django.test import TestCase, SimpleTestCase, override_settings
from market_data.expansion_catalog import FX_CROSSES, CRYPTO_ADDITIONS, SIXTEEN_SYMBOLS, conversion_dependency
from market_data.symbol_specs import get_spec, allowed_symbols
from market_data.feeds import _massive_sym, _massive_ws_param
from simulator import crypto_runtime, pnl_engine
from simulator.crypto_spread import quote_context
from simulator.fx_conversion import ConversionUnavailable, conversion_rate
from simulator.opening_charges import PendingSpreadUnavailable
from simulator.models import Position, Trade, LedgerEntry, BrokerLedger, PendingOrder
from simulator.consumers import TradingConsumer, _trigger_pending_order_core
from . import test_watchlist_expansion as expansion
from .factories import make_position

RATES={'GBP/USD':Decimal('1.3'),'USD/JPY':Decimal('160'),'AUD/USD':Decimal('.65'),'USD/CAD':Decimal('1.4'),'USD/CHF':Decimal('.9')}
def rate(symbol):
    pair=conversion_dependency(symbol)
    return pair,RATES[pair]
def cases():
    for symbol in FX_CROSSES:
        yield symbol,160 if symbol.endswith('JPY') else 1.2,.01 if symbol.endswith('JPY') else .0001
    for symbol,values in CRYPTO_ADDITIONS.items():
        yield symbol,values[5],values[2]*2

@override_settings(WATCHLIST_SIXTEEN_ENABLED=True)
class SixteenIntegrationTests(TestCase):
    open=expansion.ExpansionTests.open
    close=expansion.ExpansionTests.close
    total=expansion.ExpansionTests.total
    quote=expansion.ExpansionTests.quote
    def setUp(self):
        expansion.ExpansionTests.setUp(self)
        p=patch('simulator.fx_conversion.conversion_rate',side_effect=rate)
        p.start();self.addCleanup(p.stop)

    def test_all_contracts_caps_and_account_cap(self):
        for symbol,price,width in cases():
            spec=crypto_runtime.order_spec(self.account,symbol)
            self.assertEqual(spec.contract_size,100000 if symbol in FX_CROSSES else CRYPTO_ADDITIONS[symbol][0])
            self.assertEqual(spec.max_leverage,500 if symbol in FX_CROSSES else CRYPTO_ADDITIONS[symbol][1])
            self.assertEqual(spec.min_lot,.01)
            self.assertEqual(spec.lot_step,.01)
            self.assertEqual(spec.max_lot,250)
            self.assertTrue(crypto_runtime.available_margin_enabled(self.account,symbol))
        self.account.leverage=10
        for symbol in SIXTEEN_SYMBOLS:
            self.assertEqual(crypto_runtime.order_spec(self.account,symbol).max_leverage,10)
        self.assertEqual(get_spec('SOLUSD').contract_size,1)

    def test_buy_sell_open_close_and_accounting_for_every_symbol(self):
        for symbol,price,width in cases():
            for side in ('buy','sell'):
                with self.subTest(symbol=symbol,side=side):
                    entry=price if side=='buy' else price-width
                    quote=self.quote(price,symbol,width)
                    self.account.refresh_from_db();before=self.account.balance
                    before_fees=self.total(BrokerLedger,revenue_type=BrokerLedger.REV_COMMISSION)
                    p=self.open(symbol=symbol,price=entry,side=side,quote=quote)
                    self.assertEqual(p.execution_terms['version'],6)
                    terms=crypto_runtime.stored_terms(p)
                    exit_price=entry+width if side=='buy' else entry-width
                    expected=pnl_engine.calculate_position_pnl(side,entry,exit_price,.01,symbol,'USD',contract_size=crypto_runtime.contract(p)).pnl_account.quantize(Decimal('.01'))
                    fees=terms.commission(.01,entry)+terms.commission(.01,exit_price,closing=True)
                    self.assertTrue(self.close(p,price=exit_price,daemon=side=='sell')['ok'])
                    trade=Trade.objects.latest('pk')
                    self.assertEqual(trade.profit_loss,expected)
                    self.assertEqual(trade.execution_terms,p.execution_terms)
                    self.assertEqual(self.total(BrokerLedger,revenue_type=BrokerLedger.REV_COMMISSION)-before_fees,fees)
                    self.account.refresh_from_db()
                    self.assertEqual(self.account.balance,before+expected-fees)
                    count=LedgerEntry.objects.count()
                    self.close(p,price=exit_price)
                    self.assertEqual(LedgerEntry.objects.count(),count)

    def test_margin_available_with_small_balance_and_no_overdraft(self):
        for symbol,price,width in cases():
            self.account.balance=Decimal('17.65');self.account.save(update_fields=['balance'])
            p=self.open(symbol=symbol,price=price,quote=self.quote(price,symbol,width))
            self.assertTrue(self.close(p,price=price)['ok'])
        self.account.balance=Decimal('.01');self.account.save(update_fields=['balance'])
        before=LedgerEntry.objects.count()
        for symbol,price,width in cases():
            r=TradingConsumer._db_open_position_atomic.__wrapped__(self.c,symbol,'buy',.01,price,None,None,0,0,execution_quote=self.quote(price,symbol,width))
            self.assertFalse(r['ok'],symbol)
        self.assertFalse(Position.objects.exists())
        self.assertEqual(LedgerEntry.objects.count(),before)

    def test_mobile_and_desktop_render_contracts_and_lot_sizes(self):
        import json
        from django.urls import reverse
        from .test_pre_vps_polish_03c2_3_mobile_symbol_selector import IPHONE_UA
        self.client.force_login(self.account.user)
        for route,ua in [('dashboard_account',IPHONE_UA),('dashboard_v2_account','Desktop')]:
            response=self.client.get(reverse('simulator:'+route,args=[self.account.pk]),HTTP_USER_AGENT=ua)
            self.assertEqual(response.status_code,200)
            contracts=json.loads(response.context['contract_size_json'])
            lots=json.loads(response.context['crypto_order_specs_json'])
            for symbol in SIXTEEN_SYMBOLS:
                self.assertContains(response,symbol)
                self.assertEqual(contracts[symbol],100000 if symbol in FX_CROSSES else CRYPTO_ADDITIONS[symbol][0])
                self.assertEqual(lots[symbol]['min'],.01)

    def test_cross_margin_and_pnl_in_usd(self):
        margin,error=pnl_engine.calculate_required_margin('EUR/JPY',170,.01,500,'USD')
        self.assertIsNone(error);self.assertAlmostEqual(margin,2.125)
        p=self.open(symbol='EUR/JPY',price=170,quote=self.quote(170,'EUR/JPY',.01))
        self.assertTrue(self.close(p,price=171)['ok'])
        self.assertEqual(Trade.objects.latest('pk').profit_loss,Decimal('6.25'))

    def test_pending_orders_once_for_all_symbols(self):
        for symbol,price,width in cases():
            po=PendingOrder.objects.create(account=self.account,symbol=symbol,side='BUY',order_type='LIMIT',qty=Decimal('.01'),trigger_price=Decimal(str(price)))
            q=self.quote(price,symbol,width)
            result=_trigger_pending_order_core(po.pk,price,execution_quote=q)
            self.assertTrue(result['ok'],(symbol,result))
            p=Position.objects.get(account=self.account,symbol=symbol)
            self.assertEqual(p.execution_terms['version'],6)
            count=LedgerEntry.objects.count()
            self.assertFalse(_trigger_pending_order_core(po.pk,price,execution_quote=q)['ok'])
            self.assertEqual(LedgerEntry.objects.count(),count)
            self.close(p,price=price)

    def test_dynamic_width_and_stale_quotes_for_all_symbols(self):
        for symbol,price,width in cases():
            a=quote_context(symbol,self.quote(price,symbol,width),{},None)
            b=quote_context(symbol,self.quote(price,symbol,width*2),{},None)
            self.assertTrue(a['dynamic_spread_enabled'])
            self.assertNotEqual(a['raw_bid'],b['raw_bid'])
            q=self.quote(price,symbol,width);q['time']-=60
            with self.assertRaises(PendingSpreadUnavailable):quote_context(symbol,q,{},None)

    def test_frozen_terms_and_partial_close(self):
        p=self.open(symbol='SOLUSD',price=100,qty=.02,quote=self.quote(100,'SOLUSD',.002))
        with override_settings(WATCHLIST_SIXTEEN_ENABLED=False):
            self.assertEqual(crypto_runtime.position_leverage(p,1),100)
            self.assertTrue(self.close(p,price=101,qty=.01)['ok'])
            p.refresh_from_db()
            self.assertTrue(self.close(p,price=101,qty=.01,daemon=True)['ok'])
        self.assertEqual(self.total(BrokerLedger,revenue_type=BrokerLedger.REV_COMMISSION),Decimal('1.40'))
        self.assertEqual(sum(t.profit_loss for t in Trade.objects.all()),Decimal('20'))

    def test_old_sol_keeps_contract_and_no_closing_fee(self):
        old=make_position(account=self.account,symbol='SOLUSD',qty=Decimal('.1'),avg_price=Decimal('100'))
        before=Position.objects.filter(pk=old.pk).values().get()
        with patch('simulator.broker_exposure._resolve_symbol_prices',return_value={'SOLUSD':(100,'FRESH')}),patch.object(self.c._feed,'last_bid',return_value=100):
            p=self.open(symbol='SOLUSD',price=100,quote=self.quote(100,'SOLUSD',.002))
        self.assertNotEqual(p.pk,old.pk)
        self.assertEqual(Position.objects.filter(pk=old.pk).values().get(),before)
        fees=self.total(BrokerLedger,revenue_type=BrokerLedger.REV_COMMISSION)
        self.close(old,price=110)
        self.assertEqual(Trade.objects.latest('pk').profit_loss,Decimal('1'))
        self.assertEqual(self.total(BrokerLedger,revenue_type=BrokerLedger.REV_COMMISSION),fees)

    def test_catalog_and_provider_mapping(self):
        self.assertTrue(SIXTEEN_SYMBOLS <= allowed_symbols())
        for symbol in FX_CROSSES:
            self.assertEqual(_massive_sym(symbol),'C:'+symbol.replace('/',''))
            self.assertEqual(_massive_ws_param(symbol),'C.'+symbol)
        from market_data import feeds
        self.assertTrue(set(CRYPTO_ADDITIONS) <= feeds._MASSIVE_CRYPTO_ENABLED_SYMBOLS)

    def test_missing_conversion_never_settles_as_zero(self):
        p=self.open(symbol='EUR/JPY',price=170,quote=self.quote(170,'EUR/JPY',.01))
        self.account.refresh_from_db();before=self.account.balance
        count=LedgerEntry.objects.count()
        with patch('simulator.fx_conversion.conversion_rate',side_effect=ConversionUnavailable('unavailable')):
            self.assertFalse(self.close(p,price=171)['ok'])
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance,before)
        self.assertEqual(LedgerEntry.objects.count(),count)
        self.assertTrue(Position.objects.filter(pk=p.pk).exists())

class ConversionFreshnessTests(SimpleTestCase):
    @override_settings(REDIS_URL='')
    def test_missing_or_stale_or_simulated_conversion_rejected(self):
        import time
        for q in (None,SimpleNamespace(source='sim',timestamp=time.time(),bid=160,ask=160.1),SimpleNamespace(source='massive',timestamp=time.time()-60,bid=160,ask=160.1)):
            with patch('market_data.feeds.get_feed_manager') as manager:
                manager.return_value.get_validated_quote.return_value=q
                with self.assertRaises(ConversionUnavailable):conversion_rate('EUR/JPY')
    def test_validated_conversion_accepted(self):
        import time
        with patch('market_data.feeds.get_feed_manager') as manager:
            manager.return_value.get_validated_quote.return_value=SimpleNamespace(source='massive',timestamp=time.time(),bid=159.9,ask=160.1)
            self.assertEqual(conversion_rate('EUR/JPY'),('USD/JPY',Decimal('160')))

class ConversionFeedLifetimeTests(SimpleTestCase):
    def test_dependency_survives_until_last_cross_unsubscribes(self):
        import asyncio
        from unittest.mock import AsyncMock
        from market_data.feeds import FeedManager
        async def check():
            feed=FeedManager()
            async def hold(*args):await asyncio.Event().wait()
            with patch.object(feed,'_feed_loop',side_effect=hold),patch.object(feed,'_maybe_run_shadow_evaluation'):
                feed._ensure_running('EUR/JPY',None)
                feed._ensure_running('GBP/JPY',None)
                self.assertIn('USD/JPY',feed._tasks)
                feed._stop('EUR/JPY')
                self.assertIn('USD/JPY',feed._tasks)
                feed._stop('GBP/JPY')
                self.assertNotIn('USD/JPY',feed._tasks)
                await asyncio.sleep(0)
        asyncio.run(check())

from . import test_golden_marketdata_crypto_01_massive_crypto_live as crypto_feed_tests
from . import test_fix05b3_massive_forex_live as forex_feed_tests

class SixteenCryptoFeedTests(crypto_feed_tests._MassiveCryptoLiveTestsBase):
    _assert_symbol_broadcasts=crypto_feed_tests.SymbolNormalizationAndParsingTests._assert_symbol_broadcasts
    def test_each_crypto_quote_routes_correctly(self):
        import json,time
        for symbol,row in CRYPTO_ADDITIONS.items():
            self.fm=crypto_feed_tests.FeedManager()
            bid,ask=row[5],row[5]+row[2]*2
            event=json.dumps([{'ev':'XQ','pair':symbol[:-3]+'-USD','bp':bid,'ap':ask,'t':int(time.time()*1000),'x':1}])
            self._assert_symbol_broadcasts(symbol,event,bid,ask)
    def test_old_or_reordered_events_do_not_refresh_prices(self):
        import time
        now=int(time.time()*1000)
        for symbol in SIXTEEN_SYMBOLS:
            kind='C' if symbol in FX_CROSSES else 'XQ'
            self.assertFalse(self.fm._accept_expansion_event(symbol,{'ev':kind,'t':now-60000}))
            self.assertTrue(self.fm._accept_expansion_event(symbol,{'ev':kind,'t':now}))
            self.assertFalse(self.fm._accept_expansion_event(symbol,{'ev':kind,'t':now-1000}))

class SixteenForexFeedTests(forex_feed_tests._MassiveForexLiveTestsBase):
    _assert_symbol_broadcasts=forex_feed_tests.MultiSymbolParsingTests._assert_symbol_broadcasts
    def test_each_cross_quote_routes_correctly(self):
        import json,time
        for symbol in FX_CROSSES:
            self.fm=forex_feed_tests.FeedManager()
            bid=160 if symbol.endswith('JPY') else 1.2
            ask=bid+(.01 if symbol.endswith('JPY') else .0001)
            event=json.dumps([{'ev':'C','p':symbol,'b':bid,'a':ask,'t':int(time.time()*1000)}])
            self._assert_symbol_broadcasts(symbol,event,bid,ask)
