from django import forms
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.db.models import Count, Q
from django.utils.decorators import method_decorator
from django.urls import path

from simulator.permission_levels import is_owner_root
from simulator.two_factor import staff_require_2fa
from .models import StrategyDraft


class StrategyDraftForm(forms.ModelForm):
    expected_revision = forms.IntegerField(widget=forms.HiddenInput, initial=0)

    class Meta:
        model = StrategyDraft
        fields = ("strategy", "master", "contract", "success_fee", "master_share", "clients")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        users = get_user_model().objects.order_by("username")
        current = self.instance
        previous_clients = current.clients.values_list("pk", flat=True) if current.pk else []
        self.fields["master"].queryset = users.filter(Q(is_active=True) | Q(pk=current.master_id))
        self.fields["clients"].queryset = users.filter(Q(is_active=True) | Q(pk__in=previous_clients))
        self.initial["expected_revision"] = current.revision if current.pk else 0

    def clean(self):
        data = super().clean()
        master, clients = data.get("master"), data.get("clients")
        if master and clients is not None and clients.filter(pk=master.pk).exists():
            self.add_error("clients", "El master ya tiene su propio campo. Retíralo de la lista de clientes.")
        if self.instance.pk:
            revision = StrategyDraft.objects.select_for_update().values_list("revision", flat=True).get(pk=self.instance.pk)
            if data.get("expected_revision") != revision:
                raise forms.ValidationError("La ficha cambió en otra sesión. Recarga la página antes de guardar.")
        return data


@admin.register(StrategyDraft)
@method_decorator(staff_require_2fa, name="changeform_view")
@method_decorator(staff_require_2fa, name="changelist_view")
@method_decorator(staff_require_2fa, name="history_view")
class StrategyDraftAdmin(admin.ModelAdmin):
    form = StrategyDraftForm
    fieldsets = (
        ("Preparación", {"fields": ("strategy", "master", "contract", "expected_revision"),
                         "description": "Borrador privado con usuarios del broker. Guardar prepara la configuración para una activación futura."}),
        ("Comisiones", {"fields": ("success_fee", "master_share", "broker_percent")}),
        ("Clientes", {"fields": ("clients",), "description": "La selección registra una asignación prevista. Cada aporte requerirá la aceptación del cliente."}),
    )
    readonly_fields = ("broker_percent",)
    filter_horizontal = ("clients",)
    list_display = ("strategy", "master", "client_count", "success_fee", "master_share", "broker_percent", "updated_at")
    list_select_related = ("master",)
    search_fields = ("master__username", "clients__username", "contract")
    actions = None

    def get_urls(self):
        return [
            path("movimientos-real/", self.admin_site.admin_view(self.flows), name="pamm_flows"),
            path("comisiones-real/", self.admin_site.admin_view(self.fees), name="pamm_fees"),
            path("distribucion-real/", self.admin_site.admin_view(self.distribution), name="pamm_distribution"),
            path("conciliacion-real/", self.admin_site.admin_view(self.reconciliation),
                 name="pamm_real_control"),
            path("ejecucion-real/", self.admin_site.admin_view(self.real_books), name="pamm_real_books"),
            path("detalle/<int:pk>/", self.admin_site.admin_view(self.account_detail), name="pamm_account_detail"),
            path("revisar-ofertas/", self.admin_site.admin_view(self.review_offers), name="pamm_offer_review"),
            path("crear-mi-pamm/", self.admin_site.admin_view(self.create_fund), name="pamm_fund_create"),
            path("solicitudes-y-clientes/", self.admin_site.admin_view(self.fund_access), name="pamm_admissions"),
            path("contratos-y-reparto/", self.admin_site.admin_view(self.contracts), name="pamm_contracts"),
            path("ensayos/", self.admin_site.admin_view(self.trial_history), name="pamm_trial_history"),
        ] + super().get_urls()

    def flows(self, request):
        from .flow_center import panel
        return panel(request, self.admin_site)

    def fees(self, request):
        from .fee_center import panel
        return panel(request, self.admin_site)

    def distribution(self, request):
        from .distribution_views import panel
        return panel(request, self.admin_site)

    def reconciliation(self, request):
        from .control import panel
        return panel(request, self.admin_site)

    def real_books(self, request):
        from .real_books import panel
        return panel(request, self.admin_site)

    def account_detail(self, request, pk):
        from simulator.pamm_account_detail import admin_detail
        return admin_detail(request, pk, self.admin_site)

    def create_fund(self, request):
        from simulator.pamm_offer_web import admin_edit
        return admin_edit(request, self.admin_site)

    def review_offers(self, request):
        from simulator.pamm_offer_web import admin_review
        return admin_review(request, self.admin_site)

    def fund_access(self, request):
        from simulator.pamm_staff_portal import admissions
        return admissions(request, admin_site=self.admin_site)

    def contracts(self, request):
        from simulator.pamm_staff_portal import contracts
        return contracts(request, admin_site=self.admin_site)

    def trial_history(self, request):
        from simulator.pamm_owner_trials import owner_trials
        return owner_trials(request, admin_site=self.admin_site)

    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields + (("strategy",) if obj else ())

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name in ("master", "clients"):
            for action in ("add", "change", "delete", "view"):
                setattr(field.widget, f"can_{action}_related", False)
        return field

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(members=Count("clients", distinct=True))

    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_staff and is_owner_root(request.user)

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    has_change_permission = has_view_permission
    has_add_permission = has_view_permission

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="Clientes")
    def client_count(self, obj):
        return obj.members

    @admin.display(description="Parte de Money Broker (%)")
    def broker_percent(self, obj):
        return obj.broker_share if obj and obj.master_share is not None else "Se calcula al guardar"

    def save_model(self, request, obj, form, change):
        if change:
            obj.revision = form.cleaned_data["expected_revision"] + 1
        super().save_model(request, obj, form, change)
