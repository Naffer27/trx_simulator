from django.test import SimpleTestCase,override_settings
from django.core import mail
from django.template.loader import render_to_string
from types import SimpleNamespace
from simulator.email_design import notification_html
from simulator.tasks import send_email_async

@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',DEFAULT_FROM_EMAIL='support@example.invalid')
class EmailDesignTests(SimpleTestCase):
 def test_async_keeps_plain_text_recipient_and_builds_html(self):
  text='Hola cliente,\n\nMonto: $20.00 USD\nReferencia: 123\n\n— Money Broker'
  send_email_async.run('Retiro confirmado',text,['customer@example.invalid'])
  m=mail.outbox[0];self.assertEqual(m.body,text);self.assertEqual(m.to,['customer@example.invalid'])
  self.assertEqual(m.from_email,'Money Broker <support@example.invalid>')
  self.assertIn('MONEY BROKER',m.alternatives[0][0]);self.assertIn('$20.00',m.alternatives[0][0])
 def test_custom_html_not_overwritten(self):
  send_email_async.run('Aviso','Texto',['customer@example.invalid'],html_message='<p>Existing</p>')
  self.assertEqual(mail.outbox[0].alternatives[0][0],'<p>Existing</p>')
 def test_otp_unchanged_and_highlighted(self):
  h=notification_html('Código de verificación','Hola cliente,\n\n  Código: 012345\n\nVence en 10 minutos.')
  self.assertIn('012345',h);self.assertIn('letter-spacing:8px',h);self.assertIn('10 minutos',h)
 def test_untrusted_text_escaped(self):
  h=notification_html('<img src=x onerror=alert(1)>','<script>alert(1)</script>')
  self.assertNotIn('<script>',h);self.assertNotIn('<img',h)
 def test_button_keeps_verification_token(self):
  url='https://moneybrokersglobal.com/verify-email/abc:123_token/?x=1&y=2'
  h=notification_html('Verifica tu correo',url)
  self.assertIn('href="'+url.replace('&','&amp;')+'"',h);self.assertIn('Verificar mi correo →',h)
 def test_external_or_invalid_links_not_promoted(self):
  for url in ['https://evil.example/path','https://moneybrokersglobal.com:bad/path','https://moneybrokersglobal.com@evil.example/path']:
   self.assertNotIn('Ver mi cuenta →',notification_html('Aviso',url))
 def test_password_html_uses_original_token(self):
  from simulator.auth_password_views import AuditedPasswordResetForm
  from unittest.mock import patch
  user=SimpleNamespace(pk=5,get_username=lambda:'cliente')
  context={'user':user,'token':'original-token','uid':'NQ','protocol':'https','domain':'moneybrokersglobal.com'}
  with patch('simulator.auth_password_views._get_or_create_correlation'),patch('simulator.auth_password_views._audit.record_auth_event'):
   AuditedPasswordResetForm().send_mail('simulator/password_reset_subject.txt','simulator/password_reset_email.html',context,None,'customer@example.invalid')
  m=mail.outbox[0];self.assertIn('original-token',m.body);self.assertIn('original-token',m.alternatives[0][0]);self.assertIn('MONEY BROKER',m.alternatives[0][0])

 def test_old_signature_branded_without_changing_codes(self):
  send_email_async.run('Verifica tu email — TRX Simulator','Código: 123456\n\n— TRX Simulator',['customer@example.invalid'])
  self.assertEqual(mail.outbox[0].body,'Código: 123456\n\n— Money Broker')
  self.assertNotIn('TRX Simulator',mail.outbox[0].subject)
