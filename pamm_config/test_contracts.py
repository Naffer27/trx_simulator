from simulator.tests.staff_session import staff_session
from django.contrib.auth.models import Permission
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse

from simulator.models import OwnerRoot
from simulator.pamm_demo_views import OPS_PREVIEW_GROUP


@override_settings(PAMM_ENABLED=False, INTERACTIVE_SESSION_ENABLED=False)
class ContractPortalTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user("ADMIN2", is_staff=True)
        OwnerRoot.objects.create(user=self.owner)
        self.reader = users.create_user("ops", is_staff=True)
        self.reader.groups.add(Group.objects.create(name=OPS_PREVIEW_GROUP))
        self.editor = reverse("admin:pamm_contracts")
        self.reports = reverse("simulator:pamm_reparto_cierres")

    @patch("simulator.pamm_staff_portal.trial")
    def test_owner_menu_ops_read_only_and_customer_denied(self, trial):
        staff_session(self.client, self.owner)
        self.assertContains(self.client.get(reverse("admin:index")), self.editor)
        trial.return_value = ({"selection": {"trader": "2", "cuenta": "1"}}, 200)
        self.assertRedirects(self.client.get(self.editor), self.editor + "?trader=2&cuenta=1",
                             fetch_redirect_response=False)
        self.reader.user_permissions.add(Permission.objects.get(codename="can_view_ops", content_type__app_label="simulator"))
        staff_session(self.client, self.reader)
        trial.reset_mock()
        self.assertEqual(self.client.post(self.editor, {"action": "contrato"}).status_code, 403)
        self.assertEqual(self.client.post(self.reports, {}).status_code, 405)
        trial.assert_not_called()
        trial.return_value = ({"rows": [], "page": 1, "pages": 1}, 200)
        self.assertContains(self.client.get(self.reports), "Aún no hay cierres firmados")
        trial.assert_called_once_with("reports", {"pagina": "1"})
        self.client.force_login(get_user_model().objects.create_user("cliente"))
        for url in (self.editor, self.reports):
            self.assertIn(self.client.get(url).status_code, (302, 403))
