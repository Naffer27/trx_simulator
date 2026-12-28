"""Review signals from wallet entries and declarations. Never write to the ledger."""
from collections import Counter
import logging
from datetime import date, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from simulator import aml
from simulator.aml_models import ComplianceAlert as Alert, ComplianceRun, CountryRule, DueDiligence
from simulator.models import KYCProfile
from simulator.aml_models import MonitorCycle
from simulator import transaction_monitor as monitor


def declarations(active, now, failed):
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
            try:
                birth = date.fromisoformat(aml.details(record)[0]["birth"]) if policy.min_age else None
            except Exception:
                # The full set of latest declarations is retried on the next cycle.
                failed.add(record.pk)
                if policy.restricted:
                    yield user, Alert.Rule.COUNTRY, ref
                continue
            for rule in aml.policy_flags(record.country, birth, today, policy):
                yield user, rule, ref


class Command(BaseCommand):
    help = "Monitor de señales internas. Sin --apply solo simula. No cambia cuentas ni movimientos."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--count", type=int, default=None, help="Movimientos en 24 horas")
        parser.add_argument("--minutes", type=int, default=None, help="Ventana tras un depósito")

    def handle(self, *args, **options):
        apply = options["apply"]
        overrides = {k:options[k] for k in ("count","minutes") if options[k] is not None}
        if not (2 <= overrides.get("count",5) <= 10000 and 1 <= overrides.get("minutes",60) <= 1440):
            raise CommandError("Revisa los parámetros del monitor.")
        with transaction.atomic():
            if apply:
                ComplianceRun.objects.get_or_create(pk=1)
                run = ComplianceRun.objects.select_for_update().get(pk=1)
            else:
                run = ComplianceRun.objects.filter(pk=1).first()
            now = timezone.now()
            current = monitor.current()
            if apply and current and overrides:
                raise CommandError("La política aprobada se modifica desde Admin.")
            start = min(now, run.last_success if run and run.last_success else now) - timedelta(days=1)
            active, failed, dry = set(), set(), set()
            results = Counter()
            for uid, rule, source, event in monitor.postings(start, now, active, overrides):
                if apply:
                    results[monitor.observe(uid,rule,source,event,now)] += 1
                else:
                    dry.add((uid,rule,source))
            signals = set(declarations(active,now,failed))
            if not apply:
                self.stdout.write(f"Simulación · señales {len(dry | signals)} · sin cambios")
                return
            new = results["created"] + sum(aml.flag(*item) for item in sorted(signals))
            run.last_success = now
            run.save(update_fields=["last_success"])
            cycle = MonitorCycle.objects.create(started=now, version=current.pk if current else 0,
                stages={"wallet":"ok","identity":"error" if failed else "ok"},
                created_count=new, reopened=results["reopened"], updated=results["updated"])
            transaction.on_commit(lambda: _after_compliance(cycle), robust=True)
        self.stdout.write(f"Monitor interno · alertas nuevas {new}")


def _after_compliance(cycle):
    from simulator.antifraud import scan
    from simulator.residence_notices import dispatch_due
    from simulator.aml_screening import periodic
    tasks = (("fraud",lambda: scan(persist=True)), ("notices",dispatch_due), ("screen",periodic))
    for key, task in tasks:
        try:
            result = task()
            failed = key != "fraud" and isinstance(result,int) and result > 0
        except Exception:
            failed = True
        cycle.stages[key] = "error" if failed else "ok"
        if failed:
            logging.getLogger(__name__).error("Monitor parcial · revisar %s", monitor.STAGES[key])
        cycle.save(update_fields=["stages"])
    cycle.complete = all(cycle.stages.get(k)=="ok" for k in monitor.STAGES)
    cycle.finished = timezone.now()
    cycle.save(update_fields=["finished","complete"])
    from simulator.geography_watch import periodic as observe_geography
    observe_geography()
