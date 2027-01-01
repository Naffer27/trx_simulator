"""Internal planning and read-only reconciliation. The simulator is deliberately stateless."""
from decimal import Decimal
from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from simulator.models import OwnerRoot
from simulator.two_factor import staff_require_2fa
from . import flows
from .allocation import check, percent
from .control import latest
from .distribution_views import usd
from .fee_center import Plans, amount
from .models import FlowPolicy, FlowRequest, FundPlan
from .real_books import role
from .settlement import fingerprint


class Schedule(forms.Form):
    plan = Plans(label="Fondo y calendario UTC", queryset=FundPlan.objects.none())
    lead_minutes = forms.IntegerField(label="Anticipación mínima (min)", initial=0, min_value=0, max_value=10079)
    cancel_minutes = forms.IntegerField(label="Cerrar cancelaciones antes (min)", initial=0, min_value=0, max_value=10079)
    review_hours = forms.IntegerField(label="Escalar tras el corte (horas)", initial=24, min_value=1, max_value=720)
    confirm = forms.BooleanField(label="Guardar solo para solicitudes futuras")

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.fields["plan"].queryset = latest()

    def clean(self):
        data = super().clean()
        if not self.errors and max(data["lead_minutes"],data["cancel_minutes"]) >= data["plan"].interval_days*1440:
            raise forms.ValidationError("Los plazos deben ser menores que el intervalo entre cortes.")
        return data


class Sample(forms.Form):
    kind = forms.ChoiceField(label="Movimiento", choices=(("withdraw","Rescate"),("deposit","Aporte")))
    capital = amount("Valor antes de comisión (USD)", 0, 10**9)
    fee = amount("Comisión calculada (USD)", 0, 10**9)
    share = amount("Rescate (%)", Decimal("0.01"))
    free = amount("Efectivo libre tras comisiones (USD)", 0, 10**9)
    deposit = amount("Nuevo aporte (USD)", 0, 10**9)
    reason = forms.ChoiceField(label="Situación del corte", choices=(
        ("flat","Conciliado"),("open","Posiciones abiertas"),("fee","Comisión por liquidar")))


def simulate(data):
    raw, fee, free, add = (int(data[k]*100) for k in ("capital","fee","free","deposit"))
    check(fee <= raw, "La comisión supera el capital.")
    capital = raw-fee
    if data["kind"] == "withdraw":
        check(capital > 0, "El rescate necesita una participación positiva.")
        value = flows.quote(capital, int(data["share"]*100))
        status = flows.REASONS.get(data["reason"]) or ("Efectivo insuficiente" if value > free else "")
        balance = capital if status else capital-value
    else:
        check(add > 0, "Indica el importe del nuevo aporte.")
        status = "Falta valoración firmada" if data["reason"]=="open" else flows.REASONS.get(data["reason"])
        value, balance = add, capital if status else capital+add
    return dict(total=usd(capital), value=usd(value), balance=usd(balance), settled=usd(0 if status else value),
                status=status or "Listo para revisión", waiting=bool(status))


@transaction.atomic
def save_rules(request, data):
    owner = OwnerRoot.objects.select_for_update().first()
    if not owner or role(request) != "owner" or request.user.pk != owner.user_id:
        raise PermissionDenied
    plan = flows.lock(data["plan"])
    check(latest().filter(pk=plan.pk).exists(), "Vuelve a seleccionar la última versión del fondo.")
    last = FlowPolicy.objects.filter(plan=plan).order_by("-pk").first()
    keys = ["lead_minutes","cancel_minutes","review_hours"]
    check(not last or any(getattr(last,k)!=data[k] for k in keys), "Ya existe esa configuración.")
    FlowPolicy.objects.create(plan=plan,author=owner.user_id,**{k:data[k] for k in keys})


def display(r, now):
    check(r.digest == flows.seal(r), "Solicitud pendiente de revisión.")
    receipt = getattr(r,"receipt",None)
    steps = sorted(r.events.all(), key=lambda e:e.pk)
    recent = steps[-1] if steps else None
    status = flows.REASONS[recent.kind] if recent else "Pendiente de corte"
    if recent and recent.kind == "cancel":
        check(not receipt, "Movimiento cancelado con comprobante.")
    elif receipt:
        b = receipt.body
        check(receipt.digest==fingerprint(b) and b["instruction"]==r.digest and
              b["member"]==r.agreement.member, "Revisar comprobante.")
        status = "Conciliado"
        r.ticket = dict(amount=usd(b["amount"]), fee=usd(b["prior_fee"]), balance=usd(b["after"]),
                        before=usd(b["before"]), cutoff=b["cutoff"], period=b["period"])
    elif now >= r.review_at:
        status = "Revisión vencida · " + (status if recent else "Sin conciliar")
    elif now >= r.due and not recent:
        status = "Pendiente de conciliación"
    r.status = status
    r.timeline = [(e.occurred_at,flows.REASONS[e.kind]) for e in steps]
    r.description = (f"Aporte de {usd(r.value)} USD" if r.kind=="deposit"
                     else f"Rescate del {Decimal(r.value)/100:.2f} %")
    return r


def history(query, number):
    query = query.select_related("agreement","plan","receipt").prefetch_related("events").order_by("-pk")
    page = Paginator(query,12).get_page(number)
    now = timezone.now()
    for r in page:
        try:
            display(r,now)
        except (KeyError, ValueError, TypeError, AttributeError):
            r.status = "Revisar integridad"
            r.ticket = None
    return page


@never_cache
@staff_require_2fa
@require_http_methods(["GET","POST"])
def panel(request, admin_site):
    signer = role(request)
    if not signer:
        raise PermissionDenied
    action = request.POST.get("action") if request.method=="POST" else None
    if action not in (None,"simulate","rules") or (action=="rules" and signer!="owner"):
        raise PermissionDenied
    rules = Schedule(request.POST if action=="rules" else None, prefix="rules")
    sample = Sample(request.POST if action=="simulate" else None,
                    initial=dict(kind="withdraw",capital=10000,fee=0,share=50,free=5000,deposit=1000,reason="flat"))
    report = error = None
    try:
        if action=="rules" and rules.is_valid():
            save_rules(request,rules.cleaned_data)
            messages.success(request,"Reglas internas guardadas. Las solicitudes anteriores conservan sus plazos.")
            return redirect("admin:pamm_flows")
        if sample.is_valid():
            report = simulate(sample.cleaned_data)
    except ValueError as exc:
        error = str(exc)
    pending = flows.active()
    overdue = pending.filter(review_at__lte=timezone.now())
    done = FlowRequest.objects.filter(receipt__isnull=False)
    options = {"pending":pending, "overdue":overdue, "done":done}
    chosen = request.GET.get("show","")
    query = options.get(chosen, FlowRequest.objects.all())
    return render(request,"pamm_config/flows.html",dict(admin_site.each_context(request),
        title="Centro de Entradas y Salidas PAMM", owner=signer=="owner", rules=rules,
        sample=sample, report=report, error=error, pending=pending.count(), overdue=overdue.count(),
        done=done.count(), chosen=chosen if chosen in options else "",
        page=history(query,request.GET.get("page")),
        policies=FlowPolicy.objects.select_related("plan").order_by("-pk")[:12]))
