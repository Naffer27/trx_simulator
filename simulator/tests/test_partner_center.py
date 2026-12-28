from unittest.mock import patch

from django.test import TestCase, override_settings, Client
from django.urls import reverse

from simulator.models import (OwnerRoot, PartnerPolicyVersion as Version,
                              RoutingDecision, StaffAccessEvent, TOTPDevice)
from simulator.partner_reports import LABELS
from simulator.tests.factories import make_user, make_account
from simulator.tests.test_owner_finance import signed, closed
from simulator.tests.test_staff_2fa_enforcement import _set_2fa_verified


@override_settings(STAFF_ACCESS_ENFORCED=True, TOTP_STAFF_REQUIRED=True)
class PartnerTests(TestCase):
    def setUp(self):
        self.owner = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner, established_by="test")
        self.user = make_user(is_staff=True)
        self.second = Client()
        signed(self.client, self.owner)
        signed(self.second, self.user)
        self.manage = reverse("simulator:partner_access")
        self.view = reverse("simulator:partner_dashboard")

    def submit(self, data, preview=False, invalid=False):
        rev = Version.objects.order_by("-pk").values_list("pk", flat=True).first() or 0
        response = self.client.post(self.manage, dict(data, revision=rev, reason="Prueba de permisos"))
        if invalid:
            self.assertEqual(response.status_code, 400)
            return
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Version.objects.filter(pk__gt=rev).exists())
        token = response.context["review"]
        if preview:
            return token
        result = self.client.post(self.manage, {"review": token, "accept": "yes"})
        self.assertRedirects(result, self.manage, fetch_redirect_response=False)

    def role(self, name="Socios", codes=("book_a_real", "book_b_real")):
        self.submit(dict(action="role", name=name, codes=codes))
        return next(k for k, r in Version.objects.latest("pk").config["roles"].items() if r["name"] == name)

    def member(self, roles=(), **changes):
        data = dict.fromkeys(LABELS, "inherit")
        data.update(action="member", target=str(self.user.pk), roles=roles)
        data.update(changes)
        return data

    def test_initial(self):
        self.assertContains(self.client.get(self.manage), "Sin asignaciones")
        self.assertEqual(self.second.get(self.view).status_code, 403)
        self.assertEqual(self.second.get(self.manage).status_code, 403)
        self.assertFalse(Version.objects.exists())
        self.assertEqual(Client().get(self.manage).status_code, 302)
        self.assertEqual(Client().get(self.view).status_code, 302)

    def test_superuser_is_not_owner(self):
        other = Client()
        signed(other, make_user(is_staff=True, is_superuser=True))
        for path in (self.manage, self.view, reverse("simulator:owner_finance")):
            self.assertEqual(other.get(path).status_code, 403)

    def test_owner_navigation(self):
        self.assertContains(self.client.get(reverse("simulator:owner_finance")), self.manage)
        self.assertContains(self.client.get(self.manage, {"member": self.user.pk}), "Heredar")
        for scope in ("demo", "real", "general"):
            page = self.client.get(self.view, {"scope": scope})
            self.assertContains(page, "Solo consulta")
            self.assertIn("no-store", page.headers["Cache-Control"])

    def test_eligible_only(self):
        for usr in (self.owner, make_user(is_staff=True), make_user()):
            self.submit(self.member(target=str(usr.pk)), invalid=True)
        self.assertFalse(Version.objects.exists())

    def test_role_preview_and_edit(self):
        role = self.role()
        self.submit(self.member([role]))
        self.assertContains(self.second.get(self.view), "Libro B")
        self.assertNotContains(self.second.get(self.view), "Resultado financiero")
        self.assertEqual(self.second.get(self.view, {"scope": "demo"}).status_code, 403)
        self.assertEqual(self.second.get(self.view, {"scope": "general"}).status_code, 403)
        self.assertEqual(self.second.get(reverse("simulator:owner_finance")).status_code, 403)
        self.assertContains(self.client.get(self.manage, {"role": role}), "Revisar eliminación")
        self.submit(dict(action="role", target=role, name="Socios", codes=["book_a_real"]))
        self.assertNotContains(self.second.get(self.view), "Libro B")
        self.assertEqual(Version.objects.count(), 3)

    def test_multiple_roles_denial_and_individual_grant(self):
        a, b = self.role(), self.role("Otro", ["book_b_real", "ib"])
        self.submit(self.member([a, b], book_b_real="deny", book_b_demo="allow"))
        self.assertContains(self.second.get(self.view), "Libro A")
        self.assertNotContains(self.second.get(self.view), "Libro B")
        self.assertContains(self.second.get(self.view, {"scope": "demo"}), "Libro B")
        self.assertContains(self.second.get(self.view, {"scope": "general"}), "Afiliados")
        self.assertEqual(self.second.get(self.view + "?scope=real&scope=demo").status_code, 403)
        self.assertFalse(self.user.groups.exists() or self.user.user_permissions.exists())

    def test_revoke_and_delete_role(self):
        role = self.role()
        self.submit(self.member([role]))
        self.submit(dict(action="delete", target=role), invalid=True)
        self.submit(dict(action="revoke", target=str(self.user.pk)))
        self.assertEqual(self.second.get(self.view).status_code, 403)
        self.submit(dict(action="delete", target=role))
        self.assertEqual(Version.objects.latest("pk").config, {"roles": {}, "members": {}})

    def test_only_demo_routes(self):
        for kind in ("DEMO", "ECN", "ECN"):
            account = make_account(account_type=kind)
            for book in ("INTERNAL", "EXTERNAL"):
                RoutingDecision.objects.create(book=book, reason_code="test", account=account)
        self.submit(self.member(book_a_demo="allow", book_b_demo="allow"))
        with patch("simulator.partner_reports.owner_finance.report", side_effect=AssertionError):
            page = self.second.get(self.view)
        self.assertEqual(page.context["scope"], "demo")
        self.assertEqual([x["values"][0][1] for x in page.context["cards"]], [1, 1])
        self.assertContains(page, "sin confirmar")
        self.assertEqual(self.second.get(self.view, {"scope": "real"}).status_code, 403)

    def test_only_aggregate_finance(self):
        closed(make_account(account_type="ECN"), "71.23")
        self.submit(self.member(finance_real="allow"))
        page = self.second.get(self.view)
        self.assertContains(page, "$71.23")
        self.assertNotContains(page, "Libro B")
        self.assertNotContains(page, self.manage)
        self.assertEqual(self.second.post(self.view, {}).status_code, 405)

    def test_missing_device_and_stale_session(self):
        self.submit(self.member(ib="allow"))
        self.second = Client()  # A separate browser with no verified second factor.
        self.second.force_login(self.user)
        self.assertNotEqual(self.second.get(self.view).status_code, 200)
        _set_2fa_verified(self.second)
        self.assertEqual(self.second.get(self.view).status_code, 200)
        TOTPDevice.objects.filter(user=self.user).update(confirmed=False)
        self.assertNotEqual(self.second.get(self.view).status_code, 200)

    def test_changes_to_staff_suspend_old_grants(self):
        self.submit(self.member(crm="allow"))
        StaffAccessEvent.objects.create(subject_id=self.user.pk, source="test")
        self.second.force_login(self.user)
        _set_2fa_verified(self.second)
        self.assertEqual(self.second.get(self.view).status_code, 403)

    def test_invalid_choices(self):
        for payload in [self.member(["fake"]), self.member(ib="edit"), self.member(is_superuser=True),
                        dict(action="role", name="Test", codes=["withdraw.approve"]), dict(action="bad")]:
            self.submit(payload, invalid=True)
        self.role()
        self.submit(dict(action="role", name="socios"), invalid=True)
        self.assertEqual(Version.objects.count(), 1)

    def test_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        _set_2fa_verified(client)
        self.assertEqual(client.post(self.manage, self.member()).status_code, 403)

    def test_tampering_and_replay(self):
        token = self.submit(self.member(book_a_demo="allow"), preview=True)
        self.assertFalse(Version.objects.exists())
        data = dict(review=token, accept="yes")
        self.assertEqual(self.second.post(self.manage, data).status_code, 403)
        self.assertEqual(self.client.post(self.manage, {"review": token}).status_code, 400)
        self.assertEqual(self.client.post(self.manage, dict(data, review=token + "x")).status_code, 400)
        self.assertEqual(self.client.post(self.manage, data).status_code, 302)
        self.assertEqual(self.client.post(self.manage, data).status_code, 400)
        self.assertEqual(Version.objects.count(), 1)

    def test_staff_changed_since_review(self):
        token = self.submit(self.member(ib="allow"), preview=True)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertEqual(self.client.post(self.manage, dict(review=token, accept="yes")).status_code, 400)
        self.assertFalse(Version.objects.exists())

    def test_expired_confirmation(self):
        with patch("django.core.signing.time.time", return_value=1000000000):
            token = self.submit(self.member(ib="allow"), preview=True)
        self.assertEqual(self.client.post(self.manage, dict(review=token, accept="yes")).status_code, 400)
        self.assertFalse(Version.objects.exists())

    def test_one_role_three_staff_and_owner(self):
        role = self.role()
        others = [(self.user, self.second)]
        for _ in range(2):
            user, browser = make_user(is_staff=True), Client()
            signed(browser, user)
            others.append((user, browser))
        for user, browser in others:
            self.submit(self.member([role], target=str(user.pk)))
            self.assertContains(browser.get(self.view), "Libro A")
            self.assertContains(browser.get(self.view), "Libro B")
        self.submit(self.member([role], book_b_real="deny"))
        self.assertNotContains(self.second.get(self.view), "Libro B")
        for browser in [self.client, others[1][1], others[2][1]]:
            self.assertContains(browser.get(self.view), "Libro B")
        self.assertContains(self.client.get(self.manage), "Accesos configurados · 3")

    def test_old_preview_rejected_after_role_change(self):
        rid = self.role()
        token = self.submit(self.member([rid]), preview=True)
        self.submit(dict(action="role", target=rid, name="Nuevo", codes=["kyc"]))
        result = self.client.post(self.manage, dict(review=token, accept="yes"))
        self.assertEqual(result.status_code, 400)
        self.assertEqual(self.second.get(self.view).status_code, 403)
