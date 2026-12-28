"""Admin workflow for observation versions only. No write path to CountryRule."""
from datetime import date
from django import forms
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.http import HttpResponse, HttpResponseNotAllowed
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters

from . import aml, geography as geo, geography_watch as watch
from .aml_models import GeoPolicy as Policy, GeoObservation as Case, GeoReview, CountryRule

SALT = "mb.geography.preview.v1"
class PolicyForm(forms.Form):
    code = forms.ChoiceField(label="País de residencia",choices=aml.options(aml.COUNTRIES))
    minimum = forms.IntegerField(label="Edad mínima opcional",min_value=1,max_value=120,required=False)
    until = forms.DateField(label="Último día de vigencia",required=False,
                            widget=forms.DateInput(attrs={"type":"date"}),input_formats=["%Y-%m-%d"])
    reference = forms.CharField(label="Referencia de la política",min_length=4,max_length=150)
    def __init__(self,*a,**kw):
        super().__init__(*a,**kw)
        for key,label in geo.CHANNELS.items():
            self.fields[key] = forms.ChoiceField(label=label,initial="review",
                choices=[(k,v) for k,v in geo.OPTIONS.items() if key!="withdraw" or k!="flag"])

    def clean_until(self):
        until = self.cleaned_data["until"]
        if until and until < timezone.localdate():
            raise forms.ValidationError("La vigencia no puede terminar en el pasado.")
        return until


def current_id(code):
    rule = geo.latest(code)
    return rule.pk if rule else 0


def snapshot(rule):
    return dict(code=rule.code, minimum=rule.minimum, channels=rule.channels,reference=rule.reference,
                until=rule.until.isoformat() if rule.until else None,base=rule.base,restored=rule.restored)


def deserialize(data):
    rule = Policy(**data)
    if rule.until:
        rule.until = date.fromisoformat(rule.until)
    if rule.until and rule.until < timezone.localdate():
        raise ValueError
    return rule


def decorate(row):
    row.label = aml.COUNTRIES.get(row.code, [row.code])[0]
    row.lines = [(geo.CHANNELS[k],geo.OPTIONS[v]) for k,v in row.channels.items()]
    row.expired = bool(row.until and row.until < timezone.localdate())
    return row


def propose(data,actor):
    item = deserialize(data)
    if current_id(item.code)!=item.base:
        raise ValueError
    if Policy.objects.filter(author=actor,code=item.code,base=item.base,reference=item.reference,
                             channels=item.channels,minimum=item.minimum,until=item.until,
                             restored=item.restored,decided__isnull=True).exists():
        raise ValueError
    item.author = actor
    item.save(force_insert=True)


@transaction.atomic
def sign(key,actor,action,comment):
    item = Policy.objects.select_for_update().get(pk=key,decided__isnull=True)
    if actor==item.author:
        raise PermissionDenied
    if action=="approve":
        if item.base!=current_id(item.code) or item.until and item.until<timezone.localdate():
            raise ValueError
        item.published=timezone.now()
    item.reviewer=actor
    item.decided=timezone.now()
    item.comment=comment
    item.save(update_fields=["reviewer","decided","published","comment"])


@transaction.atomic
def review(key,actor,post):
    case = Case.objects.select_for_update().get(pk=key)
    reason = post.get("note","").strip()
    step = post.get("step")
    if (case.revision != int(post.get("revision","")) or case.state in ("resolved","noted")
            or actor==case.subject or not 4<=len(reason)<=200 or step not in ("assigned","escalated","resolved")):
        raise ValueError
    if step=="assigned":
        if case.state=="assigned":
            raise ValueError
        case.assigned=actor
    elif case.assigned!=actor or case.state!="assigned":
        raise ValueError
    case.state=step
    case.revision+=1
    case.save(update_fields=["assigned","state","revision"])
    GeoReview.objects.create(observation=key,actor=actor,decision=step,reason=reason)


def simulate(rule):
    today = timezone.localdate()
    samples = [("País desconocido",geo.Facts()),("Residencia contradictoria",geo.Facts(rule.code,"test","conflict")),
               ("Sin fecha de nacimiento",geo.Facts(rule.code,"test"))]
    if rule.minimum:
        samples.append(("Por debajo del mínimo",geo.Facts(rule.code,"test",age=rule.minimum-1)))
    samples.append(("Datos completos",geo.Facts(rule.code,"test",age=rule.minimum or 30)))
    return [(label,[geo.OPTIONS[geo.classify(p,k,rule,today)[0]] for _,p in samples])
            for k,label in geo.CHANNELS.items()], [label for label,_ in samples]


def parse_id(value):
    if not value or not value.isascii() or not value.isdecimal() or len(value)>18:
        raise ValueError
    return int(value)


@sensitive_post_parameters()
def dashboard(request, model_admin):
    if not model_admin.has_view_permission(request):
        raise PermissionDenied
    if request.method not in ("POST","GET"):
        return HttpResponseNotAllowed(["GET","POST"])
    uid = request.user.pk
    form = PolicyForm()
    ctx = {}
    if request.method=="POST":
        post=request.POST
        action=post.get("action")
        try:
            if action in ("simulate","restore","retire"):
                if action=="simulate":
                    form=PolicyForm(post)
                    if form.is_valid():
                        fields=form.cleaned_data
                        rule=Policy(code=fields["code"],minimum=fields["minimum"],until=fields["until"],
                                    reference=fields["reference"],channels={k:fields[k] for k in geo.CHANNELS})
                    else:
                        rule=None
                else:
                    past=Policy.objects.get(pk=parse_id(post.get("key")),published__isnull=False)
                    rule=Policy(code=past.code,restored=past.pk,reference=f"Retirar política {past.pk}",channels={})
                    if action=="restore":
                        if past.until and past.until < timezone.localdate():
                            raise ValueError
                        rule.minimum,rule.channels,rule.until=past.minimum,past.channels,past.until
                        rule.reference=f"Volver a versión {past.pk} · "+past.reference[:110]
                    elif current_id(past.code)!=past.pk:
                        raise ValueError
                if rule:
                    rule.base=current_id(rule.code)
                    rows,columns=simulate(rule)
                    ctx.update(preview=decorate(rule),rows=rows,columns=columns,
                        token=signing.dumps({"author":uid,"data":snapshot(rule)},salt=SALT,compress=True))
            else:
                if post.get("confirm")!="yes":
                    raise ValueError
                if action=="propose":
                    signed=signing.loads(post.get("token",""),salt=SALT,max_age=900)
                    if signed["author"]!=uid:
                        raise PermissionDenied
                    propose(signed["data"],uid)
                elif action in ("approve","decline"):
                    note=post.get("note","").strip()
                    if not 4<=len(note)<=180:
                        raise ValueError
                    sign(parse_id(post.get("key")),uid,action,note)
                elif action=="review":
                    review(parse_id(post.get("key")),uid,post)
                else:
                    raise ValueError
                return redirect("admin:simulator_countryrule_changelist")
        except (ValueError,signing.BadSignature,Policy.DoesNotExist,Case.DoesNotExist,IntegrityError):
            return HttpResponse("Acción caducada, incompleta o repetida. Actualiza el centro y vuelve a simular.",status=409)
    active=geo.current_rules()
    state=request.GET.get("state","pending")
    items=Case.objects.order_by("-created","-pk")
    if state=="pending":
        items=items.exclude(state__in=["resolved","noted"])
    elif state in geo.STATES:
        items=items.filter(state=state)
    queue=Paginator(items,20).get_page(request.GET.get("page"))
    for row in queue:
        row.label=geo.CHANNELS.get(row.channel,"Actualización del perfil")
        row.why=geo.REASONS.get(row.reason,"Perfil actualizado")
        row.status=geo.STATES[row.state]
        row.signal=geo.OPTIONS[row.result]
        row.evidence=geo.SOURCES[row.source]
        row.history=GeoReview.objects.filter(observation=row.pk).order_by("pk")
        for entry in row.history:
            entry.label=geo.STATES[entry.decision]
    versions=Paginator(Policy.objects.filter(decided__isnull=False).order_by("-decided"),20).get_page(request.GET.get("versions"))
    for item in versions:
        decorate(item)
        item.current = item.code in active and item.pk==active[item.code].pk
    pending=Paginator(Policy.objects.filter(decided__isnull=True).order_by("pk"),15).get_page(request.GET.get("pending"))
    for item in pending:
        decorate(item)
        item.obsolete=item.base!=(active[item.code].pk if item.code in active else 0)
    ctx.update(model_admin.admin_site.each_context(request))
    ctx.update(title="Centro de Restricciones Geográficas",opts=model_admin.model._meta,form=form,
               summary=watch.summary(), rules=[decorate(p) for _,p in sorted(active.items())],
               versions=versions,queue=queue,state=state,pending=pending,legacy=CountryRule.objects.order_by("code"))
    return render(request,"admin/geography.html",ctx)
