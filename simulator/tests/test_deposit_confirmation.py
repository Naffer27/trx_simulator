from unittest.mock import patch, Mock
from django.test import override_settings
from django.core import mail
from simulator.tests.test_mixed_deposits import MixedDepositTests
from simulator.luma_payments import settle_receipt, activate_quote
from simulator.luma_confirmation_email import send_pending_confirmations, confirmation_content
from simulator.luma_models import LumaQuote
from simulator.models import Wallet

@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class ConfirmationTests(MixedDepositTests):
 def setUp(self):
  super().setUp(); self.a.email='owner@example.invalid';self.a.save()
 def credited(self):
  q=self.quote();p=self.payload(q);settle_receipt(p);q.refresh_from_db();return q,p
 def test_credit_then_email_once_even_duplicate_receipt(self):
  q,p=self.credited();self.assertEqual(q.confirmation_email_status,'PENDING')
  self.assertEqual(send_pending_confirmations(),{'sent':1,'review':0})
  settle_receipt(p);send_pending_confirmations()
  self.assertEqual(len(mail.outbox),1);self.assertEqual(mail.outbox[0].to,['owner@example.invalid'])
  self.assertIn('$25.00 USD',mail.outbox[0].body)
  self.assertEqual(mail.outbox[0].subject,'Money Broker | Depósito confirmado')
  self.assertIn('Money Broker',mail.outbox[0].from_email)
  self.assertEqual(Wallet.objects.get(user=self.a).available_balance,25)
 def test_rollback_does_not_queue_email(self):
  from django.db import transaction
  q=self.quote();p=self.payload(q)
  try:
   with transaction.atomic():
    settle_receipt(p);raise RuntimeError('rollback')
  except RuntimeError:pass
  self.assertEqual(send_pending_confirmations()['sent'],0)
  q.refresh_from_db();self.assertEqual(q.confirmation_email_status,'')
 def test_uncredited_and_historical_not_sent(self):
  self.quote();q,p=self.credited();q.confirmation_email_status='';q.save()
  self.assertEqual(send_pending_confirmations()['sent'],0)
 def test_smtp_ambiguity_requires_review_not_duplicate_retry(self):
  q,p=self.credited()
  with patch('simulator.luma_confirmation_email.EmailMultiAlternatives.send',side_effect=TimeoutError):
   self.assertEqual(send_pending_confirmations()['review'],1)
  self.assertEqual(send_pending_confirmations()['sent'],0)
  q.refresh_from_db();self.assertEqual(q.confirmation_email_status,'REVIEW')
  self.assertEqual(q.status,'CREDITED')
 def test_existing_claim_cannot_send_again(self):
  q,p=self.credited();q.confirmation_email_status='SENDING';q.save()
  self.assertEqual(send_pending_confirmations()['sent'],0)
 def test_no_email_does_not_block_credit(self):
  self.a.email='';self.a.save();q,p=self.credited()
  self.assertEqual(q.confirmation_email_status,'NO_ADDRESS')
  self.assertEqual(send_pending_confirmations()['sent'],0)
 def test_profile_snapshot_stable_and_legacy_payload_unchanged(self):
  q=self.quote();self.a.email='changed@example.invalid';self.a.save()
  response=Mock(status_code=503);response.json.return_value={}
  from simulator.luma_payments import LumaError
  with patch('simulator.luma_payments.requests.post',return_value=response) as post:
   with self.assertRaises(LumaError):activate_quote(q.pk,self.a)
   self.assertEqual(post.call_args.kwargs['json']['customer_email'],'owner@example.invalid')
   self.assertEqual(post.call_args.kwargs['json']['customer_name'],'first')
   q.customer_profile={};q.save()
   with self.assertRaises(LumaError):activate_quote(q.pk,self.a)
   self.assertNotIn('customer_name',post.call_args.kwargs['json'])
 def test_name_escaped_in_html(self):
  q,p=self.credited();q.user.username='<script>alert(1)</script>';q.user.save()
  html=confirmation_content(q)[2];self.assertNotIn('<script>',html)
