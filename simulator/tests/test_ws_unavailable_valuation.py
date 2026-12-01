"""A missing FX conversion must not destroy an authenticated chart connection."""
import asyncio
import copy
import json
import time
from contextlib import ExitStack
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from channels.testing import WebsocketCommunicator
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from simulator.consumers import TradingConsumer
from simulator.fx_conversion import ConversionUnavailable
from simulator.tests.test_o6c1q_runtime_accounting_price_authority import _bare_consumer, _pos
from simulator.tests.factories import make_account, make_position
from simulator.models import TradingAccount, Position, Trade, LedgerEntry


def account_consumer():
    c = _bare_consumer(7, 'BTCUSD')
    c.account.update(balance=7.09, equity=5.81, pnl_unreal=-1.28,
                     margin_used=2.19, account_type='ECN', leverage=500)
    c._positions = [_pos(107, 'EUR/JPY', 'buy', .01, 174.608)]
    c._db_read_balance_for_display = AsyncMock(return_value=7.09)
    c._db_sync_account_balances = AsyncMock(return_value=7.09)
    c._has_closed_positions = lambda: False
    c._db_account_valuation_readonly = AsyncMock(side_effect=ConversionUnavailable('No closing snapshot'))
    c._do_stopout = AsyncMock()
    c._do_retail_liquidation = AsyncMock()
    return c


class ValuationAvailabilityTests(SimpleTestCase):
    async def test_missing_conversion_preserves_account_and_emits_nulls(self):
        c = account_consumer()
        before = copy.deepcopy((c.account, c._positions))
        with patch.object(c, '_feed_close_price', return_value=None), patch(
                'simulator.fx_conversion.conversion_rate', side_effect=ConversionUnavailable('USD/JPY')):
            await c._recalc_account_and_push()
        self.assertEqual((c.account, c._positions), before)
        msg = c.send_json.call_args.args[0]
        self.assertFalse(msg['valuation_available'])
        self.assertEqual(msg['balance'], 7.09)
        for field in ('equity','pnl_unreal','upnl','margin_used','free_margin','margin_level'):
            self.assertIsNone(msg[field])
        c._db_sync_account_balances.assert_not_awaited()
        c._do_stopout.assert_not_awaited()
        c._do_retail_liquidation.assert_not_awaited()

    async def test_pnl_conversion_failure_is_also_pending(self):
        c = account_consumer()
        with patch.object(c, '_feed_close_price', return_value=174.5), patch(
                'simulator.fx_conversion.conversion_rate', side_effect=ConversionUnavailable('USD/JPY')):
            await c._recalc_account_and_push()
        self.assertFalse(c.send_json.call_args.args[0]['valuation_available'])
        c._db_sync_account_balances.assert_not_awaited()

    async def test_missing_price_never_reports_partial_equity(self):
        c = account_consumer()
        c._positions = [_pos(1, 'BTCUSD', 'buy', .01, 60000)]
        with patch.object(c, '_feed_close_price', return_value=None):
            await c._recalc_account_and_push()
        self.assertIsNone(c.send_json.call_args.args[0]['equity'])
        self.assertEqual(c.account['equity'], 5.81)
        c._db_sync_account_balances.assert_not_awaited()

    async def test_fresh_quote_recovers_canonical_calculation(self):
        c = account_consumer()
        with patch.object(c, '_feed_close_price', return_value=None), patch(
                'simulator.fx_conversion.conversion_rate', side_effect=ConversionUnavailable('USD/JPY')):
            await c._recalc_account_and_push()
        with patch.object(c, '_feed_close_price', return_value=174.5), patch(
                'simulator.fx_conversion.conversion_rate', return_value=('USD/JPY', Decimal('159'))):
            expected_pnl = round(c._unrealized_pnl_total(), 2)
            expected_margin = round(c._margin_used_total(), 2)
            await c._recalc_account_and_push(force_balance_refresh=True)
        msg = c.send_json.call_args.args[0]
        self.assertTrue(msg['valuation_available'])
        self.assertEqual(msg['margin_used'], expected_margin)
        self.assertEqual(msg['equity'], round(7.09+expected_pnl, 2))
        c._db_sync_account_balances.assert_awaited_once()

    async def test_empty_account_reports_zero_valuation_normally(self):
        c = account_consumer(); c._positions = []
        await c._recalc_account_and_push()
        msg = c.send_json.call_args.args[0]
        self.assertTrue(msg['valuation_available'])
        self.assertEqual(msg['margin_used'], 0)
        self.assertEqual(msg['equity'], 7.09)

    async def test_unrelated_error_not_hidden(self):
        c = account_consumer()
        with patch.object(c, '_margin_used_total', side_effect=RuntimeError('unexpected')):
            with self.assertRaises(RuntimeError):
                await c._recalc_account_and_push()

    async def test_actual_open_request_rejected_before_financial_write(self):
        c = account_consumer()
        c.scope = {'user': SimpleNamespace(id=1, is_authenticated=True)}
        c._db_open_position_atomic = AsyncMock()
        # Exercise the real preliminary margin check; no settlement is mocked away.
        async def request(data):
            ok, reason = c._pretrade_check('BTCUSD', 'buy', .01)
            if ok:
                await c._db_open_position_atomic()
        with patch.object(c, '_raw_exec_price', return_value=60000), patch.object(
                c, '_feed_close_price', return_value=None), patch(
                'simulator.fx_conversion.conversion_rate', side_effect=ConversionUnavailable('USD/JPY')):
            await c._request_with_conversion_guard(request, {'action':'order:new'})
        self.assertEqual(c.send_json.call_args_list[0].args[0]['code'], 'margin_currency_conversion_unavailable')
        c._db_open_position_atomic.assert_not_awaited()

    async def test_unavailable_preview_returns_null_preview_not_order_error(self):
        c = account_consumer()
        c.symbol = 'BTCUSD'
        with patch.object(c, '_margin_used_total', side_effect=ConversionUnavailable('USD/JPY')):
            await c._request_with_conversion_guard(c._handle_risk_preview,
                {'action': 'order:risk_preview', 'symbol': 'BTCUSD', 'qty': .01})
        messages = [call.args[0] for call in c.send_json.call_args_list]
        preview = messages[0]
        self.assertEqual(preview['type'], 'risk_preview')
        self.assertEqual((preview['symbol'], preview['qty']), ('BTCUSD', .01))
        self.assertIsNone(preview['margin_required'])
        self.assertIsNone(preview['notional'])
        self.assertFalse(preview['valuation_available'])
        self.assertFalse(any(m['type'] in ('error', 'error_pending') for m in messages))

    async def test_request_guard_only_handles_conversion_failure(self):
        c = account_consumer()
        with self.assertRaises(ValueError):
            await c._request_with_conversion_guard(AsyncMock(side_effect=ValueError('bad')), {})


@override_settings(CHANNEL_LAYERS={'default':{'BACKEND':'channels.layers.InMemoryChannelLayer'}})
class FullWebsocketWeekendTests(SimpleTestCase):
    async def test_connect_history_ticks_ping_and_recovery_with_existing_cross(self):
        instances=[]
        class InstrumentedConsumer(TradingConsumer):
            def __init__(self,*a,**kw):
                super().__init__(*a,**kw); instances.append(self)
        feed=MagicMock()
        feed.subscribe=AsyncMock(); feed.unsubscribe=AsyncMock()
        feed.ensure_position_feed_reconciliation_started=AsyncMock()
        feed.get_validated_quote.return_value=None
        async def hydrate(c):
            c.account.update(account_consumer().account)
            c._positions=copy.deepcopy(account_consumer()._positions)
        async def positions(c):
            await c.send_json({'type':'positions','items':c._positions_snapshot()})
        async def pending(c):
            await c.send_json({'type':'pending_orders','items':[]})
        bars=[{'time':1800000000,'open':60000,'high':60002,'low':59999,'close':60001,'volume':1}]
        with ExitStack() as st:
            for name,mock in {
                '_has_closed_positions':lambda self:False,
                '_db_account_valuation_readonly':AsyncMock(side_effect=ConversionUnavailable('No closing snapshot')),
                '_interactive_session_valid':AsyncMock(return_value=True),
                '_trading_unlocked':AsyncMock(return_value=True),
                '_db_get_account_for_user':AsyncMock(return_value={'id':7}),
                '_ws_counter':AsyncMock(), '_maybe_hydrate_from_db':hydrate,
                '_refresh_and_send_positions':positions,
                '_refresh_and_send_pending_orders':pending,
                '_db_read_balance_for_display':AsyncMock(return_value=7.09),
                '_db_sync_account_balances':AsyncMock(return_value=7.09),
                'generate_history_first_page':AsyncMock(return_value=(bars,None)),
                '_start_history_depth':MagicMock(), '_seed_price_state':MagicMock(),
                '_check_tp_sl':AsyncMock(), '_check_pending_triggers':AsyncMock(),
            }.items(): st.enter_context(patch.object(TradingConsumer,name,new=mock))
            st.enter_context(patch('simulator.consumers.get_feed_manager',return_value=feed))
            st.enter_context(patch('simulator.spread_config_cache.ensure_background_refresh_started',new=AsyncMock()))
            conv=st.enter_context(patch('simulator.fx_conversion.conversion_rate',side_effect=ConversionUnavailable('USD/JPY')))
            ws=WebsocketCommunicator(InstrumentedConsumer.as_asgi(),'/ws/trading/7/')
            ws.scope.update(user=SimpleNamespace(id=1,username='test',is_authenticated=True),url_route={'kwargs':{'account_id':7}})
            async def until(kind,action=None):
                for _ in range(20):
                    msg=await ws.receive_json_from(timeout=2)
                    if msg['type']==kind and (action is None or msg.get('action')==action):return msg
                self.fail('Expected '+kind)
            try:
                self.assertTrue((await ws.connect())[0])
                msg=await until('account:update');self.assertFalse(msg['valuation_available'])
                await until('ack','connected')
                await ws.send_json_to({'action':'change_symbol','symbol':'BTCUSD'})
                history=await until('history')
                self.assertEqual(history['symbol'],'BTCUSD')
                await until('ack','symbol_changed')
                c=instances[0]
                # Real event handler delivers a valid live BTC quote despite unavailable cross valuation.
                with patch.object(c,'_resolve_commercial_pricing_profile',return_value=SimpleNamespace(spread_markup_pips=0,min_spread_pips=None,max_spread_pips=None)), patch('simulator.consumers.crypto_terms.opening_terms',return_value=None), patch('simulator.consumers.dynamic_spread.build_dynamic_inputs',return_value=None), patch('simulator.consumers.pricing_ctx.tick_pricing_snapshot',return_value={}), patch('simulator.consumers.broker_price',return_value=(60000,60001)):
                    await c.price_tick({'symbol':'BTCUSD','bid':60000,'ask':60001,'mid':60000.5,'time':time.time(),'source':'massive'})
                tick=await until('tick');self.assertEqual(tick['bid'],60000)
                for _ in range(3):
                    await ws.send_json_to({'action':'account:get'});await until('account:update')
                    await ws.send_json_to({'action':'ping'});await until('pong')
                self.assertFalse(ws.future.done())
                with patch('simulator.observability.order_rate_check',return_value=True), patch.object(c,'_raw_exec_price',return_value=60001), patch.object(c,'_db_open_position_atomic',new=AsyncMock()) as writer:
                    feed.get_validated_quote.side_effect=lambda sym: None if sym=='EUR/JPY' else SimpleNamespace(bid=60000,ask=60001,timestamp=time.time(),source='massive')
                    await ws.send_json_to({'action':'order:new','symbol':'BTCUSD','side':'buy','qty':.01})
                    rejection=await until('error')
                    self.assertEqual(rejection['code'],'margin_currency_conversion_unavailable')
                    writer.assert_not_awaited()
                    await ws.send_json_to({'action':'ping'});await until('pong')
                feed.get_validated_quote.side_effect=None
                feed.get_validated_quote.return_value=None
                # Conversion and position quote return; same socket recovers.
                conv.side_effect=None;conv.return_value=('USD/JPY',Decimal('159'))
                with patch.object(c,'_feed_close_price',return_value=174.5):
                    await ws.send_json_to({'action':'account:get'})
                    msg=await until('account:update')
                self.assertTrue(msg['valuation_available'])
                self.assertGreater(msg['margin_used'],0)
                self.assertEqual(len(c._positions),1)
            finally:
                await ws.disconnect()
            self.assertEqual(feed.subscribe.await_count,2)
            self.assertEqual(feed.unsubscribe.await_count,2)
            self.assertTrue(c._heartbeat_task.cancelled() or c._heartbeat_task.done())


class DatabasePreservationTests(TransactionTestCase):
    def test_pending_valuation_reads_balance_without_financial_writes(self):
        a=make_account(account_type='ECN',balance=Decimal('7.09'))
        p=make_position(a,symbol='EUR/JPY',side='BUY',qty=Decimal('.01'),avg_price=Decimal('174.608'))
        models=(TradingAccount,Position,Trade,LedgerEntry)
        def snapshot():return {m.__name__:list(m.objects.order_by('pk').values()) for m in models}
        before=snapshot()
        c=account_consumer();c._db_account_id=a.pk
        del c._db_read_balance_for_display
        c.account["balance"]=1.0
        with patch('simulator.fx_conversion.conversion_rate',side_effect=ConversionUnavailable('USD/JPY')):
            asyncio.run(c._recalc_account_and_push())
        self.assertEqual(snapshot(),before)
        self.assertEqual(c.send_json.call_args.args[0]["balance"],7.09)
