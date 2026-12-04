"""Contrato unico entre Money Broker y un servidor MT5.

Todo el codigo de Money Broker habla SOLO con `Mt5Adapter`. Hoy la
implementacion es `SimulatedMt5`; cuando exista un servidor MT5 real
(proveedor o licencia propia) se escribe otro adaptador con estos mismos
metodos y no se cambia nada mas.

Reglas de diseno:
- Dinero siempre en Decimal.
- Los rechazos de trading (sin margen, simbolo invalido) se devuelven como
  OrderResult(ok=False, retcode=...), igual que MT5. Los errores de uso
  (cuenta inexistente) lanzan excepcion.
- Las operaciones que mueven dinero o abren posiciones aceptan
  `request_id`: repetir el mismo id devuelve el resultado original y nunca
  duplica la operacion (reintentos seguros).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Optional, Protocol, Sequence, runtime_checkable

# Codigos de retorno con el mismo significado que MT5.
RET_OK = 10009
RET_INVALID = 10013
RET_NO_MONEY = 10019
RET_INVALID_VOLUME = 10014
RET_NO_POSITION = 10036


class Mt5Error(Exception):
    code = "mt5_error"


class Mt5NotConfigured(Mt5Error):
    code = "mt5_not_configured"


class Mt5Unavailable(Mt5Error):
    code = "mt5_unavailable"


class Mt5AccountNotFound(Mt5Error):
    code = "mt5_account_not_found"


class Mt5InvalidRequest(Mt5Error):
    code = "mt5_invalid_request"


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


@dataclass(frozen=True)
class Mt5Account:
    login: int
    name: str
    email: str
    group: str
    leverage: int
    currency: str
    is_demo: bool
    balance: Decimal
    equity: Decimal
    margin: Decimal
    free_margin: Decimal


@dataclass(frozen=True)
class Mt5Position:
    ticket: int
    login: int
    symbol: str
    side: Side
    volume: Decimal
    open_price: Decimal
    current_price: Decimal
    profit: Decimal
    sl: Optional[Decimal]
    tp: Optional[Decimal]
    opened_at: datetime


@dataclass(frozen=True)
class Mt5Deal:
    ticket: int
    login: int
    kind: str  # "buy" | "sell" | "balance"
    symbol: str
    volume: Decimal
    price: Decimal
    profit: Decimal
    amount: Decimal  # solo para kind == "balance"
    comment: str
    time: datetime
    position_ticket: Optional[int] = None


@dataclass(frozen=True)
class OrderResult:
    ok: bool
    retcode: int
    message: str
    position_ticket: Optional[int] = None
    deal_ticket: Optional[int] = None
    price: Optional[Decimal] = None


@runtime_checkable
class Mt5Adapter(Protocol):
    def create_account(
        self, *, name: str, email: str, group: str, leverage: int,
        is_demo: bool, password: str, request_id: Optional[str] = None,
    ) -> Mt5Account: ...

    def set_password(
        self, *, login: int, new_password: str,
    ) -> None: ...

    def get_account(self, login: int) -> Mt5Account: ...

    def list_positions(self, login: int) -> Sequence[Mt5Position]: ...

    def list_deals(
        self, login: int, since: Optional[datetime] = None,
    ) -> Sequence[Mt5Deal]: ...

    def place_order(
        self, *, login: int, symbol: str, side: Side, volume: Decimal,
        sl: Optional[Decimal] = None, tp: Optional[Decimal] = None,
        comment: str = "", request_id: Optional[str] = None,
    ) -> OrderResult: ...

    def close_position(
        self, *, login: int, ticket: int, volume: Optional[Decimal] = None,
        request_id: Optional[str] = None,
    ) -> OrderResult: ...

    def balance_operation(
        self, *, login: int, amount: Decimal, comment: str,
        request_id: Optional[str] = None,
    ) -> OrderResult: ...
