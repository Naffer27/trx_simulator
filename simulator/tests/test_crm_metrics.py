"""CRM owner dashboard: authorization, read-only queries and financial boundaries."""
from datetime import datetime, timedelta, timezone as tz
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.template import Context, Template
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from simulator.crm_metrics import build_metrics
from simulator.crm_views import csv_cell
from simulator.luma_models import LumaQuote
from simulator.models import (
    BrokerLedger, Deposit, IBNetworkLink, KYCProfile, LotExecutionEvent, OwnerRoot,
    Position, Referral, ReferralAttribution, Trade, TraderScore, TradingAccount,
    Wallet, WalletTransaction,
)
from simulator.tests.factories import make_user, make_account

NOW = datetime(2026, 11, 28, 23, tzinfo=tz.utc)
URL = reverse('simulator:crm_metrics')


def customer(age=90, **kwargs):
    user = make_user(**kwargs)
    get_user_model().objects.filter(pk=user.pk).update(date_joined=NOW-timedelta(days=age))
    user.refresh_from_db()
    return user


def luma(user, age=80, amount='25', status='CREDITED', linked=True, transaction=None):
    wallet, _ = Wallet.objects.get_or_create(user=user)
    if status == 'CREDITED' and linked and transaction is None:
        transaction = WalletTransaction.objects.create(wallet=wallet, tx_type='DEPOSIT', amount=amount, balance_after=amount)
    quote = LumaQuote.objects.create(user=user, gross_usdt=amount, fee_usdt=0, net_usdt=amount,
        usd_per_usdt=1, credit_usd=amount, project_slug='test-only', customer_ref=f'user:{user.pk}',
        status=status, wallet_transaction=transaction, credited_at=NOW-timedelta(days=age) if status == 'CREDITED' else None)
    LumaQuote.objects.filter(pk=quote.pk).update(created_at=NOW-timedelta(days=age))
    return quote


def legacy(user, age=100, amount='10', credited=True, linked=True, **kwargs):
    dep = Deposit.objects.create(user=user, amount_usd=amount, crypto_currency='USDT', credited=credited,
        credited_at=NOW-timedelta(days=age) if credited else None, **kwargs)
    if credited and linked:
        from .test_closing_lab import post
        post(dep)
    return dep


def activity(user, age, kind='ECN'):
    account = make_account(user=user, account_type=kind)
    event = LotExecutionEvent.objects.create(account=account, symbol='ETH/USD', side='BUY', qty='0.01',
        execution_price=1600, merged=False, entry_path='manual_ws')
    LotExecutionEvent.objects.filter(pk=event.pk).update(created_at=NOW-timedelta(days=age))
    return account


class CRMReportingTests(TestCase):
    def report(self, **kwargs):
        return build_metrics(period='all', now=NOW, **kwargs)

    def test_empty_state_does_not_invent_rates(self):
        data = self.report()
        self.assertEqual(data['totals']['registrations'], 0)
        self.assertIsNone(data['totals']['conversion'])
        self.assertIsNone(data['totals']['ltv'])
        self.assertEqual(data['sources'], [])

    def test_ftd_is_first_ever_and_internal_transfers_are_not_deposits(self):
        user = customer(age=140)
        legacy(user, age=120, amount='10', confirmed_amount_usd='8')
        luma(user, age=2, amount='25')
        wallet = Wallet.objects.get(user=user)
        WalletTransaction.objects.create(wallet=wallet, tx_type='TRANSFER_IN', amount=500, balance_after=525)
        luma(user, status='WAITING')
        data = self.report()
        self.assertEqual(data['totals']['ftd'], 1)
        self.assertEqual(data['totals']['deposits_total'], Decimal('33'))
        self.assertEqual(data['totals']['days_to_ftd'], 20)
        self.assertEqual(data['funnel'][-1]['count'], 1)
        self.assertEqual(data['cohorts'][0]['month'].month, 7)

    def test_luma_credit_requires_matching_wallet_credit(self):
        user = customer()
        luma(user, linked=False)
        quote = luma(user)
        WalletTransaction.objects.filter(pk=quote.wallet_transaction_id).update(amount=2)
        luma(user, status='REVIEW')
        self.assertEqual(self.report()['totals']['ftd'], 0)

    def test_same_wallet_credit_is_not_counted_in_both_providers(self):
        user = customer(age=150)
        dep = legacy(user, amount=25, linked=False)
        wallet = Wallet.objects.create(user=user)
        transaction = WalletTransaction.objects.create(wallet=wallet, deposit=dep, tx_type='DEPOSIT', amount=25, balance_after=25)
        luma(user, transaction=transaction)
        data = self.report()
        self.assertEqual(data['totals']['deposits_total'], 25)
        self.assertEqual(data['funnel'][-1]['count'], 0)

    def test_uncredited_legacy_is_not_a_customer_deposit(self):
        legacy(customer(), credited=False)
        self.assertEqual(self.report()['totals']['ftd'], 0)

    def test_signed_broker_result_excludes_demo_prop_unassigned_and_adjustments(self):
        user = customer()
        real = make_account(user=user, account_type='ECN')
        for kind in ('DEMO', 'FUNDED', 'CHALLENGE'):
            account = make_account(user=user, account_type=kind)
            BrokerLedger.objects.create(source_account=account, revenue_type='COMMISSION', amount=1000)
        for code, amount in [('COMMISSION', '1.80'), ('SPREAD', '1.54'), ('COUNTERPARTY_PNL', '-14.57'), ('PROVIDER_COST', '-.20'), ('ADJUSTMENT', '500')]:
            BrokerLedger.objects.create(source_account=real, revenue_type=code, amount=amount)
        BrokerLedger.objects.create(revenue_type='COMMISSION', amount=600)
        BrokerLedger.objects.all().update(created_at=NOW-timedelta(days=1))
        data = self.report()
        self.assertEqual(data['totals']['ltv'], Decimal('-11.43'))
        self.assertEqual(data['counterparty'], Decimal('-14.57'))
        self.assertEqual(data['commission'], Decimal('1.80'))

    def test_demo_never_reuses_real_deposits_or_ltv(self):
        user = customer()
        luma(user)
        activity(user, age=1, kind='DEMO')
        data = self.report(account_scope='demo')
        for key in ('ftd', 'conversion', 'ltv', 'days_to_ftd', 'retention', 'churn'):
            self.assertIsNone(data['totals'][key])
        self.assertEqual(data['totals']['deposits_total'], 0)
        self.assertEqual(data['cohorts'], [])

    def test_registration_period_does_not_mislabel_old_customer_as_new_ftd(self):
        old = customer(age=120)
        luma(old, age=2)
        new = customer(age=3)
        luma(new, age=1)
        data = build_metrics(period='month', now=NOW)
        self.assertEqual(data['totals']['registrations'], 1)
        self.assertEqual(data['totals']['ftd'], 1)
        self.assertEqual(data['totals']['days_to_ftd'], 2)

    def test_new_records_appear_without_rebuild_or_backfill(self):
        self.assertEqual(self.report()['totals']['registrations'], 0)
        customer()
        self.assertEqual(self.report()['totals']['registrations'], 1)

    def test_retention_uses_complete_30_to_59_day_windows_only(self):
        retained, inactive, immature = customer(), customer(), customer(age=10)
        for user in (retained, inactive):
            luma(user, age=70)
        luma(immature, age=5)
        activity(retained, age=35)
        data = self.report()
        self.assertEqual(data['totals']['mature'], 2)
        self.assertEqual(data['totals']['retention'], 50)
        self.assertEqual(data['totals']['churn'], 100)
        self.assertTrue(any(c['pending'] for row in data['cohorts'] for c in row['cells']))

    def test_demo_activity_does_not_retain_real_customer(self):
        user = customer()
        luma(user, age=70)
        activity(user, age=35, kind='DEMO')
        self.assertEqual(self.report()['totals']['retention'], 0)

    def test_known_ib_filters_and_unknown_attribution_are_honest(self):
        parent_user, child_user, client, unknown = customer(), customer(), customer(), customer()
        parent = Referral.objects.create(user=parent_user, code='parent')
        child = Referral.objects.create(user=child_user, code='child')
        IBNetworkLink.objects.create(parent=parent, child=child, reason='test')
        ReferralAttribution.objects.create(referred_user=client, referral=child, source='cookie')
        data = self.report(source='ib', ib=str(child.pk))
        self.assertEqual(data['totals']['registrations'], 1)
        self.assertTrue(data['sources'][0]['label'].startswith('Sub-IB'))
        unknown_data = self.report(source='unknown')
        self.assertEqual(unknown_data['totals']['registrations'], 3)
        self.assertEqual(unknown_data['sources'][0]['label'], 'Sin información')

    def test_alerts_distinguish_unpaid_requests_and_review(self):
        user = customer()
        luma(user, status='WAITING', age=2)
        luma(user, status='WAITING', age=0)
        luma(user, status='REVIEW', age=0)
        KYCProfile.objects.create(user=user, status='pending', submitted_at=NOW-timedelta(days=3))
        alerts = self.report()['alerts']
        self.assertEqual(alerts[1]['count'], 1)
        self.assertEqual(alerts[2]['count'], 1)
        self.assertEqual(alerts[3]['count'], 1)
        self.assertEqual(alerts[4]['count'], 1)

    def test_trader_class_counts_accounts_without_reclassifying_them(self):
        user = customer()
        account = make_account(user=user, account_type='ECN')
        make_account(user=user, account_type='ECN')
        demo = make_account(user=user, account_type='DEMO')
        TraderScore.objects.create(account=account, trader_class='ELITE')
        TraderScore.objects.create(account=demo, trader_class='TOXIC')
        data = self.report()
        self.assertEqual(next(r['count'] for r in data['classes'] if r['label'] == 'Élite'), 1)
        self.assertEqual(next(r['count'] for r in data['classes'] if r['label'] == 'Tóxico'), 0)
        self.assertEqual(data['unclassified'], 1)

    def test_report_executes_only_read_queries_with_bounded_query_count(self):
        for _ in range(12):
            luma(customer())
        with CaptureQueriesContext(connection) as queries:
            self.report()
        self.assertLess(len(queries), 35)
        self.assertTrue(all(q['sql'].lstrip().upper().startswith('SELECT') for q in queries))

    def test_invalid_filters_are_rejected(self):
        for kwargs in ({'period': 'bad'}, {'source': 'direct'}, {'account_scope': 'all'}, {'ib': '99999'}):
            with self.assertRaises(ValueError):
                build_metrics(now=NOW, **kwargs)


@override_settings(TOTP_STAFF_REQUIRED=False, INTERACTIVE_SESSION_ENABLED=False)
class CRMAccessTests(TestCase):
    def login_verified(self,user):
        from .test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified
        if user.is_staff:
            _make_totp_device(user)
        self.client.force_login(user)
        if user.is_staff:
            _set_2fa_verified(self.client)


    def setUp(self):
        self.owner = make_user(is_staff=True)
        OwnerRoot.objects.create(user=self.owner, established_by='isolated-test')

    def test_anonymous_html_and_csv_require_login(self):
        for params in ({}, {'format': 'csv'}):
            response = self.client.get(URL, params)
            self.assertEqual(response.status_code, 302)
            self.assertIn('login', response.url)

    def test_staff_superuser_and_client_cannot_access_either_format(self):
        for flags in ({}, {'is_staff': True}, {'is_staff': True, 'is_superuser': True}):
            user = make_user(**flags)
            self.login_verified(user)
            for params in ({}, {'format': 'csv'}):
                self.assertEqual(self.client.get(URL, params).status_code, 403)

    def test_owner_html_renders_with_no_financial_writes(self):
        self.login_verified(self.owner)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(URL, {'period': 'all'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Métricas de clientes')
        self.assertContains(response, 'Sin información')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertTrue(all(q['sql'].lstrip().upper().startswith('SELECT') for q in queries))

    def test_owner_cannot_post_or_modify_from_dashboard(self):
        self.login_verified(self.owner)
        self.assertEqual(self.client.post(URL, {'balance': '100000'}).status_code, 405)

    def test_csv_uses_same_filters_and_no_private_identity_columns(self):
        self.login_verified(self.owner)
        response = self.client.get(URL, {'period': 'all', 'format': 'csv', 'source': 'ib'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('text/csv', response['Content-Type'])
        self.assertEqual(len(response.content.decode('utf-8-sig').splitlines()), 1)
        self.assertNotIn('email', response.content.decode().lower())

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_owner_with_no_device_must_enroll_before_viewing(self):
        self.client.force_login(self.owner)
        response = self.client.get(URL)
        self.assertRedirects(response, reverse('simulator:totp_setup'), fetch_redirect_response=False)

    @override_settings(TOTP_STAFF_REQUIRED=True)
    @patch('simulator.crm_views.totp_session_verified', return_value=True)
    def test_owner_verified_session_can_view(self, _verified):
        self.login_verified(self.owner)
        self.assertEqual(self.client.get(URL).status_code, 200)

    def test_invalid_query_returns_400(self):
        self.login_verified(self.owner)
        self.assertEqual(self.client.get(URL, {'account_scope': 'all'}).status_code, 400)
        self.assertEqual(self.client.get(URL, {'format': 'json'}).status_code, 400)

    def test_navigation_checks_owner_identity_not_superuser_flag(self):
        template = Template('{% load crm_access %}{% can_view_crm user as allowed %}{% if allowed %}METRICS{% endif %}')
        self.assertEqual(template.render(Context({'user': self.owner})), 'METRICS')
        outsider = make_user(is_staff=True, is_superuser=True)
        self.assertEqual(template.render(Context({'user': outsider})), '')

    def test_csv_text_cannot_execute_a_formula(self):
        for value in ('=SUM(A1)', '+cmd', '-cmd', '@function', '\t=1'):
            self.assertTrue(csv_cell(value).startswith("'"))
        self.assertEqual(csv_cell(Decimal('-14.57')), Decimal('-14.57'))
