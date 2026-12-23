"""Read-only market data for offer-backed PAMM accounts in the isolated trial."""
import json
import math
import socket
import time
from contextvars import ContextVar
from decimal import Decimal
from functools import wraps
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlencode

from django.conf import settings

_request_rows = ContextVar("pamm_request_quotes", default=None)


class MarketUnavailable(ValueError):
    pass


class Reader(HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(settings.PAMM_MASSIVE_READER_SOCKET)


def enabled(pool):
    return bool(getattr(settings, "PAMM_MASSIVE_READER_SOCKET", "")) and hasattr(pool, "offer")


def read(path):
    conn = Reader("localhost", timeout=5)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status == 400:
            raise ValueError("Instrumento o intervalo no disponible.")
        if response.status != 200:
            raise MarketUnavailable("Massive no tiene datos para esta consulta.")
        return json.load(response)
    except (OSError, HTTPException, json.JSONDecodeError) as exc:
        raise MarketUnavailable("No se pudo consultar el mercado de Massive.") from exc
    finally:
        conn.close()


def same_snapshot(view):
    @wraps(view)
    def scoped(*args, **kwargs):
        token = _request_rows.set({})
        try:
            return view(*args, **kwargs)
        finally:
            _request_rows.reset(token)
    return scoped


def rows():
    scope = _request_rows.get()
    if scope is None:
        return read("/quotes")
    if "quotes" not in scope:
        try:
            scope["quotes"] = read("/quotes")
        except MarketUnavailable:
            scope["quotes"] = None
    if scope["quotes"] is None:
        raise MarketUnavailable("Lector de cotizaciones no disponible.")
    return scope["quotes"]


def catalog(pool):
    permitted = {s.replace("/", "") for s in pool.offer.terms["symbols"]}
    try:
        instruments = rows()
    except MarketUnavailable:
        from .terminal_venue import MARKETS
        instruments = [dict(sym=s, name=m.name, bid=None, ask=None, stamp=None, source=None,
                            contract=m.contract, badge=s[:3], chg=None, digits=-m.bid.as_tuple().exponent,
                            spreadUnit=.01 if s == "XAUUSD" else .0001)
                       for s, m in MARKETS.items() if s in permitted]
    now = time.time()
    instruments = [q if valid(q, now) else dict(q, bid=None, ask=None, source=None) for q in instruments]
    return sorted((dict(q, tradable=q["sym"] in permitted) for q in instruments),
                  key=lambda q: not q["tradable"])


def valid(row, now):
    if not row or row.get("source") != "massive":
        return False
    stamp, bid, ask = (row.get(k) for k in ("stamp", "bid", "ask"))
    return (all(isinstance(x, (int, float)) and math.isfinite(x) for x in (stamp, bid, ask))
            and 0 <= now - stamp <= 15 and 0 < bid <= ask)


def sides(symbol, minute, *, as_of=None):
    if as_of is None:
        row = next((q for q in rows() if q["sym"] == symbol), None)
        now = time.time()
    else:
        row = read("/mark?" + urlencode({"s":symbol,"at":as_of}))
        now = as_of
    if not valid(row, now) or abs(now-minute*60) >= 75:
        raise MarketUnavailable("Falta una cotización de Massive vigente para valorar esta operación.")
    bid, ask = Decimal(str(row["bid"])), Decimal(str(row["ask"]))
    if not (bid.is_finite() and ask.is_finite() and 0 < bid <= ask):
        raise MarketUnavailable("La cotización de Massive no es válida.")
    return bid, ask


def bars(symbol, timeframe, count):
    if (not isinstance(symbol,str) or not symbol.isascii() or not symbol.isalnum() or len(symbol)>12
            or timeframe not in ("1m","5m","15m","1h","4h","1d") or count not in ("3","30","220")):
        raise ValueError("Instrumento o intervalo no disponible.")
    return read("/bars?" + urlencode(dict(s=symbol, tf=timeframe, n=count)))
