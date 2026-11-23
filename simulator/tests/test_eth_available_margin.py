from decimal import Decimal
from unittest.mock import patch
from django.test import override_settings
from simulator import crypto_runtime
from simulator.models import Position, LedgerEntry
from simulator.consumers import TradingConsumer, _compute_pretrade_margin_guard
from simulator.tasks import _compute_offline_equity_margin
from .test_crypto_runtime_integration import CryptoIntegrationTests

@override_settings(CRYPTO_SPOT_TERMS_V2_ENABLED=True, ETH_AVAILABLE_MARGIN_V3_ENABLED=True)
class EthAvailableMarginTests(CryptoIntegrationTests):
    def setUp(self):
        super().setUp()
        self.account.leverage=500
        self.account.save(update_fields=['leverage'])
        self.c.account.update(leverage=500)

    def test_small_balances_open(self):
        for balance in ('17.65','7.00'):
            with self.subTest(balance=balance):
                self.account.balance=Decimal(balance)
                self.account.save(update_fields=['balance'])
                p=self.open(price=1749.38)
                self.assertEqual(p.execution_terms['effective_leverage'],100)
                self.assertEqual(crypto_runtime.position_leverage(p,500),100)
                self.assertTrue(self.close(p,price=1749.38)['ok'])

    def test_insufficient_after_charges_rejected_without_writes(self):
        self.account.balance=Decimal('3.60');self.account.save(update_fields=['balance'])
        before=LedgerEntry.objects.count()
        r=TradingConsumer._db_open_position_atomic.__wrapped__(self.c,'ETHUSD','buy',.01,1749.38,None,None,0,0,execution_quote=self.quote(1749.38))
        self.assertFalse(r['ok']);self.assertEqual(Position.objects.count(),0)
        self.assertEqual(LedgerEntry.objects.count(),before)
        self.account.refresh_from_db();self.assertEqual(self.account.balance,Decimal('3.60'))

    def test_old_positions_preserve_margin_and_do_not_merge(self):
        with override_settings(ETH_AVAILABLE_MARGIN_V3_ENABLED=False):
            old=self.open(price=1800)
        original=old.execution_terms.copy()
        self.c.account['netting_mode']=True
        with patch("simulator.broker_exposure._resolve_symbol_prices",return_value={"ETHUSD":(1800,"FRESH")}), patch.object(self.c._feed,"last_bid",return_value=1800):
            new=self.open(price=1800)
        old.refresh_from_db();self.assertEqual(old.execution_terms,original)
        self.assertNotEqual(old.pk,new.pk)
        self.assertEqual(crypto_runtime.position_leverage(old,500),20)
        self.assertEqual(crypto_runtime.position_leverage(new,500),100)
        with override_settings(ETH_AVAILABLE_MARGIN_V3_ENABLED=False):
            self.assertEqual(crypto_runtime.position_leverage(new,500),100)
        _,margin,_,_=_compute_offline_equity_margin([old,new],{'ETHUSD':(1800,1800)},self.account)
        self.assertAlmostEqual(margin,21.6)

    def test_offline_margin_and_floating_use_new_snapshot(self):
        p=self.open()
        _,margin,_,_=_compute_offline_equity_margin([p],{'ETHUSD':(1900,1901)},self.account)
        self.assertAlmostEqual(margin,3.6)

    def test_btc_and_demo_unchanged(self):
        self.assertEqual(crypto_runtime.order_spec(self.account,'BTCUSD').max_leverage,20)
        self.account.account_type='DEMO'
        self.assertEqual(crypto_runtime.order_spec(self.account,'ETHUSD').max_leverage,20)

    def test_total_margin_cannot_exceed_equity(self):
        args=('ETHUSD',.01,1750,7,4,{'leverage':500,'account_type':'ECN'},100,20)
        result=_compute_pretrade_margin_guard(*args)
        self.assertFalse(result[0])

    def test_pending_small_balance_and_charges(self):
        from simulator.models import PendingOrder
        from simulator.consumers import _trigger_pending_order_core
        for balance, expected in [('7',True),('3.60',False)]:
            self.account.balance=Decimal(balance);self.account.save(update_fields=['balance'])
            po=PendingOrder.objects.create(account=self.account,symbol='ETHUSD',side='BUY',order_type='LIMIT',qty=Decimal('.01'),trigger_price=Decimal('1749.38'))
            r=_trigger_pending_order_core(po.pk,1749.38,execution_quote=self.quote(1749.38))
            self.assertEqual(r['ok'],expected,r)
            if expected:
                p=Position.objects.get(pk=r['position_id'])
                self.assertEqual(p.execution_terms['effective_leverage'],100)
                self.close(p,price=1749.38)

    def test_all_margin_displays_agree(self):
        from simulator.admin import _retail_total_margin
        from simulator.views import _home_total_margin
        from simulator.snapshots import _position_data
        p=self.open(price=1800)
        self.assertAlmostEqual(float(_retail_total_margin(self.account,[p])),3.6)
        self.assertAlmostEqual(float(_home_total_margin(self.account,[p])),3.6)
        self.assertAlmostEqual(float(_position_data([self.account.id],{self.account.id:500})[self.account.id]['margin_used']),3.6)

    def test_account_lower_leverage_respected_and_frozen(self):
        self.account.leverage=10; self.account.save(update_fields=['leverage'])
        p=self.open(price=1800)
        self.assertEqual(p.execution_terms['effective_leverage'],10)
        self.assertEqual(crypto_runtime.position_leverage(p,500),10)
