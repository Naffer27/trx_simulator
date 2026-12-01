"""Expanded review: explicit opt-in, private data boundary and no business writes."""
from datetime import timedelta
from unittest.mock import patch, MagicMock
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.db import connection
from django.test import TestCase, override_settings, Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from simulator.tests.test_investor_review import InvestorReviewTests, KEY, PAGE, PASSWORD
from simulator.models import (InvestorReviewAccess, InvestorReviewEvent, Wallet,
                              WalletTransaction, TradingAccount, Trade, BrokerLedger)
from simulator.review_full import ops_aggregates, system_health
from simulator.review_full_demo import demo_crm
from simulator.tests.factories import make_user, make_account
from simulator.tests.test_crm_metrics import luma

PAGES = {p: reverse('simulator:review_'+p) for p in ('crm', 'ops', 'metrics')}


@override_settings(INTERACTIVE_SESSION_ENABLED=False, TOTP_ENCRYPTION_KEY=KEY,
                   SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=['testserver'], REDIS_URL='')
class FullReviewTests(TestCase):
    setUp = InvestorReviewTests.setUp
    login = InvestorReviewTests.login
    verify = InvestorReviewTests.verify
    owner_session = InvestorReviewTests.owner_session

    def allow(self):
        self.access.full_review = True
        self.access.save(update_fields=['full_review'])

    def test_existing_access_remains_summary_only_until_owner_opt_in(self):
        self.verify()
        self.assertFalse(self.access.full_review)
        for url in PAGES.values():
            self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotContains(self.client.get(PAGE), PAGES['ops'])

    def test_anonymous_and_password_only_never_query_business_data(self):
        for password_only in (False, True):
            if password_only:
                self.login()
            with patch('simulator.review_full.ops_aggregates') as ops, patch('simulator.review_full.full_metrics') as metrics:
                for url in PAGES.values():
                    self.assertEqual(self.client.get(url).status_code, 302)
                ops.assert_not_called(); metrics.assert_not_called()

    def test_accepted_full_access_sees_navigation_and_distinct_data_labels(self):
        self.allow(); self.verify()
        for p,url in PAGES.items():
            response = self.client.get(url)
            self.assertContains(response, 'Sala de revisión')
            for nav in PAGES.values():
                self.assertContains(response, nav)
            self.assertContains(response, 'DEMOSTRACIÓN' if p == 'crm' else 'CIFRAS REALES AGRUPADAS')
        self.assertContains(self.client.get(PAGE), PAGES['crm'])
        self.assertEqual(set(InvestorReviewEvent.objects.filter(event__startswith='VIEW_').values_list('event', flat=True)),
                         {'VIEW_CRM','VIEW_OPS','VIEW_METRICS'})

    def test_confidentiality_gate_precedes_expanded_report_queries(self):
        self.allow(); self.verify(accept=False)
        with patch('simulator.review_full.ops_aggregates') as report:
            self.assertRedirects(self.client.get(PAGES['ops']), reverse('simulator:investor_review_notice'), fetch_redirect_response=False)
            report.assert_not_called()

    def test_revocation_expiry_and_scope_removal_block_existing_session(self):
        self.allow(); self.verify()
        for change in [{'full_review':False}, {'revoked_at':timezone.now()}, {'expires_at':timezone.now()-timedelta(seconds=1)}]:
            InvestorReviewAccess.objects.filter(pk=self.access.pk).update(**change)
            for url in PAGES.values():
                self.assertIn(self.client.get(url).status_code, [302,403])
            InvestorReviewAccess.objects.filter(pk=self.access.pk).update(full_review=True, revoked_at=None, expires_at=timezone.now()+timedelta(days=7))

    def test_expanded_reports_reject_mutating_methods(self):
        self.allow(); self.verify()
        for url in PAGES.values():
            for method in ('post','put','patch','delete'):
                self.assertEqual(getattr(self.client,method)(url).status_code,405)

    def test_selectors_exports_duplicate_parameters_and_real_ids_rejected(self):
        self.allow(); self.verify()
        for url in PAGES.values():
            for query in ('format=csv','user_id=1','ib=1','period=all','account_id=1','section=clients&section=kyc'):
                self.assertEqual(self.client.get(url+'?'+query).status_code,400)
        for query in ('client=1', 'client=../../admin', 'section=wallet', 'section=kyc&client=demo-01'):
            self.assertEqual(self.client.get(PAGES['crm']+'?'+query).status_code,400)

    def test_demo_fixtures_have_no_database_dependency(self):
        with self.assertNumQueries(0):
            value=demo_crm('clients','demo-01')
        value['client']['name']='changed'
        self.assertNotEqual(demo_crm('clients','demo-01')['client']['name'],'changed')

    def test_all_demo_modules_and_client_detail_render(self):
        self.allow(); self.verify()
        for section in ('clients','accounts','kyc','support','ib','catalog'):
            self.assertContains(self.client.get(PAGES['crm']+'?section='+section), 'DEMOSTRACIÓN')
        self.assertContains(self.client.get(PAGES['crm']+'?client=demo-01'),'Recorrido del cliente')

    def test_real_private_markers_cannot_reach_any_expanded_template(self):
        self.allow(); self.verify()
        customer=make_user(username='PRIVATE_USERNAME_SENTINEL',email='private-contact@example.invalid')
        account=make_account(user=customer)
        luma(customer, amount='41')
        from simulator.models import SupportTicket, AuditLog
        SupportTicket.objects.create(user=customer, subject='PRIVATE_SUPPORT_SENTINEL', message='PRIVATE_MESSAGE_SENTINEL')
        AuditLog.objects.create(user=customer, action='PRIVATE_AUDIT_SENTINEL', event_type='auth.login', detail='PRIVATE_DETAILS_SENTINEL', ip='192.0.2.67')
        for url in PAGES.values():
            response=self.client.get(url)
            for marker in ('PRIVATE_', 'private-contact@example.invalid', '192.0.2.67', self.owner.username, self.access.label,
                           '/secure-admin', '/staff/ops/', '/staff/metrics/', self.access.password_hash):
                self.assertNotContains(response, marker)

    def test_business_builders_execute_selects_only_and_financial_records_unchanged(self):
        customer=make_user(); make_account(user=customer, account_type='STANDARD'); luma(customer,amount='20')
        models=(get_user_model(),Wallet,WalletTransaction,TradingAccount,Trade,BrokerLedger)
        before=[list(m.objects.values()) for m in models]
        with CaptureQueriesContext(connection) as captured:
            data=ops_aggregates()
        for q in captured:
            self.assertTrue(q['sql'].lstrip().upper().startswith('SELECT'),q['sql'])
        self.assertEqual(data['real_accounts'],1)
        self.allow(); self.verify()
        for url in PAGES.values():self.client.get(url)
        self.assertEqual(before,[list(m.objects.values()) for m in models])

    def test_health_errors_do_not_reveal_private_config(self):
        with override_settings(REDIS_URL='redis://private-user:private-password@internal-host:6379'), patch('redis.Redis.from_url',side_effect=RuntimeError('secret stack trace')):
            result=system_health()
        self.assertEqual(result['cache'],'No disponible')
        self.assertNotIn('private',repr(result));self.assertNotIn('secret',repr(result))

    def test_health_only_reads_documented_redis_values(self):
        fake=MagicMock(); fake.ping.return_value=True;fake.llen.return_value=2;fake.get.return_value=b'3'
        with override_settings(REDIS_URL='redis://unit-test'), patch('redis.Redis.from_url') as factory:
            factory.return_value.__enter__.return_value=fake
            result=system_health()
        self.assertEqual(result['connections'],3)
        self.assertEqual(result['queue'],2)
        self.assertEqual([c[0] for c in fake.method_calls],['ping','llen','get'])

    def test_owner_previews_require_owner_and_confirmed_totp(self):
        for p in PAGES:
            url=reverse('simulator:review_'+p+'_preview')
            self.assertEqual(self.client.get(url).status_code,302)
        self.client.force_login(make_user(is_staff=True,is_superuser=True))
        for p in PAGES:self.assertEqual(self.client.get(reverse('simulator:review_'+p+'_preview')).status_code,403)
        self.client.logout();self.owner_session()
        for p in PAGES:self.assertContains(self.client.get(reverse('simulator:review_'+p+'_preview')),'VISTA PREVIA PARA EL DUEÑO')

    def test_full_reviewer_is_still_rejected_by_original_admin_ops_metrics_and_trading(self):
        self.allow(); self.verify()
        for name in ('crm_metrics','ops_panel','deposit','withdraw','home'):
            self.assertIn(self.client.get(reverse('simulator:'+name)).status_code,[302,403])
        self.assertEqual(self.client.get(reverse('admin:index')).status_code,302)
        self.assertIn(self.client.post(reverse('simulator:api_orden'),{'lots':'1'}).status_code,[302,401,403])
        self.assertNotIn('_auth_user_id',self.client.session)

    def test_owner_scope_change_is_audited_and_preserves_credentials_and_expiry(self):
        original=(self.access.password_hash,self.access.expires_at,self.access.totp_secret)
        self.owner_session()
        expiry=self.access.expires_at
        response=self.client.post(reverse('admin:simulator_investorreviewaccess_change',args=[self.access.pk]), {
            'label':self.access.label,'expires_at_0':expiry.strftime('%Y-%m-%d'),
            'expires_at_1':expiry.strftime('%H:%M:%S.%f'),'full_review':'on','new_password':'','_save':'Save'})
        self.assertEqual(response.status_code,302)
        self.access.refresh_from_db()
        self.assertTrue(self.access.full_review)
        self.assertEqual((self.access.password_hash,self.access.expires_at,self.access.totp_secret),original)
        self.assertTrue(InvestorReviewEvent.objects.filter(access=self.access,event='SCOPE_CHANGE').exists())

    def test_all_expanded_views_keep_private_headers(self):
        self.allow();self.verify()
        for url in PAGES.values():
            response=self.client.get(url)
            self.assertIn('no-store',response['Cache-Control'])
            self.assertEqual(response['X-Frame-Options'],'DENY')
            self.assertIn("default-src 'none'",response['Content-Security-Policy'])

    def test_ops_support_includes_current_pending_and_escalated_states(self):
        from simulator.models import SupportTicket
        customer=make_user()
        for status in ('open','pending','pending_support','pending_customer','escalated','resolved','closed'):
            SupportTicket.objects.create(user=customer,subject='example',message='example',status=status)
        self.assertEqual(ops_aggregates()['support_pending'],5)
