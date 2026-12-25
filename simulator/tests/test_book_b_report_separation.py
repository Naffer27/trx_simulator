from decimal import Decimal
from unittest.mock import patch, MagicMock

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.test import TestCase, RequestFactory
from django.utils import timezone

from simulator.admin import BrokerRevenueSnapshotAdmin, LedgerEntryAdmin, _compute_control_data
from simulator.book_b_reporting import ledger_trace, revenue_curve
from simulator.broker_exposure import BrokerExposureBreakdown
from simulator.broker_pnl import calculate_broker_pnl
from simulator.models import BrokerLedger, BrokerRevenueSnapshot, LedgerEntry, TradingAccount, Trade
from simulator.reporting_scope import scope_ledger, reporting_exposure
from simulator.tests.factories import make_account, make_user


class BookBReportSeparationTests(TestCase):
    def setUp(self):
        self.user = make_user(is_staff=True, is_superuser=True)
        self.accounts = {}
        for kind, fee, pnl in [('ECN', '3.34', '14.57'), ('DEMO', '319.07', '-88131.21'),
                               ('CHALLENGE', '5', '-10'), ('FUTURE', '7', '-11')]:
            a = make_account(account_type=kind, balance=Decimal('100'))
            self.accounts[kind] = a
            BrokerLedger.objects.create(source_account=a, revenue_type='COMMISSION', amount=Decimal(fee))
            BrokerLedger.objects.create(source_account=a, revenue_type='COUNTERPARTY_PNL', amount=Decimal(pnl))
        BrokerLedger.objects.create(revenue_type='WITHDRAW_FEE', amount=Decimal('.30'))
        self.factory = RequestFactory()
        self.report_admin = BrokerRevenueSnapshotAdmin(BrokerRevenueSnapshot, admin.site)

    def request(self, scope='real', **params):
        r = self.factory.get('/', {'account_scope': scope, **params})
        r.session = {}
        r.user = self.user
        return r

    def test_scope_math_and_unassigned_are_separate(self):
        expected = {'real': '17.91', 'demo': '-87812.14', 'prop': '-5',
                    'other': '-4', 'unassigned': '.30'}
        before = list(BrokerLedger.objects.values())
        for scope, value in expected.items():
            self.assertEqual(calculate_broker_pnl(account_scope=scope).broker_net_pnl, Decimal(value))
        self.assertEqual(list(BrokerLedger.objects.values()), before)

    def test_unknown_scope_rejected_in_core(self):
        with self.assertRaises(ValueError): calculate_broker_pnl(account_scope='alll')

    def test_account_and_scope_intersect(self):
        self.assertEqual(calculate_broker_pnl(account_scope='real',
                         account_id=self.accounts['DEMO'].pk).broker_net_pnl, 0)

    def test_empty_scope_does_not_expand_exposure_to_all_accounts(self):
        with patch('simulator.broker_exposure.calculate_broker_exposure') as calc:
            reporting_exposure('unassigned')
        calc.assert_called_once_with(account_ids=[])

    @patch('simulator.broker_alerts.broker_health_summary', return_value={})
    @patch('simulator.reporting_scope.reporting_exposure', return_value=BrokerExposureBreakdown())
    def test_control_default_real_and_explicit_demo(self, *_):
        before = list(BrokerLedger.objects.values())
        real = _compute_control_data()
        demo = _compute_control_data('demo')
        self.assertEqual(real['broker_pnl']['realized_net_pnl'], 17.91)
        self.assertEqual(real['revenue']['lifetime'], 3.34)
        self.assertEqual(real['ops']['active_accounts'], 1)
        self.assertEqual(demo['broker_pnl']['realized_net_pnl'], -87812.14)
        self.assertEqual(demo['revenue']['lifetime'], 319.07)
        self.assertEqual(list(BrokerLedger.objects.values()), before)

    @patch('simulator.reporting_scope.reporting_exposure', return_value=BrokerExposureBreakdown())
    def test_analytics_scoped_curve_and_totals(self, *_):
        with patch('simulator.admin.render', side_effect=lambda r,t,c:c):
            real = self.report_admin.analytics_view(self.request())
            demo = self.report_admin.analytics_view(self.request('demo'))
        self.assertEqual(real['t_lifetime'], 3.34)
        self.assertEqual(real['t_today'], 3.34)
        self.assertEqual(demo['t_lifetime'], 319.07)
        self.assertEqual(real['ops']['active_accounts'], 1)
        self.assertEqual(real['t_commission_all'], 3.34)
        self.assertEqual(demo['t_commission_all'], 319.07)

    def test_curve_uses_prior_balance_and_excludes_counterparty(self):
        now = timezone.now()
        qs = scope_ledger(BrokerLedger.objects.all(), 'real')
        BrokerLedger.objects.filter(source_account=self.accounts['ECN'], revenue_type='COMMISSION').update(
            created_at=now-timezone.timedelta(days=2))
        points = revenue_curve(qs, now-timezone.timedelta(days=1), now)
        self.assertEqual(points[0].total_revenue, Decimal('3.34'))
        self.assertEqual(points[-1].total_revenue, Decimal('3.34'))

    def test_cache_is_partitioned_and_old_global_key_not_used(self):
        client = MagicMock(); client.get.return_value = None
        with patch('redis.from_url', return_value=client), patch('simulator.admin._compute_control_data', return_value={}) as compute:
            self.report_admin.broker_control_data(self.request('demo'))
            self.report_admin.broker_control_data(self.request('real'))
        self.assertEqual([c.args[0] for c in client.get.call_args_list],
            ['trx:broker:control:scoped-v1:demo', 'trx:broker:control:scoped-v1:real'])
        self.assertEqual([c.kwargs['account_scope'] for c in compute.call_args_list], ['demo','real'])

    def test_staff_without_financial_permission_denied(self):
        r = self.request(); r.user = make_user(is_staff=True)
        for method in (self.report_admin.analytics_view, self.report_admin.broker_control_data,
                       self.report_admin.broker_control_view):
            with self.assertRaises(PermissionDenied): method(r)

    def test_control_template_preserves_scope_in_poll_url(self):
        response = self.report_admin.broker_control_view(self.request('demo'))
        self.assertIn(r'account_scope\u003Ddemo', response.content.decode())
        self.assertContains(response, 'DEMO')

    def test_monitoring_pnl_default_real(self):
        from simulator.broker_monitoring import broker_pnl_summary
        self.assertEqual(broker_pnl_summary()['broker_realized_pnl_all_time'], 17.91)
        self.assertEqual(broker_pnl_summary('demo')['broker_realized_pnl_all_time'], -87812.14)


    def test_real_and_demo_positions_are_not_mixed(self):
        from simulator.tests.factories import make_position
        from simulator.broker_monitoring import position_metrics, net_broker_exposure
        from market_data.feeds import get_feed_manager
        import time
        fm = get_feed_manager()
        previous = {name: dict(getattr(fm, name)) for name in ('_prices','_bids','_asks','_price_ts')}
        try:
            from simulator.tests.test_broker_exposure_engine import _seed_fresh_price
            _seed_fresh_price('EUR/USD', 1.1)
            make_position(self.accounts['ECN'], symbol='EUR/USD', side='BUY', qty=Decimal('1'), avg_price=Decimal('1.1'))
            make_position(self.accounts['DEMO'], symbol='EUR/USD', side='BUY', qty=Decimal('9'), avg_price=Decimal('1.1'))
            real = reporting_exposure('real')
            demo = reporting_exposure('demo')
            self.assertEqual(real.gross_quantity, 1)
            self.assertEqual(demo.gross_quantity, 9)
            self.assertEqual(real.open_position_count, 1)
            self.assertEqual(position_metrics('real')['total_open'], 1)
            projection = net_broker_exposure('real')
            self.assertEqual(projection['risk01_gross_notional'], float(real.gross_notional))
            self.assertEqual(projection['risk01_by_symbol'][0]['net_quantity'], 1)
        finally:
            for name, values in previous.items():
                getattr(fm, name).clear(); getattr(fm, name).update(values)

    def test_ops_template_uses_scoped_broker_figures(self):
        from django.template.loader import render_to_string
        html = render_to_string('simulator/ops_panel.html', {'account_scope': 'demo',
            'scope_label': 'DEMO', 'account_scopes': [('real','Reales'),('demo','DEMO')],
            'broker_report': {'exposure': {'risk01_net_notional': 1234,
                'risk01_long_notional': 1234, 'risk01_short_notional': 0,
                'risk01_pricing_coverage_pct': 100, 'risk01_unpriced_position_count': 0,
                'risk01_broker_unrealized_counterparty_pnl': -17, 'total_open_positions': 1},
                'pnl': {'broker_fee_revenue_all_time': 4, 'broker_counterparty_pnl_all_time': 12,
                    'broker_realized_pnl_all_time': 16}}})
        self.assertIn('DEMO', html)
        self.assertIn('Resultado realizado del broker', html)
        self.assertIn('1234.00', html)
        self.assertIn('16.00', html)
        self.assertIn('-17.00', html)


class LedgerTraceTests(TestCase):
    def setUp(self):
        self.a = make_account(account_type='ECN', balance=Decimal('100'))
        self.a.balance = Decimal('97'); self.a.save(update_fields=['balance'])
        LedgerEntry.objects.create(account=self.a, event_type='COMMISSION', amount=-1, balance_after=97)
        LedgerEntry.objects.create(account=self.a, event_type='FEE', amount=-2, balance_after=97)

    def test_grouped_historical_balance_is_explained_without_rewriting(self):
        before = list(LedgerEntry.objects.values())
        result = ledger_trace('real', self.a.pk)
        rows = list(result['page_obj'])
        self.assertEqual(result['final_difference'], 0)
        self.assertEqual(rows[0].reconstructed_balance, 97)
        self.assertEqual(rows[1].reconstructed_balance, 99)
        self.assertEqual(rows[1].trace_difference, -2)
        self.assertEqual(list(LedgerEntry.objects.values()), before)
        self.a.refresh_from_db(); self.assertEqual(self.a.balance, 97)

    def test_cross_scope_account_cannot_leak(self):
        self.assertIsNone(ledger_trace('demo', self.a.pk)['trace_account'])

    def test_missing_initial_balance_is_not_invented(self):
        TradingAccount.objects.filter(pk=self.a.pk).update(initial_balance=None)
        result = ledger_trace('real', self.a.pk)
        self.assertIsNone(result['final_difference'])
        self.assertIsNone(result['reconstructed_final'])

    def test_pagination_keeps_all_prior_movements(self):
        for n in range(60):
            LedgerEntry.objects.create(account=self.a, event_type='ADJUSTMENT', amount=1, balance_after=98+n)
        result = ledger_trace('real', self.a.pk, page=2)
        rows = list(result['page_obj'])
        self.assertEqual(rows[-1].reconstructed_balance, 99)
        self.assertEqual(rows[0].reconstructed_balance, 107)

    def test_current_balance_mismatch_is_visible(self):
        TradingAccount.objects.filter(pk=self.a.pk).update(balance=98)
        self.assertEqual(ledger_trace('real', self.a.pk)['final_difference'], 1)

    def test_trace_view_renders_and_denies_unauthorized_staff(self):
        ma = LedgerEntryAdmin(LedgerEntry, admin.site)
        r = RequestFactory().get('/', {'account_id':self.a.pk})
        r.session = {}
        r.user = make_user(is_staff=True, is_superuser=True)
        self.assertContains(ma.trace_view(r), 'Saldo final reconstruido')
        r.user = make_user(is_staff=True)
        with self.assertRaises(PermissionDenied): ma.trace_view(r)
