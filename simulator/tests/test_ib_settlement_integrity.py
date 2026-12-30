"""Settlement invariants, with synthetic actors and wallets only."""
from decimal import Decimal as M
from django.utils import timezone as tz
from django.core.exceptions import PermissionDenied, ValidationError
from simulator.ib_reconciliation import resolve_failure
from django.test import Client, override_settings
from django.test import TestCase
from django.urls import reverse
from simulator.tests import test_ib_treasury_credit_03 as base
from simulator.tests import test_ib_commission_triggers_02a as eg
from simulator.tests.factories import make_user, make_account, make_broker_ledger
from .staff_session import staff_session
from simulator.models import IBCommissionObligation as O, IBCommissionAdjustment as A, IBCommissionRule as R, TreasuryOperationRequest as T, WalletTransaction as Tx, BrokerLedger as L, ChallengeProduct
from simulator import ib_treasury_settlement as st, ib_commission_reversal as ar, treasury_requests as tr, ib_commission as calc, ib_commission_triggers as sweep
from simulator.wallet_ledger import get_or_create_wallet, reconcile_wallet
from simulator.ib_admin_ops import ib_needs_attention, ib_obligation_status_label, ib_commission_summary

@override_settings(IB_SETTLEMENT_FROM='2020-01-01T00:00:00+00:00')
class SettlementIntegrityTests(TestCase):

    def setUp(self):
        self.sub, self.rev, self.exe = [base._request_for(f()) for f in (base._make_submitter, base._make_reviewer, base._make_executor)]
        self.ib = make_user()
        self.ref = eg._make_referral(self.ib)
        self.client_user = make_user()
        self.attr = eg._make_attribution(self.client_user, self.ref)
        self.account = make_account(user=self.client_user, account_type='STANDARD')
        self.w = get_or_create_wallet(self.ib)[0]
        self.rule = eg._make_rule(R.RULE_PER_LOT, referral=self.ref, fixed_amount=M('5'))
        self.cutoff = tz.now() - tz.timedelta(minutes=30)

    def lot(self, qty='2.50'):
        return calc.generate_per_lot_obligation(eg._make_lot_event(self.account, qty=qty))

    def prep(self):
        ob = st.approve_obligation(self.lot(), request=self.rev)
        return (ob, st.link_treasury_request(ob, request=self.sub))

    def post(self, t):
        tr.approve_treasury_request(t, request=self.rev)
        return tr.execute_treasury_request(t, request=self.exe)

    def credit(self):
        ob, t = self.prep()
        self.post(t)
        return st.sync_obligation_from_treasury(ob)['obligation']

    def adjustment(self, ob, amt='2.50'):
        a = ar.submit_adjustment(ob, amount=M(amt), reason='Prueba interna de corrección de la comisión', request=self.sub)
        a = ar.approve_adjustment(a, request=self.rev)
        return (a, ar.link_adjustment_to_treasury(a, request=self.sub))

    def check_wallet(self, amount):
        rec = reconcile_wallet(self.w.pk)
        self.assertEqual((rec['stored'], rec['computed'], rec['drift'], rec['ok']), (M(amount), M(amount), 0, True))

    def test_ciclo(self):
        ob, t = self.prep()
        self.assertEqual(ob.calculated_amount, M('12.50'))
        self.assertEqual(st.link_treasury_request(ob, request=self.sub).pk, t.pk)
        self.check_wallet('0')
        t = self.post(t)
        self.check_wallet('12.50')
        self.assertEqual(t.wallet_transaction.tx_type, Tx.TX_REBATE)
        self.assertEqual(t.wallet_transaction.amount, M('12.50'))
        self.assertEqual(st.reconcile_approved_obligations()['credited'], 1)
        self.assertEqual(st.reconcile_approved_obligations()['credited'], 0)
        ob.refresh_from_db()
        a, at = self.adjustment(ob)
        self.assertEqual(ar.link_adjustment_to_treasury(a, request=self.sub).pk, at.pk)
        at = self.post(at)
        self.assertEqual(at.wallet_transaction.amount, M('-2.50'))
        self.assertEqual(ar.reconcile_pending_adjustments()['executed'], 1)
        self.assertEqual(ar.reconcile_pending_adjustments()['executed'], 0)
        self.check_wallet('10')
        self.assertEqual(Tx.objects.filter(wallet=self.w).count(), 2)
        summary = ib_commission_summary(self.ref)
        self.assertEqual((summary['credited'], summary['reversed']), (M('12.50'), M('2.50')))

    def test_admin(self):
        for model in ('ibcommissionobligation', 'ibcommissionadjustment', 'treasuryoperationrequest', 'wallettransaction', 'ibcommissionrule'):
            path = reverse('admin:simulator_' + model + '_changelist')
            self.assertTrue(path.endswith('/simulator/' + model + '/'))

    def test_cola_abonos(self):
        ts = T.objects.bulk_create([T(wallet=self.w, amount=1, operation_type=T.OP_IB_COMMISSION, status=T.ST_PENDING) for i in range(500)])
        O.objects.bulk_create([O(attribution=self.attr, referral=self.ref, rule=self.rule, rule_type=R.RULE_PER_LOT, source_event_type='prueba', source_event_id=i + 1, calculated_amount=1, status=O.ST_APPROVED, treasury_operation=t) for i, t in enumerate(ts)])
        ob, t = self.prep()
        self.post(t)
        res = st.reconcile_approved_obligations()
        self.assertEqual((res['scanned'], res['skipped'], res['credited']), (500, 499, 1))
        ob.refresh_from_db()
        self.assertEqual(ob.status, O.ST_CREDITED)
        self.check_wallet('12.50')
        self.assertEqual(st.sync_obligation_from_treasury(ob)['obligation'].status, O.ST_CREDITED)
        self.check_wallet('12.50')

    def test_cola_ajustes(self):
        ob = self.credit()
        ts = T.objects.bulk_create([T(wallet=self.w, amount=M('0.01'), operation_type=T.OP_MANUAL_DEBIT, status=T.ST_PENDING) for i in range(500)])
        A.objects.bulk_create([A(obligation=ob, referral=self.ref, amount=M('0.01'), reason='ensayo', status=A.ST_APPROVED, treasury_operation=t) for t in ts])
        a, t = self.adjustment(ob)
        self.post(t)
        res = ar.reconcile_pending_adjustments()
        self.assertEqual((res['scanned'], res['skipped'], res['executed']), (500, 499, 1))
        a.refresh_from_db()
        self.assertEqual(a.status, A.ST_EXECUTED)
        self.check_wallet('10')
        self.assertEqual(ar.sync_adjustment_from_treasury(a)['adjustment'].status, A.ST_EXECUTED)

    def test_abono_rechazado(self):
        ob, t = self.prep()
        tr.reject_treasury_request(t, 'Rechazo de prueba para revisión', request=self.rev)
        res = st.sync_obligation_from_treasury(ob)
        ob = res['obligation']
        self.assertTrue(ib_needs_attention(ob))
        self.assertEqual(st.link_treasury_request(ob, request=self.sub).pk, t.pk)
        self.check_wallet('0')

    def test_ajuste_rechazado(self):
        ob = self.credit()
        a, t = self.adjustment(ob, '12.50')
        tr.reject_treasury_request(t, 'Rechazo de prueba para revisión', request=self.rev)
        res = ar.sync_adjustment_from_treasury(a)
        a = res['adjustment']
        self.assertEqual(a.status, A.ST_APPROVED)
        self.assertEqual(ar.remaining_reversible(ob), 0)
        self.assertEqual(ar.link_adjustment_to_treasury(a, request=self.sub).pk, t.pk)
        self.check_wallet('12.50')

    def test_inconsistencia_abono(self):
        ob, t = self.prep()
        T.objects.filter(pk=t.pk).update(status=T.ST_EXECUTED, executed_at=tz.now())
        got = st.sync_obligation_from_treasury(ob)['obligation']
        self.assertEqual(got.status, O.ST_APPROVED)
        self.assertTrue(ib_needs_attention(got))
        self.assertFalse(Tx.objects.filter(wallet=self.w).exists())

    def test_inconsistencia_ajuste(self):
        ob = self.credit()
        a, t = self.adjustment(ob)
        T.objects.filter(pk=t.pk).update(status=T.ST_EXECUTED, executed_at=tz.now())
        self.assertEqual(ar.sync_adjustment_from_treasury(a)['outcome'], 'treasury_mismatch')
        self.check_wallet('12.50')

    def test_fracciones(self):
        R.objects.filter(pk=self.rule.pk).update(fixed_amount=M('0.50'))
        obs = [self.lot('0.01') for i in range(2)]
        self.assertEqual([o.calculated_amount for o in obs], [0, M('0.01')])
        self.assertEqual(obs[0].status, O.ST_ACCRUED)
        self.assertEqual(obs[1].status, O.ST_PENDING)
        self.assertEqual(st.approve_obligation(obs[1], request=self.rev).status, O.ST_APPROVED)
        self.check_wallet('0')

    def test_cambio_precio(self):
        eg._make_rule(R.RULE_CHALLENGE_PERCENT, referral=self.ref, percentage=M('10'))
        product = eg._make_challenge_product('200.00')
        dep = eg._make_deposit(self.client_user, '200.00', challenge_product=product, credited_at=tz.now())
        en = eg._make_enrollment(self.client_user, product, deposit=dep)
        product.price_usd = M('300.00')
        product.save(update_fields=['price_usd'])
        self.assertEqual(sweep.sweep_challenge_percent(self.cutoff)['generated'], 1)
        ob = O.objects.get(source_event_id=en.pk)
        self.assertEqual(ob.calculated_amount, M('20'))

    def test_porcentuales(self):
        for kind in (R.RULE_DEPOSIT_PERCENT, R.RULE_CHALLENGE_PERCENT, R.RULE_TRADING_COMMISSION_REVENUE_SHARE, R.RULE_SPREAD_REVENUE_SHARE):
            eg._make_rule(kind, referral=self.ref, percentage=M('10'))
        for i in range(2):
            eg._make_deposit(self.client_user, '100', credited_at=tz.now())
            product = eg._make_challenge_product()
            dep = eg._make_deposit(self.client_user, '200', challenge_product=product, credited_at=tz.now())
            eg._make_enrollment(self.client_user, product, deposit=dep)
            for typ in (L.REV_COMMISSION, L.REV_SPREAD):
                make_broker_ledger(revenue_type=typ, amount=M('4.00'), source_account=self.account)
        for sweep_fn in [sweep.sweep_deposit_percent, sweep.sweep_challenge_percent, sweep.sweep_trading_commission_revenue_share, sweep.sweep_spread_revenue_share]:
            outcomes = [sweep_fn(self.cutoff, batch_size=n)['generated'] for n in [1, 1, 1, 2]]
            self.assertEqual(outcomes, [1, 1, 0, 0])

    def test_atraso_31(self):
        eg._make_rule(R.RULE_DEPOSIT_PERCENT, referral=self.ref, percentage=M('10'), effective_from=tz.now() - tz.timedelta(hours=1))
        type(self.attr).objects.filter(pk=self.attr.pk).update(attributed_at=tz.now() - tz.timedelta(hours=1))
        eg._make_deposit(self.client_user, '100', credited_at=tz.now() - tz.timedelta(minutes=31))
        self.assertEqual(sweep.sweep_deposit_percent(self.cutoff)['generated'], 0)
        self.assertEqual(sweep.sweep_deposit_percent(self.cutoff, scheduled=True)['generated'], 1)

    def test_corte_de_pago(self):
        from simulator.broker_economics_summary import broker_economics_summary, ib_expense_breakdown, PERIOD_TODAY
        ob, t = self.prep()
        O.objects.filter(pk=ob.pk).update(created_at=tz.now() - tz.timedelta(days=2))
        self.post(t)
        st.sync_obligation_from_treasury(ob)
        a, at = self.adjustment(ob)
        self.post(at)
        ar.sync_adjustment_from_treasury(a)
        self.check_wallet('10')
        today = broker_economics_summary(period=PERIOD_TODAY).ib_expense
        alltime = broker_economics_summary().ib_expense
        group = ib_expense_breakdown(group_by='referral', period=PERIOD_TODAY)
        self.assertEqual((today.net_paid, alltime.net_paid, group[0].net_paid), (M('10.00'), M('10.00'), M('10.00')))

    def test_reparto_501(self):
        eg._make_rule(R.RULE_TRADING_COMMISSION_REVENUE_SHARE, referral=self.ref, percentage=M('10'))
        acc = make_account(user=make_user(), account_type='STANDARD')
        L.objects.bulk_create([L(revenue_type=L.REV_COMMISSION, amount=4, source_account=acc, economic_date=tz.now().date()) for i in range(500)])
        row = make_broker_ledger(revenue_type=L.REV_COMMISSION, amount=4, source_account=self.account)
        res = [sweep.sweep_trading_commission_revenue_share(self.cutoff) for i in range(2)]
        self.assertEqual([r['generated'] for r in res], [1, 0])
        self.assertEqual(O.objects.get().calculated_amount, M('0.40'))

    def test_ajuste_con_otra_cantidad(self):
        ob = self.credit()
        a, t = self.adjustment(ob)
        self.post(t)
        A.objects.filter(pk=a.pk).update(amount=M('3.50'))
        res = ar.sync_adjustment_from_treasury(a)
        self.assertEqual(res['adjustment'].status, A.ST_APPROVED)
        self.assertEqual(ib_commission_summary(self.ref)['reversed'], M('0.00'))
        self.check_wallet('10')

    def test_ait(self):
        from simulator.tasks import reconcile_ib_commission_adjustments_task, reconcile_ib_treasury_settlement_task
        ob, t = self.prep()
        self.post(t)
        for expected in (1, 0):
            self.assertEqual(reconcile_ib_treasury_settlement_task.run()['credited'], expected)
        ob.refresh_from_db()
        a, t = self.adjustment(ob)
        self.post(t)
        for expected in (1, 0):
            self.assertEqual(reconcile_ib_commission_adjustments_task.run()['executed'], expected)
        self.check_wallet('10')

    def test_manual_resolution(self):
        from django.contrib.admin.models import LogEntry
        ob, t = self.prep()
        tr.reject_treasury_request(t, 'Solicitud rechazada en prueba', request=self.rev)
        with self.assertRaises(PermissionDenied):
            resolve_failure(O, ob.pk, t.pk, 'Revisión', request=self.sub)
        with self.assertRaises(ValidationError):
            resolve_failure(O, ob.pk, t.pk, '', request=self.rev)
        self.resolve_admin(ob, t)
        ob.refresh_from_db()
        self.assertEqual(ob.status, O.ST_PENDING)
        self.assertEqual(ob.metadata['ib_resolutions'][0]['request_id'], t.pk)
        self.assertIsNone(ob.treasury_operation_id)
        self.assertTrue(LogEntry.objects.filter(user=self.rev.user, object_id=str(ob.pk)).exists())
        with self.assertRaises(ValidationError):
            resolve_failure(O, ob.pk, t.pk, 'Repetición bloqueada', request=self.rev)
        self.check_wallet('0')
        self.assertEqual(T.objects.count(), 1)

    def resolve_admin(self, item, t):
        c = Client(enforce_csrf_checks=True)
        staff_session(c, self.rev.user)
        name = item._meta.model_name
        detail = reverse('admin:simulator_' + name + '_change', args=[item.pk])
        path = reverse('admin:ib_resolve_' + name, args=[item.pk])
        response = c.get(detail)
        self.assertContains(response, path)
        data = {'reason': 'Revisión de la solicitud cancelada', 'reviewed': 'yes', 'operation': t.pk}
        self.assertEqual(c.post(path, data).status_code, 403)
        data['csrfmiddlewaretoken'] = c.cookies['csrftoken'].value
        self.assertRedirects(c.post(path, data), detail, fetch_redirect_response=False)

    def test_manual_release_debit(self):
        ob = self.credit()
        a, t = self.adjustment(ob, '12.50')
        tr.reject_treasury_request(t, 'Rechazo de prueba', request=self.rev)
        self.resolve_admin(a, t)
        a.refresh_from_db()
        self.assertEqual(a.status, A.ST_REJECTED)
        self.assertEqual(ar.remaining_reversible(ob), M('12.50'))
        self.check_wallet('12.50')

    def test_disputed_movement_cannot_be_retried(self):
        ob, t = self.prep()
        self.post(t)
        T.objects.filter(pk=t.pk).update(status=T.ST_FAILED, wallet_transaction=None)
        with self.assertRaises(ValidationError):
            resolve_failure(O, ob.pk, t.pk, 'Movimiento previo', request=self.rev)
        self.check_wallet('12.50')

    def test_source_and_wallet_consistency(self):
        ob, t = self.prep()
        self.post(t)
        tx = Tx.objects.get(wallet=self.w)
        Tx.objects.filter(pk=tx.pk).update(note='Otra solicitud')
        self.assertEqual(st.sync_obligation_from_treasury(ob)['outcome'], 'treasury_mismatch')
        self.assertEqual(st.reconcile_approved_obligations()['failed'], 1)

    def test_fraction_replay(self):
        R.objects.filter(pk=self.rule.pk).update(fixed_amount=M('0.40'))
        for idx in range(3):
            event = eg._make_lot_event(self.account, qty='0.01')
            item = calc.generate_per_lot_obligation(event)
            self.assertEqual(item.pk, calc.generate_per_lot_obligation(event).pk)
        self.assertEqual(O.objects.count(), 3)
        self.assertEqual(O.objects.filter(status=O.ST_PENDING).get().calculated_amount, M('0.01'))
        self.assertEqual(M(item.metadata['carry_after']), M('0.002'))

    def test_debit_changed_before_approval(self):
        ob = self.credit()
        a, t = self.adjustment(ob)
        A.objects.filter(pk=a.pk).update(amount=M('4.00'))
        with self.assertRaises(ValidationError):
            tr.approve_treasury_request(t, request=self.rev)
        self.check_wallet('12.50')

    def test_bad_precision(self):
        ob = self.credit()
        for amt in ('NaN', '0.009', '2.501', 'Infinity'):
            with self.assertRaises(ValueError):
                self.adjustment(ob, amt)
        self.assertFalse(A.objects.exists())

    def test_different_rules_do_not_share_remainders(self):
        R.objects.filter(pk=self.rule.pk).update(fixed_amount=M('0.40'))
        first = self.lot('0.02')
        self.assertEqual(first.status, O.ST_ACCRUED)
        R.objects.filter(pk=self.rule.pk).update(effective_until=tz.now())
        eg._make_rule(R.RULE_PER_LOT, referral=self.ref, fixed_amount=M('0.25'),
                      effective_from=tz.now())
        second = self.lot('0.01')
        self.assertEqual(second.status, O.ST_ACCRUED)
        self.assertEqual(M(second.metadata['carry_before']), 0)

    def test_changed_currency(self):
        ob, op = self.prep()
        T.objects.filter(pk=op.pk).update(currency='EUR')
        with self.assertRaises(ValidationError):
            tr.approve_treasury_request(op, request=self.rev)
        self.check_wallet('0')

    def test_mismatched_challenge_owner(self):
        eg._make_rule(R.RULE_CHALLENGE_PERCENT, referral=self.ref, percentage=M('10'))
        product = eg._make_challenge_product('200.00')
        dep = eg._make_deposit(make_user(), '200.00', challenge_product=product, credited_at=tz.now())
        en = eg._make_enrollment(self.client_user, product, deposit=dep)
        self.assertIsNone(calc.generate_challenge_percent_obligation(en))

    def test_old_settlement_cannot_consume_future_fractions(self):
        R.objects.filter(pk=self.rule.pk).update(fixed_amount=M('0.40'))
        self.lot('0.02')
        with override_settings(IB_SETTLEMENT_FROM='2090-01-01T00:00:00+00:00'):
            self.assertIsNone(self.lot('0.01'))
        item = self.lot('0.01')
        self.assertEqual(M(item.metadata['carry_after']), M('0.002'))


from django.test import TransactionTestCase, skipUnlessDBFeature


@skipUnlessDBFeature('has_select_for_update')
@override_settings(IB_SETTLEMENT_FROM="2020-01-01T00:00:00+00:00")
class ConcurrentAccrualTests(TransactionTestCase):
    def test_two_simultaneous_events_and_retry(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connections
        ib = eg._make_referral(make_user())
        customer = make_user()
        eg._make_attribution(customer, ib)
        eg._make_rule(R.RULE_PER_LOT, referral=ib, fixed_amount=M('0.50'))
        account = make_account(user=customer, account_type='STANDARD')
        one, two = [eg._make_lot_event(account, qty='0.01') for _ in range(2)]
        gate = Barrier(3)

        def generate(pk):
            try:
                event = type(one).objects.get(pk=pk)
                gate.wait(timeout=10)
                return calc.generate_per_lot_obligation(event).pk
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=3) as workers:
            a, b, c = workers.map(generate, [one.pk, two.pk, one.pk])
        self.assertEqual(a, c)
        self.assertNotEqual(a, b)
        self.assertEqual(O.objects.get(status=O.ST_PENDING).calculated_amount, M('0.01'))
        self.assertEqual(O.objects.filter(status=O.ST_ACCRUED).count(), 1)
        self.assertFalse(Tx.objects.exists())
