from decimal import Decimal
from unittest.mock import patch
from django.test import TestCase, override_settings
from market_data.symbol_specs import get_spec
from simulator import crypto_runtime
from simulator.crypto_spread import quote_context
from simulator.opening_charges import PendingSpreadUnavailable
from simulator.models import Position, Trade, LedgerEntry, BrokerLedger
from simulator.consumers import TradingConsumer
from .test_watchlist_expansion import ExpansionTests
from .factories import make_position

@override_settings(WATCHLIST_EXPANSION_TERMS_V5_ENABLED=True, WATCHLIST_TERMS_V4_ENABLED=False)
class DynamicExpansionTests(TestCase):
    setUp=ExpansionTests.setUp
    open=ExpansionTests.open
    close=ExpansionTests.close
    total=ExpansionTests.total
    quote=ExpansionTests.quote
    def test_contract_caps_and_available_margin(self):
        for symbol in ['USD/CAD','USD/CHF','NZD/USD','XAG/USD']:
            spec=crypto_runtime.order_spec(self.account,symbol)
            self.assertEqual(spec.contract_size,5000 if symbol=='XAG/USD' else 100000)
            self.assertEqual(spec.max_leverage,200 if symbol=='XAG/USD' else 500)
            self.assertTrue(crypto_runtime.available_margin_enabled(self.account,symbol))
        self.assertEqual(get_spec('XAG/USD').max_leverage,100)
        self.account.leverage=50
        self.assertEqual(crypto_runtime.order_spec(self.account,'XAG/USD').max_leverage,50)

    def test_small_balance_opens_and_closes_each_with_existing_fees(self):
        for symbol,price,width in [('USD/CAD',1.4352,.0005),('USD/CHF',.84409,.00015),('NZD/USD',.5485,.00009),('XAG/USD',43.9198,.0151)]:
            self.account.balance=Decimal('17.65');self.account.save(update_fields=['balance'])
            p=self.open(symbol=symbol,price=price,quote=self.quote(price,symbol,width=width))
            self.assertEqual(p.execution_terms['version'],5)
            self.assertTrue(self.close(p,price=price,daemon=True)['ok'])
            self.assertEqual(Trade.objects.latest('pk').execution_terms,p.execution_terms)
        self.assertEqual(self.total(BrokerLedger,revenue_type=BrokerLedger.REV_COMMISSION),Decimal('.28'))

    def test_insufficient_funds_still_rejected_without_writes(self):
        self.account.balance=Decimal('7');self.account.save(update_fields=['balance'])
        r=TradingConsumer._db_open_position_atomic.__wrapped__(self.c,'XAG/USD','buy',.01,44,None,None,0,0,execution_quote=self.quote(44,'XAG/USD',width=.015))
        self.assertFalse(r['ok']);self.assertFalse(Position.objects.exists());self.assertFalse(LedgerEntry.objects.exists())

    def test_snapshots_survive_flag_and_account_changes(self):
        p=self.open(symbol='XAG/USD',price=44,quote=self.quote(44,'XAG/USD',width=.015))
        with override_settings(WATCHLIST_EXPANSION_TERMS_V5_ENABLED=False):
            self.assertEqual(crypto_runtime.position_leverage(p,20),200)
            self.assertEqual(crypto_runtime.close_fee(p,.01,45),Decimal('0'))
            self.assertTrue(self.close(p,price=45)['ok'])
        self.assertEqual(Trade.objects.latest('pk').profit_loss,Decimal('50'))

    def test_old_silver_position_preserved_and_not_merged(self):
        old=make_position(account=self.account,symbol='XAG/USD',qty=Decimal('.01'),avg_price=Decimal('44'))
        before=Position.objects.filter(pk=old.pk).values().get()
        with patch('simulator.broker_exposure._resolve_symbol_prices',return_value={'XAG/USD':(44,'FRESH')}),patch.object(self.c._feed,'last_bid',return_value=44):
            p=self.open(symbol='XAG/USD',price=44,quote=self.quote(44,'XAG/USD',width=.015))
        self.assertNotEqual(p.pk,old.pk)
        self.assertEqual(Position.objects.filter(pk=old.pk).values().get(),before)
        self.assertEqual(crypto_runtime.position_leverage(old,500),100)
        self.assertTrue(self.close(old,price=45)['ok'])
        self.assertIsNone(Trade.objects.latest('pk').execution_terms)

    def test_dynamic_quote_and_stale_rejection(self):
        for symbol,price,width in [('USD/CAD',1.43,.0001),('USD/CHF',.84,.0001),('NZD/USD',.55,.0001),('XAG/USD',44,.01)]:
            a=quote_context(symbol,self.quote(price,symbol,width),{},None)
            b=quote_context(symbol,self.quote(price,symbol,width*2),{},None)
            self.assertTrue(a['dynamic_spread_enabled'])
            self.assertNotEqual(a['raw_bid'],b['raw_bid'])
            q=self.quote(price,symbol,width);q['time']-=60
            with self.assertRaises(PendingSpreadUnavailable):quote_context(symbol,q,{},None)

    test_pending_conversion_and_no_duplicate_charge=ExpansionTests.test_pending_conversion_and_no_duplicate_charge
    test_market_and_pending_spread_charge_match=ExpansionTests.test_market_and_pending_spread_charge_match
