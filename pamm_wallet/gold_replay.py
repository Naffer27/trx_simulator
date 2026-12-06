"""Read an offline provider's recorded USD gold statements in the local rehearsal."""
import json
from datetime import datetime
from decimal import Decimal

from django.conf import settings
from simulator.pamm_execution import (
    InstrumentLimits, PammReportError, PeriodOrderList, PoolMarketOrder, PoolValuation, VenueOrderReport,
)
from .gold_valuation import GoldPosition, SYMBOL


class GoldVenue:
    environment = "sandbox"
    integration_label = "Extracto ficticio de oro"

    def __init__(self, account):
        with (settings.PAMM_LOCAL_DATABASE_DIR / "extractos-oro.json").open() as source:
            data = json.load(source)
        if account != data["account"]:
            raise PammReportError("El extracto de oro corresponde a otra cuenta.")
        self.account = account
        self.cuts = data["periods"]

    def cutoff(self, account, period):
        if account != self.account or str(period) not in self.cuts:
            raise PammReportError("No hay extracto de oro para este período.")
        return self.cuts[str(period)]

    def sandbox_instruments(self, account):
        return {SYMBOL: InstrumentLimits(Decimal(".01"), Decimal("10000"), Decimal(".01"))} if account == self.account else {}

    def read_period_orders(self, account, period):
        row = self.cutoff(account, period)
        orders = tuple(PoolMarketOrder(account, o["id"], o["symbol"], o["side"], Decimal(o["quantity"])) for o in row["orders"])
        return PeriodOrderList(account, period, row["reference"], row["complete"], orders)

    def lookup_order(self, account, client_order_id):
        found = [o for cut in self.cuts.values() for o in cut["orders"] if o["id"] == client_order_id]
        if account != self.account or len(found) > 1:
            raise PammReportError("La cuenta o la referencia de la orden no es única.")
        if not found:
            return VenueOrderReport(client_order_id, None, "not_found", Decimal(0), None)
        order = found[0]
        return VenueOrderReport(client_order_id, order["venue_id"], order["status"], Decimal(order["filled"]),
                                Decimal(order["price"]), Decimal(order["realized"]), Decimal(order["cost"]))

    def submit_market_order(self, order):
        raise PammReportError("Este proveedor reproduce únicamente las ejecuciones de su extracto.")

    def read_pool_valuation(self, account, period):
        row = self.cutoff(account, period)
        return PoolValuation(account, period, row["reference"], datetime.fromisoformat(row["as_of"]), row["currency"],
                             Decimal(row["equity"]), Decimal(row["free"]), False, row["flat"], Decimal(row["margin"]))

    def read_gold_position(self, account, period):
        row = self.cutoff(account, period)
        return GoldPosition(account, period, row["reference"], datetime.fromisoformat(row["as_of"]),
                            row["symbol"], row["quantity_unit"], *(Decimal(row[name]) for name in ("ounces", "entry", "mark", "cash", "floating")))
