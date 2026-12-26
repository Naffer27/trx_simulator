"""Isolated USD rehearsal. Never resolve a customer, payment or production wallet."""
from decimal import Decimal
from uuid import uuid4

from django.db import models, transaction

SCENARIOS = {
    "ok": "Cuadre completo", "short": "Diferencia de un centavo",
    "missing": "Falta el comprobante de pago", "duplicate": "Referencia duplicada",
    "offset": "Diferencias que se compensan", "late": "Pago fuera del corte",
}
STATES = {"open": "En revisión", "sent": "Por aprobar", "closed": "Cerrado"}
ACTIONS = {"create": "Apertura", "submit": "Propuesta", "approve": "Cierre",
           "return": "Devolución", "reopen": "Reapertura"}
REASONS = {"match": "Coinciden las fuentes", "adjust": "Contrapartida de ensayo",
           "retry": "Revisar soporte", "audit": "Nuevo control"}


class ClosingTrial(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    owner_id = models.PositiveBigIntegerField()
    scenario = models.CharField(max_length=12)
    stage = models.CharField(max_length=8, default="open")
    revision = models.PositiveIntegerField(default=0)
    report = models.JSONField()

    class Meta:
        default_permissions = ()
        verbose_name = "Centro de Conciliación"
        verbose_name_plural = "Centro de Conciliación"

    @property
    def label(self):
        return STATES[self.stage]

    @property
    def title(self):
        return SCENARIOS[self.scenario]


class ClosingEvent(models.Model):
    trial_id = models.UUIDField()
    revision = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    actor_id = models.PositiveBigIntegerField()
    action = models.CharField(max_length=10)
    reason = models.CharField(max_length=10)
    proposal = models.JSONField(default=list)

    class Meta:
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=["trial_id", "revision"], name="mb_close_event_rev")]

    @property
    def label(self):
        return ACTIONS[self.action]

    @property
    def detail(self):
        return REASONS.get(self.reason, "Corte de ensayo")


def compare(scenario):
    # Fixed test day, 00:00 UTC inclusive to next 00:00 exclusive. Amounts in cents.
    if scenario not in SCENARIOS:
        raise ValueError
    money = [("D-01", 2000), ("D-02", 2700), ("R-01", -2000)]
    # Second source includes the gross withdrawal, split into delivery and fees.
    proof = [("D-01", 2000), ("D-02", 2700), ("R-01", -(1970 + 20 + 10))]
    if scenario in ("offset", "short"):
        proof[0] = ("D-01", 1999)
    if scenario == "offset":
        proof[1] = ("D-02", 2701)
    if scenario in ("missing", "late"):
        proof.pop()
    if scenario == "duplicate":
        proof.append(proof[0])
    rows = []
    for ref in sorted({r for r, _ in money + proof}):
        lhs = [v for r, v in money if r == ref]
        rhs = [v for r, v in proof if r == ref]
        gap = sum(lhs) - sum(rhs)
        flag = ("Sin evidencia" if not lhs or not rhs else "Duplicada" if len(lhs) != 1 or len(rhs) != 1
                else "Importe" if gap else "Conforme")
        if scenario == "late" and not rhs:
            flag = "Fuera del corte"
        rows.append(dict(ref=ref, money=sum(lhs), proof=sum(rhs), gap=gap, flag=flag))
    return dict(rows=rows, opening=10000, closing=10000+sum(r["money"] for r in rows),
                observed=10000+sum(r["proof"] for r in rows),
                pending=sum(r["flag"] != "Conforme" for r in rows),
                blocked=any(r["flag"] not in ("Conforme", "Importe") for r in rows))


def usd(cents):
    return format(Decimal(cents) / 100, ".2f")


def proposal(report):
    if report["blocked"]:
        raise ValueError
    return [dict(ref=r["ref"], cents=-r["gap"]) for r in report["rows"] if r["gap"]]


@transaction.atomic
def advance(key, actor, revision, action, scenario="", reason=""):
    if action == "create" and revision == 0:
        report = compare(scenario)
        case, new = ClosingTrial.objects.get_or_create(
            pk=key, defaults=dict(owner_id=actor, scenario=scenario, report=report))
        if not new:
            if case.owner_id != actor or case.scenario != scenario:
                raise ValueError
            return case
        reason = ""
    else:
        case = ClosingTrial.objects.select_for_update().get(pk=key)
        if case.revision != revision or case.report != compare(case.scenario):
            raise ValueError
        owner = actor == case.owner_id
        last = ClosingEvent.objects.get(trial_id=key, revision=revision)
        expected = "adjust" if case.report["pending"] else "match"
        if action == "submit" and case.stage == "open" and owner and reason == expected:
            case.stage = "sent"
        elif action in ("approve", "return") and case.stage == "sent" and not owner:
            if last.action != "submit" or last.actor_id != case.owner_id:
                raise ValueError
            if action == "approve" and reason == expected and last.proposal == proposal(case.report):
                case.stage = "closed"
            elif action == "return" and reason == "retry":
                case.stage = "open"
            else:
                raise ValueError
        elif action == "reopen" and case.stage == "closed" and reason == "audit":
            case.stage = "open"
        else:
            raise ValueError
    entries = proposal(case.report) if action in ("submit", "approve") else []
    if entries and case.report["closing"] + sum(a["cents"] for a in entries) != case.report["observed"]:
        raise ValueError
    case.revision += 1
    case.save(update_fields=["revision", "stage"])
    ClosingEvent.objects.create(trial_id=case.pk, actor_id=actor, revision=case.revision,
                                action=action, reason=reason, proposal=entries)
    return case
