"""Transaction monitoring on isolated Django test databases, all movements synthetic."""
from io import StringIO
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.test import skipUnlessDBFeature
from simulator import transaction_monitor as monitor
from simulator.aml_models import MonitorPolicy, MonitorEvidence, MonitorCycle
from django.utils import timezone
from django.db import connection, connections
from simulator import aml, aml_center, antifraud
from simulator.aml_models import ComplianceAlert as A, ComplianceEntry, ComplianceRun, CountryRule, DueDiligence
from simulator.models import KYCProfile, WalletTransaction as Tx, WithdrawalRequest as W
from simulator.tests.factories import make_user, make_wallet
from simulator.tests.test_aml import staff_login
from simulator.tests.test_mixed_deposits import MixedDepositTests as _Mixed
from simulator.luma_payments import create_quote, settle_receipt
from simulator.wallet_ledger import credit_wallet, debit_wallet
payload=_Mixed.payload
del _Mixed

def scan(**kwargs):
    stream=StringIO()
    call_command('scan_compliance',apply=True,stdout=stream,**kwargs)
    return stream.getvalue()
def book(w,kind,amount=1,when=None):
    post = debit_wallet if kind in ('WITHDRAW','TRANSFER_OUT','COMMISSION') else credit_wallet
    tx=post(w.pk,Decimal(amount),kind)
    if when:
        Tx.objects.filter(pk=tx.pk).update(created_at=when)
    return tx

@override_settings(APP_ENV='development',RESIDENCE_TEST_KEY=Fernet.generate_key())
class Observe34(TestCase):
    def setUp(self):
        self.u=make_user()
        self.w=make_wallet(self.u)
        self.now=timezone.now()-timedelta(seconds=10)
    def seq(self,start=1,stop=6):
        for i in range(start,stop):
            book(self.w,'DEPOSIT',when=self.now-timedelta(minutes=10-i))
    def test_01_clock_boundary(self):
        for seconds in (3600,3601):
            w=make_wallet(make_user())
            book(w,'DEPOSIT',when=self.now-timedelta(seconds=seconds))
            book(w,'WITHDRAW',when=self.now)
            scan()
            self.assertEqual(A.objects.filter(user=w.user,rule='flow').count(),int(seconds==3600))
    def test_02_frequency_window(self):
        for seconds in (86400,86401):
            w=make_wallet(make_user())
            for t in (seconds,2000,1500,1000,0):
                book(w,'DEPOSIT',when=self.now-timedelta(seconds=t))
            scan()
            self.assertEqual(A.objects.filter(user=w.user,rule='repeated').count(),int(seconds==86400))
    def test_03_amount_is_not_a_signal(self):
        for value in (2,100000):
            w=make_wallet(make_user())
            book(w,'DEPOSIT',value)
        scan()
        self.assertEqual(A.objects.count(),0)
    def test_04_transfer_types(self):
        for _ in range(6):
            for kind in ('TRANSFER_IN','TRANSFER_OUT','FUNDED_PAYOUT','REBATE','CORRECTION','BONUS','COMMISSION'):
                book(self.w,kind)
        scan()
        self.assertEqual(A.objects.count(),0)
    def test_05_lifecycle(self):
        for status in ('completed','pending','rejected','failed'):
            w=make_wallet(make_user())
            book(w,'DEPOSIT',20)
            row=book(w,'WITHDRAW',10)
            W.objects.create(user=w.user,debit_tx=row,amount_usd=10,status=status,crypto_currency='btc',wallet_address='sintetica')
            if status in ('rejected','failed'):
                book(w,'CORRECTION',10)
            scan()
            self.assertEqual(list(A.objects.filter(user=w.user).values_list('rule','source')),[('flow','tx:'+str(row.pk))])
    def test_06_same_day_new_activity_after_admin_close(self):
        with timezone.override('UTC'):
            import datetime
            self.now=datetime.datetime(2026,12,20,12,tzinfo=datetime.timezone.utc)
            with patch('django.utils.timezone.now',return_value=self.now):
                self.seq()
                scan()
                a=A.objects.get(rule='repeated')
                url=reverse('admin:simulator_compliancealert_change',args=[a.pk])
                staff_login(self.client,make_user(is_staff=True))
                for rev,state,http in [(0,'closed',400),(0,'check',302),(0,'closed',409),(1,'closed',302)]:
                    self.assertEqual(self.client.post(url,dict(revision=rev,state=state,reason='Comprobación ficticia')).status_code,http)
                self.assertEqual(ComplianceEntry.objects.filter(alert=a).count(),2)
                self.seq(6,11)
                scan()
                a.refresh_from_db()
                self.assertEqual((A.objects.count(),a.state,a.revision,a.entries.count(),aml_center.totals()['open']),(1,'new',7,2,1))
                self.assertIsNone(a.reviewer)
                self.assertEqual(a.observations.count(),6)
                self.assertEqual(a.observations.filter(action='reopened').count(),1)
                scan()
                a.refresh_from_db()
                self.assertEqual(a.revision,7)
                self.assertEqual(self.client.post(url,dict(revision=2,state="check",reason="Actividad de prueba")).status_code,409)
    def test_07_replay_and_new_withdrawal(self):
        book(self.w,'DEPOSIT',5)
        for number in (1,2):
            book(self.w,'WITHDRAW')
            scan()
            scan()
            self.assertEqual(A.objects.filter(rule='flow').count(),number)
    def test_08_recovery_and_first_run(self):
        date=self.now-timedelta(days=3)
        book(self.w,'DEPOSIT',when=date)
        book(self.w,'WITHDRAW',when=date+timedelta(minutes=15))
        scan()
        self.assertFalse(A.objects.exists())
        ComplianceRun.objects.update(last_success=date-timedelta(days=1))
        scan()
        self.assertEqual(A.objects.get().rule,'flow')
    def test_09_unreadable_declaration_is_isolated(self):
        profile=KYCProfile.objects.create(user=make_user(),country='Colombia',status='approved',legal_name='Ejemplo de prueba')
        CountryRule.objects.create(code='CO',min_age=18,reference='ficticia')
        record=DueDiligence.objects.create(profile=profile,country='CO',data=b'no legible')
        self.seq()
        with self.captureOnCommitCallbacks(execute=True):
            scan()
        self.assertEqual(A.objects.get().rule,'repeated')
        self.assertEqual(monitor.health()['failures'],['Declaraciones'])
        self.assertFalse(monitor.health()['ok'])
        record.data=aml.encrypt(f'aml:{profile.pk}:{record.pk}',{'birth':'1980-01-01'})
        record.save(update_fields=['data'])
        with self.captureOnCommitCallbacks(execute=True):
            scan()
        self.assertTrue(monitor.health()['ok'])
        self.assertEqual(A.objects.get().rule,'repeated')
    def test_10_post_commit_failure_visibility(self):
        self.seq()
        with patch('simulator.antifraud.scan',side_effect=RuntimeError('ficticio')),patch('simulator.aml_screening.periodic') as screen,patch('simulator.residence_notices.dispatch_due'),self.assertLogs('simulator.management.commands.scan_compliance',level='ERROR') as logged:
            with self.captureOnCommitCallbacks(execute=True):
                result=scan()
            self.assertTrue(screen.called)
            self.assertTrue(any('Antifraude' in s for s in logged.output))
        self.assertEqual(A.objects.count(),1)
        self.assertIn('alertas nuevas 1',result)
        self.assertEqual(monitor.health()['failures'],['Antifraude'])
        self.assertIsNone(monitor.health()['good'])
        self.assertIsNotNone(aml_center.totals()['last'])
    @override_settings(LUMA_PAYMENTS_ENABLED=True,LUMA_UNIQUE_DEPOSITS_ENABLED=False,LUMA_USD_PER_USDT='1',LUMA_FEE_PERCENT='0',LUMA_PROJECT_SLUG='money',LUMA_API_BASE='https://luma.invalid',LUMA_API_KEY='offline-fixture')
    def test_11_luma_offline(self):
        import os
        with patch.dict(os.environ,{'LUMA_PILOT_MAX_USDT':'25'}):
            q=create_quote(self.u,'20')
            receipt=payload(self,q)
            self.assertEqual(settle_receipt(receipt),'credited')
            self.assertEqual(settle_receipt(receipt),'duplicate')
        self.assertEqual(Tx.objects.filter(wallet=self.w,tx_type='DEPOSIT').count(),1)
        book(self.w,'WITHDRAW',5)
        scan()
        self.assertEqual(A.objects.get().rule,'flow')
        self.w.refresh_from_db()
        self.assertEqual(self.w.available_balance,15)
    def test_12_policy_is_transient(self):
        self.seq(1,4)
        scan()
        self.assertFalse(A.objects.exists())
        scan(count=3)
        self.assertEqual(A.objects.get().rule,'repeated')
        w=make_wallet(make_user())
        for _ in range(3):book(w,'DEPOSIT')
        scan()
        self.assertFalse(A.objects.filter(user=w.user).exists())
    def test_13_antifraud_scope_separate(self):
        self.seq()
        scan()
        self.assertEqual(A.objects.get().rule,'repeated')
        self.assertEqual(list(antifraud.detect(*antifraud.source({self.u.pk},timezone.now()),timezone.now())),[])
    def test_14_baseline_preserves_existing_frequency(self):
        for risk in ('high','low'):
            w=make_wallet(make_user())
            profile=KYCProfile.objects.create(user=w.user,country='Colombia',status='approved',legal_name='Persona ficticia')
            DueDiligence.objects.create(profile=profile,country='CO',risk=risk,state='done',data=b'test')
            for i in range(4):book(w,'DEPOSIT')
            scan()
            self.assertFalse(A.objects.filter(user=w.user).exists())
            book(w,'DEPOSIT')
            scan()
            self.assertEqual(A.objects.get(user=w.user).rule,'repeated')

@skipUnlessDBFeature('has_select_for_update')
class Concurrent34(TransactionTestCase):
    def test_15_parallel_scans(self):
        w=make_wallet(make_user())
        for _ in range(5):book(w,'DEPOSIT')
        gate=Barrier(2)
        def worker(_):
            try:
                gate.wait(timeout=15)
                return int(scan().strip().split()[-1])
            finally:connections.close_all()
        with patch('simulator.management.commands.scan_compliance._after_compliance'),ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(worker,range(2))),[0,1])
        self.assertEqual((A.objects.count(),ComplianceRun.objects.count()),(1,1))

@override_settings(APP_ENV='development',RESIDENCE_TEST_KEY=Fernet.generate_key())
class TestLinks34(TestCase):
    def test_16_admin_filters(self):
        w=make_wallet(make_user())
        for _ in range(4):book(w,'DEPOSIT')
        book(w,'WITHDRAW')
        scan()
        staff_login(self.client,make_user(is_staff=True))
        path=reverse('admin:simulator_compliancealert_changelist')
        self.assertEqual(self.client.get(path).context['cl'].result_count,2)
        for rule in ('flow','repeated'):
            response=self.client.get(path,{'rule__exact':rule})
            self.assertEqual(response.status_code,200)
            rows=response.context['cl'].result_list
            self.assertEqual([r.rule for r in rows],[rule])


@override_settings(APP_ENV="development",RESIDENCE_TEST_KEY=Fernet.generate_key())
class MonitoringDesk(TestCase):
    def setUp(self):
        self.url=reverse('admin:simulator_transaction_monitor')
        self.admin=make_user(is_staff=True,is_superuser=True)
        self.other=make_user(is_staff=True,is_superuser=True)
        self.user=make_user()
        self.wallet=make_wallet(self.user)
        self.rules=dict(monitor.DEFAULTS,volume="1000",high_percent=50,multiplier=3)
        self.now=timezone.now()
        staff_login(self.client,self.admin)
    def proposal(self):
        response=self.client.post(self.url,dict(self.rules,base=0,action="simulate"))
        self.assertContains(response,'Simulación')
        self.assertFalse(MonitorPolicy.objects.exists())
        token=response.context["token"]
        self.assertEqual(self.client.post(self.url,dict(action="submit",base=0,token=token)).status_code,302)
        return MonitorPolicy.objects.get()
    def set_policy(self,days=10):
        return MonitorPolicy.objects.create(base=0,parameters=self.rules,proposed_by=self.admin.pk,
            approved_by=self.other.pk,effective=self.now-timedelta(days=days))
    def test_permissions(self):
        staff_login(self.client,make_user(is_staff=True))
        self.assertContains(self.client.get(self.url),"Cola de transacciones")
        self.assertEqual(self.client.post(self.url,dict(self.rules,base=0,action="simulate")).status_code,403)
        staff_login(self.client,self.admin,verified=False)
        self.assertNotEqual(self.client.get(self.url).status_code,200)
    def test_version_approval_and_restore(self):
        policy=self.proposal()
        approve=dict(action='approve',base=0,version=policy.pk)
        self.assertEqual(self.client.post(self.url,approve).status_code,403)
        self.assertIsNone(monitor.current())
        staff_login(self.client,self.other)
        self.assertEqual(self.client.post(self.url,approve).status_code,302)
        self.assertEqual(monitor.current().pk,policy.pk)
        self.assertEqual(self.client.post(self.url,approve).status_code,409)
        r=self.client.post(self.url,dict(action='restore',version=0,base=policy.pk))
        self.assertTrue(r.context['token'])
        self.assertEqual(self.client.post(self.url,dict(action='submit',token=r.context['token'],base=policy.pk)).status_code,302)
        staff_login(self.client,self.admin)
        new=MonitorPolicy.objects.latest("pk")
        self.assertEqual(self.client.post(self.url,dict(action='approve',base=policy.pk,version=new.pk)).status_code,302)
        self.assertEqual(monitor.current().parameters,monitor.DEFAULTS)
        self.assertEqual(monitor.current().restored_from,0)
    def test_bad_rules_token_and_foreign_preview(self):
        self.assertEqual(self.client.post(self.url,dict(base=0,token='invalid',action="submit")).status_code,400)
        r=self.client.post(self.url,dict(self.rules,base=0,action="simulate",minutes=0))
        self.assertTrue(r.context['form'].errors)
        r=self.client.post(self.url,dict(self.rules,base=0,action="simulate"))
        staff_login(self.client,self.other)
        self.assertEqual(self.client.post(self.url,dict(base=0,token=r.context['token'],action="submit")).status_code,403)
        self.assertFalse(MonitorPolicy.objects.exists())
    def test_amount_risk_and_split(self):
        self.set_policy()
        profile=KYCProfile.objects.create(user=self.user,country="Colombia",status="approved",legal_name="Cliente de prueba")
        DueDiligence.objects.create(profile=profile,country="CO",risk="high",state="done",data=b"fixture")
        for amount in (200,200,100):
            book(self.wallet,'DEPOSIT',amount)
        scan()
        self.assertCountEqual(A.objects.values_list('rule',flat=True),['volume','split'])
        self.assertEqual(monitor.health()['high'],2)
        self.assertEqual(MonitorEvidence.objects.get(alert__rule='split').amount,500)
        self.assertEqual(self.client.get(self.url+"?filter=high").context["cases"].paginator.count,2)
    def test_compare_history_and_no_internal_volume(self):
        self.set_policy()
        book(self.wallet,"DEPOSIT",700,self.now-timedelta(days=4))
        book(self.wallet,"TRANSFER_IN",50000)
        book(self.wallet,"DEPOSIT",1000)
        scan()
        self.assertCountEqual(A.objects.values_list('rule',flat=True),['volume','deviation'])
        ev=MonitorEvidence.objects.get(alert__rule='deviation')
        self.assertEqual(ev.amount,1000)
        self.assertEqual(Decimal(ev.parameters['previous']),700)
    def test_version_not_retroactive(self):
        book(self.wallet,"DEPOSIT",2000,self.now-timedelta(minutes=10))
        self.set_policy(days=0)
        scan()
        self.assertFalse(A.objects.exists())
        book(self.wallet,"DEPOSIT",5)
        scan()
        self.assertEqual(A.objects.get().rule,'volume')
    def test_legacy_and_new_posting(self):
        a=A.objects.create(user=self.user,rule="repeated",source="day:"+str(timezone.localdate()),state="closed")
        for i in range(5):book(self.wallet,'DEPOSIT',5,self.now-timedelta(minutes=2))
        scan()
        self.assertFalse(a.observations.exists())
        book(self.wallet,'DEPOSIT',1)
        scan()
        a.refresh_from_db()
        self.assertEqual(a.state,"new")
        self.assertEqual(a.observations.get().action,"reopened")
    def test_dry_run(self):
        self.set_policy()
        book(self.wallet,"DEPOSIT",2000)
        initial=list(Tx.objects.values())
        call_command("scan_compliance",stdout=StringIO())
        self.assertFalse(A.objects.exists())
        self.assertFalse(MonitorCycle.objects.exists())
        self.assertFalse(MonitorEvidence.objects.exists())
        self.assertEqual(initial,list(Tx.objects.values()))
    def test_stages_and_stale(self):
        with patch("simulator.aml_screening.periodic",return_value=1),patch("simulator.residence_notices.dispatch_due",return_value=2):
            with self.captureOnCommitCallbacks(execute=True):scan()
        self.assertEqual(monitor.health()['failures'],['Domicilio','Cotejo AML'])
        self.assertContains(self.client.get(self.url),"Ciclo parcial")
        MonitorCycle.objects.update(started=self.now-timedelta(hours=1))
        self.assertContains(self.client.get(self.url),"Monitor retrasado")
    def test_panels_and_history(self):
        from simulator.models import OwnerRoot
        OwnerRoot.objects.create(user=self.admin,established_by="internal-test")
        book(self.wallet,"DEPOSIT",500)
        row=book(self.wallet,"WITHDRAW",50)
        w=W.objects.create(user=self.user,amount_usd=50,crypto_currency="btc",debit_tx=row,wallet_address="valor-no-visible")
        with self.captureOnCommitCallbacks(execute=True):scan()
        for url in ("simulator:ops_panel","simulator:crm_metrics","admin:simulator_aml_center","admin:simulator_compliancealert_changelist"):
            self.assertContains(self.client.get(reverse(url)),self.url)
        path=reverse("admin:simulator_compliancealert_change",args=[A.objects.get().pk])
        for state,title in (("pending","Solicitado"),("processing","En proceso"),("completed","Pagado"),("failed","Fallido"),("rejected","Rechazado")):
            W.objects.filter(pk=w.pk).update(status=state)
            r=self.client.get(path)
            self.assertContains(r,title)
            self.assertNotContains(r,"valor-no-visible")
        credit_wallet(self.wallet.pk,Decimal('50'),"CORRECTION",note=f"Refund — retiro #{w.pk} rechazado por admin")
        self.assertContains(self.client.get(path),"Posible devolución")
        staff_login(self.client,make_user(is_staff=True))
        self.assertContains(self.client.get(path),"requiere permiso")
        self.assertNotContains(self.client.get(path),"Posible devolución")

    def test_sum_per_direction_and_window(self):
        self.set_policy()
        book(self.wallet,"DEPOSIT",270,self.now-timedelta(days=1,minutes=20))
        book(self.wallet,"DEPOSIT",400,self.now-timedelta(minutes=15))
        book(self.wallet,"DEPOSIT",350,self.now-timedelta(minutes=10))
        book(self.wallet,"WITHDRAW",350)
        scan()
        self.assertFalse(A.objects.filter(rule__in=["split","volume"]).exists())
        book(self.wallet,"DEPOSIT",250)
        scan()
        self.assertEqual(A.objects.filter(rule="split").count(),1)
        self.assertEqual(MonitorEvidence.objects.get(alert__rule="split").amount,1000)

    def test_old_window_expires(self):
        self.set_policy()
        for amount in (300,300,400):
            book(self.wallet,"DEPOSIT",amount,self.now-timedelta(hours=25))
        book(self.wallet,"DEPOSIT",500)
        scan()
        self.assertFalse(A.objects.exists())

    def test_legacy_declaration_failure_does_not_allow_invalid_parameters(self):
        from django.core.management.base import CommandError
        self.set_policy()
        with self.assertRaises(CommandError):scan(count=7)
        self.assertFalse(MonitorCycle.objects.exists())

    def test_recover_window_that_expired_before_scan(self):
        self.set_policy()
        book(self.wallet,"DEPOSIT",270,self.now-timedelta(days=1,minutes=5))
        book(self.wallet,"DEPOSIT",400,self.now-timedelta(minutes=15))
        book(self.wallet,"DEPOSIT",350,self.now-timedelta(minutes=10))
        scan()
        self.assertEqual(MonitorEvidence.objects.get(alert__rule="split").amount,1020)
        book(self.wallet,"DEPOSIT",250)
        scan()
        values = MonitorEvidence.objects.filter(alert__rule="split").order_by("pk").values_list("amount",flat=True)
        self.assertEqual(list(values),[1020,1000])
