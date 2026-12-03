"""
simulator/context_processors.py
"""
import os

from django.conf import settings


def _charts_base() -> str:
    """CHARTS-LINK DIC-2026: dirección aparte de MB Charts (p. ej.
    https://charts.moneybrokersglobal.com). Vacío = apagado: los botones
    siguen abriendo el gráfico en el mismo sitio, como siempre."""
    value = getattr(settings, "CHARTS_BASE_URL", None)
    if value is None:
        value = os.getenv("CHARTS_BASE_URL", "")
    return (value or "").strip().rstrip("/")


def readiness_context(request):
    """Inject readiness dict for authenticated users on every request."""
    ctx = {"charts_base": _charts_base()}
    if not (hasattr(request, "user") and request.user.is_authenticated):
        return ctx
    from .readiness import get_user_readiness
    ctx["readiness"] = get_user_readiness(request.user)
    return ctx
