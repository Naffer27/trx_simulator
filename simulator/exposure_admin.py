"""Read-only usage and signed two-step publishing from the risk desk."""
from decimal import Decimal as D

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from .broker_exposure import broker_exposure_snapshot
from .exposure_limits import Limit, can_edit, current_rules, publish, usage, validate_rule
from .models import AuditLog, RiskRule

SALT = "money.demo-exposure.v1"


class Editor(forms.Form):
    scope = forms.ChoiceField(label="Aplicar a", choices=Limit.SCOPE)
    target = forms.CharField(label="Número, símbolo o *", max_length=32)
    mode = forms.ChoiceField(label="Acción", choices=Limit.MODE)
    lots = forms.DecimalField(label="Máximo en lotes", required=False, min_value=D(".000001"),
                              max_digits=16, decimal_places=6)
    usd = forms.DecimalField(label="Max Exposure · USD", required=False, min_value=D(".01"),
                             max_digits=18, decimal_places=2)
    warning_pct = forms.IntegerField(label="Avisar desde (%)", min_value=1, max_value=100, initial=80)
    reason = forms.CharField(label="Motivo del cambio", max_length=240)

    def clean_target(self):
        return self.cleaned_data["target"].upper()


def readings(book, rules):
    result = []
    for item in usage(book, rules):
        for unit, label in (("lots", "lotes"), ("usd", "USD")):
            cap = getattr(item.rule, unit)
            if cap is None:
                continue
            value = getattr(item, unit)
            remaining = cap - value
            pct = value / cap * 100
            missing = item.missing and unit == "usd"
            result.append(dict(rule=item.rule, key=item.key, unit=label,
                used=value, cap=cap, left=max(remaining, D(0)), pct=pct,
                bad=bool(missing), above=remaining < 0, warning=pct >= item.rule.warning_pct))
    return sorted(result, key=lambda r: (r["bad"], r["pct"]), reverse=True)


def reference(scope, target):
    if scope == "account":
        return RiskRule.objects.filter(account__account_type="DEMO", account_id=target
                                       ).values_list("max_exposure_usd", flat=True).first()


@require_http_methods(["GET", "POST"])
def _desk(request, admin):
    actor = request.user
    if not (actor.is_staff and actor.is_active and admin.has_view_permission(request)
            and actor.has_perm("simulator.view_brokersnapshot")):
        raise PermissionDenied
    editable = can_edit(actor)
    url = reverse("admin:simulator_exposure_demo")
    request.current_app = admin.admin_site.name
    initial = {"scope": "client", "target": "*", "mode": "observe"}
    number = request.GET.get("account", "")
    if number.isascii() and number.isdecimal() and len(number) < 19:
        from .exposure_limits import demo_accounts
        if demo_accounts().filter(pk=number).exists():
            initial.update(scope="account", target=number, usd=reference("account", number))
    version = request.GET.get("revision", "")
    if version.isascii() and version.isdecimal() and len(version) < 19:
        revision = Limit.objects.filter(pk=request.GET["revision"]).first()
        if revision:
            initial = {f: getattr(revision, f) for f in Editor.base_fields if f != "reason"}
            initial["reason"] = f"Recuperar versión {revision.pk}"
    form = Editor(data=request.POST if request.method == "POST" else None, initial=initial)
    ctx = {**admin.admin_site.each_context(request), "opts": admin.model._meta,
           "title": "Límites de exposición · DEMO", "form": form, "url": url, "editable": editable}
    if request.method == "POST" and not editable:
        raise PermissionDenied
    book = broker_exposure_snapshot(risk_scope="demo")
    if request.method == "POST" and form.is_valid():
        try:
            rule = Limit(actor_id=actor.pk, **form.cleaned_data)
            validate_rule(rule)
            last = Limit.objects.filter(scope=rule.scope, target=rule.target).first()
            old = reference(rule.scope, rule.target)
            payload = [actor.pk, last.pk if last else 0, str(old),
                       {k: str(v) for k,v in form.cleaned_data.items()}]
            action = request.POST.get("action")
            if action == "publish":
                approved = signing.loads(request.POST.get("preview", ""), salt=SALT, max_age=600)
                if approved != payload:
                    raise ValidationError("Cambió el contenido o la versión. Vuelve a simular.")
                publish(actor, rule, payload[1], old)
                messages.success(request, f"Versión {rule.pk} publicada solo para DEMO.")
                return HttpResponseRedirect(url)
            if action != "preview":
                raise ValidationError("Simula antes de publicar.")
            ctx.update(preview=signing.dumps(payload, salt=SALT), proposed=rule,
                       prior=last, proposed_rows=readings(book,[rule]), legacy=old)
        except signing.BadSignature:
            form.add_error(None,"La simulación venció o no es válida. Vuelve a simular.")
        except ValidationError as exc:
            form.add_error(None," ".join(exc.messages))
    active = current_rules()
    ctx.update(active=active, rows=readings(book,active), unpriced=book.unpriced_position_count,
               versions=Limit.objects.all()[:50],
               alerts=AuditLog.objects.filter(event_type="demo.exposure.limit",
                                               account__account_type="DEMO").order_by("-pk")[:25])
    return TemplateResponse(request, "admin/exposure_limits.html", ctx)


def desk(model_admin, request):
    return _desk(request, model_admin)
