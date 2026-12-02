from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction
from threading import Barrier
from unittest import SkipTest
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

if not apps.is_installed("pamm_wallet"):
    raise SkipTest("Requiere el entorno aislado pamm_wallet.settings.")

from simulator.models import Deposit, Position, Trade, WalletTransaction, WithdrawalRequest
from simulator.pamm_execution import PoolValuation, PammExecutionUnavailable, get_pamm_a_book_adapter
from simulator.wallet_ledger import InsufficientFunds, reconcile_wallet
from . import services
from .models import Lot, Movement
from .rehearsal import seed

NAMES = ("inversor-a", "inversor-b", "inversor-c", "master", "operador", "revisor")


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SettlementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pool, cls.people = seed(dict.fromkeys(NAMES, "solo-ensayo"))

    def request_cash(self, name, kind, value, period=2, key=None):
        return services.request_movement(self.pool.pk, self.people[name], period, kind, value, key or uuid4())

    def close(self, number, gross, cash):
        services.prepare(self.pool.pk, self.people["operador"], number, gross, cash)
        return services.approve(self.pool.pk, self.people["revisor"], number)

    def test_income_and_full_redemption_via_http(self):
        self.assertFalse(settings.PAMM_ENABLED)
        self.assertEqual(self.pool.equity, 16000)
        client = Client(enforce_csrf_checks=True)
        def post_as(name, path, data):
            client.force_login(self.people[name])
            self.assertEqual(client.get(path).status_code, 200)
            data["csrfmiddlewaretoken"] = client.cookies[settings.CSRF_COOKIE_NAME].value
            return client.post(path, data)
        ops = "/staff/ops/pamm/"
        self.assertEqual(post_as("operador", ops, dict(action="prepare", period=2, gross=17600, free_cash=17600)).status_code, 302)
        master = self.pool.master
        self.assertFalse(master.transactions.filter(note__contains="comisión").exists())
        self.assertEqual(post_as("operador", ops, dict(action="approve", period=2)).status_code, 403)
        for _ in range(2):
            self.assertEqual(post_as("revisor", ops, dict(action="approve", period=2)).status_code, 302)
        p = self.pool.periods.get(number=2)
        self.assertEqual([Decimal(row["net"]) for row in p.statement["lots"]], [10800, 5400, 1100])
        self.assertEqual([Decimal(row["fee"]) for row in p.statement["lots"]], [200, 100, 0])
        self.assertEqual(p.fee_entry.amount, 300)
        self.assertEqual(p.fee_entry.wallet, master)
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.equity, 17300)
        self.assertEqual(master.transactions.filter(note__contains="comisión").count(), 1)
        data = dict(action="request", period=3, kind="rescate", value=100, key=uuid4())
        self.assertEqual(post_as("inversor-a", "/pamm/inversion/", data).status_code, 302)
        a = self.people["inversor-a"].wallet
        a.refresh_from_db()
        self.assertEqual(a.available_balance, 0)
        third = self.close(3, 17300, 17300)
        self.assertEqual(third.statement["withdrawals"], "10800.00")
        self.assertEqual(third.statement["equity"], "6500.00")
        a.refresh_from_db()
        self.assertEqual(a.available_balance, 10800)
        for user in self.people.values():
            self.assertTrue(reconcile_wallet(user.wallet.pk)["ok"])
        for model in (Deposit, WithdrawalRequest, Trade, Position):
            self.assertFalse(model.objects.exists())

    def test_ops_withdraw_correct_and_sign_the_reviewed_revision(self):
        self.assertFalse(settings.PAMM_ENABLED)
        maker, checker = self.people["operador"], self.people["revisor"]
        self.request_cash("inversor-c", "aporte", 540)
        self.request_cash("inversor-b", "rescate", 10)
        ledger_before = list(WalletTransaction.objects.values_list("pk", flat=True))
        units_before = list(self.pool.lots.values_list("pk", "units"))
        path = "/staff/ops/pamm/"
        client = Client(enforce_csrf_checks=True)

        def post(actor, action, **fields):
            client.force_login(actor)
            page = client.get(path)
            self.assertEqual(page.status_code, 200)
            fields.update(action=action, period=2, csrfmiddlewaretoken=client.cookies[settings.CSRF_COOKIE_NAME].value)
            return client.post(path, fields)

        self.assertEqual(post(maker, "prepare", gross=17900, free_cash=17900, revision=1).status_code, 302)
        original = self.pool.periods.get(number=2)
        self.assertContains(client.get(path), "Retirar borrador")
        reason = "Patrimonio contrastado con el parte de cierre."
        self.assertContains(post(maker, "withdraw_draft", revision=1, reason="  "), "Escribe el motivo", status_code=400)
        for _ in range(2):
            self.assertEqual(post(maker, "withdraw_draft", revision=1, reason=reason).status_code, 302)
        original.refresh_from_db()
        self.assertEqual((original.withdrawal_reason, original.withdrawn_by_id, original.gross), (reason, maker.pk, 17900))
        self.assertIsNotNone(original.withdrawn_at)
        self.assertIsNone(original.approved_at)
        correction_form = client.get(path)
        self.assertContains(correction_form, "Enviar corrección a segunda firma")
        self.assertContains(correction_form, 'name="revision" value="2"')
        self.assertContains(correction_form, reason)
        self.assertNotContains(correction_form, 'value="approve"')
        self.assertContains(post(checker, "approve", revision=1), "fue retirada", status_code=400)
        self.assertEqual(post(maker, "prepare", gross=17900, free_cash=17900, revision=1).status_code, 400)
        for _ in range(2):
            self.assertEqual(post(maker, "prepare", gross=17600, free_cash=17600, revision=2).status_code, 302)
        client.force_login(checker)
        self.assertContains(client.get(path), "Versión 2 pendiente de segunda firma")
        self.assertContains(client.get(path), 'name="revision" value="2"')
        self.assertContains(post(checker, "approve"), "fue retirada", status_code=400)
        self.assertEqual(post(maker, "approve", revision=2).status_code, 403)
        self.assertEqual(list(WalletTransaction.objects.values_list("pk", flat=True)), ledger_before)
        self.assertEqual(list(self.pool.lots.values_list("pk", "units")), units_before)
        self.assertFalse(self.pool.movements.filter(period=2, settled=True).exists())
        self.assertEqual(self.pool.periods.filter(number=2).count(), 2)
        for _ in range(2):
            self.assertEqual(post(checker, "approve", revision=2).status_code, 302)
        final = self.pool.periods.get(number=2, revision=2)
        self.assertEqual((final.gross, final.approved_by_id, final.fee_entry.amount), (17600, checker.pk, 300))
        self.assertEqual(final.statement["deposits"], "540.00")
        self.assertEqual(final.statement["withdrawals"], "540.00")
        self.assertEqual(final.statement["equity"], "17300.00")
        self.pool.refresh_from_db()
        self.assertEqual((self.pool.equity, self.pool.next_period), (17300, 3))
        self.assertEqual(self.pool.master.transactions.filter(note__contains="comisión master").count(), 1)
        self.assertEqual(post(checker, "withdraw_draft", revision=2, reason="Tardío").status_code, 400)
        self.assertContains(client.get(path), reason)
        original.refresh_from_db()
        self.assertIsNone(original.fee_entry_id)
        for actor in self.people.values():
            self.assertTrue(reconcile_wallet(actor.wallet.pk)["ok"])

    def test_withdrawals_preserve_audit_and_cutoff_across_multiple_corrections(self):
        maker, checker = self.people["operador"], self.people["revisor"]
        movement = self.request_cash("inversor-c", "aporte", 700)
        services.prepare(self.pool.pk, maker, 2, 17900, 17000)
        for user in (self.people["inversor-a"], self.people["master"]):
            with self.assertRaises(PermissionDenied):
                services.withdraw_draft(self.pool.pk, user, 2, revision=1, reason="Revisar")
        with self.settings(PAMM_ENABLED=True), self.assertRaises(PermissionDenied):
            services.withdraw_draft(self.pool.pk, maker, 2, revision=1, reason="Revisar")
        first = services.withdraw_draft(self.pool.pk, checker, 2, revision=1, reason="Primera discrepancia")
        for changed_actor, changed_reason in ((checker, "Otro motivo"), (maker, "Primera discrepancia")):
            with self.assertRaises(ValueError):
                services.withdraw_draft(self.pool.pk, changed_actor, 2, revision=1, reason=changed_reason)
        with self.assertRaises(ValueError):
            self.request_cash("inversor-b", "rescate", 20)
        with self.assertRaises(ValueError):
            services.cancel_movement(self.pool.pk, self.people["inversor-c"], movement.pk)
        self.client.force_login(self.people["inversor-c"])
        page = self.client.get("/pamm/inversion/")
        self.assertNotContains(page, "Primera discrepancia")
        self.assertNotContains(page, "Cancelar solicitud")
        services.prepare(self.pool.pk, maker, 2, 17800, 17000, revision=2)
        # A repeated click on version 1 must leave version 2 pending.
        self.assertEqual(services.withdraw_draft(self.pool.pk, checker, 2, revision=1, reason="Primera discrepancia"), first)
        second = services.withdraw_draft(self.pool.pk, maker, 2, revision=2, reason="Nuevo efectivo libre")
        services.prepare(self.pool.pk, checker, 2, 17600, 17000, revision=3)
        with self.assertRaises(PermissionDenied):
            services.approve(self.pool.pk, checker, 2, revision=3)
        with self.assertRaises(ValueError):
            services.approve(self.pool.pk, checker, 2, revision=2)
        final = services.approve(self.pool.pk, maker, 2, revision=3)
        first.refresh_from_db()
        self.assertEqual((first.withdrawn_by_id, first.withdrawal_reason), (checker.pk, "Primera discrepancia"))
        self.assertEqual((second.withdrawn_by_id, second.withdrawal_reason), (maker.pk, "Nuevo efectivo libre"))
        self.assertEqual(final.prepared_by_id, checker.pk)
        self.assertEqual(final.approved_by_id, maker.pk)
        self.assertEqual(final.statement["equity"], "18000.00")

    def test_subscription_through_investor_screen_and_scope(self):
        self.client.login(username="inversor-c", password="solo-ensayo")
        self.assertContains(self.client.get("/pamm/inversion/"), "$2.000,00")
        self.assertEqual(self.client.get("/staff/ops/pamm/").status_code, 403)
        self.assertEqual(self.client.get("/pamm/master/").status_code, 403)
        data = dict(action="request", period=2, kind="aporte", value=1100, key=uuid4(), wallet=self.pool.master_id)
        for _ in range(2):
            self.assertRedirects(self.client.post("/pamm/inversion/", data), "/pamm/inversion/")
        self.assertContains(self.client.get("/pamm/inversion/"), "$900,00")
        self.assertEqual(self.pool.movements.filter(period=2).count(), 1)
        period = self.close(2, 17600, 17600)
        self.assertEqual(period.statement["equity"], "18400.00")
        c_lot = self.pool.lots.get(wallet=self.people["inversor-c"].wallet)
        self.assertEqual(Fraction(c_lot.units), 10)
        self.assertEqual(Fraction(c_lot.high_water), 110)
        self.assertEqual(self.client.post("/pamm/inversion/", {**data, "value": "1"}).status_code, 400)
        self.assertEqual(self.client.post("/pamm/inversion/", {**data, "key": uuid4()}).status_code, 400)

    def test_reserve_cancel_insufficient_and_freeze(self):
        c = self.people["inversor-c"]
        with self.assertRaises(InsufficientFunds):
            self.request_cash("inversor-c", "aporte", 2001)
        self.assertFalse(self.pool.movements.filter(period=2).exists())
        m = self.request_cash("inversor-c", "aporte", 1100)
        with self.assertRaises(Movement.DoesNotExist):
            services.cancel_movement(self.pool.pk, self.people["inversor-a"], m.pk)
        for _ in range(2):
            services.cancel_movement(self.pool.pk, c, m.pk)
        c.wallet.refresh_from_db()
        self.assertEqual(c.wallet.available_balance, 2000)
        self.request_cash("inversor-a", "rescate", 50)
        with self.assertRaises(ValueError):
            self.request_cash("inversor-a", "rescate", 60)
        with self.assertRaisesMessage(ValueError, "efectivo libre"):
            self.close(2, 17600, 5000)
        prepared = services.prepare(self.pool.pk, self.people["operador"], 2, 17600, 5700)
        with self.assertRaises(ValueError):
            self.request_cash("inversor-c", "aporte", 1000)
        self.assertEqual(prepared.statement["withdrawals"], "5400.00")
        with self.assertRaises(PermissionDenied):
            services.approve(self.pool.pk, c, 2)

    def test_loss_recovery_and_second_subscription_high_water(self):
        self.assertEqual(self.close(2, 14400, 14400).statement["fee"], "0.00")
        self.request_cash("inversor-c", "aporte", 900, period=3)
        self.close(3, 14400, 14400)
        period = self.close(4, 17000, 17000)
        self.assertEqual(period.statement["nav"], "100")
        self.assertEqual(period.statement["fee"], "20.00")
        self.assertEqual(self.pool.lots.get(wallet=self.people["inversor-c"].wallet).units, "49/5")

    def test_failed_posting_rolls_back_all_wallet_and_lot_changes(self):
        self.request_cash("inversor-a", "rescate", 100)
        services.prepare(self.pool.pk, self.people["operador"], 2, 17600, 17600)
        before = list(Lot.objects.values_list("id", "units", "high_water"))
        tx_count = WalletTransaction.objects.count()
        original = services.credit_wallet
        def fail_fee(wallet_id, *args, **kwargs):
            if wallet_id == self.pool.master_id:
                raise RuntimeError("fallo simulado")
            return original(wallet_id, *args, **kwargs)
        with patch.object(services, "credit_wallet", side_effect=fail_fee), self.assertRaises(RuntimeError):
            services.approve(self.pool.pk, self.people["revisor"], 2)
        self.assertEqual(before, list(Lot.objects.values_list("id", "units", "high_water")))
        self.assertEqual(WalletTransaction.objects.count(), tx_count)
        result = services.approve(self.pool.pk, self.people["revisor"], 2)
        self.assertEqual(result.statement["equity"], "6500.00")

    def test_existing_wallet_drift_blocks_posting(self):
        services.prepare(self.pool.pk, self.people["operador"], 2, 17600, 17600)
        # Independently simulate an inconsistent old ledger row in this disposable database.
        WalletTransaction.objects.create(wallet=self.pool.master, amount=1, balance_after=1,
                                         tx_type=WalletTransaction.TX_CORRECTION, note="inconsistencia de prueba")
        with self.assertRaisesMessage(ValueError, "no cuadran"):
            services.approve(self.pool.pk, self.people["revisor"], 2)
        self.assertFalse(self.pool.master.transactions.filter(note__contains="comisión master").exists())
        self.assertIsNone(self.pool.periods.get(number=2).approved_at)

    def test_provider_snapshot_is_bound_to_account_period_and_currency(self):
        adapter = get_pamm_a_book_adapter()
        with self.assertRaises(PammExecutionUnavailable):
            adapter.read_pool_valuation(self.pool.execution_account, 2)
        sample = PoolValuation(self.pool.execution_account, 2, "corte-02", timezone.now(), "USD",
                               Decimal("17600"), Decimal("12000"), True)
        for invalid in (dict(currency="EUR"), dict(pool_account="otra"), dict(period=7),
                        dict(reconciled=False), dict(reference=""), dict(as_of=timezone.now()+timedelta(days=1)),
                        dict(as_of=timezone.now()-timedelta(days=1))):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                services.prepare_valuation(self.pool.pk, self.people["operador"], 2, replace(sample, **invalid))
        p = services.prepare_valuation(self.pool.pk, self.people["operador"], 2, sample)
        self.assertEqual(p.valuation_ref, "corte-02")
        self.assertEqual(p.valued_at, sample.as_of)
        services.approve(self.pool.pk, self.people["revisor"], 2)
        with self.assertRaises(ValueError):
            services.prepare_valuation(self.pool.pk, self.people["operador"], 3, replace(sample, period=3))

    def test_cent_conservation_with_fractional_units_and_multiple_vintages(self):
        self.close(2, 12800, 12800)
        # The same investor buys a second lot below the original high-water mark.
        self.request_cash("inversor-c", "aporte", "10.00", 3)
        self.close(3, 12800, 12800)
        self.close(4, 12000, 12000)
        self.request_cash("inversor-c", "aporte", "3.01", 5)
        self.close(5, 12000, 12000)
        self.request_cash("inversor-c", "rescate", "31.41", 6)
        final = self.close(6, Decimal("19000.17"), 19000)
        report = final.statement
        net = sum(Decimal(row["net"]) for row in report["lots"])
        self.assertEqual(net + Decimal(report["fee"]), Decimal(report["gross"]))
        units = sum(Fraction(lot.units) for lot in self.pool.lots.all())
        self.assertEqual(units * Fraction(report["nav"]), Fraction(report["equity"]))
        self.assertTrue(reconcile_wallet(self.people["inversor-c"].wallet.pk)["ok"])

    def test_currency_validation_zero_loss_and_environment(self):
        for amount in (0, -1, ".001", "NaN", "1e30"):
            with self.assertRaises(ValueError):
                self.request_cash("inversor-c", "aporte", amount)
        with self.settings(PAMM_ENABLED=True), self.assertRaises(PermissionDenied):
            self.request_cash("inversor-c", "aporte", 10)
        self.request_cash("inversor-a", "rescate", 100)
        result = self.close(2, 0, 0)
        self.assertEqual(result.statement["equity"], "0.00")
        self.assertFalse(self.pool.lots.exists())
        self.assertIsNone(result.fee_entry)
        self.assertIsNone(self.pool.movements.get(period=2).entry)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ConcurrentCloseTests(TransactionTestCase):
    def test_two_approvals_settle_once_on_independent_connections(self):
        pool, users = seed(dict.fromkeys(NAMES, "ensayo"))
        services.prepare(pool.pk, users["operador"], 2, 17600, 17600)
        barrier = Barrier(2)
        def confirm():
            try:
                barrier.wait(timeout=5)
                return services.approve(pool.pk, users["revisor"], 2).fee_entry_id
            finally:
                connections.close_all()
        with ThreadPoolExecutor(2) as threads:
            results = list(threads.map(lambda _: confirm(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(WalletTransaction.objects.filter(note__contains="comisión master").count(), 1)

    def test_withdraw_and_second_signature_cannot_both_succeed(self):
        pool, users = seed(dict.fromkeys(NAMES, "ensayo"))
        services.prepare(pool.pk, users["operador"], 2, 17900, 17900)
        barrier = Barrier(2)

        def act(action):
            try:
                barrier.wait(timeout=5)
                action()
                return True
            except ValueError:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as threads:
            results = list(threads.map(act, [
                lambda: services.withdraw_draft(pool.pk, users["operador"], 2, revision=1, reason="Revisar"),
                lambda: services.approve(pool.pk, users["revisor"], 2, revision=1),
            ]))
        self.assertEqual(sum(results), 1)
        draft = pool.periods.get(number=2)
        self.assertNotEqual(draft.withdrawn_at is None, draft.approved_at is None)
        self.assertEqual(draft.fee_entry_id is not None, draft.approved_at is not None)
        pool.refresh_from_db()
        self.assertEqual(pool.next_period, 3 if draft.approved_at else 2)
