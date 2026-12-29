"""Manual review in Admin. Single and multiple selections share the same workflow."""
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters

from .identity import Decision, decide, verified
from .models import KYCProfile, KYCRequirement, KYCReview


@admin.register(KYCRequirement)
class RequirementAdmin(admin.ModelAdmin):
    list_display = ("document_type", "number", "back", "selfie", "updated_at")
    actions = None
    fieldsets = (("Requisitos para próximos envíos", {
        "description": ("El frente siempre es obligatorio. Sin una regla, las otras tres opciones son "
                        "voluntarias. Cambiar una regla conserva las solicitudes anteriores. "
                        "Para volver al criterio básico, desmarca las tres opciones."),
        "fields": ("document_type", "number", "back", "selfie")}),)

    def get_readonly_fields(self, request, obj=None):
        return ("document_type",) if obj else ()

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser and verified(request)

    has_change_permission = has_view_permission
    has_add_permission = has_view_permission


@admin.register(KYCProfile)
class KYCProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "status", "legal_name", "country", "document_type",
                    "submitted_at", "reviewed_at", "reviewed_by")
    list_filter = ("status", "country", "document_type")
    search_fields = ("user__username", "user__email", "legal_name")
    ordering = ("-submitted_at", "-created_at")
    actions = ["approve_kyc", "reject_kyc"]

    def has_change_permission(self, request, obj=None):
        return (super().has_change_permission(request, obj)
                and (obj is None or obj.user_id != request.user.pk))

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @method_decorator(csrf_protect)
    @method_decorator(sensitive_post_parameters())
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if not object_id or not str(object_id).isdecimal():
            raise Http404
        profile = get_object_or_404(self.get_queryset(request), pk=object_id)
        if not self.has_view_permission(request, profile):
            raise PermissionDenied
        return self.review(request, [profile])

    @admin.action(permissions=["change"], description="Revisar para aprobar")
    def approve_kyc(self, request, queryset):
        return self.batch(request, queryset, "approved")

    @admin.action(permissions=["change"], description="Revisar para rechazar")
    def reject_kyc(self, request, queryset):
        return self.batch(request, queryset, "rejected")

    def batch(self, request, queryset, preset):
        rows = list(queryset.exclude(user_id=request.user.pk).filter(status="pending").order_by("pk")[:21])
        if not rows or len(rows) > 20:
            self.message_user(request, "Selecciona entre 1 y 20 expedientes pendientes de otros usuarios.", messages.WARNING)
            return
        if not self.has_change_permission(request) or not verified(request):
            raise PermissionDenied
        if request.POST.get("confirm_kyc") and (
                sorted(request.POST.getlist("_selected_action")) != sorted(str(p.pk) for p in rows)):
            self.message_user(request, "Cambió la selección. Vuelve a revisar los expedientes.", messages.ERROR)
            return
        return self.review(request, rows, preset)

    @method_decorator(sensitive_post_parameters())
    def review(self, request, rows, preset=None):
        submitted = request.method == "POST" and (not preset or request.POST.get("confirm_kyc"))
        if submitted and (not request.POST.get("confirm_kyc") or not verified(request)):
            raise PermissionDenied
        cards, forms, errors = [], {}, []
        for profile in rows:
            editable = (profile.is_pending and self.has_change_permission(request, profile)
                        and verified(request))
            if submitted and not editable:
                raise PermissionDenied
            form = None
            if editable:
                form = Decision(profile, request.user, request.POST if submitted else None, preset)
                forms[profile.pk] = form
            history = list(KYCReview.objects.filter(profile_id=profile.pk).order_by("-submitted_at"))
            docs = [(key, label) for key, label in (("document_front", "Frente"),
                    ("document_back", "Reverso"), ("selfie", "Selfie")) if getattr(profile, key)]
            from .privacy import can_read, trace
            from .privacy_vault import masked
            profile.privacy_number = masked(profile)
            from .privacy_models import PrivacyVersion
            profile.privacy_versions = list(PrivacyVersion.objects.filter(profile_id=profile.pk)
                                            .order_by("-pk").values("pk","submitted","originals","encrypted_files"))
            profile.can_reveal = can_read(request, profile, reveal=True)
            profile.can_open = can_read(request, profile)
            if not profile.can_open:
                docs = []
            trace(request.user, "ficha", "identity", profile.pk)
            required = next((entry.required for entry in history if entry.submitted_at == profile.submitted_at), [])
            labels = {"document_number": "número", "document_back": "reverso", "selfie": "selfie"}
            cards.append((profile, form, docs, history, [labels[k] for k in required]))
        if submitted and all([form.is_valid() for form in forms.values()]):
            try:
                count = decide(request, forms)
            except ValidationError as exc:
                errors = exc.messages
            else:
                self.message_user(request, f"Decisiones registradas en {count} expediente(s).")
                return redirect("admin:simulator_kycprofile_changelist")
        request.current_app = self.admin_site.name
        return TemplateResponse(request, "admin/identity_review.html", {
            **self.admin_site.each_context(request), "title": "Revisión de identidad",
            "opts": self.model._meta, "cards": cards, "allow": bool(forms), "errors": errors,
            "action": {"approved": "approve_kyc", "rejected": "reject_kyc"}.get(preset),
            "rules": reverse("admin:simulator_kycrequirement_changelist") if request.user.is_superuser else "",
        })
