from django import template
from django.db import DatabaseError
from django.db.models import Count, Sum, Q, Min
from django.urls import NoReverseMatch, reverse

from simulator.deposit_lab_models import DepositTrial, DepositEvent

register = template.Library()


def totals():
    rows = DepositTrial.objects.all()
    pending = Q(status__in=['review','refund_pending','dispute'])
    data = rows.aggregate(total=Count('pk'), waiting=Count('pk',filter=Q(status__in=[
        'waiting','verified','authorized','captured'])), action=Count('pk',filter=pending),
        oldest=Min('created',filter=pending), matched=Count('pk',filter=Q(status='credited')),
        disputes=Count('pk',filter=Q(status='dispute')), ib=Count('pk',filter=Q(ib_review=True)))
    grouped = rows.values('entity','currency','method').order_by('entity','currency','method').annotate(
        n=Count('pk'), gross=Sum('received'), fees=Sum('cost'),
        spent=Sum('spent'), shortfall=Sum('shortfall'),
        held=Sum('received',filter=Q(status__in=['review','refund_pending'],balance=0),default=0),
        balance=Sum('balance'), returns=Sum('received',filter=Q(status__in=['refunded','lost']),default=0))
    data['groups']=list(grouped)
    for group in data['groups']:
        group['net']=group['gross']-group['returns']-group['fees']
        group['difference']=(group['net']+group['fees']-group['held']-group['balance']
                             -group['spent']+group['shortfall'])
    alerts=DepositEvent.objects.filter(kind='wire_review')
    data['warnings']=alerts.count()
    data['unknown']=alerts.filter(trial__isnull=True).count()
    data['url']=reverse('admin:simulator_deposittrial_changelist')
    return data


@register.simple_tag(takes_context=True)
def deposit_summary(context):
    request=context.get('request')
    user=getattr(request,'user',None)
    if not (user and user.is_active and user.is_staff and user.is_superuser):
        return None
    if getattr(request,'path','') not in (reverse('simulator:ops_panel'),reverse('simulator:crm_metrics')):
        return None
    try:
        return totals()
    except (DatabaseError,NoReverseMatch):
        return {'unavailable':True}
