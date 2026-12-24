"""InstrumentAdmin extension. No generic model editor for published terms."""
from decimal import Decimal
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse

from market_data.symbol_specs import get_spec, normalize_symbol
from .demo_instruments import DEMO_SYMBOLS, Revision, TradingAccount, eligible, publish, read_rules
from .demo_instruments import validate_rule
from .models import Instrument

MODES = {"trade":"Operable", "close":"Solo cierre", "hide":"Oculto"}
WEEK = list(zip("0123456", ("Lun","Mar","Mié","Jue","Vie","Sáb","Dom")))
SIGNING_SALT = "simulator.demo-instrument.preview.v1"


class Selector(forms.Form):
    account = forms.IntegerField(label="Número de cuenta DEMO", min_value=1, max_value=2**63-1)
    symbol = forms.ChoiceField(label="Instrumento", choices=[(s,s) for s in sorted(DEMO_SYMBOLS)])


def minute(value):
    from datetime import datetime
    if value == "24:00":
        return 1440
    try:
        t = datetime.strptime(value, "%H:%M")
    except ValueError:
        raise ValidationError("Usa HH:MM en horario UTC.")
    return t.hour * 60 + t.minute


def clock(n):
    return f"{n//60:02d}:{n%60:02d}"


class RuleForm(forms.Form):
    mode = forms.ChoiceField(label="Disponibilidad", choices=list(MODES.items()))
    contract = forms.DecimalField(label="Unidades por lote", min_value=Decimal("0.000001"), max_digits=16, decimal_places=6)
    leverage = forms.IntegerField(label="Tope de apalancamiento (1 a…)", min_value=1)
    minimum = forms.DecimalField(label="Lote mínimo", min_value=Decimal("0.000001"), max_digits=14, decimal_places=6)
    maximum = forms.DecimalField(label="Lote máximo", min_value=Decimal("0.000001"), max_digits=14, decimal_places=6)
    step = forms.DecimalField(label="Paso de lote", min_value=Decimal("0.000001"), max_digits=14, decimal_places=6)
    days = forms.MultipleChoiceField(label="Días de apertura en UTC", choices=WEEK, widget=forms.CheckboxSelectMultiple)
    start = forms.CharField(label="Desde (UTC)", max_length=5)
    end = forms.CharField(label="Hasta (UTC, exclusivo)", max_length=5)
    reason = forms.CharField(label="Motivo del cambio", max_length=240)

    def rules(self):
        c = self.cleaned_data
        return dict(mode=c["mode"], leverage=c["leverage"], days=sorted(set(c["days"])),
                    start=minute(c["start"]), end=minute(c["end"]),
                    **{key:format(c[key].normalize(), "f") for key in ("minimum","maximum","step","contract")})


def describe(rule):
    if not rule:
        return "Heredar la configuración original"
    days = " ".join(label for k,label in WEEK if k in rule["days"])
    return (f'{MODES[rule["mode"]]} · {rule["contract"]} unidades/lote · 1∶{rule["leverage"]} · '
            f'lotes {rule["minimum"]} a {rule["maximum"]} en pasos de {rule["step"]} · '
            f'{days} · {clock(rule["start"])}–{clock(rule["end"])} UTC')


def defaults(account, spec):
    cap = account.max_lot_size_snapshot
    return dict(mode="trade", contract=str(spec.contract_size),
                leverage=min(account.leverage, spec.max_leverage),
                minimum=str(spec.min_lot), maximum=str(min(spec.max_lot, float(cap)) if cap is not None else spec.max_lot),
                step=str(spec.lot_step), days=list("0123456"), start=0, end=1440)


def admin_view(model_admin, request):
    if not (request.user.is_active and request.user.is_superuser and request.user.is_staff):
        raise PermissionDenied
    if request.method not in ("GET", "POST"):
        raise PermissionDenied
    url = reverse("admin:simulator_instrument_demo")
    q = request.GET
    sel = Selector(q if "account" in q else None, initial={"symbol":normalize_symbol(q.get("symbol","EUR/USD"))})
    ctx = {**model_admin.admin_site.each_context(request), "opts":model_admin.model._meta,
           "title":"Instrumentos de práctica", "selector":sel, "url":url}
    request.current_app = model_admin.admin_site.name
    refs = {normalize_symbol(s): pk for s,pk in Instrument.objects.values_list("symbol","pk")}
    def render():
        return TemplateResponse(request, "admin/demo_instruments.html", ctx)
    a = None
    if sel.is_valid():
        a = TradingAccount.objects.filter(pk=sel.cleaned_data["account"], account_type="DEMO", currency="USD").first()
        if not a:
            sel.add_error("account", "Selecciona una cuenta DEMO en USD.")
    available = eligible(a) if a else set()
    rules = read_rules(a) if a else {}
    def link(s):
        return url + "?" + urlencode(dict(account=a.pk, symbol=s))
    ctx["catalog"] = [
        (s, get_spec(s).asset_class, refs.get(s), link(s) if a else None,
         (MODES.get(rules.get(s,{}).get("mode"), "Heredado") if s in available else "Sin permiso") if a else "")
        for s in sorted(DEMO_SYMBOLS)]
    if not a:
        return render()
    s = sel.cleaned_data["symbol"]
    spec = get_spec(s)
    last = rules.get(s,{})
    previous = last.get("revision",0)
    original = defaults(a,spec)
    initial = last if last.get("mode") else original
    history = Revision.objects.filter(account=a,symbol=s).select_related("actor").order_by("-pk")
    ctx.update(account_id=a.pk, symbol=s, selected_url=link(s), allowed=s in available,
               original=describe(original), current=describe(initial), previous=previous,
               history=[(r,describe(r.rules)) for r in history[:20]],
               can_reset=bool(last.get("mode")))
    action = request.POST.get("action") if request.method == "POST" else None
    form = RuleForm(request.POST if action == "preview" else None, initial={
        **initial, "start":clock(initial["start"]), "end":clock(initial["end"])})
    ctx["form"] = form
    if not action:
        return render()
    context = [request.user.pk, a.pk, s, previous]
    try:
        if action == "confirm":
            payload = signing.loads(request.POST.get("ticket",""), salt=SIGNING_SALT, max_age=600)
            if payload["context"] != context:
                raise ValidationError("Cambió la cuenta o la versión. Genera otra vista previa.")
            revision = publish(request.user, a.pk, s, payload["rule"],payload["reason"],previous,payload["restore"])
            messages.success(request,f"Versión {revision.pk} publicada solo para la DEMO {a.pk}. Recarga Charts.")
            return HttpResponseRedirect(link(s))
        if request.POST.get("previous") != str(previous):
            raise ValidationError("La versión cambió. Recarga antes de continuar.")
        restore = None
        if action == "preview":
            if not form.is_valid():
                return render()
            rule = form.rules()
            reason = form.cleaned_data["reason"]
        elif action == "restore":
            reason = forms.CharField(max_length=240).clean(request.POST.get("reason",""))
            restore = forms.IntegerField(min_value=0,max_value=2**63-1).clean(request.POST.get("restore")) or None
            rule = history.get(pk=restore).rules if restore else None
        else:
            raise ValidationError("Acción desconocida.")
        validate_rule(a, s, rule)
        if rule == (last if last.get("mode") else None) or rule == {k:v for k,v in last.items() if k!="revision"}:
            raise ValidationError("La configuración no ha cambiado.")
        payload = dict(context=context,rule=rule,reason=reason,restore=restore)
        ctx.update(preview=describe(rule),reason=reason,ticket=signing.dumps(payload,salt=SIGNING_SALT))
    except (signing.BadSignature, Revision.DoesNotExist):
        ctx["error"] = "Vista previa caducada o inválida. Repite la revisión."
    except ValidationError as exc:
        ctx["error"] = " ".join(exc.messages)
    return render()
