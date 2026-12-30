"""Owner and nominated Ops only. No customer, account or order endpoints."""
from datetime import datetime, timezone as utc
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Subquery
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from simulator.models import OwnerRoot
from simulator.pamm_execution import PammExecutionUnavailable
from simulator.two_factor import staff_require_2fa
from .models import FundPlan, ReviewEvent, CloseProof
from .real_accounting import read_snapshot
from .real_books import approved_mode, role
from .rehearsal import sample, SCENARIOS
from .settlement import parse_instruments, gaps, calendar


class PlanForm(forms.Form):
    fund = forms.RegexField(r"^[A-Za-z][A-Za-z0-9_-]{1,39}$", label="Código de fondo",
                            widget=forms.TextInput(attrs={"placeholder": "FONDO-01"}))
    master = forms.RegexField(r"^[A-Za-z][A-Za-z0-9_-]{1,39}$", label="Alias de la cuenta maestra",
                              widget=forms.TextInput(attrs={"placeholder": "MAESTRA-01"}))
    first_period = forms.IntegerField(min_value=1, max_value=10**9, initial=1, label="Primer período")
    interval_days = forms.TypedChoiceField(choices=((1, "Diario"), (7, "Semanal")), coerce=int, label="Frecuencia")
    first_cut = forms.CharField(label="Primer corte en UTC", max_length=16,
                                widget=forms.TextInput(attrs={"type": "datetime-local"}))
    instruments = forms.CharField(max_length=6000, label="Instrumentos",
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "EURUSD 100000 0.01 10 0.01"}))
    previous = forms.IntegerField(min_value=0, initial=0, widget=forms.HiddenInput)

    def clean_fund(self):
        return self.cleaned_data["fund"].upper()

    def clean_master(self):
        return self.cleaned_data["master"].upper()

    def clean_first_cut(self):
        try:
            return datetime.strptime(self.cleaned_data["first_cut"], "%Y-%m-%dT%H:%M").replace(tzinfo=utc.utc)
        except ValueError:
            raise forms.ValidationError("Usa una fecha y hora válidas en UTC.")

    def clean_instruments(self):
        try:
            return parse_instruments(self.cleaned_data["instruments"])
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc


def initial(plan):
    return dict(fund=plan.fund, master=plan.master, first_period=plan.first_period,
                first_cut=plan.first_cut.astimezone(utc.utc).strftime("%Y-%m-%dT%H:%M"),
                previous=plan.revision, interval_days=plan.interval_days,
                instruments="\n".join(" ".join([s, *(v[k] for k in ("contract", "min", "max", "step"))])
                                      for s, v in plan.instruments.items()))


def latest():
    versions = FundPlan.objects.filter(fund=OuterRef("fund")).order_by("-revision")
    return FundPlan.objects.filter(pk=Subquery(versions.values("pk")[:1])).order_by("fund")


def open_cases():
    history = ReviewEvent.objects.filter(case=OuterRef("case")).order_by("-step")
    return ReviewEvent.objects.filter(pk=Subquery(history.values("pk")[:1]),
        action__in=["incident", "owned"]).select_related("plan").order_by("-pk")


def number(value):
    if not value or not value.isascii() or not value.isdigit() or len(value) > 18:
        raise ValueError("Selecciona una ficha vigente.")
    return int(value)


@transaction.atomic
def process(request, form):
    post = request.POST
    action = post.get("action")
    fields = {"draft": set(form.fields), "sample": {"plan", "scenario"},
              "take": {"event"}, "resolve": {"event", "reason"}}
    if (action not in fields or request.FILES or set(post) - {"csrfmiddlewaretoken", "action"} != fields[action]
            or any(len(values) != 1 for _, values in post.lists())):
        raise ValueError("Revisa los campos enviados.")
    if not OwnerRoot.objects.select_for_update().first():
        raise PermissionDenied
    signer = role(request)
    if not signer or (action == "draft" and signer != "owner"):
        raise PermissionDenied
    actor = request.user.pk
    if action == "draft":
        if not form.is_valid():
            return None
        data = form.cleaned_data.copy()
        revision = data.pop("previous")
        old = latest().filter(fund=data["fund"]).first()
        if revision != (old.revision if old else 0):
            raise ValueError("La ficha cambió. Abre la versión vigente antes de guardar.")
        if latest().filter(master=data["master"]).exclude(fund=data["fund"]).exists():
            raise ValueError("El alias ya está reservado por otra ficha.")
        plan = FundPlan.objects.create(**data, revision=revision + 1, author=actor)
        ReviewEvent.objects.create(plan=plan, case=uuid4().hex, step=1, actor=actor, action="draft",
                                    detail={"result": "Ficha guardada. La LP sigue desconectada."})
        return "Ficha guardada para ensayos."
    if action == "sample":
        plan = latest().filter(pk=number(post.get("plan"))).first()
        scenario = post.get("scenario")
        if not plan or scenario not in SCENARIOS:
            raise ValueError("Selecciona la última versión y un escenario.")
        result = sample(plan, scenario)
        result["scenario"] = SCENARIOS[scenario]
        ReviewEvent.objects.create(plan=plan, actor=actor, action="pass" if result["ok"] else "incident",
                                    case=uuid4().hex, step=1, detail=result)
        return result["result"]
    event = open_cases().filter(pk=number(post.get("event"))).first()
    if not event:
        raise ValueError("La incidencia cambió. Recarga el panel.")
    if action == "take":
        if event.action != "incident":
            raise ValueError("La incidencia ya tiene responsable.")
        detail = {**event.detail, "owner": signer, "result": event.detail["result"]}
        state = "owned"
    else:
        reason = post.get("reason", "").strip()
        if event.action != "owned" or event.actor != actor:
            raise PermissionDenied
        if not 8 <= len(reason) <= 240:
            raise ValueError("Documenta la solución en 8 a 240 caracteres.")
        current = latest().get(fund=event.plan.fund)
        result = sample(current, "ok")
        result["recovered_revision"] = current.revision
        if not result["ok"]:
            raise ValueError("El nuevo ensayo no cuadró. La incidencia sigue abierta.")
        detail = {**result, "owner": signer, "scenario": event.detail["scenario"], "reason": reason}
        state = "resolved"
    ReviewEvent.objects.create(plan=event.plan, actor=actor, step=event.step + 1, case=event.case,
                                action=state, detail=detail)
    return "Incidencia asumida." if state == "owned" else "Cierre de ensayo verificado y documentado."


@never_cache
@staff_require_2fa
@require_http_methods(["GET", "POST"])
def panel(request, admin_site):
    signer = role(request)
    if not signer:
        raise PermissionDenied
    edit = request.GET.get("edit", "")
    selected = latest().filter(pk=int(edit)).first() if edit.isascii() and edit.isdigit() and len(edit) < 19 else None
    form = PlanForm(request.POST if request.POST.get("action") == "draft" else None,
                    initial=initial(selected) if selected else None)
    error = ""
    if request.method == "POST":
        try:
            if request.GET:
                raise ValueError("Envía el formulario desde su ruta principal.")
            result = process(request, form)
            if result:
                messages.info(request, result)
                return redirect("admin:pamm_real_control")
            error = "Revisa la ficha."
        except (IntegrityError, PammExecutionUnavailable, ValueError) as exc:
            error = "Se modificó el historial. Recarga el panel." if isinstance(exc, IntegrityError) else str(exc)
    plans = list(latest())
    for plan in plans:
        due = gaps([], calendar(plan))
        plan.due = due[0][1] if due else None
    snapshot = read_snapshot()
    summary = {}
    for row in snapshot["closures"]:
        fund = row["fund_id"]
        summary.setdefault(fund, {"fund": fund, "missing": snapshot["missing"].get(fund, [])})
        summary[fund]["last"] = max(row["period"], summary[fund].get("last", 0))
    cases = open_cases()
    context = dict(admin_site.each_context(request), title="Centro de Conciliación PAMM REAL",
        owner=signer == "owner", plans=plans, form=form, mode=approved_mode(), error=error,
        histories=ReviewEvent.objects.select_related("plan").order_by("-pk")[:30],
        cases=cases[:50], incidents=cases.count(), scenarios=SCENARIOS.items(), edit=selected,
        proofs=CloseProof.objects.select_related("close").defer("evidence", "projection").order_by("-pk")[:20],
        actual=summary.values(), missing=len(snapshot["missing"]), count=snapshot["count"])
    return render(request, "pamm_config/control.html", context, status=400 if error else 200)
