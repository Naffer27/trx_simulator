"""Regression checks, entirely synthetic. No external service or credentials needed."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal as D
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.db.models import Sum
from django.test import Client, RequestFactory, TestCase, TransactionTestCase
from django.template.loader import render_to_string
from django.urls import reverse

from simulator import deposit_lab as lab
from simulator.deposit_lab_models import DepositTrial, DepositPolicy, DepositEvent
from simulator.models import (Deposit, TradingAccount, InternalTransfer, WalletTransaction, LumaQuote,
                              WithdrawalRequest, PSPRoute, CountryRule, OwnerRoot)
from simulator.templatetags.deposit_lab_tags import totals
from .factories import make_user
from .test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified

ROUTE = dict(country='CO', method='wire', currency='USD', entity='MB')
LIMITS = dict(maximum='100', daily='150', monthly='200', version=0, mode='allow')
HEADER = ','.join(lab.HEADER)+'\n'


def rule(**changes):
    return lab.policy(1, **{**ROUTE, **LIMITS, **changes})


def order(**changes):
    return lab.request_trial(1, **{**ROUTE, 'token':uuid.uuid4(), 'client':'SIM-01', 'amount':'100', **changes})


def step(row, action, actor=1, cost='0', key=None):
    return lab.advance(actor,row.pk,action,key or uuid.uuid4(),cost)


def csvline(row, key='TEST-00000001', who='SIM-01', currency='USD', amount='100', cost='1.75'):
    return ','.join((key, 'SIM-'+row.pk.hex, who, currency, amount, cost))


def bank(row, **changes):
    return lab.import_statement(2, HEADER+csvline(row, **changes))


def card(until='settle', cost='0.25'):
    rule(method='card')
    row=order(method='card')
    for cmd in ('authenticate','authorize','capture','settle'):
        row=step(row,cmd,cost=cost)
        if cmd==until:
            break
    return row


class Policies(TestCase):
    def test_missing_rule_or_residence(self):
        for country in ('CO',''):
            row=order(country=country)
            self.assertFalse(row.admitted)
            self.assertFalse(lab.actions(row))
            self.assertEqual(bank(row,key='TEST-'+row.pk.hex[:16].upper())['review'],1)
        self.assertEqual(totals()['action'],2)

    def test_invalid_route(self):
        for kw in (dict(entity='OTHER'),dict(method='usdt'),dict(currency='COP'),dict(country='ZZ'),
                   dict(mode='live'),dict(country=''),dict(daily='99'),dict(monthly='149')):
            with self.assertRaises(lab.LabError):
                rule(**kw)
        self.assertFalse(DepositPolicy.objects.exists())

    def test_versioned_pause(self):
        rule()
        first=order()
        rule(version=1,mode='pause')
        with self.assertRaises(lab.LabError):
            rule(version=1)
        self.assertEqual(order().status,'review')
        self.assertEqual(bank(first)['credited'],1)
        self.assertEqual(DepositEvent.objects.filter(kind='rule').count(),2)
        self.assertEqual(first.version,1)

    def test_explicit_review(self):
        rule(mode='review')
        self.assertEqual(order().status,'review')

    def test_validate_amount(self):
        for x in ('-1','1.005','NaN','1E2','0','inf','1000000000','0.001','1,00'):
            with self.assertRaises(lab.LabError):
                order(amount=x)
        with self.assertRaises(lab.LabError):
            order(client='SIM-21')

    def test_retry_same_reference(self):
        rule()
        first=order()
        self.assertEqual(order(token=first.pk).pk,first.pk)
        with self.assertRaises(lab.LabError):
            order(token=first.pk,amount='99')
        self.assertEqual(DepositEvent.objects.filter(kind='order').count(),1)

    def test_transaction_daily_boundary_and_client(self):
        rule()
        self.assertIn('operación',order(amount='100.01').reason)
        self.assertTrue(order().admitted)
        self.assertTrue(order(amount='50').admitted)
        self.assertIn('diario',order(amount='0.01').reason)
        self.assertTrue(order(client='SIM-02').admitted)

    def test_monthly_and_reset(self):
        rule()
        def day(month,day):
            return patch('django.utils.timezone.now',return_value=datetime(2026,month,day,12,tzinfo=timezone.utc))
        for n in (1,2):
            with day(11,n):
                self.assertTrue(order().admitted)
        with day(11,3):
            self.assertIn('mensual',order().reason)
        with day(12,1):
            self.assertTrue(order().admitted)

    def test_cross_country_cannot_reset_budget(self):
        rule()
        rule(country='ES')
        order()
        self.assertIn('diario',order(country='ES').reason)

    def test_currency_entity_method_separate(self):
        for kw in ({},dict(entity='SB'),dict(method='card'),dict(currency='EUR')):
            rule(**kw)
            self.assertTrue(order(**kw).admitted)
        self.assertEqual(len(totals()['groups']),4)


class Transfers(TestCase):
    def setUp(self):
        rule()
        self.row=order()

    def test_same_amount_distinct_references_and_replay(self):
        other=order(client='SIM-02')
        text=HEADER+csvline(self.row)+'\n'+csvline(other,'TEST-00000002','SIM-02')
        self.assertEqual(lab.import_statement(2,text)['credited'],2)
        self.assertEqual(lab.import_statement(2,text)['duplicate'],2)
        self.assertEqual(totals()['groups'][0]['net'],D('196.50'))
        self.assertEqual(DepositEvent.objects.aggregate(v=Sum('delta'))['v'],200)

    def test_collision_rolls_back_batch(self):
        with self.assertRaises(lab.LabError):
            lab.import_statement(1,HEADER+csvline(self.row)+'\n'+csvline(self.row,amount='90'))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status,'waiting')
        self.assertFalse(DepositEvent.objects.filter(kind='wire_match').exists())

    def test_additional_receipt(self):
        bank(self.row)
        self.assertEqual(bank(self.row,key='TEST-FFAAEEBB')['review'],1)
        self.assertEqual(totals()['groups'][0]['balance'],100)
        self.assertEqual(totals()['warnings'],1)

    def test_partial_and_return(self):
        bank(self.row,amount='25')
        self.assertEqual(totals()['groups'][0]['held'],25)
        row=step(self.row,'refund')
        with self.assertRaises(lab.LabError):
            step(row,'approve')
        row=step(row,'approve',actor=2)
        self.assertEqual(row.status,'refunded')
        self.assertEqual(totals()['groups'][0]['returns'],25)
        self.assertEqual(totals()['groups'][0]['difference'],0)

    def test_wrong_currency(self):
        self.assertEqual(bank(self.row,currency='EUR')['review'],1)
        self.row.refresh_from_db()
        self.assertFalse(lab.actions(self.row))
        self.assertEqual(self.row.balance,0)
        self.assertEqual(totals()['groups'][0]['gross'],0)

    def test_overpayment(self):
        self.assertEqual(bank(self.row,amount='103')['review'],1)
        self.assertEqual(totals()['groups'][0]['held'],103)
        self.assertEqual(totals()['groups'][0]['balance'],0)

    def test_third_party(self):
        self.assertEqual(bank(self.row,who='SIM-03')['review'],1)
        self.row.refresh_from_db()
        self.assertIn('Titular',self.row.reason)
        self.assertFalse(self.row.balance)

    def test_late_bank(self):
        step(self.row,'expire')
        self.assertEqual(bank(self.row)['review'],1)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status,'expired')

    def test_unidentified_is_separate(self):
        row=DepositTrial()
        self.assertEqual(bank(row)['review'],1)
        self.assertEqual(bank(row)['duplicate'],1)
        self.assertEqual(totals()['unknown'],1)
        self.assertEqual(totals()['groups'][0]['balance'],0)

    def test_strict_input(self):
        line=csvline(self.row)
        for text in ('',line,HEADER+line.replace('SIM-01','=BAD'),HEADER+line.replace('TEST-','REAL-'),
                     HEADER+line.replace('1.75','101'),HEADER+(line+'\n')*101,HEADER+'A'*33000):
            with self.assertRaises(lab.LabError):
                lab.import_statement(1,text)
        self.assertFalse(DepositEvent.objects.filter(kind__startswith='wire').exists())

    def test_wire_has_no_card_actions(self):
        for action in ('authenticate','authorize','capture','settle','return','dispute'):
            with self.assertRaises(lab.LabError):
                step(self.row,action)


class Cards(TestCase):
    def test_no_credit_until_settlement(self):
        rule(method='card')
        row=order(method='card')
        for cmd in ('authenticate','authorize','capture','return'):
            row=step(row,cmd)
            self.assertEqual(row.balance,0)
        row=step(row,'settle',cost='1.37')
        self.assertEqual(row.balance,100)
        self.assertEqual(totals()['groups'][0]['net'],D('98.63'))

    def test_wrong_order_and_duplicate(self):
        row=card('authorize')
        with self.assertRaises(lab.LabError):
            step(row,'settle')
        row=step(row,'capture')
        key=uuid.uuid4()
        for i in range(2):
            self.assertEqual(step(row,'settle',key=key).balance,100)
        for k in (key,uuid.uuid4()):
            with self.assertRaises(lab.LabError):
                step(row,'settle',cost='1',key=k)
        self.assertEqual(DepositEvent.objects.filter(kind='settle').count(),1)

    def test_expired_and_late(self):
        row=step(card('authorize'),'expire')
        self.assertEqual(step(row,'late').balance,0)
        with self.assertRaises(lab.LabError):
            step(row,'capture')

    def test_rejected_cannot_settle(self):
        row=step(card('authenticate'),'decline')
        self.assertEqual(step(row,'return').balance,0)
        with self.assertRaises(lab.LabError):
            step(row,'settle')

    def test_excessive_fee(self):
        row=card('capture')
        with self.assertRaises(lab.LabError):
            step(row,'settle',cost='100.01')

    def test_refund_dual_control_idempotent_ledger(self):
        row=step(card(),'refund')
        with self.assertRaises(lab.LabError):
            step(row,'approve')
        key=uuid.uuid4()
        for i in range(2):
            row=step(row,'approve',actor=2,key=key)
            self.assertEqual(row.balance,0)
        self.assertEqual(DepositEvent.objects.filter(kind='approve').count(),1)
        self.assertEqual(DepositEvent.objects.filter(trial=row.pk).aggregate(v=Sum('delta'))['v'],0)
        self.assertEqual(totals()['ib'],1)
        step(row,'ib')
        self.assertEqual(totals()['ib'],0)
        self.assertEqual(totals()['groups'][0]['difference'],0)

    def test_cancel_request(self):
        row=step(step(card(),'refund'),'cancel')
        self.assertEqual(row.status,'credited')
        self.assertEqual(row.balance,100)
        self.assertIsNone(row.requester)

    def test_dispute_won(self):
        row=step(card(),'dispute')
        self.assertEqual(totals()['disputes'],1)
        with self.assertRaises(lab.LabError):
            step(row,'refund')
        self.assertEqual(step(row,'win').balance,100)

    def test_dispute_after_use(self):
        row=step(card(),'use')
        self.assertEqual(row.balance,50)
        with self.assertRaises(lab.LabError):
            step(row,'refund')
        row=step(step(row,'dispute'),'lose')
        self.assertEqual(row.balance,0)
        self.assertEqual(row.shortfall,50)
        self.assertTrue(row.ib_review)
        g=totals()['groups'][0]
        self.assertEqual(g['difference'],0)
        self.assertEqual(g['net'],D('-0.25'))
        with self.assertRaises(lab.LabError):
            step(row,'lose')

    def test_no_payments_or_accounts_modified(self):
        models=[Deposit,TradingAccount,InternalTransfer,WalletTransaction,LumaQuote,
                WithdrawalRequest,PSPRoute,CountryRule]
        before=[list(m.objects.values()) for m in models]
        with patch('requests.sessions.Session.request',side_effect=AssertionError('external request')):
            step(step(card(),'dispute'),'lose')
            rule()
            bank(order())
        self.assertEqual(before,[list(m.objects.values()) for m in models])
        for m in (DepositTrial,DepositPolicy,DepositEvent):
            self.assertFalse(any(f.is_relation for f in m._meta.get_fields()))


class ControlDesk(TestCase):
    def setUp(self):
        self.owner=make_user(is_staff=True,is_superuser=True)
        _make_totp_device(self.owner)
        self.client.force_login(self.owner)
        _set_2fa_verified(self.client)
        self.url=reverse('admin:simulator_deposittrial_changelist')

    def test_page_psp_and_home(self):
        self.assertContains(self.client.get(reverse('admin:simulator_psproute_changelist')),self.url)
        self.assertContains(self.client.get(self.url),'Solo ensayos'.upper())
        self.assertContains(self.client.get(self.url,ROUTE),'Colombia')

    def test_save_open_and_import(self):
        saved=self.client.post(self.url,dict(do='save',**ROUTE,**LIMITS))
        self.assertEqual(saved.status_code,302)
        form=dict(do='open',**ROUTE,token=uuid.uuid4(),amount='100',client='SIM-01')
        for i in range(2):
            res=self.client.post(self.url,form,follow=True)
            self.assertContains(res,'SIM-'+form['token'].hex)
        self.assertEqual(DepositTrial.objects.count(),1)
        text=res.context['example']
        data=dict(do='csv',statement=text,item=form['token'].hex)
        self.assertContains(self.client.post(self.url,data,follow=True),'Ingreso conciliado')
        self.assertEqual(DepositTrial.objects.get().balance,100)

    def test_card_steps_with_selected_method(self):
        row=card('capture')
        resp=self.client.get(self.url,{'item':row.pk.hex})
        self.assertContains(resp,'Liquidar y conciliar')
        self.assertEqual(resp.context['keys']['method'],'card')
        data=dict(do='step',step='settle',item=row.pk.hex,token=uuid.uuid4(),cost='0.45')
        self.assertContains(self.client.post(self.url,data,follow=True),'Solicitar devolución total')
        self.assertEqual(DepositTrial.objects.get().cost,D('0.45'))

    def test_denied_staff(self):
        user=make_user(is_staff=True)
        _make_totp_device(user)
        self.client.force_login(user)
        _set_2fa_verified(self.client)
        self.assertIn(self.client.get(self.url).status_code,(302,403))
        self.assertIn(self.client.post(self.url,dict(do='save',**ROUTE,**LIMITS)).status_code,(302,403))
        self.assertFalse(DepositPolicy.objects.exists())

    def test_anonymous_and_csrf(self):
        c=Client(enforce_csrf_checks=True)
        self.assertIn(c.get(self.url).status_code,(302,403))
        c.force_login(self.owner)
        _set_2fa_verified(c)
        self.assertEqual(c.post(self.url,dict(do='save',**ROUTE,**LIMITS)).status_code,403)
        self.assertFalse(DepositPolicy.objects.exists())

    def test_reject_file_or_bad_reference(self):
        rule()
        row=order()
        data=dict(do='csv',statement=HEADER+csvline(row))
        self.assertEqual(self.client.post(self.url,dict(data,item='not-a-token')).status_code,400)
        self.assertEqual(self.client.post(self.url,dict(data,file=SimpleUploadedFile('test.txt',b'123'))).status_code,400)
        row.refresh_from_db()
        self.assertEqual(row.balance,0)

    def test_owner_summary_isolated(self):
        row=card()
        step(row,'dispute')
        for name in ('ops_panel','crm_metrics'):
            req=RequestFactory().get(reverse('simulator:'+name))
            req.user=self.owner
            def render():
                return render_to_string('simulator/deposit_lab_summary.html',{},request=req)
            self.assertIn('1 en disputa',render())
            self.assertIn(self.url,render())
            req.user=make_user(is_staff=True)
            self.assertNotIn(self.url,render())
            req.user=self.owner
            req.path='/preview/'
            self.assertNotIn(self.url,render())

    def test_staff_panels_link(self):
        OwnerRoot.objects.create(user=self.owner, established_by='isolated-test')
        rule()
        row=order()
        bank(row)
        for name in ('ops_panel','crm_metrics'):
            resp=self.client.get(reverse('simulator:'+name),follow=True)
            self.assertContains(resp,self.url)
            self.assertContains(resp,'Excluidos de las cifras')

    def test_no_builtin_edit(self):
        row=card()
        path=reverse('admin:simulator_deposittrial_change',args=[row.pk])
        resp=self.client.post(path,{'balance':'9999'})
        self.assertIn(resp.status_code,(302,403))
        row.refresh_from_db()
        self.assertEqual(row.balance,100)


@skipUnless(connection.vendor=='postgresql','Requires PostgreSQL row locks')
class RaceTests(TransactionTestCase):
    def run_both(self,fn):
        gate=Barrier(2,timeout=12)
        def worker():
            try:
                gate.wait()
                return fn()
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks=[pool.submit(worker) for i in range(2)]
            return [t.result(timeout=20) for t in tasks]

    def test_daily_reservations(self):
        rule()
        self.assertCountEqual(self.run_both(lambda:order().status),['waiting','review'])

    def test_repeated_request(self):
        rule()
        key=uuid.uuid4()
        self.assertEqual(self.run_both(lambda:order(token=key).pk),[key,key])
        self.assertEqual(DepositTrial.objects.count(),1)

    def test_duplicate_bank_import(self):
        rule()
        row=order()
        results=self.run_both(lambda:bank(row))
        self.assertEqual(sum(r['credited'] for r in results),1)
        self.assertEqual(sum(r['duplicate'] for r in results),1)
        self.assertEqual(DepositEvent.objects.filter(kind='wire_match').count(),1)

    def test_simultaneous_settlement(self):
        row=card('capture')
        key=uuid.uuid4()
        self.assertEqual(self.run_both(lambda:step(row,'settle',key=key).balance),[100,100])
        self.assertEqual(DepositEvent.objects.filter(kind='settle').count(),1)
