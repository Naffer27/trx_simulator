"""Read-only adapter for a flat, no-order period reported by the fictitious venue."""
import hashlib
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from simulator.pamm_execution import PammReportError, PeriodOrderList, PoolValuation

FEED_DIR = Path(__file__).resolve().parents[1] / ".local/pamm/extractos"


def statement_name(account, period):
    account_key = hashlib.sha256(account.encode()).hexdigest()
    return f"{account_key}-{int(period)}.json"


class TrialMarginFeed:
    environment = "sandbox"
    integration_label = "Tesorería del proveedor ficticio"

    def __init__(self, account):
        self.account = account
        self._cuts = {}

    def _cut(self, account, period):
        if account != self.account or type(period) is not int or period < 1:
            raise PammReportError("El corte no pertenece a esta cuenta y período.")
        if period in self._cuts:
            return self._cuts[period]
        try:
            data = json.loads((FEED_DIR / statement_name(account, period)).read_text())
        except (OSError, ValueError):
            raise PammReportError("Falta el extracto del proveedor ficticio para este período.") from None
        if (not isinstance(data, dict) or data.get("schema") != 1 or data.get("environment") != "sandbox"
                or data.get("account") != account or data.get("period") != period or data.get("currency") != "USD"
                or data.get("complete") is not True or data.get("orders") != [] or data.get("open_positions") != []):
            raise PammReportError("El extracto debe confirmar cuenta, período y ausencia de órdenes y posiciones.")
        amounts = [data.get(k) for k in ("equity_cents", "cash_cents", "margin_cents")]
        if not all(type(n) is int for n in amounts) or not 0 <= amounts[2] <= amounts[1] <= amounts[0]:
            raise PammReportError("Los importes del proveedor ficticio no cuadran.")
        gross, cash, margin = (Decimal(n).scaleb(-2) for n in amounts)
        timestamp = datetime.fromisoformat(data["as_of"])
        digest = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        reference = "margen-" + digest
        free = cash - margin
        # The flat-period engine expects all non-withdrawable equity in cash_on_hold.
        cut = PoolValuation(account, period, reference, timestamp, "USD", gross, free, False, True, gross - free)
        self._cuts[period] = cut
        return cut

    def read_period_orders(self, account, period):
        cut = self._cut(account, period)
        return PeriodOrderList(account, period, cut.reference, True, ())

    def read_pool_valuation(self, account, period):
        return self._cut(account, period)

    def lookup_order(self, account, key):
        raise PammReportError("Este extracto de Tesorería no admite consultas de órdenes individuales.")
