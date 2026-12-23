"""CHARTS-LOGIN DIC-2026: entrada propia de MB Charts (usuario + codigo de Authy).

Solo existe en la direccion de CHARTS_BASE_URL. El login del dashboard no se
toca: en el dominio principal /login/ sigue siendo el de siempre.
"""
import hashlib
import re
from urllib.parse import urlparse

import pyotp
from django.conf import settings
from django.contrib.auth import get_user_model, login
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .models import TOTPDevice, TradingAccount
from .safe_next import safe_next
from .two_factor import _decrypt_secret

MAX_FAILS = 5
LOCK_SECONDS = 300
GENERIC_ERROR = "Usuario o código incorrecto."
LOCKED_ERROR = "Demasiados intentos. Espera cinco minutos."


def is_charts_host(request) -> bool:
    from .context_processors import _charts_base
    host = urlparse(_charts_base()).netloc.lower()
    return bool(host) and request.get_host().lower() == host


def login_dispatch(request):
    """/login/: en charts.* entra la pantalla propia; en el resto, la de siempre."""
    if is_charts_host(request):
        return charts_login_view(request)
    from .views import login_view
    return login_view(request)


def _keys(ip, ident):
    h = hashlib.sha256(ident.lower().encode()).hexdigest()[:32]
    return (f"chartslogin:fail:ip:{ip}", f"chartslogin:fail:id:{h}")


def _find_user(ident):
    User = get_user_model()
    ident = (ident or "").strip()
    if not ident or len(ident) > 254:
        return None
    qs = User.objects.filter(is_active=True).filter(
        Q(username__iexact=ident) | Q(email__iexact=ident))
    return qs.first() if qs.count() == 1 else None


def _verify_totp(user, code) -> TOTPDevice | None:
    if not re.fullmatch(r"[0-9]{6}", code or ""):
        return None
    with transaction.atomic():
        device = (TOTPDevice.objects.select_for_update()
                  .filter(user=user, confirmed=True).first())
        if not device:
            return None
        try:
            totp = pyotp.TOTP(_decrypt_secret(device.secret))
            step = int(timezone.now().timestamp()) // totp.interval
            for candidate in (step, step - 1, step + 1):
                if candidate > device.login_last_step and constant_time_compare(
                        totp.generate_otp(candidate), code):
                    device.login_last_step = candidate
                    device.save(update_fields=["login_last_step"])
                    return device
        except Exception:
            return None
    return None


@never_cache
@require_http_methods(["GET", "POST"])
def charts_login_view(request):
    from .observability import get_client_ip, security_log
    nxt = safe_next(request, request.POST.get("next") or request.GET.get("next"))
    if request.user.is_authenticated and request.method == "GET":
        return redirect(nxt or "simulator:dashboard_v2")
    error, status, ident = None, 200, ""
    if request.method == "POST":
        ident = (request.POST.get("username") or "").strip()[:254]
        code = (request.POST.get("code") or "").strip()
        ip = get_client_ip(request)
        k_ip, k_id = _keys(ip, ident)
        if cache.get(k_ip, 0) >= MAX_FAILS or cache.get(k_id, 0) >= MAX_FAILS:
            error, status = LOCKED_ERROR, 429
        else:
            user = _find_user(ident)
            device = _verify_totp(user, code) if user is not None else None
            if device is not None:
                cache.delete(k_ip)
                cache.delete(k_id)
                login(request, user, backend=settings.AUTHENTICATION_BACKENDS[0])
                active = (TradingAccount.objects.filter(user=user, status="Activo")
                          .order_by("-id").first())
                if active:
                    request.session["account_id"] = active.id
                from .trading_lock import unlock_after_totp_login
                unlock_after_totp_login(request, device=device)
                security_log("auth.charts_login_success", level="info", ip=ip,
                             username=user.username, user_id=user.pk)
                return redirect(nxt or "simulator:dashboard_v2")
            for k in (k_ip, k_id):
                cache.set(k, int(cache.get(k, 0)) + 1, LOCK_SECONDS)
            security_log("auth.charts_login_failed", level="warning", ip=ip,
                         username=ident[:64])
            error, status = GENERIC_ERROR, 400
    return render(request, "simulator/charts_login.html",
                  {"error": error, "username": ident, "next": nxt or ""}, status=status)
