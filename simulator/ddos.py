"""Shared read-only traffic view. All values are bounded, aggregate and host-wide."""
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import time

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .permission_levels import is_ops_admin
from .two_factor import totp_session_verified

SUMMARY = Path("/run/money-ddos/summary.json")
AREAS = {"web":"Web", "auth":"Acceso", "api":"API", "ws":"WebSocket",
         "payments":"Pagos", "pamm":"PAMM", "static":"Estáticos"}
COUNTERS = frozenset(AREAS) | {"total", "money", "charts", "money_edge", "charts_edge",
                              "observe", "errors", "limited", "slow", "cancelled", "upgrades"}


def can_view(user):
    return bool(user.is_authenticated and user.is_active and user.is_staff and
                (user.has_perm('simulator.can_view_ops') or is_ops_admin(user)))


def permitted(request):
    return bool(request and totp_session_verified(request) and can_view(request.user))


def _time(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%H:%M:%S')


def _report(data, now):
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise ValueError
    stamp, start, last = data["updated"], data["started"], data["last"]
    if type(stamp) is not int or type(start) is not int or not 0 < start <= stamp <= now+5:
        raise ValueError
    if last is not None and (type(last) is not int or not start <= last <= stamp):
        raise ValueError
    if now - stamp > 25:
        return {"state":"stale","label":"Lectura vencida","time":_time(stamp)}
    minutes = data["minutes"]
    if not isinstance(minutes, dict) or len(minutes)>15:
        raise ValueError
    total, trend = Counter(), []
    for key, row in minutes.items():
        if not isinstance(row, dict) or not set(row) <= COUNTERS or str(int(key))!=key:
            raise ValueError
        if any(type(n) is not int or not 0 <= n < 10**10 for n in row.values()):
            raise ValueError
        item = Counter(row)
        if not 0 <= stamp//60 - int(key) < 15 or any(n > item["total"] for n in row.values()):
            raise ValueError
        if item['money']+item['charts'] != item['total'] or sum(item[k] for k in AREAS) != item['total']:
            raise ValueError
        if any(item[k+'_edge'] > item[k] for k in ('money','charts')):
            raise ValueError
        total.update(item)
    if total["total"] and not last:
        raise ValueError
    peak=max([r.get("total",0) for r in minutes.values()]+[1])
    for k in range(stamp//60-14, stamp//60+1):
        count = minutes.get(str(k),{}).get("total",0)
        trend.append(dict(label=_time(k*60)[:5], value=count, percent=round(100*count/peak),
                          valid=k>=start//60))
    issues=[]
    if total["errors"]>=5:
        issues.append("Hay al menos cinco errores de servidor. Revisar la salud de Money, Charts y PAMM.")
    if total["limited"]>=10:
        issues.append("Hay diez o más respuestas 429. Revisar el acceso y los reintentos legítimos.")
    if total["observe"]:
        issues.append("Se superó un umbral de observación. Contrastar el tráfico con las reconexiones y los pagos.")
    if total["slow"]>=10:
        issues.append("Hay diez o más solicitudes HTTP de dos segundos o más.")
    state='attention' if issues else 'watch' if total['total'] else 'empty'
    sites=[]
    for key,name in [('money','Money'), ('charts','Charts')]:
        incoming, edge = total[key], total[key+'_edge']
        sites.append(dict(name=name, total=incoming, edge=edge,
                          status='Sin muestra' if not incoming else 'Sin tráfico de Cloudflare' if not edge
                          else 'Origen mixto' if edge<incoming else 'Red de Cloudflare observada'))
    return dict(state=state,live=True,label={'attention':'Revisar señales','watch':'En observación',
                'empty':'Sin tráfico reciente'}[state],time=_time(stamp),last=_time(last) if last else None,
                counters={k:total[k] for k in COUNTERS},issues=issues,sites=sites,trend=trend,
                areas=[dict(name=v,value=total[k]) for k,v in AREAS.items()])


def snapshot():
    try:
        with SUMMARY.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw)>16384:
            raise ValueError
        return _report(json.loads(raw), int(time.time()))
    except FileNotFoundError:
        return {"state":"waiting","label":"Sin conexión al monitor"}
    except (OSError, TypeError, KeyError, ValueError, OverflowError, RecursionError):
        return {"state":"invalid","label":"Lectura no disponible"}


@never_cache
@require_GET
def center(request):
    if not permitted(request):
        raise PermissionDenied
    context = {**admin.site.each_context(request), 'title':'Centro de Protección DDoS',
               'dd':snapshot(), 'surface':'admin'}
    return render(request, 'admin/ddos_center.html', context)
