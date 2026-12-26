"""Owner-only rehearsal desk. No production providers, files, bank or customer data."""
import uuid
from decimal import Decimal as D

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, RequestDataTooBig
from django.db import IntegrityError
from django.http import HttpResponseNotAllowed, HttpResponseBadRequest
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect

from . import deposit_lab as lab
from .deposit_lab_models import DepositTrial, DepositPolicy, DepositEvent, METHODS, CURRENCIES, MODES, STATES, ENTITIES
from .psp_admin import Restricted
from .templatetags.deposit_lab_tags import totals

COUNTRY = (('', 'Sin confirmar'),) + tuple(sorted(((k, v[0]) for k,v in lab.COUNTRIES.items()),key=lambda x:x[1]))
METHOD = dict(METHODS)


def amount(label,initial):
    return forms.DecimalField(label=label, min_value=D('0.01'), decimal_places=2, max_digits=11, initial=initial)


class Route(forms.Form):
    entity = forms.ChoiceField(label='Entidad', choices=ENTITIES)
    country = forms.ChoiceField(label='País de residencia', choices=COUNTRY, required=False)
    method = forms.ChoiceField(label='Método', choices=METHODS)
    currency = forms.ChoiceField(label='Moneda', choices=CURRENCIES)


class PolicyForm(forms.Form):
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    mode = forms.ChoiceField(label='Política del ensayo', choices=MODES,initial='review')
    maximum = amount('Por operación',500)
    daily = amount('Por día',1000)
    monthly = amount('Por mes',5000)


class TrialForm(forms.Form):
    token = forms.UUIDField(widget=forms.HiddenInput)
    client = forms.ChoiceField(label='Titular simulado', choices=tuple((x,x) for x in lab.CLIENTS))
    amount = amount('Importe de prueba',100)


def identify(raw):
    try:
        return uuid.UUID(raw)
    except (ValueError,TypeError,AttributeError) as exc:
        raise lab.LabError('Referencia inválida.') from exc


@admin.register(DepositTrial)
class Desk(Restricted):
    readonly_fields = tuple(f.name for f in DepositTrial._meta.fields)

    def has_change_permission(self, request, obj=None):
        return obj is None and self.has_module_permission(request)

    @method_decorator(csrf_protect)
    def changelist_view(self, request, extra_context=None):
        if not self.has_module_permission(request):
            raise PermissionDenied
        if request.method not in ('GET','POST'):
            return HttpResponseNotAllowed(['GET','POST'])
        try:
            if request.method=='POST' and (int(request.META.get('CONTENT_LENGTH') or 0)>40000 or request.FILES):
                return HttpResponseBadRequest('Solo texto de ensayo de hasta 32 KB.')
            return self.desk(request)
        except (ValueError,RequestDataTooBig):
            return HttpResponseBadRequest('Formulario de ensayo no válido.')

    def desk(self,request):
        path=reverse('admin:simulator_deposittrial_changelist')
        sent=request.method=='POST'
        params=request.POST if sent else request.GET
        cmd=params.get('do') if sent else None
        actor=request.user.pk
        selected=None
        if params.get('item'):
            try:
                selected=DepositTrial.objects.get(pk=identify(params['item']))
            except (DepositTrial.DoesNotExist,lab.LabError):
                return HttpResponseBadRequest('Selecciona una solicitud de ensayo.')
        defaults=({k:getattr(selected,k) for k in Route.base_fields} if selected else
                  dict(entity='MB',country='',method='wire',currency='USD'))
        form=Route(params if cmd in ('save','open') or 'method' in params else defaults)
        if not form.is_valid():
            return HttpResponseBadRequest('Revisa el país, la moneda y el método.')
        keys=form.cleaned_data
        query='?entity={entity}&country={country}&method={method}&currency={currency}'.format(**keys)
        current=DepositPolicy.objects.filter(**keys).first()
        cfg={k:getattr(current,k) for k in PolicyForm.base_fields} if current else dict(version=0)
        policy=PolicyForm(params if cmd=='save' else None, initial=cfg)
        trial=TrialForm(params if cmd=='open' else None,initial={'token':uuid.uuid4()})
        warn=None
        try:
            if sent:
                suffix=query
                if cmd=='save' and policy.is_valid():
                    row=lab.policy(actor,**keys,**policy.cleaned_data)
                    msg=f'Regla de ensayo v{row.version} guardada.'
                elif cmd=='open' and trial.is_valid():
                    item=lab.request_trial(actor,**keys,**trial.cleaned_data)
                    suffix='?item='+item.pk.hex
                    msg='Solicitud de ensayo registrada. '+item.get_status_display()
                elif cmd=='step':
                    item=lab.advance(actor,identify(params.get('item')),params.get('step'),
                                     identify(params.get('token')),params.get('cost','0'))
                    suffix='?item='+item.pk.hex
                    msg='Estado de ensayo · '+item.get_status_display()
                elif cmd=='csv':
                    report=lab.import_statement(actor,params.get('statement',''))
                    msg='Abonos · {credited} / En revisión · {review} / Duplicados omitidos · {duplicate}'.format(**report)
                    if params.get('item'):
                        suffix='?item='+identify(params['item']).hex
                else:
                    raise lab.LabError('Revisa los campos del formulario.')
                messages.success(request,msg)
                return redirect(path+suffix)
        except (lab.LabError,IntegrityError,DepositTrial.DoesNotExist) as exc:
            warn=str(exc) if isinstance(exc,lab.LabError) else 'La referencia falta o cambió. Recarga la ficha.'
        items=DepositTrial.objects.order_by('-updated','pk')
        scope=request.GET.get('scope','')
        if scope=='action':
            items=items.filter(status__in=['review','refund_pending','dispute'])
        elif scope=='ib':
            items=items.filter(ib_review=True)
        elif scope in dict(STATES):
            items=items.filter(status=scope)
        events=DepositEvent.objects.order_by('-created','-pk')
        example=''
        if selected and selected.method=='wire':
            example=','.join(lab.HEADER)+'\n'+','.join(('TEST-'+selected.pk.hex[:16].upper(),
                'SIM-'+selected.pk.hex,selected.client,selected.currency,str(selected.amount),'0.00'))
        from django.core.paginator import Paginator
        page=Paginator(items,20).get_page(request.GET.get('page'))
        alerts=Paginator(events.filter(kind='wire_review'),15).get_page(request.GET.get('alerts'))
        ctx=dict(self.admin_site.each_context(request), opts=self.opts, title='Centro de Control de Depósitos',
                 path=path,rule=current,route=form,keys=keys,policy=policy,trial=trial,warn=warn,
                 item=selected,steps=lab.actions(selected) if selected else [],example=example,token=uuid.uuid4(),
                 history=events.filter(trial=selected.pk) if selected else [],page=page,scope=scope,
                 events=events[:15],rules=DepositPolicy.objects.order_by('-updated')[:12],
                 revisions=events.filter(kind='rule')[:12],alerts=alerts,summary=totals(),states=STATES,
                 country_name=dict(COUNTRY)[keys['country']],method_name=METHOD[keys['method']])
        return TemplateResponse(request,'simulator/deposit_lab.html',ctx)
