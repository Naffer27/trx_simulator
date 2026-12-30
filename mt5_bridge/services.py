"""Casos de uso del CRM sobre MT5. Todo pasa por el adaptador (factory)."""
from __future__ import annotations

from decimal import Decimal
from typing import Iterable, Optional

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import factory
from .contracts import Mt5InvalidRequest, Mt5NotConfigured
from .passwords import validate_password
from .models import Mt5Account

User = get_user_model()


def _require_enabled() -> None:
    if not factory.enabled():
        raise Mt5NotConfigured("MT5 esta apagado (MT5_ENABLED=false)")


def open_account(*, user, group: str, leverage: int, is_demo: bool, password: str,
                 request_id: str) -> Mt5Account:
    """Abre una cuenta MT5 para `user` y la vincula en el CRM.

    `password` la elige el cliente: se valida, se entrega al servidor MT5 y
    NO se guarda ni se registra en ningun lado de Money Broker.

    Es idempotente por `request_id`: repetir la llamada devuelve la misma
    cuenta. Si la cuenta se crea en MT5 pero falla el guardado local, el
    reintento con el mismo `request_id` la recupera (el adaptador tambien es
    idempotente), asi no quedan cuentas huerfanas.
    """
    _require_enabled()
    if not request_id:
        raise Mt5InvalidRequest("request_id es obligatorio")

    existing = Mt5Account.objects.filter(request_id=request_id).first()
    if existing is not None:
        if existing.user_id != user.pk:
            raise Mt5InvalidRequest("request_id ya pertenece a otro cliente")
        return existing
    validate_password(password)

    name = (user.get_full_name() or user.get_username()).strip()
    snap = factory.get_adapter().create_account(
        name=name, email=(user.email or "").strip(), group=group,
        leverage=leverage, is_demo=is_demo, password=password, request_id=request_id,
    )
    try:
        with transaction.atomic():
            return Mt5Account.objects.create(
                user=user, login=snap.login, group=snap.group, leverage=snap.leverage,
                is_demo=snap.is_demo, request_id=request_id,
                last_balance=snap.balance, last_equity=snap.equity,
                last_synced_at=timezone.now(),
            )
    except IntegrityError:
        return Mt5Account.objects.get(request_id=request_id)


def enable_for_mb_account(*, user, mb_account_id: int, mb_balance, group: str, leverage: int,
                          is_demo: bool, password: str, request_id: str) -> Mt5Account:
    """Da acceso MT5 a una cuenta MB existente (una cuenta, dos puertas).

    La vista debe haber comprobado ANTES que la cuenta MB es del cliente.
    Es idempotente: si la cuenta MB ya tiene login MT5, devuelve ese mismo
    (no se crea otro). En demo, el saldo MT5 arranca igual al saldo MB.
    """
    _require_enabled()
    linked = Mt5Account.objects.filter(mb_account_id=mb_account_id).first()
    if linked is not None:
        if linked.user_id != user.pk:
            raise Mt5InvalidRequest("esa cuenta ya esta vinculada a otro cliente")
        return linked

    account = open_account(
        user=user, group=group, leverage=leverage, is_demo=is_demo,
        password=password, request_id=request_id,
    )
    if account.mb_account_id is not None and account.mb_account_id != mb_account_id:
        raise Mt5InvalidRequest("request_id ya se uso con otra cuenta")
    if account.mb_account_id is None:
        account.mb_account_id = mb_account_id
        account.save(update_fields=["mb_account_id", "updated_at"])
        if is_demo and Decimal(str(mb_balance or 0)) > 0:
            factory.get_adapter().balance_operation(
                login=account.login, amount=Decimal(str(mb_balance)),
                comment=f"Saldo inicial cuenta MB #{mb_account_id}",
                request_id=f"mbseed-{mb_account_id}",
            )
            sync_account(account)
    return account


def sync_account(account: Mt5Account) -> Mt5Account:
    """Copia saldo y equity actuales del servidor MT5 al CRM (solo lectura)."""
    _require_enabled()
    snap = factory.get_adapter().get_account(account.login)
    account.last_balance = snap.balance
    account.last_equity = snap.equity
    account.last_synced_at = timezone.now()
    account.save(update_fields=["last_balance", "last_equity", "last_synced_at", "updated_at"])
    return account


def sync_all(user: Optional[object] = None) -> int:
    """Sincroniza todas las cuentas activas (o las de un cliente). Devuelve cuantas."""
    qs: Iterable[Mt5Account] = Mt5Account.objects.filter(status=Mt5Account.STATUS_ACTIVE)
    if user is not None:
        qs = qs.filter(user=user)
    n = 0
    for acct in qs:
        sync_account(acct)
        n += 1
    return n


def reset_password(account: Mt5Account, new_password: str) -> None:
    """Pone una contrasena nueva elegida por el cliente.

    Quien llama (la vista) debe haber verificado ANTES el codigo Authy del
    cliente; este servicio no decide eso. La contrasena no se guarda.
    """
    _require_enabled()
    if account.status != Mt5Account.STATUS_ACTIVE:
        raise Mt5InvalidRequest("la cuenta no esta activa")
    validate_password(new_password)
    factory.get_adapter().set_password(login=account.login, new_password=new_password)
