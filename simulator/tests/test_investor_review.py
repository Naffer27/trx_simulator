"""Security and privacy boundaries of the independent investor portal."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pyotp
from asgiref.sync import async_to_sync
from channels.auth import AuthMiddlewareStack
from channels.testing import WebsocketCommunicator
from cryptography.fernet import Fernet
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from simulator.investor_review import review_metrics, TOTAL_KEYS
from simulator.investor_review_admin import ReviewAccessForm
from simulator.investor_review_views import PENDING, VERIFIED, _stamp, NOTICE_VERSION
from simulator.models import (InvestorReviewAccess, InvestorReviewEvent, OwnerRoot, TOTPDevice, Wallet,
    WalletTransaction, TradingAccount, Trade, Position, BrokerLedger, Referral)
from simulator.tests.factories import make_user, make_account
from simulator.tests.test_crm_metrics import luma
from simulator.two_factor import _encrypt_secret, _decrypt_secret

LOGIN = reverse('simulator:investor_review_login')
VERIFY = reverse('simulator:investor_review_verify')
PAGE = reverse('simulator:investor_review')
PREVIEW = reverse('simulator:investor_review_preview')
PASSWORD = 'Private-review-only-9927!'
KEY = Fernet.generate_key().decode()


@override_settings(INTERACTIVE_SESSION_ENABLED=False, TOTP_ENCRYPTION_KEY=KEY,
                   SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=['testserver'])
class InvestorReviewTests(TestCase):
    def setUp(self):
        self.owner = make_user(username='owner-private-marker', is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner)
        self.access = InvestorReviewAccess.objects.create(label='INVESTOR-PRIVATE-LABEL',
            created_by=self.owner, password_hash=make_password(PASSWORD))

    def login(self, password=PASSWORD):
        return self.client.post(LOGIN, {'access_id': str(self.access.pk), 'password': password})

    def verify(self, accept=True):
        self.login()
        self.client.get(VERIFY)
        self.access.refresh_from_db()
        code = pyotp.TOTP(_decrypt_secret(self.access.totp_secret)).now()
        response = self.client.post(VERIFY, {'code': code})
        if accept and response.status_code == 302:
            return self.client.post(reverse('simulator:investor_review_notice'), {'accept':'yes'})
        return response

    def test_default_duration_seven_days_and_maximum_thirty(self):
        self.assertAlmostEqual((self.access.expires_at-timezone.now()).total_seconds(), 7*86400, delta=3)
        self.access.expires_at = timezone.now()+timedelta(days=31)
        with self.assertRaises(ValidationError): self.access.full_clean()

    def test_anonymous_cannot_read_figures(self):
        with patch('simulator.investor_review_views.review_metrics') as report:
            self.assertRedirects(self.client.get(PAGE), LOGIN, fetch_redirect_response=False)
            report.assert_not_called()

    def test_password_alone_does_not_grant_access(self):
        self.assertRedirects(self.login(), VERIFY, fetch_redirect_response=False)
        self.assertNotIn(VERIFIED, self.client.session)
        self.assertRedirects(self.client.get(PAGE), LOGIN, fetch_redirect_response=False)

    def test_full_login_has_no_django_identity_or_financial_accounts(self):
        before = (get_user_model().objects.count(), Wallet.objects.count(), TradingAccount.objects.count())
        self.assertRedirects(self.verify(), PAGE, fetch_redirect_response=False)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertNotIn('_auth_user_backend', self.client.session)
        self.assertNotIn(PENDING, self.client.session)
        self.assertEqual(before, (get_user_model().objects.count(), Wallet.objects.count(), TradingAccount.objects.count()))

    def test_secret_is_encrypted_and_hidden_after_enrollment(self):
        self.verify()
        self.access.refresh_from_db()
        self.assertTrue(self.access.totp_secret.startswith('fernet:'))
        self.login()
        response = self.client.get(VERIFY)
        self.assertNotContains(response, 'data:image')
        self.assertNotContains(response, _decrypt_secret(self.access.totp_secret))

    def test_missing_encryption_key_fails_closed(self):
        self.login()
        with override_settings(TOTP_ENCRYPTION_KEY=''):
            self.assertEqual(self.client.get(VERIFY).status_code, 503)
        self.access.refresh_from_db()
        self.assertEqual(self.access.totp_secret, '')

    def test_invalid_encryption_key_fails_closed(self):
        self.login()
        with override_settings(TOTP_ENCRYPTION_KEY='invalid'):
            self.assertEqual(self.client.get(VERIFY).status_code, 503)
        self.access.refresh_from_db()
        self.assertEqual(self.access.totp_secret, '')

    def test_wrong_password_locks_access_after_five_attempts(self):
        for _ in range(5): self.login('wrong')
        self.access.refresh_from_db()
        self.assertFalse(self.access.available())
        self.assertEqual(self.login().status_code, 200)
        self.assertNotIn(PENDING, self.client.session)

    def test_invalid_and_unknown_ids_return_generic_error(self):
        for value in ['not-a-uuid', '00000000-0000-0000-0000-000000000001']:
            response = self.client.post(LOGIN, {'access_id': value, 'password': PASSWORD})
            self.assertContains(response, 'Acceso no disponible')

    def test_wrong_otp_locks_and_password_does_not_reset_attempts(self):
        self.login()
        self.client.get(VERIFY)
        for _ in range(5):
            self.client.post(VERIFY, {'code': 'invalid'})
            self.login()
        self.access.refresh_from_db()
        self.assertFalse(self.access.available())
        self.assertNotIn(VERIFIED, self.client.session)

    def test_totp_cannot_be_replayed(self):
        self.verify()
        self.access.refresh_from_db()
        code = pyotp.TOTP(_decrypt_secret(self.access.totp_secret)).at(self.access.last_totp_step*30)
        self.login()
        self.assertContains(self.client.post(VERIFY, {'code': code}), 'ya utilizado')
        self.assertNotIn(VERIFIED, self.client.session)

    def test_pending_auth_expires(self):
        self.login()
        session = self.client.session
        payload = session[PENDING]
        payload['until'] = timezone.now().timestamp()-1
        session[PENDING] = payload
        session.save()
        self.assertRedirects(self.client.get(VERIFY), LOGIN, fetch_redirect_response=False)

    def test_expiry_blocks_an_existing_verified_session(self):
        self.verify()
        InvestorReviewAccess.objects.filter(pk=self.access.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
        with patch('simulator.investor_review_views.review_metrics') as report:
            self.assertRedirects(self.client.get(PAGE), LOGIN, fetch_redirect_response=False)
            report.assert_not_called()

    def test_revocation_blocks_existing_session_immediately(self):
        self.verify()
        InvestorReviewAccess.objects.filter(pk=self.access.pk).update(revoked_at=timezone.now())
        self.assertRedirects(self.client.get(PAGE), LOGIN, fetch_redirect_response=False)

    def test_password_rotation_invalidates_existing_session(self):
        self.verify()
        InvestorReviewAccess.objects.filter(pk=self.access.pk).update(password_hash=make_password('rotated-long-password'))
        self.assertRedirects(self.client.get(PAGE), LOGIN, fetch_redirect_response=False)

    def test_session_tampering_does_not_authenticate(self):
        self.verify()
        session = self.client.session
        session[VERIFIED] = {'id': str(self.access.pk), 'stamp': 'wrong'}
        session.save()
        self.assertRedirects(self.client.get(PAGE), LOGIN, fetch_redirect_response=False)

    def test_logout_removes_access_and_requires_post(self):
        self.verify()
        logout = reverse('simulator:investor_review_logout')
        self.assertEqual(self.client.get(logout).status_code, 405)
        self.client.post(logout)
        self.assertNotIn(VERIFIED, self.client.session)

    def test_csrf_required_for_authentication(self):
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.post(LOGIN, {'access_id': str(self.access.pk), 'password': PASSWORD}).status_code, 403)

    def test_https_auth_flow_preserves_csrf_provenance(self):
        # Exercise real CSRF middleware, token rotation and the privacy header
        # across all three POST forms; no production data or credentials.
        client = Client(enforce_csrf_checks=True)
        notice = reverse('simulator:investor_review_notice')
        for url, form in [(LOGIN, {'access_id': str(self.access.pk), 'password': PASSWORD}),
                          (VERIFY, None), (notice, {'accept': 'yes'})]:
            with self.subTest(url=url):
                page = client.get(url, secure=True)
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page['Referrer-Policy'], 'same-origin')
                if form is None:
                    self.access.refresh_from_db()
                    form = {'code': pyotp.TOTP(_decrypt_secret(self.access.totp_secret)).now()}
                form['csrfmiddlewaretoken'] = client.cookies['csrftoken'].value
                response = client.post(url, form, secure=True,
                                       HTTP_REFERER='https://testserver' + url)
                self.assertEqual(response.status_code, 302)
        self.assertIn(VERIFIED, client.session)
        self.assertNotIn('_auth_user_id', client.session)

    def test_https_csrf_keeps_rejecting_unsafe_origins_and_tokens(self):
        for headers, token in [({'HTTP_ORIGIN': 'null'}, True),
                               ({'HTTP_ORIGIN': 'https://untrusted.invalid'}, True),
                               ({'HTTP_REFERER': 'https://untrusted.invalid/'}, True),
                               ({}, True),
                               ({'HTTP_ORIGIN': 'https://testserver'}, False)]:
            with self.subTest(headers=headers, token=token):
                client = Client(enforce_csrf_checks=True)
                client.get(LOGIN, secure=True)
                form = {'access_id': str(self.access.pk), 'password': PASSWORD}
                if token:
                    form['csrfmiddlewaretoken'] = client.cookies['csrftoken'].value
                self.assertEqual(client.post(LOGIN, form, secure=True, **headers).status_code, 403)
                self.assertNotIn(PENDING, client.session)
        self.access.refresh_from_db()
        self.assertEqual(self.access.failed_attempts, 0)

    def test_https_login_accepts_same_origin_with_valid_token(self):
        client = Client(enforce_csrf_checks=True)
        client.get(LOGIN, secure=True)
        response = client.post(LOGIN, {'access_id': str(self.access.pk), 'password': PASSWORD,
            'csrfmiddlewaretoken': client.cookies['csrftoken'].value}, secure=True,
            HTTP_ORIGIN='https://testserver')
        self.assertRedirects(response, VERIFY, fetch_redirect_response=False)

    def test_report_only_reads_financial_records_and_audits_visit(self):
        user = make_user(username='CLIENT-SECRET', email='private@example.invalid', first_name='PRIVATE-NAME')
        account = make_account(user=user)
        luma(user)
        Referral.objects.create(user=user, code='SECRET-IB-CODE')
        models = [Wallet, WalletTransaction, TradingAccount, Trade, Position, BrokerLedger]
        before = [list(model.objects.order_by('pk').values()) for model in models]
        self.verify()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(PAGE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(before, [list(model.objects.order_by('pk').values()) for model in models])
        writes=[q['sql'] for q in queries if not q['sql'].lstrip().upper().startswith('SELECT')]
        self.assertEqual(len(writes),1)
        self.assertTrue(writes[0].startswith('INSERT INTO "simulator_investorreviewevent"'))
        self.assertEqual(InvestorReviewEvent.objects.filter(access=self.access,event='VIEW').count(),1)
        for secret in ['CLIENT-SECRET', 'private@example.invalid', 'PRIVATE-NAME', 'SECRET-IB-CODE', self.owner.username, self.access.label]:
            self.assertNotContains(response, secret)
        for fragment in ['/secure-admin', '/staff/', 'Exportar', 'Cuenta #', 'ib_options', 'source_options']:
            self.assertNotContains(response, fragment)

    def test_only_whitelisted_aggregate_data_is_returned(self):
        make_user(username='PRIVATE-USER')
        with CaptureQueriesContext(connection) as queries:
            data = review_metrics()
        self.assertTrue(all(q['sql'].lstrip().upper().startswith('SELECT') for q in queries))
        self.assertEqual(set(data), {'as_of','totals','funnel','alerts','commission','spread','counterparty','lots'})
        self.assertEqual(set(data['totals']), set(TOTAL_KEYS))
        self.assertNotIn('PRIVATE-USER', repr(data))

    def test_filters_exports_and_user_selectors_are_rejected(self):
        self.verify()
        for query in ['format=csv','ib=1','user_id=1','period=month','source=ib','account_scope=demo']:
            with self.subTest(query=query):
                self.assertEqual(self.client.get(PAGE+'?'+query).status_code,400)

    def test_report_rejects_all_mutating_methods(self):
        self.verify()
        for method in ['post','put','patch','delete']:
            self.assertEqual(getattr(self.client, method)(PAGE).status_code, 405)

    def test_private_security_headers(self):
        self.verify()
        response=self.client.get(PAGE)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response['X-Frame-Options'],'DENY')
        self.assertEqual(response['Referrer-Policy'],'same-origin')
        self.assertIn('noindex', response['X-Robots-Tag'])
        self.assertIn("frame-ancestors 'none'", response['Content-Security-Policy'])

    def test_reviewer_does_not_gain_admin_or_operational_access(self):
        self.verify()
        names = ['crm_metrics', 'home', 'deposit', 'withdraw', 'ops_panel']
        for name in names:
            with self.subTest(name=name):
                response=self.client.get(reverse('simulator:'+name))
                self.assertIn(response.status_code, [302,403])
        self.assertEqual(self.client.get(reverse('admin:index')).status_code,302)
        self.assertIn(self.client.post(reverse('simulator:api_orden'), {'lots':'1'}).status_code,[302,401,403])

    def test_owner_session_is_not_replaced_by_reviewer_login(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.login().status_code,403)
        self.assertEqual(str(self.client.session['_auth_user_id']),str(self.owner.pk))

    def test_preview_requires_owner_and_2fa(self):
        self.assertEqual(self.client.get(PREVIEW).status_code,302)
        self.client.force_login(make_user(is_staff=True,is_superuser=True))
        self.assertEqual(self.client.get(PREVIEW).status_code,403)
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.get(PREVIEW), reverse('simulator:totp_setup'), fetch_redirect_response=False)
        TOTPDevice.objects.create(user=self.owner,secret=_encrypt_secret(pyotp.random_base32()),confirmed=True)
        self.assertRedirects(self.client.get(PREVIEW), reverse('simulator:totp_verify'), fetch_redirect_response=False)
        session=self.client.session
        session['2fa_verified']=True
        session.save()
        self.assertContains(self.client.get(PREVIEW),'VISTA PREVIA PARA EL DUEÑO')

    def test_admin_grants_are_owner_only_even_for_other_superusers(self):
        self.client.force_login(make_user(is_staff=True,is_superuser=True))
        url=reverse('admin:simulator_investorreviewaccess_changelist')
        self.assertEqual(self.client.get(url).status_code,403)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(url).status_code,302)

    def test_provisioning_form_rejects_short_or_missing_password(self):
        for password in ['', 'short']:
            form=ReviewAccessForm(data={'label':'review','expires_at':timezone.now()+timedelta(days=7),'new_password':password})
            self.assertFalse(form.is_valid())
            self.assertIn('new_password',form.errors)

    def test_no_deletion_of_access_audit_record(self):
        model_admin=admin.site._registry[InvestorReviewAccess]
        self.assertFalse(model_admin.has_delete_permission(None))

    def test_entry_is_minimal_without_exposing_figures_or_accepting(self):
        with patch('simulator.investor_review_views.review_metrics') as report:
            response = self.client.get(LOGIN)
            report.assert_not_called()
        self.assertContains(response, 'Acceso confidencial')
        self.assertNotContains(response, 'Un espacio de confianza')
        self.assertNotContains(response, 'sin autorización previa')
        self.assertNotContains(response, 'Utiliza las credenciales')
        self.assertNotContains(response, 'Depósitos acreditados')
        self.assertNotContains(response, 'name="accept"')
        self.assertFalse(InvestorReviewEvent.objects.filter(event='ACCEPT').exists())
        self.access.refresh_from_db()
        self.assertIsNone(self.access.confidentiality_accepted_at)

    def test_confidentiality_is_required_before_any_report_query(self):
        notice=reverse('simulator:investor_review_notice')
        self.assertRedirects(self.verify(accept=False),notice,fetch_redirect_response=False)
        with patch('simulator.investor_review_views.review_metrics') as report:
            self.assertRedirects(self.client.get(PAGE),notice,fetch_redirect_response=False)
            report.assert_not_called()
        self.assertContains(self.client.get(notice),'Acceso confidencial')
        self.assertContains(self.client.get(notice),'Acepto y entrar')
        self.assertNotContains(self.client.get(notice),'sin autorización previa')
        self.assertContains(self.client.post(notice,{}),'Debes aceptar')
        self.access.refresh_from_db()
        self.assertIsNone(self.access.confidentiality_accepted_at)

    def test_acceptance_is_timestamped_versioned_and_idempotent(self):
        self.verify()
        self.client.post(reverse('simulator:investor_review_notice'),{'accept':'yes'})
        self.access.refresh_from_db()
        self.assertIsNotNone(self.access.confidentiality_accepted_at)
        self.assertEqual(self.access.confidentiality_version,NOTICE_VERSION)
        self.assertEqual(InvestorReviewEvent.objects.filter(access=self.access,event='ACCEPT').count(),1)

    def test_revoked_access_cannot_accept_notice(self):
        self.verify(accept=False)
        InvestorReviewAccess.objects.filter(pk=self.access.pk).update(revoked_at=timezone.now())
        self.assertRedirects(self.client.post(reverse('simulator:investor_review_notice'),{'accept':'yes'}),LOGIN,fetch_redirect_response=False)
        self.assertFalse(InvestorReviewEvent.objects.filter(event='ACCEPT').exists())

    def test_review_audit_is_owner_only_and_immutable(self):
        model_admin=admin.site._registry[InvestorReviewEvent]
        self.assertFalse(model_admin.has_add_permission(None))
        self.assertFalse(model_admin.has_change_permission(None))
        self.assertFalse(model_admin.has_delete_permission(None))
        self.client.force_login(make_user(is_staff=True,is_superuser=True))
        self.assertEqual(self.client.get(reverse('admin:simulator_investorreviewevent_changelist')).status_code,403)

    def owner_session(self):
        self.client.force_login(self.owner)
        TOTPDevice.objects.create(user=self.owner,secret=_encrypt_secret(pyotp.random_base32()),confirmed=True)
        session=self.client.session
        session['2fa_verified']=True
        session.save()

    def test_owner_provisions_only_a_separate_access_record(self):
        self.owner_session()
        before=[model.objects.count() for model in (get_user_model(),Wallet,WalletTransaction,TradingAccount,Trade,BrokerLedger)]
        response=self.client.post(reverse('admin:simulator_investorreviewaccess_add'), {
            'label':'reviewer-two','expires_at_0':(timezone.now()+timedelta(days=7)).strftime('%Y-%m-%d'),
            'expires_at_1':'12:00:00','new_password':PASSWORD,'_save':'Save'})
        self.assertEqual(response.status_code,302)
        self.assertTrue(InvestorReviewAccess.objects.filter(label='reviewer-two').exists())
        self.assertEqual(before,[model.objects.count() for model in (get_user_model(),Wallet,WalletTransaction,TradingAccount,Trade,BrokerLedger)])

    def test_owner_revoke_action_invalidates_session_and_keeps_audit(self):
        self.verify()
        reviewer=self.client
        self.client=Client()
        self.owner_session()
        response=self.client.post(reverse('admin:simulator_investorreviewaccess_changelist'), {
            'action':'revoke_access','_selected_action':[str(self.access.pk)]})
        self.assertEqual(response.status_code,302)
        self.access.refresh_from_db()
        self.assertIsNotNone(self.access.revoked_at)
        self.assertRedirects(reviewer.get(PAGE),LOGIN,fetch_redirect_response=False)
        from django.contrib.admin.models import LogEntry
        self.assertTrue(LogEntry.objects.filter(object_id=str(self.access.pk),user=self.owner).exists())

    def test_real_websocket_consumers_reject_reviewer_credentials(self):
        self.verify()
        from django.conf import settings
        from channels.routing import URLRouter
        from simulator.routing import websocket_urlpatterns
        cookie=f'{settings.SESSION_COOKIE_NAME}={self.client.cookies[settings.SESSION_COOKIE_NAME].value}'
        async def scenario():
            for path in ['/ws/trading/','/ws/trading/1/','/ws/watchlist/1/']:
                communicator=WebsocketCommunicator(AuthMiddlewareStack(URLRouter(websocket_urlpatterns)),path,headers=[(b'cookie',cookie.encode())])
                connected,code=await communicator.connect()
                self.assertFalse(connected,path)
                self.assertIn(code,[4001,4003,4401])
                await communicator.wait()
        async_to_sync(scenario)()

    def test_session_cookie_does_not_authorize_trading_websocket(self):
        self.verify()
        from django.conf import settings
        cookie=f'{settings.SESSION_COOKIE_NAME}={self.client.cookies[settings.SESSION_COOKIE_NAME].value}'
        async def scenario():
            async def identity_probe(scope, receive, send):
                self.assertFalse(scope['user'].is_authenticated)
                await send({'type':'websocket.close','code':4401})
            communicator=WebsocketCommunicator(AuthMiddlewareStack(identity_probe),'/ws/trading/',headers=[(b'cookie',cookie.encode())])
            connected, code=await communicator.connect()
            self.assertFalse(connected)
            self.assertEqual(code,4401)
        async_to_sync(scenario)()
