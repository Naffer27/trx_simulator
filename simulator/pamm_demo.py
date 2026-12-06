"""In-memory PAMM example with fictitious balances and no order execution.

Live PAMM mandates external A-Book execution. The internal dealing desk and
its simulated liquidity providers are ineligible, including as fallbacks.
"""
from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class Stake:
    name: str
    units: Fraction
    high_water: Fraction
    master: bool = False


@dataclass(frozen=True)
class Allocation:
    stake: Stake
    gross: Fraction
    fee: Fraction
    net: Fraction
    next_stake: Stake


@dataclass(frozen=True)
class Close:
    nav: Fraction
    gross: Fraction
    pool: Fraction
    master_wallet: Fraction
    rows: tuple


OPENING_NAV = Fraction(100)
FEE_RATE = Fraction(1, 5)
OPENING = (
    Stake("Inversor A", Fraction(100), OPENING_NAV),
    Stake("Inversor B", Fraction(50), OPENING_NAV),
    Stake("Master", Fraction(10), OPENING_NAV, master=True),
)
# Weekly simulated unit values, before the performance fee.
MARKS = (("Inicio", 100), ("Semana 1", 103), ("Semana 2", 101),
         ("Semana 3", 106), ("Cierre", 110))


def close_period(stakes, equity, *, fee_rate=FEE_RATE):
    """Redeem fee units at gross NAV and pay the same cash out of the pool."""
    total_units = sum(stake.units for stake in stakes)
    if equity <= 0 or total_units <= 0:
        raise ValueError("Se necesita un fondo con patrimonio y unidades positivos.")
    nav = Fraction(equity) / total_units
    allocations = []
    for stake in stakes:
        gross = stake.units * nav
        gain = stake.units * max(nav - stake.high_water, 0)
        # Round each nonnegative cash fee half-up to whole cents.
        fee = Fraction((gain * fee_rate * 100 + Fraction(1, 2)) // 1, 100)
        if stake.master:
            fee = Fraction(0)
        net = gross - fee
        next_stake = Stake(stake.name, net / nav, max(stake.high_water, nav), stake.master)
        allocations.append(Allocation(stake, gross, fee, net, next_stake))
    paid = sum(row.fee for row in allocations)
    return Close(nav, Fraction(equity), Fraction(equity) - paid, paid, tuple(allocations))


def demo_close():
    return close_period(OPENING, sum(s.units for s in OPENING) * MARKS[-1][1])


def max_drawdown(marks=MARKS):
    peak = marks[0][1]
    largest = Fraction(0)
    for _, price in marks:
        peak = max(peak, price)
        largest = max(largest, Fraction(peak - price, peak))
    return largest * 100
