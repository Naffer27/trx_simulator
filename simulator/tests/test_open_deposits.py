import os
from types import SimpleNamespace
from unittest.mock import patch
from django.test import SimpleTestCase,RequestFactory
from simulator.luma_pilot import allowed,deposit_allowed,amount_allowed
from simulator.luma_views import checkout
from simulator.views import deposit_view
class OpenDepositsTests(SimpleTestCase):
 def user(self,pk=999,active=True,authenticated=True):return SimpleNamespace(pk=pk,is_active=active,is_authenticated=authenticated)
 def test_new_customer_can_deposit_but_not_withdraw(self):
  with patch.dict(os.environ,{'LUMA_PILOT_USER_IDS':'1,3','LUMA_PILOT_MAX_USDT':'25'}):
   self.assertTrue(deposit_allowed(self.user()));self.assertFalse(allowed(self.user()))
   self.assertTrue(allowed(self.user(1)));self.assertTrue(allowed(self.user(3)))
   self.assertTrue(amount_allowed(25));self.assertFalse(amount_allowed('25.01'))
 def test_inactive_and_anonymous_denied(self):
  self.assertFalse(deposit_allowed(self.user(active=False)));self.assertFalse(deposit_allowed(self.user(authenticated=False)))
 def test_deposit_entry_routes_new_customer_to_luma(self):
  r=RequestFactory().get('/deposit/');r.user=self.user()
  with patch('simulator.luma_payments.enabled',return_value=True):
   response=deposit_view(r)
  self.assertEqual(response.status_code,302);self.assertEqual(response.url,'/payments/luma/')
 def test_email_and_terms_still_required(self):
  for email,terms in [(False,True),(True,False)]:
   r=RequestFactory().get('/payments/luma/');r.user=self.user()
   with patch('simulator.luma_views.enabled',return_value=True),patch('simulator.views._is_email_verified',return_value=email),patch('simulator.views._has_accepted_terms',return_value=terms):
    self.assertEqual(checkout(r).status_code,403)
