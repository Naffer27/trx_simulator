"""Review one sealed submission at a time, through the existing staff site."""
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import KYCProfile, ResidenceProof, TOTPDevice
from .residence import REASONS, enabled, expired, read_proof
from .two_factor import totp_session_verified


@admin.register(ResidenceProof)
class ResidenceAdmin(admin.ModelAdmin):
    list_display = ("id", "profile_id", "state", "submitted_at", "valid_until", "reviewed_at")
    list_filter = ("state",)
    actions = None
    readonly_fields = ("profile", "issued", "valid_until", "state", "submitted_at",
                       "reviewer", "reviewed_at", "reason")

    def get_queryset(self, request):
        return super().get_queryset(request).defer("evidence").exclude(profile__user=request.user)

    def has_view_permission(self, request, obj=None):
        return (enabled() and request.user.is_staff and request.user.is_active
                and totp_session_verified(request)
                and request.user.has_perm("simulator.view_kycprofile")
                and super().has_view_permission(request, obj)
                and TOTPDevice.objects.filter(user=request.user, confirmed=True).exists()
                and (obj is None or request.user.pk != obj.profile.user_id))

    def has_change_permission(self, request, obj=None):
        return (self.has_view_permission(request, obj)
                and request.user.has_perm("simulator.change_kycprofile")
                and super().has_change_permission(request, obj))

    def has_delete_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request):
        return False

    def get_urls(self):
        return [path("<int:pk>/comprobante/", self.admin_site.admin_view(self.document),
                     name="simulator_residenceproof_image")] + super().get_urls()

    def _read(self, request, pk):
        if not self.has_view_permission(request):
            raise PermissionDenied
        obj = get_object_or_404(ResidenceProof.objects.select_related("profile"),
                                pk=pk, profile__status=KYCProfile.STATUS_APPROVED)
        if not self.has_view_permission(request, obj):
            raise Http404
        return obj

    @sensitive_variables()
    def document(self, request, pk):
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        obj = self._read(request, pk)
        _, _, image = read_proof(obj)
        return HttpResponse(image, content_type="image/jpeg", headers={
            "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"})

    @sensitive_variables()
    def change_view(self, request, object_id, form_url="", extra_context=None):
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        if not object_id.isdecimal() or len(object_id) > 18:
            raise Http404
        obj = self._read(request, int(object_id))
        if request.method == "POST":
            return self.decide(request, obj)
        country, address, _ = read_proof(obj)
        return render(request, "admin/residence_review.html", {
            **self.admin_site.each_context(request), "title": str(obj), "proof": obj,
            "address": address, "country": country, "reasons": REASONS,
            "reviewable": (self.has_change_permission(request, obj) and not expired(obj)
                           and obj.state == ResidenceProof.State.PENDING
                           and not obj.profile.residence_proofs.filter(pk__gt=obj.pk).exists()),
            "discrepancy": country != obj.profile.country, "expired": expired(obj),
        })

    @transaction.atomic
    @sensitive_variables()
    def decide(self, request, obj):
        if not self.has_change_permission(request, obj):
            raise PermissionDenied
        profile = get_object_or_404(KYCProfile.objects.select_for_update(), pk=obj.profile_id,
                                    status=KYCProfile.STATUS_APPROVED)
        current = profile.residence_proofs.select_for_update().first()
        if (not current or current.pk != obj.pk or current.state != ResidenceProof.State.PENDING
                or expired(current) or profile.user_id == request.user.pk):
            return HttpResponse("El expediente cambió o venció. Vuelve a la lista.", status=409)
        country, _, _ = read_proof(current)
        decision = request.POST.get("decision")
        reason = request.POST.get("reason", "")
        if decision == ResidenceProof.State.APPROVED:
            if (country != profile.country or not country.strip() or reason
                    or request.POST.get("checked") != "yes"):
                return HttpResponseBadRequest("Confirma titular, domicilio, país y fecha.")
        elif decision != ResidenceProof.State.REJECTED or reason not in REASONS:
            return HttpResponseBadRequest("Selecciona un motivo de rechazo.")
        changed = ResidenceProof.objects.filter(pk=current.pk, state=ResidenceProof.State.PENDING).update(
            state=decision, reviewer=request.user, reviewed_at=timezone.now(), reason=reason)
        if changed != 1:
            return HttpResponse("Ya se revisó el comprobante.", status=409)
        self.log_change(request, current, f"Domicilio {decision} {reason}".strip())
        return redirect("admin:simulator_residenceproof_changelist")
