"""Financial integration checks on a disposable test DB, with synthetic quotes."""
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.db.models import Sum
from simulator.consumers import TradingConsumer, _trigger_pending_order_core
from simulator.tasks import _close_position_sync, _compute_offline_equity_margin
from simulator.models import Position, Trade, LedgerEntry, BrokerLedger, PendingOrder
from simulator import crypto_runtime, pnl_engine
from simulator.crypto_spread import quote_context
from simulator.opening_charges import PendingSpreadUnavailable
from .factories import make_account, make_position, make_spread_config
from .test_ledger_rounding_reconciliation01 import _make_consumer
from .test_order_management_v2b_partial_close import _pos_mem


@override_settings(CRYPTO_SPOT_TERMS_V2_ENABLED=True)
class CryptoIntegrationTests(TestCase):
    def setUp(self):
        self.account = make_account(account_type='ECN', commercial_profile_snapshot={
            'source': 'account_product_snapshot', 'commission_per_lot': 7,
            'commission_pct': 0, 'spread_markup_pips': 0})
        self.c = _make_consumer(self.account)
        self.c.account.update(account_type='ECN', currency='USD')
        self.cfg = make_spread_config(symbol='ETHUSD', spread_pips=Decimal('3'))

    def quote(self, price=1800, symbol='ETHUSD', width=0.48):
        return {'bid':price-width, 'ask':price, 'time':time.time(), 'source':'test_validated'}

    def open(self, qty=.01, symbol='ETHUSD', price=1800, side='buy', quote=None):
        q=quote if quote is not None else self.quote(price,symbol)
        result=TradingConsumer._db_open_position_atomic.__wrapped__(self.c,
            symbol,side,qty,price,None,None,999,0,execution_quote=q)
        self.assertTrue(result['ok'],result)
        return Position.objects.get(pk=result['position_id'])

    def close(self, pos, price=1900, qty=None, daemon=False, reason='manual'):
        pm=_pos_mem(pos)
        if daemon:
            return _close_position_sync(pm,self.account.id,price,reason,0,0,0,close_qty=qty)
        return TradingConsumer._db_close_position_atomic.__wrapped__(self.c,
            pm,price,reason,0,0,0,close_qty=qty)

    def total(self, model, **filters):
        return model.objects.filter(**filters).aggregate(v=Sum('amount'))['v'] or Decimal('0')

    def test_open_close_actual_balance_and_both_ledgers(self):
        p=self.open()
        self.account.refresh_from_db()
        self.assertEqual(p.execution_terms['contract_size'],'20')
        self.assertEqual(self.account.balance,Decimal('9999.57')) # .13 fee + .30 markup
        self.assertTrue(self.close(p)['ok'])
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance,Decimal('10019.44')) # +20 pnl -.13 closing fee
        self.assertEqual(self.total(LedgerEntry,account=self.account),Decimal('19.44'))
        self.assertEqual(self.total(BrokerLedger,source_account=self.account,
                                   revenue_type=BrokerLedger.REV_COMMISSION),Decimal('.26'))
        t=Trade.objects.get(account=self.account)
        self.assertEqual(t.profit_loss,Decimal('20'))
        self.assertEqual(t.execution_terms,p.execution_terms)

    def test_btc_contract_and_commission(self):
        p=self.open(symbol='BTCUSD',price=63000,qty=.01)
        self.assertEqual(p.execution_terms['contract_size'],'1')
        self.assertTrue(self.close(p,price=64000)['ok'])
        self.assertEqual(self.total(BrokerLedger,source_account=self.account,
                                   revenue_type=BrokerLedger.REV_COMMISSION),Decimal('.44'))
        self.assertEqual(Trade.objects.get().profit_loss,Decimal('10'))

    def test_partial_close_and_repeat_cannot_double_charge(self):
        p=self.open(qty=.02)
        self.assertTrue(self.close(p,qty=.01)['ok'])
        p.refresh_from_db()
        self.assertEqual(p.qty,Decimal('.01'))
        self.assertTrue(self.close(p,qty=.01,daemon=True)['ok'])
        self.account.refresh_from_db(); balance=self.account.balance
        count=LedgerEntry.objects.count()
        self.close(p) # Already-closed is a successful no-op in the existing API.
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance,balance)
        self.assertEqual(LedgerEntry.objects.count(),count)
        self.assertEqual(Trade.objects.count(),2)
        self.assertEqual(self.total(BrokerLedger,source_account=self.account,
                                   revenue_type=BrokerLedger.REV_COMMISSION),Decimal('.51'))

    def test_closed_by_daemon_sl_tp_or_stopout_keeps_terms(self):
        for reason in ('daemon_sl','daemon_tp','daemon_stopout','margin_call'):
            with self.subTest(reason=reason):
                p=self.open()
                self.assertTrue(self.close(p,daemon=True,reason=reason)['ok'])
                t=Trade.objects.latest('pk')
                self.assertEqual(t.profit_loss,Decimal('20'))
                self.assertEqual(BrokerLedger.objects.get(source_trade=t,
                    revenue_type=BrokerLedger.REV_COMMISSION).amount,Decimal('.13'))

    def test_old_eth_never_gets_new_contract_or_close_fee(self):
        p=make_position(account=self.account,symbol='ETHUSD',qty=Decimal('.01'),avg_price=Decimal('1800'))
        self.assertTrue(self.close(p,daemon=True)['ok'])
        t=Trade.objects.get()
        self.assertIsNone(t.execution_terms)
        self.assertEqual(t.profit_loss,Decimal('1'))
        self.assertFalse(BrokerLedger.objects.filter(revenue_type=BrokerLedger.REV_COMMISSION).exists())

    def test_new_snapshot_survives_feature_deactivation(self):
        p=self.open()
        with override_settings(CRYPTO_SPOT_TERMS_V2_ENABLED=False):
            self.assertTrue(self.close(p)['ok'])
        self.assertEqual(Trade.objects.get().profit_loss,Decimal('20'))
        self.assertEqual(self.total(BrokerLedger,source_account=self.account,
                                   revenue_type=BrokerLedger.REV_COMMISSION),Decimal('.26'))

    def test_failure_posting_close_fee_rolls_back_everything(self):
        p=self.open(); self.account.refresh_from_db(); before=self.account.balance
        create=BrokerLedger.objects.create
        def fail(**kw):
            if kw.get('source_trade') and kw.get('revenue_type')==BrokerLedger.REV_COMMISSION:
                raise RuntimeError('injected accounting failure')
            return create(**kw)
        with patch.object(BrokerLedger.objects,'create',side_effect=fail):
            with self.assertRaisesRegex(RuntimeError,'injected'):
                self.close(p)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance,before)
        self.assertTrue(Position.objects.filter(pk=p.pk).exists())
        self.assertFalse(Trade.objects.exists())

    def test_bad_snapshot_cannot_silently_charge_legacy(self):
        p=self.open(); p.execution_terms={'version':77}; p.save(update_fields=['execution_terms'])
        with self.assertRaises((TypeError,ValueError)):
            self.close(p)
        self.assertTrue(Position.objects.filter(pk=p.pk).exists())
        self.assertFalse(Trade.objects.exists())

    def test_offline_margin_and_floating_use_new_snapshot(self):
        p=self.open()
        equity,margin,floating,positions=_compute_offline_equity_margin([p],{'ETHUSD':(1900,1901)},self.account)
        self.assertAlmostEqual(floating,20)
        self.assertAlmostEqual(margin,18) # .01*20*1800/20
        self.assertAlmostEqual(positions[p.id],20)

    def test_dynamic_pending_matches_market_order_fee_and_context(self):
        self.cfg.is_dynamic=True; self.cfg.manual_multiplier=Decimal('2'); self.cfg.manual_reason='local test'
        self.cfg.save()
        q=self.quote()
        p=self.open(quote=q)
        snapshot=p.pricing_context
        balance=type(self.account).objects.get(pk=self.account.pk).balance
        # Separate isolated account: no live exposure lookup needed for parity.
        Position.objects.filter(pk=p.pk).delete()
        other=make_account(account_type='ECN',commercial_profile_snapshot=self.account.commercial_profile_snapshot)
        po=PendingOrder.objects.create(account=other,symbol='ETHUSD',side='BUY',order_type='LIMIT',
            qty=Decimal('.01'),trigger_price=Decimal('1800'))
        result=_trigger_pending_order_core(po.pk,1800,execution_quote=q)
        self.assertTrue(result['ok'],result)
        other.refresh_from_db()
        self.assertEqual(other.balance,balance)
        pending=Position.objects.get(pk=result['position_id'])
        self.assertEqual(pending.pricing_context['decision_id'],snapshot['decision_id'])
        self.assertTrue(snapshot['dynamic_spread_enabled'])
        self.assertGreater(snapshot['effective_spread_pips'],3)
        before=LedgerEntry.objects.filter(account=other).count()
        self.assertFalse(_trigger_pending_order_core(po.pk,1800,execution_quote=q)['ok'])
        self.assertEqual(LedgerEntry.objects.filter(account=other).count(),before)

    def test_stale_or_mismatched_quote_never_creates_position(self):
        for changes in ({'time':time.time()-60},{'source':'sim'},{'ask':1900}):
            q=self.quote(); q.update(changes)
            with self.subTest(changes=changes), self.assertRaises(PendingSpreadUnavailable):
                self.open(quote=q)
        self.assertFalse(Position.objects.exists())
        self.assertFalse(LedgerEntry.objects.exists())

    def test_raw_spread_moves_without_manufacturing_volatility(self):
        a=quote_context('ETHUSD',self.quote(width=.48),{},self.cfg)
        b=quote_context('ETHUSD',self.quote(width=.90),{},self.cfg)
        self.assertGreater(b['executable_ask']-b['executable_bid'],a['executable_ask']-a['executable_bid'])

    def test_netting_never_merges_old_and_new_contracts(self):
        old=make_position(account=self.account,symbol='ETHUSD',qty=Decimal('.01'),avg_price=Decimal('1800'))
        self.c.account['netting_mode']=True
        q=SimpleNamespace(bid=1800,ask=1800.48,source='test_validated',timestamp=time.time())
        with patch('simulator.broker_exposure._resolve_symbol_prices',return_value={'ETHUSD':(1800,'FRESH')}), patch.object(self.c._feed,'last_bid',return_value=1800), patch.object(self.c._feed,'get_validated_quote',return_value=q):
            p=self.open()
        old.refresh_from_db()
        self.assertNotEqual(p.pk,old.pk)
        self.assertEqual(old.qty,Decimal('.01'))
        self.assertIsNone(old.execution_terms)

    def test_no_change_for_demo_or_challenge(self):
        for kind in ('DEMO','CHALLENGE','FUNDED'):
            self.assertIsNone(crypto_runtime.opening_terms({'account_type':kind},'ETHUSD'))

    def test_open_accounting_failure_rolls_back_market_and_pending(self):
        for pending in (False, True):
            for revenue in (BrokerLedger.REV_COMMISSION, BrokerLedger.REV_SPREAD):
                with self.subTest(pending=pending, revenue=revenue):
                    before=type(self.account).objects.get(pk=self.account.pk).balance
                    po=None
                    if pending:
                        po=PendingOrder.objects.create(account=self.account,symbol='ETHUSD',side='BUY',
                            order_type='LIMIT',qty=Decimal('.01'),trigger_price=Decimal('1800'))
                    create=BrokerLedger.objects.create
                    def fail(**kw):
                        if kw.get('revenue_type')==revenue:
                            raise RuntimeError('injected opening accounting failure')
                        return create(**kw)
                    with patch.object(BrokerLedger.objects,'create',side_effect=fail):
                        with self.assertRaisesRegex(RuntimeError,'injected'):
                            if pending:
                                _trigger_pending_order_core(po.pk,1800,execution_quote=self.quote())
                            else:
                                self.open()
                    self.account.refresh_from_db()
                    self.assertEqual(self.account.balance,before)
                    self.assertFalse(Position.objects.exists())
                    self.assertFalse(LedgerEntry.objects.exists())
                    self.assertFalse(BrokerLedger.objects.exists())
                    if po:
                        po.refresh_from_db()
                        self.assertNotEqual(po.status,PendingOrder.TRIGGERED)
                        po.delete()

    def test_sell_uses_bid_and_charges_both_sides(self):
        q=self.quote();q['bid']=1800;q['ask']=1800.48
        p=self.open(side='sell',quote=q)
        self.assertTrue(self.close(p,price=1700)['ok'])
        self.assertEqual(Trade.objects.get().profit_loss,Decimal('20'))
        self.assertEqual(self.total(BrokerLedger,source_account=self.account,
            revenue_type=BrokerLedger.REV_COMMISSION),Decimal('.25'))

    def test_dynamic_bounds_and_cached_config_match(self):
        from simulator.spread_config_cache import get_cached_config, refresh_cache_sync, reset_for_tests
        self.cfg.is_dynamic=True;self.cfg.manual_multiplier=Decimal('2')
        self.cfg.spread_bounds_enabled=True;self.cfg.min_spread=Decimal('1');self.cfg.max_spread=Decimal('4')
        self.cfg.save()
        reset_for_tests(); self.addCleanup(reset_for_tests); refresh_cache_sync()
        q=self.quote()
        direct=quote_context('ETHUSD',q,{},self.cfg)
        cached=quote_context('ETHUSD',q,{},get_cached_config('ETHUSD'))
        self.assertEqual(direct['effective_spread_pips'],4)
        self.assertEqual(direct,cached)

    def test_admin_close_uses_frozen_contract_and_posted_commission(self):
        from django.urls import reverse
        from .factories import make_user
        p=self.open()
        self.client.force_login(make_user(username='local_crypto_admin',is_staff=True,is_superuser=True))
        response=self.client.post(reverse('admin:simulator_tradingaccount_dealing_desk',args=[self.account.pk]),
            {'action':'force_close','symbol':'ETHUSD','price':'1900'})
        self.assertEqual(response.status_code,302)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance,Decimal('10019.44'))
        self.assertEqual(Trade.objects.get().execution_terms,p.execution_terms)
        self.assertEqual(self.total(LedgerEntry,account=self.account),Decimal('19.44'))

    def test_offline_scanner_tp_closes_once_with_new_terms(self):
        from simulator.tasks import scan_positions_task
        p=self.open(); p.tp=Decimal('1850'); p.save(update_fields=['tp'])
        with patch('simulator.tasks._read_cached_price',return_value=(1900,1900.48)):
            result=scan_positions_task.apply().get()
            again=scan_positions_task.apply().get()
        self.assertEqual(result['closed'],1)
        self.assertEqual(again['closed'],0)
        self.assertEqual(Trade.objects.get().profit_loss,Decimal('20'))
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance,Decimal('10019.44'))
