"""Manual review and escalation. No automatic sanctions or PEP clearance."""
from datetime import date
from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from . import aml, aml_center as center, aml_screening as screen
from .aml_models import AMLCheck, AMLProposal, ComplianceAlert as Alert, ComplianceRun, CountryRule, DueDiligence as Review
from .models import KYCProfile, TOTPDevice
from .two_factor import totp_session_verified


def verified(request):
    u = request.user
    return (u.is_active and u.is_staff and aml.enabled() and totp_session_verified(request)
            and TOTPDevice.objects.filter(user=u, confirmed=True).exists())


class CountryForm(forms.ModelForm):
    code = forms.ChoiceField(label="País", choices=aml.options(aml.COUNTRIES))
    confirm = forms.BooleanField(required=False, label="Confirmo la política para nuevas entradas reales")

    class Meta:
        model = CountryRule
        fields = ("code", "min_age", "restricted", "enforce", "reference")

    def clean(self):
        data = super().clean()
        if data.get("enforce") and (not data.get("confirm") or
                                    not (data.get("restricted") or data.get("min_age"))):
            raise forms.ValidationError("Confirma la aplicación y configura una restricción o una edad.")
        return data


@admin.register(CountryRule)
class CountryAdmin(admin.ModelAdmin):
    form = CountryForm
    list_display = ("code", "min_age", "restricted", "enforce", "updated_at")
    actions = None

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser and verified(request)

    has_change_permission = has_view_permission
    has_add_permission = has_view_permission

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        return ("code",) if obj else ()


class Decision(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    reason = forms.CharField(label="Fundamento de la decisión", min_length=8, max_length=900,
                             widget=forms.Textarea(attrs={"rows": 3}))


class ReviewForm(Decision):
    risk = forms.ChoiceField(label="Riesgo evaluado", choices=[("", "—")] + Review.Risk.choices)
    pep = forms.ChoiceField(label="Comprobación PEP", choices=Review.Result.choices)
    sanctions = forms.ChoiceField(label="Comprobación de sanciones", choices=Review.Result.choices)
    source = forms.CharField(label="PEP · fuente y referencia", max_length=180, required=False)
    checked = forms.DateField(label="PEP · fecha de consulta", required=False, input_formats=["%Y-%m-%d"],
                               widget=forms.DateInput(format="%Y-%m-%d", attrs={"type":"date"}))
    sanctions_source = forms.CharField(label="Sanciones · fuente y referencia", min_length=4, max_length=180, required=False)
    sanctions_checked = forms.DateField(label="Sanciones · fecha de consulta", required=False, input_formats=["%Y-%m-%d"],
                                         widget=forms.DateInput(format="%Y-%m-%d", attrs={"type":"date"}))
    enhanced = forms.CharField(label="Revisión reforzada · cargo, vínculos, patrimonio y origen de fondos",
                               min_length=15, max_length=900, required=False, widget=forms.Textarea(attrs={"rows": 3}))
    position = forms.CharField(label="PEP · cargo y organismo", max_length=180, required=False)
    territory = forms.ChoiceField(label="PEP · país del cargo", choices=aml.options(aml.COUNTRIES), required=False)
    dates = forms.CharField(label="PEP · periodo del cargo", max_length=120, required=False)
    screening = forms.IntegerField(required=False, min_value=1, widget=forms.HiddenInput)
    next_check = forms.DateField(label="Volver a revisar el", input_formats=["%Y-%m-%d"],
                                 widget=forms.DateInput(format="%Y-%m-%d", attrs={"type":"date"}))
    state = forms.ChoiceField(label="Decisión", choices=[("", "—")] + Review.State.choices[1:])

    def clean(self):
        data = super().clean()
        today = timezone.localdate()
        if data.get("next_check") and data["next_check"] <= today:
            self.add_error("next_check", "Debe ser posterior a hoy.")
        results = {data.get("pep"), data.get("sanctions")}
        for kind, source, checked in (("pep","source","checked"), ("sanctions","sanctions_source","sanctions_checked")):
            if data.get(kind) != "pending" and (len(screen.normalize(data.get(source, ""))) < 4 or not data.get(checked)):
                self.add_error(source, "Indica la fuente, la referencia y la fecha de esta comprobación.")
            if data.get(checked) and data[checked] > today:
                self.add_error(checked, "No se admite una consulta futura.")
        if data.get("source") and screen.normalize(data["source"]) == screen.normalize(data.get("sanctions_source", "")):
            raise forms.ValidationError("Documenta por separado las dos consultas.")
        if data.get("pep") == "match" and data.get("state") == Review.State.DONE and (
                data.get("risk") != "high" or not all(data.get(k) for k in ("enhanced","position","territory","dates"))):
            raise forms.ValidationError("Una PEP confirmada requiere cargo, país, periodo, riesgo alto, revisión reforzada y otra firma.")
        if data.get("state") == Review.State.DONE and (
                results & {"pending", "possible"} or data.get("sanctions") == "match"):
            raise forms.ValidationError("Queda una comprobación pendiente o una coincidencia por investigar.")
        return data


class CaseForm(Decision):
    state = forms.ChoiceField(label="Actuación", choices=[("", "—")] + Alert.State.choices[1:])


class Restricted(admin.ModelAdmin):
    actions = None
    list_per_page = 35

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return (verified(request) and request.user.has_perm("simulator.view_kycprofile")
                and super().has_view_permission(request, obj)
                and (not obj or self.owner(obj) != request.user.pk))

    def has_change_permission(self, request, obj=None):
        return (self.has_view_permission(request, obj) and request.user.has_perm("simulator.change_kycprofile")
                and super().has_change_permission(request, obj))

    def read(self, request, pk):
        if not self.has_view_permission(request):
            raise PermissionDenied
        if not str(pk).isdecimal() or len(str(pk)) > 18:
            raise Http404
        item = get_object_or_404(self.get_queryset(request), pk=pk)
        if self.owner(item) == request.user.pk:
            raise Http404
        return item

    def history_view(self, request, object_id, extra_context=None):
        return redirect("admin:simulator_" + self.model._meta.model_name + "_change",
                        self.read(request, object_id).pk)

    @method_decorator(sensitive_post_parameters())
    @sensitive_variables()
    def change_view(self, request, object_id, form_url="", extra_context=None):
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        obj = self.read(request, object_id)
        editable = self.has_change_permission(request, obj) and self.current(obj)
        if request.method == "POST":
            if not self.has_change_permission(request, obj):
                raise PermissionDenied
            return self.decide(request, obj)
        entries = [(row, aml.decrypt(f"event:{self.model._meta.model_name}:{obj.pk}:{row.author_id}",
                                      row.record)[0]) for row in obj.entries.order_by("-id")[:40]]
        ctx = {**self.admin_site.each_context(request), "title": str(obj), "obj": obj,
               "owner": self.owner(obj), "entries": entries,
               "form": self.form_type(initial={"revision": obj.revision}) if editable else None}
        extra = self.context(obj)
        if self.model is Alert:
            from .transaction_admin import details
            extra.update(details(request,obj))
        if self.model is Review:
            check = extra.get("check")
            if ctx["form"] and check:
                ctx["form"].initial["screening"] = check.pk
            pending = AMLProposal.objects.filter(review_id=obj.pk, revision=obj.revision, status="pending").first()
            extra["editable"] = editable
            if pending:
                extra.update(proposal=pending, proposed=center.proposal_data(pending),
                             may_sign=editable and request.user.is_superuser and pending.author_id != request.user.pk,
                             may_cancel=editable and pending.author_id == request.user.pk)
                ctx["form"] = None
        return render(request, self.page, {**ctx, **extra})

    @transaction.atomic
    @sensitive_variables()
    def decide(self, request, obj):
        if self.model is Review:
            KYCProfile.objects.select_for_update().get(pk=obj.profile_id)
        row = get_object_or_404(self.model.objects.select_for_update(), pk=obj.pk)
        if not self.has_change_permission(request, row):
            raise PermissionDenied
        action = request.POST.get("action", "decide")
        proposed = None
        payload = request.POST
        if self.model is Review:
            if not self.current(row) or request.POST.get("revision") != str(row.revision):
                return HttpResponse("Recarga el expediente actualizado.", status=409)
            if action == "screen":
                screen.inspect(row, row.profile, screen.catalog(lock=True))
                self.log_change(request, row, "Cotejo con el catálogo interno")
                return redirect("admin:simulator_duediligence_change", row.pk)
            proposed = AMLProposal.objects.select_for_update().filter(
                review_id=row.pk, revision=row.revision, status="pending").first()
            if proposed:
                if (request.POST.get("proposal") != str(proposed.pk) or action not in ("approve", "reject", "cancel")):
                    return HttpResponse("Hay una decisión pendiente.", status=409)
                if action == "cancel":
                    if proposed.author_id != request.user.pk:
                        raise PermissionDenied
                elif not request.user.is_superuser or proposed.author_id == request.user.pk:
                    raise PermissionDenied
                sign_reason = request.POST.get("sign_reason", "").strip()
                if not 8 <= len(sign_reason) <= 900:
                    return HttpResponseBadRequest("Justifica la segunda revisión o la retirada.")
                if action != "approve":
                    proposed.status = "cancelled" if action == "cancel" else "rejected"
                    proposed.decided = timezone.now()
                    proposed.signer_id = None if action == "cancel" else request.user.pk
                    proposed.save(update_fields=["status","signer_id","decided"])
                    row.revision += 1
                    row.save(update_fields=["revision"])
                    center.record(row, request.user, {"previous":"propuesta", "state":proposed.status, "reason":sign_reason})
                    self.log_change(request, row, "Propuesta devuelta a revisión")
                    return redirect("admin:simulator_duediligence_change", row.pk)
                payload = dict(center.proposal_data(proposed), revision=str(row.revision))
            elif action != "decide":
                return HttpResponse("La propuesta ya no está vigente.", status=409)
        form = self.form_type(payload)
        if not form.is_valid():
            return HttpResponse(" ".join(str(m) for errors in form.errors.values() for m in errors),
                                status=400, content_type="text/plain")
        data = form.cleaned_data
        if not self.current(row) or row.revision != data["revision"]:
            return HttpResponse("Otro revisor ya actualizó este registro. Recarga la lista.", status=409)
        issue = self.validate(row, data)
        if issue:
            return HttpResponse(issue, status=400, content_type="text/plain")
        if self.model is Review and data["state"] == Review.State.DONE:
            check = screen.current_check(row, row.profile, screen.catalog(lock=True))
            if not check or not check.complete or data["screening"] != check.pk:
                return HttpResponseBadRequest("Se requieren listas vigentes y un cotejo actualizado. Recarga y revisa el expediente.")
            if min(data["checked"], data["sanctions_checked"]) < timezone.localdate(check.created):
                return HttpResponseBadRequest("Documenta las comprobaciones posteriores al cotejo vigente.")
            if proposed:
                if proposed.check_id != check.pk:
                    return HttpResponse("Ha cambiado el cotejo.", status=409)
                proposed.status = "approved"
                proposed.signer_id = request.user.pk
                proposed.decided = timezone.now()
                proposed.save(update_fields=["status", "signer_id", "decided"])
                data.update(sign_reason=sign_reason, proposed_by=proposed.author_id)
            elif center.requires_signature(row, data, check):
                if not data.get("enhanced"):
                    return HttpResponseBadRequest("Documenta la revisión reforzada antes de solicitar la segunda firma.")
                center.propose(row, data, request.user, check)
                self.log_change(request, row, "Revisión independiente solicitada")
                return redirect("admin:simulator_duediligence_change", row.pk)
        previous = row.state
        row.state = data["state"]
        row.revision += 1
        row.reviewer = request.user
        fields = ["state", "revision", "reviewer"]
        if self.model is Review:
            row.reviewed_at = timezone.now()
            fields.append("reviewed_at")
            for key in ("risk","pep","sanctions","next_check"):
                setattr(row, key, data[key])
                fields.append(key)
            if row.state != "done" and {row.pep, row.sanctions} & {"possible","match"}:
                aml.flag(self.owner(row), Alert.Rule.MATCH, f"review:{row.pk}:{row.revision}")
        row.save(update_fields=fields)
        record = aml.encrypt(f"event:{self.model._meta.model_name}:{row.pk}:{request.user.pk}",
                             {"previous":previous, **{k:str(v or "") for k,v in data.items()}})
        row.entries.create(author=request.user, record=record)
        self.log_change(request, row, f"{previous} → {row.state} · {row.revision}")
        return redirect("admin:simulator_" + self.model._meta.model_name + "_changelist")


@admin.register(Review)
class ReviewAdmin(Restricted):
    change_list_template = "admin/aml_list.html"
    form_type = ReviewForm
    page = "admin/aml_review.html"
    list_display = ("id", "profile_id", "country", "recorded_state", "risk", "sanctions", "pep", "expires", "next_check")
    list_filter = ("state", "risk", "pep", "sanctions", "country")

    @admin.display(description="Decisión registrada", ordering="state")
    def recorded_state(self, obj):
        if obj.state != "done":
            return obj.get_state_display()
        return "Revisada · comprobar vigencia en detalle"

    def get_queryset(self, request):
        return super().get_queryset(request).defer("data").exclude(profile__user=request.user)

    def owner(self, obj):
        return obj.profile.user_id

    def current(self, obj):
        return not obj.profile.declarations.filter(pk__gt=obj.pk).exists()

    def validate(self, obj, data):
        info, _ = aml.details(obj)
        if data["state"] != Review.State.DONE:
            for field in ("pep","sanctions"):
                old = getattr(obj, field)
                if (old == "match" and data[field] != "match") or (
                        old == "possible" and data[field] not in ("possible","match")):
                    return "Una coincidencia requiere una resolución con segunda firma."
        if data["state"] == Review.State.DONE:
            issue = screen.problem(obj, obj.profile)
            if issue:
                return issue
            if obj.profile.status != KYCProfile.STATUS_APPROVED or not obj.country or (
                    aml.country_code(obj.profile.country) != obj.country or
                    info["issued_for"] != (obj.profile.submitted_at.isoformat() if obj.profile.submitted_at else "")):
                return "Revisa el país, la vigencia y la aprobación del expediente de identidad."
            if obj.expires and obj.expires < timezone.localdate():
                return "Solicita un documento vigente."
            if min(data["checked"], data["sanctions_checked"]) < timezone.localdate(obj.submitted_at):
                return "La consulta debe cubrir la declaración vigente."
        return None

    @sensitive_variables()
    def context(self, obj):
        info, image = aml.details(obj)
        sources = screen.catalog()
        check = screen.current_check(obj, obj.profile, sources)
        issue = screen.problem(obj, obj.profile)
        if obj.next_check and obj.next_check <= timezone.localdate():
            issue = issue or "Revisión periódica pendiente."
        if not self.current(obj):
            issue = "Declaración histórica."
        return {"check":check, "reports":screen.snapshot(check) if check else [],
                "issue":issue, "ties":aml.PEP.get(info.get("ties"), ("Sin declarar",))[0],
                "valid_now": bool(not issue and obj.state == "done" and check and check.complete
                                  and obj.reviewed_at and check.created <= obj.reviewed_at),
                "info": info, "image": bool(image), "age": aml.years(date.fromisoformat(info["birth"]), timezone.localdate()),
                "purpose": aml.PURPOSES[info["purpose"]][0], "funds": aml.SOURCES[info["source"]][0],
                "pep": aml.PEP[info["pep"]][0]}

    def get_urls(self):
        return [path("centro/", self.admin_site.admin_view(self.center), name="simulator_aml_center"),
                path("<int:pk>/renovacion/", self.admin_site.admin_view(self.image_view),
                     name="simulator_aml_image")] + super().get_urls()

    def center(self, request):
        return center.dashboard(request, self)

    @sensitive_variables()
    def image_view(self, request, pk):
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        _, image = aml.details(self.read(request, pk))
        if not image:
            raise Http404
        return HttpResponse(image, content_type="image/jpeg", headers={
            "Cache-Control":"private, no-store", "Referrer-Policy":"no-referrer",
            "X-Content-Type-Options":"nosniff", "Content-Security-Policy":"sandbox"})


@admin.register(Alert)
class AlertAdmin(Restricted):
    def get_urls(self):
        from .transaction_admin import config
        def monitor(request):
            return config(request, self)
        return [path("movimientos/", self.admin_site.admin_view(monitor),
                     name="simulator_transaction_monitor")] + super().get_urls()

    change_list_template = "admin/aml_list.html"
    form_type = CaseForm
    page = "admin/aml_case.html"
    list_display = ("id", "rule", "user_id", "created_at", "state", "reviewer_id")
    list_filter = ("state","rule")
    search_fields = ("=user__id",)

    def get_queryset(self, request):
        return super().get_queryset(request).exclude(user=request.user)

    def owner(self, obj):
        return obj.user_id

    def current(self, obj):
        return obj.state != Alert.State.CLOSED

    def validate(self, obj, data):
        if obj.state == Alert.State.NEW and data["state"] == Alert.State.CLOSED:
            return "Investiga la alerta antes de resolverla."
        if data["state"] == Alert.State.CLOSED and not center.may_close(obj):
            return "El expediente requiere un cotejo vigente y una resolución independiente antes del cierre."
        return None

    def context(self, obj):
        return {"last_run": ComplianceRun.objects.filter(pk=1).values_list("last_success", flat=True).first()}
