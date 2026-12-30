from simulator.tests.staff_session import staff_session
from decimal import Decimal

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from simulator.models import BrokerLedger, OwnerRoot, Wallet, WalletTransaction
from .models import StrategyDraft


@override_settings(PAMM_ENABLED=False, INTERACTIVE_SESSION_ENABLED=False)
class DraftAdminTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user("titular", is_staff=True)
        OwnerRoot.objects.create(user=self.owner)
        self.master = users.create_user("gestor")
        self.a = users.create_user("ana")
        self.b = users.create_user("bruno")
        self.other = users.create_superuser("otro-admin")
        self.index = reverse("admin:index")
        self.list = reverse("admin:pamm_config_strategydraft_changelist")
        self.add = reverse("admin:pamm_config_strategydraft_add")
        self.trials = reverse("admin:pamm_trial_history")
        self.data = dict(strategy="atlas", master=self.master.pk, clients=[self.a.pk],
                         success_fee="20.00", master_share="75", contract="Contrato de prueba",
                         expected_revision="0", _save="Guardar")
        staff_session(self.client, self.owner)

    def test_owner_can_prepare_and_reopen_without_changing_money_or_roles(self):
        start = self.client.get(self.index)
        self.assertContains(start, self.list)
        self.assertContains(start, self.trials)
        self.assertNotContains(start, reverse("simulator:pamm_ensayos_titular"))
        self.assertContains(self.client.get(self.add), "Clientes previstos")
        self.assertRedirects(self.client.post(self.add, self.data), self.list)
        draft = StrategyDraft.objects.get()
        self.assertEqual(draft.master, self.master)
        self.assertEqual(list(draft.clients.all()), [self.a])
        self.assertEqual(draft.broker_share, Decimal("25"))
        change = reverse("admin:pamm_config_strategydraft_change", args=[draft.pk])
        self.assertContains(self.client.get(change), "Contrato de prueba")
        update = dict(self.data, master=self.a.pk, master_share="60.25",
                      success_fee="15", clients=[self.b.pk], expected_revision=1)
        self.assertRedirects(self.client.post(change, update), self.list)
        self.assertContains(self.client.post(change, update), "cambió en otra sesión")
        draft.refresh_from_db()
        self.assertEqual((draft.master, draft.broker_share, draft.revision), (self.a, Decimal("39.75"), 2))
        self.assertEqual(list(draft.clients.all()), [self.b])
        self.assertEqual(LogEntry.objects.filter(user=self.owner, content_type__app_label="pamm_config").count(), 2)
        for model in (Wallet, WalletTransaction, BrokerLedger):
            self.assertFalse(model.objects.exists())
        for user in (self.a, self.b, self.master):
            self.assertFalse(user.groups.exists())
        self.assertEqual(self.client.get("/pamm/").status_code, 404)

    def test_owner_history_uses_native_admin(self):
        response = self.client.get(self.trials)
        self.assertTemplateUsed(response, "admin/base_site.html")
        self.assertTemplateNotUsed(response, "simulator/base_app.html")
        self.assertContains(response, "Historial del VPS de pruebas")
        self.assertEqual(self.client.post(self.trials).status_code, 405)

    def test_other_users_cannot_read_or_write_even_by_direct_url(self):
        for user in (self.other, self.a):
            self.client.force_login(user)
            for path in (self.add, self.trials, self.list):
                self.assertIn(self.client.get(path).status_code, (302, 403))
            self.assertIn(self.client.post(self.add, self.data).status_code, (302, 403))
            self.assertFalse(StrategyDraft.objects.exists())
        self.client.logout()
        self.assertEqual(self.client.get(self.list).status_code, 302)

    def test_draft_requires_valid_users_and_percentages(self):
        inactive = get_user_model().objects.create_user("inactivo", is_active=False)
        for invalid in (dict(master=inactive.pk), dict(clients=[inactive.pk]),
                        dict(clients=[self.master.pk]), dict(master_share="-1"),
                        dict(success_fee="100.01"), dict(strategy="otra")):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.client.post(self.add, dict(self.data, **invalid)).status_code, 200)
                self.assertFalse(StrategyDraft.objects.exists())
        self.assertRedirects(self.client.post(self.add, dict(self.data, success_fee="0", master_share="100")), self.list)
        self.assertEqual(self.client.post(self.add, self.data).status_code, 200)
        self.assertEqual(StrategyDraft.objects.count(), 1)

    def test_csrf_required(self):
        csrf = Client(enforce_csrf_checks=True)
        staff_session(csrf, self.owner)
        self.assertEqual(csrf.post(self.add, self.data).status_code, 403)
        self.assertFalse(StrategyDraft.objects.exists())

    @override_settings(TOTP_STAFF_REQUIRED=True)
    def test_second_factor_protects_configuration_and_native_history(self):
        staff_session(self.client, self.owner, verified=False)
        for path in (self.add, self.list, self.trials):
            self.assertRedirects(self.client.get(path), reverse("simulator:totp_verify"), fetch_redirect_response=False)
        self.assertEqual(self.client.post(self.add, self.data).status_code, 403)
        self.assertFalse(StrategyDraft.objects.exists())
