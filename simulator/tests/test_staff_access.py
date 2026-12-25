"""Staff access and delegated approval using temporary fixtures only."""
import io
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied
from django.core.management import call_command, CommandError
from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse

from simulator import staff_access as policy
from simulator.management.commands.check_staff_access import summary
from simulator.models import StaffAccessEvent, WithdrawalRequest, PayoutAttempt
from simulator.tests.factories import make_user, make_wallet
from simulator.tests.test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified
from simulator.tests.test_withdrawal_second_approval import _make_pending_wr, _admin_request, _approve, _make_admin
from simulator.admin import first_approve_withdrawals
from simulator.treasury_permissions import held_treasury_codenames

SUBMIT, REVIEW = policy.TREASURY_PERMISSION_CODENAMES[:2]


def perm(code):
    return Permission.objects.get(content_type__app_label="simulator", codename=code)


def employee(*roles):
    u = make_user(is_staff=True)
    _make_totp_device(u)
    if roles:
        u.user_permissions.add(*(perm(role) for role in roles))
    return u


@override_settings(STAFF_ACCESS_ENFORCED=True)
class Roles(TestCase):
    def setUp(self):
        self.u = employee()
        self.g = Group.objects.create(name="Operadores")

    def test_permissions_created_without_grants(self):
        self.assertEqual(policy.financial_roles(self.u.pk), set())
        self.assertEqual(policy.sensitive_permissions().count(), 6)

    def test_group_only(self):
        self.g.permissions.add(perm(SUBMIT))
        self.u.groups.add(self.g)
        self.assertEqual(held_treasury_codenames(self.u), (SUBMIT,))
        self.assertEqual(policy.financial_roles(self.u.pk), {SUBMIT})

    def test_direct_and_group_do_not_accumulate(self):
        self.g.permissions.add(perm(REVIEW))
        self.u.user_permissions.add(perm(SUBMIT))
        with self.assertRaises(PermissionDenied), transaction.atomic():
            self.u.groups.add(self.g)
        self.assertEqual(policy.financial_roles(self.u.pk), {SUBMIT})

    def test_group_then_direct(self):
        self.u.groups.add(self.g)
        self.g.permissions.add(perm(REVIEW))
        with self.assertRaises(PermissionDenied), transaction.atomic():
            self.u.user_permissions.add(perm(policy.FIRST))
        self.assertEqual(policy.financial_roles(self.u.pk), {REVIEW})

    def test_change_to_existing_group_checks_members(self):
        self.u.groups.add(self.g)
        self.u.user_permissions.add(perm(policy.FIRST))
        with self.assertRaises(PermissionDenied), transaction.atomic():
            self.g.permissions.add(perm(policy.FINAL))
        self.assertFalse(self.g.permissions.exists())

    def test_identical_role_through_two_sources(self):
        self.u.user_permissions.add(perm(SUBMIT))
        self.g.permissions.add(perm(SUBMIT))
        self.g.user_set.add(self.u)
        self.u.user_permissions.clear()
        self.assertEqual(policy.financial_roles(self.u.pk), {SUBMIT})

    def test_group_cannot_hold_both_signatures(self):
        with self.assertRaises(PermissionDenied), transaction.atomic():
            self.g.permissions.add(perm(policy.FIRST),perm(policy.FINAL))
        self.assertFalse(self.g.permissions.exists())

    def test_reverse_permission_relation_is_included(self):
        self.u.groups.add(self.g)
        self.u.user_permissions.add(perm(SUBMIT))
        with self.assertRaises(PermissionDenied), transaction.atomic():
            perm(REVIEW).group_set.add(self.g)

    def test_summary_read_only(self):
        before = StaffAccessEvent.objects.count()
        output = io.StringIO()
        call_command("check_staff_access",stdout=output)
        self.assertNotIn(self.u.username, output.getvalue())
        self.assertEqual(StaffAccessEvent.objects.count(),before)
        self.assertFalse(summary()["two_signers"])
        with self.assertRaises(CommandError):
            call_command("check_staff_access",require_ready=True,stdout=io.StringIO())

    def test_strict_deployment(self):
        with override_settings(APP_ENV="staging",STAFF_ACCESS_ENFORCED=False):
            self.assertTrue(policy.enforced())
        with override_settings(APP_ENV="production",STAFF_ACCESS_ENFORCED=False):
            self.assertTrue(policy.enforced())


@override_settings(STAFF_ACCESS_ENFORCED=True, TOTP_STAFF_REQUIRED=False,
                   TOTP_ADMIN_TREASURY_REQUIRED=False)
class StaffSession(TestCase):
    def setUp(self):
        self.ops = reverse('simulator:ops_panel')
        self.admin = reverse('admin:index')

    def test_staff_without_factor_requires_enrollment(self):
        u = make_user(is_staff=True,is_superuser=True)
        self.client.force_login(u)
        for page in [self.ops,self.admin]:
            self.assertRedirects(self.client.get(page),reverse('simulator:totp_setup'),fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse('simulator:health_detail')).status_code,403)

    def test_ops_needs_verification(self):
        u = employee(policy.OPS)
        self.client.force_login(u)
        self.assertRedirects(self.client.get(self.ops),reverse("simulator:totp_verify"),fetch_redirect_response=False)

    def test_ops_does_not_follow_staff_flag(self):
        u = employee()
        self.client.force_login(u)
        _set_2fa_verified(self.client)
        self.assertEqual(self.client.get(self.ops).status_code,403)

    def test_support_and_ops_are_separate(self):
        u = employee("is_customer_support")
        self.client.force_login(u)
        _set_2fa_verified(self.client)
        self.assertEqual(self.client.get(reverse("simulator:support_panel_queue")).status_code,200)
        self.assertEqual(self.client.get(self.ops).status_code,403)

    def test_removal_during_session(self):
        u = employee(policy.OPS)
        self.client.force_login(u)
        _set_2fa_verified(self.client)
        self.assertEqual(self.client.get(self.ops).status_code,200)
        u.user_permissions.clear()
        self.assertRedirects(self.client.get(self.ops),reverse("simulator:login"),fetch_redirect_response=False)
        self.assertNotIn('_auth_user_id',self.client.session)

    def test_group_change_invalidates_active_session(self):
        u = employee()
        group = Group.objects.create(name="Ops")
        group.permissions.add(perm(policy.OPS))
        u.groups.add(group)
        self.client.force_login(u)
        _set_2fa_verified(self.client)
        group.permissions.clear()
        self.assertEqual(self.client.get(self.ops).status_code,302)
        self.assertNotIn('_auth_user_id',self.client.session)

    def test_deactivate_reactivate_does_not_restore_old_session(self):
        u = employee(policy.OPS)
        self.client.force_login(u)
        _set_2fa_verified(self.client)
        for value in [False,True]:
            u.is_active = value
            u.save(update_fields=['is_active'])
        self.client.get(self.ops)
        self.assertNotIn('_auth_user_id',self.client.session)

    def test_customer_session_unchanged(self):
        customer = make_user()
        self.client.force_login(customer)
        self.assertNotIn(policy.SESSION_KEY,self.client.session)
        self.assertFalse(StaffAccessEvent.objects.filter(subject_id=customer.pk).exists())

    def test_revoked_staff_socket(self):
        from simulator.session_security import socket_session_valid
        u = employee(policy.OPS)
        self.client.force_login(u)
        old = self.client.session
        u.is_staff = False
        u.save(update_fields=["is_staff"])
        self.assertFalse(socket_session_valid({"user":u,"session":old}))


@override_settings(STAFF_ACCESS_ENFORCED=True)
class Delegation(TestCase):
    def setUp(self):
        self.a = employee(policy.FIRST)
        self.b = employee(policy.FINAL)
        self.user = make_user()
        self.wallet = make_wallet(self.user, initial_balance=Decimal("3000"))
        self.wr = _make_pending_wr(self.user,self.wallet,"1500")
        self.rows = WithdrawalRequest.objects.filter(pk=self.wr.pk)

    def test_two_named_signers_without_superusers(self):
        self.assertTrue(summary()["two_signers"])
        self.assertEqual(summary()["privileged"],0)
        ma = _make_admin()
        first_approve_withdrawals(ma,_admin_request(self.a),self.rows)
        _approve(ma,self.b,self.wr).assert_called_once()
        self.wr.refresh_from_db()
        self.assertEqual((self.wr.first_approved_by_id,self.wr.second_approved_by_id),(self.a.pk,self.b.pk))
        self.assertEqual(PayoutAttempt.objects.filter(withdrawal_request=self.wr).count(),1)

    def test_changelist_only_own_signature(self):
        url=reverse("admin:simulator_withdrawalrequest_changelist")
        for actor,action in ((self.a,"first_approve_withdrawals"),(self.b,"approve_withdrawals")):
            self.client.force_login(actor)
            _set_2fa_verified(self.client)
            response = self.client.get(url)
            self.assertEqual(response.status_code,200)
            choices = response.context['action_form'].fields['action'].choices
            self.assertEqual([k for k,label in choices if k],[action])

    def test_first_signature_in_admin(self):
        self.client.force_login(self.a)
        _set_2fa_verified(self.client)
        with patch("simulator.luma_withdrawals.requests.post") as send:
            self.client.post(reverse('admin:simulator_withdrawalrequest_changelist'),
                {"action":"first_approve_withdrawals","_selected_action":[self.wr.pk],"index":"0"})
            send.assert_not_called()
        self.wr.refresh_from_db()
        self.assertEqual(self.wr.first_approved_by_id,self.a.pk)

    def test_no_signing_own_request(self):
        customer_wallet=make_wallet(self.a,initial_balance=Decimal("2000"))
        wr=_make_pending_wr(self.a,customer_wallet,"1500")
        first_approve_withdrawals(_make_admin(),_admin_request(self.a),WithdrawalRequest.objects.filter(pk=wr.pk))
        wr.refresh_from_db()
        self.assertIsNone(wr.first_approved_by_id)

    def test_revoked_signature_not_valid(self):
        req=_admin_request(self.a)
        self.a.user_permissions.clear()
        first_approve_withdrawals(_make_admin(),req,self.rows)
        self.wr.refresh_from_db()
        self.assertIsNone(self.wr.first_approved_by_id)


@override_settings(STAFF_ACCESS_ENFORCED=True)
class RoleSerialization(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_role_assignments_only_one_commits(self):
        member=employee()
        pair = [(Group.objects.create(name=role),perm(role)) for role in (SUBMIT,REVIEW)]
        for group,p in pair:
            group.permissions.add(p)
        gate=Barrier(2,timeout=10)
        def assign(group):
            try:
                gate.wait()
                group.user_set.add(member)
                return True
            except PermissionDenied:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(assign,[i[0] for i in pair])),1)
        self.assertEqual(len(policy.financial_roles(member.pk)),1)
