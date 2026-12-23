"""Offers and approvals use only the isolated USD rehearsal database."""
from uuid import uuid4

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .daily_offers import set_daily_calendar
from .admissions import display_name
from .fund_catalog import FundForm, personal_wallet, publish
from .models import FundOffer, MasterContract, Pool, RedemptionPolicy
from .staff_integration import require_key


SYMBOLS = ("XAU/USD", "EUR/USD", "BTC/USD", "GBP/USD")
RISKS = ("Bajo", "Medio", "Alto")
STATES = {"draft": "Borrador", "review": "En revisión", "approved": "Aprobado", "open": "Abierto a clientes"}


class TermsForm(FundForm):
    symbols = forms.MultipleChoiceField(choices=[(s, s) for s in SYMBOLS])
    risk = forms.ChoiceField(choices=[(s, s) for s in RISKS])
    visibility = forms.ChoiceField(choices=[("private", "Privado"), ("public", "Público")])
    profit_mode = forms.ChoiceField(choices=[("reinvest", "Reinvertir"), ("wallet", "Abonar ganancias a la Wallet")], required=False)
    redemption = forms.ChoiceField(choices=[("close", "Al cierre del día"), ("request", "Con solicitud previa")])


def wire(o, *, owner=False):
    row = dict(reference=str(o.pk), terms=o.terms, status=o.status, label=STATES[o.status],
               manager=display_name(o.owner), version=o.version, pool=o.pool_id,
               review_note=o.review_note, trader_share=o.trader_share)
    if owner and o.status in ("approved", "open"):
        row["key"] = str(o.invite_key)
    if owner and o.pool_id and o.pool.trading_account_id:
        row["trading_account_id"] = o.pool.trading_account_id
    return row


def fail(message, status=400):
    return JsonResponse({"error": message}, status=status)


def open_fund(o):
    from decimal import Decimal
    t = {**o.terms, "reference": o.pk, "redemption_minimum": Decimal("0.01"), "admission": "open"}
    for k in ("fee", "minimum"):
        t[k] = Decimal(t[k])
    pool = publish(o.owner, t).pool
    MasterContract.objects.create(pool=pool, master=pool.master, from_period=1, author=o.reviewed_by,
                                  reference=f"Oferta {o.pk}", share_percent=o.trader_share)
    set_daily_calendar(pool, o.reviewed_by, timezone.now())
    # Prior-notice exits also settle at the daily close. Never promise an unverified intraday price.
    RedemptionPolicy.objects.create(strategy=pool.fee_strategy, mode=RedemptionPolicy.Mode.CLOSE, author=o.reviewed_by)
    from .native_demo import provision
    provision(pool, o)
    o.pool = pool
    o.status = "open"


@login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def owner(request, ref=None):
    personal_wallet(request.user)
    offers = FundOffer.objects.filter(owner=request.user)
    if request.method == "GET":
        if ref is None and request.GET.get("vista") == "gestor":
            funds = Pool.objects.filter(master__user=request.user, retired_at__isnull=True)
            pending = offers.filter(pool__isnull=True).order_by("-changed")
            return JsonResponse({
                "funds": list(funds.order_by("name", "pk").values("id", "name")),
                "offers": [{"reference": o.pk, "name": o.terms.get("name") or "Sin nombre",
                            "status": STATES[o.status]} for o in pending],
            })
        if ref is None:
            return JsonResponse({"offers": [wire(o, owner=True) for o in offers.order_by("-changed")], **close_history(personal_wallet(request.user))})
        return JsonResponse(wire(get_object_or_404(offers, pk=ref), owner=True))
    if ref is None:
        raise Http404
    o = FundOffer.objects.select_for_update().filter(pk=ref).first()
    action = request.POST.get("action")
    if o and o.owner_id != request.user.pk:
        raise Http404
    if str(o.version if o else 0) != request.POST.get("version"):
        return fail("La oferta cambió. Recarga antes de continuar.")
    if action == "open" and o and o.status == "approved":
        open_fund(o)
    elif action == "delete" and o and o.status == "draft" and not o.pool_id and request.POST.get("confirm") == str(ref):
        o.delete()
        return JsonResponse({"deleted": True})
    elif action in ("draft", "submit") and (not o or o.status == "draft"):
        data = request.POST.copy()
        data.update({"reference": str(ref), "redemption_minimum": "0.01", "admission": "open"})
        form = TermsForm(data)
        if action == "draft":
            for field in ("name","description","symbols","risk","visibility","redemption","fee","minimum"):
                form.fields[field].required = False
        if not form.is_valid():
            errors = [f"{field}: {err}" for field, errs in form.errors.items() for err in errs]
            return fail(" · ".join(errors))
        if not o:
            o = FundOffer(owner=request.user, reference=ref, invite_key=uuid4(), version=0)
        o.terms = {k: str(form.cleaned_data[k]) if form.cleaned_data[k] is not None else ""
                   for k in ("name","description","fee","minimum","risk","visibility","redemption")}
        o.terms["profit_mode"] = form.cleaned_data["profit_mode"] or "reinvest"
        o.terms["symbols"] = form.cleaned_data["symbols"]
        o.status = "draft" if action == "draft" else "review"
    else:
        return fail("Esta acción no corresponde al estado de la oferta.")
    o.version += 1
    o.save()
    return JsonResponse(wire(o, owner=True))


@csrf_exempt
@require_http_methods(["GET","POST"])
@transaction.atomic
def review(request):
    require_key(request, "contracts")
    if request.method == "GET":
        return JsonResponse({"offers": [wire(o) for o in FundOffer.objects.exclude(status="draft").select_related("owner").order_by("-changed")], **close_history()})
    form = forms.UUIDField()
    try:
        ref = form.clean(request.POST.get("reference"))
    except forms.ValidationError:
        return fail("Selecciona una oferta.")
    o = get_object_or_404(FundOffer.objects.select_for_update(), pk=ref)
    if o.status != "review" or str(o.version) != request.POST.get("version"):
        return fail("La oferta cambió o ya tiene decisión.")
    actor, _ = get_user_model().objects.get_or_create(username="web-ADMIN2", defaults={"is_active": False,"password":"!"})
    if actor.is_active or actor.has_usable_password():
        raise PermissionDenied
    decision = request.POST.get("decision")
    if decision == "approve":
        try:
            o.trader_share = forms.DecimalField(min_value=0,max_value=100,max_digits=5,decimal_places=2).clean(request.POST.get("share"))
        except forms.ValidationError:
            return fail("Indica el porcentaje de la comisión para el trader, entre 0 y 100.")
        o.status = "approved"
    elif decision == "return" and request.POST.get("note","").strip():
        o.status = "draft"
    else:
        return fail("Para devolver la oferta al trader, escribe el motivo.")
    o.review_note = request.POST.get("note","").strip()[:360]
    o.reviewed_by = actor
    o.version += 1
    o.save()
    return JsonResponse(wire(o))


@login_required
@require_http_methods(["GET","POST"])
@transaction.atomic
def invitation(request, key):
    personal_wallet(request.user)
    o = get_object_or_404(FundOffer, invite_key=key, status__in=("approved","open"))
    if o.pool_id and o.pool.retired_at:
        raise Http404
    row = wire(o)
    if request.method == "POST":
        if o.status != "open":
            return fail("El gestor aún no abrió el fondo.")
        o.readers.add(request.user)
    return JsonResponse({k: row[k] for k in ("terms","manager","status","label","pool")})


def close_rows(query, wallet=None):
    from decimal import Decimal
    result = []
    for p in query.select_related("pool__master").order_by("-valued_at","-pk")[:120]:
        r = p.statement
        row = {"name":p.pool.name,"number":p.number,"date":p.fictitious_execution["cutoff"][:16].replace("T"," ") + " UTC"}
        if wallet is None or wallet.pk == p.pool.master_id:
            row.update(master=r.get("master_fee","0.00"), broker=r.get("broker_fee","0.00"))
        if wallet is not None:
            lots = [lot for lot in r["lots"] if lot["wallet"] == wallet.pk]
            cash = sum((Decimal(x["cash"]) for x in r["subscriptions"] if x["wallet"] == wallet.pk), Decimal("0.00"))
            row["value"] = str(cash + sum((Decimal(x["net"])-Decimal(x["redeemed"])-Decimal(x.get("wallet_profit", "0")) for x in lots), Decimal("0.00")))
            row["wallet_profit"] = r.get("wallet_profits", {}).get(str(wallet.pk), "0.00")
            row["payout"] = str(sum((Decimal(x["redeemed"]) for x in lots), Decimal("0.00")))
        result.append(row)
    return result


def close_history(w=None):
    from django.db.models import Q
    from .models import DailyCloseIssue, Period
    periods = Period.objects.filter(fictitious_execution__source="daily_demo", approved_at__isnull=False)
    issues = DailyCloseIssue.objects.all()
    if w:
        audience = Q(pool__master=w) | Q(pool__members=w) | Q(pool__movements__wallet=w)
        periods = periods.filter(audience).distinct()
        issues = issues.filter(audience).distinct()
    return dict(closings=close_rows(periods,w), issues=list(issues.values("pool__name","number","reason")))


@login_required
@require_http_methods(["GET","POST"])
def terminal(request, ref):
    from .master_orders import instruct
    from .terminal_venue import TerminalVenue, opposite
    from .models import TerminalFill

    o = get_object_or_404(FundOffer,pk=ref,owner=request.user,status="open",pool__retired_at__isnull=True)
    pool = o.pool
    if request.method == "POST":
        try:
            number = int(request.POST.get("period",""))
            if request.POST.get("side") == "exit":
                try:
                    origin = TerminalFill.objects.select_related("ticket").get(ticket__pool=pool,exit_key=request.POST.get("key"),
                                                                               rejected=False,closes__isnull=True)
                except (TerminalFill.DoesNotExist,forms.ValidationError):
                    raise Http404
                symbol, side, quantity = origin.ticket.symbol, opposite(origin.ticket.side), origin.ticket.quantity
            else:
                symbol,side,quantity = request.POST.get("symbol",""),request.POST.get("side",""),request.POST.get("quantity","")
            ticket = instruct(pool,request.user,number,request.POST.get("key",""),symbol,side,quantity)
        except (ValueError,ArithmeticError) as exc:
            return fail(str(exc))
        return JsonResponse({"status":ticket.status})
    venue = TerminalVenue(pool.execution_account)
    _, positions, balance, equity, used = venue.balances()
    return JsonResponse(dict(name=pool.name,period=pool.next_period,symbols=[s.replace("/","") for s in o.terms["symbols"]],
                             balance=balance,equity=equity,margin=used,
                             positions=[dict(key=f.exit_key,symbol=f.ticket.symbol,quantity=f.ticket.quantity,price=f.price)
                                        for f in positions]))
