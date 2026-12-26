import json
from uuid import UUID, uuid4
from django.core.signing import TimestampSigner, BadSignature
from .luma_controls import limit
from .luma_pilot import allowed as can_withdraw
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse,JsonResponse,Http404
from django.conf import settings
from django.shortcuts import render,redirect,get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from .luma_models import LumaQuote
from .luma_payments import deposit_routes,enabled,create_quote,activate_quote,authenticate,settle_receipt,LumaError,number

@login_required
def checkout(request,quote_id=None):
    from .luma_pilot import deposit_allowed as allowed
    if not enabled() or not allowed(request.user):raise Http404
    from .aml import entry_restricted, BLOCKED
    if request.method == "POST" and entry_restricted(request.user):
        return HttpResponse(BLOCKED, status=403)
    from .views import _is_email_verified,_has_accepted_terms
    if not _is_email_verified(request.user) or not _has_accepted_terms(request.user):
        return HttpResponse('Verifica tu correo y acepta las condiciones antes de depositar.',status=403)
    q=get_object_or_404(LumaQuote,pk=quote_id,user=request.user) if quote_id else None
    if q is None:
        from .psp import guard, PaymentBlocked
        try:
            guard("deposit", "luma")
        except PaymentBlocked as exc:
            return HttpResponse(str(exc), status=503)
    if q and q.network not in dict(deposit_routes(request.user)) and q.status != 'CREDITED':
        raise Http404
    form_signer = TimestampSigner(salt=f"luma.deposit-form.{request.user.pk}")
    error=None
    from .luma_pilot import deposit_allowed as allowed
    if not allowed(request.user):return HttpResponse('Tu cuenta no está habilitada para depósitos.',status=403)
    if request.method=='POST':
        try:
            if q:
                if request.POST.get('accept')!='yes':raise LumaError('Confirma la cotización antes de continuar.')
                q=activate_quote(q.pk,request.user)
                return redirect('simulator:luma_quote',quote_id=q.pk)
            network = request.POST.get("network", "USDT_TRC20")
            if network not in dict(deposit_routes(request.user)): raise LumaError("Método de depósito no disponible.")
            try:
                request_id = UUID(form_signer.unsign(request.POST.get('deposit_form',''),max_age=3600))
            except (ValueError, BadSignature):
                raise LumaError('Vuelve a abrir el formulario de depósito.') from None
            gross=number(request.POST.get('gross_usdt'))
            existing=LumaQuote.objects.filter(user=request.user,network=network,status='WAITING',
                expires_at__isnull=True).order_by('-created_at').first()
            if (network=='USDT_TRC20' and existing and
                    not LumaQuote.objects.filter(pk=request_id,user=request.user).exists()):
                pending_amount=existing.credit_usd if existing.unique_amount else existing.gross_usdt
                if pending_amount!=gross:
                    raise LumaError(f'Para ver la dirección de tu depósito pendiente, ingresa {pending_amount:.2f} {existing.currency} en el formulario.')
                return redirect('simulator:luma_quote',quote_id=existing.pk)
            q=create_quote(request.user,gross,network,request_id=request_id)
            return redirect('simulator:luma_quote',quote_id=q.pk)
        except LumaError as exc:error=str(exc)
    elif request.method!='GET':return HttpResponse(status=405)
    from .luma_checkout_status import payment_display
    from django.utils import timezone
    display=payment_display(q) if q else None
    return render(request,'simulator/luma_status.html' if display else 'simulator/luma_checkout.html',{'deposit_limit':limit('deposit'),'pilot_withdraw':can_withdraw(request.user),'withdraw_limit':limit('withdraw'),'deposit_form':form_signer.sign(str(uuid4())) if q is None else '', 'routes':deposit_routes(request.user),'ethereum_ready':getattr(settings,'LUMA_ETHEREUM_RECEIVING_READY',False),'quote':q,'error':error,'payment':display,'quote_expired':bool(q and q.expires_at and q.expires_at<=timezone.now()),'active_section':'deposit'})

@csrf_exempt
@require_POST
def callback(request):
    from .luma_payments import receipts_enabled
    if not receipts_enabled():return JsonResponse({'error':'disabled'},status=503)
    try: size=int(request.META.get('CONTENT_LENGTH') or 0)
    except ValueError:return JsonResponse({'error':'invalid size'},status=400)
    if size>65536:return JsonResponse({'error':'body too large'},status=413)
    body=request.body
    if not authenticate(body,request.headers.get('X-Treasury-Signature','')):return JsonResponse({'error':'invalid signature'},status=401)
    try:
        payload=json.loads(body)
        if not isinstance(payload,dict):raise LumaError('invalid payload')
        result=settle_receipt(payload)
    except (ValueError,TypeError):return JsonResponse({'error':'receipt requires review'},status=422)
    return JsonResponse({'result':result})
