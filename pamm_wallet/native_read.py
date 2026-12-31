"""Read trading facts from the native master for the PAMM statement, in the isolated pilot."""
from collections import defaultdict
from decimal import Decimal
from types import SimpleNamespace

from simulator.models import LedgerEntry, Position, Trade
from simulator.pnl_engine import calculate_position_pnl
from market_data.symbol_specs import get_spec
from . import master_market, native_marks
from .participation import Ownership


def position_marks(pool, *, as_of=None, display=False):
    from django.utils import timezone
    at = as_of if as_of is not None else timezone.now().timestamp()
    marks = {}
    for pos in Position.objects.filter(account_id=pool.trading_account_id):
        symbol = pos.symbol.replace("/", "")
        try:
            bid, ask = native_marks.sides(pool.trading_account_id, pos.symbol, as_of)
            mark = bid if pos.side=="BUY" else ask
            terms = pos.execution_terms or {}
            valued = calculate_position_pnl(pos.side.lower(),pos.avg_price,mark,pos.qty,pos.symbol,
                                            account_currency="USD",contract_size=terms.get("contract_size"))
            if valued.pnl_account is None:
                raise master_market.MarketUnavailable("Falta el precio de conversión de la posición.")
            amount = valued.pnl_account.quantize(Decimal(".01"))
        except master_market.MarketUnavailable:
            if not display:raise
            mark,amount=None,None
        marks[pos.pk]=(pos,mark,amount)
    return marks


def money_state(pool, *, display=False):
    positions=position_marks(pool,display=display)
    account=pool.trading_account
    account.refresh_from_db(fields=["balance"])
    values=[row[2] for row in positions.values()]
    equity=None if None in values else account.balance + sum(values,Decimal(0))
    return account.balance,equity,positions


def open_allocation(pool, ownership, positions, now):
    from .account_detail import split
    open_parts = defaultdict(Decimal)
    for pos, _, amount in positions.values():
        if amount is None:
            open_parts = None
            break
        opened_after = pool.periods.filter(approved_at__isnull=False, valued_at__lte=pos.opened_at).order_by("-number").first()
        opening = SimpleNamespace(pk=pos.pk, executed_at=pos.opened_at,
                                  ticket=SimpleNamespace(period=opened_after.number + 1 if opened_after else 1))
        parts = ownership.parts(opening, (pool.next_period, now.timestamp() + 0.000001), amount, split)
        if parts is None:
            open_parts = None
            break
        for wallet, value in parts.items():
            open_parts[wallet] += value
    return open_parts


def intraday(pool,now):
    from .account_detail import split, stamp, by_holding
    from .daily_offers import trading_day_start
    balance,equity,positions=money_state(pool,display=True)
    entries=LedgerEntry.objects.filter(account_id=pool.trading_account_id)
    day=trading_day_start(now)
    native=entries.exclude(pk__in=entries.filter(meta__source="pamm_settlement").values("pk")).filter(created_at__gte=day,created_at__lte=now).exclude(
        event_type__in=[LedgerEntry.EV_DEPOSIT,LedgerEntry.EV_WITHDRAW]).order_by("pk")
    ownership=Ownership(pool,[])
    closed=Decimal(0)
    realized={}
    operations=[]
    reasons={}
    for entry in entries.filter(event_type=LedgerEntry.EV_REALIZED):
        meta=entry.meta or {}
        if meta.get("trade_id"):reasons[meta["trade_id"]]=meta.get("reason")
    for trade in Trade.objects.filter(account_id=pool.trading_account_id,closed_at__isnull=False).order_by("-closed_at","-pk"):
        operations.append(dict(ticket=str(trade.pk),symbol=trade.symbol,side="Compra" if trade.trade_type=="BUY" else "Venta",
            quantity=trade.lot_size*Decimal(str(get_spec(trade.symbol).contract_size)),opened=stamp(trade.opened_at),
            price=trade.entry_price,sl=trade.stop_loss,tp=trade.take_profit,exited=stamp(trade.closed_at),
            exit_price=trade.exit_price,result=trade.profit_loss,state="Cerrada",reason=reasons.get(trade.pk)))
    for entry in native:
        closed+=entry.amount
        point=(pool.next_period,entry.created_at.timestamp())
        source=SimpleNamespace(pk=entry.pk,executed_at=entry.created_at,ticket=SimpleNamespace(period=pool.next_period))
        parts=ownership.parts(source,point,entry.amount,split)
        if realized is not None and parts is not None:
            for w,v in parts.items():realized[w]=realized.get(w,0)+v
        else:realized=None
    opens=[]
    for p,mark,amount in positions.values():
        opens.append(dict(ticket=str(p.pk),symbol=p.symbol,side="Compra" if p.side=="BUY" else "Venta",
            quantity=p.qty*Decimal(str(get_spec(p.symbol).contract_size)),opened=stamp(p.opened_at),price=p.avg_price,
            sl=p.sl,tp=p.tp,mark=mark,result=amount,state="Abierta"))
    open_parts = open_allocation(pool, ownership, positions, now)
    if equity is not None and open_parts is not None:
        # Current equity embeds all prior changes at each investor's entry NAV.
        # For a day starting flat, subtract the capital carried into this period,
        # its subsequent subscriptions and the floating gains still outstanding.
        previous = pool.periods.filter(number=pool.next_period - 1, approved_at__isnull=False).first()
        opening = defaultdict(Decimal)
        if previous:
            for lot in previous.statement["lots"]:
                opening[lot["wallet"]] += Decimal(lot["net"]) - Decimal(lot["redeemed"]) - Decimal(lot.get("wallet_profit", "0"))
            for sub in previous.statement["subscriptions"]:
                opening[sub["wallet"]] += Decimal(sub["cash"])
        deposits = pool.movements.filter(period=pool.next_period, kind="aporte", settled=True, cancelled=False)
        same_day = (previous.valued_at == day if previous else not deposits.filter(accepted_at__lt=day).exists())
        carried = previous.fictitious_execution.get("wallet_open") if previous else {}
        if same_day and (carried is not None or not Decimal(previous.fictitious_execution["unrealized"])):
            for wallet, value in deposits.values_list("wallet_id", "value"):
                opening[wallet] += value
            holdings = list(pool.lots.order_by("pk").values_list("wallet_id", "units"))
            equities = (by_holding(equity, holdings) if not positions else None) or split(equity, ownership.latest)
            parts = {w: equities.get(w, 0) - opening[w] - open_parts.get(w, 0)
                     for w in set(opening) | set(equities)}
            for wallet, value in (carried or {}).items():
                parts[int(wallet)] = parts.get(int(wallet), 0) + Decimal(value)
            realized = parts if sum(parts.values()) == closed else None
        else:
            realized = None
    elif positions:
        realized = None
    return balance,equity,closed,realized,open_parts,opens,opens+operations,None if opens else {}
