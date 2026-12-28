"""Corporate navigation tests use fabricated users and no external services."""
from unittest.mock import patch

from django.test import TestCase, Client, override_settings
from django.urls import reverse

from simulator import broker_audit as audit
from simulator.models import (BrokerAuditEvent, OwnerRoot, PartnerPolicyVersion as Version,
                              StaffAccessEvent, TOTPDevice)
from simulator.partner_center import _identity
from simulator.tests.factories import make_user
from simulator.tests.test_owner_finance import signed


MODULES = {
    "owner_finance": "Dirección Financiera",
    "partner_dashboard": "Panel de Socios",
    "partner_access": "Socios y Permisos",
    "partner_history": "Historial de Accesos",
    "partner_roles": "Configuración de Roles",
}


def url(key):
    return reverse("simulator:" + key)


@override_settings(STAFF_ACCESS_ENFORCED=True, TOTP_STAFF_REQUIRED=True)
class CorporateHome(TestCase):
    def setUp(self):
        self.index = reverse("admin:index")
        self.owner = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner, established_by="test")
        signed(self.client, self.owner)

    def test_index_before_every_other_section(self):
        response = self.client.get(self.index)
        self.assertContains(response, 'id="direccion-corporativa"', count=1)
        text = response.content.decode()
        top = text.split('id="direccion-corporativa"', 1)[1].split("</nav>", 1)[0]
        self.assertLess(text.index('id="direccion-corporativa"'), text.index('id="content-main"'))
        self.assertEqual([m["name"] for m in response.context["corporate_links"]], list(MODULES.values()))
        self.assertEqual(top.count('<a href='), 5)
        for name, label in MODULES.items():
            self.assertIn('href="' + url(name) + '"', top)
            self.assertIn(label, top)
        self.assertIn("BROKER BUSINESS", text)
        self.assertIn('id="recent-actions-module"', text)

    def test_sidebar_before_all_apps(self):
        response = self.client.get(reverse("admin:simulator_brokerrevenuesnapshot_changelist"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["available_apps"][0]["app_label"], "mb_corporate")
        sidebar = response.content.decode().split('id="nav-sidebar"')[1].split("</nav>", 1)[0]
        self.assertLess(sidebar.index("Dirección Corporativa"), sidebar.index("BROKER BUSINESS"))
        for name in MODULES:
            self.assertIn(url(name), sidebar)
        self.assertContains(response, reverse("admin:brokerrevsnap_control"))

    def test_all_five_links_and_return(self):
        for name in MODULES:
            with self.subTest(name=name):
                response = self.client.get(url(name))
                self.assertContains(response, self.index + "#direccion-corporativa")
                self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertFalse(Version.objects.exists())

    def test_role_editor_separate_and_preview_only(self):
        target = url("partner_roles")
        with patch("simulator.partner_center._eligible", side_effect=AssertionError):
            page = self.client.get(target)
        self.assertContains(page, "Revisar rol")
        self.assertNotContains(page, "Permisos individuales")
        self.assertNotContains(self.client.get(url("partner_access")), "Revisar rol")
        preview = self.client.post(url("partner_access"), {
            "action": "role", "reason": "Ejemplo", "target": "", "revision": "0",
            "name": "Lectura", "codes": ["book_a_real", "book_b_demo"],
        })
        self.assertContains(preview, "Confirmar cambio")
        self.assertFalse(Version.objects.exists())
        self.assertEqual(self.client.get(target + "?role=missing").status_code, 400)

    def test_anonymous_and_unverified(self):
        for name in MODULES:
            self.assertEqual(Client().get(url(name)).status_code, 302)
        unsigned = Client()
        unsigned.force_login(self.owner)
        for path in [self.index, *map(url, MODULES)]:
            self.assertNotEqual(unsigned.get(path).status_code, 200)

    def test_another_superuser_has_no_owner_shortcut(self):
        signed(self.client, make_user(is_staff=True, is_superuser=True))
        self.assertNotContains(self.client.get(self.index), "Dirección Corporativa")
        for name in MODULES:
            self.assertEqual(self.client.get(url(name)).status_code, 403)

    def test_staff_without_roles_and_with_grant_then_revocation(self):
        user = make_user(is_staff=True)
        signed(self.client, user)
        self.assertNotContains(self.client.get(self.index), "Dirección Corporativa")
        self.assertEqual(self.client.get(url("partner_dashboard")).status_code, 403)
        config = {"roles": {}, "members": {str(user.pk): {"identity": _identity(user),
                  "roles": [], "allow": ["book_b_demo"], "deny": []}}}
        Version.objects.create(config=config, actor_id=self.owner.pk, summary="Prueba", reason="Prueba")
        page = self.client.get(self.index)
        self.assertContains(page, "Panel de Socios")
        for name in MODULES:
            if name != "partner_dashboard":
                self.assertNotContains(page, url(name))
                self.assertEqual(self.client.get(url(name)).status_code, 403)
        self.assertContains(self.client.get(url("partner_dashboard")), "Libro B")
        self.assertEqual(self.client.get(url("partner_dashboard") + "?scope=real").status_code, 403)
        config["members"] = {}
        Version.objects.create(config=config, actor_id=self.owner.pk, summary="Retirar", reason="Prueba")
        self.assertNotContains(self.client.get(self.index), "Dirección Corporativa")
        self.assertFalse(user.user_permissions.exists() or user.groups.exists())

    def test_popup_unchanged(self):
        self.assertNotContains(self.client.get(self.index, {"_popup": 1}), "Dirección Corporativa")

    def test_no_credential_data_in_history(self):
        for code in (audit.EV_ADMIN_SITE_LOGIN_SUCCESS, audit.EV_ADMIN_SITE_LOGIN_FAILED, "unrelated"):
            BrokerAuditEvent.objects.create(
                event_type=code, category=audit.Category.AUTHENTICATION, actor_type=audit.ActorType.STAFF,
                severity=audit.Severity.WARNING, user=self.owner, description="Nombre privado",
                metadata={"ip": "192.0.2.24", "username_attempted": "usuario_oculto"})
        page = self.client.get(url("partner_history"))
        self.assertContains(page, "Credenciales aceptadas")
        self.assertContains(page, "Intento fallido")
        self.assertEqual(page.context["page"].paginator.count, 2)
        for private in ("Nombre privado", "192.0.2.24", "usuario_oculto", "unrelated"):
            self.assertNotContains(page, private)

    def test_no_new_audit_rights(self):
        with patch("simulator.admin.BrokerAuditEventAdmin.has_view_permission", return_value=False):
            page = self.client.get(url("partner_history"))
            self.assertNotContains(page, "Inicio de sesión en Admin")
            self.assertEqual(self.client.get(url("partner_history"), {"tab": "admin"}).status_code, 403)

    def test_history_pagination_no_policy_dump(self):
        for i in range(26):
            Version.objects.create(actor_id=self.owner.pk, summary="Evento-" + str(i), reason="Ensayo",
                                   config={"roles": {}, "members": {}, "private": "NeverShow"})
        page = self.client.get(url("partner_history"), {"tab": "socios"})
        self.assertContains(page, "Evento-25")
        self.assertNotContains(page, "NeverShow")
        self.assertContains(page, "Siguiente")
        older = self.client.get(url("partner_history"), {"tab": "socios", "page": 2})
        self.assertContains(older, "Evento-0")
        self.assertNotContains(older, "Evento-25")

    def test_consultation_writes_no_permissions(self):
        before = StaffAccessEvent.objects.count()
        for name in ("partner_history", "partner_roles"):
            self.assertEqual(self.client.post(url(name), {}).status_code, 405)
        self.assertEqual(self.client.get(url("partner_history"), {"tab": "bad"}).status_code, 400)
        self.assertEqual(before, StaffAccessEvent.objects.count())
        self.assertFalse(Version.objects.exists())
        self.assertEqual(OwnerRoot.objects.get().user, self.owner)

    def test_device_required_even_if_enforcement_disabled(self):
        TOTPDevice.objects.filter(user=self.owner).update(confirmed=False)
        with override_settings(STAFF_ACCESS_ENFORCED=False, TOTP_STAFF_REQUIRED=False,
                               TOTP_ADMIN_TREASURY_REQUIRED=False):
            self.assertNotContains(self.client.get(self.index), "Dirección Corporativa")
            for name in MODULES:
                self.assertEqual(self.client.get(url(name)).status_code, 403)
