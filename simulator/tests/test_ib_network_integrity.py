"""Regression coverage for IB network membership, payouts, carry, sweeps and portal."""
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from simulator.ib_commission import generate_per_lot_obligation
from simulator.ib_commission_triggers import sweep_per_lot
from simulator.ib_network import link_sub_ib, process_execution, sweep_network
from simulator.ib_network_controls import IBPaymentBlocked
from simulator.ib_percentage import configure_percentage_plan
from simulator.ib_reporting import commission_rate_label
from simulator.ib_risk_holds import hold_obligation, release_obligation
from simulator.ib_treasury_settlement import approve_obligation, link_treasury_request
from simulator.models import (
    IBCommissionObligation as Obligation, IBNetworkAccrual, IBNetworkExecution,
    OwnerRoot, TreasuryOperationRequest as Treasury, WalletTransaction,
)
from simulator.treasury_requests import approve_treasury_request, execute_treasury_request
from simulator.tests.factories import make_account, make_user
from simulator.tests.test_ib_commission_engine_01 import (
    _make_attribution, _make_lot_event, _make_referral, _make_rule,
)
from simulator.tests.test_ib_treasury_credit_03 import (
    _make_executor, _make_submitter, _request_for, _settle_fully,
)


class NetworkIntegrityTests(TestCase):
    def setUp(self):
        cache.delete('ib:network:sweep:after:v1')
        self.addCleanup(cache.delete, 'ib:network:sweep:after:v1')
        self.owner = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner, established_by='isolated test')
        self.review = _request_for(self.owner)
        self.direct, self.parent, self.next_parent = [_make_referral() for _ in range(3)]
        link_sub_ib(self.direct, self.parent, reason='test')
        link_sub_ib(self.parent, self.next_parent, reason='test')
        self.trader = make_user()
        self.attr = _make_attribution(self.trader, self.direct)
        self.account = make_account(user=self.trader, account_type='STANDARD')
        self.rule = _make_rule(fixed_amount=Decimal('10'))

    def percentage(self, rates=(60, 20, 10, 5, 5)):
        configure_percentage_plan(percentages=rates, actor=self.owner, reason='test')

    def fixed(self):
        call_command('initialize_ib_network', apply=True, stdout=StringIO())

    def event(self, size='1'):
        return _make_lot_event(self.account, qty=size)

    def pair(self):
        event = self.event()
        done = process_execution(event)
        return generate_per_lot_obligation(event), done.accruals.get(level=1).obligation

    def hold(self, ob):
        hold_obligation(ob, 'review', request=self.review)

    def release(self, ob):
        release_obligation(ob, 'cleared', request=self.review)

    def linked(self, upper):
        approve_obligation(upper, request=self.review)
        return link_treasury_request(upper, request=_request_for(_make_submitter()))

    def test_legacy_requires_clean_direct_before_accrual(self):
        self.fixed()
        for status in ['CANCELLED', 'REVERSED', 'HELD']:
            event = self.event()
            direct = generate_per_lot_obligation(event)
            if status == 'HELD':
                self.hold(direct)
            else:
                direct.status = status
                direct.save(update_fields=['status'])
            with self.assertRaises(IBPaymentBlocked):
                process_execution(event)
        self.assertFalse(IBNetworkExecution.objects.exists())
        self.assertFalse(IBNetworkAccrual.objects.exists())
        self.assertEqual(sweep_network()['waiting'], 3)
        self.release(direct)
        self.assertEqual(sweep_network()['generated'], 2)
        self.assertEqual(sweep_network()['scanned'], 0)

    def test_legacy_hold_after_calculation_prevents_approval(self):
        self.fixed()
        direct, upper = self.pair()
        self.hold(direct)
        with self.assertRaises(IBPaymentBlocked):
            approve_obligation(upper, request=self.review)
        self.release(direct)
        settled, _ = _settle_fully({'obligation': upper})
        self.assertEqual(settled.status, 'CREDITED')

    def test_hold_before_link_and_later_cancellation(self):
        self.percentage()
        direct, upper = self.pair()
        approve_obligation(upper, request=self.review)
        self.hold(direct)
        with self.assertRaises(IBPaymentBlocked):
            link_treasury_request(upper, request=_request_for(_make_submitter()))
        self.release(direct)
        direct.status = 'CANCELLED'
        direct.save(update_fields=['status'])
        with self.assertRaises(IBPaymentBlocked):
            link_treasury_request(upper, request=_request_for(_make_submitter()))
        self.assertFalse(Treasury.objects.exists())

    def test_hold_before_treasury_review(self):
        self.percentage()
        direct, upper = self.pair()
        tx = self.linked(upper)
        self.hold(direct)
        with self.assertRaises(IBPaymentBlocked):
            approve_treasury_request(tx, request=self.review)
        tx.refresh_from_db()
        self.assertEqual(tx.status, Treasury.ST_PENDING)
        self.assertFalse(WalletTransaction.objects.exists())

    def test_final_credit_guard_and_release(self):
        self.percentage()
        direct, upper = self.pair()
        tx = approve_treasury_request(self.linked(upper), request=self.review)
        executor = _request_for(_make_executor())
        for ob in [direct, upper]:
            self.hold(ob)
            with self.assertRaises(IBPaymentBlocked):
                execute_treasury_request(tx, request=executor)
            tx.refresh_from_db()
            self.assertEqual(tx.status, Treasury.ST_APPROVED)
            self.assertFalse(WalletTransaction.objects.exists())
            self.release(ob)
        paid = execute_treasury_request(tx, request=executor)
        self.assertEqual(paid.wallet.available_balance, Decimal('6'))
        self.assertEqual(WalletTransaction.objects.count(), 1)

    def test_hold_between_execution_phases_blocks_credit(self):
        self.percentage()
        direct, upper = self.pair()
        tx = approve_treasury_request(self.linked(upper), request=self.review)
        with patch('simulator.treasury_requests.audit.log_audit') as audit:
            def after_marker(*args, **kwargs):
                if audit.call_count == 1:
                    self.hold(direct)
            audit.side_effect = after_marker
            with self.assertRaises(IBPaymentBlocked):
                execute_treasury_request(tx, request=_request_for(_make_executor()))
        tx.refresh_from_db()
        self.assertEqual(tx.status, Treasury.ST_FAILED)
        self.assertFalse(WalletTransaction.objects.exists())

    def test_carry_tracks_multiple_sources_until_spent(self):
        self.percentage((2, 0, 0, 0, 0))
        events = [self.event('.01') for _ in range(10)]
        rows = [process_execution(e).accruals.get(level=1) for e in events]
        self.assertEqual([i for i, row in enumerate(rows) if row.obligation_id], [4, 9])
        held = generate_per_lot_obligation(events[0])
        self.hold(held)
        with self.assertRaises(IBPaymentBlocked):
            approve_obligation(rows[4].obligation, request=self.review)
        self.assertEqual(approve_obligation(rows[9].obligation, request=self.review).status, 'APPROVED')

    def test_inconsistent_amount_requires_review(self):
        self.percentage()
        _, upper = self.pair()
        Obligation.objects.filter(pk=upper.pk).update(calculated_amount=Decimal('7'))
        with self.assertRaises(IBPaymentBlocked):
            approve_obligation(upper, request=self.review)
        self.assertFalse(Treasury.objects.exists())

    def test_missing_source_blocks_payment(self):
        self.fixed()
        direct, upper = self.pair()
        Obligation.objects.filter(pk=direct.pk).update(source_event_id=9999999)
        with self.assertRaises(IBPaymentBlocked):
            approve_obligation(upper, request=self.review)

    def test_individual_upper_hold_does_not_block_sibling_or_direct(self):
        self.percentage()
        direct, upper = self.pair()
        self.hold(upper)
        other = Obligation.objects.get(referral=self.next_parent)
        for ob in [other, direct]:
            self.assertEqual(approve_obligation(ob, request=self.review).status, 'APPROVED')

    def test_500_held_events_do_not_block_event_501(self):
        self.percentage()
        events = [self.event() for _ in range(500)]
        Obligation.objects.bulk_create([
            Obligation(referral=self.direct, attribution=self.attr, rule=self.rule,
                       rule_type='PER_LOT', source_event_type='per_lot_execution',
                       source_event_id=e.pk, calculated_amount=Decimal('10'), is_held=True)
            for e in events
        ])
        good = self.event()
        report = sweep_network()
        self.assertEqual((report['waiting'], report['scanned'], report['generated']), (500, 1, 2))
        self.assertEqual(IBNetworkExecution.objects.get().event_id, good.pk)
        self.assertEqual(sweep_network()['generated'], 0)
        self.assertFalse(WalletTransaction.objects.exists())

    def test_failure_rotates_and_retries_without_duplicates(self):
        self.fixed()
        first, second = self.event(), self.event()
        with patch('simulator.ib_network._record_accrual', side_effect=RuntimeError('test')):
            with self.assertLogs('simulator.ib_network', level='ERROR'):
                self.assertEqual(sweep_network(1)['failed'], 1)
        self.assertFalse(IBNetworkExecution.objects.exists())
        self.assertEqual(sweep_network(1)['generated'], 2)
        self.assertEqual(IBNetworkExecution.objects.get().event_id, second.pk)
        self.assertEqual(sweep_network(1)['generated'], 2)
        self.assertTrue(IBNetworkExecution.objects.filter(event=first).exists())
        self.assertEqual(Obligation.objects.count(), 6)

    def test_staff_and_admin_rechecked_even_with_cached_user(self):
        self.percentage()
        for role in ['is_staff', 'is_superuser']:
            event = self.event()
            type(self.trader).objects.filter(pk=self.trader.pk).update(**{role: True})
            self.assertIsNone(generate_per_lot_obligation(event))
            self.assertFalse(process_execution(event).accruals.exists())
            type(self.trader).objects.filter(pk=self.trader.pk).update(**{role: False})
        self.assertFalse(Obligation.objects.exists())

    def test_no_late_attribution_in_direct_or_network_retry(self):
        self.fixed()
        trader = make_user()
        event = _make_lot_event(make_account(trader, account_type='ECN'))
        attr = _make_attribution(trader, self.direct)
        self.assertGreater(attr.attributed_at, event.created_at)
        self.assertIsNone(generate_per_lot_obligation(event))
        self.assertEqual(sweep_per_lot(event.created_at)['generated'], 0)
        self.assertEqual(sweep_network()['generated'], 0)
        self.assertFalse(Obligation.objects.exists())

    def test_history_uses_percentage_and_frozen_basis(self):
        self.percentage()
        _, upper = self.pair()
        self.client.force_login(self.parent.user)
        page = self.client.get(reverse('simulator:associates'))
        self.assertContains(page, '#1 · 60% × $10.00')
        self.assertNotContains(page, self.trader.username)
        self.assertEqual(page.context['history_rows'][0]['obligation'].pk, upper.pk)

    def test_legacy_history_uses_original_rate_and_divisor(self):
        self.fixed()
        _, upper = self.pair()
        self.assertEqual(commission_rate_label(upper), '#1 · $0.50/lot')
        self.assertEqual(commission_rate_label(Obligation.objects.get(referral=self.next_parent)),
                         '#2 · $0.50/lot ÷ 2')

    def test_counts_reflect_network_liabilities_only(self):
        self.percentage()
        for kind in ['DEMO', 'CHALLENGE', 'FUNDED']:
            _make_lot_event(make_account(self.trader, account_type=kind))
        stats = sweep_network()
        self.assertEqual((stats['scanned'], stats['excluded'], stats['generated']), (3, 3, 0))
        self.assertFalse(Obligation.objects.exists())
        self.event()
        self.assertEqual(sweep_network()['generated'], 2)
        self.assertEqual(sweep_network()['scanned'], 0)

    def test_subcent_is_accrued_but_not_reported_as_payable(self):
        self.percentage((5, 0, 0, 0, 0))
        self.event('.01')
        stats = sweep_network()
        self.assertEqual((stats['accrued'], stats['generated'], stats['excluded']), (1, 0, 0))
        self.event('.01')
        self.assertEqual(sweep_network()['generated'], 1)
