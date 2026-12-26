"""Ask Luma to redeliver the original receipt. Never credit a wallet here."""
from urllib.parse import quote
from datetime import timedelta
import requests
from django.utils import timezone
from django.core.cache import cache
from .luma_controls import LumaPolicy, report
from .luma_models import LumaQuote
from .luma_payments import receipts_enabled
from .luma_withdrawals import LumaManualAdapter
from .payout_providers import ProviderError


def recover_deposits(batch_size=20):
    policy=LumaPolicy.objects.filter(pk=1,recover=True,since__isnull=False).first()
    if not policy or not receipts_enabled():
        return {'enabled':False}
    now=timezone.now()
    cursor=cache.get('luma:recovery:after')
    base_qs=LumaQuote.objects.filter(status='WAITING',intent_token__isnull=False,
        created_at__gte=policy.since,created_at__lte=now-timedelta(minutes=15)).order_by('pk')
    size=min(max(batch_size,1),50)
    rows=list((base_qs.filter(pk__gt=cursor) if cursor else base_qs)[:size])
    if not rows and cursor:
        rows=list(base_qs[:size])
    stats={'enabled':True,'checked':0,'queued':0,'review':0}
    for q in rows:
        cache.set('luma:recovery:after',str(q.pk),86400)
        stats['checked']+=1
        ref=f'DEP-{q.pk}'
        try:
            base,headers=LumaManualAdapter()._connection()
            url=base+'/api/v1/payment-intents/'+quote(q.intent_token,safe='')+'/'
            opts=dict(headers=headers,timeout=(3,5),allow_redirects=False)
            response=requests.get(url,**opts)
            row=response.json()
            if response.status_code!=200 or not isinstance(row,dict):
                raise ValueError
            if row.get('status') in ('PENDING','SUBMITTED','EXPIRED','CANCELLED') and not row.get('deposit_receipt'):
                continue
            if (row.get('id')!=q.intent_token or row.get('status')!='VERIFIED'
                or not row.get('deposit_receipt') or row.get('currency')!=q.currency
                or row.get('network')!=q.network or row['customer']['id']!=q.customer_ref
                or row['metadata']['money_quote']!=str(q.pk)):
                raise ValueError
            if not LumaQuote.objects.filter(pk=q.pk,status='WAITING').exists():
                continue
            response=requests.post(url+'recover/',json={'money_quote':str(q.pk),'customer_id':q.customer_ref},**opts)
            if response.status_code==202 and response.json()=={'requeued':True}:
                stats['queued']+=1
                continue
            raise ValueError
        except (requests.RequestException,ProviderError,ValueError,TypeError,KeyError):
            if LumaQuote.objects.filter(pk=q.pk,status='WAITING').exists():
                report(ref,'Revisar entrega del recibo firmado de Luma')
                stats['review']+=1
    return stats
