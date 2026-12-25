"""Read-only readiness counts for the access policy. No names, accounts or tokens."""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from simulator.models import TOTPDevice
from simulator.staff_access import FIRST, FINAL, OPS, enforced, financial_roles
from simulator.permission_levels import is_ops_admin, is_owner_root


def summary():
    people = get_user_model().objects.filter(is_active=True, is_staff=True).only(
        "id", "is_active", "is_staff", "is_superuser")
    rows = dict(active=0, privileged=0, pending_2fa=0, combined=0, ops=0, ready_owner=0)
    first, final = set(), set()
    for person in people.iterator():
        uid = person.pk
        roles = financial_roles(uid)
        active_mfa = TOTPDevice.objects.filter(user_id=uid, confirmed=True).exists()
        rows["active"] += 1
        rows["privileged"] += int(person.is_superuser)
        rows["pending_2fa"] += int(not active_mfa)
        rows["combined"] += int(len(roles) > 1)
        rows["ops"] += int(is_ops_admin(person) or person.has_perm("simulator." + OPS))
        rows["ready_owner"] += int(is_owner_root(person) and active_mfa)
        if active_mfa and (person.is_superuser or roles == {FIRST}):
            first.add(uid)
        if active_mfa and (person.is_superuser or roles == {FINAL}):
            final.add(uid)
    rows["two_signers"] = bool(first and final and len(first | final) > 1)
    rows["enforced"] = enforced()
    return rows


class Command(BaseCommand):
    help = "Verifica política de personal y muestra solo cantidades. No asigna permisos."

    def add_arguments(self, parser):
        parser.add_argument("--require-ready", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        import json
        result = summary()
        self.stdout.write(json.dumps(result, sort_keys=True))
        if options["require_ready"] and (not result["enforced"] or not result["ready_owner"]
              or not result["two_signers"] or result["pending_2fa"] or result["combined"]):
            raise CommandError("Revisar segundo factor, funciones incompatibles o firmantes distintos.")
