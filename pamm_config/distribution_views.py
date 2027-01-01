"""Read-only Libro A centre. The worked examples call the allocator without persistence."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import render, get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from simulator.two_factor import staff_require_2fa, require_2fa, totp_session_verified
from simulator.models import TOTPDevice
from . import allocation, distribution
from .real_books import role
from .real_accounting import read_snapshot
from .models import MemberReceipt
from .settlement import fingerprint

EXAMPLES = {"gain": "Ganancia 60/40", "loss": "Pérdida 60/40", "join": "Entrada durante la operación",
            "cents": "Redondeo", "cost": "Costes y swap"}


def example(name):
    t = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def at(hour):
        return (t + timedelta(hours=hour)).isoformat()

    def lot(i, capital):
        return dict(lot=f"L{i}", member=i, capital=capital, peak=capital, contract="Ejemplo",
                    rate=2000 if name in ("gain", "loss") else 0, manager=7500)

    def fill(i, cash, side, cost=0, swap=0):
        return dict(id=f"Orden-{i}", ref=f"E{i}", at=at(i), units="1", symbol="EURUSD",
                    side=side, cash=cash, cost=cost, swap=swap)

    fee = 2000 if name == "gain" else 0
    opening = [lot(1, 60000), lot(2, 40000)]
    joins = []
    gross = -10000 if name == "loss" else 10000
    fills = [fill(1, 0, "buy"), fill(3, gross, "sell")]
    if name == "join":
        opening = [lot(1, 100000)]
        joins = [dict(at=at(2), ref="Entrada", marks={"EURUSD": 6000}, lots=[lot(2, 106000)])]
    if name == "cents":
        gross = 3
        opening = [lot(i, 10000) for i in (1, 2, 3)]
        fills = [fill(i, int(i % 2 == 0), "buy" if i % 2 else "sell") for i in range(1, 7)]
    if name == "cost":
        gross = 9800
        fills = [fill(1, 0, "buy", 50), fill(2, 10100, "sell", 50, -200)]
    amount = sum(r["capital"] for r in opening)
    return dict(master="SIM", period=1, fund="EJEMPLO", cutoff=at(24), opening=amount,
                closing=amount + gross + (106000 if joins else 0), orders=fills,
                distribution=dict(opening=opening, joins=joins, bridge=[]), gross_cents=gross,
                fee_cents=fee, manager_cents=fee*3//4, broker_cents=fee//4, net_cents=gross-fee)


def usd(value):
    return f"{Decimal(value).scaleb(-2):,.2f}"


def summary(entries):
    return {key: usd(sum(entry[key] for entry in entries)) for key in ("start", "gross", "fee", "net", "balance")}


def detail(entries):
    result = []
    for i, row in enumerate(entries, 1):
        for part in row["parts"]:
            result.append(dict(lot=i, ref=part["ref"], symbol=part["symbol"], when=part["at"],
                               share=f'{100 * Decimal(part["units"]) / part["total"]:.4f}',
                               amount=usd(part["gross"]), rounding=usd(part["rounding"])))
    return result


def verify_receipt(row):
    sealed = distribution.checked(row.distribution)
    allocation.check(fingerprint(row.body) == row.digest == sealed["receipts"].get(str(row.member)),
                     "Comprobante pendiente de revisión.")
    return row.body


def selected(actual):
    body = distribution.checked(actual)
    rows = list(actual.memberreceipt_set.select_related("distribution__proof").order_by("member"))
    groups = [verify_receipt(r) for r in rows]
    entries = [item for group in groups for item in group]
    doc = actual.proof.evidence["document"]
    allocation.check(fingerprint(doc) == actual.proof.digest and len(groups) == body["count"]
                     and sum(x["gross"] for x in entries) == body["gross"] == doc["gross_cents"]
                     and sum(x["fee"] for x in entries) == doc["fee_cents"], "Revisar la distribución.")
    return doc, groups


@never_cache
@staff_require_2fa
@require_GET
def panel(request, admin_site):
    if not role(request):
        raise PermissionDenied
    records = distribution.effective().select_related("proof__close").order_by("-pk")
    journal = read_snapshot()
    name, key = request.GET.get("case", "gain"), request.GET.get("cut")
    current = None
    if key is not None:
        if not key.isascii() or not key.isdigit() or len(key) > 18:
            raise Http404
        current = get_object_or_404(records, pk=int(key))
    if name not in EXAMPLES:
        raise Http404
    warning = ""
    try:
        if current:
            doc, groups = selected(current)
        else:
            doc = example(name)
            _, members, _ = allocation.calculate(doc, 1)
            groups = list(members.values())
    except (ValueError, KeyError, TypeError):
        warning = "Revisar el cierre. No se muestran importes sin conciliar."
        doc, groups = {}, []
    rows = [dict(summary(group), index=i, parts=detail(group)) for i, group in enumerate(groups, 1)]
    amounts = [(title, usd(doc[key+"_cents"])) for title, key in
               (("Resultado", "gross"), ("Inversores", "net"), ("Gestor", "manager"), ("Bróker", "broker"))] if doc else []
    return render(request, "pamm_config/distribution.html", dict(admin_site.each_context(request),
        title="Centro de Distribución PAMM", current=current, records=Paginator(records, 12).get_page(request.GET.get("page")),
        example_name=EXAMPLES[name], cases=EXAMPLES.items(), chosen=name, amounts=amounts, rows=rows,
        count=journal["count"], missing=not journal["complete"], warning=warning))


@never_cache
@login_required
@require_2fa
@require_GET
def receipts(request):
    if (not request.user.is_active or not totp_session_verified(request) or
            not TOTPDevice.objects.filter(user=request.user, confirmed=True).exists()):
        raise PermissionDenied
    query = MemberReceipt.objects.filter(member=request.user.pk,
        distribution_id__in=distribution.effective().values("pk")).select_related(
            "distribution__proof__close").order_by("-pk")
    page = Paginator(query, 10).get_page(request.GET.get("page"))
    for row in page:
        try:
            entries = verify_receipt(row)
        except (ValueError, KeyError, TypeError):
            raise Http404
        from .fee_center import explain
        row.fee_explanation = explain(entries)
        row.numbers = summary(entries)
        row.lines = detail(entries)
    from .flow_center import history
    from .models import FlowRequest
    movements = history(FlowRequest.objects.filter(agreement__member=request.user.pk), request.GET.get("moves"))
    return render(request, "pamm_config/receipts.html", {"page": page, "movements": movements})
