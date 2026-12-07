"""The master uses a short-lived API session. Ops reads an immutable period statement."""
from contextvars import ContextVar
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json

from django.conf import settings
from simulator.pamm_execution import InstrumentLimits, PeriodOrderList, PoolMarketOrder, PoolValuation, VenueOrderReport
from .client import SYMBOL, order_keys, require
from .statement import digest

active_trial = ContextVar("oanda_practice_trial", default=None)


def state_directory(account):
    return settings.PAMM_LOCAL_DATABASE_DIR / "oanda-practice" / sha256(account.encode()).hexdigest()


def statement_path(account, number):
    return state_directory(account) / f"statement-{number}.json"


class PracticeVenue:
    environment = "sandbox"
    integration_label = "OANDA Practice · EUR/USD"

    def __init__(self, account):
        self.account = account
        self.trial = active_trial.get()
        require(not self.trial or self.trial.account == account, "La sesión es de otra cuenta.")
        self.number = None
        self.data = {}
        self.rows = {}
        self.reference = None

    def load(self, number):
        if self.number == number:
            return
        try:
            envelope = json.loads(statement_path(self.account, number).read_text())
            cut = envelope["corte"]
            require(envelope["sha256"] == digest(cut) and envelope["period"] == number and
                    cut["cuenta"] == self.account and cut["moneda"] == "USD" and cut["environment"] == "OANDA Practice",
                    "El extracto no corresponde a la cuenta o al período.")
            buy, sell = cut["operaciones"]
            require(Decimal(buy["unidades"]) > 0 and Decimal(sell["unidades"]) == -Decimal(buy["unidades"])
                    and Decimal(cut["resultado"]) == Decimal(cut["patrimonio"]) - Decimal(cut["apertura"])
                    and cut["hasta"] == sell["ejecucion"] and cut["desde"] == buy["orden"],
                    "Las ejecuciones del extracto no cuadran.")
            if number > 1:
                previous = json.loads(statement_path(self.account, number - 1).read_text())
                require(previous["sha256"] == digest(previous["corte"]) and previous["period"] == number - 1 and
                        previous["corte"]["cuenta"] == self.account and
                        int(previous["corte"]["hasta"]) + 1 == int(cut["desde"]) and
                        Decimal(previous["corte"]["patrimonio"]) == Decimal(cut["apertura"]),
                        "Falta continuidad con el extracto anterior.")
            keys = order_keys(self.account, number)
            self.rows = {keys["buy"]: ("buy", buy), keys["sell"]: ("sell", sell)}
            self.reference = f'oanda-practice-{cut["desde"]}-{cut["hasta"]}-{envelope["sha256"]}'
            self.number, self.data = number, cut
        except (OSError, KeyError, TypeError, ArithmeticError) as exc:
            raise ValueError("Falta un extracto íntegro de OANDA Practice para este corte.") from exc

    def opening(self, number):
        self.load(number)
        return Decimal(self.data["apertura"])

    def first_fill_time(self, number):
        self.load(number)
        return datetime.fromisoformat(self.data["operaciones"][0]["hora"].replace("Z", "+00:00"))

    def sandbox_instruments(self, account):
        if self.trial is None or account != self.account:
            return {}
        s = self.trial.state
        size = Decimal(s["units"])
        return {SYMBOL: InstrumentLimits(size, size, Decimal(s["step"]))}

    def read_period_orders(self, account, number):
        require(account == self.account, "Cuenta inesperada.")
        self.load(number)
        orders = tuple(PoolMarketOrder(account, key, SYMBOL, side, abs(Decimal(r["unidades"])))
                       for key, (side, r) in self.rows.items())
        return PeriodOrderList(account, number, self.reference, True, orders)

    def read_pool_valuation(self, account, number):
        require(account == self.account, "Cuenta inesperada.")
        self.load(number)
        c = self.data
        return PoolValuation(account, number, self.reference, datetime.fromisoformat(c["as_of"].replace("Z", "+00:00")),
                             "USD", Decimal(c["patrimonio"]), Decimal(c["efectivo"]), False, True, Decimal(c["margen"]))

    def lookup_order(self, account, key):
        require(account == self.account, "Cuenta inesperada.")
        if self.trial is None:
            require(key in self.rows, "Orden ausente del extracto.")
            _, r = self.rows[key]
            return VenueOrderReport(key, r["orden"], "filled", abs(Decimal(r["unidades"])), Decimal(r["precio"]),
                                    Decimal(r["resultado"]), Decimal(r["costes"]))
        found = self.trial.find(key)
        if not found:
            counter = "opening_attempts" if key == self.trial.keys["buy"] else "closing_attempts"
            return VenueOrderReport(key, None, "unknown" if self.trial.state[counter] else "not_found", Decimal(0), None)
        fill, _ = found
        costs = sum(abs(Decimal(fill.get(k, "0"))) for k in ("commission", "guaranteedExecutionFee"))
        return VenueOrderReport(key, fill["orderID"], "filled", abs(Decimal(fill["units"])), Decimal(fill["price"]),
                                Decimal(fill["pl"]) + Decimal(fill.get("financing", "0")), costs)

    def submit_market_order(self, order):
        require(self.trial is not None and order.pool_account == self.account and order.symbol == SYMBOL and
                self.trial.keys.get(order.side) == order.client_order_id and
                order.quantity_units == Decimal(self.trial.state["units"]), "Orden fuera de la sesión autorizada.")
        self.trial.submit(order.client_order_id)
        return self.lookup_order(self.account, order.client_order_id)
