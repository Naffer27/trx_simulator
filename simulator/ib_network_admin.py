from django import forms
from django.contrib import admin, messages
from django.shortcuts import redirect
from django.core.exceptions import ValidationError
from .models import IBNetworkLink, IBNetworkExecution, IBNetworkAccrual, IBNetworkCarry, IBNetworkPercentagePlan
from .ib_percentage import configure_percentage_plan
from .permission_levels import is_owner_root
from .ib_network import link_sub_ib, ancestors

class LinkForm(forms.ModelForm):
    class Meta:
        model = IBNetworkLink
        fields = ('child', 'parent', 'reason')
    def clean(self):
        data = super().clean()
        child, parent = data.get('child'), data.get('parent')
        if child and parent:
            if child.pk == parent.pk or child.pk in {r.pk for r in ancestors(parent)}:
                raise ValidationError('No se permiten autorreferencias ni ciclos.')
            if IBNetworkLink.objects.filter(child=child).exists():
                raise ValidationError('Este IB ya tiene un superior.')
        return data

@admin.register(IBNetworkLink)
class NetworkLinkAdmin(admin.ModelAdmin):
    form = LinkForm
    list_display = ('child', 'parent', 'created_at', 'created_by', 'reason')
    raw_id_fields = ('child', 'parent')
    search_fields = ('child__code', 'parent__code', 'child__user__username', 'parent__user__username')
    def get_readonly_fields(self, request, obj=None):
        return ('created_at', 'created_by') if obj is None else tuple(f.name for f in self.model._meta.fields)
    def has_change_permission(self, request, obj=None):
        return False
    def has_delete_permission(self, request, obj=None):
        return False
    def save_model(self, request, obj, form, change):
        link = link_sub_ib(obj.child, obj.parent, actor=request.user, reason=obj.reason)
        obj.pk = link.pk
        obj.created_by = request.user
        obj.created_at = link.created_at

class ReadOnlyNetworkAdmin(admin.ModelAdmin):
    def get_readonly_fields(self, request, obj=None):
        return tuple(f.name for f in self.model._meta.fields)
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False

@admin.register(IBNetworkAccrual)
class AccrualAdmin(ReadOnlyNetworkAdmin):
    list_display = ('id', 'execution', 'referral', 'level', 'exact_amount', 'obligation')
    list_filter = ('level',)
    search_fields = ('referral__code',)

admin.site.register(IBNetworkExecution, ReadOnlyNetworkAdmin)
admin.site.register(IBNetworkCarry, ReadOnlyNetworkAdmin)


@admin.register(IBNetworkPercentagePlan)
class PercentagePlanAdmin(admin.ModelAdmin):
    list_display = ('referral', 'level_1', 'level_2', 'level_3', 'level_4', 'level_5',
                    'effective_from', 'effective_until', 'created_by')
    readonly_fields = ('effective_from', 'effective_until', 'created_by', 'created_at')
    fields = ('referral', 'level_1', 'level_2', 'level_3', 'level_4', 'level_5', 'reason',
              'effective_from', 'effective_until', 'created_by', 'created_at')
    change_form_template = 'admin/ib_percentage_plan.html'
    raw_id_fields = ('referral',)

    def has_module_permission(self, request):
        return request.user.is_active and is_owner_root(request.user)

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request) and (obj is None or obj.effective_until is None)

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields + (('referral',) if obj else ())

    def save_model(self, request, obj, form, change):
        plan = configure_percentage_plan(
            referral=obj.referral, percentages=obj.percentages, actor=request.user,
            reason=obj.reason, expected_plan_id=obj.pk if change else None,
        )
        # Django's log entry and redirect must point to the NEW version.
        obj.__dict__.update(plan.__dict__)

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
            return redirect(request.path)
