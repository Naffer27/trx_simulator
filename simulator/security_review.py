"""Point 45. Read-only summary of an isolated rehearsal, never a live scanner."""
import csv
import hashlib
import json
from pathlib import Path

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import staff_access
from .permission_levels import is_owner_root
from .two_factor import totp_session_verified

TITLE = "Centro de Auditoría de Seguridad"
EVIDENCE = Path(__file__).with_name("security_evidence.json")
# Pin the exact historical report to this release. Reject missing or altered evidence.
DIGEST = "b7f648edf460c5d0f2915e63998da1cd87a05ca04849d04e8f8ce3e59f67f6de"


def can_view(user):
    return user.is_authenticated and user.is_staff and user.is_active and is_owner_root(user)


def _report(request):
    if not (can_view(request.user) and totp_session_verified(request) and
            (not staff_access.enforced() or staff_access.fresh_session(request.user, request.session))):
        raise PermissionDenied
    try:
        with EVIDENCE.open("rb") as stream:
            payload = stream.read(65537)
    except OSError:
        return None
    if len(payload) > 65536 or hashlib.sha256(payload).hexdigest() != DIGEST:
        return None
    return json.loads(payload)


@never_cache
@require_GET
def center(request):
    report = _report(request)
    return render(request, "admin/security_review.html", {
        **admin.site.each_context(request), "title": TITLE, "report": report,
    })


@never_cache
@require_GET
def export(request):
    report = _report(request)
    if not report:
        return HttpResponse("Evidencia no disponible", status=503, content_type="text/plain")
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="Money-45-evidencia.csv"'
    response.write("\ufeff")
    rows = csv.writer(response)
    rows.writerow(["ID", "Bloque", "Control", "Responsable sugerido", "Resultado interno",
                   "Cierre independiente", "Fecha del ensayo", "Base de comparación"])
    for row in report["rows"]:
        rows.writerow([*row, "Prueba superada en copia", "Pendiente", report["date"], report["base"]])
    return response
