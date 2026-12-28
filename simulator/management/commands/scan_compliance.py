"""Review signals from wallet entries and declarations. Never write to the ledger."""
from collections import deque
from datetime import date, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from simulator import aml
from simulator.aml_models import ComplianceAlert as Alert, ComplianceRun, CountryRule, DueDiligence
from simulator.models import KYCProfile, WalletTransaction as Tx


def signals(start, now, count, minutes):
    # Re-read the previous window. A withdrawal row is a request, not proof of payment.
    last_wallet = None
    active = set()
    day = timedelta(days=1)
    rows = Tx.objects.filter(
        tx_type__in=(Tx.TX_DEPOSIT, Tx.TX_WITHDRAW),
        created_at__gte=start-day, created_at__lte=now,
    ).order_by("wallet_id", "created_at", "pk").values_list(
        "wallet_id", "wallet__user_id", "pk", "tx_type", "created_at")
    for wallet, user, pk, kind, when in rows.iterator(chunk_size=500):
        if wallet != last_wallet:
            last_wallet = wallet
            recent = deque(maxlen=count)
            deposit = None
        recent.append(when)
        if kind == Tx.TX_DEPOSIT:
            deposit = when
        if when < start:
            continue
        active.add(user)
        if kind == Tx.TX_WITHDRAW and deposit and when-deposit <= timedelta(minutes=minutes):
            yield user, Alert.Rule.FLOW, f"tx:{pk}"
        if len(recent) == count and when-recent[0] <= day:
            yield user, Alert.Rule.REPEATED, f"day:{timezone.localdate(when)}"

    today = timezone.localdate(now)
    policies = {rule.code: rule for rule in CountryRule.objects.all()}
    if active:
        missing = KYCProfile.objects.filter(
            user_id__in=active, status="approved", declarations__isnull=True)
        for owner, pk in missing.values_list("user_id", "pk"):
            yield owner, Alert.Rule.MISSING, f"profile:{pk}"

    newer = DueDiligence.objects.filter(profile_id=OuterRef("profile_id"), pk__gt=OuterRef("pk"))
    latest = DueDiligence.objects.filter(~Exists(newer), profile__status__in=["pending", "approved"])
    for record in latest.select_related("profile").only(
            "id", "expires", "next_check", "revision", "country", "profile__user_id").iterator(chunk_size=100):
        user = record.profile.user_id
        ref = f"declaration:{record.pk}"
        if record.expires and record.expires < today:
            yield user, Alert.Rule.EXPIRED, ref
        elif record.expires and record.expires <= today + timedelta(days=30):
            yield user, Alert.Rule.EXPIRING, ref
        if record.next_check and record.next_check <= today:
            yield user, Alert.Rule.REVIEW, f"{ref}:{record.revision}"
        policy = policies.get(record.country)
        if policy:
            birth = date.fromisoformat(aml.details(record)[0]["birth"]) if policy.min_age else None
            for rule in aml.policy_flags(record.country, birth, today, policy):
                yield user, rule, ref


class Command(BaseCommand):
    help = "Monitor de señales internas. Sin --apply solo simula. No cambia cuentas ni movimientos."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--count", type=int, default=5, help="Movimientos en 24 horas")
        parser.add_argument("--minutes", type=int, default=60, help="Ventana tras un depósito")

    @transaction.atomic
    def handle(self, *args, **options):
        apply = options["apply"]
        if not (2 <= options["count"] <= 10000 and 1 <= options["minutes"] <= 1440):
            raise CommandError("Revisa los parámetros del monitor.")
        if apply:
            ComplianceRun.objects.get_or_create(pk=1)
            run = ComplianceRun.objects.select_for_update().get(pk=1)
        else:
            run = ComplianceRun.objects.filter(pk=1).first()
        now = timezone.now()
        # Re-scan one day to absorb delayed commits. Recover the full gap after downtime.
        start = min(now, run.last_success if run and run.last_success else now) - timedelta(days=1)
        found = set(signals(start, now, options["count"], options["minutes"]))
        if apply:
            created = sum(aml.flag(*item) for item in sorted(found))
            run.last_success = now
            run.save(update_fields=["last_success"])
            transaction.on_commit(_after_compliance, robust=True)
            self.stdout.write(f"Monitor interno · alertas nuevas {created}")
        else:
            self.stdout.write(f"Simulación · señales {len(found)} · sin cambios")


def _after_compliance():
    # Separate transaction. No antifraud failure can undo AML alerts.
    import logging
    from simulator.antifraud import scan
    try:
        scan(persist=True)
    except Exception:
        logging.getLogger(__name__).error("Monitor antifraude incompleto. Revisar última ejecución.")
    try:
        from simulator.residence_notices import dispatch_due
        dispatch_due()
    except Exception:
        logging.getLogger(__name__).error("Revisar la cola de avisos de domicilio.")
    try:
        from simulator.aml_screening import periodic
        periodic()
    except Exception:
        logging.getLogger(__name__).error("Revisar la actualización de cotejos AML.")
