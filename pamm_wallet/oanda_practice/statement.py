import hashlib
import json
from decimal import Decimal as D

from .client import SYMBOL, require


def digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def get_statement(api, receipt, journal):
    def get(path):
        return api.request("GET", path)
    start, end = int(journal["baseline"]), int(receipt["cierre"]["ejecucion"])
    summary = get("")  # No production URL, POST, key persistence or external redirects.
    acct = summary["account"]
    require(acct["id"] == api.account and acct["currency"] == "USD", "Cuenta inesperada.")
    rows = get(f"/transactions/idrange?from={start+1}&to={end}")["transactions"]
    require([int(t["id"]) for t in rows] == list(range(start + 1, end + 1)), "Extracto incompleto.")
    require(all(t["accountID"] == api.account for t in rows), "El extracto contiene otra cuenta.")
    require([t["type"] for t in rows] == ["MARKET_ORDER","ORDER_FILL","MARKET_ORDER","ORDER_FILL"], "Movimientos adicionales en el corte.")
    require(all(t.get("instrument",SYMBOL) == SYMBOL for t in rows), "Instrumento inesperado.")
    results = []
    opening = D(journal["balance"])
    cursor = opening
    for side, order, fill in zip(("compra","cierre"), rows[::2], rows[1::2]):
        line = receipt[side]
        require(order["id"] == line["orden"] == fill["orderID"] and fill["id"] == line["ejecucion"]
                and D(fill["units"]) == D(line["unidades"]) and D(fill["price"]) == D(line["precio"]), "La ejecución difiere del recibo.")
        cost = sum(abs(D(fill.get(k,"0"))) for k in ("commission","guaranteedExecutionFee"))
        pnl = D(fill["pl"]) + D(fill.get("financing","0"))
        cursor += pnl - cost
        require(cursor == D(fill["accountBalance"]), "No cuadra el saldo por ejecución.")
        results.append(dict(orden=order["id"],ejecucion=fill["id"],unidades=fill["units"],precio=fill["price"],
                            resultado=str(pnl),costes=str(cost),hora=fill["time"],saldo=fill["accountBalance"]))
    trade = get("/trades/" + receipt["trade"])["trade"]
    require(trade["state"] == "CLOSED" and D(trade["currentUnits"]) == 0 and trade["closingTransactionIDs"] == [str(end)] and
            rows[1]["tradeOpened"]["tradeID"] == trade["id"] == rows[3]["tradesClosed"][0]["tradeID"], "Trade no conciliado.")
    require(int(summary["lastTransactionID"]) == end, "Hay movimientos posteriores. Se requiere la valoración histórica al corte.")
    require(not acct["trades"] and not acct["orders"] and int(acct["openPositionCount"]) == 0 and
            D(acct["marginUsed"]) == 0 and D(acct["marginAvailable"]) == D(acct["NAV"]) == D(acct["balance"]) == cursor,
            "La cuenta no está plana o el efectivo no cuadra.")
    require(cursor == D(receipt["saldo_final_usd"]) and cursor - opening == D(receipt["resultado_realizado_usd"]), "El resultado difiere de la operación verificada.")
    return dict(environment="OANDA Practice", cuenta=api.account, moneda="USD", desde=str(start+1),hasta=str(end),operaciones=results,
                apertura=str(opening), patrimonio=acct["NAV"], efectivo=acct["marginAvailable"],margen=acct["marginUsed"],
                resultado=str(cursor-opening),trade=trade["id"],as_of=rows[-1]["time"])
