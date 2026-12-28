"""Policy tests use temporary databases, all actors fictitious and no orders."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from django.contrib import admin
from django.db import DatabaseError, IntegrityError, connection, connections, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from simulator import pamm_execution as engine
from simulator.models import (OpsAdminProfile, OwnerRoot, PartnerPolicyVersion, TradingAccount,
                              BrokerLedger, StaffAccessEvent, TOTPDevice)
from simulator.tests.factories import make_user
from simulator.tests.test_owner_finance import signed
from .models import RealBookEvent as Event
from .real_books import approved_mode


def setup_pair(case):
    case.owner = make_user(is_staff=True)
    case.ops = make_user(is_staff=True)
    OwnerRoot.objects.create(user=case.owner)
    OpsAdminProfile.objects.create(user=case.ops, assigned_by=case.owner)
    case.second = Client()
    signed(case.client, case.owner)
    signed(case.second, case.ops)
    case.url = reverse("admin:pamm_real_books")


def payload(rev=0, action="propose", mode="PAUSE"):
    return dict(revision=rev, action=action, mode=mode, reason="Prueba aislada", confirm="yes")


@override_settings(TOTP_STAFF_REQUIRED=True, STAFF_ACCESS_ENFORCED=True)
class PolicyTests(TestCase):
    def setUp(self):
        setup_pair(self)

    def propose(self, rev=0, mode="PAUSE"):
        self.assertRedirects(self.client.post(self.url, payload(rev, "propose", mode)), self.url)
        self.assertContains(self.second.get(self.url), "Aprobar con segunda firma")

    def test_owner_navigation_defaults_without_writing(self):
        self.assertContains(self.client.get(reverse("admin:index")), self.url)
        self.assertContains(self.second.get(reverse("admin:index")), self.url)
        self.assertNotContains(self.second.get(reverse("admin:index")), reverse("admin:pamm_trial_history"))
        res = self.client.get(self.url)
        for label in ("Solo Libro A", "Libro B", "Híbrido", "LP sin conectar", "Proponer pausa"):
            self.assertContains(res, label)
        self.assertContains(res, "Desactivado", count=2)
        self.assertNotContains(res, 'value="B"')
        self.assertNotIn(Event, admin.site._registry)
        self.assertFalse(Event.objects.exists())
        self.assertEqual(approved_mode(), "A")
        self.assertIn("no-store", res["Cache-Control"])

    def test_staff_and_superuser_cannot_obtain_the_role(self):
        self.assertEqual(Client().get(self.url).status_code, 302)
        for root in (True, False):
            other = Client()
            signed(other, make_user(is_staff=True, is_superuser=root))
            self.assertEqual(other.get(self.url).status_code, 403)
            self.assertEqual(other.post(self.url, payload()).status_code, 403)
            self.assertNotContains(other.get(reverse("admin:index")), self.url)
        self.assertFalse(Event.objects.exists())

    def test_unverified_and_csrf(self):
        c = Client()
        c.force_login(self.owner)
        self.assertIn(c.get(self.url).status_code, (302, 403))
        csrf = Client(enforce_csrf_checks=True)
        csrf.cookies.update(self.client.cookies)
        self.assertEqual(csrf.post(self.url, payload()).status_code, 403)
        self.assertEqual(self.client.put(self.url, data="").status_code, 405)
        self.assertFalse(Event.objects.exists())

    def test_two_distinct_signatures_and_reversible_pause(self):
        self.assertEqual(self.second.post(self.url, payload()).status_code, 403)
        self.propose()
        self.assertEqual(engine.real_opening_book(), "A")
        self.assertEqual(self.client.post(self.url, payload(1, "approve")).status_code, 403)
        self.assertRedirects(self.second.post(self.url, payload(1, "approve")), self.url)
        self.assertEqual(approved_mode(), "PAUSE")
        with self.assertRaises(engine.PammExecutionUnavailable):
            engine.real_opening_book()
        with self.assertRaisesRegex(engine.PammExecutionUnavailable, "pausa"):
            engine.get_pamm_a_book_adapter().submit_market_order(None)
        self.propose(2, "A")
        self.assertEqual(approved_mode(), "PAUSE")
        self.assertRedirects(self.second.post(self.url, payload(3, "approve", "A")), self.url)
        self.assertEqual(engine.real_opening_book(), "A")
        self.assertEqual(Event.objects.count(), 4)
        for model in (PartnerPolicyVersion, TradingAccount, BrokerLedger):
            self.assertFalse(model.objects.exists())

    def test_no_internal_fallback_or_live_adapter(self):
        with patch("simulator.pamm_execution.order_reports") as submit:
            for book in ("B", "H", "HYBRID", "A/B", "", None):
                with self.assertRaises(engine.PammExecutionUnavailable):
                    engine.real_opening_book(book)
            with self.assertRaisesRegex(engine.PammExecutionUnavailable, "conectado"):
                engine.get_pamm_a_book_adapter().submit_market_order(None)
            submit.assert_not_called()
        with patch("pamm_config.real_books.approved_mode", side_effect=DatabaseError):
            with self.assertRaises(engine.PammExecutionUnavailable):
                engine.real_opening_book()

    def test_tampered_fields_and_duplicates_are_rejected(self):
        for fields in ({"mode": "B"}, {"mode": "HYBRID"}, {"mode": "A"},
                       {"mode": ["B", "PAUSE"]}, {"reason": " "}, {"confirm": "no"},
                       {"provider": "internal"}, {"action": "publish"}, {"revision": "1"}):
            self.assertEqual(self.client.post(self.url, dict(payload(), **fields)).status_code, 400)
        self.assertFalse(Event.objects.exists())
        for mode in ("B", "MIX"):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Event.objects.create(revision=1, action="approve", actor_id=self.ops.pk,
                                     staff_revision=0, mode=mode, reason="inválido")

    def test_rejection_withdrawal_and_stale_signatures(self):
        self.propose()
        self.assertEqual(self.client.post(self.url, payload()).status_code, 400)
        self.assertEqual(self.second.post(self.url, payload(1, "approve", "A")).status_code, 400)
        self.assertRedirects(self.client.post(self.url, payload(1, "withdraw")), self.url)
        self.propose(2)
        self.assertEqual(self.second.post(self.url, payload(1, "approve")).status_code, 400)
        self.assertRedirects(self.second.post(self.url, payload(3, "reject")), self.url)
        self.assertEqual(approved_mode(), "A")
        self.assertEqual(self.second.post(self.url, payload(4, "approve")).status_code, 400)
        original = Event.objects.first()
        with self.assertRaises(ValueError):
            original.save()
        with self.assertRaises(ValueError):
            original.delete()

    def test_revoked_first_signature(self):
        self.propose()
        TOTPDevice.objects.filter(user=self.owner).update(confirmed=False)
        self.assertEqual(self.second.post(self.url, payload(1, "approve")).status_code, 400)
        self.assertEqual(approved_mode(), "A")

    def test_stale_owner_permission(self):
        self.propose()
        StaffAccessEvent.objects.create(subject_id=self.owner.pk, source="test")
        self.assertEqual(self.second.post(self.url, payload(1, "approve")).status_code, 400)
        self.assertEqual(approved_mode(), "A")

    def test_revoked_ops_cannot_approve(self):
        self.propose()
        OpsAdminProfile.objects.filter(user=self.ops).delete()
        self.assertEqual(self.second.post(self.url, payload(1, "approve")).status_code, 403)
        self.assertEqual(approved_mode(), "A")


@override_settings(TOTP_STAFF_REQUIRED=True, STAFF_ACCESS_ENFORCED=True)
class ConcurrentPolicy(TransactionTestCase):
    def test_only_one_final_decision(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL")
        setup_pair(self)
        self.assertEqual(self.client.post(self.url, payload()).status_code, 302)
        barrier = Barrier(2, timeout=12)
        def submit(action):
            browser = Client()
            browser.cookies.update(self.second.cookies)
            try:
                barrier.wait()
                return browser.post(self.url, payload(1, action)).status_code
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sorted(workers.map(submit, ("approve", "reject"))), [302, 400])
        self.assertEqual(Event.objects.count(), 2)
        self.assertEqual(approved_mode(), "PAUSE" if Event.objects.get(pk=2).action == "approve" else "A")
