"""Pantalla "Mis cuentas MT5" del trader. Invisible (404) si MT5 esta apagado."""
from __future__ import annotations

import uuid
from decimal import Decimal

from django.apps import apps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.views.decorators.http import require_POST

from . import factory, services
from .contracts import Mt5Error
from .models import Mt5Account

RESET_MAX_FAILS = 5
RESET_LOCK_SECONDS = 300
CODE_REPLAY_SECONDS = 90


def _cfg(name, default):
    return getattr(settings, name, default)


def _verify_totp(user, code: str) -> bool:
    from simulator.two_factor import verify_totp  # import perezoso
    return verify_totp(user, code)


def _guard(view):
    """Login obligatorio y 404 si MT5 esta apagado."""
    @login_required
    def wrapper(request, *args, **kwargs):
        if not factory.enabled():
            raise Http404()
        return view(request, *args, **kwargs)
    wrapper.__name__ = view.__name__
    return wrapper


def _dashboard_url() -> str:
    try:
        return reverse("simulator:dashboard_v2")
    except NoReverseMatch:
        return "/"


def _wallet_balance(user):
    try:
        wallet = apps.get_model("simulator", "Wallet").objects.filter(user=user).first()
    except LookupError:
        return None
    return wallet.available_balance if wallet else None


def _mb_accounts(user):
    try:
        model = apps.get_model("simulator", "TradingAccount")
    except LookupError:
        return []
    return list(model.objects.filter(user=user).order_by("-id")[:6])


def _leverages():
    return list(_cfg("MT5_LEVERAGES", [50, 100, 200]))


@_guard
def accounts_view(request):
    accounts = list(request.user.mt5_accounts.all())
    ctx = {
        "accounts": accounts,
        "mb_accounts": _mb_accounts(request.user),
        "wallet_balance": _wallet_balance(request.user),
        "leverages": _leverages(),
        "allow_real": bool(_cfg("MT5_ALLOW_REAL", False)),
        "max_accounts": int(_cfg("MT5_MAX_ACCOUNTS", 5)),
        "can_open": len(accounts) < int(_cfg("MT5_MAX_ACCOUNTS", 5)),
        "server_name": _cfg("MT5_SERVER_NAME", "MoneyBroker-Demo"),
        "request_id": uuid.uuid4().hex,
        "dashboard_url": _dashboard_url(),
        "has_email": bool((request.user.email or "").strip()),
    }
    return render(request, "mt5_bridge/accounts.html", ctx)


@_guard
@require_POST
def open_view(request):
    rid = (request.POST.get("request_id") or "").strip()[:64]
    if Mt5Account.objects.filter(request_id=rid, user=request.user).exists():
        return redirect("mt5:accounts")  # doble clic: ya existe, no se repite

    if not (request.user.email or "").strip():
        messages.error(request, "Agrega un correo a tu perfil antes de abrir una cuenta MT5.")
        return redirect("mt5:accounts")
    if request.user.mt5_accounts.count() >= int(_cfg("MT5_MAX_ACCOUNTS", 5)):
        messages.error(request, "Llegaste al máximo de cuentas MT5.")
        return redirect("mt5:accounts")

    is_demo = request.POST.get("kind", "demo") != "real"
    if not is_demo and not _cfg("MT5_ALLOW_REAL", False):
        messages.error(request, "Las cuentas reales de MT5 todavía no están disponibles.")
        return redirect("mt5:accounts")
    try:
        leverage = int(request.POST.get("leverage", ""))
    except ValueError:
        leverage = 0
    if leverage not in _leverages():
        messages.error(request, "Elige un apalancamiento de la lista.")
        return redirect("mt5:accounts")

    password = request.POST.get("password", "")
    if password != request.POST.get("password2", ""):
        messages.error(request, "Las contraseñas no coinciden.")
        return redirect("mt5:accounts")

    group = _cfg("MT5_GROUP_DEMO", "demo\\mb") if is_demo else _cfg("MT5_GROUP_REAL", "real\\mb")
    try:
        account = services.open_account(
            user=request.user, group=group, leverage=leverage,
            is_demo=is_demo, password=password, request_id=rid,
        )
    except Mt5Error as exc:
        messages.error(request, str(exc))
        return redirect("mt5:accounts")
    messages.success(request, f"Cuenta MT5 {account.login} creada. Entra con la contraseña que elegiste.")
    return redirect("mt5:accounts")


@_guard
@require_POST
def sync_view(request):
    done = 0
    for acct in request.user.mt5_accounts.filter(status=Mt5Account.STATUS_ACTIVE):
        try:
            services.sync_account(acct)
            done += 1
        except Mt5Error:
            continue  # una cuenta con problema no frena a las demas
    messages.success(request, "Saldos actualizados." if done else "No hay cuentas para actualizar.")
    return redirect("mt5:accounts")


@_guard
@require_POST
def reset_password_view(request, pk):
    account = get_object_or_404(Mt5Account, pk=pk, user=request.user)
    lock_key = f"mt5reset:fails:{request.user.pk}"
    if cache.get(lock_key, 0) >= RESET_MAX_FAILS:
        messages.error(request, "Demasiados intentos. Espera cinco minutos.")
        return redirect("mt5:accounts")

    code = (request.POST.get("code") or "").strip()
    replay_key = f"mt5reset:code:{request.user.pk}:{code}"
    ok = bool(code) and cache.get(replay_key) is None and _verify_totp(request.user, code)
    if not ok:
        try:
            cache.add(lock_key, 0, RESET_LOCK_SECONDS)
            cache.incr(lock_key)
        except Exception:
            pass
        messages.error(request, "Código Authy incorrecto.")
        return redirect("mt5:accounts")
    cache.set(replay_key, 1, CODE_REPLAY_SECONDS)  # un codigo no se usa dos veces

    new_password = request.POST.get("password", "")
    if new_password != request.POST.get("password2", ""):
        messages.error(request, "Las contraseñas no coinciden.")
        return redirect("mt5:accounts")
    try:
        services.reset_password(account, new_password)
    except Mt5Error as exc:
        messages.error(request, str(exc))
        return redirect("mt5:accounts")
    cache.delete(lock_key)
    messages.success(request, f"Contraseña de la cuenta {account.login} actualizada.")
    return redirect("mt5:accounts")
