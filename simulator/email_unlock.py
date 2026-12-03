"""CHARTS-EMAIL-CODE DIC-2026 — código de acceso por correo para MB Charts.

Autorizado por el Owner (dic 2026). Alternativa al Authy del candado de trading
(trading_lock.py): el trader recibe un código de 6 dígitos en su correo.

Sin base de datos ni migraciones: todo vive en la caché (Redis) y caduca solo.
El código se guarda como hash (nunca en claro), sirve una sola vez, vence a los
10 minutos y 5 fallos bloquean 5 minutos. Los envíos tienen enfriamiento y tope.
No toca motores, saldos ni modelos.
"""
import hashlib
import hmac
import logging
import re
import secrets

from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail
from django.utils.crypto import constant_time_compare

log = logging.getLogger(__name__)

CODE_TTL = 600          # 10 min de vigencia
LOCK_TTL = 300          # 5 min de bloqueo tras 5 fallos
MAX_FAILS = 5
SEND_COOLDOWN = 30      # s entre envíos
SEND_WINDOW = 600       # ventana del tope de envíos
SEND_MAX = 3            # envíos por ventana

GENERIC_SEND_ERROR = "No se pudo enviar el código. Inténtalo de nuevo en unos minutos."


def _k(uid, name):
    return f"chartmail:{uid}:{name}"


def _digest(uid, code):
    key = f"{settings.SECRET_KEY}:chartmail:{uid}".encode()
    return hmac.new(key, str(code).encode(), hashlib.sha256).hexdigest()


def mask_email(email: str) -> str:
    local, _, domain = (email or "").partition("@")
    if not domain:
        return ""
    head = local[:1]
    tail = local[-1:] if len(local) > 2 else ""
    return f"{head}***{tail}@{domain}"


def has_pending(user) -> bool:
    return bool(cache.get(_k(user.pk, "hash")))


def is_locked(user) -> bool:
    return bool(cache.get(_k(user.pk, "lock")))


def send_code(user):
    """Genera y envía un código. Devuelve (ok, mensaje_de_error_o_None)."""
    uid = user.pk
    email = (getattr(user, "email", "") or "").strip()
    if not email:
        return False, "Tu cuenta no tiene un correo registrado. Contacta con soporte."
    if is_locked(user):
        return False, "Demasiados intentos. Espera cinco minutos."
    if cache.get(_k(uid, "cooldown")):
        return False, "Espera unos segundos antes de pedir otro código."
    sent = int(cache.get(_k(uid, "sent"), 0))
    if sent >= SEND_MAX:
        return False, "Pediste demasiados códigos. Espera unos minutos."

    code = f"{secrets.randbelow(1_000_000):06d}"
    try:
        send_mail(
            subject="Tu código de MB Charts / Your MB Charts code",
            message=(
                f"Tu código de acceso a MB Charts es: {code}\n"
                f"Vence en 10 minutos. Si no fuiste tú, cambia tu contraseña.\n\n"
                f"Your MB Charts access code is: {code}\n"
                f"It expires in 10 minutes. If this wasn't you, change your password."
            ),
            from_email=None,
            recipient_list=[email],
            fail_silently=False,
        )
    except Exception:
        log.exception("[chart-email-code] fallo enviando código uid=%s", uid)
        return False, GENERIC_SEND_ERROR

    cache.set(_k(uid, "hash"), _digest(uid, code), CODE_TTL)
    cache.delete(_k(uid, "fail"))
    cache.set(_k(uid, "cooldown"), True, SEND_COOLDOWN)
    cache.set(_k(uid, "sent"), sent + 1, SEND_WINDOW)
    return True, None


def verify_code(user, code):
    """Devuelve (ok, mensaje_de_error_o_None). Un código sirve una sola vez."""
    uid = user.pk
    if is_locked(user):
        return False, "Demasiados intentos. Espera cinco minutos."
    stored = cache.get(_k(uid, "hash"))
    code = (code or "").strip()
    if stored and re.fullmatch(r"[0-9]{6}", code) and constant_time_compare(stored, _digest(uid, code)):
        cache.delete(_k(uid, "hash"))
        cache.delete(_k(uid, "fail"))
        return True, None
    fails = int(cache.get(_k(uid, "fail"), 0)) + 1
    cache.set(_k(uid, "fail"), fails, LOCK_TTL)
    if fails >= MAX_FAILS:
        cache.set(_k(uid, "lock"), True, LOCK_TTL)
        cache.delete(_k(uid, "hash"))
        return False, "Demasiados intentos. Espera cinco minutos."
    return False, "Código incorrecto o vencido. Revisa tu correo o pide uno nuevo."
