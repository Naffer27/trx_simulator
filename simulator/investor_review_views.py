"""Separate authentication realm: cannot authenticate to admin, trading, or wallets.

Only session/authentication records are written. Financial reporting is GET-only.
"""
import base64
import uuid
from datetime import timedelta
from functools import wraps

import pyotp
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.middleware.csrf import rotate_token
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .investor_review import review_metrics
from .models import InvestorReviewAccess, InvestorReviewEvent, TOTPDevice
from .permission_levels import is_owner_root
from .two_factor import (_encrypt_secret, _decrypt_secret, _get_fernet, generate_qr_png,
                         totp_session_verified)

PENDING = 'investor_review_pending'
VERIFIED = 'investor_review_verified'
MAX_FAILURES = 5
NOTICE_VERSION = '2026-11-29-v3'
NOTICE_TEXT = 'Acceso confidencial.'


def private_page(view):
    @wraps(view)
    @never_cache
    def wrapped(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        # Keep same-origin form provenance for HTTPS CSRF checks, while
        # still withholding the review URL from external destinations.
        response['Referrer-Policy'] = 'same-origin'
        response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
        response['X-Frame-Options'] = 'DENY'
        response['Content-Security-Policy'] = (
            "default-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        return response
    return wrapped


def _stamp(access):
    return salted_hmac('investor-review-session', str(access.pk) + access.password_hash).hexdigest()


def _credential(request, key, *, lock=False):
    payload = request.session.get(key, {})
    try:
        pk = uuid.UUID(str(payload.get('id', '')))
    except (ValueError, AttributeError, TypeError):
        return None
    qs = InvestorReviewAccess.objects
    if lock:
        qs = qs.select_for_update()
    access = qs.filter(pk=pk).first()
    if not access or not access.available() or not constant_time_compare(str(payload.get('stamp', '')), _stamp(access)):
        return None
    if key == PENDING and payload.get('until', 0) <= timezone.now().timestamp():
        return None
    return access


def _failure(access):
    now = timezone.now()
    if access.locked_until and access.locked_until <= now:
        access.failed_attempts = 0
    access.failed_attempts += 1
    if access.failed_attempts >= MAX_FAILURES:
        access.locked_until = now + timedelta(minutes=15)
    access.save(update_fields=['failed_attempts', 'locked_until'])


@private_page
@require_http_methods(['GET', 'POST'])
def review_login(request):
    # Never reuse or replace an owner's ordinary authenticated session.
    if request.user.is_authenticated:
        return render(request, 'simulator/investor_review_auth.html', {
            'message': 'Abre este acceso en una ventana privada. Tu sesión actual pertenece al sistema principal.'}, status=403)
    error = None
    if request.method == 'POST':
        try:
            pk = uuid.UUID(request.POST.get('access_id', ''))
        except (ValueError, AttributeError):
            pk = None
        with transaction.atomic():
            access = InvestorReviewAccess.objects.select_for_update().filter(pk=pk).first() if pk else None
            valid = access and access.available() and check_password(request.POST.get('password', ''), access.password_hash)
            if valid:
                request.session.cycle_key()
                rotate_token(request)
                request.session.pop(VERIFIED, None)
                request.session[PENDING] = {'id': str(access.pk), 'stamp': _stamp(access),
                    'until': (timezone.now() + timedelta(minutes=10)).timestamp()}
                request.session.set_expiry(600)
                return redirect('simulator:investor_review_verify')
            if access and access.available():
                _failure(access)
            elif not access:
                # Comparable password-hash cost for unknown credentials.
                make_password(request.POST.get('password', '')[:256])
        error = 'Acceso no disponible. Revisa las credenciales o consulta al dueño.'
    return render(request, 'simulator/investor_review_auth.html', {'stage': 'login', 'error': error, 'notice_text': NOTICE_TEXT})


@private_page
@require_http_methods(['GET', 'POST'])
def review_verify(request):
    if request.user.is_authenticated:
        raise PermissionDenied
    error = None
    with transaction.atomic():
        access = _credential(request, PENDING, lock=True)
        if not access:
            request.session.pop(PENDING, None)
            return redirect('simulator:investor_review_login')
        # Fail closed in production rather than store an unencrypted 2FA secret.
        if not _get_fernet():
            return render(request, 'simulator/investor_review_auth.html', {
                'message': 'El acceso requiere que el dueño complete su configuración de seguridad.'}, status=503)
        if not access.totp_secret:
            access.totp_secret = _encrypt_secret(pyotp.random_base32())
            access.save(update_fields=['totp_secret'])
        try:
            secret = _decrypt_secret(access.totp_secret)
        except Exception:
            return render(request, 'simulator/investor_review_auth.html', {
                'message': 'Acceso temporalmente no disponible.'}, status=503)
        totp = pyotp.TOTP(secret)
        if request.method == 'POST':
            code = request.POST.get('code', '').strip()
            now_step = int(timezone.now().timestamp()) // 30
            steps = [step for step in (now_step-1, now_step, now_step+1)
                     if step > access.last_totp_step and constant_time_compare(totp.at(step*30), code)]
            if steps:
                access.last_totp_step = max(steps)
                access.totp_confirmed = True
                access.failed_attempts = 0
                access.locked_until = None
                access.last_access_at = timezone.now()
                access.save(update_fields=['last_totp_step', 'totp_confirmed', 'failed_attempts', 'locked_until', 'last_access_at'])
                InvestorReviewEvent.objects.create(access=access, event='SIGN_IN')
                request.session.cycle_key()
                rotate_token(request)
                request.session.pop(PENDING, None)
                request.session[VERIFIED] = {'id': str(access.pk), 'stamp': _stamp(access)}
                request.session.set_expiry(max(1, min(8*3600, int((access.expires_at-timezone.now()).total_seconds()))))
                return redirect('simulator:investor_review' if access.confidentiality_version == NOTICE_VERSION
                                and access.confidentiality_accepted_at else 'simulator:investor_review_notice')
            _failure(access)
            error = 'Código no válido, ya utilizado o vencido.'
        qr = None
        if not access.totp_confirmed:
            uri = totp.provisioning_uri(name=str(access.pk)[:8], issuer_name='Money · Revisión')
            qr = base64.b64encode(generate_qr_png(uri)).decode()
    return render(request, 'simulator/investor_review_auth.html', {'stage': 'verify', 'qr': qr, 'error': error})


@private_page
@require_http_methods(['GET', 'POST'])
def review_notice(request):
    with transaction.atomic():
        access = _credential(request, VERIFIED, lock=True)
        if request.user.is_authenticated or not access or not access.totp_confirmed:
            return redirect('simulator:investor_review_login')
        if request.method == 'POST' and request.POST.get('accept') == 'yes':
            if access.confidentiality_version != NOTICE_VERSION or not access.confidentiality_accepted_at:
                access.confidentiality_accepted_at = timezone.now()
                access.confidentiality_version = NOTICE_VERSION
                access.save(update_fields=['confidentiality_accepted_at', 'confidentiality_version'])
                InvestorReviewEvent.objects.create(access=access, event='ACCEPT', notice_version=NOTICE_VERSION)
            return redirect('simulator:investor_review')
    return render(request, 'simulator/investor_review_auth.html', {
        'stage': 'notice', 'notice_text': NOTICE_TEXT,
        'error': 'Debes aceptar el aviso para continuar.' if request.method == 'POST' else None})


@private_page
@require_GET
def review_dashboard(request):
    access = _credential(request, VERIFIED)
    if request.user.is_authenticated or not access or not access.totp_confirmed:
        request.session.pop(VERIFIED, None)
        return redirect('simulator:investor_review_login')
    if request.GET:
        return HttpResponseBadRequest('Esta vista solo admite cifras globales, sin filtros individuales ni exportaciones.')
    if not access.confidentiality_accepted_at or access.confidentiality_version != NOTICE_VERSION:
        return redirect('simulator:investor_review_notice')
    context = review_metrics()
    InvestorReviewEvent.objects.create(access=access, event='VIEW', notice_version=NOTICE_VERSION)
    context.update(expires_at=access.expires_at, preview=False, full_review=access.full_review, page='summary')
    return render(request, 'simulator/investor_review.html', context)


@private_page
@require_GET
def owner_review_preview(request):
    if not request.user.is_authenticated:
        return redirect(reverse('simulator:login') + '?next=' + request.path)
    if not request.user.is_active or not is_owner_root(request.user):
        raise PermissionDenied
    # This preview exposes company figures, so require enrollment even if staff 2FA is optional.
    if not TOTPDevice.objects.filter(user=request.user, confirmed=True).exists():
        request.session['2fa_next'] = request.path
        return redirect('simulator:totp_setup')
    if not totp_session_verified(request):
        request.session['2fa_next'] = request.path
        return redirect('simulator:totp_verify')
    if request.GET:
        return HttpResponseBadRequest('Vista global sin filtros.')
    context = review_metrics()
    context.update(preview=True, expires_at=None, full_review=True, page='summary')
    return render(request, 'simulator/investor_review.html', context)


@private_page
@require_POST
def review_logout(request):
    access = _credential(request, VERIFIED)
    if access:
        InvestorReviewEvent.objects.create(access=access, event='SIGN_OUT')
    request.session.pop(PENDING, None)
    request.session.pop(VERIFIED, None)
    request.session.cycle_key()
    return redirect('simulator:investor_review_login')


@private_page
@require_GET
def full_review_page(request, page, owner_preview=False):
    from .review_full import full_metrics, ops_aggregates
    from .review_full_demo import demo_crm, demo_metric_details
    if page not in ('crm', 'ops', 'metrics'):
        raise PermissionDenied
    access = None
    if owner_preview:
        if not request.user.is_authenticated:
            return redirect(reverse('simulator:login') + '?next=' + request.path)
        if not request.user.is_active or not is_owner_root(request.user):
            raise PermissionDenied
        if not TOTPDevice.objects.filter(user=request.user, confirmed=True).exists():
            request.session['2fa_next'] = request.get_full_path()
            return redirect('simulator:totp_setup')
        if not totp_session_verified(request):
            request.session['2fa_next'] = request.get_full_path()
            return redirect('simulator:totp_verify')
    else:
        access = _credential(request, VERIFIED)
        if request.user.is_authenticated or not access or not access.totp_confirmed:
            request.session.pop(VERIFIED, None)
            return redirect('simulator:investor_review_login')
        if not access.full_review:
            raise PermissionDenied
        if not access.confidentiality_accepted_at or access.confidentiality_version != NOTICE_VERSION:
            return redirect('simulator:investor_review_notice')
    allowed = {'section', 'client'} if page == 'crm' else set()
    if set(request.GET) - allowed or any(len(request.GET.getlist(k)) != 1 for k in request.GET):
        return HttpResponseBadRequest('Solo se admiten las secciones de demostración; no filtros de datos reales ni exportaciones.')
    context = {'page': page, 'preview': owner_preview, 'full_review': True,
               'expires_at': access.expires_at if access else None}
    if page == 'crm':
        section = request.GET.get('section', 'clients')
        if request.GET.get('client') and section != 'clients':
            return HttpResponseBadRequest('Ficha no disponible en esta sección.')
        try:
            context['demo'] = demo_crm(section, request.GET.get('client'))
        except ValueError:
            return HttpResponseBadRequest('Sección o ficha de demostración no encontrada.')
    elif page == 'ops':
        context['ops'] = ops_aggregates()
    else:
        context.update(full_metrics())
        context['details'] = demo_metric_details()
    if access:
        InvestorReviewEvent.objects.create(access=access, event='VIEW_' + page.upper(), notice_version=NOTICE_VERSION)
    return render(request, 'simulator/review_full.html', context)
