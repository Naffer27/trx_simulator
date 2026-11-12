from decimal import Decimal
from unittest.mock import patch
from django.contrib.admin import AdminSite
from django.test import TestCase, RequestFactory
from django.utils import timezone
from simulator.admin import BrokerLedgerAdmin
from simulator.broker_economics_summary import _capital_flows_summary, COVERAGE_PARTIAL
from simulator.broker_pnl import PERIOD_TODAY
from simulator.luma_models import LumaQuote
from simulator.models import BrokerLedger, Wallet, WalletTransaction
from simulator.tests.factories import make_account, make_broker_ledger, make_user


class RevenueScopeTests(TestCase):
    def setUp(self):
        self.user = make_user(is_staff=True, is_superuser=True)
        self.admin = BrokerLedgerAdmin(BrokerLedger, AdminSite())
        for kind, amount in [('ECN', '2'), ('DEMO', '100'), ('CHALLENGE', '50')]:
            account = make_account(account_type=kind)
            make_broker_ledger(source_account=account, amount=Decimal(amount))
            if kind == 'ECN':
                make_broker_ledger(source_account=account, amount=Decimal('-3'),
                                  revenue_type=BrokerLedger.REV_COUNTERPARTY_PNL)
        make_broker_ledger(amount=Decimal('7'))

    def dashboard(self, params=None):
        request = RequestFactory().get('/', params or {})
        request.user = self.user
        with patch('simulator.admin.render', side_effect=lambda r, t, c: c):
            return self.admin.revenue_dashboard_view(request)

    def test_default_real_excludes_demo_prop_and_unassigned(self):
        count = BrokerLedger.objects.count()
        result = self.dashboard()
        self.assertEqual(result['grand_total'], 2)
        self.assertEqual(result['period']['today'], 2)
        self.assertEqual(result['counterparty_total'], Decimal('-3'))
        self.assertEqual(BrokerLedger.objects.count(), count)

    def test_separate_scopes_and_invalid_scope(self):
        for scope, total in [('demo',100), ('prop',50), ('unassigned',7), ('bad',2)]:
            with self.subTest(scope=scope):
                result = self.dashboard({'account_scope':scope})
                self.assertEqual(result['grand_total'], total)
                self.assertEqual(result['period']['today'], total)

    def test_template_renders_scope_and_incomplete_result_notice(self):
        request = RequestFactory().get('/')
        request.user = self.user
        response = self.admin.revenue_dashboard_view(request)
        self.assertContains(response, 'Cuentas reales')
        self.assertContains(response, 'no representa beneficio neto')
        self.assertContains(response, 'Resultado de contrapartida')

    def test_staff_without_ledger_permission_denied(self):
        from django.core.exceptions import PermissionDenied
        request = RequestFactory().get('/')
        request.user = make_user(is_staff=True)
        with self.assertRaises(PermissionDenied):
            self.admin.revenue_dashboard_view(request)

    def test_counterparty_respects_dates_and_symbol(self):
        self.assertEqual(self.dashboard({'symbol':'XAU/USD'})['counterparty_total'], 0)
        self.assertEqual(self.dashboard({'date_to':'2000-01-01'})['counterparty_total'], 0)
        self.assertEqual(self.dashboard({'date_from':'invalid'})['grand_total'], 2)


class LumaCapitalSummaryTests(TestCase):
    def test_luma_credit_once_by_credit_date_pending_excluded(self):
        user = make_user()
        wallet, _ = Wallet.objects.get_or_create(user=user)
        entry = WalletTransaction.objects.create(wallet=wallet, tx_type='DEPOSIT',
                amount=Decimal('25'), balance_after=Decimal('25'))
        fields = dict(user=user, gross_usdt=25, fee_usdt=0, net_usdt=25,
                      usd_per_usdt=1, credit_usd=25, project_slug='money', customer_ref='test')
        quote = LumaQuote.objects.create(**fields, status='CREDITED',
                credited_at=timezone.now(), wallet_transaction=entry)
        LumaQuote.objects.filter(pk=quote.pk).update(created_at=timezone.now()-timezone.timedelta(days=2))
        LumaQuote.objects.create(**fields, status='WAITING')
        LumaQuote.objects.create(**fields, status='CREDITED')  # no wallet evidence
        for _ in range(2):
            result = _capital_flows_summary(period=PERIOD_TODAY, start=None, end=None, now=timezone.now())
            self.assertEqual(result.deposits_total, Decimal('25'))
            self.assertEqual(result.coverage.status, COVERAGE_PARTIAL)
        self.assertEqual(WalletTransaction.objects.count(), 1)

    def test_legacy_and_luma_linked_to_same_deposit_are_not_added_twice(self):
        from simulator.models import Deposit
        from simulator.tests.factories import make_deposit
        user = make_user()
        deposit = make_deposit(user, amount_usd=Decimal('25'), status=Deposit.STATUS_CONFIRMED)
        wallet, _ = Wallet.objects.get_or_create(user=user)
        entry = WalletTransaction.objects.create(wallet=wallet, tx_type='DEPOSIT',
                amount=25, balance_after=25, deposit=deposit)
        LumaQuote.objects.create(user=user, gross_usdt=25, fee_usdt=0, net_usdt=25,
                usd_per_usdt=1, credit_usd=25, project_slug='money', customer_ref='test',
                status='CREDITED', credited_at=timezone.now(), wallet_transaction=entry)
        result = _capital_flows_summary(period=PERIOD_TODAY, start=None, end=None, now=timezone.now())
        self.assertEqual(result.deposits_total, Decimal('25'))
