"""Restricted performance-fee proposals and a pure, non-posting simulator."""
from decimal import Decimal
from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import redirect, render, get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from simulator import staff_access
from simulator.models import OwnerRoot, OpsAdminProfile, TOTPDevice
from simulator.two_factor import staff_require_2fa
from . import distribution, performance
from .allocation import check
from .control import latest
from .distribution_views import selected, usd
from .fee_contracts import seal
from .models import FeePolicy, FeeDecision, FundPlan
from .real_books import role

BASIS = {"member": "Por inversor y fondo", "lot": "Por aporte"}
MODE = {"share": "Sobre la comisión", "direct": "Sobre la ganancia elegible"}
MIXED = {"review": "Detener el cierre para revisión", "defer": "Aplazar la comisión sin subir el máximo"}
STATE = {"scheduled": "Valoración sin cobro", "closed": "Corte de comisión",
         "deferred": "Comisión aplazada", "exempt": "Capital propio exento"}


def amount(label, minimum=0, maximum=100):
    return forms.DecimalField(label=label, min_value=minimum, max_value=maximum, decimal_places=2, max_digits=13)


class Rates(forms.Form):
    basis = forms.ChoiceField(label="Máximo de referencia", choices=BASIS.items())
    rate = amount("Comisión de éxito (%)")
    mode = forms.ChoiceField(label="Base del gestor", choices=MODE.items())
    manager = amount("Porcentaje del gestor (%)")
    every = forms.IntegerField(label="Cobrar cada cuántos cortes", min_value=1, max_value=365)
    mixed = forms.ChoiceField(label="Si el fondo no cubre la comisión", choices=MIXED.items())

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        try:
            data["terms"] = performance.terms(int(data["rate"]*100), int(data["manager"]*100),
                basis=data["basis"], mode=data["mode"], every=data["every"], mixed=data["mixed"],
                own=data.get("own", 0))
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc
        return data


class Sample(Rates):
    capital = amount("Capital actual (USD)", Decimal("0.01"), 10**9)
    deficit = amount("Pérdida por recuperar (USD)", 0, 10**9)
    extra = amount("Nuevo aporte (USD)", 0, 10**9)
    result = amount("Resultado tras costes y swaps (USD)", -10**9, 10**9)
    index = forms.IntegerField(label="Número de corte desde el inicio", min_value=1, max_value=10**6)


class Plans(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return f"{obj.fund} · v{obj.revision} · cada {obj.interval_days} día(s)"


class Proposal(Rates):
    plan = Plans(label="Fondo y calendario", queryset=FundPlan.objects.none())
    reference = forms.RegexField(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z", label="Referencia única de la versión", max_length=64)
    own = forms.IntegerField(label="ID del gestor inversor (0 si no participa)", min_value=0, max_value=2**63-1)
    note = forms.CharField(label="Justificación interna, sin datos personales", min_length=6, max_length=200)
    confirm = forms.BooleanField(label="Confirmo la propuesta para segunda revisión")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["plan"].queryset = latest()


def sample(data):
    rule = data["terms"]
    weights = {"A": int(data["capital"]*100)}
    if data["extra"]:
        weights["B"] = int(data["extra"]*100)
    result = int(data["result"]*100)
    value = sum(weights.values())+result
    check(value >= 0, "La pérdida supera el capital de la simulación.")
    values = performance.split(value, weights)
    rows = {k: dict(capital=v, member=1, peak=v+(int(data["deficit"]*100) if k == "A" else 0),
                    rate=rule["rate"], manager=rule["manager"]) for k,v in weights.items()}
    charges = performance.assess(rows, values, dict.fromkeys(rows, rule), data["index"])
    def total(field):
        return sum(r[field] for r in charges.values())
    return dict(gross=usd(result), net=usd(result-total("fee")), fee=usd(total("fee")),
                trader=usd(total("trader")), broker=usd(total("broker")), base=usd(total("base")),
                estimate=usd(total("estimate")), peak=usd(total("next_peak")),
                state=STATE[charges["A"]["state"]])


@transaction.atomic
def record(request, action, data):
    owner = OwnerRoot.objects.select_for_update().first()
    user = request.user
    signer = role(request)
    if not owner or not signer:
        raise PermissionDenied
    if action == "propose":
        if signer != "owner" or owner.user_id != user.pk:
            raise PermissionDenied
        plan = data["plan"]
        check(latest().filter(pk=plan.pk).exists(), "Revisa la última versión del fondo.")
        rule, ref = data["terms"], data["reference"]
        FeePolicy.objects.create(plan=plan, reference=ref, author=user.pk, terms=rule, note=data["note"],
            digest=seal(plan, ref, rule), staff_revision=staff_access.revision(user.pk))
        return "Propuesta guardada. Falta revisión independiente."
    if signer != "ops" or not OpsAdminProfile.objects.select_for_update().filter(
            user=user, singleton_enforcer=True).exists():
        raise PermissionDenied
    p = get_object_or_404(FeePolicy.objects.select_for_update(), digest=request.POST.get("digest",""))
    if p.author == user.pk or p.author != owner.user_id:
        raise PermissionDenied
    check(request.POST.get("confirm") == "yes" and latest().filter(pk=p.plan_id).exists()
          and not FeeDecision.objects.filter(policy=p).exists()
          and p.digest == seal(p.plan, p.reference, p.terms), "Revisa la versión y confirma la decisión.")
    check(p.staff_revision == staff_access.revision(p.author)
          and get_user_model().objects.filter(pk=p.author, is_staff=True, is_active=True).exists()
          and TOTPDevice.objects.filter(user_id=p.author, confirmed=True).exists(),
          "La primera firma perdió vigencia.")
    FeeDecision.objects.create(policy=p, reviewer=user.pk, accepted=action=="approve", digest=p.digest)
    return "Decisión registrada. No se activaron tarifas ni pagos."


def pct(n):
    return f"{n//100},{n%100:02d} %"


def explain(entries, *, staff=False):
    result = []
    for i, item in enumerate(entries, 1):
        fee = item.get("calculation")
        if not fee:
            continue
        r = dict(number=i, reference=item["contract"], version=item["agreement"].get("version"),
                 basis=BASIS[fee["basis"]], before=usd(fee["group_peak"]), after=usd(fee["next_group_peak"]),
                 base=usd(fee["base"]), rate=pct(fee["rate"]), fee=usd(fee["fee"]),
                 net=usd(item["net"]), state=STATE[fee["state"]], every=fee["every"])
        if staff:
            r.update(manager=usd(fee["trader"]), broker=usd(fee["broker"]), mode=MODE[fee["mode"]],
                     share=pct(fee["manager"]))
        result.append(r)
    return result


def compare(record):
    doc, groups = selected(record)
    entries = [entry for group in groups for entry in group]
    if not entries or not all("calculation" in r for r in entries):
        return [], "Cierre anterior al desglose de comisiones o sin participaciones."
    for key, value in (("manager", "trader"), ("broker", "broker"), ("fee", "fee")):
        check(sum(r["calculation"][value] for r in entries) == doc[key+"_cents"],
              "El desglose no coincide con el cierre.")
    return [explain(group, staff=True) for group in groups], ""


@never_cache
@staff_require_2fa
@require_http_methods(["GET","POST"])
def panel(request, admin_site):
    signer = role(request)
    if not signer:
        raise PermissionDenied
    action = request.POST.get("action") if request.method == "POST" else None
    if request.method == "POST" and (request.GET or action not in ("propose","approve","reject","sample")
            or any(len(values)!=1 for _,values in request.POST.lists())):
        raise Http404
    if action == "propose" and signer != "owner":
        raise PermissionDenied
    defaults = dict(rate="20", manager="75", basis="member", mode="share", mixed="review", every=1,
                    index=1, capital="1000", deficit="0", extra="0", result="100")
    form = Sample(request.POST if action=="sample" else defaults)
    proposal = Proposal(request.POST if action=="propose" else None, initial={"basis":"member","mixed":"review"})
    report, error, audit, warning = None, "", [], ""
    try:
        if action in ("approve","reject") or (action=="propose" and proposal.is_valid()):
            note = record(request, action, getattr(proposal, "cleaned_data", {}))
            messages.success(request, note)
            return redirect("admin:pamm_fees")
        if form.is_valid():
            report = sample(form.cleaned_data)
    except IntegrityError:
        error = "Referencia o decisión ya registrada. Actualiza el historial."
    except ValueError as exc:
        error = str(exc)
    history = Paginator(FeePolicy.objects.select_related("decision","plan").order_by("-pk"), 12).get_page(request.GET.get("page"))
    for p in history:
        t = p.terms
        own = f'Capital del gestor exento (ID {t["own"]})' if t["own"] else "Gestor sin aporte"
        p.description = (f'{pct(t["rate"])} · Gestor {pct(t["manager"])} {MODE[t["mode"]].lower()} · '
                         f'{BASIS[t["basis"]]} · Cada {t["every"]} corte(s) · {MIXED[t["mixed"]]} · {own}')
    records = distribution.effective().select_related("proof__close").order_by("-pk")
    cut = request.GET.get("cut")
    if cut is not None:
        if not cut.isascii() or not cut.isdigit() or len(cut)>18:
            raise Http404
        item = get_object_or_404(records, pk=int(cut))
        try:
            audit, warning = compare(item)
        except (KeyError, ValueError, TypeError):
            warning = "Revisar los comprobantes y el cierre. Se ocultan los importes sin conciliar."
    return render(request, "pamm_config/fees.html", dict(admin_site.each_context(request),
        title="Centro de Comisiones PAMM", owner=signer=="owner", form=form, proposal=proposal,
        error=error, history=history, report=report, audit=audit, warning=warning,
        records=Paginator(records,12).get_page(request.GET.get("closures"))))
