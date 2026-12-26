from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch,Mock
from django.db import connections,connection
from django.test import TransactionTestCase,override_settings
from django.test import RequestFactory, skipUnlessDBFeature
from simulator.tests.test_mixed_deposits import MixedDepositTests as F
payload=F.payload
del F
from simulator.tests.factories import make_user
from simulator.luma_payments import create_quote,activate_quote,settle_receipt,LumaError
from simulator.luma_models import LumaQuote
from simulator.luma_views import checkout
from simulator.models import WalletTransaction,Wallet
import os
@override_settings(LUMA_PAYMENTS_ENABLED=True,LUMA_UNIQUE_DEPOSITS_ENABLED=False,LUMA_USD_PER_USDT='1',LUMA_FEE_PERCENT='0',LUMA_PROJECT_SLUG='money',LUMA_API_BASE='https://luma.example',LUMA_API_KEY='offline-fixture')
class Control(TransactionTestCase):
 def setUp(self):

  self.u=make_user()
  e=patch.dict(os.environ,{'LUMA_PILOT_MAX_USDT':'25'});e.start();self.addCleanup(e.stop)
 @skipUnlessDBFeature('has_select_for_update')
 def test_simultaneos(self):
  q=create_quote(self.u,'20')
  receipt=payload(self,q)
  b=Barrier(2)
  def abonar(_):
   try:
    b.wait(timeout=10);return settle_receipt(receipt)
   finally: connections.close_all()
  with ThreadPoolExecutor(2) as pool: outcomes=sorted(pool.map(abonar,[0,1]))
  self.assertEqual(outcomes,['credited','duplicate'])
  self.assertEqual(WalletTransaction.objects.count(),1)
  self.assertEqual(Wallet.objects.get(user=self.u).available_balance,20)
 def test_dos_envios_formulario(self):
  from django.core.signing import TimestampSigner
  import uuid
  token=TimestampSigner(salt=f'luma.deposit-form.{self.u.pk}').sign(str(uuid.uuid4()))
  def entrar():
   r=RequestFactory().post('/payments/luma/',{'network':'USDT_TRC20','gross_usdt':'20','deposit_form':token})
   r.user=self.u
   return checkout(r)
  with patch('simulator.views._is_email_verified',return_value=True),patch('simulator.views._has_accepted_terms',return_value=True):
   a,b=entrar(),entrar()
   self.assertEqual([a.status_code,b.status_code],[302,302])
  self.assertEqual(a.url,b.url)
  self.assertEqual(LumaQuote.objects.count(),1)
  self.assertEqual(WalletTransaction.objects.count(),0)
 def test_respuesta_tardia(self):
  q=create_quote(self.u,'20')
  def tardia(*args,**kwargs):
   vigente=LumaQuote.objects.get(pk=q.pk)
   self.assertEqual(vigente.status,'REQUESTING')
   adecuada=Mock(status_code=201)
   adecuada.json.return_value=dict(id='offline-token',pay_url='https://luma.example/pay/offline',currency='USDT',network='USDT_TRC20',amount=str(q.gross_usdt),customer={'id':q.customer_ref},metadata={'money_quote':str(q.pk)},fee_quote={'fee':'0','net':str(q.net_usdt)})
   with patch('simulator.luma_payments.requests.post',return_value=adecuada):
    act=activate_quote(q.pk,self.u)
   self.assertEqual(act.status,'WAITING')
   receipt=payload(self,act)
   self.assertEqual(settle_receipt(receipt),'credited')
   act.refresh_from_db()
   self.assertEqual(act.status,'CREDITED')
   response=Mock(status_code=200);response.json.return_value={}
   return response
  with patch('simulator.luma_payments.requests.post',side_effect=tardia):
   with self.assertRaises(LumaError):activate_quote(q.pk,self.u)
  q.refresh_from_db()
  self.assertEqual(WalletTransaction.objects.count(),1)
  self.assertEqual(q.status,'CREDITED','No debe perder el estado acreditado')

 def test_separate(self):
  from simulator.luma_controls import LumaPolicy,permits
  from decimal import Decimal
  with patch.dict(os.environ,{'LUMA_DEPOSIT_MAX_USDT':'50','LUMA_WITHDRAWAL_MAX_USDT':'25'}):
   pol=LumaPolicy(deposit=Decimal('35'),withdraw=Decimal('22.50'),reason='test')
   pol.full_clean();pol.save()
   for k,t,ok in [('withdraw','20',True),('withdraw','19.99',False),('withdraw','22.50',True),
                  ('withdraw','22.51',False),('deposit','35.01',False),('deposit','35',True),
                  ('deposit','NaN',False),('deposit','1.234',False)]:
    self.assertIs(permits(t,k),ok)
   with patch.dict(os.environ,{'LUMA_DEPOSIT_MAX_USDT':'15'}):
    self.assertFalse(permits('20','deposit'))
 def test_nonpilot(self):
  from simulator.luma_controls import verify_coverage
  with patch.dict(os.environ,{'LUMA_PILOT_USER_IDS':''}),patch('requests.post') as network:
   self.assertTrue(verify_coverage(self.u,20,1))
   network.assert_not_called()
 def test_no_coverage(self):
  from simulator.luma_controls import verify_coverage,LumaCase
  from decimal import Decimal
  with patch.dict(os.environ,{'LUMA_PILOT_USER_IDS':str(self.u.pk)}),patch('requests.post') as network:
   network.return_value.status_code=200
   network.return_value.json.return_value={'covered':True,'customer_id':'another'}
   self.assertTrue(verify_coverage(self.u,Decimal('20'),2))
   self.assertEqual(LumaCase.objects.count(),1)
 def test_recovery_off(self):
  from simulator.luma_recovery import recover_deposits
  with patch('requests.get') as network:
   self.assertFalse(recover_deposits()['enabled'])
   network.assert_not_called()
 @override_settings(LUMA_UNIQUE_DEPOSITS_ENABLED=True)
 def test_unique(self):
  from uuid import uuid4
  key=uuid4()
  a=create_quote(self.u,'20',request_id=key)
  b=create_quote(self.u,'20',request_id=key)
  self.assertEqual(a.pk,b.pk)
  self.assertEqual(a.unique_amount,b.unique_amount)
  with self.assertRaises(LumaError):create_quote(self.u,'21',request_id=key)
  with self.assertRaises(LumaError):create_quote(make_user(),'20',request_id=key)
 def test_404_no_refund(self):
  from types import SimpleNamespace as NS
  from simulator.luma_withdrawals import LumaManualAdapter,PayoutLookupOutcome
  from decimal import Decimal as D
  w=NS(pk=1,user_id=1,amount_usd=D('20'),net_amount=D('19.70'))
  a=NS(withdrawal_request=w,destination_address='test')
  with patch('requests.get') as get:
   get.return_value.status_code=404
   self.assertEqual(LumaManualAdapter().lookup_payout(a).outcome,PayoutLookupOutcome.NOT_FOUND)
   get.return_value.status_code=200
   get.return_value.json.return_value=dict(status='NOT_RESERVED',safe_refund=True)
   self.assertEqual(LumaManualAdapter().lookup_payout(a).outcome,PayoutLookupOutcome.AMBIGUOUS)
 def test_no_expansion(self):
  from simulator.luma_controls import LumaPolicy
  from django.core.exceptions import ValidationError
  from decimal import Decimal as D
  with self.assertRaises(ValidationError):
   LumaPolicy(deposit=D('35'),withdraw=D('23'),reason='demo').full_clean()
