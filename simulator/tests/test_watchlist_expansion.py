import json
from decimal import Decimal
from unittest.mock import patch
from django.test import TestCase, SimpleTestCase, override_settings
from django.urls import reverse
from market_data.symbol_specs import allowed_symbols, get_spec, EXPANSION_SYMBOLS
from market_data.feeds import _massive_sym, _massive_ws_param, _validate_quote_values
from simulator import pnl_engine
from simulator.models import Position, Trade, LedgerEntry, BrokerLedger, PendingOrder
from simulator.consumers import TradingConsumer, _trigger_pending_order_core
from simulator.spread_engine import opening_spread_revenue
from . import test_crypto_runtime_integration as helpers
from .factories import make_spread_config, make_position

@override_settings(CRYPTO_SPOT_TERMS_V2_ENABLED=True, WATCHLIST_TERMS_V4_ENABLED=False)
class ExpansionTests(TestCase):
    quote=helpers.CryptoIntegrationTests.quote
    def open(self, qty=.01, symbol='NZD/USD', price=.62, side='buy', quote=None):
        fee=self.c.commission_for(symbol,qty,price)
        result=TradingConsumer._db_open_position_atomic.__wrapped__(self.c,symbol,side,qty,price,None,None,fee,0,execution_quote=quote or self.quote(price,symbol,width=.0001))
        self.assertTrue(result['ok'],result)
        return Position.objects.get(pk=result['position_id'])
    close=helpers.CryptoIntegrationTests.close
    total=helpers.CryptoIntegrationTests.total
    def setUp(self):
        from simulator.spread_config_cache import reset_for_tests
        reset_for_tests(); self.addCleanup(reset_for_tests)
        helpers.CryptoIntegrationTests.setUp(self)
        self.account.leverage=500;self.account.save(update_fields=['leverage'])
        self.c.account.update(leverage=500,commercial_pricing_fields=self.account.commercial_profile_snapshot)

    def test_provider_routing_and_price_validation(self):
        self.assertTrue(EXPANSION_SYMBOLS <= allowed_symbols())
        for symbol,price in [('USD/CAD',1.37),('USD/CHF',.90),('NZD/USD',.62),('XAG/USD',30)]:
            self.assertEqual(_massive_sym(symbol),'C:'+symbol.replace('/',''))
            self.assertEqual(_massive_ws_param(symbol),'C.'+symbol)
            self.assertTrue(_validate_quote_values(symbol,price,price+.0001))
            self.assertFalse(_validate_quote_values(symbol,float('nan'),price))

    def test_margin_in_usd_not_quote_currency(self):
        for symbol,price,lev,expected in [('USD/CAD',1.37,500,2),('USD/CHF',.90,500,2),('NZD/USD',.62,500,1.24),('XAG/USD',30,100,15)]:
            margin,error=pnl_engine.calculate_required_margin(symbol,price,.01,lev,'USD')
            self.assertIsNone(error);self.assertAlmostEqual(margin,expected)

    def test_each_open_close_commissions_and_converted_pnl(self):
        for sym,entry,exit_price,pnl in [('USD/CAD',1.37,1.38,'7.25'),('USD/CHF',.90,.91,'10.99'),('NZD/USD',.62,.63,'10'),('XAG/USD',30,30.10,'5')]:
            with self.subTest(symbol=sym):
                p=self.open(symbol=sym,price=entry,quote=self.quote(entry,sym,width=.0001))
                self.assertIsNone(p.execution_terms)
                self.assertTrue(self.close(p,price=exit_price)['ok'])
                self.assertEqual(Trade.objects.latest('pk').profit_loss,Decimal(pnl))
        self.assertEqual(self.total(BrokerLedger,revenue_type=BrokerLedger.REV_COMMISSION),Decimal('.28'))
        self.assertEqual(self.total(LedgerEntry,event_type=LedgerEntry.EV_COMMISSION),Decimal('-.28'))

    def test_fx_markup_conversion(self):
        self.assertAlmostEqual(opening_spread_revenue('USD/CAD',.01,2,1.37),.1/1.37,places=7)
        self.assertAlmostEqual(opening_spread_revenue('USD/CHF',.01,2,.9),.1/.9,places=7)
        with self.assertRaises(ValueError):opening_spread_revenue('USD/CHF',.01,2,0)

    def test_pending_conversion_and_no_duplicate_charge(self):
        make_spread_config(symbol='USD/CAD',spread_pips=Decimal('2'))
        po=PendingOrder.objects.create(account=self.account,symbol='USD/CAD',side='BUY',order_type='LIMIT',qty=Decimal('.01'),trigger_price=Decimal('1.37'))
        with override_settings(PENDING_ORDER_SPREAD_FEE_ENABLED=False):
            r=_trigger_pending_order_core(po.pk,1.37,execution_quote=self.quote(1.37,'USD/CAD',width=.0001))
            self.assertTrue(r['ok'],r)
            count=LedgerEntry.objects.count()
            self.assertFalse(_trigger_pending_order_core(po.pk,1.37,execution_quote=self.quote(1.37,'USD/CAD'))['ok'])
            self.assertEqual(LedgerEntry.objects.count(),count)
        self.assertEqual(self.total(BrokerLedger,revenue_type=BrokerLedger.REV_SPREAD),Decimal('.07'))

    def test_previous_positions_not_modified_by_new_open(self):
        old=make_position(account=self.account,symbol='ETHUSD',qty=Decimal('.01'),avg_price=Decimal('1800'))
        before=Position.objects.filter(pk=old.pk).values().get()
        with patch('simulator.broker_exposure._resolve_symbol_prices',return_value={'ETHUSD':(1800,'FRESH')}),patch.object(self.c._feed,'last_bid',return_value=1800):
            self.open(symbol='NZD/USD',price=.62,quote=self.quote(.62,'NZD/USD',width=.0001))
        self.assertEqual(Position.objects.filter(pk=old.pk).values().get(),before)
        self.assertTrue(self.close(old,price=1900)['ok'])
        self.assertEqual(Trade.objects.latest('pk').profit_loss,Decimal('1'))

    def test_insufficient_margin_no_writes(self):
        self.account.balance=Decimal('1');self.account.save(update_fields=['balance'])
        r=TradingConsumer._db_open_position_atomic.__wrapped__(self.c,'XAG/USD','buy',.01,30,None,None,0,0,execution_quote=self.quote(30,'XAG/USD',width=.001))
        self.assertFalse(r['ok']);self.assertFalse(Position.objects.exists());self.assertFalse(LedgerEntry.objects.exists())

    def test_dashboard_catalog_contains_four_instruments(self):
        self.client.force_login(self.account.user)
        response=self.client.get(reverse('simulator:dashboard_account',args=[self.account.pk]))
        self.assertEqual(response.status_code,200)
        symbols={row['symbol'] for row in json.loads(response.context['mobile_allowed_symbols_json'])}
        self.assertTrue(EXPANSION_SYMBOLS <= symbols)
        self.assertTrue(EXPANSION_SYMBOLS <= set(response.context['dashboard_symbol_names']))

    def test_product_commission_rates_are_preserved(self):
        for per_lot,expected in [(7,.07),(3.5,.04),(0,0)]:
            self.c.account['commercial_pricing_fields']['commission_per_lot']=per_lot
            for symbol in EXPANSION_SYMBOLS:
                self.assertAlmostEqual(self.c.commission_for(symbol,.01,1),expected)

    def test_observed_provider_quotes_pass_integrity_gate(self):
        for symbol,bid,ask in [('USD/CAD',1.4347,1.4352),('USD/CHF',.84394,.84409),('NZD/USD',.54841,.54850),('XAG/USD',43.9047,43.9198)]:
            self.assertTrue(_validate_quote_values(symbol,bid,ask))

    def test_market_and_pending_spread_charge_match(self):
        make_spread_config(symbol='USD/CHF',spread_pips=Decimal('2'))
        from simulator.spread_config_cache import refresh_cache_sync
        refresh_cache_sync()
        p=self.open(symbol='USD/CHF',price=.9,quote=self.quote(.9,'USD/CHF',width=.0001))
        self.assertEqual(self.total(BrokerLedger,revenue_type=BrokerLedger.REV_SPREAD),Decimal('.11'))
        self.close(p,price=.9)
        po=PendingOrder.objects.create(account=self.account,symbol='USD/CHF',side='BUY',order_type='LIMIT',qty=Decimal('.01'),trigger_price=Decimal('.9'))
        result=_trigger_pending_order_core(po.pk,.9,execution_quote=self.quote(.9,'USD/CHF',width=.0001))
        self.assertTrue(result['ok'],result)
        self.assertEqual(self.total(BrokerLedger,revenue_type=BrokerLedger.REV_SPREAD),Decimal('.22'))

    def test_mobile_and_v2_render_expansion_catalog(self):
        from .test_pre_vps_polish_03c2_3_mobile_symbol_selector import IPHONE_UA
        self.client.force_login(self.account.user)
        for route,ua in [('dashboard_account',IPHONE_UA),('dashboard_v2_account','Desktop')]:
            response=self.client.get(reverse('simulator:'+route,args=[self.account.pk]),HTTP_USER_AGENT=ua)
            self.assertEqual(response.status_code,200)
            for symbol in EXPANSION_SYMBOLS:
                self.assertContains(response,symbol)
