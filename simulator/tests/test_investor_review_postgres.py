"""Actual PostgreSQL row-lock races; no production settings or data needed."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless

import pyotp
from cryptography.fernet import Fernet
from django.contrib.auth.hashers import make_password
from django.db import connection, close_old_connections
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from simulator.models import InvestorReviewAccess, InvestorReviewEvent
from simulator.tests.factories import make_user
from simulator.two_factor import _decrypt_secret


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locks')
@override_settings(INTERACTIVE_SESSION_ENABLED=False, SECURE_SSL_REDIRECT=False,
                   TOTP_ENCRYPTION_KEY=Fernet.generate_key().decode(), ALLOWED_HOSTS=['testserver'])
class InvestorReviewConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.access=InvestorReviewAccess.objects.create(label='Concurrent test',
            created_by=make_user(),password_hash=make_password('Isolated-review-9927!'))
        self.login=reverse('simulator:investor_review_login')
        self.verify=reverse('simulator:investor_review_verify')

    def race(self, clients, fn):
        barrier=Barrier(len(clients))
        def worker(client):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return fn(client)
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            return list(pool.map(worker,clients))

    def test_same_otp_cannot_create_two_verified_sessions_concurrently(self):
        clients=[Client(),Client()]
        for client in clients:
            client.post(self.login,{'access_id':str(self.access.pk),'password':'Isolated-review-9927!'})
            client.get(self.verify)
        self.access.refresh_from_db()
        code=pyotp.TOTP(_decrypt_secret(self.access.totp_secret)).now()
        codes=self.race(clients,lambda c:c.post(self.verify,{'code':code}).status_code)
        self.assertEqual(sorted(codes),[200,302])
        self.assertEqual(InvestorReviewEvent.objects.filter(access=self.access,event='SIGN_IN').count(),1)

    def test_parallel_failures_cannot_lose_increments_or_bypass_lockout(self):
        clients=[Client() for _ in range(8)]
        self.race(clients,lambda c:c.post(self.login,{'access_id':str(self.access.pk),'password':'incorrect'}).status_code)
        self.access.refresh_from_db()
        self.assertEqual(self.access.failed_attempts,5)
        self.assertFalse(self.access.available())
        c=Client()
        self.assertEqual(c.post(self.login,{'access_id':str(self.access.pk),'password':'Isolated-review-9927!'}).status_code,200)
