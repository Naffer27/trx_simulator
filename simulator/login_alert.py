"""LOGIN-ALERT DIC-2026: correo "entraste a tu cuenta / a tu grafico".

Un solo receptor de la senal user_logged_in cubre el dashboard (con o sin
Authy) y el login propio de MB Charts, sin tocar ninguna de esas vistas.
Apagado por defecto: LOGIN_ALERT_EMAIL=true en el .env para encenderlo.
Tope de 1 correo por usuario y por superficie cada LOGIN_ALERT_COOLDOWN seg
(el buzon de soporte es uno solo y no debe saturarse).
"""
import logging
import os

from django.conf import settings
from django.contrib.auth.signals import user_logged_in
from django.core.cache import cache
from django.dispatch import receiver
from django.utils import timezone

logger = logging.getLogger(__name__)


def enabled() -> bool:
    value = getattr(settings, "LOGIN_ALERT_EMAIL", None)
    if value is None:
        if len(__import__("sys").argv) > 1 and __import__("sys").argv[1] == "test":
            return False
        value = os.getenv("LOGIN_ALERT_EMAIL", "false").strip().lower() == "true"
    return bool(value)


def _cooldown() -> int:
    try:
        return int(getattr(settings, "LOGIN_ALERT_COOLDOWN", None)
                   or os.getenv("LOGIN_ALERT_COOLDOWN", "600"))
    except (TypeError, ValueError):
        return 600


def _browser(request) -> str:
    ua = (request.META.get("HTTP_USER_AGENT") or "").strip()
    if not ua:
        return "desconocido"
    for key in ("Edg", "OPR", "Chrome", "Firefox", "Safari"):
        if key in ua:
            break
    else:
        key = ua[:30]
    system = next((s for s in ("iPhone", "iPad", "Android", "Windows", "Mac OS X",
                               "Linux") if s in ua), "")
    return f"{key.replace('Edg', 'Edge').replace('OPR', 'Opera')} · {system}".strip(" ·")


@receiver(user_logged_in)
def notify_login(sender, request, user, **kwargs):
    try:
        if request is None or not enabled() or not getattr(user, "email", ""):
            return
        if request.path.startswith("/register"):
            return
        from .charts_login import is_charts_host
        from .observability import get_client_ip
        surface = "charts" if is_charts_host(request) else "dashboard"
        key = f"loginalert:{user.pk}:{surface}"
        if not cache.add(key, 1, _cooldown()):
            return
        where = ("a tu gráfico (MB Charts)" if surface == "charts"
                 else "a tu panel de Money Broker")
        when = timezone.now().strftime("%Y-%m-%d %H:%M UTC")
        body = (
            f"Hola {user.get_username()},\n\n"
            f"Acabas de entrar {where}.\n\n"
            f"  Fecha:       {when}\n"
            f"  Dirección:   {get_client_ip(request)}\n"
            f"  Dispositivo: {_browser(request)}\n\n"
            "Si fuiste tú, no tienes que hacer nada.\n"
            "Si NO fuiste tú, cambia tu contraseña ahora y escríbenos a soporte."
        )
        from .tasks import send_email_async
        subject = ("Entraste a tu gráfico" if surface == "charts"
                   else "Nuevo inicio de sesión en tu cuenta")
        try:
            send_email_async.delay(subject=subject, message=body,
                                   recipient_list=[user.email])
        except Exception:
            send_email_async.apply(kwargs=dict(subject=subject, message=body,
                                               recipient_list=[user.email]))
    except Exception:
        logger.exception("[login_alert] no se pudo enviar el aviso")
