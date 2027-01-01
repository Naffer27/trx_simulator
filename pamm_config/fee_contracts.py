"""A signed close can consume verified acceptances but can never issue them."""
from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from .allocation import check, instant, integer, token
from .models import FeePolicy, FeeDecision, FeeAcceptance
from .performance import terms
from .settlement import fingerprint


def seal(plan, reference, rule):
    return fingerprint([plan.fund, plan.master, plan.revision, plan.first_period,
                        plan.interval_days, plan.first_cut.isoformat(), reference, terms(**rule)])


def validate(decision):
    p = decision.policy
    check(decision.accepted and decision.reviewer != p.author and
          decision.digest == p.digest == seal(p.plan, p.reference, p.terms),
          "Falta una doble revisión válida del contrato.")
    return p


@transaction.atomic
def acknowledge(decision, *, lot, member, amount, digest, evidence, accepted_at):
    """Private handoff for independently verified onboarding, never an HTTP route."""
    decision = FeeDecision.objects.select_related("policy__plan").get(pk=decision.pk)
    p = validate(decision)
    check(digest == p.digest and timezone.is_aware(accepted_at) and
          decision.created_at <= accepted_at <= timezone.now(), "Aceptación sin vigencia.")
    from . import flows
    flows.lock(p.plan)
    prior = FeeAcceptance.objects.filter(evidence=token(evidence)).first()
    if prior:
        check((prior.decision_id, prior.member, prior.lot, prior.amount, prior.digest, prior.accepted_at)
              == (decision.pk, member, lot, amount, digest, accepted_at), "Aceptación ya utilizada.")
        return prior
    a = FeeAcceptance.objects.create(decision=decision, fund=p.plan.fund,
        lot=token(lot), member=integer(member, 1, 2**63-1), amount=integer(amount, 1),
        digest=digest, evidence=token(evidence), accepted_at=accepted_at)
    flows.issue(p.plan, a, "in-"+fingerprint([a.fund, a.lot, a.evidence]), a.evidence,
                "deposit", a.amount, accepted_at)
    return a


def accepted(plan, doc, previous):
    book = doc["distribution"]
    start = instant(doc["cutoff"]) - timedelta(days=plan.interval_days)
    existing = {r["lot"] for r in previous["ending"]} if previous else set()
    entries = [(r, start) for r in book["opening"]]
    entries += [(r, instant(j["at"])) for j in book["joins"] for r in j["lots"]]
    check(len(entries) <= 2000, "Demasiados aportes en un cierre.")
    records = FeeAcceptance.objects.filter(fund=plan.fund, lot__in=[token(r["lot"]) for r,_ in entries])
    records = {r.lot: r for r in records.select_related("decision__policy__plan")}
    rules, evidence = {}, {}
    for row, when in entries:
        key = row["lot"]
        a = records.get(key)
        check(a is not None, "Falta la aceptación independiente de un aporte.")
        p = validate(a.decision)
        check(p.plan_id == plan.pk and a.digest == p.digest and a.evidence and
              a.decision.created_at <= a.accepted_at <= when and
              (key in existing or a.amount == row["capital"]) and
              (a.member, p.reference, p.terms["rate"], p.terms["manager"]) ==
              (row["member"], row["contract"], row["rate"], row["manager"]),
              "El aporte no coincide con las condiciones aceptadas.")
        rules[key] = p.terms
        evidence[key] = dict(version=p.pk, digest=p.digest, accepted=a.pk)
    return rules, evidence
