"""Private interactive market simulator. Prices and contract sizes belong to this demo."""
from dataclasses import dataclass
from functools import cached_property
from math import sin, tau
from time import time
from decimal import Decimal as D
from uuid import UUID, uuid5

from django.db import transaction
from simulator.pamm_execution import InstrumentLimits, PeriodOrderList, PoolMarketOrder, PoolValuation, VenueOrderReport
from .models import ExecutionPosting, MasterInstruction, Pool, TerminalFill
from .services import local_only, locked_pool, require_open

ADAPTER = "pamm_wallet.terminal_venue.TerminalVenue"
INTERNAL_ADAPTER = "pamm_wallet.terminal_venue.InternalDesk"
LEVERAGE = 50


@dataclass(frozen=True)
class Market:
    name: str
    contract: int
    bid: D
    ask: D

    @cached_property
    def marks(self):
        # The same synthetic minute tape supplies history, valuation and executions.
        tick = D(1).scaleb(self.bid.as_tuple().exponent)
        return tuple((self.bid * (1 + D(str(.001 * sin(tau*i/361) + .0003 * sin(7*tau*i/361))))).quantize(tick)
                     for i in range(361))

    def price(self, side, minute):
        bid = self.marks[minute % len(self.marks)]
        return bid + self.ask - self.bid if side == "buy" else bid


MARKETS = {
    "EURUSD": Market("Euro / dólar", 100000, D("1.10000"), D("1.10010")),
    "BTCUSD": Market("Bitcoin / dólar de prueba", 1, D("65000.00"), D("65010.00")),
    "GBPUSD": Market("Libra / dólar", 100000, D("1.25000"), D("1.25012")),
    "XAUUSD": Market("Oro / dólar", 100, D("2500.00"), D("2500.20")),
}


def market_for(pool, symbol, minute, *, as_of=None):
    from . import master_market
    original = MARKETS[symbol]
    if not master_market.enabled(pool):
        return original
    bid, ask = master_market.sides(symbol, minute, as_of=as_of)
    return ExecutableQuote(original.name, original.contract, bid, ask)


class ExecutableQuote(Market):
    def price(self, side, minute):
        return self.ask if side == "buy" else self.bid


def opposite(side):
    return "sell" if side == "buy" else "buy"


def pnl(fill, mark):
    direction = 1 if fill.ticket.side == "buy" else -1
    return ((mark - fill.price) * fill.ticket.quantity * direction).quantize(D(".01"))


class TerminalVenue:
    path = ADAPTER
    counterparty = "venue"
    environment = "sandbox"
    integration_label = "MB Charts · proveedor ficticio"

    def __init__(self, account):
        local_only()
        self.pool = Pool.objects.get(execution_account=account)
        self.account = account
        self.minute = int(time() // 60)

    def check(self, account):
        if self.account != account:
            raise ValueError("La cuenta del proveedor no coincide.")

    def sandbox_instruments(self, account):
        self.check(account)
        return {s: InstrumentLimits(D(m.contract) / 100, D(m.contract) * 100, D(m.contract) / 100)
                for s, m in MARKETS.items()}

    def fills(self, period):
        return TerminalFill.objects.filter(ticket__pool=self.pool, ticket__period=period).select_related(
            "ticket", "closes__ticket").order_by("pk")

    def balances(self):
        if hasattr(self.pool, "offer"):
            from .daily_offers import book
            return book(self.pool, self.minute)
        fills = list(self.fills(self.pool.next_period))
        closed = {f.closes_id for f in fills if f.closes_id}
        positions = [f for f in fills if not f.rejected and not f.closes_id and f.pk not in closed]
        balance = self.pool.equity + sum(f.realized for f in fills)
        used = floating = D(0)
        for f in positions:
            market = MARKETS[f.ticket.symbol]
            floating += pnl(f, market.price(opposite(f.ticket.side), self.minute))
            used += f.price * f.ticket.quantity / LEVERAGE
        return fills, positions, balance, balance + floating, used

    def lookup_order(self, account, client_order_id):
        self.check(account)
        f = TerminalFill.objects.filter(ticket__pool=self.pool, ticket_id=UUID(client_order_id)).select_related("ticket").first()
        if not f:
            return VenueOrderReport(client_order_id, None, "not_found", D(0), None)
        prefix = "MB-INTERNO" if f.ticket.book == "B" else "MB-DEMO"
        if f.rejected:
            return VenueOrderReport(client_order_id, f"{prefix}-{f.pk}", "rejected", D(0), None, D(0), D(0))
        return VenueOrderReport(client_order_id, f"{prefix}-{f.pk}", "filled", f.ticket.quantity, f.price, f.realized, D(0))

    @transaction.atomic
    def submit_market_order(self, order):
        self.check(order.pool_account)
        self.pool = locked_pool(self.pool.pk)
        key = UUID(order.client_order_id)
        row = MasterInstruction.objects.get(key=key, pool=self.pool, adapter=self.path)
        if (row.symbol, row.side, row.quantity) != (order.symbol, order.side, order.quantity_units):
            raise ValueError("La orden no coincide con la instrucción del fondo.")
        if TerminalFill.objects.filter(ticket=row).exists():
            return self.lookup_order(self.account, order.client_order_id)
        from django.conf import settings
        from pathlib import Path
        from . import master_market
        socket_path = Path(getattr(settings, "PAMM_MASSIVE_READER_SOCKET", ""))
        if master_market.enabled(self.pool) and socket_path.parent.name == "massive-pamm" and not (socket_path.parent / "published").is_file():
            raise ValueError("La maestra PAMM se está conectando a Massive. Reintenta en unos segundos.")
        require_open(self.pool, row.period)
        scope = TerminalFill.objects.filter(ticket__pool=self.pool) if hasattr(self.pool, "offer") else self.fills(row.period)
        original = scope.filter(exit_key=key, closes__isnull=True, rejected=False).first()
        market = market_for(self.pool, row.symbol, self.minute)
        price = market.price(row.side, self.minute)
        rejected = False
        if original:
            if original.ticket.adapter != row.adapter or original.ticket.book != row.book:
                raise ValueError("El cierre debe seguir el libro y el conector originales.")
            if (original.ticket.symbol, opposite(original.ticket.side), original.ticket.quantity) != (row.symbol, row.side, row.quantity):
                raise ValueError("La orden de salida no corresponde a la posición.")
        else:
            if key.version != 4:
                raise ValueError("Referencia de apertura inválida.")
            _, _, _, equity, used = self.balances()
            spread_cost = (market.ask - market.bid) * row.quantity
            rejected = equity - used - spread_cost < price * row.quantity / LEVERAGE
        fill = TerminalFill.objects.create(ticket=row, rejected=rejected, exit_key=uuid5(key, "cerrar"), closes=original,
                                    price=price, realized=pnl(original, price) if original else D(0))
        if not rejected:
            ExecutionPosting.objects.create(fill=fill, counterparty=self.counterparty, realized_usd=fill.realized,
                                            units=row.quantity if row.side == "buy" else -row.quantity)
        return self.lookup_order(self.account, order.client_order_id)

    def read_period_orders(self, account, period):
        self.check(account)
        rows = list(self.fills(period))
        ref = f"mb-charts-{self.pool.pk}-{period}-{rows[-1].pk if rows else 0}"
        return PeriodOrderList(account, period, ref, True, tuple(
            PoolMarketOrder(account, f.ticket.key.hex, f.ticket.symbol, f.ticket.side, f.ticket.quantity) for f in rows))

    def read_pool_valuation(self, account, period):
        self.check(account)
        self.pool.refresh_from_db()
        if period != self.pool.next_period:
            raise ValueError("El extracto corresponde al período abierto.")
        fills, positions, _, equity, used = self.balances()
        ref = self.read_period_orders(account, period).statement_reference
        prior = self.pool.periods.filter(approved_at__isnull=False).latest("number")
        stamp = fills[-1].executed_at if fills else prior.approved_at
        return PoolValuation(account, period, ref, stamp, "USD", equity, equity-used, False, not positions, used)


class InternalDesk(TerminalVenue):
    """The broker takes the opposite exposure locally, using the same trial price feed."""
    path = INTERNAL_ADAPTER
    counterparty = "house"
    integration_label = "Mesa interna de pruebas"
