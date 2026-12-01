"""Dashboard availability and market-session-aware feed recovery regressions."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase, TestCase
from market_data.sessions import MarketSessionState as State
from simulator.fx_conversion import ConversionUnavailable
from simulator.models import TradingAccount, Position, Trade, LedgerEntry, Wallet, WalletTransaction
from simulator.tests.factories import make_account, make_position, make_user, make_wallet


class HomeClosedMarketRecoveryTests(TestCase):
    def setUp(self):
        user = make_user()
        make_wallet(user)
        self.account = make_account(user, account_type='ECN', balance=Decimal('10000'))
        self.position = make_position(self.account, symbol='EUR/JPY', side='BUY',
            qty=Decimal('.01'), avg_price=Decimal('174.6'))
        self.client.force_login(user)

    def state(self):
        return {m.__name__: list(m.objects.order_by('pk').values()) for m in
                (TradingAccount, Position, Trade, LedgerEntry, Wallet, WalletTransaction)}

    def test_missing_conversion_renders_pending_without_financial_writes(self):
        before = self.state()
        with patch('simulator.fx_conversion.conversion_rate',
                   side_effect=ConversionUnavailable('Missing fresh conversion quote: USD/JPY')):
            response = self.client.get('/home/')
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['margin_used'])
        self.assertContains(response, 'Pendiente de cotización')
        self.assertEqual(self.state(), before)

    def test_fresh_conversion_restores_margin_without_financial_writes(self):
        from simulator.pnl_engine import calculate_required_margin
        from simulator.crypto_runtime import position_leverage, contract
        before = self.state()
        with patch('simulator.fx_conversion.conversion_rate',
                   return_value=('USD/JPY', Decimal('159'))):
            expected, _ = calculate_required_margin('EUR/JPY', self.position.avg_price,
                self.position.qty, position_leverage(self.position, self.account.leverage),
                self.account.currency, contract_size=contract(self.position))
            response = self.client.get('/home/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['margin_used'], round(expected, 2))
        self.assertNotContains(response, 'Pendiente de cotización')
        self.assertEqual(self.state(), before)

    def test_missing_cross_does_not_display_partial_total(self):
        from simulator.views import _home_total_margin
        usd_position = make_position(self.account, symbol='EUR/USD', side='BUY',
            qty=Decimal('.01'), avg_price=Decimal('1.1'))
        with patch('simulator.fx_conversion.conversion_rate', side_effect=ConversionUnavailable('stale')):
            self.assertIsNone(_home_total_margin(self.account, [usd_position, self.position]))

    def test_empty_account_margin_is_zero(self):
        self.position.delete()
        response = self.client.get('/home/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['margin_used'], 0)
        self.assertNotContains(response, 'Pendiente de cotización')

    def test_structured_conversion_failure_is_unavailable(self):
        from simulator.views import _home_total_margin
        with patch('simulator.pnl_engine.calculate_required_margin', return_value=(None, 'no_conversion')):
            self.assertIsNone(_home_total_margin(self.account, [self.position]))

    def test_execution_engine_still_refuses_missing_conversion(self):
        from simulator.pnl_engine import calculate_required_margin
        with patch('simulator.fx_conversion.conversion_rate', side_effect=ConversionUnavailable('stale')):
            with self.assertRaises(ConversionUnavailable):
                calculate_required_margin('EUR/JPY', 174.6, .01, 50, 'USD')


class ClosedMarketWatchdogTests(SimpleTestCase):
    async def run_watchdog(self, states, timestamps=None, cycles=1):
        from market_data.feeds import FeedManager
        fm = FeedManager()
        fm._massive_active_symbols = set(states)
        fm._massive_last_quote_at = timestamps or {symbol: 0 for symbol in states}
        old = dict(fm._massive_last_quote_at)
        ws = SimpleNamespace(close=AsyncMock(), send=AsyncMock())
        status = {}
        def evaluate(symbol):
            value = states[symbol]
            if isinstance(value, list):
                value = value.pop(0) if len(value) > 1 else value[0]
            return SimpleNamespace(state=value)
        with patch('market_data.sessions.service.evaluate_market_session_for_symbol', side_effect=evaluate), \
             patch('market_data.feeds.asyncio.sleep', new=AsyncMock(side_effect=[None]*cycles+[asyncio.CancelledError()])), \
             patch('market_data.feeds.time.monotonic', return_value=100):
            try:
                await fm._massive_connection_staleness_watchdog(ws, status)
            except asyncio.CancelledError:
                pass
        self.assertEqual(fm._massive_last_quote_at, old)
        return ws, status

    async def test_weekend_does_not_reconnect_or_resubscribe(self):
        ws, status = await self.run_watchdog({'EUR/JPY': State.WEEKEND, 'USD/JPY': State.WEEKEND})
        ws.close.assert_not_awaited()
        ws.send.assert_not_awaited()
        self.assertNotEqual(status.get('reason'), 'connection_stale')

    async def test_other_expected_closures_do_not_reconnect(self):
        for state in (State.HOLIDAY, State.MAINTENANCE, State.CLOSED):
            ws, _ = await self.run_watchdog({'EUR/USD': state})
            ws.close.assert_not_awaited()

    async def test_open_market_outage_still_reconnects(self):
        ws, status = await self.run_watchdog({'EUR/JPY': State.OPEN})
        ws.close.assert_awaited_once()
        self.assertEqual(status['reason'], 'connection_stale')

    async def test_unknown_session_does_not_mask_outage(self):
        ws, status = await self.run_watchdog({'EUR/JPY': State.UNKNOWN})
        ws.close.assert_awaited_once()

    async def test_closed_symbol_does_not_disturb_fresh_open_symbol(self):
        ws, status = await self.run_watchdog({'XAU/USD': State.MAINTENANCE, 'EUR/USD': State.OPEN},
            timestamps={'XAU/USD': 0, 'EUR/USD': 99})
        ws.close.assert_not_awaited()
        ws.send.assert_not_awaited()

    async def test_open_outage_is_detected_alongside_closed_market(self):
        ws, status = await self.run_watchdog({'XAU/USD': State.MAINTENANCE, 'EUR/USD': State.OPEN})
        ws.close.assert_awaited_once()

    async def test_reopening_resumes_outage_detection(self):
        ws, status = await self.run_watchdog({'EUR/JPY': [State.WEEKEND, State.OPEN]}, cycles=2)
        ws.close.assert_awaited_once()
        self.assertEqual(status['reason'], 'connection_stale')
