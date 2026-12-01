"""B-book USD valuation, frozen terms and incomplete-risk reporting regressions."""
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch
from django.test import TestCase
from django.template.loader import render_to_string
from simulator import broker_risk
from simulator.broker_exposure import calculate_broker_exposure
from simulator.broker_monitoring import critical_margin_accounts, net_broker_exposure, alerts_summary, full_report
from simulator.crypto_execution_terms import CryptoExecutionTerms
from simulator.models import Position, TradingAccount, LedgerEntry, Trade, BrokerLedger
from simulator.tests.factories import make_account, make_position


class RiskValuationTests(TestCase):
    def setUp(self):
        self.account = make_account(account_type='ECN', balance=D('1000'))
        self.prices = {}
        self.resolver = patch('simulator.broker_exposure._resolve_symbol_prices',
            side_effect=lambda symbols: {s: self.prices.get(s, (None, 'STALE')) for s in symbols})
        self.resolver.start(); self.addCleanup(self.resolver.stop)

    def position(self, symbol='EUR/USD', qty='1', entry='1.1', current='1.1', side='BUY', account=None):
        p = make_position(account or self.account, symbol=symbol, qty=D(qty), avg_price=D(entry), side=side)
        if current is not None: self.prices[symbol] = (D(current), 'FRESH')
        return p

    def test_usd_base_pairs_value_in_usd_not_quote_currency(self):
        for symbol, rate in [('USD/JPY','160'), ('USD/CAD','1.4'), ('USD/CHF','.9')]:
            self.position(symbol=symbol, entry=rate, current=rate, qty='.01')
        b=calculate_broker_exposure()
        self.assertEqual(b.gross_notional, D('3000'))
        self.assertEqual(b.margin_used, D('60'))
        self.assertEqual(b.pricing_coverage_pct, 100)
        self.assertEqual(b.by_symbol['USD/JPY'].gross_notional, 1000)

    def test_forex_contract_and_native_margin(self):
        self.position(qty='.1')
        r=critical_margin_accounts()[0]
        self.assertEqual(r['margin_used'], 220)
        self.assertAlmostEqual(r['margin_level_pct'], 1000/220*100)
        self.assertEqual(r['free_margin'],780)

    def test_live_equity_does_not_use_stale_saved_equity(self):
        self.position(qty='.1',current='1.09')
        TradingAccount.objects.filter(pk=self.account.pk).update(equity=999999)
        r=critical_margin_accounts()[0]
        self.assertEqual(r['equity'],900)
        self.assertEqual(r['recorded_equity'],999999)

    def test_margin_thresholds_include_equality(self):
        self.position(qty='.1')
        TradingAccount.objects.filter(pk=self.account.pk).update(balance=286)
        self.assertEqual(critical_margin_accounts()[0]['risk_level'],'critical')
        TradingAccount.objects.filter(pk=self.account.pk).update(balance=440)
        self.assertEqual(critical_margin_accounts()[0]['risk_level'],'warning')

    def test_usd_jpy_margin_is_twenty_not_3200(self):
        self.position(symbol='USD/JPY',entry='160',current='160',qty='.01')
        self.assertEqual(critical_margin_accounts()[0]['margin_used'],20)

    def test_cross_conversion_is_used_for_margin_and_exposure(self):
        self.position(symbol='EUR/JPY',entry='175',current='176',qty='.01')
        with patch('simulator.fx_conversion.conversion_rate',return_value=('USD/JPY',D('160'))):
            b=calculate_broker_exposure(); row=critical_margin_accounts()[0]
        self.assertEqual(b.gross_notional,1100)
        self.assertEqual(b.trader_unrealized_pnl,D('6.25'))
        self.assertEqual(row['margin_used'],21.875)
        self.assertEqual(row['equity'],1006.25)

    def test_stored_terms_preserved_even_when_account_leverage_changes(self):
        p=self.position(symbol='SOLUSD',entry='70',current='70',qty='.01')
        p.execution_terms=CryptoExecutionTerms(6,'SOLUSD','1000','0.00035','0.00035','0',effective_leverage=100).snapshot()
        p.save(update_fields=['execution_terms'])
        TradingAccount.objects.filter(pk=self.account.pk).update(leverage=5)
        before=Position.objects.get(pk=p.pk).execution_terms
        self.assertEqual(critical_margin_accounts()[0]['margin_used'],7)
        b=calculate_broker_exposure();self.assertEqual(b.gross_notional,700);self.assertEqual(b.margin_used,7)
        self.assertEqual(Position.objects.get(pk=p.pk).execution_terms,before)

    def test_mixed_old_new_terms_are_separately_valued(self):
        self.position(symbol='SOLUSD',entry='70',current='70',qty='.01')
        old_margin=critical_margin_accounts()[0]['margin_used']
        p=self.position(symbol='SOLUSD',entry='70',current='70',qty='.01')
        p.execution_terms=CryptoExecutionTerms(6,'SOLUSD','1000','0','0','0',effective_leverage=100).snapshot()
        p.save(update_fields=['execution_terms'])
        self.assertAlmostEqual(critical_margin_accounts()[0]['margin_used'],old_margin+7)

    def test_stale_price_is_incomplete_not_ok_or_zero_equity(self):
        self.position(current=None)
        r=critical_margin_accounts()[0]
        self.assertEqual(r['risk_level'],'incomplete')
        self.assertIsNone(r['equity']);self.assertIsNone(r['margin_level_pct'])
        self.assertEqual(r['margin_used'],2200)
        self.assertEqual(r['missing_symbols'],['EUR/USD'])

    def test_frozen_price_label_survives(self):
        self.position(); self.prices['EUR/USD']=(D('1.1'),'MARKET_CLOSED_FROZEN')
        r=critical_margin_accounts()[0]
        self.assertTrue(r['valuation_complete'])
        self.assertEqual(r['frozen_symbols'],['EUR/USD'])

    def test_missing_conversion_never_counts_as_priced(self):
        self.position(symbol='EUR/JPY',entry='175',current='176',qty='.01')
        from simulator.fx_conversion import ConversionUnavailable
        with patch('simulator.fx_conversion.conversion_rate',side_effect=ConversionUnavailable('No quote')):
            b=calculate_broker_exposure();r=critical_margin_accounts()[0]
        self.assertEqual(b.pricing_coverage_pct,0);self.assertEqual(b.unpriced_position_count,1)
        self.assertEqual(r['risk_level'],'incomplete');self.assertIsNone(r['margin_used'])

    def test_missing_pnl_conversion_is_not_silently_zero(self):
        self.position()
        with patch('simulator.pnl_engine.calculate_position_pnl',return_value=SimpleNamespace(converted=False,pnl_account=None)):
            b=calculate_broker_exposure()
        self.assertEqual(b.unpriced_position_count,1);self.assertEqual(b.gross_notional,0)

    def test_unknown_contract_is_unpriced(self):
        self.position(symbol='NOPE',entry='100',current='100')
        b=calculate_broker_exposure()
        self.assertEqual(b.unpriced_position_count,1)
        self.assertEqual(critical_margin_accounts()[0]['risk_level'],'incomplete')

    def test_real_demo_separation_and_read_only(self):
        demo=make_account(account_type='DEMO',balance=100000)
        self.position(qty='.01');self.position(account=demo,qty='1')
        models=(TradingAccount,Position,LedgerEntry,Trade,BrokerLedger)
        before=[list(m.objects.order_by('pk').values()) for m in models]
        self.assertEqual(len(critical_margin_accounts('real')),1)
        self.assertEqual(critical_margin_accounts('demo')[0]['account_id'],demo.pk)
        b=net_broker_exposure('real')
        self.assertEqual(b['gross_long_notional'],1100)
        self.assertEqual(b['risk01_long_notional'],1100)
        self.assertEqual([list(m.objects.order_by('pk').values()) for m in models],before)

    def test_risk_new_order_and_existing_positions_use_same_usd_units(self):
        self.position(symbol='USD/JPY',entry='160',current='160',qty='.01')
        with patch.object(broker_risk,'MAX_GROSS_NOTIONAL',D('2500')):
            decision=broker_risk.validate_new_order(account_id=self.account.pk,account_type='ECN',
                symbol='USD/JPY',side='BUY',qty=D('.01'),price=D('160'),contract_size=100000)
        self.assertTrue(decision.allowed)
        rule=next(c for c in decision.risk_checks if c.rule=='MAX_GROSS_NOTIONAL')
        self.assertEqual(rule.current_value,1000);self.assertEqual(rule.requested_value,1000)
        self.assertEqual(decision.margin_after,40)

    def test_usd_base_order_exceeding_correct_limit_still_rejected(self):
        with patch.object(broker_risk,'MAX_GROSS_NOTIONAL',D('999')):
            d=broker_risk.validate_new_order(account_id=self.account.pk,account_type='ECN',
                symbol='USD/JPY',side='BUY',qty=D('.01'),price=D('160'),contract_size=100000)
        self.assertFalse(d.allowed);self.assertEqual(d.reason_code,'MAX_GROSS_NOTIONAL')

    def test_missing_cross_conversion_blocks_new_risk_without_creating_order(self):
        from simulator.fx_conversion import ConversionUnavailable
        with patch('simulator.fx_conversion.conversion_rate',side_effect=ConversionUnavailable('No quote')):
            d=broker_risk.validate_new_order(account_id=self.account.pk,account_type='ECN',
                symbol='EUR/JPY',side='BUY',qty=D('.01'),price=D('175'),contract_size=100000)
        self.assertFalse(d.allowed);self.assertEqual(d.reason_code,'RISK_PRICING_INCOMPLETE')
        self.assertEqual(Position.objects.count(),0);self.assertEqual(Trade.objects.count(),0)


class RiskReportVisibilityTests(TestCase):
    def test_incomplete_price_or_failed_section_cannot_be_green(self):
        fresh={'risk01_pricing_coverage_pct':100,'risk01_unpriced_position_count':0}
        self.assertEqual(alerts_summary([],[],fresh)['overall_status'],'ok')
        for exposure, errors in [({},None),({'risk01_pricing_coverage_pct':50},None),(fresh,{'margin':'failure'})]:
            self.assertEqual(alerts_summary([],[],exposure,errors)['overall_status'],'incomplete')

    def test_critical_retains_priority_with_incomplete_data(self):
        margin=[{'risk_level':'critical','account_id':1,'username':'u','margin_level_approx':90}]
        r=alerts_summary([],margin,{},errors={'exposure':'failure'})
        self.assertEqual(r['overall_status'],'critical');self.assertFalse(r['valuation_complete'])

    def test_full_report_failed_exposure_section_is_incomplete(self):
        def unavailable(*args, **kwargs): raise ValueError('probe')
        with patch('simulator.broker_monitoring.net_broker_exposure',new=unavailable),\
             patch('simulator.broker_alerts.collect_risk_alerts',return_value=[]):
            r=full_report('real')
        self.assertEqual(r['alerts']['overall_status'],'incomplete')
        self.assertIn('exposure',r['errors'])

    def test_template_renders_correct_margin_key_and_missing_data(self):
        html=render_to_string('simulator/ops_panel.html',{'broker_report':{
            'alerts':{'overall_status':'incomplete'}, 'critical_margin':[{
                'account_id':123,'currency':'USD','risk_level':'incomplete','margin_used':20,
                'valuation_complete':False,'missing_symbols':['USD/JPY']}]
        }})
        self.assertIn('Margen de cuentas con posiciones',html)
        self.assertIn('Sin valoración completa',html);self.assertIn('USD/JPY',html)
        self.assertIn('#123',html);self.assertIn('20.00',html)
