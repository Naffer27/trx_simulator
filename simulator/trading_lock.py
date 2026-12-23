"""TRADING-LOCK NOV-2026 — candado aparte para el panel de trading (estilo Liquid).

Autorizado por el Owner (nov 2026). Al abrir el panel de trading (escritorio,
Panel 2 y móvil) se pide de nuevo el código de Authy, aunque el usuario ya haya
entrado al dashboard. Sin desbloqueo, el WebSocket de trading tampoco conecta.

APAGADO POR DEFECTO: solo se activa con TRADING_2FA_REQUIRED=true (en el .env o
en settings). Con el interruptor apagado, todo funciona exactamente igual que antes.

No toca motores, cálculos, modelos ni migraciones. Reutiliza el TOTPDevice del
usuario (solo lectura) y lleva sus PROPIOS contadores en caché — los campos
login_* del modelo son solo del login y aquí no se escriben. Un código ya usado
(en el login o aquí) no sirve otra vez, y 5 fallos bloquean 5 minutos.
"""
import os
import re
import sys
import time
from functools import wraps
from importlib import import_module

import pyotp
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

SESSION_KEY = "trading_unlocked_uid"
NEXT_KEY = "trading_unlock_next"
# CHARTS-EMAIL-CODE DIC-2026: marcas de tiempo del desbloqueo por correo.
AT_KEY = "trading_unlocked_at"
SEEN_KEY = "trading_last_seen"


def _in_test_run() -> bool:
    # Mismo criterio que settings._IN_TEST_RUN: los tests nunca leen el .env
    # local (si no, un .env con el candado encendido rompería las pruebas).
    return len(sys.argv) > 1 and sys.argv[1] == "test"


def _tfa_enabled() -> bool:
    value = getattr(settings, "TRADING_2FA_REQUIRED", None)
    if value is None:
        if _in_test_run():
            return False
        value = os.getenv("TRADING_2FA_REQUIRED", "false").strip().lower() == "true"
    return bool(value)


def email_mode() -> bool:
    """CHARTS-EMAIL-CODE DIC-2026 (Owner): código por correo en vez de Authy.
    Apagado por defecto (TRADING_EMAIL_CODE=true para encender)."""
    value = getattr(settings, "TRADING_EMAIL_CODE", None)
    if value is None:
        if _in_test_run():
            return False
        value = os.getenv("TRADING_EMAIL_CODE", "false").strip().lower() == "true"
    return bool(value)


def enabled() -> bool:
    return _tfa_enabled() or email_mode()


def _seconds(name: str, default: int) -> int:
    value = getattr(settings, name, None)
    if value is None and not _in_test_run():
        value = os.getenv(name)
    try:
        return max(60, int(value))
    except (TypeError, ValueError):
        return default


def idle_seconds() -> int:
    return _seconds("TRADING_IDLE_SECONDS", 7200)    # 2 h sin entrar al panel


def max_seconds() -> int:
    return _seconds("TRADING_MAX_SECONDS", 43200)    # tope de 12 h


def is_unlocked(request) -> bool:
    if str(request.session.get(SESSION_KEY, "")) != str(request.user.pk):
        return False
    if not email_mode():
        return True
    # Modo correo: vence por inactividad y por tope. Solo se revisa al abrir el
    # panel; un gráfico ya abierto (WebSocket) nunca se corta por esto.
    at, seen = request.session.get(AT_KEY), request.session.get(SEEN_KEY)
    if at is None or seen is None:
        return False
    now = time.time()
    return (now - seen) < idle_seconds() and (now - at) < max_seconds()


# Only a successful TOTP check can bind the trading session to a device.
# This is deliberately independent of staff, treasury and withdrawal 2FA.
_CHARTS_AUTHY = "charts_authy_device"


def _device_binding(device):
    from .login_2fa import fingerprint
    return [str(device.user_id), str(device.pk), fingerprint(device)]


def _unlock_totp(request, device):
    request.session.pop(_CHARTS_AUTHY, None)
    request.session[SESSION_KEY] = request.user.pk
    if device is not None and request.user.is_staff:
        from .charts_login import is_charts_host
        if is_charts_host(request) and device.confirmed and device.user_id == request.user.pk:
            request.session[_CHARTS_AUTHY] = _device_binding(device)
    request.session.modified = True


def pamm_chart_verified(request, device) -> bool:
    """Reuse the current Charts TOTP for these manager views only."""
    match = getattr(request, "resolver_match", None)
    if getattr(match, "view_name", None) not in {
        "simulator:pamm_home_charts", "simulator:pamm_offer_charts",
        "simulator:pamm_offer_chart_data",
    }:
        return False
    from .charts_login import is_charts_host
    return (
        is_charts_host(request) and _tfa_enabled() and not email_mode()
        and is_unlocked(request) and device.confirmed
        and device.user_id == request.user.pk
        and request.session.get(_CHARTS_AUTHY) == _device_binding(device)
    )


def unlock_after_totp_login(request, *, device=None) -> None:
    """CHARTS-LINK DIC-2026: en el link aparte de MB Charts el login ya pidio
    Authy, asi que no se pide un segundo codigo para el candado. Solo aplica
    en la direccion de CHARTS_BASE_URL y con el candado de Authy encendido;
    en el dominio principal todo sigue igual."""
    if not _tfa_enabled() or email_mode():
        return
    from urllib.parse import urlparse
    from .context_processors import _charts_base
    charts_host = urlparse(_charts_base()).netloc.lower()
    if charts_host and request.get_host().lower() == charts_host:
        _unlock_totp(request, device)


def _touch(request) -> None:
    now = time.time()
    if now - float(request.session.get(SEEN_KEY, 0)) > 60:
        request.session[SEEN_KEY] = now


def require_trading_unlock(view_fn):
    """Envuelve las vistas del panel. Con el interruptor apagado no hace nada."""
    @wraps(view_fn)
    def wrapper(request, *args, **kwargs):
        if not enabled() or not request.user.is_authenticated:
            return view_fn(request, *args, **kwargs)
        if is_unlocked(request):
            if email_mode():
                _touch(request)
            return view_fn(request, *args, **kwargs)
        request.session[NEXT_KEY] = request.get_full_path()
        return redirect("simulator:trading_unlock")
    wrapper._trading_lock = True
    return wrapper


def _safe_next(request) -> str:
    nxt = request.session.pop(NEXT_KEY, None) or "/dashboard/"
    if not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return "/dashboard/"
    return nxt


def _email_unlock(request):
    """CHARTS-EMAIL-CODE DIC-2026: pantalla de código por correo."""
    from . import email_unlock as eu

    user, error, status = request.user, None, 200
    if request.method == "POST":
        if request.POST.get("action") == "send":
            ok, error = eu.send_code(user)
            status = 400 if error else 200
        else:
            ok, error = eu.verify_code(user, request.POST.get("code", ""))
            if ok:
                now = time.time()
                request.session.pop(_CHARTS_AUTHY, None)
                request.session[SESSION_KEY] = user.pk
                request.session[AT_KEY] = now
                request.session[SEEN_KEY] = now
                request.session.modified = True
                return redirect(_safe_next(request))
            status = 429 if eu.is_locked(user) else 400
    ctx = {"email_mode": True, "pending": eu.has_pending(user),
           "masked": eu.mask_email(user.email), "error": error}
    return render(request, "simulator/trading_unlock.html", ctx, status=status)


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def trading_unlock_view(request):
    from .models import TOTPDevice
    from .two_factor import _decrypt_secret

    if not enabled() or is_unlocked(request):
        return redirect(_safe_next(request))
    if email_mode():
        return _email_unlock(request)

    device = TOTPDevice.objects.filter(user=request.user, confirmed=True).first()
    if not device:
        return render(request, "simulator/trading_unlock.html", {"need_setup": True})

    error, status = None, 200
    if request.method == "POST":
        uid = request.user.pk
        k_step, k_fail, k_lock = f"tradelock:{uid}:step", f"tradelock:{uid}:fail", f"tradelock:{uid}:lock"
        if cache.get(k_lock):
            error, status = "Demasiados intentos. Espera cinco minutos.", 429
        else:
            code = request.POST.get("code", "").strip()
            matched = None
            last = max(int(cache.get(k_step, -1)), int(device.login_last_step))
            try:
                totp = pyotp.TOTP(_decrypt_secret(device.secret))
                step = int(timezone.now().timestamp()) // totp.interval
                if re.fullmatch(r"[0-9]{6}", code):
                    for candidate in (step, step - 1, step + 1):
                        if candidate > last and constant_time_compare(totp.generate_otp(candidate), code):
                            matched = candidate
                            break
            except Exception:
                error = "No se pudo verificar el código. Contacta con soporte."
            if matched is not None:
                cache.set(k_step, matched, 3600)
                cache.delete(k_fail)
                _unlock_totp(request, device)
                return redirect(_safe_next(request))
            fails = int(cache.get(k_fail, 0)) + 1
            cache.set(k_fail, fails, 300)
            if fails >= 5:
                cache.set(k_lock, True, 300)
            error = error or "Código incorrecto o ya utilizado. Usa el próximo código de tu app."
            status = 400
    return render(request, "simulator/trading_unlock.html", {"error": error}, status=status)


def socket_trading_unlocked(scope) -> bool:
    """Usado por TradingConsumer.connect(). Lee la sesión fresca (como
    session_security.socket_session_valid) para no confiar en un scope viejo."""
    if not enabled():
        return True
    user = scope.get("user")
    key = getattr(scope.get("session"), "session_key", None)
    if not user or not getattr(user, "is_authenticated", False) or not key:
        return False
    data = import_module(settings.SESSION_ENGINE).SessionStore(session_key=key).load()
    return str(data.get(SESSION_KEY, "")) == str(user.pk)
