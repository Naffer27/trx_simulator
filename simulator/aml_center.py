"""Staff operations for the offline AML centre. No wallet, order or KYC mutations."""
import csv
import hashlib
import json
from datetime import date

from django import forms
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Avg, Exists, F, OuterRef, Q, Subquery
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables, sensitive_post_parameters

from . import aml, aml_screening as screen
from .aml_models import (AMLCheck, AMLProposal, AMLSource, ComplianceAlert as Alert,
                         ComplianceEntry, ComplianceRun, DueDiligence as Review)


class ImportList(forms.Form):
    kind = forms.ChoiceField(label="Categoría", choices=AMLSource._meta.get_field("kind").choices)
    authority = forms.CharField(label="Autoridad o catálogo", min_length=3, max_length=80)
    version = forms.CharField(label="Versión", max_length=60)
    issued = forms.DateField(label="Fecha de la lista", widget=forms.DateInput(attrs={"type": "date"}))
    valid_until = forms.DateField(label="Válida hasta", widget=forms.DateInput(attrs={"type": "date"}))
    upload = forms.FileField(label="Archivo CSV")

    def clean_authority(self):
        return " ".join(self.cleaned_data["authority"].upper().split())

    def clean(self):
        data = super().clean()
        today = timezone.localdate()
        if data.get("issued", today) > today or data.get("valid_until", today) < today:
            raise forms.ValidationError("La lista debe estar vigente hoy.")
        return data

    @sensitive_variables()
    def clean_upload(self):
        f = self.cleaned_data["upload"]
        if f.size > screen.LIMIT:
            raise forms.ValidationError("Máximo 8 MB.")
        raw = f.read()
        try:
            records = screen.parse(raw)
        except (ValueError, csv.Error, OverflowError):
            raise forms.ValidationError("Archivo inválido. Comprueba columnas, fechas y referencias únicas.") from None
        return hashlib.sha256(raw).hexdigest(), records


def totals():
    from .transaction_monitor import health
    sources = screen.catalog()
    latest = Review.objects.filter(~Exists(Review.objects.filter(profile_id=OuterRef("profile_id"), pk__gt=OuterRef("pk"))))
    last_entry = ComplianceEntry.objects.filter(alert_id=OuterRef("pk")).order_by("-pk")
    duration = Alert.objects.filter(state="closed").annotate(
        ended=Subquery(last_entry.values("created_at")[:1])
    ).aggregate(mean=Avg(F("ended") - F("created_at")))["mean"]
    return {"monitor":health(), "ready": screen.ready(sources),
            "hours": round(duration.total_seconds()/3600, 1) if duration is not None else None,
            "errors": Alert.objects.filter(source__startswith="screen:error:").exclude(state="closed").count(),
            "stale": sum(s.valid_until < timezone.localdate() for s in sources),
            "open": Alert.objects.exclude(state="closed").count(),
            "escalated": Alert.objects.filter(state="escalate").count(),
            "pending": AMLProposal.objects.filter(status="pending", review_id__in=latest.values("pk")).count(),
            "due": latest.filter(next_check__lte=timezone.localdate()).count(),
            "last": ComplianceRun.objects.filter(pk=1).values_list("last_success", flat=True).first()}


def authorized(site, request):
    return all(site.get_model_admin(m).has_view_permission(request) for m in (Review, Alert))


@sensitive_variables()
@sensitive_post_parameters()
def dashboard(request, model_admin):
    site = model_admin.admin_site
    if not authorized(site, request):
        raise PermissionDenied
    user = request.user
    can_prepare = model_admin.has_change_permission(request) and site.get_model_admin(Alert).has_change_permission(request)
    form = ImportList()
    if request.method == "POST":
        if not can_prepare:
            raise PermissionDenied
        if request.POST.get("action") == "approve":
            if not user.is_superuser:
                raise PermissionDenied
            with transaction.atomic():
                # Serialise publication and decisions on the same set of catalogue rows.
                rows = list(AMLSource.objects.select_for_update().order_by("pk").defer("payload"))
                target = next((s for s in rows if str(s.pk) == request.POST.get("source")), None)
                if (not target or target.author_id == user.pk or target.approved or
                        target.valid_until < timezone.localdate() or request.POST.get("confirm") != "yes" or
                        request.POST.get("digest") != target.digest or
                        any(s.approved and (s.kind, s.authority) == (target.kind, target.authority)
                            and (s.issued, s.pk) > (target.issued, target.pk) for s in rows)):
                    return HttpResponseBadRequest("Se necesita otra firma, una versión vigente y la validación de la fuente.")
                target.approved = timezone.now()
                target.approver_id = user.pk
                target.save(update_fields=["approver_id", "approved"])
                return redirect("admin:simulator_aml_center")
        if request.POST.get("action") != "upload":
            return HttpResponseBadRequest()
        form = ImportList(request.POST, request.FILES)
        if form.is_valid():
            fields = dict(form.cleaned_data)
            digest, records = fields.pop("upload")
            try:
                with transaction.atomic():
                    AMLSource.objects.create(**fields, digest=digest, records=len(records),
                        author_id=user.pk, payload=aml.encrypt("aml-list:" + digest, records))
            except IntegrityError:
                form.add_error(None, "El archivo o la versión ya están registrados.")
            else:
                return redirect("admin:simulator_aml_center")
    elif request.method != "GET":
        raise PermissionDenied
    pending = AMLProposal.objects.filter(status="pending").exclude(author_id=user.pk) if user.is_superuser else AMLProposal.objects.none()
    latest = Review.objects.exclude(profile__user=user).filter(
        ~Exists(Review.objects.filter(profile_id=OuterRef("profile_id"), pk__gt=OuterRef("pk"))))
    return render(request, "admin/aml_center.html", {
        **site.each_context(request), "title": "Centro AML", "metrics": totals(), "lab": screen.lab(),
        "form": form if can_prepare else None, "sources": screen.catalog(),
        "uploads": AMLSource.objects.filter(approved=None).defer("payload").order_by("-id") if user.is_superuser else (),
        "signatures": pending.filter(review_id__in=latest.values("pk")).order_by("created")[:50],
        "overdue": latest.filter(next_check__lte=timezone.localdate()).order_by("next_check")[:50],
        "today": timezone.localdate(),
    })


def proposal_data(p):
    return aml.decrypt(f"aml-proposal:{p.review_id}:{p.revision}:{p.author_id}", p.payload)[0]


def record(row, actor, data):
    blob = aml.encrypt(f"event:duediligence:{row.pk}:{actor.pk}",
                       {k: str(v) if v is not None else "" for k, v in data.items()})
    row.entries.create(author=actor, record=blob)


def requires_signature(row, data, check):
    info, _ = aml.details(row)
    previous = row.profile.declarations.filter(Q(pep__in=["possible", "match"]) |
                                                Q(sanctions__in=["possible", "match"])).exists()
    linked = Alert.objects.filter(user_id=row.profile.user_id, rule__in=("match", "pep")).exclude(state="closed").exists()
    return (previous or linked or data["pep"] == "match" or data["risk"] == "high"
            or info["pep"] != "no" or info.get("ties") in ("yes", "unsure") or check.candidate)


def propose(row, data, actor, check):
    row.revision += 1
    previous = row.state
    row.state = "review"
    row.save(update_fields=["revision", "state"])
    request = {k: str(v) if v is not None else "" for k, v in data.items()}
    payload = aml.encrypt(f"aml-proposal:{row.pk}:{row.revision}:{actor.pk}", request)
    AMLProposal.objects.create(review_id=row.pk, revision=row.revision, author_id=actor.pk,
                               check_id=check.pk, payload=payload)
    record(row, actor, {**data, "previous": previous, "state": "pendiente de segunda firma"})
    aml.flag(row.profile.user_id, Alert.Rule.MATCH, f"review:{row.pk}:{row.revision}")


def may_close(alert):
    if alert.rule not in ("match", "pep") and not alert.source.startswith("screen:"):
        return True
    from .models import KYCProfile
    profile = KYCProfile.objects.select_for_update().filter(user_id=alert.user_id).first()
    row = profile.declarations.first() if profile else None
    if (not row or row.state != "done" or row.sanctions != "negative" or row.pep not in ("match","negative")
            or not row.next_check or row.next_check <= timezone.localdate()):
        return False
    check = screen.current_check(row, profile, screen.catalog(lock=True))
    if not check or not check.complete or not row.reviewed_at or row.reviewed_at < check.created:
        return False
    if alert.rule in ("match", "pep"):
        return AMLProposal.objects.filter(review_id=row.pk, revision=row.revision-1, status="approved",
                                          check_id=check.pk).exists()
    return True
