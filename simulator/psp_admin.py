from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import HttpResponseNotAllowed
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse

from . import psp
from .psp_models import CHANNELS, PROVIDERS, PSPIntent, PSPRoute


class RouteForm(forms.Form):
    channel = forms.ChoiceField(choices=CHANNELS, widget=forms.HiddenInput)
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    primary = forms.ChoiceField(label="Principal de ensayo", choices=PROVIDERS)
    reserve = forms.ChoiceField(label="Reserva de ensayo", required=False,
                                choices=(("", "Sin reserva"),) + PROVIDERS)
    ceiling = forms.DecimalField(label="Tope adicional en USD", required=False, decimal_places=2,
                                 max_digits=12, min_value=Decimal("0.01"))
    paused = forms.BooleanField(label="Pausar nuevas solicitudes de este canal", required=False)
    scenario = forms.ChoiceField(label="Escenario", choices=(
        ("switch", "Caída y regreso"), ("timeout", "Respuesta tardía"), ("repeat", "Doble envío")))
    amount = forms.DecimalField(label="Importe de ensayo en USD", decimal_places=2, max_digits=12,
                                min_value=Decimal("0.01"))
    reason = forms.CharField(label="Motivo del cambio", max_length=180, required=False)
    agree = forms.BooleanField(label="Confirmo la pausa y el tope de nuevas solicitudes", required=False)

    def clean(self):
        data = super().clean()
        if data.get("reserve") and data["reserve"] == data.get("primary"):
            self.add_error("reserve", "Selecciona un proveedor diferente.")
        if data.get("channel") == "withdraw" and data.get("ceiling") and data["ceiling"] < 20:
            self.add_error("ceiling", "Para detener retiros, usa la pausa. El mínimo es 20 USD.")
        return data


class Restricted(admin.ModelAdmin):
    actions = None

    def has_module_permission(self, request):
        u = request.user
        return u.is_active and u.is_staff and u.is_superuser

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    has_change_permission = has_view_permission

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PSPRoute)
class Control(Restricted):
    def has_change_permission(self, request, obj=None):
        return obj is None and self.has_module_permission(request)

    readonly_fields = tuple(f.name for f in PSPRoute._meta.fields)

    def publish(self, request, form):
        data = form.cleaned_data
        if not data["reason"] or not data["agree"]:
            form.add_error(None, "Indica el motivo y confirma el alcance para guardar.")
            return
        channel = data["channel"]
        with transaction.atomic():
            latest = psp.rule(channel)
            if data["revision"] != (latest.revision if latest else 0):
                form.add_error(None, "La versión cambió. Recarga el canal antes de guardar.")
                return
            number = data["revision"] + 1
            try:
                # The deterministic key also prevents two first publications.
                with transaction.atomic():
                    row = PSPRoute.objects.create(
                        pk=f"{channel}-{number}", actor=request.user.pk, revision=number,
                        **{k: data[k] for k in ("channel", "primary", "reserve", "paused", "ceiling", "reason")})
            except IntegrityError:
                form.add_error(None, "Publicación simultánea. Recarga el canal.")
                return
            self.log_addition(request, row, "Nueva revisión del canal PSP")
            return row

    def changelist_view(self, request, extra_context=None):
        if not self.has_module_permission(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        channel = (request.POST if request.method == "POST" else request.GET).get("channel", "deposit")
        if channel not in dict(CHANNELS):
            raise PermissionDenied
        rows, events = [], []
        initial = {}
        for code, label in CHANNELS:
            current = psp.rule(code)
            route = psp.source(code)
            rows.append(dict(code=code, label=label, route=dict(PROVIDERS).get(route, "Sin ruta"),
                paused=not route or bool(current and current.paused), ceiling=current and current.ceiling))
            if channel == code:
                initial = dict(channel=code, revision=current.revision if current else 0,
                    primary=current.primary if current else route or "luma",
                    reserve=current.reserve if current else "", paused=bool(current and current.paused),
                    ceiling=current and current.ceiling, scenario="switch", amount="20.00")
        if request.method == "GET" and request.GET.get("restore"):
            saved = PSPRoute.objects.filter(pk=request.GET["restore"], channel=channel).first()
            if saved is None:
                raise PermissionDenied
            initial.update({k: getattr(saved, k) for k in ("primary", "reserve", "ceiling", "paused")})
            messages.info(request, "Revisión cargada como propuesta. Comprueba los datos antes de guardar.")
        form = RouteForm(request.POST if request.method == "POST" else None, initial=initial)
        if request.method == "POST" and form.is_valid():
            if request.POST.get("do") == "save":
                if self.publish(request, form):
                    messages.success(request, "Revisión guardada. Los proveedores de ensayo siguen aislados.")
                    return redirect(reverse("admin:simulator_psproute_changelist") + "?channel=" + channel)
            elif request.POST.get("do") == "test":
                d = form.cleaned_data
                try:
                    events = psp.exercise(channel, d["primary"], d["reserve"], d["ceiling"],
                                          d["amount"], d["paused"], d["scenario"])
                except psp.PaymentBlocked as error:
                    form.add_error(None, str(error))
            else:
                raise PermissionDenied
        context = dict(self.admin_site.each_context(request), opts=self.model._meta,
                       title="Centro de Control PSP", rows=rows, code=channel, label=dict(CHANNELS)[channel],
                       form=form, events=events,
                       history=PSPRoute.objects.filter(channel=channel).order_by("-revision")[:20])
        return TemplateResponse(request, "simulator/psp_center.html", context)


@admin.register(PSPIntent)
class Tracking(Restricted):
    list_display = ("deposit_id", "channel", "state", "created", "owner", "updated")
    list_filter = ("state", "channel")
    ordering = ("-created",)
    readonly_fields = ("deposit_id", "channel", "state", "created", "updated", "owner")
    fields = readonly_fields + ("note",)

    def save_model(self, request, obj, form, change):
        if not change:
            raise PermissionDenied
        obj.owner = request.user.pk
        # Never overwrite a callback received while a reviewer was editing a note.
        obj.save(update_fields=["owner", "note", "updated"])
