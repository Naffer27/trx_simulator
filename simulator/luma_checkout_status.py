"""Read-only payment presentation. Only the signed callback credits the wallet."""
import hashlib,re
from urllib.parse import quote, urlparse
import requests
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from .luma_payments import number, LumaError


def valid_tron_address(address):
    if not isinstance(address,str) or len(address)!=34:return False
    alphabet='123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
    try:
        n=0
        for char in address:n=n*58+alphabet.index(char)
        raw=n.to_bytes(25,'big')
        return raw[0]==65 and hashlib.sha256(hashlib.sha256(raw[:-4]).digest()).digest()[:4]==raw[-4:]
    except (ValueError,OverflowError):return False


def payment_display(q):
    if q is None:return None
    if q.status=='CREDITED':return {'label':'Depósito acreditado','message':'El saldo ya está en tu cartera Money. No repitas el envío.','done':True}
    if q.status in ('QUOTED','REQUESTING'):return None
    fallback={'label':'Estado pendiente de comprobar','message':'No envíes fondos hasta que podamos comprobar este depósito. Si ya pagaste, no repitas el envío.'}
    if q.status!='WAITING' or not q.intent_token:return fallback
    base=getattr(settings,'LUMA_API_BASE','').rstrip('/')
    if urlparse(base).scheme!='https':return fallback
    try:
        response=requests.get(base+'/api/v1/payment-intents/'+quote(q.intent_token,safe='')+'/',headers={'Authorization':'Bearer '+settings.LUMA_API_KEY},timeout=10,allow_redirects=False)
        response.raise_for_status();d=response.json();w=d['external_wallet']
        expiry=parse_datetime(d['expires_at']) if d['expires_at'] else None
        valid=(d['id']==q.intent_token and d['currency']==q.currency and d['network']==q.network and number(d['amount'])==q.gross_usdt and d['customer']['id']==q.customer_ref and d['metadata']['money_quote']==str(q.pk) and w['currency']==q.currency and w['network']==q.network and (valid_tron_address(w['address']) if q.network=='USDT_TRC20' else bool(re.fullmatch(r'0x[0-9a-fA-F]{40}',w['address'])) and int(w['address'],16)!=0) and (d['expires_at'] is None or (expiry is not None and timezone.is_aware(expiry))))
        if not valid:return fallback
        if d.get('deposit_receipt') or d['status'] in ('VERIFIED','SUBMITTED'):
            return {'label':'Pago en revisión','message':'Estamos comprobando la acreditación en Money. No repitas el envío.'}
        if d['status'] in ('CANCELLED','EXPIRED') or (expiry is not None and expiry<=timezone.now()):
            return {'label':'Depósito cerrado','message':'No envíes fondos a este cobro. Si ya pagaste, contacta con soporte para revisar el depósito.'}
        if d['status']!='PENDING':return fallback
        return {'label':'Instrucciones de depósito','address':w['address'],'no_expiry':expiry is None,'message':'Envía una sola vez el importe indicado. Si ya pagaste, espera la confirmación y no repitas el envío.'}
    except (requests.RequestException,ValueError,KeyError,TypeError,LumaError):return fallback
