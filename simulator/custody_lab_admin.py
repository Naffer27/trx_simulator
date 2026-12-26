import uuid
from datetime import datetime, timezone as tz
from urllib.parse import urlencode

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, RequestDataTooBig
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.http import HttpResponseBadRequest, HttpResponseNotAllowed
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect

from . import custody_lab as lab
from .aml import COUNTRIES
from .custody_lab_models import ASSETS, ENTITIES, MODES, PAPERS, CustodyTrial, CustodyEvent
from .psp_admin import Restricted

SAMPLES = (("short","Faltante"),("missing","Sin extracto"),("profit","Ganancia pendiente de cubrir"),
           ("ok","Cuadre con retiro en curso"))


class Scope(forms.Form):
    entity = forms.ChoiceField(label="Entidad",choices=ENTITIES)
    asset = forms.ChoiceField(label="Activo y red",choices=ASSETS)
    scenario = forms.ChoiceField(label="Ejemplo",choices=SAMPLES)


class SignedAction(forms.Form):
    token = forms.UUIDField(widget=forms.HiddenInput)
    version = forms.IntegerField(min_value=0,widget=forms.HiddenInput)


class Settings(SignedAction):
    account = forms.CharField(label="Cuenta de ensayo",max_length=16)
    jurisdiction = forms.ChoiceField(label="Jurisdicción en estudio",required=False,
        choices=[("", "Pendiente")]+sorted([(k,v[0]) for k,v in COUNTRIES.items()],key=lambda x:x[1]))
    provider = forms.ChoiceField(label="Modalidad en estudio",choices=MODES)
    title = forms.ChoiceField(label="Titularidad",choices=PAPERS)
    separation = forms.ChoiceField(label="Separación jurídica",choices=PAPERS)
    evidence = forms.ChoiceField(label="Respaldo externo",choices=PAPERS)
    max_age = forms.IntegerField(label="Vigencia del corte (minutos)",min_value=1,max_value=1440)


class Cut(SignedAction):
    cutoff = forms.CharField(label="Fecha y hora de corte (UTC)",max_length=16,
                             widget=forms.TextInput(attrs={"type":"datetime-local"}))
    book = forms.CharField(label="Activo contable de clientes",max_length=20)
    own = forms.CharField(label="Recursos propios separados",max_length=20)
    positions = forms.CharField(label="Saldos simulados · CSV",max_length=16000,
                                widget=forms.Textarea(attrs={"rows":4,"spellcheck":"false"}))
    external = forms.CharField(label="Extracto ficticio · CSV",required=False,max_length=512,
                               widget=forms.Textarea(attrs={"rows":3,"spellcheck":"false"}))

    def clean_cutoff(self):
        try:
            return datetime.strptime(self.cleaned_data["cutoff"], "%Y-%m-%dT%H:%M").replace(tzinfo=tz.utc)
        except ValueError as exc:
            raise forms.ValidationError("Indica el corte UTC en horas y minutos.") from exc


class Review(forms.Form):
    token = forms.UUIDField(widget=forms.HiddenInput)
    trial_id = forms.UUIDField(widget=forms.HiddenInput)
    reason = forms.ChoiceField(label="Segunda revisión", choices=(("", "Elige el motivo"),)+lab.REASONS)


@admin.register(CustodyTrial)
class Desk(Restricted):
    readonly_fields = tuple(f.name for f in CustodyTrial._meta.fields)

    def has_change_permission(self, request, obj=None):
        return obj is None and self.has_module_permission(request)

    @method_decorator(csrf_protect)
    def changelist_view(self, request, extra_context=None):
        if not self.has_module_permission(request):
            raise PermissionDenied
        if request.method not in ("GET","POST"):
            return HttpResponseNotAllowed(["GET","POST"])
        try:
            if request.method=="POST" and (int(request.META.get("CONTENT_LENGTH") or 0)>48000 or request.FILES):
                return HttpResponseBadRequest("Usa únicamente texto ficticio.")
            return self.render_desk(request)
        except (RequestDataTooBig,ValueError,CustodyTrial.DoesNotExist):
            return HttpResponseBadRequest("Revisa el corte o los parámetros.")

    def render_desk(self,request):
        path=reverse("admin:simulator_custodytrial_changelist")
        posted=request.method=="POST"
        params=request.POST if posted else request.GET
        scope=Scope(params if posted or params else dict(entity="MB",asset="USDT",scenario="short"))
        if not scope.is_valid() or any(len(params.getlist(k))!=1 for k in params):
            return HttpResponseBadRequest("Revisa el ámbito de ensayo.")
        fields=scope.cleaned_data.copy()
        args=fields.copy()
        scenario=args.pop("scenario")
        query=urlencode(fields)
        policy=lab.config(**args)
        sample=lab.example(**args,account=policy["account"],scenario=scenario,
            cutoff=timezone.now().astimezone(tz.utc).replace(second=0,microsecond=0))
        action=params.get("action") if posted else None
        settings=Settings(params if action=="configure" else None,auto_id="policy_%s",initial=dict(policy,token=uuid.uuid4()))
        cut=Cut(params if action=="record" else None,initial=dict(sample,version=policy["version"],token=uuid.uuid4()))
        items=CustodyTrial.objects.filter(**args).order_by("-created","pk")
        selected=items.get(pk=uuid.UUID(params["item"])) if params.get("item") else None
        review=Review(params if action=="inspect" else None,auto_id="review_%s",initial=dict(token=uuid.uuid4(),trial_id=selected.pk if selected else None))
        warn=""
        if posted:
            pair={"configure":(settings,lab.configure),"record":(cut,lab.record),"inspect":(review,lab.inspect)}.get(action)
            if not pair:
                return HttpResponseBadRequest("Acción inválida.")
            form,func=pair
            if form.is_valid():
                try:
                    kwargs=form.cleaned_data.copy()
                    if form is review:
                        selected=items.get(pk=kwargs["trial_id"])
                    else:
                        kwargs.update(args)
                    result=func(request.user.pk,**kwargs)
                    ref=result if form is cut else selected if form is review else None
                    messages.success(request,"Ensayo registrado. Los fondos y las rutas reales siguen intactos.")
                    return redirect(path+"?"+query+("&item="+ref.pk.hex if ref else ""))
                except lab.Invalid as exc:
                    warn=str(exc)
                except IntegrityError:
                    warn="Este corte o versión ya está registrado. Recarga antes de repetir."
            else:
                warn="Revisa los campos señalados."
        events=CustodyEvent.objects.filter(details__entity=args["entity"],details__asset=args["asset"],kind="policy")
        ctx=dict(self.admin_site.each_context(request),opts=self.opts,title="Centro de Custodia",scope=scope,
                 config=settings,cut=cut,review=review,fields=fields,query=query,path=path,warn=warn,
                 current=policy,selected=selected,history=Paginator(items,12).get_page(params.get("page")),
                 events=CustodyEvent.objects.filter(trial=selected.pk).order_by("created") if selected else [],
                 revisions=events.order_by("-created")[:8],pending=items.filter(review="open").count(),
                 alerts=items.exclude(verdict="balanced").count())
        return TemplateResponse(request,"simulator/custody_lab.html",ctx)
