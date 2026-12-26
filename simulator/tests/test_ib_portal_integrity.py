"""Regression tests for the affiliate portal. All operations use synthetic data."""
import json
from decimal import Decimal
from io import StringIO

from django.conf import settings
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from simulator.crm_metrics import build_metrics
from simulator.ib_admin_ops import ib_directory_queryset, ib_active_trading_client_count
from simulator.ib_commission import (
    generate_spread_revenue_share_obligation,
    generate_trading_commission_revenue_share_obligation,
)
from simulator.ib_commission_triggers import (
    sweep_per_lot, sweep_spread_revenue_share, sweep_trading_commission_revenue_share,
)
from simulator.ib_network import link_sub_ib, process_execution
from simulator.models import (
    BrokerLedger, IBCommissionRule as Rule, IBCommissionObligation as Obligation,
    TreasuryOperationRequest, WalletTransaction,
)
from simulator.tests.factories import make_account, make_broker_ledger, make_spread_config, make_user
from simulator.tests.test_crm_metrics import legacy, luma
from simulator.tests.test_ib_commission_engine_01 import (
    _make_attribution, _make_lot_event, _make_referral, _make_rule,
)
from simulator.tests.test_ib_trading_revenue_savepoint_fix_01 import (
    _clear_prices, _consumer, _db_open_sync, _seed_prices,
)


class AffiliateTests(TestCase):
    def setUp(self):
        self.ref = _make_referral()
        self.trader = make_user()
        _make_attribution(self.trader, self.ref)
        self.client.force_login(self.ref.user)
        self.now = timezone.now()

    def dashboard(self, period='all'):
        response = self.client.get('/associates/', {'period': period})
        self.assertEqual(response.status_code, 200)
        return response.context

    def clients(self, **params):
        response = self.client.get('/associates/clients/', params)
        self.assertEqual(response.status_code, 200)
        return response.context['client_rows']

    def credit(self, source, days=1, **kw):
        row = source(self.trader, **kw)
        ts = self.now - timezone.timedelta(days=days)
        type(row).objects.filter(pk=row.pk).update(credited_at=ts)
        return row, ts

    def assert_credit(self, total, first):
        dash, row = self.dashboard(), self.clients()[0]
        metrics = build_metrics(period='all', ib=str(self.ref.pk))['totals']
        self.assertEqual(metrics['deposits_total'], total)
        self.assertEqual(metrics['ftd'], int(bool(first)))
        self.assertEqual(dash['top_cards']['ftd']['value'], metrics['ftd'])
        self.assertEqual(dash['ib_deposits_total'], total)
        self.assertEqual(row['deposits_total'], total)
        self.assertEqual(row['ftd_date'], first)
        data = json.loads(dash['performance_series_json'])['deposits']
        self.assertEqual(sum(Decimal(str(item['value'])) for item in data), total)

    def test_luma_only_and_partial_legacy_credit(self):
        _, ts = self.credit(luma, amount='25')
        self.assert_credit(25, ts)
        self.credit(legacy, amount='30', confirmed_amount_usd=Decimal('27'))
        self.assert_credit(52, ts)
        self.assertEqual(len(json.loads(self.dashboard()['performance_series_json'])['deposits']), 1)

    def test_ftd_is_lifetime_cash_flow_is_period_scoped(self):
        _, ts = self.credit(legacy, days=12, amount='30', confirmed_amount_usd=Decimal('27'))
        self.credit(luma, amount='25')
        self.assert_credit(52, ts)
        panel = self.dashboard('7d')
        self.assertEqual(panel['ib_deposits_total'], 25)
        self.assertEqual(panel['top_cards']['ftd']['delta'], 0)
        self.assertEqual([v['value'] for v in json.loads(panel['performance_series_json'])['deposits']], [25])

    def test_duplicate_links_and_other_affiliates(self):
        dep, _ = self.credit(legacy, amount='25')
        quote, ts = self.credit(luma, amount='25')
        WalletTransaction.objects.filter(pk=quote.wallet_transaction_id).update(deposit=dep)
        stranger = make_user()
        _make_attribution(stranger, _make_referral())
        legacy(stranger, amount='100')
        self.assert_credit(25, ts)
        self.assertFalse(self.clients(q=stranger.username))

    def test_unmatched_or_unconfirmed_events_are_not_deposits(self):
        self.credit(luma, linked=False)
        bad, _ = self.credit(luma)
        WalletTransaction.objects.filter(pk=bad.wallet_transaction_id).update(amount=3)
        self.credit(luma, days=-2)
        self.credit(legacy, confirmed_amount_usd=Decimal('0'))
        self.credit(legacy, credited=False)
        self.assert_credit(0, None)

    def test_one_trader_many_accounts(self):
        self.ref.clicks = 1
        self.ref.save(update_fields=['clicks'])
        for product in ('ECN', 'STANDARD', 'DEMO', 'DEMO'):
            make_account(self.trader, account_type=product)
        self.credit(luma)
        dash = self.dashboard()
        self.assertEqual([v['value'] for v in dash['funnel_stages']], [1, 1, 1, 1, 1])
        self.assertEqual([dash['top_cards'][k]['value'] for k in ('live', 'demo')], [2, 2])
        for rate in dash['conversion_rates'].values():
            self.assertEqual(rate, {'num': 1, 'den': 1, 'pct': 100})

    def test_deposit_without_live_account_does_not_convert_another_customer(self):
        other = make_user()
        _make_attribution(other, self.ref)
        make_account(other, account_type='ECN')
        self.credit(luma)
        self.ref.clicks = 1
        self.ref.save(update_fields=['clicks'])
        dash = self.dashboard()
        self.assertEqual(dash['top_cards']['ftd']['value'], 1)
        self.assertEqual(dash['conversion_rates']['ftd'], {'num': 0, 'den': 1, 'pct': 0})
        self.assertIsNone(dash['conversion_rates']['registration']['pct'])

    def test_staff_do_not_count_as_clients(self):
        self.trader.is_staff = True
        self.trader.save(update_fields=['is_staff'])
        self.credit(luma)
        _make_lot_event(make_account(self.trader, account_type='RETAIL'))
        dash = self.dashboard()
        self.assertEqual([v['value'] for v in dash['top_cards'].values()], [0, 0, 0, 0])
        self.assertFalse(self.clients())
        directory = ib_directory_queryset().get(pk=self.ref.pk)
        self.assertEqual((directory.client_count, directory.month_lots), (0, 0))

    def test_lots_and_activity_match_the_directory(self):
        live = make_account(self.trader, account_type='ECN')
        for product in ('DEMO', 'FUNDED', 'CHALLENGE'):
            _make_lot_event(make_account(self.trader, account_type=product), qty='1')
        for expected, status in ((0, 'Dormant'), (Decimal('0.45'), 'Active')):
            if expected:
                _make_lot_event(live, qty='0.45')
            row = self.clients(status=status.lower())[0]
            dash = self.dashboard()
            self.assertEqual(row['status_label'], status)
            self.assertEqual(row['traded_volume'], expected)
            self.assertEqual(dash['ib_traded_volume'], expected)
            self.assertEqual(dash['lot_totals']['lifetime'], expected)
            self.assertEqual(ib_directory_queryset().get(pk=self.ref.pk).month_lots, expected)
            since = self.now - timezone.timedelta(days=1)
            self.assertEqual(ib_active_trading_client_count(self.ref, since), int(bool(expected)))

    def test_network_history_is_private_and_amounts_belong_to_the_payee(self):
        ref = self.ref
        parents = []
        for depth in range(4):
            parent = _make_referral()
            link_sub_ib(ref, parent, reason='test network')
            parents.append(parent)
            ref = parent
        _make_rule(fixed_amount=Decimal('5'))
        call_command('initialize_ib_network', apply=True, stdout=StringIO())
        event = _make_lot_event(make_account(self.trader, account_type='STANDARD'), qty='1')
        process_execution(event)
        process_execution(event)
        snapshot = list(Obligation.objects.order_by('pk').values())
        self.assertEqual(sum(r['calculated_amount'] for r in snapshot), Decimal('5.93'))
        self.assertEqual(self.clients()[0]['commission_total'], 5)
        self.assertEqual(self.dashboard()['history_rows'][0]['trader_label'], self.trader.username)
        for parent in parents:
            self.client.force_login(parent.user)
            page = self.client.get('/associates/', {'referral': self.ref.pk})
            self.assertIsNone(page.context['history_rows'][0]['trader_label'])
            self.assertNotContains(page, self.trader.username)
            self.assertContains(page, 'Comisión de red')
            self.assertFalse(self.clients(q=self.trader.username))
        self.assertEqual(list(Obligation.objects.order_by('pk').values()), snapshot)
        self.assertFalse(WalletTransaction.objects.exists())

    def test_optional_components_both_languages_no_cross_affiliate_rates(self):
        for rule in (Rule.RULE_DEPOSIT_PERCENT, Rule.RULE_CHALLENGE_PERCENT):
            _make_rule(rule_type=rule, referral=self.ref, percentage=Decimal('10'), fixed_amount=None)
        _make_rule(rule_type=Rule.RULE_DEPOSIT_PERCENT, referral=_make_referral(),
                   percentage=Decimal('19'), fixed_amount=None)
        for lang, label, held in (('en', 'Traditional deposit percentage', 'On Hold'),
                                  ('es', 'Porcentaje sobre depósitos tradicionales', 'Retenidas')):
            self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = lang
            page = self.client.get('/associates/program/')
            self.assertEqual(page.context['active_component_count'], 2)
            self.assertContains(page, label)
            self.assertContains(page, 'Excluye Luma' if lang == 'es' else 'Excludes Luma')
            self.assertNotContains(page, '19%')
            self.assertContains(self.client.get('/associates/'), held)
        self.assertFalse(Obligation.objects.exists())


class RevenueTests(TestCase):
    def setUp(self):
        self.trader = make_user()
        self.ref = _make_referral()
        _make_attribution(self.trader, self.ref)
        self.cutoff = timezone.now() - timezone.timedelta(hours=1)
        _make_rule()
        for kind in (Rule.RULE_SPREAD_REVENUE_SHARE, Rule.RULE_TRADING_COMMISSION_REVENUE_SHARE):
            _make_rule(rule_type=kind, percentage=Decimal('10'), fixed_amount=None, effective_from=self.cutoff)

    def simulate(self, product):
        _seed_prices()
        self.addCleanup(_clear_prices)
        make_spread_config()
        account = make_account(self.trader, account_type=product)
        consumer = _consumer(account.pk)
        consumer.account.update(account_type=product, spread_pips=2.0)
        result = _db_open_sync(consumer, 'EUR/USD', 'buy', 0.02, 1.1701, None, None,
                               commission=5.0, new_balance=9995.0)
        self.assertTrue(result['ok'])
        ledger = BrokerLedger.objects.filter(source_account=account)
        self.assertEqual(ledger.count(), 2)
        generators = {
            BrokerLedger.REV_SPREAD: generate_spread_revenue_share_obligation,
            BrokerLedger.REV_COMMISSION: generate_trading_commission_revenue_share_obligation,
        }
        eligible = product == 'ECN'
        for row in ledger:
            self.assertEqual(generators[row.revenue_type](row) is not None, eligible)
        for attempt in range(2):
            for sweep in (sweep_per_lot, sweep_spread_revenue_share, sweep_trading_commission_revenue_share):
                sweep(self.cutoff)
        expected = {Rule.RULE_PER_LOT: Decimal('.20'), Rule.RULE_SPREAD_REVENUE_SHARE: Decimal('.02'),
                    Rule.RULE_TRADING_COMMISSION_REVENUE_SHARE: Decimal('.50')} if eligible else {}
        self.assertEqual(Obligation.objects.count(), len(expected))
        self.assertEqual(dict(Obligation.objects.values_list('rule_type', 'calculated_amount')), expected)
        self.assertFalse(WalletTransaction.objects.exists())
        self.assertFalse(TreasuryOperationRequest.objects.exists())

    def test_demo(self):
        self.simulate('DEMO')

    def test_challenge(self):
        self.simulate('CHALLENGE')

    def test_funded(self):
        self.simulate('FUNDED')

    def test_positive_control(self):
        self.simulate('ECN')

    def test_ineligible_rows_cannot_consume_the_batch(self):
        for kind in ('DEMO', 'CHALLENGE', 'FUNDED', 'STANDARD'):
            account = make_account(self.trader, account_type=kind)
            _make_lot_event(account)
            for rt in (BrokerLedger.REV_COMMISSION, BrokerLedger.REV_SPREAD):
                make_broker_ledger(revenue_type=rt, source_account=account)
        for sweep in (sweep_per_lot, sweep_spread_revenue_share, sweep_trading_commission_revenue_share):
            self.assertEqual(sweep(self.cutoff, batch_size=1)['generated'], 1)
        self.assertEqual(Obligation.objects.count(), 3)

    def test_old_pending_revenue_shares_are_reviewable_not_rewritten(self):
        from django.urls import reverse
        from simulator.tests.test_ib_admin_ops_04b import _make_reviewer

        review = set()
        for kind, status in (('DEMO', 'PENDING'), ('FUNDED', 'APPROVED'), ('CHALLENGE', 'CREDITED'),
                             ('ECN', 'PENDING'), (None, 'PENDING')):
            account = make_account(self.trader, account_type=kind) if kind else None
            for revenue, suffix, rule_name in (
                (BrokerLedger.REV_COMMISSION, 'commission', Rule.RULE_TRADING_COMMISSION_REVENUE_SHARE),
                (BrokerLedger.REV_SPREAD, 'spread', Rule.RULE_SPREAD_REVENUE_SHARE),
            ):
                entry = make_broker_ledger(revenue_type=revenue, source_account=account)
                record = Obligation.objects.create(
                    attribution=self.trader.referral_attribution, referral=self.ref,
                    rule=Rule.objects.get(rule_type=rule_name), rule_type=rule_name,
                    source_event_type='broker_ledger_' + suffix, source_event_id=entry.pk,
                    calculated_amount=Decimal('0.12'), status=status,
                )
                if kind in ('DEMO', 'FUNDED', None):
                    review.add(record.pk)
        snapshot = list(Obligation.objects.order_by('pk').values())
        url = reverse('admin:simulator_ibcommissionobligation_changelist') + '?ib_source=review'
        self.client.force_login(self.ref.user)
        self.assertNotEqual(self.client.get(url).status_code, 200)
        from .test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified
        reviewer = _make_reviewer()
        _make_totp_device(reviewer)
        self.client.force_login(reviewer)
        _set_2fa_verified(self.client)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual({row.pk for row in response.context['cl'].result_list}, review)
        self.assertEqual(list(Obligation.objects.order_by('pk').values()), snapshot)
        self.assertFalse(WalletTransaction.objects.exists())
