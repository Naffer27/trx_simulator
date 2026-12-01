"""Owner-only provisioning. No staff flags, customer accounts, or money writes."""
from django import forms
from django.contrib import admin
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from .models import InvestorReviewAccess, InvestorReviewEvent, TOTPDevice
from .permission_levels import is_owner_root
from .two_factor import totp_session_verified


class ReviewAccessForm(forms.ModelForm):
    new_password = forms.CharField(label='Contraseña de acceso', required=False,
        widget=forms.PasswordInput(render_value=False), min_length=12,
        help_text='Mínimo 12 caracteres. En una edición, dejar vacío conserva la contraseña. Nunca se muestra ni se envía por correo.')

    class Meta:
        model = InvestorReviewAccess
        fields = ('label', 'expires_at', 'full_review')

    def clean_new_password(self):
        value = self.cleaned_data.get('new_password', '')
        if self.instance._state.adding and not value:
            raise forms.ValidationError('Establece una contraseña para este acceso individual.')
        if value:
            validate_password(value)
        return value


@admin.register(InvestorReviewAccess)
class ReviewAccessAdmin(admin.ModelAdmin):
    form = ReviewAccessForm
    list_display = ('label', 'full_review', 'expires_at', 'revoked_at', 'totp_confirmed', 'last_access_at')
    fields = ('label', 'expires_at', 'full_review', 'new_password', 'id', 'portal', 'preview_link',
              'created_at', 'created_by', 'revoked_at', 'totp_confirmed', 'last_access_at',
              'confidentiality_accepted_at', 'confidentiality_version')
    readonly_fields = ('id', 'portal', 'preview_link', 'created_at', 'created_by',
                       'revoked_at', 'totp_confirmed', 'last_access_at',
                       'confidentiality_accepted_at', 'confidentiality_version')
    actions = ('revoke_access',)

    def has_module_permission(self, request):
        return request.user.is_active and is_owner_root(request.user)

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request) and (obj is None or not obj.revoked_at)

    def has_delete_permission(self, request, obj=None):
        return False

    def _gate(self, request):
        if not self.has_module_permission(request):
            raise PermissionDenied
        if not TOTPDevice.objects.filter(user=request.user, confirmed=True).exists():
            request.session['2fa_next'] = request.path
            return redirect('simulator:totp_setup')
        if not totp_session_verified(request):
            request.session['2fa_next'] = request.path
            return redirect('simulator:totp_verify')

    def changelist_view(self, request, extra_context=None):
        return self._gate(request) or super().changelist_view(request, extra_context)

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        return self._gate(request) or super().changeform_view(request, object_id, form_url, extra_context)

    @admin.display(description='Portal de revisión')
    def portal(self, obj):
        return format_html('<a href="{}">Abrir sala de revisión</a>', reverse('simulator:investor_review_login'))

    @admin.display(description='Antes de compartir')
    def preview_link(self, obj):
        return format_html('<a href="{}">Ver la vista previa con cifras reales</a>', reverse('simulator:investor_review_preview'))

    def save_model(self, request, obj, form, change):
        if not self.has_module_permission(request) or not totp_session_verified(request):
            raise PermissionDenied
        if not change:
            obj.created_by = request.user
        if form.cleaned_data.get('new_password'):
            obj.password_hash = make_password(form.cleaned_data['new_password'])
        super().save_model(request, obj, form, change)
        if 'full_review' in form.changed_data:
            InvestorReviewEvent.objects.create(access=obj, event='SCOPE_CHANGE')

    @admin.action(description='Revocar los accesos seleccionados', permissions=['change'])
    def revoke_access(self, request, queryset):
        if self._gate(request):
            raise PermissionDenied
        for obj in queryset.filter(revoked_at__isnull=True):
            obj.revoked_at = timezone.now()
            obj.save(update_fields=['revoked_at'])
            self.log_change(request, obj, 'Acceso temporal revocado por el dueño.')


@admin.register(InvestorReviewEvent)
class ReviewEventAdmin(admin.ModelAdmin):
    list_display = ('access', 'event', 'created_at', 'notice_version')
    list_filter = ('event',)
    readonly_fields = ('access', 'event', 'created_at', 'notice_version')
    actions = None

    def has_module_permission(self, request):
        return request.user.is_active and is_owner_root(request.user)

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        return ReviewAccessAdmin._gate(self, request) or super().changelist_view(request, extra_context)

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        return ReviewAccessAdmin._gate(self, request) or super().changeform_view(request, object_id, form_url, extra_context)
