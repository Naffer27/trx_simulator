"""Private Libro A instructions. No HTTP intake, wallet or execution adapter."""
from datetime import timedelta, timezone as utc
from django.db import transaction
from django.utils import timezone
from .allocation import check, instant, integer, token, percent
from .settlement import fingerprint
from .models import (FundPlan, FeeAcceptance, FlowPolicy, FlowRequest, FlowEvent,
                     FlowReceipt)

REASONS = {"open": "Posiciones abiertas", "cash": "Efectivo insuficiente",
           "fee": "Comisión pendiente", "review": "Revisión del corte",
           "cancel": "Cancelada por el titular"}
DEFAULT = (0, 0, 24)


def lock(plan):
    FundPlan.objects.select_for_update().filter(fund=plan.fund).order_by("pk").first()
    return FundPlan.objects.select_for_update().get(pk=plan.pk)


def dates(plan, at, kind, policy):
    lead, cancel, hours = ((policy.lead_minutes, policy.cancel_minutes, policy.review_hours)
                           if policy else DEFAULT)
    first = plan.first_cut
    step = timedelta(days=plan.interval_days)
    if kind == "deposit":
        # A subscription may enter at the first opening or a subsequent signed valuation.
        first -= step
        due = max(first, at + timedelta(minutes=lead))
    else:
        target = at + timedelta(minutes=lead)
        due = first + max(0, (target-first)//step+1)*step
    return due, max(at, due-timedelta(minutes=cancel)), due+timedelta(hours=hours)


def iso(at):
    return at.astimezone(utc.utc).isoformat()


def seal(r):
    a = r.agreement
    return fingerprint([r.plan_id, a.pk, a.member, a.lot, a.amount, a.digest, a.fund,
                        r.policy_id, r.reference, r.evidence, r.kind, r.value,
                        iso(r.requested_at), iso(r.due), iso(r.cancel_until), iso(r.review_at)])


def issue(plan, agreement, ref, evidence, kind, value, at):
    policy = FlowPolicy.objects.filter(plan=plan, created_at__lte=at).order_by("-pk").first()
    due, until, review = dates(plan, at, kind, policy)
    r = FlowRequest(plan=plan, policy=policy, agreement=agreement, reference=token(ref),
                    evidence=token(evidence), kind=kind, value=value, requested_at=at,
                    due=due, cancel_until=until, review_at=review)
    r.digest = seal(r)
    r.save()
    return r


def active():
    return FlowRequest.objects.filter(receipt__isnull=True).exclude(events__kind="cancel")


@transaction.atomic
def request_exit(plan, *, member, lot, bps, reference, evidence):
    """Called only after independent holder authentication. Time is server assigned."""
    plan = lock(plan)
    integer(bps, 1, 10000)
    a = FeeAcceptance.objects.filter(fund=plan.fund, lot=token(lot), member=integer(member, 1),
                                      decision__policy__plan=plan).first()
    check(a is not None, "Falta la participación del titular.")
    old = FlowRequest.objects.filter(reference=token(reference)).first()
    if old:
        check((old.agreement_id, old.kind, old.value, old.evidence) == (a.pk, "withdraw", bps, evidence)
              and seal(old) == old.digest, "La referencia ya está utilizada.")
        return old
    check(FlowReceipt.objects.filter(request__agreement=a, request__kind="deposit").exists(),
          "Primero debe conciliarse el aporte.")
    from .distribution import checked, effective
    previous = effective().filter(proof__close__fund_id=plan.fund).order_by("-proof__close__period").first()
    check(previous and previous.proof.plan_id == plan.pk and any(
        row["lot"] == lot and row["member"] == member for row in checked(previous)["ending"]),
        "No quedan participaciones disponibles.")
    check(timezone.now() >= instant(previous.body["cutoff"]), "La solicitud es anterior al cierre.")
    check(not active().filter(agreement=a).exists(), "Existe una reserva pendiente para este aporte.")
    return issue(plan, a, reference, evidence, "withdraw", bps, timezone.now())


@transaction.atomic
def event(plan, *, reference, member, action, evidence):
    """Record deferrals or a verified holder cancellation. Never force an exit."""
    plan = lock(plan)
    r = FlowRequest.objects.get(plan=plan, reference=token(reference), agreement__member=integer(member, 1))
    check(action in REASONS and seal(r) == r.digest, "Revisa el movimiento.")
    old = FlowEvent.objects.filter(reference=token(evidence)).first()
    if old:
        check(old.request_id == r.pk and old.kind == action, "Evento repetido.")
        return old
    now = timezone.now()
    check(active().filter(pk=r.pk).exists() and now >= r.requested_at, "Solicitud ya resuelta.")
    if action == "cancel":
        check(now < r.cancel_until, "Ya pasó el plazo de cancelación.")
    else:
        check(now >= r.due, "Aún no ha llegado el corte.")
    return FlowEvent.objects.create(request=r, kind=action, reference=evidence, occurred_at=now)


@transaction.atomic
def review_cut(plan, *, at, exposure_open, available, held, pending_members, reference):
    """Private preflight for the internal monitor. No approval, payment or forced close."""
    plan = lock(plan)
    token(reference)
    check(type(exposure_open) is bool and timezone.is_aware(at) and at <= timezone.now()
          and at >= plan.first_cut and (at-plan.first_cut) % timedelta(days=plan.interval_days)==timedelta(),
          "Revisa la fecha del corte.")
    integer(held, 0)
    budget = integer(available, 0)
    from .distribution import checked, effective
    previous = effective().filter(proof__close__fund_id=plan.fund).order_by("-proof__close__period").first()
    check(previous and previous.proof.plan_id == plan.pk, "Falta el último corte del fondo.")
    body = checked(previous)
    check(instant(body["cutoff"]) <= at, "El ensayo es anterior al último cierre.")
    if instant(body["cutoff"]) == at:
        check(budget + held == body["closing"] - body["fee"] and
              budget <= body["available"] - body["fee"], "El efectivo de revisión no coincide con el cierre.")
    rows = {item["lot"]:item for item in body["ending"]}
    results = {}
    for r in active().filter(plan=plan,kind="withdraw",due__lte=at).select_related("agreement").order_by("requested_at","pk"):
        a = r.agreement
        reason = None
        if exposure_open:
            reason = "open"
        elif a.member in pending_members or a.member in body.get("pending_fee",[]):
            reason = "fee"
        elif a.lot not in rows or instant(body["cutoff"]) != at:
            reason = "review"
        else:
            value = quote(rows[a.lot]["capital"],r.value)
            if value > budget:
                reason = "cash"
            else:
                budget -= value
        if reason:
            event(plan, reference=r.reference, member=a.member, action=reason,
                  evidence=fingerprint(["review", reference, r.digest, iso(at)]))
        results[r.reference] = reason or "reviewable"
    return results


def quote(capital, bps):
    integer(capital, 1)
    amount = percent(capital, integer(bps, 1, 10000))
    check(0 < amount <= capital and (bps == 10000 or amount < capital),
          "El porcentaje no permite distinguir un rescate parcial al centavo.")
    return amount


def available_cash(doc, prior, at, refs):
    # Never count same-cut subscriptions, unrealised gains or held funds as free cash.
    source = prior.proof.evidence["document"]
    check(prior.proof.digest == fingerprint(source), "Falta el extracto del corte anterior.")
    free = source["available"] - source["fee_cents"]
    if "cash_release" in doc:
        release = doc["cash_release"]
        check(set(release) == {"ref", "source", "amount", "at"} and
              release["source"] == prior.proof.digest and instant(release["at"]) == at,
              "La liberación no corresponde al corte.")
        free += integer(release["amount"], 1, source["held"])
        refs.append("release:" + token(release["ref"]))
    return free


def prepare(plan, doc, prior, close, refs):
    """Runs under the settlement fund lock, inside the signed close transaction."""
    book = doc["distribution"]
    start = instant(doc["cutoff"]) - timedelta(days=plan.interval_days)
    previous = {r["lot"]: r for r in prior.body["ending"]} if prior else {}
    withdrawals = [f for f in book["bridge"] if f["kind"] == "withdraw"]
    check("cash_release" not in doc or (withdrawals and prior), "Liberación sin rescate.")
    if withdrawals:
        free = available_cash(doc, prior, start, refs)
        check(sum(-f["amount"] for f in withdrawals) <= free, "Efectivo libre insuficiente para los rescates.")
    entries = [(r, start) for r in book["opening"] if r["lot"] not in previous]
    entries += [(r, instant(j["at"])) for j in book["joins"] for r in j["lots"]]
    deposits = FlowRequest.objects.filter(plan=plan, kind="deposit",
        agreement__lot__in=[r["lot"] for r, _ in entries]).select_related("agreement")
    incoming = {r.agreement.lot:r for r in deposits}
    outgoing = {r.reference:r for r in FlowRequest.objects.filter(plan=plan, kind="withdraw",
                reference__in=[f["ref"] for f in withdrawals]).select_related("agreement")}
    ids = [r.pk for r in (*incoming.values(), *outgoing.values())]
    cancelled = set(FlowEvent.objects.filter(request_id__in=ids, kind="cancel").values_list("request_id",flat=True))
    booked = {x.request_id:x for x in FlowReceipt.objects.filter(request_id__in=ids).select_related("proof")}
    result = []
    def add(r, row, at, amount, before, after, fee):
        check(r and r.digest == seal(r) and r.agreement.member == row["member"]
              and r.agreement.lot == row["lot"] and r.pk not in cancelled and r.due <= at,
              "Falta solicitud autorizada vigente para el movimiento o no ha llegado el corte.")
        body = dict(instruction=r.digest, cutoff=iso(at), amount=amount, before=before, after=after,
                    prior_fee=fee, lot=row["lot"], member=row["member"], kind=r.kind,
                    currency="USD", fund=plan.fund, reference=r.reference, requested=iso(r.requested_at),
                    period=doc["period"], value=r.value)
        if close:
            old = booked.get(r.pk)
            check(old and old.proof.close_id == close.pk and old.body == body and
                  old.digest == fingerprint(body), "La rectificación cambiaría el comprobante.")
        else:
            check(r.pk not in booked, "Solicitud ya liquidada.")
            result.append((r, body))
    for row, at in entries:
        r = incoming.get(row["lot"])
        check(r and r.value == row["capital"], "Aporte sin autorización del titular.")
        add(r, row, at, r.value, 0, r.value, 0)
    if withdrawals:
        from .distribution_views import verify_receipt
        receipts = {item.member:verify_receipt(item) for item in prior.memberreceipt_set.select_related(
            "distribution__proof").all()}
        for flow in withdrawals:
            row = previous[flow["lot"]]
            r = outgoing.get(flow["ref"])
            check(r and -flow["amount"] == quote(row["capital"], r.value),
                  "El rescate no coincide con la solicitud del titular.")
            fees = [e["fee"] for e in receipts[row["member"]] if e["lot"] == row["lot"]]
            check(len(fees)==1, "Revisa la comisión del lote rescatado.")
            fee = fees[0]
            add(r, row, start, -flow["amount"], row["capital"], row["capital"]+flow["amount"], fee)
    return result


def record(proof, prepared):
    for r, body in prepared:
        FlowReceipt.objects.create(proof=proof, request=r, body=body, digest=fingerprint(body))
