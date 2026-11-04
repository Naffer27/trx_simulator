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


def _in_test_run() -> bool:
    # Mismo criterio que settings._IN_TEST_RUN: los tests nunca leen el .env
    # local (si no, un .env con el candado encendido rompería las pruebas).
    return len(sys.argv) > 1 and sys.argv[1] == "test"


def enabled() -> bool:
    value = getattr(settings, "TRADING_2FA_REQUIRED", None)
    if value is None:
        if _in_test_run():
            return False
        value = os.getenv("TRADING_2FA_REQUIRED", "false").strip().lower() == "true"
    return bool(value)


def is_unlocked(request) -> bool:
    return str(request.session.get(SESSION_KEY, "")) == str(request.user.pk)


def require_trading_unlock(view_fn):
    """Envuelve las vistas del panel. Con el interruptor apagado no hace nada."""
    @wraps(view_fn)
    def wrapper(request, *args, **kwargs):
        if not enabled() or not request.user.is_authenticated or is_unlocked(request):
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


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def trading_unlock_view(request):
    from .models import TOTPDevice
    from .two_factor import _decrypt_secret

    if not enabled() or is_unlocked(request):
        return redirect(_safe_next(request))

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
                request.session[SESSION_KEY] = uid
                request.session.modified = True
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
