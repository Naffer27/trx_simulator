"""All calls from settlement.accept run inside its atomic transaction."""
from django.db.models import OuterRef, Subquery
from . import flows
from .allocation import calculate, check
from .models import CloseProof, Distribution, ExecutionClaim, FundPlan, MemberReceipt, RealPammClose
from .settlement import fingerprint, calendar


def effective():
    latest = CloseProof.objects.filter(close_id=OuterRef("proof__close_id")).order_by("-version")
    return Distribution.objects.filter(proof_id=Subquery(latest.values("pk")[:1]))


def checked(item):
    check(item.digest == fingerprint(item.body) == item.proof.projection.get("allocation"),
          "Revisar el detalle del reparto.")
    return item.body


def prepare(plan, doc, close):
    if close is None:
        check(not RealPammClose.objects.filter(fund_id=plan.fund, period__gt=doc["period"]).exists(),
              "Revisa el historial antes de insertar un corte anterior.")
    prior = RealPammClose.objects.filter(fund_id=plan.fund, period__lt=doc["period"]).order_by("-period").first()
    item = previous = None
    if prior:
        item = effective().select_related("proof").filter(proof__close=prior).first()
        check(item and prior.period + 1 == doc["period"] and item.proof.projection["calendar"] == calendar(plan),
              "Falta conciliar el corte anterior o el calendario.")
        previous = checked(item)
    else:
        check(doc["period"] == plan.first_period, "Falta el primer corte de la ficha.")
    from .fee_contracts import accepted
    if close is not None:
        last = CloseProof.objects.filter(close=close).order_by("-version").first()
        check(last and last.evidence["document"]["distribution"] == doc["distribution"] and
              last.evidence["document"].get("cash_release") == doc.get("cash_release"),
              "La rectificación no puede cambiar aportes, contratos o aceptaciones.")
    rules, evidence = accepted(plan, doc, previous)
    body, members, refs = calculate(doc, plan.interval_days, previous, rules=rules,
                                    index=doc["period"]-plan.first_period+1, evidence=evidence)
    # A later redemption may rely on this exact split. A prior amendment must preserve it.
    body.update(available=doc["available"], held=doc["held"])
    body["receipts"] = {str(k): fingerprint(v) for k, v in members.items()}
    if close is not None and RealPammClose.objects.filter(fund_id=plan.fund, period__gt=doc["period"]).exists():
        old = effective().select_related("proof").filter(proof__close=close).first()
        check(old and checked(old) == body, "Rectifica primero la continuidad de los cortes posteriores.")
    movement_rows = flows.prepare(plan, doc, item, close, refs)
    existing = ExecutionClaim.objects.filter(master=plan.master, reference__in=refs)
    owned = set()
    for reference, owner in existing.values_list("reference", "close_id"):
        check(close is not None and owner == close.pk, "Referencia ya liquidada en otro período.")
        owned.add(reference)
    return body, members, sorted(set(refs)-owned), movement_rows


def record(proof, body, members, claims, movement_rows):
    flows.record(proof, movement_rows)
    # Retain ownership of retired references across amendments.
    for ref in claims:
        ExecutionClaim.objects.create(master=proof.plan.master, reference=ref, close=proof.close)
    item = Distribution.objects.create(proof=proof, body=body, digest=fingerprint(body))
    for member, entries in members.items():
        MemberReceipt.objects.create(distribution=item, member=member, body=entries,
                                     digest=body["receipts"][str(member)])
