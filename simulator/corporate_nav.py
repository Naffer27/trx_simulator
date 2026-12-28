"""Navigation only. Never create or grant privileges from Admin."""
import logging

logger = logging.getLogger(__name__)


def corporate_modules(request):
    """Present only destinations the viewer is already allowed to open."""
    from django.core.exceptions import PermissionDenied
    from django.db import DatabaseError
    from django.urls import reverse
    from .partner_center import dashboard_grants

    if not getattr(request, "session", None) or "_popup" in request.GET:
        return ()
    if not request.user.is_authenticated or not request.user.is_staff:
        return ()
    try:
        owner, _ = dashboard_grants(request)
    except PermissionDenied:
        return ()
    except DatabaseError:
        logger.warning("Corporate navigation unavailable")
        return ()
    items = (
        ("owner_finance", "Dirección Financiera", "Resultados, ingresos y costes de REAL y DEMO.",
         "M3 3v18h18 M7 16v-4 M12 16V8 M17 16V4"),
        ("partner_dashboard", "Panel de Socios", "Resúmenes de los módulos que puedes consultar.",
         "M3 3h7v8H3z M14 3h7v5h-7z M3 15h7v6H3z M14 12h7v9h-7z"),
        ("partner_access", "Socios y Permisos", "Asigna roles y ajusta el acceso de cada persona.",
         "M14 21v-2a5 5 0 0 0-5-5H7a5 5 0 0 0-5 5v2 M12 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0 M16 11l2 2 4-5"),
        ("partner_history", "Historial de Accesos", "Revisa los registros de acceso y los cambios de permisos.",
         "M3 11a9 9 0 1 1 2 7 M3 5v6h6 M12 7v5l4 2"),
        ("partner_roles", "Configuración de Roles", "Crea y edita los permisos que comparten varios socios.",
         "M3 7h3 M12 7h9 M3 17h9 M18 17h3 M12 7a3 3 0 1 1-6 0 3 3 0 0 1 6 0 M18 17a3 3 0 1 1-6 0 3 3 0 0 1 6 0"),
    )
    return [{"name": label, "admin_url": reverse("simulator:" + code), "object_name": code,
             "view_only": True, "detail": detail, "icon": icon}
            for code, label, detail, icon in items if owner or code == "partner_dashboard"]
