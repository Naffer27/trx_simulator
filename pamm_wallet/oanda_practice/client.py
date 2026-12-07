"""Journalled minimum EUR/USD round trip against the fixed Practice host."""
import http.client
import json
import os
import re
import tempfile
import time
from decimal import Decimal as D
from uuid import uuid5, NAMESPACE_URL

SYMBOL = "EUR_USD"
HOST = "api-fxpractice.oanda.com"


def order_keys(account, period):
    return {side: uuid5(NAMESPACE_URL, f"oanda-practice/{account}/{period}/{side}").hex
            for side in ("buy", "sell")}


class Problem(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise Problem(message)


def write(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class API:
    def __init__(self, account, token):
        require(re.fullmatch(r"[0-9]+(?:-[0-9]+){3}", account), "Identificador de cuenta inválido.")
        self.account = account
        self.token = token
        self.connection = http.client.HTTPSConnection(HOST, timeout=12)

    def request(self, method, path, payload=None):
        conn = self.connection
        base = "/v3/accounts"
        endpoint = base if path == "/accounts" else base + "/" + self.account + path
        try:
            conn.request(method, endpoint, json.dumps(payload) if payload else None,
                         {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            response = conn.getresponse()
            body = response.read()
            if response.status not in (200, 201):
                try:
                    data = json.loads(body)
                    reason = data.get("errorCode") or data.get("orderRejectTransaction", {}).get("rejectReason", "")
                except (ValueError, AttributeError):
                    reason = ""
                label = reason if isinstance(reason, str) and re.fullmatch(r"[A-Z_]{1,90}", reason) else ""
                raise Problem(f"OANDA Practice respondió HTTP {response.status} {label}".strip())
            return json.loads(body)
        except (OSError, http.client.HTTPException):
            conn.close()
            raise


class Trial:
    def __init__(self, api, path, period):
        self.account = api.account
        self.period = period
        self.keys = order_keys(api.account, period)
        self.api = api
        self.path = path
        self.state = json.loads(path.read_text()) if path.exists() else {}
        self.writes = 0
        self.error = ""

    def prepare(self):
        records = self.api.request("GET", "/accounts")["accounts"]
        match = [row for row in records if row["id"] == self.account]
        require(len(match) == 1, "El token demo no da acceso a la cuenta de pruebas reservada.")
        if self.state:
            require(self.state["account"] == self.account and self.state["symbol"] == SYMBOL and self.state.get("period") == self.period, "El diario es de otra cuenta.")
            return
        rows = self.api.request("GET", "/instruments?instruments=EUR_USD")["instruments"]
        require(len(rows) == 1 and rows[0]["name"] == SYMBOL, "Falta EUR/USD en la cuenta.")
        spec = rows[0]
        minimum = D(spec["minimumTradeSize"])
        step = D(1).scaleb(-int(spec["tradeUnitsPrecision"]))
        require(minimum.is_finite() and minimum > 0 and minimum % step == 0, "Mínimo inválido.")
        summary = self.flat_account()
        self.state = dict(account=self.account, symbol=SYMBOL, period=self.period, units=format(minimum, "f"),
                          step=str(step), baseline=str(summary["lastTransactionID"]),
                          balance=summary["account"]["balance"], tagged=not match[0].get("mt4AccountID"),
                          opening_attempts=0, closing_attempts=0)
        write(self.path, self.state)

    def flat_account(self):
        snapshot = self.api.request("GET", "")
        acct = snapshot["account"]
        require(acct["id"] == self.account and acct["currency"] == "USD", "Cuenta o moneda inesperada.")
        require(not acct["trades"] and not acct["orders"] and
                all(D(p[s]["units"]) == 0 for p in acct["positions"] for s in ("long", "short")) and
                D(acct["marginUsed"]) == 0, "Hay órdenes, posiciones o margen anteriores en esta cuenta.")
        return snapshot

    def history(self):
        rows = self.api.request("GET", "/transactions/sinceid?id=" + self.state["baseline"])["transactions"]
        require(all(t["accountID"] == self.account for t in rows), "Transacciones de otra cuenta.")
        return rows

    def find(self, key):
        require(key in self.keys.values(), "Referencia fuera del ensayo.")
        rows = self.history()
        buy_id = self.state.get("buy_id")
        orders = [t for t in rows if t["type"] == "MARKET_ORDER" and
                  (t.get("clientExtensions", {}).get("id") == self.keys["buy"] or (buy_id and t["id"] == buy_id))]
        require(len(orders) <= 1, "Hay varias órdenes con la referencia de compra.")
        if not orders:
            return None
        fills = [t for t in rows if t["type"] == "ORDER_FILL" and t["orderID"] == orders[0]["id"]]
        require(len(fills) <= 1, "Hay varias ejecuciones para la compra.")
        if not fills:
            return None
        buy = fills[0]
        qty = D(self.state["units"])
        require(buy["instrument"] == SYMBOL and D(buy["units"]) == qty and
                D(buy.get("tradeOpened", {}).get("units", 0)) == qty, "La compra no abrió la cantidad esperada.")
        trade_id = buy["tradeOpened"]["tradeID"]
        if key == self.keys["buy"]:
            return buy, trade_id
        closes = [t for t in rows if t["type"] == "ORDER_FILL" and
                  any(c["tradeID"] == trade_id for c in t.get("tradesClosed", []))]
        require(len(closes) <= 1, "Más de un cierre para el mismo trade.")
        if not closes:
            return None
        sell = closes[0]
        require(sell["instrument"] == SYMBOL and D(sell["units"]) == -qty and
                sell["reason"] == "MARKET_ORDER_TRADE_CLOSE" and len(sell["tradesClosed"]) == 1 and
                not sell.get("tradeOpened"), "El cierre no corresponde a la compra del ensayo.")
        require(sum(t["type"] == "MARKET_ORDER" and t["id"] == sell["orderID"] for t in rows) == 1,
                "Orden de cierre sin conciliar.")
        return sell, trade_id

    def submit(self, key):
        found = self.find(key)
        if found:
            return found
        if key == self.keys["buy"]:
            counter = "opening_attempts"
            method, path = "POST", "/orders"
            baseline = self.flat_account()
            require(str(baseline["lastTransactionID"]) == self.state["baseline"] and
                    D(baseline["account"]["balance"]) == D(self.state["balance"]),
                    "Cambió la cuenta después de preparar la apertura.")
            prices = self.api.request("GET", "/pricing?instruments=EUR_USD")["prices"]
            require(len(prices) == 1 and prices[0]["instrument"] == SYMBOL and
                    (prices[0].get("tradeable") is True or prices[0].get("status") == "tradeable") and
                    prices[0].get("asks") and prices[0].get("bids"), "EUR/USD no tiene precio operable.")
            order = dict(type="MARKET", instrument=SYMBOL, units=self.state["units"], positionFill="DEFAULT", timeInForce="FOK")
            if self.state["tagged"]:
                order["clientExtensions"] = {"id": self.keys["buy"], "tag": "AtlasFX"}
            payload = {"order": order}
        else:
            counter = "closing_attempts"
            opened = self.find(self.keys["buy"])
            require(opened, "Falta el trade confirmado de apertura.")
            trade_id = opened[1]
            trade = self.api.request("GET", "/trades/" + trade_id)["trade"]
            require(trade["id"] == trade_id and trade["state"] == "OPEN" and trade["instrument"] == SYMBOL and
                    D(trade["currentUnits"]) == D(self.state["units"]), "El trade ya cambió. Reconciliar antes del cierre.")
            method, path, payload = "PUT", "/trades/" + trade_id + "/close", {"units": "ALL"}
        require(not self.state[counter], "Ya se envió esta instrucción. Se espera confirmación del proveedor.")
        self.state[counter] = 1
        write(self.path, self.state)
        self.writes += 1
        try:
            result = self.api.request(method, path, payload)
            order = result.get("orderCreateTransaction", {})
            if order.get("id"):
                self.state["buy_id" if key == self.keys["buy"] else "sell_id"] = order["id"]
                write(self.path, self.state)
            if result.get("orderCancelTransaction"):
                reason = result["orderCancelTransaction"].get("reason", "CANCELLED")
                raise Problem("OANDA canceló la orden: " + str(reason))
        except (Problem, OSError, http.client.HTTPException) as exc:
            self.error = str(exc) if isinstance(exc, Problem) else "Se interrumpió el acuse del proveedor."
        for delay in (0, .4, 1, 2):
            if delay:
                time.sleep(delay)
            found = self.find(key)
            if found:
                return found
        raise Problem(self.error or "Confirmación pendiente. Reanudar con la misma referencia.")
