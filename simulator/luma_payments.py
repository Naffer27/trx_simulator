"""Fixed quotes + signed receipt settlement. No calls to NOWPayments."""
import hashlib,hmac,json,re,time,os,secrets
from decimal import Decimal,InvalidOperation,ROUND_DOWN
from urllib.parse import urlparse
import requests
from django.conf import settings
from django.db import transaction,IntegrityError
from django.utils import timezone
from .luma_models import LumaQuote
from .models import Wallet,WalletTransaction
from .wallet_ledger import credit_wallet

class LumaError(ValueError): pass

def enabled():
    return bool(getattr(settings,'LUMA_PAYMENTS_ENABLED',False))


def receipts_enabled():
    # Closing the checkout must not discard signed notices for pending quotes.
    # Operations can still stop all receipt handling explicitly.
    switch = getattr(settings, "LUMA_RECEIPTS_ENABLED", os.getenv("LUMA_RECEIPTS_ENABLED"))
    configured = enabled() or len(getattr(settings, "LUMA_WEBHOOK_SECRET", "") or "") >= 32
    return configured and (switch is None or str(switch).lower() in ("true", "1"))


def _admit(usd):
    from .psp import guard, PaymentBlocked
    try:
        guard("deposit", "luma", usd)
    except PaymentBlocked as exc:
        raise LumaError(str(exc)) from exc

def number(value):
    try: result=Decimal(str(value))
    except (InvalidOperation,ValueError,TypeError): raise LumaError('Importe inválido.') from None
    if not result.is_finite(): raise LumaError('Importe inválido.')
    return result

def deposit_routes(user):
    from .luma_pilot import allowed
    if getattr(settings, 'LUMA_ETHEREUM_DEPOSITS_ENABLED', False) and allowed(user):
        return LumaQuote.ROUTES
    return LumaQuote.ROUTES[:1]

def require_receiver(network):
    if network in ('USDT_ERC20', 'USDC_ERC20') and not getattr(settings, 'LUMA_ETHEREUM_RECEIVING_READY', False):
        raise LumaError('Ethereum está pendiente de una dirección de tesorería para el piloto. Todavía no se puede generar una instrucción de pago.')

def _same_quote(q,user,network,gross,project):
    base=q.credit_usd if q.unique_amount else q.gross_usdt
    if q.user_id!=user.pk or q.network!=network or base!=gross or q.project_slug!=project:
        raise LumaError('La solicitud ya se usó con otros datos. Abre un depósito nuevo.')
    return q


def create_quote(user,gross,network='USDT_TRC20', *, request_id=None):
    if network not in dict(deposit_routes(user)):
        raise LumaError('Método de depósito no disponible.')
    require_receiver(network)
    from .luma_pilot import deposit_allowed as allowed
    from .luma_controls import permits
    if not allowed(user) or not permits(gross,'deposit'): raise LumaError('Ensayo interno: cuenta o importe no autorizado.')
    if not enabled(): raise LumaError('Luma está desactivado.')
    gross=number(gross);rate=number(getattr(settings, 'LUMA_USD_PER_' + network.split('_')[0], '0'))
    fee_percent=number(getattr(settings,'LUMA_FEE_PERCENT','-1'))
    project=getattr(settings,'LUMA_PROJECT_SLUG','')
    if not (0<gross<=Decimal('10000') and gross==gross.quantize(Decimal('.01')) and 0<rate<=100 and rate==rate.quantize(Decimal('.00000001')) and 0<=fee_percent<100 and project):
        raise LumaError('Cotización no configurada o importe fuera de límites.')
    fee=(gross*fee_percent/100).quantize(Decimal('.000001'),rounding=ROUND_DOWN)
    net=gross-fee;usd=(net*rate).quantize(Decimal('.01'),rounding=ROUND_DOWN)
    if usd<=0: raise LumaError('El neto es inferior a un centavo USD.')
    _admit(gross * rate)
    values=dict(network=network,customer_profile={'name':(user.get_username() + (' · ' + user.get_full_name().strip() if user.get_full_name().strip() else ''))[:255],'email':user.email},user=user,gross_usdt=gross,fee_usdt=fee,net_usdt=net,usd_per_usdt=rate,credit_usd=usd,project_slug=project,customer_ref=f'money-user:{user.pk}',expires_at=None)
    unique_enabled=getattr(settings,'LUMA_UNIQUE_DEPOSITS_ENABLED',os.getenv('LUMA_UNIQUE_DEPOSITS_ENABLED','0')=='1')
    if request_id is not None:
        # The signed form UUID is the idempotency key for both deposit modes.
        values['id']=request_id
        prior=LumaQuote.objects.filter(pk=request_id).first()
        if prior:
            return _same_quote(prior,user,network,gross,project)
    if not unique_enabled or network != 'USDT_TRC20':
        if request_id is None:
            return LumaQuote.objects.create(**values)
        q,_=LumaQuote.objects.get_or_create(pk=request_id,defaults=values)
        return _same_quote(q,user,network,gross,project)
    if fee_percent!=0 or rate!=1:
        raise LumaError('La identificación automática requiere la cotización sin comisión 1:1 configurada.')
    # Reserve forever, including abandoned quotes: late transfers must not be
    # assigned to a later customer. The unique DB field serializes collisions.
    for _ in range(32):
        exact=gross+Decimal(secrets.randbelow(9999)+1)*Decimal('0.000001')
        try:
            with transaction.atomic():
                if LumaQuote.objects.filter(project_slug=project,gross_usdt=exact).exists():continue
                return LumaQuote.objects.create(**dict(values,gross_usdt=exact,net_usdt=exact,unique_amount=exact))
        except IntegrityError:
            if request_id is not None:
                q=LumaQuote.objects.filter(pk=request_id).first()
                if q:
                    return _same_quote(q,user,network,gross,project)
            continue
    raise LumaError('No hay un importe único disponible. Contacta con soporte antes de enviar fondos.')

def _payment_response_data(response):
    try:
        data=response.json()
    except ValueError:
        raise LumaError('No se pudo comprobar la respuesta del servicio de depósitos. Conserva esta cotización y contacta con soporte.') from None
    if response.status_code not in (200,201):
        error=data.get('error','') if isinstance(data,dict) else ''
        if response.status_code in (400,422) and isinstance(error,str) and 'No hay direcciones exclusivas disponibles' in error:
            raise LumaError('Depósitos temporalmente no disponibles: no quedan direcciones de recepción libres. Contacta con soporte. Reintentar o crear otra cotización no resolverá este bloqueo.')
        if isinstance(error, str) and 'No hay una dirección Ethereum libre' in error:
            raise LumaError('No queda una dirección Ethereum libre para este token. Pide a tesorería otra dirección antes de enviar fondos.')
        if response.status_code in (401,403):
            raise LumaError('El servicio de depósitos requiere una revisión de configuración. Contacta con soporte; no envíes fondos.')
        if response.status_code==429:
            raise LumaError('Demasiados intentos. Espera unos minutos y vuelve a esta misma cotización.')
        if response.status_code==409:
            raise LumaError('Este cobro requiere revisión. Conserva esta cotización y contacta con soporte.')
        raise LumaError('El servicio no confirmó el cobro. Conserva esta cotización y contacta con soporte antes de enviar fondos.')
    if not isinstance(data,dict):
        raise LumaError('Respuesta de depósito inválida. Conserva esta cotización y contacta con soporte.')
    return data

def activate_quote(quote_id,user):
    from .luma_pilot import deposit_allowed as allowed
    from .luma_controls import permits
    if not allowed(user): raise LumaError('Ensayo interno: cuenta no autorizada.')
    if not enabled(): raise LumaError('Luma está desactivado.')
    # Fixed idempotency key and request body, including after network timeout.
    with transaction.atomic():
        q=LumaQuote.objects.select_for_update().get(pk=quote_id,user=user)
        if not permits(q.credit_usd if q.unique_amount else q.gross_usdt,'deposit'): raise LumaError('Importe fuera del ensayo interno.')
        if q.network not in dict(deposit_routes(user)):
            raise LumaError('Método de depósito no disponible.')
        if q.status=='WAITING': return q
        _admit(q.credit_usd if q.unique_amount else q.gross_usdt * q.usd_per_usdt)
        require_receiver(q.network)
        if q.status not in ('QUOTED','REQUESTING') or (q.expires_at is not None and q.expires_at<=timezone.now()): raise LumaError('Cotización vencida o no disponible.')
        q.status='REQUESTING';q.save(update_fields=['status'])
    base=getattr(settings,'LUMA_API_BASE','').rstrip('/')
    key=getattr(settings,'LUMA_API_KEY','')
    if urlparse(base).scheme!='https' or not key: raise LumaError('Conexión no configurada.')
    payload={'amount':str(q.gross_usdt),'currency':q.currency,'network':q.network,'customer_id':q.customer_ref,'expires_at':q.expires_at.isoformat() if q.expires_at else None,'metadata':{'money_quote':str(q.pk)}}
    if q.customer_profile:
        payload['customer_name']=q.customer_profile.get('name','')
        payload['customer_email']=q.customer_profile.get('email','')
    if q.unique_amount:
        if q.unique_amount!=q.gross_usdt:raise LumaError('La reserva del importe no coincide.')
        payload['metadata']['deposit_matching']='unique-amount-v1'
    try:
        response=requests.post(base+'/api/v1/payment-intents/',json=payload,headers={'Authorization':'Bearer '+key,'Idempotency-Key':'money:'+str(q.pk)},timeout=15,allow_redirects=False)
    except requests.RequestException:
        raise LumaError('No se pudo confirmar la respuesta. Conserva esta cotización; no crees otro cobro ni envíes fondos todavía.') from None
    # Interpret an explicit HTTP rejection outside the network exception handler.
    # LumaError inherits ValueError and must never be swallowed as a JSON error.
    data=_payment_response_data(response)
    try:
        fq=data['fee_quote']; token=data['id'];pay_url=data['pay_url']
        valid=(data['currency']==q.currency and data['network']==q.network and number(data['amount'])==q.gross_usdt and data['customer']['id']==q.customer_ref and data['metadata']['money_quote']==str(q.pk) and number(fq['fee'])==q.fee_usdt and number(fq['net'])==q.net_usdt and isinstance(token,str) and 0<len(token)<=100 and urlparse(pay_url).scheme=='https' and urlparse(pay_url).netloc==urlparse(base).netloc)
    except (KeyError,TypeError,LumaError): valid=False
    if not valid:
        from .luma_controls import report
        LumaQuote.objects.filter(pk=q.pk,status='REQUESTING').update(status='REVIEW')
        report(f'DEP-{q.pk}','Respuesta de cobro incompleta o diferente')
        raise LumaError('El cobro no coincide con la cotización. Requiere revisión.')
    with transaction.atomic():
        q=LumaQuote.objects.select_for_update().get(pk=q.pk)
        if q.status in ('WAITING','CREDITED'):
            if q.intent_token!=token: raise LumaError('Conflicto de cobro.')
            return q
        if q.status!='REQUESTING': raise LumaError('Estado no válido.')
        q.intent_token=token;q.pay_url=pay_url;q.status='WAITING';q.save(update_fields=['intent_token','pay_url','status'])
    return q

def authenticate(body,header):
    secret=getattr(settings,'LUMA_WEBHOOK_SECRET','')
    if len(secret)<32 or len(body)>65536: return False
    try:
        fields=dict(x.split('=',1) for x in header.split(','))
        if set(fields)!={'t','v1'} or abs(int(time.time())-int(fields['t']))>300:return False
        expected=hmac.new(secret.encode(),(fields['t']+'.').encode()+body,hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected,fields['v1'])
    except (TypeError,ValueError):return False

def settle_receipt(payload):
    if not receipts_enabled(): raise LumaError('Recepción de avisos desactivada.')
    try:
        data=payload['data'];r=data['deposit_receipt'];event=payload['event_id'];token=data['token']
        if payload['event']!='payment_intent.verified' or data['status']!='VERIFIED' or r['event_id']!=event or not isinstance(event,str) or not 0<len(event)<=200: raise LumaError('Evento inválido.')
        if not isinstance(token,str) or not 0<len(token)<=100:raise LumaError('Identificador de cobro inválido.')
        tx=r['tx_hash']
        if not isinstance(tx,str) or not re.fullmatch('[0-9a-fA-F]{64}',tx):raise LumaError('Transacción inválida.')
        digest=hashlib.sha256(json.dumps({'event':event,'data':data},sort_keys=True).encode()).hexdigest()
        with transaction.atomic():
            q=LumaQuote.objects.select_for_update().get(intent_token=token)
            if q.status=='CREDITED':
                if q.receipt_digest!=digest:raise LumaError('Duplicado conflictivo.')
                return 'duplicate'
            if q.status!='WAITING':raise LumaError('Cobro no disponible.')
            if data['project_slug']!=q.project_slug or data['customer_id']!=q.customer_ref or data['network']!=q.network or data['currency']!=q.currency or r['currency']!=q.currency:raise LumaError('Identidad o moneda incorrecta.')
            if number(data['amount'])!=q.gross_usdt or number(r['gross_amount'])!=q.gross_usdt or number(r['fee_amount'])!=q.fee_usdt or number(r['net_amount'])!=q.net_usdt:raise LumaError('Importes diferentes a la cotización.')
            # User ownership is from the immutable quote, never from webhook input.
            wallet,_=Wallet.objects.get_or_create(user_id=q.user_id)
            if wallet.currency!='USD':raise LumaError('Moneda de cartera incorrecta.')
            entry=credit_wallet(wallet.pk,q.credit_usd,WalletTransaction.TX_DEPOSIT,note=f'Lumayra quote {q.pk}; fixed USD/{q.currency} {q.usd_per_usdt}')
            q.status='CREDITED';q.event_id=event;q.tx_hash=tx.lower();q.receipt_digest=digest;q.wallet_transaction=entry;q.credited_at=timezone.now()
            q.confirmation_email_to=q.user.email
            q.confirmation_email_status='PENDING' if q.confirmation_email_to else 'NO_ADDRESS'
            q.save()
            return 'credited'
    except (KeyError,TypeError,LumaQuote.DoesNotExist,IntegrityError):raise LumaError('Recibo no reconocido o ya asociado a otro cobro.') from None
