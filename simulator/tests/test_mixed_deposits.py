import os
from decimal import Decimal
from unittest.mock import patch,Mock
from django.test import TestCase,override_settings
from django.contrib.auth import get_user_model
from simulator.luma_models import LumaQuote
from simulator.luma_payments import create_quote,activate_quote,settle_receipt,LumaError
from simulator.models import WalletTransaction,Wallet

@override_settings(LUMA_PAYMENTS_ENABLED=True,LUMA_UNIQUE_DEPOSITS_ENABLED=True,LUMA_USD_PER_USDT='1',LUMA_FEE_PERCENT='0',LUMA_PROJECT_SLUG='money',LUMA_API_BASE='https://luma.example',LUMA_API_KEY='offline-fixture')
class MixedDepositTests(TestCase):
 def setUp(self):
  self.env=patch.dict(os.environ,{'LUMA_PILOT_MAX_USDT':'25'});self.env.start();self.addCleanup(self.env.stop)
  self.a=get_user_model().objects.create_user('first')
  self.b=get_user_model().objects.create_user('second')
 def quote(self,user=None):return create_quote(user or self.a,'25')
 def test_two_clients_and_collision(self):
  with patch('simulator.luma_payments.secrets.randbelow',side_effect=[122,122,123]):
   a=self.quote();b=self.quote(self.b)
  self.assertEqual(a.gross_usdt,Decimal('25.000123'));self.assertEqual(b.gross_usdt,Decimal('25.000124'))
  self.assertEqual(a.credit_usd,Decimal('25'));self.assertEqual(a.fee_usdt,0)
  self.assertFalse(WalletTransaction.objects.exists())
 def test_quote_not_reused_after_cancel(self):
  with patch('simulator.luma_payments.secrets.randbelow',return_value=122):a=self.quote()
  a.status='CANCELLED';a.save()
  with patch('simulator.luma_payments.secrets.randbelow',return_value=122):
   with self.assertRaises(LumaError):self.quote(self.b)
 def test_manual_mode_remains_available(self):
  with override_settings(LUMA_UNIQUE_DEPOSITS_ENABLED=False):q=self.quote()
  self.assertEqual(q.gross_usdt,25);self.assertIsNone(q.unique_amount)
 def test_maximum_applies_to_requested_amount(self):
  with self.assertRaises(LumaError):create_quote(self.a,'25.01')
  q=self.quote()
  response=Mock(status_code=201);response.json.return_value=dict(id='offline-token',pay_url='https://luma.example/pay/offline',currency='USDT',network='USDT_TRC20',amount=str(q.gross_usdt),customer={'id':q.customer_ref},metadata={'money_quote':str(q.pk)},fee_quote={'fee':'0','net':str(q.net_usdt)})
  with patch('simulator.luma_payments.requests.post',return_value=response) as post:
   activate_quote(q.pk,self.a)
  self.assertEqual(post.call_args.kwargs['json']['metadata']['deposit_matching'],'unique-amount-v1')
 def payload(self,q):
  q.status='WAITING';q.intent_token='offline-token';q.save()
  return {'event':'payment_intent.verified','event_id':'incoming:offline','data':{'status':'VERIFIED','token':q.intent_token,'project_slug':q.project_slug,'customer_id':q.customer_ref,'network':'USDT_TRC20','currency':'USDT','amount':str(q.gross_usdt),'deposit_receipt':{'event_id':'incoming:offline','gross_amount':str(q.gross_usdt),'fee_amount':'0','net_amount':str(q.net_usdt),'currency':'USDT','tx_hash':'ab'*32}}}
 def test_exact_receipt_credits_once(self):
  q=self.quote();p=self.payload(q)
  self.assertEqual(settle_receipt(p),'credited');self.assertEqual(settle_receipt(p),'duplicate')
  self.assertEqual(Wallet.objects.get(user=self.a).available_balance,25)
  self.assertEqual(WalletTransaction.objects.count(),1)
 def test_wrong_customer_or_amount_never_credited(self):
  q=self.quote();p=self.payload(q);p['data']['customer_id']='money-user:999'
  with self.assertRaises(LumaError):settle_receipt(p)
  p['data']['customer_id']=q.customer_ref;p['data']['deposit_receipt']['gross_amount']='25'
  with self.assertRaises(LumaError):settle_receipt(p)
  self.assertFalse(WalletTransaction.objects.exists())
 def test_six_decimals_visible_before_payment(self):
  from django.template.loader import render_to_string
  q=self.quote()
  for template in ['simulator/luma_checkout.html','simulator/luma_status.html']:
   html=render_to_string(template,{'quote':q,'payment':{}})
   self.assertIn(format(q.gross_usdt,'.6f'),html)
