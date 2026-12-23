"""MB Charts entry point for the master's private interactive test account."""
import json
from pathlib import Path
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods
from . import certification, services
from .master_orders import instruct, order_quantity
from .models import Pool
from .terminal_venue import ADAPTER, LEVERAGE, MARKETS, TerminalVenue, opposite


def allowed(user):
    services.local_only()
    return [p for p in Pool.objects.filter(master__user=user, retired_at__isnull=True).select_related("offer").order_by("name", "pk")
            if certification.adapter_path(p) == ADAPTER and (not hasattr(p, "offer") or p.offer.status == "open")]


@login_required
@require_GET
def charts(request):
    accounts = allowed(request.user)
    if not accounts:
        raise PermissionDenied
    selected = request.GET.get("cuenta", str(accounts[0].pk))
    pool = next((p for p in accounts if str(p.pk) == selected), None)
    if pool is None:
        raise PermissionDenied
    return render(request, "simulator/trade/desktop_v2.html", {
        "pamm_terminal": True, "accounts": accounts, "pool": pool,
        "endpoint": reverse("terminal_data", args=[pool.pk]), "account_id": pool.pk,
    })


def snapshot(pool):
    venue = TerminalVenue(pool.execution_account)
    fills, positions, balance, equity, used = venue.balances()
    def position(f):
        return dict(id=f.pk, sym=f.ticket.symbol, side=f.ticket.side, lots=float(f.ticket.quantity / MARKETS[f.ticket.symbol].contract),
                    book=f.ticket.book, entry=float(f.price), time=int(f.executed_at.timestamp()*1000), sl=None, tp=None, reference=str(f.ticket.key))
    instruments = ([s.replace("/", "") for s in pool.offer.terms["symbols"]]
                   if hasattr(pool, "offer") else list(MARKETS))
    markets = {symbol: MARKETS[symbol] for symbol in instruments}
    quotes = [dict(sym=s, name=m.name, bid=float(m.price("sell", venue.minute)), ask=float(m.price("buy", venue.minute)), badge=s[:3],
                   chg=float((m.price("sell", venue.minute) / m.price("sell", venue.minute-1440) - 1)*100),
                   tape=[float(x) for x in m.marks], spreadUnit=.01 if s == "XAUUSD" else .0001,
                   kind="metal" if s=="XAUUSD" else "forex", digits=-m.bid.as_tuple().exponent, contract=m.contract)
              for s, m in markets.items()]
    history = [dict(position(f.closes), exit=float(f.price), pnl=float(f.realized),
                    time=int(f.executed_at.timestamp()*1000)) for f in reversed(fills) if f.closes_id]
    return dict(pool=pool.pk, period=pool.next_period, minute=venue.minute, account=dict(id=pool.name, type="PAMM · Pruebas", connected=True, leverage=LEVERAGE,
                balance=float(balance), equity=float(equity), margin_used=float(used), free_margin=float(equity-used),
                margin_level=float(equity*100/used) if used else None),
                quotes=quotes, positions=[position(f) for f in positions], history=history)


@login_required
@require_http_methods(["GET","POST"])
@transaction.atomic
def data(request, pool_id):
    pool = next((p for p in allowed(request.user) if p.pk == pool_id), None)
    if pool is None:
        raise PermissionDenied
    if request.method == "GET":
        return JsonResponse(snapshot(pool))
    try:
        payload = json.loads(request.body)
        if not isinstance(payload, dict) or type(payload.get("period")) is not int:
            raise ValueError("Actualiza el terminal para confirmar el período.")
        period = payload["period"]
        venue = TerminalVenue(pool.execution_account)
        if payload.get("action") == "close":
            if type(payload.get("id")) is not int:
                raise ValueError("Selecciona una posición.")
            from .models import TerminalFill
            fills = TerminalFill.objects.filter(ticket__pool=pool) if hasattr(pool, "offer") else venue.fills(period)
            f = get_object_or_404(fills, pk=payload["id"], closes__isnull=True, rejected=False)
            key, symbol, side, units = f.exit_key, f.ticket.symbol, opposite(f.ticket.side), f.ticket.quantity
        elif payload.get("action") == "open":
            key = UUID(str(payload.get("key")))
            symbol, side = payload.get("sym"), payload.get("side")
            if (key.version != 4 or not isinstance(symbol, str) or symbol not in MARKETS
                    or payload.get("type") != "market" or payload.get("sl") is not None or payload.get("tp") is not None):
                raise ValueError("Este proveedor de pruebas admite órdenes de mercado en su catálogo.")
            units = order_quantity(payload.get("lots")) * MARKETS[symbol].contract
        else:
            raise ValueError("Acción desconocida.")
        ticket = instruct(pool, request.user, period, key, symbol, side, units, retry=pool.instructions.filter(key=key).exists())
        if ticket.status != "filled":
            reason = "Margen libre insuficiente." if ticket.status == "rejected" else "Orden pendiente de confirmación."
            return JsonResponse({"error": reason, "status": ticket.status}, status=409)
        fill = ticket.terminalfill
        return JsonResponse(dict(state=snapshot(pool), key=str(key), entry=float(fill.price), pnl=float(fill.realized)))
    except (ValueError, KeyError, UnicodeError) as exc:
        return JsonResponse({"error": str(exc) or "Orden inválida."}, status=400)


@login_required
@require_GET
def library(request):
    if not allowed(request.user):
        raise PermissionDenied
    asset = Path(__file__).resolve().parents[1] / "simulator/tests/fixtures/lightweight-charts.4.1.1.standalone.production.js"
    return FileResponse(asset.open("rb"), content_type="application/javascript")
