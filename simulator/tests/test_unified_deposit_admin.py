from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from simulator.admin import DepositAdmin
from simulator.luma_models import LumaQuote
from simulator.models import Deposit, WalletTransaction, Wallet, TradingAccount, Trade, Position, LedgerEntry
from simulator.tests.factories import make_user


@override_settings(STORAGES={'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                            'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}})
class UnifiedDepositAdminTests(TestCase):
    def setUp(self):
        self.owner = make_user(is_staff=True, is_superuser=True)
        self.customer = make_user(username='customer_luma')
        self.wallet = Wallet.objects.create(user=self.customer, available_balance=Decimal('45'))
        self.account = TradingAccount.objects.create(user=self.customer, account_type='ECN', initial_balance=Decimal('80'))
        self.legacy = Deposit.objects.create(user=self.customer, amount_usd=20,
            crypto_currency='usdttrc20', nowpayments_payment_id='legacy-payment-1', status='finished', credited=True)
        self.old_entry = WalletTransaction.objects.create(wallet=self.wallet, tx_type='DEPOSIT',
            amount=20, balance_after=20, deposit=self.legacy)
        self.luma_entry = WalletTransaction.objects.create(wallet=self.wallet, tx_type='DEPOSIT',
            amount=25, balance_after=45)
        self.quote = LumaQuote.objects.create(user=self.customer, gross_usdt=25, fee_usdt=0,
            net_usdt=25, usd_per_usdt=1, credit_usd=25, status='CREDITED', tx_hash='a'*64,
            event_id='event-confirmed', wallet_transaction=self.luma_entry, credited_at=timezone.now())
        self.waiting = LumaQuote.objects.create(user=self.customer, gross_usdt=50, fee_usdt=0,
            net_usdt=50, usd_per_usdt=1, credit_usd=50, status='WAITING')
        self.ma = DepositAdmin(Deposit, admin.site)
        self.rf = RequestFactory()

    def state(self):
        return {m.__name__: list(m.objects.order_by('pk').values()) for m in
                (Deposit, LumaQuote, WalletTransaction, Wallet, TradingAccount, Trade, Position, LedgerEntry)}

    def request(self, params=None, user=None, method='get'):
        r = getattr(self.rf, method)('/', data=params or {})
        r.user = user or self.owner
        from django.contrib.sessions.backends.db import SessionStore
        from simulator.staff_access import SESSION_KEY, revision
        r.session=SessionStore()
        r.session['2fa_verified']=True
        r.session[SESSION_KEY]=revision(r.user.pk)

        return r

    def render(self, params=None, user=None):
        before = self.state()
        def read_only(execute, sql, args, many, context):
            self.assertNotRegex(sql.lstrip().upper(), r'^(INSERT|UPDATE|DELETE|REPLACE|CREATE|ALTER|DROP)\b')
            return execute(sql, args, many, context)
        with connection.execute_wrapper(read_only), patch('requests.sessions.Session.request', side_effect=AssertionError('No provider calls')):
            response = self.ma.changelist_view(self.request(params, user))
            response.render()
        self.assertEqual(before, self.state())
        return response

    def test_both_sources_and_existing_entries_exactly_once(self):
        response = self.render()
        rows = list(response.context_data['page_obj'])
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum((r['booked_usd'] or Decimal(0) for r in rows)), Decimal(45))
        self.assertEqual([r['entry_id'] for r in rows].count(self.luma_entry.pk), 1)
        self.assertContains(response, str(self.quote.pk))
        self.assertContains(response, 'a'*64)
        self.assertContains(response, 'Esperando pago')
        self.assertContains(response, 'Sin abono')

    def test_repeated_refresh_does_not_credit_again(self):
        for _ in range(3):
            self.render()
        self.assertEqual(WalletTransaction.objects.count(), 2)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, Decimal(45))

    @override_settings(INTERACTIVE_SESSION_ENABLED=True)
    def test_authenticated_session_renders_without_financial_changes(self):
        from django.contrib.sessions.backends.db import SessionStore
        from simulator.models import LoginSessionLease
        from simulator.session_security import digest
        request = self.request()
        request.session.create()
        LoginSessionLease.objects.create(
            session_digest=digest(request.session.session_key), user=self.owner,
            expires_at=timezone.now()+timedelta(minutes=5),
            absolute_expires_at=timezone.now()+timedelta(hours=1))
        before = self.state()
        response = self.ma.changelist_view(request)
        response.render()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(before, self.state())

    def test_provider_state_search_and_invalid_filters(self):
        for params, count in [({'provider':'luma'},2), ({'provider':'nowpayments'},1),
                              ({'state':'CREDITED'},1), ({'state':'WAITING'},1),
                              ({'q':'legacy-payment-1'},1), ({'q':str(self.quote.pk)},1),
                              ({'q':'a'*64},1), ({'q':'event-confirmed'},1), ({'q':'customer_luma'},3),
                              ({'q':'nothing'},0), ({'q':'9'*100},0)]:
            with self.subTest(params=params):
                self.assertEqual(self.render(params).context_data['page_obj'].paginator.count,count)
        self.assertEqual(self.ma.changelist_view(self.request({'provider':'bad'})).status_code,400)

    def test_amount_comes_from_book_not_provider_status_or_requested_amount(self):
        Deposit.objects.filter(pk=self.legacy.pk).update(amount_usd=1000)
        LumaQuote.objects.filter(pk=self.waiting.pk).update(status='CREDITED')
        rows = list(self.render().context_data['page_obj'])
        old = next(r for r in rows if r['provider']=='nowpayments')
        self.assertEqual(old['expected_usd'],Decimal(1000))
        self.assertEqual(old['booked_usd'],Decimal(20))
        pending = next(r for r in rows if r['source_id']==str(self.waiting.pk))
        self.assertIsNone(pending['booked_usd'])

    def test_duplicate_legacy_entries_are_shown_for_review_not_hidden(self):
        WalletTransaction.objects.create(wallet=self.wallet, tx_type='DEPOSIT',amount=20,balance_after=65,deposit=self.legacy)
        response = self.render({'provider':'nowpayments'})
        self.assertContains(response,'Revisar: 2 abonos')
        self.assertEqual(list(response.context_data['page_obj'])[0]['booked_usd'],Decimal(40))

    def test_luma_detail_and_post_are_read_only(self):
        before = self.state()
        response = self.ma.luma_deposit_view(self.request(), self.quote.pk)
        response.render()
        self.assertContains(response, str(self.quote.pk))
        self.assertContains(response, 'event-confirmed')
        self.assertContains(response, '25.00')
        content = response.content.decode().split('<div id="content"', 1)[1].split('<!-- END Content -->', 1)[0]
        self.assertNotIn('<form', content)
        self.assertEqual(self.ma.luma_deposit_view(self.request(method='post'),self.quote.pk).status_code,405)
        self.assertEqual(self.ma.changelist_view(self.request(method='post')).status_code,405)
        self.assertEqual(before,self.state())

    def test_permissions_preserve_source_access(self):
        staff = make_user(is_staff=True)
        with self.assertRaises(PermissionDenied):self.ma.changelist_view(self.request(user=staff))
        staff.user_permissions.add(Permission.objects.get(codename='view_deposit', content_type__app_label='simulator'))
        staff = type(staff).objects.get(pk=staff.pk)
        self.assertEqual(self.render(user=staff).context_data['page_obj'].paginator.count,1)
        with self.assertRaises(PermissionDenied):self.ma.luma_deposit_view(self.request(user=staff),self.quote.pk)
        with self.assertRaises(PermissionDenied):self.ma.changelist_view(self.request({'provider':'luma'},user=staff))
        staff.user_permissions.add(Permission.objects.get(codename='view_lumaquote', content_type__app_label='simulator'))
        staff = type(staff).objects.get(pk=staff.pk)
        self.assertEqual(self.render(user=staff).context_data['page_obj'].paginator.count,3)

    def test_pagination_is_stable_across_providers(self):
        timestamp = timezone.now()-timedelta(days=1)
        LumaQuote.objects.bulk_create([LumaQuote(user=self.customer,gross_usdt=50,fee_usdt=0,net_usdt=50,
            usd_per_usdt=1,credit_usd=50,status='QUOTED') for _ in range(52)])
        LumaQuote.objects.update(created_at=timestamp)
        first = self.render().context_data['page_obj']
        second = self.render({'p':'2'}).context_data['page_obj']
        ids = [(r['provider'],r['source_id']) for r in [*first,*second]]
        self.assertEqual(len(ids),55)
        self.assertEqual(len(set(ids)),55)

    def test_search_is_escaped_and_legacy_history_remains_available(self):
        response = self.render({'q':'<script>alert(1)</script>'})
        self.assertNotContains(response,'<script>alert(1)</script>')
        self.assertContains(response,'&lt;script&gt;')
        self.assertTrue(reverse('admin:simulator_deposit_history',args=[self.legacy.pk]))
        self.assertTrue(reverse('admin:simulator_deposit_legacy'))
