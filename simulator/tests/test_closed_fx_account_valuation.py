"""Existing-position weekend marks never become executable quotes or writes."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from asgiref.sync import async_to_sync
from django.test import TestCase, TransactionTestCase
from market_data.sessions.service import evaluate_market_session_for_symbol as evaluate
from simulator.closed_market_valuation import closed_quote, value_positions
from simulator.fx_conversion import ConversionUnavailable
from simulator import pnl_engine, broker_risk
from simulator.broker_exposure import calculate_broker_exposure
from simulator.consumers import TradingConsumer
from simulator.models import LastKnownMarketPrice, TradingAccount, Position, Trade, LedgerEntry, BrokerLedger, Wallet, WalletTransaction
from .factories import make_account, make_position
from .test_o6c1b_live_risk_scope_integration import _seed_fresh_price, _clear_price, _ws_consumer

NOW = datetime(2026,11,28,22,tzinfo=timezone.utc)
CLOSE_QUOTE = datetime(2026,11,27,21,59,55,tzinfo=timezone.utc)
MODELS=(TradingAccount,Position,Trade,LedgerEntry,BrokerLedger,Wallet,WalletTransaction)
def snapshot():
    return {m.__name__:list(m.objects.order_by('pk').values()) for m in MODELS}

def session(symbol, *, now=None):
    return evaluate(symbol, now=now or NOW)

class Fixtures:
    def setUp(self):
        super().setUp()
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('simulator.closed_market_valuation.timezone.now',return_value=NOW))
        self.stack.enter_context(patch('simulator.closed_market_valuation.evaluate_market_session_for_symbol',side_effect=session))
        self.stack.enter_context(patch('market_data.sessions.service.evaluate_market_session_for_symbol',side_effect=session))
        for s in ('EUR/JPY','USD/JPY','ETHUSD','BTCUSD'):
            _clear_price(s);self.addCleanup(_clear_price,s)
        self.account=make_account(account_type='ECN',balance=Decimal('10000'))
        self.pos=make_position(self.account,symbol='EUR/JPY',side='BUY',qty=Decimal('.01'),avg_price=Decimal('174.608'))
        for symbol,bid,ask in [('EUR/JPY','174.440','174.460'),('USD/JPY','159.00','159.02')]:
            LastKnownMarketPrice.objects.create(symbol=symbol,bid=bid,ask=ask,mid=(Decimal(bid)+Decimal(ask))/2,source='massive',observed_at=CLOSE_QUOTE)
        _seed_fresh_price('ETHUSD',1642)

class ClosedMarkTests(Fixtures, TestCase):
    def test_mark_is_complete_labelled_and_readonly(self):
        before=snapshot()
        mark=value_positions(self.account,[self.pos])
        self.assertTrue(mark['valuation_available']);self.assertTrue(mark['valuation_indicative'])
        self.assertEqual(mark['pnl_unreal'],round(float(Decimal('-168')/Decimal('159.01')),2))
        self.assertEqual(mark['margin_used'],round(float(Decimal('174608')/Decimal('159.01')/50),2))
        self.assertEqual({q['symbol'] for q in mark['valuation_marks']},{'EUR/JPY','USD/JPY'})
        self.assertEqual(before,snapshot())

    def test_settlement_still_requires_live_conversion(self):
        with patch('simulator.fx_conversion.conversion_rate',side_effect=ConversionUnavailable('no live USDJPY')):
            with self.assertRaises(ConversionUnavailable):
                pnl_engine.position_pnl_float('buy',174.608,174.44,.01,'EUR/JPY')
            with self.assertRaises(ConversionUnavailable):
                pnl_engine.calculate_required_margin('EUR/JPY',174.608,.01,50)
            self.assertIsNotNone(pnl_engine.calculate_required_margin('EUR/JPY',174.608,.01,50,allow_closed=True)[0])

    def test_invalid_or_old_quotes_never_bypass_missing_valuation(self):
        row=LastKnownMarketPrice.objects.get(symbol='USD/JPY')
        cases=[{'source':'sim'},{'bid':Decimal('0')},{'ask':Decimal('100')},
               {'mid':Decimal('100')},{'observed_at':NOW+timedelta(seconds=1)},
               {'observed_at':CLOSE_QUOTE-timedelta(days=7)},
               {'observed_at':CLOSE_QUOTE-timedelta(minutes=2)}]
        for fields in cases:
            with self.subTest(fields=fields):
                row.refresh_from_db()
                for k,v in fields.items():setattr(row,k,v)
                with self.assertRaises(ConversionUnavailable):closed_quote('USD/JPY',row=row)

    def test_missing_conversion_remains_pending_without_writes(self):
        LastKnownMarketPrice.objects.filter(symbol='USD/JPY').delete()
        before=snapshot()
        with self.assertRaises(ConversionUnavailable):value_positions(self.account,[self.pos])
        self.assertEqual(before,snapshot())

    def test_market_reopening_rejects_frozen_rates_until_fresh_arrives(self):
        reopened=datetime(2026,11,29,22,1,tzinfo=timezone.utc)
        with self.assertRaises(ConversionUnavailable):closed_quote('USD/JPY',now=reopened)
        with patch('simulator.closed_market_valuation.evaluate_market_session_for_symbol',side_effect=lambda sym,now=None:evaluate(sym,now=now or reopened)):
            with patch('simulator.fx_conversion.conversion_rate',side_effect=ConversionUnavailable('waiting for live')):
                self.assertFalse(pnl_engine.calculate_position_pnl('buy',174.608,174.44,.01,'EUR/JPY',allow_closed=True).converted)
            with patch('simulator.fx_conversion.conversion_rate',return_value=('USD/JPY',Decimal('160'))):
                result=pnl_engine.calculate_position_pnl('buy',174.608,174.44,.01,'EUR/JPY',allow_closed=True)
                self.assertTrue(result.converted);self.assertEqual(result.pnl_account,Decimal('-1.05'))

    def test_broker_mark_no_longer_blocks_unrelated_eth_for_missing_conversion(self):
        before=snapshot()
        book=calculate_broker_exposure(risk_scope='real')
        self.assertEqual(book.unpriced_position_count,0)
        self.assertEqual(book.market_closed_frozen_symbols,['EUR/JPY'])
        decision=broker_risk.validate_new_order(account_id=self.account.pk,account_type='ECN',symbol='ETHUSD',side='BUY',qty=Decimal('.01'),price=Decimal('1642'),contract_size=Decimal('1'))
        self.assertTrue(decision.allowed,decision)
        self.assertEqual(before,snapshot())

    def test_missing_conversion_still_blocks_broker_risk(self):
        LastKnownMarketPrice.objects.filter(symbol='USD/JPY').delete()
        book=calculate_broker_exposure(risk_scope='real')
        self.assertEqual(book.unpriced_position_count,1)

    def test_closed_price_cannot_value_open_market_outage(self):
        weekday=datetime(2026,11,27,21,59,58,tzinfo=timezone.utc)
        with self.assertRaises(ConversionUnavailable):closed_quote('EUR/JPY',now=weekday)

class IntegrationTests(Fixtures, TransactionTestCase):
    def test_exact_deployment_smoke_with_isolated_data(self):
        from pathlib import Path
        source = Path(__file__).resolve().parent / 'fixtures/closed_valuation_smoke.py'
        exec(compile(source.read_text(), str(source), 'exec'), {})

    def consumer(self):
        c=_ws_consumer(self.account.pk)
        c.account.update(account_type='ECN',balance=float(self.account.balance),equity=float(self.account.balance),currency='USD')
        c.symbol='ETHUSD';c._bid_state['ETHUSD']=c._ask_state['ETHUSD']=1642
        async_to_sync(c._maybe_hydrate_from_db)()
        return c

    def test_display_never_persists_or_liquidates_from_closing_marks(self):
        c=self.consumer();c._do_stopout=AsyncMock();c._do_retail_liquidation=AsyncMock()
        before=snapshot()
        async_to_sync(c._recalc_account_and_push)()
        msg=c.send_json.call_args.args[0]
        self.assertTrue(msg['valuation_available']);self.assertTrue(msg['valuation_indicative'])
        self.assertIn('maintenance_margin',msg)
        self.assertIn('stopout_level',msg)
        c._do_stopout.assert_not_awaited();c._do_retail_liquidation.assert_not_awaited()
        self.assertEqual(before,snapshot())

    def test_eth_market_order_in_isolated_db_keeps_existing_position(self):
        c=self.consumer();before=Position.objects.filter(pk=self.pos.pk).values().get()
        async_to_sync(c._request_with_conversion_guard)(c._order_new,{'action':'order:new','symbol':'ETHUSD','side':'buy','qty':.01})
        errors=[x.args[0] for x in c.send_json.call_args_list if x.args[0].get('type') in ('error','order_rejected')]
        self.assertFalse(errors,errors)
        self.assertEqual(Position.objects.filter(account=self.account,symbol='ETHUSD').count(),1)
        self.assertEqual(before,Position.objects.filter(pk=self.pos.pk).values().get())

    def test_insufficient_margin_still_rejects(self):
        TradingAccount.objects.filter(pk=self.account.pk).update(balance=Decimal('1'),equity=Decimal('1'))
        self.account.refresh_from_db();c=self.consumer();before=snapshot()
        async_to_sync(c._request_with_conversion_guard)(c._order_new,{'action':'order:new','symbol':'ETHUSD','side':'buy','qty':1})
        self.assertEqual(Position.objects.filter(account=self.account,symbol='ETHUSD').count(),0)
        self.assertEqual(before,snapshot())
        self.assertTrue(any(x.args[0].get('code')=='insufficient_margin' for x in c.send_json.call_args_list))

    def test_pending_eth_execution_uses_closing_marks_for_existing_forex_only(self):
        from simulator.models import PendingOrder
        from simulator.consumers import _trigger_pending_order_core
        before=Position.objects.filter(pk=self.pos.pk).values().get()
        po=PendingOrder.objects.create(account=self.account,symbol='ETHUSD',side='BUY',
            order_type='LIMIT',qty=Decimal('.01'),trigger_price=Decimal('1642'))
        result=_trigger_pending_order_core(po.pk,1642)
        self.assertTrue(result['ok'],result)
        self.assertEqual(before,Position.objects.filter(pk=self.pos.pk).values().get())
        self.assertEqual(Position.objects.filter(account=self.account,symbol='ETHUSD').count(),1)

    def test_home_page_shows_frozen_valuation_without_changing_account(self):
        # Normal dashboard access provisions a wallet for a new user. Seed
        # that existing fixture before checking valuation for financial writes.
        Wallet.objects.get_or_create(user=self.account.user)
        self.client.force_login(self.account.user)
        session_data=self.client.session;session_data['active_account_id']=self.account.pk;session_data.save()
        before=snapshot()
        response=self.client.get('/home/')
        self.assertEqual(response.status_code,200)
        self.assertContains(response,'Mercado cerrado')
        self.assertIsNotNone(response.context['margin_used'])
        self.assertEqual(before,snapshot())

    def test_display_throttles_db_reads_but_order_mark_is_never_cached(self):
        c=self.consumer()
        read=c._db_account_valuation_readonly
        c._db_account_valuation_readonly=AsyncMock(wraps=read)
        async def run():
            await c._recalc_account_and_push()
            await c._recalc_account_and_push()
            await c._valuation_for_pretrade()
        async_to_sync(run)()
        self.assertEqual(c._db_account_valuation_readonly.await_count,2)

    def test_closed_forex_cannot_execute_or_close_using_marks(self):
        c=self.consumer();before=snapshot()
        with patch.object(c,'_symbol_allowed_for_account',return_value=True):
            async_to_sync(c._request_with_conversion_guard)(c._order_new,{'action':'order:new','symbol':'EUR/JPY','side':'buy','qty':.01})
        async_to_sync(c._order_close)({'id':self.pos.pk})
        self.assertEqual(before,snapshot())
        codes=[x.args[0].get('code') for x in c.send_json.call_args_list]
        self.assertIn('market_closed',codes);self.assertIn('price_unavailable',codes)
