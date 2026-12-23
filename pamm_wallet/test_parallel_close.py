"""Concurrent requests with independent database sessions on the private PostgreSQL trial."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import SkipTest, skipUnless
from uuid import uuid4

from django.apps import apps
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings

if not apps.is_installed("pamm_wallet"):
    raise SkipTest("Requiere el portal PAMM aislado.")

from simulator.models import WalletTransaction
from simulator.wallet_ledger import InsufficientFunds, reconcile_wallet
from . import services
from .control.pgtrial import require_trial
from .persistent import ROLES
from .rehearsal import seed


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL temporal.')
@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class ParallelCloseTests(TransactionTestCase):
    def setUp(self):
        require_trial(connection)
        self.pool, self.users = seed(dict.fromkeys(ROLES, 'test'))

    def race(self, operation):
        barrier = Barrier(2, timeout=10)

        def worker():
            try:
                require_trial(connection)
                with connection.cursor() as cur:
                    cur.execute("SET lock_timeout TO '5s'")
                barrier.wait()
                return operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            jobs = [executor.submit(worker) for _ in range(2)]
            return [job.result(timeout=20) for job in jobs]

    def test_repeated_deposit(self):
        key = uuid4()
        user = self.users['inversor-c']
        ids = self.race(lambda: services.request_movement(self.pool.pk, user, 2, 'aporte', 1200, key).pk)
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(self.pool.movements.filter(period=2).count(), 1)
        self.assertEqual(reconcile_wallet(user.wallet.pk)['stored'], 800)

    def test_deposits_cannot_spend_the_same_balance(self):
        user = self.users['inversor-c']

        def reserve():
            try:
                services.request_movement(self.pool.pk, user, 2, 'aporte', 1200, uuid4())
                return True
            except InsufficientFunds:
                return False

        self.assertCountEqual(self.race(reserve), [True, False])
        self.assertEqual(self.pool.movements.filter(period=2).count(), 1)
        self.assertEqual(reconcile_wallet(user.wallet.pk)['stored'], 800)

    def test_concurrent_full_exit(self):
        user = self.users['inversor-a']

        def exit_pool():
            try:
                services.request_movement(self.pool.pk, user, 2, 'rescate', 100, uuid4())
                return 'ok'
            except ValueError as exc:
                return str(exc)

        self.assertCountEqual(self.race(exit_pool), ['ok', 'Ya tienes un rescate pendiente para este período.'])
        self.assertEqual(self.pool.movements.filter(period=2).count(), 1)

    def test_two_approvals_post_one_payment_and_one_fee(self):
        member = self.users['inversor-a']
        services.request_movement(self.pool.pk, member, 2, 'rescate', 100, uuid4())
        services.prepare(self.pool.pk, self.users['operador'], 2, 17600, 17600)
        before = WalletTransaction.objects.count()
        ids = self.race(lambda: services.approve(self.pool.pk, self.users['revisor'], 2).pk)
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(WalletTransaction.objects.count(), before + 2)
        self.pool.refresh_from_db()
        self.assertEqual((self.pool.next_period, self.pool.equity), (3, 6500))
        for wallet, amount in [(member.wallet, 10800), (self.pool.master, 300)]:
            state = reconcile_wallet(wallet.pk)
            self.assertTrue(state['ok'])
            self.assertEqual(state['stored'], amount)

    def test_parallel_cancellation_only_refunds_once(self):
        person = self.users['inversor-c']
        move = services.request_movement(self.pool.pk, person, 2, 'aporte', 1400, uuid4())
        before = WalletTransaction.objects.count()
        self.race(lambda: services.cancel_movement(self.pool.pk, person, move.pk))
        self.assertEqual(WalletTransaction.objects.count(), before + 1)
        self.assertEqual(reconcile_wallet(person.wallet.pk)['stored'], 2000)

    def test_daily_payout_race(self):
        from decimal import Decimal
        from unittest.mock import patch
        from django.utils import timezone
        from . import daily_offers
        from .models import FundOffer
        from .control.reconcile import inspect_close

        FundOffer.objects.create(pool=self.pool, owner=self.users['master'], reference=uuid4(),
                                 status='open', trader_share=100, invite_key=uuid4(),
                                 terms={'profit_mode': 'wallet'})
        daily_offers.set_daily_calendar(self.pool, self.users['revisor'], timezone.now())
        cutoff = daily_offers.next_cutoff(self.pool)
        gross = Decimal(17600)
        with patch.object(daily_offers, 'book', return_value=([], [], gross, gross, Decimal(0))):
            self.assertCountEqual(self.race(lambda: daily_offers.close_one(self.pool.pk, now=cutoff)), [True, False])
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.next_period, 3)
        self.assertEqual(inspect_close(self.pool, self.pool.periods.get(number=2))[0], 'ok')
        self.assertEqual(WalletTransaction.objects.filter(note__startswith='Ganancia PAMM').count(), 3)
        self.assertEqual(reconcile_wallet(self.users['inversor-a'].wallet.pk)['stored'], 800)
