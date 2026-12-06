"""Persistent fictitious venue. The partial buy survives HTTP requests and process restarts."""
from decimal import Decimal
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from simulator.pamm_execution import PammExecutionUnavailable, PammReportError, PoolValuation, VenueOrderReport
from .fictitious_venue import QUANTITY, SYMBOL
from .models import Pool, TrialVenueOrder
from .ib_volume import estimate_fill

SCENARIO = "partial_outage"
DELAYED_ACK = "delayed_ack"


def reference(pool, period, scenario):
    if scenario == "ib_volume":
        return f"volumen-ib:{pool.pk}:{period}"
    prefix = "acuse-ficticio" if scenario == DELAYED_ACK else "caida-ficticia"
    return f"{prefix}:{pool.pk}:{period}"


def orders(pool, period):
    return TrialVenueOrder.objects.filter(pool=pool, period=period)


def reconnect(pool, period):
    from .services import local_only
    local_only()
    with transaction.atomic():
        pool = Pool.objects.select_for_update().get(pk=pool.pk)
        buy = orders(pool, period).filter(side="buy", scenario=SCENARIO).first()
        if pool.next_period != period or buy is None:
            raise ValueError("No hay una compra parcial en este período.")
        if buy.completed_at is None:
            previous_units = buy.filled
            buy.filled = int(QUANTITY)
            buy.completed_at = timezone.now()
            buy.save(update_fields=["filled", "completed_at"])
            estimate_fill(buy, previous_units, buy.completed_at)


class OutageVenue:
    integration_label = "Proveedor ficticio con registro persistente"

    def __init__(self, context):
        from .services import local_only
        local_only()
        self.pool = Pool.objects.get(execution_account=context.pool_account)
        self.period = context.period
        self.opening = context.opening_equity
        self.scenario = context.scenario
        self.book = orders(self.pool, self.period)

    def check(self, account):
        if account != self.pool.execution_account:
            raise PammReportError("Cuenta incorrecta para el ensayo.")
        if self.book.exclude(scenario=self.scenario).exists():
            raise PammReportError("El período ya usa otro escenario de ejecución.")
        if self.book.filter(side="buy", completed_at__isnull=True).exists():
            raise PammExecutionUnavailable("Conexión ficticia interrumpida.")

    @staticmethod
    def report(row):
        price = Decimal("100") if row.side == "buy" else Decimal("261")
        quantity = Decimal(row.filled)
        cash = quantity * price * (-1 if row.side == "buy" else 1)
        return VenueOrderReport(row.client_id, str(row.venue_id),
                                "filled" if row.completed_at else "partially_filled",
                                quantity, price, cash, quantity * Decimal("0.50"))

    def lookup_order(self, pool_account, client_order_id):
        self.check(pool_account)
        row = self.book.filter(client_id=client_order_id).first()
        if row:
            if row.delay_next_lookup and self.book.filter(pk=row.pk, delay_next_lookup=True).update(delay_next_lookup=False):
                return VenueOrderReport(client_order_id, None, "unknown", Decimal(0), None)
            return self.report(row)
        return VenueOrderReport(client_order_id, None, "not_found", Decimal(0), None)

    def submit_market_order(self, order):
        report, lose_reply = self._accept_order(order)
        # Losing the reply happens after the venue has committed the fill.
        if lose_reply:
            raise TimeoutError("Se perdió la confirmación de la compra ejecutada.")
        return report

    @transaction.atomic
    def _accept_order(self, order):
        self.check(order.pool_account)
        pool = Pool.objects.select_for_update().get(pk=self.pool.pk)
        if (order.symbol != SYMBOL or order.quantity_units != QUANTITY or order.side not in ("buy", "sell")
                or order.client_order_id != f"{pool.execution_account}-{self.period}-{order.side}"):
            raise PammReportError("La orden no coincide con la instrucción de pruebas.")
        existing = self.book.filter(client_id=order.client_order_id).first()
        if existing:
            return self.report(existing), False
        if pool.next_period != self.period or pool.periods.filter(number=self.period).exists():
            raise PammReportError("El corte ya no admite órdenes nuevas.")
        if order.side == "buy" and self.opening < Decimal("1005"):
            raise PammReportError("El saldo no cubre la compra simulada.")
        if order.side == "sell" and not self.book.filter(side="buy", completed_at__isnull=False).exists():
            raise PammReportError("Falta la compra completa.")
        partial = order.side == "buy" and self.scenario == SCENARIO
        lose_reply = order.side == "buy" and self.scenario == DELAYED_ACK
        fill = 4 if partial else int(QUANTITY)
        row = self.book.create(pool=pool, period=self.period, side=order.side, client_id=order.client_order_id,
                               venue_id=uuid4(), initial_fill=fill, filled=fill,
                               scenario=self.scenario, delay_next_lookup=lose_reply,
                               completed_at=None if partial else timezone.now())
        estimate_fill(row, 0, row.received_at)
        return self.report(row), lose_reply

    def read_pool_valuation(self, pool_account, period):
        self.check(pool_account)
        sell = self.book.filter(side="sell", completed_at__isnull=False).first()
        if period != self.period or sell is None or self.book.filter(filled=QUANTITY).count() != 2:
            raise PammExecutionUnavailable("El proveedor aún no tiene un extracto conciliable.")
        equity = self.opening + Decimal("1600.00")
        return PoolValuation(pool_account, period, reference(self.pool, period, self.scenario), sell.completed_at, "USD",
                             equity, equity, False, is_flat=True, cash_on_hold=Decimal(0))
