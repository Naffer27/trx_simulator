"""Fund margin supervision for the two transactional, in-process rehearsal desks."""
from django.db import transaction
from simulator.pamm_execution import PoolMarketOrder, validate_fill
from . import books, services
from .master_orders import execution_venue, record_report
from .models import MasterInstruction, StopOutExecution, StopOutPolicy
from .terminal_venue import ADAPTER, INTERNAL_ADAPTER, MARKETS, TerminalVenue, opposite, pnl


def margin_level(equity, margin):
    return equity * 100 / margin if margin > 0 else None


def position_priority(fill, policy, minute):
    if policy.priority == StopOutPolicy.Priority.MARGIN:
        # Both rehearsal desks use the same fixed leverage.
        return -fill.price * fill.ticket.quantity, fill.pk
    mark = MARKETS[fill.ticket.symbol].price(opposite(fill.ticket.side), minute)
    return pnl(fill, mark), fill.pk


def close_position(pool, opening, minute):
    entry = opening.ticket
    if entry.adapter not in (ADAPTER, INTERNAL_ADAPTER):
        raise ValueError("La posición no pertenece a una mesa de pruebas.")
    desk = execution_venue(pool, entry.adapter)
    desk.minute = minute
    side = opposite(entry.side)
    # One transaction with the local desk, journal and risk record. Manual exits use this same key.
    ticket = MasterInstruction.objects.create(key=opening.exit_key, pool=pool, period=entry.period,
            actor=None, adapter=entry.adapter, symbol=entry.symbol, side=side, quantity=entry.quantity,
            book=entry.book, book_change_id=entry.book_change_id)
    order = PoolMarketOrder(pool.execution_account, ticket.key.hex, entry.symbol, side, entry.quantity)
    report = desk.submit_market_order(order)
    if report.status != "filled":
        raise ValueError("La mesa de pruebas no confirmó la liquidación.")
    validate_fill(order, report)
    record_report(ticket.key, report)
    return ticket.terminalfill


@transaction.atomic
def evaluate(pool_id):
    pool = services.locked_pool(pool_id)
    policy = pool.stopout_policies.order_by("-pk").first()
    if not policy or not policy.enabled or not books.supported(pool):
        return 0
    venue = TerminalVenue(pool.execution_account)
    _, positions, _, equity, margin = venue.balances()
    count = 0
    while positions and margin > 0 and equity * 100 < policy.threshold * margin:
        target = min(positions, key=lambda f: position_priority(f, policy, venue.minute))
        exit_fill = close_position(pool, target, venue.minute)
        _, positions, _, current_equity, current_margin = venue.balances()
        if current_margin >= margin:
            raise ValueError("El cierre no redujo el margen de la estrategia.")
        StopOutExecution.objects.create(policy=policy, fill=exit_fill, equity_before=equity,
            margin_before=margin, equity_after=current_equity, margin_after=current_margin)
        count += 1
        equity, margin = current_equity, current_margin
    return count
