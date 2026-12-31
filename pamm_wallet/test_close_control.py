from decimal import Decimal as D
from unittest import SkipTest
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import reverse

if not apps.is_installed("pamm_wallet"):
    raise SkipTest("Requiere el portal PAMM aislado.")

from simulator.models import BrokerLedger, WalletTransaction
from simulator.wallet_ledger import credit_wallet, reconcile_wallet
from . import services
from .control.reconcile import Mismatch, inspect_close
from .persistent import ROLES
from .rehearsal import seed
from .test_gold import GoldPortalCase


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class SignedCloseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pool, cls.users = seed(dict.fromkeys(ROLES, 'test'))

    def move(self, name, kind, value):
        return services.request_movement(self.pool.pk, self.users[name], self.pool.next_period, kind, value, uuid4())

    def close(self, gross):
        n = self.pool.next_period
        services.prepare(self.pool.pk, self.users['operador'], n, gross, gross)
        p = services.approve(self.pool.pk, self.users['revisor'], n)
        self.pool.refresh_from_db()
        self.assertEqual(inspect_close(self.pool, p)[0], 'ok')
        return p

    def test_loss_new_investor_recovery_and_partial_redemption(self):
        self.move('inversor-c', 'aporte', 1800)
        self.assertEqual(D(self.close(14400).statement['fee']), 0)
        self.move('inversor-a', 'rescate', 25)
        recovered = self.close(18000)
        # Old capital has only recovered its peak. Only the newcomer gained 200.
        self.assertEqual(D(recovered.statement['fee']), 40)
        self.assertEqual(D(recovered.statement['withdrawals']), 2500)
        self.assertEqual(self.pool.equity, 15460)
        self.assertEqual(D(self.close(15460).statement['fee']), 0)
        self.assertEqual(inspect_close(self.pool, recovered)[0], 'ok')
        self.assertEqual(reconcile_wallet(self.users['inversor-a'].wallet.pk)['stored'], 2500)

    def test_intraday_lot_rounding_follows_final_nav(self):
        from .account_detail import by_holding
        units = [(3, "1"), (1, "1"), (2, "1")]
        self.assertEqual(dict(by_holding(D("300.03"),units)),dict.fromkeys([1,2,3],D("100.01")))
        self.assertEqual(by_holding(D("299.99"),units)[2],D("99.99"))
        self.assertEqual(by_holding(D("300.01"),units)[3],D("100.01"))

    def test_half_cent_split_and_repeated_signature(self):
        self.pool.master_contracts.create(master=self.pool.master, share_percent='62.50', from_period=2,
                                          author=self.users['revisor'], reference='ensayo')
        period = self.close('17600.21')
        self.assertEqual(period.fee_entry.amount, D('187.53'))
        self.assertEqual(period.broker_fee_entry.amount, D('112.51'))
        services.approve(self.pool.pk, self.users['revisor'], 2)
        self.assertEqual(BrokerLedger.objects.filter(revenue_type=BrokerLedger.REV_PAMM_SUCCESS_FEE).count(), 1)
        self.assertEqual(reconcile_wallet(self.pool.master_id)['stored'], D('187.53'))

    def test_changed_destination_cannot_pass(self):
        move = self.move('inversor-a', 'rescate', 30)
        period = self.close(16000)
        move.refresh_from_db()
        WalletTransaction.objects.filter(pk=move.entry_id).update(wallet_id=self.users['inversor-b'].wallet.pk)
        self.assertEqual(inspect_close(self.pool, period)[0], 'error')

    def test_cent_error_after_posting_rolls_back_every_entry(self):
        self.move('inversor-a', 'rescate', 100)
        services.prepare(self.pool.pk, self.users['operador'], 2, 17600, 17600)
        original = WalletTransaction.objects.count()

        def wrong(wallet_id, amount, *args, **kwargs):
            # The wallet and ledger still balance internally, but the signed amount differs.
            return credit_wallet(wallet_id, amount + D('.01'), *args, **kwargs)

        with patch.object(services, 'credit_wallet', side_effect=wrong), self.assertRaises(Mismatch):
            services.approve(self.pool.pk, self.users['revisor'], 2)
        self.pool.refresh_from_db()
        self.assertEqual((self.pool.equity, self.pool.next_period), (16000, 2))
        self.assertEqual(WalletTransaction.objects.count(), original)
        self.assertFalse(self.pool.movements.get(period=2).settled)
        self.assertIsNone(self.pool.periods.get(number=2).approved_at)
        self.assertEqual(reconcile_wallet(self.users['inversor-a'].wallet.pk)['stored'], 0)
        services.approve(self.pool.pk, self.users['revisor'], 2)
        self.assertEqual(reconcile_wallet(self.users['inversor-a'].wallet.pk)['stored'], 10800)

    def test_missing_cash_does_not_consume_new_deposits(self):
        self.move('inversor-a', 'rescate', 100)
        self.move('inversor-c', 'aporte', 1500)
        with self.assertRaises(ValueError):
            services.prepare(self.pool.pk, self.users['operador'], 2, 16000, '9999.99')
        self.assertFalse(self.pool.periods.filter(number=2).exists())
        self.assertEqual(self.pool.movements.filter(period=2, settled=False).count(), 2)
        self.close(16000)
        self.assertEqual(self.pool.equity, 7500)

    def test_staff_review_is_read_only_and_protected(self):
        period = self.close(17600)
        url = reverse('signed_close_review', args=[self.pool.pk, 2])
        self.assertEqual(self.client.get(url).status_code, 302)
        for role in ('master', 'inversor-a'):
            self.client.force_login(self.users[role])
            self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.users['revisor'])
        self.assertEqual(self.client.post(url).status_code, 405)
        before = WalletTransaction.objects.count()
        response = self.client.get(url)
        self.assertContains(response, 'Cierre conciliado')
        self.assertContains(response, '$17.300,00')
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertEqual(WalletTransaction.objects.count(), before)
        period.statement['subscriptions'] = [{'invalid': 'corrupt'}]
        period.save(update_fields=['statement'])
        self.assertContains(self.client.get(url), 'Diferencia detectada')

    def test_drafts_are_not_approved_closes(self):
        services.prepare(self.pool.pk, self.users['operador'], 2, 16000, 16000)
        self.client.force_login(self.users['operador'])
        self.assertEqual(self.client.get(reverse('signed_close_review', args=[self.pool.pk, 2])).status_code, 404)

    def test_altered_investor_peak_or_prior_equity(self):
        p = self.close(17600)
        row = p.statement['investors'][str(self.users['inversor-b'].wallet.pk)]
        row['peak'] = '0'
        self.assertEqual(inspect_close(self.pool, p)[0], 'error')
        p.refresh_from_db()
        p.statement['opening'] = '16000.01'
        self.assertEqual(inspect_close(self.pool, p)[0], 'error')

    def test_no_review_when_enabled_or_outside_trial(self):
        with self.settings(PAMM_ENABLED=True), self.assertRaises(PermissionDenied):
            services.local_only()
        with self.settings(APP_ENV='production'), self.assertRaises(PermissionDenied):
            services.local_only()

    def test_missing_trial_id_denied(self):
        from .control import pgtrial
        from django.db import connection
        with patch.object(pgtrial, '_active', None), self.assertRaises(PermissionDenied):
            pgtrial.require_trial(connection)


class OpenPositionReviewTests(GoldPortalCase):
    def test_partial_redemption_with_open_gold_and_next_period(self):
        self.post("inversor-a", "inversion", dict(action="request", period=2, kind="rescate", value=50, key=uuid4()))
        for n in (2, 3):
            self.prepare(n)
            self.approve(n)
            self.pool.refresh_from_db()
            self.assertEqual(inspect_close(self.pool, self.pool.periods.get(number=n))[0], 'ok')


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class DailyControlTests(TestCase):
    def setUp(self):
        from .models import FundOffer
        from . import daily_offers
        from django.utils import timezone
        self.pool, self.users = seed(dict.fromkeys(ROLES, 'test'))
        FundOffer.objects.create(pool=self.pool, owner=self.users['master'], reference=uuid4(),
                                 status='open', trader_share='100', invite_key=uuid4())
        daily_offers.set_daily_calendar(self.pool, self.users['revisor'], timezone.now())
        self.cutoff = daily_offers.next_cutoff(self.pool)

    def test_immediate_deposit_only_once_and_on_time(self):
        from datetime import timedelta
        from .daily_offers import close_one
        services.request_movement(self.pool.pk, self.users['inversor-c'], 2, 'aporte', 1150, uuid4())
        self.assertFalse(close_one(self.pool.pk, now=self.cutoff - timedelta(seconds=1)))
        self.assertTrue(close_one(self.pool.pk, now=self.cutoff))
        self.assertFalse(close_one(self.pool.pk, now=self.cutoff))
        self.pool.refresh_from_db()
        period = self.pool.periods.get(number=2)
        self.assertEqual((self.pool.equity, self.pool.next_period), (17150, 3))
        self.assertEqual(D(period.statement['deposits']), 0)
        self.assertEqual(inspect_close(self.pool, period)[0], 'ok')
        period.fictitious_execution['fills'] = [999]
        self.assertEqual(inspect_close(self.pool, period)[0], 'error')

    def test_daily_actor_must_not_be_interactive(self):
        from .daily_offers import close_one
        from django.contrib.auth import get_user_model
        get_user_model().objects.create_user("pamm-cierre-automatico", is_active=True)
        with self.assertRaises(ValueError):
            close_one(self.pool.pk, now=self.cutoff)
        self.assertFalse(self.pool.periods.filter(number=2).exists())

    def test_cannot_disguise_an_automatic_close_as_a_second_signature(self):
        from .daily_offers import close_one
        close_one(self.pool.pk, now=self.cutoff)
        period = self.pool.periods.get(number=2)
        self.pool.refresh_from_db()
        period.fictitious_execution = {}
        self.assertEqual(inspect_close(self.pool, period)[0], 'error')


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class LongCycleTests(TestCase):
    def test_sixty_valuations_then_full_liquidation(self):
        from .control.cycle import run
        result = run()
        self.assertEqual(len(result['periods']), 61)
        self.assertEqual(len(result['blocked']), 4)
        self.assertEqual(D(result['difference']), 0)
        self.assertEqual(D(result['remaining']), 0)


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class WalletDistributionTests(TestCase):
    def setUp(self):
        from .models import FundOffer
        from . import daily_offers
        from django.utils import timezone
        self.pool, self.users = seed(dict.fromkeys(ROLES, 'test'))
        FundOffer.objects.create(pool=self.pool, owner=self.users['master'], reference=uuid4(),
                                 status='open', trader_share='100', invite_key=uuid4(),
                                 terms={'profit_mode': 'wallet'})
        daily_offers.set_daily_calendar(self.pool, self.users['revisor'], timezone.now())
        self.cutoff = daily_offers.next_cutoff(self.pool)

    def close(self, gross=17600, used=0):
        from . import daily_offers
        book = ([], [], D(gross), D(gross), D(used))
        with patch.object(daily_offers, 'book', return_value=book):
            self.assertTrue(daily_offers.close_one(self.pool.pk, now=self.cutoff))
            self.assertFalse(daily_offers.close_one(self.pool.pk, now=self.cutoff))
        self.pool.refresh_from_db()
        period = self.pool.periods.get(number=2)
        self.assertEqual(inspect_close(self.pool, period)[0], 'ok')
        return period

    def test_wallet_and_master_share_are_distinct(self):
        self.pool.master_contracts.create(master=self.pool.master, share_percent=50, from_period=2,
                                          author=self.users['revisor'], reference='ensayo')
        p = self.close()
        r = p.statement
        self.assertEqual((p.fee_entry.amount, p.broker_fee_entry.amount, D(r['wallet_profit_total']),
                          self.pool.equity), (150, 150, 1300, 16000))
        self.assertEqual([reconcile_wallet(self.users[u].wallet.pk)['stored']
                          for u in ('inversor-a', 'inversor-b', 'master')], [800, 400, 250])
        self.client.force_login(self.users['revisor'])
        self.assertContains(self.client.get(reverse('signed_close_review', args=[self.pool.pk, 2])),
                            'Ganancias abonadas a cartera')

    def test_direct_percentage_and_old_terms(self):
        from simulator.models import PammSuccessFee
        fee = PammSuccessFee.objects.create(strategy=self.pool.fee_strategy, author=self.users['revisor'], percent=55)
        self.pool.total_gain_splits.create(fee_version=fee, trader_percent=40)
        c = self.users['inversor-c']
        services.request_movement(self.pool.pk, c, 2, 'aporte', 1000, uuid4(), accepted_version=fee.pk)
        p = self.close(18700)
        self.assertEqual((p.fee_entry.amount, p.broker_fee_entry.amount, self.pool.equity), (340, 15, 17000))
        self.assertEqual(D(p.statement['wallet_profits'][str(c.wallet.pk)]), 45)
        p.statement['total_gain_split']['trader'] = '40.01'
        self.assertEqual(inspect_close(self.pool, p)[0], 'error')

    def test_loss_or_no_gain(self):
        p = self.close(14500)
        self.assertEqual(p.statement['profit_entries'], {})
        self.assertEqual(self.pool.equity, 14500)

    def test_changed_or_duplicate_posting(self):
        p = self.close()
        for field in ('profit_entries', 'wallet_profits', 'wallet_profit_total'):
            p.refresh_from_db()
            del p.statement[field]
            self.assertEqual(inspect_close(self.pool, p)[0], 'error')
        p.refresh_from_db()
        ids = p.statement['profit_entries']
        ids[list(ids)[0]] = ids[list(ids)[1]]
        self.assertEqual(inspect_close(self.pool, p)[0], 'error')
        p.refresh_from_db()
        p.statement['investors'][next(iter(ids))]['wallet_profit'] = '1.00'
        self.assertEqual(inspect_close(self.pool, p)[0], 'error')

    def test_rollback_for_incorrect_credit(self):
        from . import wallet_distribution
        original = WalletTransaction.objects.count()

        def wrong(wallet, amount, *args, **kwargs):
            return credit_wallet(wallet, amount + D('.01'), *args, **kwargs)

        with patch.object(wallet_distribution, 'credit_wallet', side_effect=wrong), self.assertRaises(Mismatch):
            self.close()
        self.pool.refresh_from_db()
        self.assertEqual((self.pool.next_period, self.pool.equity), (2, 16000))
        self.assertFalse(self.pool.periods.filter(number=2).exists())
        self.assertEqual(WalletTransaction.objects.count(), original)
        self.close()

    def test_insufficient_free_cash(self):
        with self.assertRaisesRegex(ValueError, 'efectivo libre'):
            self.close(17600, 16001)
        self.assertFalse(self.pool.periods.filter(number=2).exists())

    def test_duplicate_credit_with_balanced_wallet_fails_review(self):
        p = self.close()
        tx = WalletTransaction.objects.get(pk=next(iter(p.statement["profit_entries"].values())))
        credit_wallet(tx.wallet_id, tx.amount, tx.tx_type, note=tx.note, initiated_by=p.approved_by)
        self.assertTrue(reconcile_wallet(tx.wallet_id)['ok'])
        self.assertEqual(inspect_close(self.pool, p)[0], 'error')
