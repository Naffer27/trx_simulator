"""CHARTS-LINK DIC-2026 — destino interno seguro para "volver a donde iba".

Solo acepta rutas del propio sitio (nunca un enlace externo). Lo usa el login
para llevar al trader al gráfico cuando entra desde el link de MB Charts.
"""
from django.utils.http import url_has_allowed_host_and_scheme


def safe_next(request, value):
    value = (value or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value or "\n" in value or "\r" in value:
        return None
    if not url_has_allowed_host_and_scheme(
        value, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return None
    return value
