import json
import logging
from pathlib import Path

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .permission_levels import is_owner_root
from .two_factor import staff_require_2fa

logger = logging.getLogger(__name__)


@never_cache
@login_required
@require_GET
def owner_trials(request):
    if not (request.user.is_active and request.user.is_staff and is_owner_root(request.user)):
        raise PermissionDenied
    return _report(request)


@staff_require_2fa
def _report(request):
    directory = Path(getattr(settings, "PAMM_OWNER_REPORT_DIR", "/var/lib/money-pamm-informes"))
    trials = []
    for filename, title in (("vps", "Historial del VPS de pruebas"), ("oro", "Oro abierto y cuatro inversores"),
                            ("comisiones", "Reparto entre inversores, master y broker"), ("local", "Configuración del portal local")):
        data = None
        try:
            parsed = json.loads((directory / (filename + ".json")).read_text(encoding="utf-8"))
            if parsed.get("version") == 1 and isinstance(parsed.get("equity"), (str, int, float)):
                data = parsed
        except FileNotFoundError:
            pass
        except (ValueError, OSError, AttributeError):
            logger.warning("Informe de ensayo PAMM no disponible: %s", filename)
        trials.append({"key": filename, "title": title, "data": data})
    return render(request, "simulator/pamm_demo/adelanto/ensayos_titular.html",
                  {"page":"ensayos", "key":"atlas", "active_section":"ops_panel", "trials":trials})
