"""MT5 simulado en memoria: sirve para desarrollar y probar todo el lado de
Money Broker sin servidor MT5 real. No guarda nada en disco ni en la base.

Limitacion conocida (version 1): la ganancia se calcula como
(diferencia de precio) x volumen x tamano de contrato, es decir, asume
simbolos cotizados en USD. Suficiente para flujo, sincronizacion y
conciliacion; el adaptador real usa los calculos del servidor.
"""
from __future__ import annotations

import hashlib
import threading
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .contracts import (
    RET_INVALID, RET_INVALID_VOLUME, RET_NO_MONEY, RET_NO_POSITION, RET_OK,
    Mt5Account, Mt5AccountNotFound, Mt5Deal, Mt5InvalidRequest, Mt5Position,
    OrderResult, Side,
)

D = Decimal
CONTRACT_SIZE = {
    "EURUSD": D("100000"), "GBPUSD": D("100000"), "AUDUSD": D("100000"),
    "XAUUSD": D("100"), "BTCUSD": D("1"), "ETHUSD": D("1"),
}
DEFAULT_QUOTES: Dict[str, Tuple[Decimal, Decimal]] = {
    "EURUSD": (D("1.08500"), D("1.08510")),
    "GBPUSD": (D("1.27000"), D("1.27012")),
    "AUDUSD": (D("0.66000"), D("0.66010")),
    "XAUUSD": (D("2650.00"), D("2650.40")),
    "BTCUSD": (D("65000.00"), D("65010.00")),
    "ETHUSD": (D("3400.00"), D("3401.00")),
}
QuoteFn = Callable[[str], Optional[Tuple[Decimal, Decimal]]]


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _Acct:
    def __init__(self, login, name, email, group, leverage, is_demo):
        self.login, self.name, self.email = login, name, email
        self.group, self.leverage, self.is_demo = group, leverage, is_demo
        self.balance = D("0")
        self.pw_hash = ""


class SimulatedMt5:
    """Implementa `Mt5Adapter` en memoria. Hilo-seguro."""

    def __init__(self, quote_fn: Optional[QuoteFn] = None, first_login: int = 10_000_001):
        self._lock = threading.RLock()
        self._quote_fn = quote_fn
        self._next_login = first_login
        self._next_ticket = 1
        self._accounts: Dict[int, _Acct] = {}
        self._positions: Dict[int, dict] = {}
        self._deals: List[Mt5Deal] = []
        self._requests: Dict[str, object] = {}
        self._quotes = dict(DEFAULT_QUOTES)

    # -- precios -------------------------------------------------------
    def set_quote(self, symbol: str, bid: Decimal, ask: Decimal) -> None:
        with self._lock:
            self._quotes[symbol] = (D(bid), D(ask))

    def _quote(self, symbol: str) -> Optional[Tuple[Decimal, Decimal]]:
        if self._quote_fn is not None:
            q = self._quote_fn(symbol)
            if q:
                return q
        return self._quotes.get(symbol)

    # -- utilidades internas -------------------------------------------
    def _ticket(self) -> int:
        t = self._next_ticket
        self._next_ticket += 1
        return t

    def _acct(self, login: int) -> _Acct:
        a = self._accounts.get(login)
        if a is None:
            raise Mt5AccountNotFound(f"cuenta {login} no existe")
        return a

    def _remembered(self, request_id: Optional[str]):
        return self._requests.get(request_id) if request_id else None

    def _remember(self, request_id: Optional[str], result):
        if request_id:
            self._requests[request_id] = result
        return result

    def _price_now(self, symbol: str, side: Side) -> Decimal:
        bid, ask = self._quote(symbol)
        # una posicion BUY se valora al bid (precio de cierre), SELL al ask
        return bid if side == Side.BUY else ask

    def _float_profit(self, pos: dict) -> Decimal:
        cur = self._price_now(pos["symbol"], pos["side"])
        diff = (cur - pos["open_price"]) if pos["side"] == Side.BUY else (pos["open_price"] - cur)
        return diff * pos["volume"] * CONTRACT_SIZE[pos["symbol"]]

    def _margin_of(self, pos: dict, leverage: int) -> Decimal:
        return pos["open_price"] * pos["volume"] * CONTRACT_SIZE[pos["symbol"]] / D(leverage)

    def _snapshot(self, a: _Acct) -> Mt5Account:
        mine = [p for p in self._positions.values() if p["login"] == a.login]
        floating = sum((self._float_profit(p) for p in mine), D("0"))
        margin = sum((self._margin_of(p, a.leverage) for p in mine), D("0"))
        equity = a.balance + floating
        return Mt5Account(
            login=a.login, name=a.name, email=a.email, group=a.group,
            leverage=a.leverage, currency="USD", is_demo=a.is_demo,
            balance=a.balance, equity=equity, margin=margin,
            free_margin=equity - margin,
        )

    def _view(self, p: dict) -> Mt5Position:
        return Mt5Position(
            ticket=p["ticket"], login=p["login"], symbol=p["symbol"], side=p["side"],
            volume=p["volume"], open_price=p["open_price"],
            current_price=self._price_now(p["symbol"], p["side"]),
            profit=self._float_profit(p), sl=p["sl"], tp=p["tp"], opened_at=p["opened_at"],
        )

    def _deal(self, **kw) -> Mt5Deal:
        d = Mt5Deal(ticket=self._ticket(), time=_now(), **kw)
        self._deals.append(d)
        return d

    # -- API del adaptador ---------------------------------------------
    @staticmethod
    def _hash(login: int, password: str) -> str:
        return hashlib.sha256(f"{login}:{password}".encode()).hexdigest()

    def verify_password(self, login: int, password: str) -> bool:
        """Solo para tests del simulador: el MT5 real no expone esto."""
        with self._lock:
            return self._acct(login).pw_hash == self._hash(login, password)

    def set_password(self, *, login, new_password) -> None:
        with self._lock:
            if not new_password:
                raise Mt5InvalidRequest("contrasena vacia")
            self._acct(login).pw_hash = self._hash(login, new_password)

    def create_account(self, *, name, email, group, leverage, is_demo, password, request_id=None):
        with self._lock:
            prev = self._remembered(request_id)
            if prev is not None:
                return prev
            if leverage <= 0 or not name or not email or not password:
                raise Mt5InvalidRequest("nombre, correo, apalancamiento y contrasena son obligatorios")
            a = _Acct(self._next_login, name, email, group, int(leverage), bool(is_demo))
            a.pw_hash = self._hash(a.login, password)
            self._next_login += 1
            self._accounts[a.login] = a
            return self._remember(request_id, self._snapshot(a))

    def get_account(self, login):
        with self._lock:
            return self._snapshot(self._acct(login))

    def list_positions(self, login) -> Sequence[Mt5Position]:
        with self._lock:
            self._acct(login)
            return [self._view(p) for p in self._positions.values() if p["login"] == login]

    def list_deals(self, login, since=None) -> Sequence[Mt5Deal]:
        with self._lock:
            self._acct(login)
            return [d for d in self._deals
                    if d.login == login and (since is None or d.time >= since)]

    def place_order(self, *, login, symbol, side, volume, sl=None, tp=None,
                    comment="", request_id=None) -> OrderResult:
        with self._lock:
            prev = self._remembered(request_id)
            if prev is not None:
                return prev
            a = self._acct(login)
            volume = D(volume)
            if volume <= 0:
                return self._remember(request_id, OrderResult(False, RET_INVALID_VOLUME, "volumen invalido"))
            if symbol not in CONTRACT_SIZE or self._quote(symbol) is None:
                return self._remember(request_id, OrderResult(False, RET_INVALID, "simbolo no disponible"))
            bid, ask = self._quote(symbol)
            price = ask if side == Side.BUY else bid
            needed = price * volume * CONTRACT_SIZE[symbol] / D(a.leverage)
            if self._snapshot(a).free_margin < needed:
                return self._remember(request_id, OrderResult(False, RET_NO_MONEY, "margen insuficiente"))
            pos = {
                "ticket": self._ticket(), "login": login, "symbol": symbol, "side": side,
                "volume": volume, "open_price": price,
                "sl": D(sl) if sl is not None else None,
                "tp": D(tp) if tp is not None else None, "opened_at": _now(),
            }
            self._positions[pos["ticket"]] = pos
            deal = self._deal(login=login, kind=side.value, symbol=symbol, volume=volume,
                              price=price, profit=D("0"), amount=D("0"), comment=comment,
                              position_ticket=pos["ticket"])
            return self._remember(request_id, OrderResult(
                True, RET_OK, "ejecutada", pos["ticket"], deal.ticket, price))

    def close_position(self, *, login, ticket, volume=None, request_id=None) -> OrderResult:
        with self._lock:
            prev = self._remembered(request_id)
            if prev is not None:
                return prev
            a = self._acct(login)
            pos = self._positions.get(ticket)
            if pos is None or pos["login"] != login:
                return self._remember(request_id, OrderResult(False, RET_NO_POSITION, "posicion no existe"))
            vol = pos["volume"] if volume is None else D(volume)
            if vol <= 0 or vol > pos["volume"]:
                return self._remember(request_id, OrderResult(False, RET_INVALID_VOLUME, "volumen invalido"))
            close_price = self._price_now(pos["symbol"], pos["side"])
            diff = (close_price - pos["open_price"]) if pos["side"] == Side.BUY else (pos["open_price"] - close_price)
            profit = diff * vol * CONTRACT_SIZE[pos["symbol"]]
            a.balance += profit
            closing_side = Side.SELL if pos["side"] == Side.BUY else Side.BUY
            deal = self._deal(login=login, kind=closing_side.value, symbol=pos["symbol"],
                              volume=vol, price=close_price, profit=profit, amount=D("0"),
                              comment="cierre", position_ticket=ticket)
            if vol == pos["volume"]:
                del self._positions[ticket]
            else:
                pos["volume"] -= vol
            return self._remember(request_id, OrderResult(True, RET_OK, "cerrada", ticket, deal.ticket, close_price))

    def balance_operation(self, *, login, amount, comment, request_id=None) -> OrderResult:
        with self._lock:
            prev = self._remembered(request_id)
            if prev is not None:
                return prev
            a = self._acct(login)
            amount = D(amount)
            if amount == 0:
                return self._remember(request_id, OrderResult(False, RET_INVALID, "monto cero"))
            if amount < 0 and self._snapshot(a).free_margin < -amount:
                return self._remember(request_id, OrderResult(False, RET_NO_MONEY, "fondos libres insuficientes"))
            a.balance += amount
            deal = self._deal(login=login, kind="balance", symbol="", volume=D("0"),
                              price=D("0"), profit=D("0"), amount=amount, comment=comment)
            return self._remember(request_id, OrderResult(True, RET_OK, "balance actualizado", None, deal.ticket))
