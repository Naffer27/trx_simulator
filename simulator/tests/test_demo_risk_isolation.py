"""Regression: a real EUR/JPY position must not block a DEMO BTC order.
All execution tests use Django's isolated test database, never live accounts.
"""
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, TransactionTestCase

from simulator import broker_risk as br
from simulator.broker_exposure import calculate_broker_exposure, RISK_SCOPE_DEMO
from simulator.models import Position, TradingAccount, Trade, LedgerEntry
from .factories import make_account, make_position, make_user
from .test_o6c1b_live_risk_scope_integration import (
    _CleanFeedMixin, _seed_fresh_price, _clear_price, _run, _ws_consumer,
)


class DemoRiskIsolationTests(_CleanFeedMixin, TestCase):
    SYMBOLS = (*_CleanFeedMixin.SYMBOLS, 'EUR/JPY', 'USD/JPY')

    def scenario(self):
        user = make_user()
        demo = make_account(user=user, account_type='DEMO', balance=Decimal('100993.24'))
        real = make_account(user=user, account_type='ECN', balance=Decimal('7.09'))
        make_position(real, symbol='EUR/JPY', side='BUY', qty=Decimal('.01'), avg_price=Decimal('174.608'))
        _seed_fresh_price('BTCUSD', 59239.98)
        return demo, real

    def decide(self, account, qty='.01'):
        return br.validate_new_order(account_id=account.pk, account_type=account.account_type,
            symbol='BTCUSD', side='BUY', qty=Decimal(qty), price=Decimal('59239.98'), contract_size=Decimal('1'))

    def test_demo_excludes_stale_real_position_same_owner_and_writes_nothing(self):
        demo, real = self.scenario()
        models = (TradingAccount, Position, Trade, LedgerEntry)
        before = {m.__name__: list(m.objects.order_by('pk').values()) for m in models}
        self.assertTrue(self.decide(demo).allowed)
        self.assertEqual(before, {m.__name__: list(m.objects.order_by('pk').values()) for m in models})
        # Real account protection still detects the missing conversion/price.
        self.assertFalse(self.decide(real).allowed)
        self.assertEqual(self.decide(real).reason_code, br.REASON_PRICING_INCOMPLETE)

    def test_scope_contains_only_demo_positions(self):
        demo, _ = self.scenario()
        make_position(demo, symbol='BTCUSD', qty=Decimal('.01'), avg_price=Decimal('59000'))
        for kind in ('CHALLENGE', 'FUNDED'):
            make_position(make_account(account_type=kind), symbol='ETHUSD')
        book = calculate_broker_exposure(risk_scope=RISK_SCOPE_DEMO)
        self.assertEqual(book.open_position_count, 1)
        self.assertEqual(book.unpriced_position_count, 0)
        self.assertEqual(set(book.by_account), {demo.pk})

    def test_another_demo_stale_position_still_blocks(self):
        demo, _ = self.scenario()
        other = make_account(account_type='DEMO')
        make_position(other, symbol='ETHUSD')
        _clear_price('ETHUSD')
        result = self.decide(demo)
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason_code, br.REASON_PRICING_INCOMPLETE)

    def test_pending_demo_execution_uses_same_isolation(self):
        from simulator.models import PendingOrder
        from simulator.consumers import _trigger_pending_order_core
        demo, real = self.scenario()
        real_before = TradingAccount.objects.filter(pk=real.pk).values().get()
        pos_before = list(Position.objects.filter(account=real).values())
        pending = PendingOrder.objects.create(account=demo, symbol='BTCUSD',
            side='BUY', order_type='LIMIT', qty=Decimal('.01'), trigger_price=Decimal('59239.98'))
        result = _trigger_pending_order_core(pending.pk, 59239.98)
        self.assertTrue(result['ok'], result)
        self.assertEqual(Position.objects.filter(account=demo, symbol='BTCUSD').count(), 1)
        self.assertEqual(real_before, TradingAccount.objects.filter(pk=real.pk).values().get())
        self.assertEqual(pos_before, list(Position.objects.filter(account=real).values()))

    def test_demo_aggregate_lot_notional_and_count_limits_remain(self):
        demo, _ = self.scenario()
        other = make_account(account_type='DEMO', balance=Decimal('100000'))
        make_position(other, symbol='BTCUSD', qty=Decimal('1'), avg_price=Decimal('59000'))
        cases = (
            ('MAX_SYMBOL_EXPOSURE_LOTS', Decimal('1'), 'MAX_SYMBOL_EXPOSURE'),
            ('MAX_GROSS_NOTIONAL', Decimal('59240'), 'MAX_GROSS_NOTIONAL'),
            ('MAX_OPEN_POSITIONS_BROKER_WIDE', 1, br.MAX_OPEN_POSITIONS_RULE),
        )
        for name, limit, rule in cases:
            with self.subTest(rule=rule), patch.object(br, name, limit):
                result = self.decide(demo)
                self.assertFalse(result.allowed)
                self.assertEqual(next(c for c in result.risk_checks if c.rule == rule).status, br.STATUS_FAIL)


class DemoExecutionIsolationTests(_CleanFeedMixin, TransactionTestCase):
    SYMBOLS = (*_CleanFeedMixin.SYMBOLS, 'EUR/JPY', 'USD/JPY')

    def test_demo_btc_executes_in_test_db_without_changing_real_rows(self):
        demo = make_account(account_type='DEMO', balance=Decimal('100993.24'))
        real = make_account(account_type='ECN', balance=Decimal('7.09'))
        pos = make_position(real, symbol='EUR/JPY', qty=Decimal('.01'), avg_price=Decimal('174.608'))
        before_account = TradingAccount.objects.filter(pk=real.pk).values().get()
        before_position = Position.objects.filter(pk=pos.pk).values().get()
        _seed_fresh_price('BTCUSD', 59239.98)
        c = _ws_consumer(demo.pk)
        c.account['account_type'] = 'DEMO'
        c.symbol = 'BTCUSD'
        c._bid_state['BTCUSD'] = c._ask_state['BTCUSD'] = 59239.98
        _run(c._order_new({'action':'order:new', 'symbol':'BTCUSD', 'side':'buy', 'qty':.01}))
        errors = [call.args[0] for call in c.send_json.call_args_list if call.args[0].get('type') == 'error']
        self.assertFalse(errors, errors)
        self.assertEqual(Position.objects.filter(account=demo, symbol='BTCUSD').count(), 1)
        self.assertEqual(before_account, TradingAccount.objects.filter(pk=real.pk).values().get())
        self.assertEqual(before_position, Position.objects.filter(pk=pos.pk).values().get())

    def test_demo_insufficient_margin_still_rejects_without_partial_position(self):
        demo = make_account(account_type='DEMO', balance=Decimal('1'))
        _seed_fresh_price('BTCUSD', 59239.98)
        c = _ws_consumer(demo.pk)
        c.account.update(account_type='DEMO', balance=1., equity=1.)
        c.symbol = 'BTCUSD'
        c._bid_state['BTCUSD'] = c._ask_state['BTCUSD'] = 59239.98
        _run(c._order_new({'action':'order:new', 'symbol':'BTCUSD', 'side':'buy', 'qty':1.}))
        self.assertFalse(Position.objects.filter(account=demo).exists())
        self.assertTrue(any(call.args[0].get('type') == 'error' for call in c.send_json.call_args_list))
        demo.refresh_from_db()
        self.assertEqual(demo.balance, Decimal('1'))
