from datetime import timedelta
from decimal import Decimal
from fractions import Fraction
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction, connection, close_old_connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from simulator.ib_admin_ops import change_commission_rate
from simulator.ib_commission import generate_per_lot_obligation
from simulator.ib_network import link_sub_ib, process_execution, sweep_network
from simulator.ib_percentage import configure_percentage_plan, resolve_percentage_plan
from simulator.models import (
    IBCommissionObligation, IBNetworkAccrual, IBNetworkCarry, IBNetworkExecution,
    IBNetworkPercentagePlan, LedgerEntry, OwnerRoot, TreasuryOperationRequest,
    Wallet, WalletTransaction,
)
from simulator.tests.factories import make_account, make_user
from simulator.tests.test_ib_commission_engine_01 import (
    _make_attribution, _make_lot_event, _make_referral, _make_rule,
)


class PercentagePlanTests(TestCase):
    def setUp(self):
        self.owner = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner, established_by='isolated test')
        self.direct = _make_referral()
        self.parents = [_make_referral() for _ in range(6)]
        child = self.direct
        for parent in self.parents:
            link_sub_ib(child, parent, reason='isolated test')
            child = parent
        self.trader = make_user()
        _make_attribution(self.trader, self.direct)
        self.account = make_account(user=self.trader, account_type='STANDARD')
        self.rule = _make_rule(fixed_amount=Decimal('10'))

    def configure(self, values=(60, 20, 10, 5, 5), **kwargs):
        return configure_percentage_plan(percentages=values, actor=self.owner, reason='test version', **kwargs)

    def event(self, qty='1'):
        return _make_lot_event(self.account, qty=qty)

    def test_direct_plus_five_percentages_no_money_moved(self):
        before = list(Wallet.objects.values())
        self.account.refresh_from_db()
        balance = self.account.balance
        plan = self.configure()
        done = process_execution(self.event())
        amounts = [Fraction(x) for x in done.accruals.order_by('level').values_list('exact_amount', flat=True)]
        self.assertEqual(amounts, [6, 2, 1, Fraction(1, 2), Fraction(1, 2)])
        self.assertEqual(sum(amounts), 10)
        direct = IBCommissionObligation.objects.get(rule_type='PER_LOT')
        self.assertEqual(direct.calculated_amount, Decimal('10'))
        first = done.accruals.get(level=1)
        self.assertEqual(first.percentage_plan_id, plan.pk)
        self.assertEqual(first.obligation.basis_amount, Decimal('10'))
        self.assertEqual(first.obligation.applied_percentage_rate, Decimal('60'))
        self.assertEqual(first.obligation.metadata['direct_obligation_id'], direct.pk)
        self.assertFalse(done.accruals.filter(referral=self.parents[5]).exists())
        self.assertEqual(list(Wallet.objects.values()), before)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, balance)
        self.assertFalse(WalletTransaction.objects.exists())
        self.assertFalse(TreasuryOperationRequest.objects.exists())
        self.assertFalse(LedgerEntry.objects.exists())
        self.assertEqual(set(IBCommissionObligation.objects.values_list('status', flat=True)), {'PENDING'})

    def test_direct_rate_change_scales_future_superiors_only(self):
        self.rule.fixed_amount = Decimal('3'); self.rule.save()
        self.configure()
        old_event = self.event()
        old = process_execution(old_event)
        snapshot = list(IBCommissionObligation.objects.order_by('pk').values())
        change_commission_rate(self.direct, '10', request=SimpleNamespace(user=self.owner))
        new = process_execution(self.event())
        self.assertEqual(Fraction(old.accruals.get(level=1).exact_amount), Fraction(18, 10))
        self.assertEqual(Fraction(new.accruals.get(level=1).exact_amount), 6)
        self.assertEqual(list(IBCommissionObligation.objects.filter(pk__in=[x['id'] for x in snapshot]).order_by('pk').values()), snapshot)
        self.assertEqual(process_execution(old_event).pk, old.pk)

    def test_delayed_execution_uses_old_plan_and_old_direct_rate(self):
        first = self.configure()
        event = self.event()
        second = self.configure((40, 20, 10, 5, 5), expected_plan_id=first.pk)
        change_commission_rate(self.direct, '20', request=SimpleNamespace(user=self.owner))
        old = process_execution(event)
        self.assertEqual(old.accruals.get(level=1).percentage_plan_id, first.pk)
        self.assertEqual(Fraction(old.accruals.get(level=1).exact_amount), 6)
        current = process_execution(self.event())
        self.assertEqual(current.accruals.get(level=1).percentage_plan_id, second.pk)
        self.assertEqual(Fraction(current.accruals.get(level=1).exact_amount), 8)

    def test_existing_direct_snapshot_is_the_percentage_base(self):
        self.configure()
        event = self.event('0.003')
        direct = generate_per_lot_obligation(event)
        done = process_execution(event)
        self.assertEqual(done.accruals.get(level=1).exact_amount, '9/500')
        self.assertEqual(IBCommissionObligation.objects.get(pk=direct.pk).calculated_amount, Decimal('.03'))

    def test_plan_activation_does_not_recalculate_legacy_events(self):
        call_command('initialize_ib_network', apply=True, stdout=StringIO())
        old = self.event()
        self.configure()
        legacy = process_execution(old)
        self.assertIsNone(legacy.accruals.get(level=1).percentage_plan_id)
        self.assertEqual(Fraction(legacy.accruals.get(level=1).exact_amount), Fraction(1, 2))
        current = process_execution(self.event())
        self.assertEqual(Fraction(current.accruals.get(level=1).exact_amount), 6)

    def test_no_legacy_rules_means_no_pre_activation_accrual(self):
        old = self.event()
        self.configure()
        self.assertEqual(sweep_network()['scanned'], 0)
        self.assertEqual(process_execution(old).accruals.count(), 0)

    def test_per_ib_override_and_zero_disable_without_legacy_fallback(self):
        global_plan = self.configure()
        override = self.configure((0, 0, 0, 0, 0), referral=self.direct)
        self.assertEqual(resolve_percentage_plan(self.direct).pk, override.pk)
        self.assertEqual(resolve_percentage_plan(self.parents[0]).pk, global_plan.pk)
        call_command('initialize_ib_network', apply=True, stdout=StringIO())
        self.assertEqual(process_execution(self.event()).accruals.count(), 0)

    def test_frozen_level_is_not_compressed_or_redistributed(self):
        self.configure()
        self.parents[0].risk_status = 'FROZEN'; self.parents[0].save()
        done = process_execution(self.event())
        self.assertFalse(done.accruals.filter(level=1).exists())
        self.assertEqual(Fraction(done.accruals.get(level=2).exact_amount), 2)

    def test_frozen_direct_and_synthetic_accounts_excluded(self):
        self.configure()
        for kind in ('DEMO', 'CHALLENGE', 'FUNDED'):
            account = make_account(user=self.trader, account_type=kind)
            self.assertEqual(process_execution(_make_lot_event(account)).accruals.count(), 0)
        self.direct.risk_status = 'FROZEN'; self.direct.save()
        self.assertEqual(process_execution(self.event()).accruals.count(), 0)
        self.assertFalse(IBCommissionObligation.objects.exists())

    def test_subcent_conservation_and_existing_carry_preserved(self):
        self.configure()
        IBNetworkCarry.objects.create(referral=self.parents[3], remainder='1/200')
        for _ in range(2):
            process_execution(self.event('0.01'))
        paid = sum(IBCommissionObligation.objects.filter(rule_type='SUB_IB_PER_LOT').values_list('calculated_amount', flat=True))
        carry = sum(Fraction(x) for x in IBNetworkCarry.objects.values_list('remainder', flat=True))
        self.assertEqual(Fraction(paid) + carry, Fraction(2, 10) + Fraction(1, 200))

    def test_retry_does_not_duplicate(self):
        self.configure()
        event = self.event()
        first = process_execution(event)
        snapshot = list(IBCommissionObligation.objects.values())
        self.assertEqual(process_execution(event).pk, first.pk)
        self.assertEqual(list(IBCommissionObligation.objects.values()), snapshot)

    def test_failure_rolls_back_all_new_accruals_and_receipt(self):
        self.configure()
        event = self.event()
        with patch('simulator.ib_network.IBNetworkAccrual.objects.create', side_effect=RuntimeError('rollback test')):
            with self.assertRaises(RuntimeError):
                process_execution(event)
        self.assertFalse(IBNetworkExecution.objects.exists())
        self.assertFalse(IBCommissionObligation.objects.exists())
        self.assertFalse(IBNetworkCarry.objects.exists())
        self.assertEqual(process_execution(event).accruals.count(), 5)

    def test_sweep_supports_percentage_only_activation_and_backlog(self):
        self.configure()
        for _ in range(3): self.event()
        self.assertEqual(sweep_network(2)['scanned'], 2)
        self.assertEqual(sweep_network(2)['scanned'], 1)
        self.assertEqual(sweep_network(2)['scanned'], 0)

    def test_invalid_percentages_leave_current_plan_unchanged(self):
        old = self.configure()
        for values in ((101, 0, 0, 0, 0), (-1, 0, 0, 0, 0), (60, 30, 10, 5, 5),
                       ('NaN', 0, 0, 0, 0), ('Infinity', 0, 0, 0, 0), (1, 2), (60.0001, 20, 10, 5, 4)):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                self.configure(values, expected_plan_id=old.pk)
        old.refresh_from_db()
        self.assertIsNone(old.effective_until)
        self.assertEqual(IBNetworkPercentagePlan.objects.count(), 1)

    def test_owner_only_even_for_another_superuser(self):
        for actor in (self.trader, make_user(is_staff=True, is_superuser=True)):
            with self.assertRaises(PermissionDenied):
                configure_percentage_plan(percentages=(60, 20, 10, 5, 5), actor=actor, reason='denied')
        self.assertFalse(IBNetworkPercentagePlan.objects.exists())

    def test_stale_edit_rejected_without_replacing_new_version(self):
        first = self.configure()
        second = self.configure((50, 20, 10, 5, 5), expected_plan_id=first.pk)
        with self.assertRaises(ValidationError):
            self.configure((40, 20, 10, 5, 5), expected_plan_id=first.pk)
        self.assertEqual(resolve_percentage_plan(self.direct).pk, second.pk)

    def test_database_rejects_negative_total_and_duplicate_global(self):
        plan = self.configure()
        for values in ({'level_1': -1}, {'level_1': 61}):
            with self.assertRaises(IntegrityError), transaction.atomic():
                IBNetworkPercentagePlan.objects.filter(pk=plan.pk).update(**values)
        with self.assertRaises(IntegrityError), transaction.atomic():
            IBNetworkPercentagePlan.objects.create(created_by=self.owner, reason='duplicate', effective_from=timezone.now())

    def test_ambiguous_history_fails_closed_and_is_retryable(self):
        self.configure()
        IBNetworkPercentagePlan.objects.create(created_by=self.owner, reason='bad imported history',
            effective_from=timezone.now()-timedelta(days=1), effective_until=timezone.now()+timedelta(days=1))
        with self.assertRaises(ValidationError): process_execution(self.event())
        self.assertFalse(IBNetworkExecution.objects.exists())
        self.assertFalse(IBCommissionObligation.objects.exists())

    def test_portal_displays_applied_program_and_other_ib_scope_is_ignored(self):
        self.configure()
        self.configure((30, 20, 10, 5, 5), referral=self.parents[1])
        self.client.force_login(self.direct.user)
        response = self.client.get(reverse('simulator:associates_program'), {'referral_id': self.parents[1].pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['network_plan'].level_1, Decimal('60'))
        self.assertContains(response, '60%')
        self.assertNotContains(response, 'Cada nivel superior recibe la mitad')

    def test_admin_edits_create_versions_and_block_other_superuser(self):
        self.client.force_login(self.owner)
        add = reverse('admin:simulator_ibnetworkpercentageplan_add')
        data = dict(referral='', level_1='60', level_2='20', level_3='10', level_4='5', level_5='5', reason='initial')
        self.assertEqual(self.client.get(add).status_code, 200)
        self.assertEqual(self.client.post(add, data).status_code, 302)
        old = IBNetworkPercentagePlan.objects.get()
        change = reverse('admin:simulator_ibnetworkpercentageplan_change', args=[old.pk])
        data.update(level_1='50', reason='future change')
        self.assertEqual(self.client.post(change, data).status_code, 302)
        old.refresh_from_db()
        self.assertEqual(old.level_1, Decimal('60'))
        self.assertIsNotNone(old.effective_until)
        self.assertEqual(IBNetworkPercentagePlan.objects.count(), 2)
        stranger = make_user(is_superuser=True, is_staff=True)
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(add).status_code, 403)
        self.assertEqual(self.client.post(add, data).status_code, 403)

    def test_percentage_obligation_uses_existing_treasury_controls(self):
        from simulator.tests.test_ib_treasury_credit_03 import _settle_fully
        self.configure()
        ob = process_execution(self.event()).accruals.get(level=1).obligation
        settled, treasury = _settle_fully({'obligation': ob})
        self.assertEqual(settled.status, 'CREDITED')
        self.assertEqual(treasury.wallet.user_id, self.parents[0].user_id)
        self.assertEqual(treasury.wallet.available_balance, Decimal('6'))

    def test_rate_screen_links_percentages_and_hides_inapplicable_legacy_rates(self):
        plan = self.configure()
        self.client.force_login(self.owner)
        response = self.client.get(reverse('admin:ib_referral_change_rate', args=[self.direct.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('admin:simulator_ibnetworkpercentageplan_change', args=[plan.pk]))
        self.assertContains(response, 'Programa porcentual activo')
        self.assertNotContains(response, 'value="SUB_IB_BUDGET"')

    def test_overlapping_imported_interval_blocks_new_configuration(self):
        plan = self.configure()
        IBNetworkPercentagePlan.objects.create(created_by=self.owner, reason='imported future',
            effective_from=timezone.now()+timedelta(days=1), effective_until=timezone.now()+timedelta(days=2))
        with self.assertRaises(ValidationError):
            self.configure((50, 20, 10, 5, 5), expected_plan_id=plan.pk)
        plan.refresh_from_db()
        self.assertIsNone(plan.effective_until)

    def test_initial_activation_preview_idempotency_and_owner(self):
        options = dict(owner_id=self.owner.pk, reason='Owner-approved activation', stdout=StringIO())
        before = list(IBCommissionObligation.objects.values())
        rates = list(self.rule.__class__.objects.values())
        call_command('initialize_ib_percentage_plan', **options)
        self.assertFalse(IBNetworkPercentagePlan.objects.exists())
        call_command('initialize_ib_percentage_plan', apply=True, **options)
        call_command('initialize_ib_percentage_plan', apply=True, **options)
        self.assertEqual(IBNetworkPercentagePlan.objects.count(), 1)
        with self.assertRaises(CommandError):
            call_command('initialize_ib_percentage_plan', apply=True, percentages=['50','20','10','5','5'], **options)
        with self.assertRaises(CommandError):
            call_command('initialize_ib_percentage_plan', owner_id=self.trader.pk, reason='denied', apply=True)
        self.assertEqual(list(self.rule.__class__.objects.values()), rates)
        self.assertEqual(list(IBCommissionObligation.objects.values()), before)
        self.assertFalse(WalletTransaction.objects.exists())

    def test_held_or_cancelled_direct_requires_review_without_new_upstream_commissions(self):
        self.configure()
        for status, held in [('CANCELLED', False), ('REVERSED', False), ('PENDING', True)]:
            event = self.event()
            direct = generate_per_lot_obligation(event)
            direct.status = status
            direct.is_held = held
            direct.save()
            with self.assertRaises(ValidationError):
                process_execution(event)
            self.assertFalse(IBNetworkExecution.objects.filter(event=event).exists())
        self.assertFalse(IBNetworkAccrual.objects.exists())

    def test_portal_retains_child_list_with_percentage_program(self):
        self.configure()
        self.client.force_login(self.parents[0].user)
        response = self.client.get(reverse('simulator:associates_program'))
        self.assertContains(response, self.direct.code)
        self.assertContains(response, 'Sub-IB directos (1)')


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locks')
class PercentageConcurrencyTests(TransactionTestCase):
    setUp = PercentagePlanTests.setUp
    configure = PercentagePlanTests.configure
    event = PercentagePlanTests.event

    def race(self, fn):
        barrier = Barrier(2)
        def run(i):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return fn(i)
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, range(2)))

    def test_concurrent_retry_records_one_set(self):
        self.configure()
        event = self.event()
        results = self.race(lambda _: process_execution(event).pk)
        self.assertEqual(results[0], results[1])
        self.assertEqual(IBCommissionObligation.objects.count(), 6)
        self.assertEqual(IBNetworkAccrual.objects.count(), 5)

    def test_concurrent_edits_keep_one_winner_and_original_history(self):
        plan = self.configure()
        def edit(i):
            try:
                return self.configure((40+i,20,10,5,5), expected_plan_id=plan.pk).pk
            except ValidationError:
                return None
        results = self.race(edit)
        self.assertEqual(sum(v is not None for v in results), 1)
        self.assertEqual(IBNetworkPercentagePlan.objects.count(), 2)
        self.assertEqual(IBNetworkPercentagePlan.objects.filter(effective_until=None).count(), 1)
        plan.refresh_from_db()
        self.assertEqual(plan.level_1, Decimal('60'))
