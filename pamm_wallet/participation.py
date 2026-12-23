"""Attribute changes in each position to the units exposed during each segment."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from fractions import Fraction



def weights_from(lots, group="wallet"):
    weights = defaultdict(Fraction)
    for row in lots:
        weights[row[group]] += Fraction(row["before"])
    return dict(weights)


def proportions(weights):
    if weights is None:
        return None
    total = sum(weights.values())
    return {k: v / total for k, v in weights.items() if v} if total else {}


class Ownership:
    def __init__(self, pool, fills, *, by_lot=False):
        self.boundaries = []
        # Per-lot attribution starts at the previous signed mark (open_by_lot).
        # Historical deposits can predate lot IDs and have no role in today's weights.
        periods = {} if by_lot else {p.number: p for p in pool.periods.filter(approved_at__isnull=False)}
        moves = defaultdict(list)
        deposits = pool.movements.filter(kind="aporte", settled=True, cancelled=False)
        if by_lot:
            deposits = deposits.filter(period=pool.next_period)
        for m in deposits.order_by("pk"):
            moves[m.period].append(m)
        current = [dict(lot=pk, wallet=w, before=u, opening_high=h)
                   for pk,w,u,h in pool.lots.values_list("pk","wallet_id","units","high_water")]
        group = "lot" if by_lot else "wallet"
        self.latest = proportions(weights_from(current, group))
        previous_ids = set()
        for number in sorted({*periods, pool.next_period}):
            period = periods.get(number)
            report = period.statement if period else {}
            lots = report.get("lots", current)
            weights = weights_from(lots, group)
            legacy = [r for r in lots if r["lot"] not in previous_ids]
            previous_ids = {r["lot"] for r in lots}
            at_settlement = {s["movement"] for s in report.get("subscriptions", [])}
            direct = [m for m in moves[number] if m.pk not in at_settlement]
            # Before the receipt field existed, an entry NAV also recorded the
            # aggregate open P&L. With exactly one open position that mark is
            # uniquely determined, even if no historical quote is available.
            prior = periods.get(number-1)
            carried = Decimal(prior.fictitious_execution.get("unrealized", "0")) if prior else Decimal(0)
            base = Decimal(report["opening"]) if period else pool.equity
            opening_cash = base - carried - sum((m.value for m in direct), Decimal(0))
            changes = []
            for move in direct:
                receipt = move.participation
                if receipt:
                    changes.append((datetime.fromisoformat(receipt["at"]), move, Fraction(receipt["units"]), receipt["floating"]))
                    continue
                # Older immediate deposits issued one lot at its entry NAV. Only use
                # the match when all candidate lots imply the same number of units.
                matches = [r for r in legacy if r["wallet"] == move.wallet_id and
                           Fraction(r["before"])*Fraction(r["opening_high"]) == Fraction(move.value)]
                units = None
                if matches and len({r["before"] for r in matches}) == 1:
                    units = Fraction(matches[0]["before"])
                    legacy.remove(matches[0])
                changes.append((move.accepted_at, move, units, None))
            if period:
                self.boundaries.append(((number + 1, float("-inf")), proportions(weights),
                                        period.fictitious_execution.get("position_results", {})))
            for at, move, units, marks in reversed(changes):
                key = move.participation.get("lot_id") if by_lot and move.participation else move.wallet_id
                if by_lot and (not move.participation or key is None):
                    raise ValueError("Falta la referencia del aporte para conciliar el reparto por lote.")
                if units is None or weights is None or not at:
                    weights = None
                else:
                    weights[key] -= units
                    if any(value < 0 for value in weights.values()):
                        weights = None
                if marks is None:
                    marks = {}
                    if units and weights is not None and at:
                        previous_fills = [f for f in fills if not f.rejected and
                                          (f.ticket.period < number or (f.ticket.period == number and f.executed_at < at))]
                        closed_ids = {f.closes_id for f in previous_fills if f.closes_id}
                        active = [f for f in previous_fills if not f.closes_id and f.pk not in closed_ids]
                        if len(active) == 1:
                            cash = opening_cash + sum((m.value for m in direct if m.pk < move.pk), Decimal(0))
                            cash += sum((f.realized for f in previous_fills if f.ticket.period == number), Decimal(0))
                            value = sum(weights.values()) * Fraction(move.value) / units - Fraction(cash)
                            cents = value * 100
                            if cents.denominator == 1:
                                marks[str(active[0].pk)] = str(Decimal(cents.numerator).scaleb(-2))
                point = at.timestamp() if at else float("-inf")
                self.boundaries.append(((number, point), proportions(weights), marks))
        self.boundaries.sort(key=lambda e: e[0], reverse=True)

    def parts(self, opening, end, result, split, *, opening_value=0):
        start = (opening.ticket.period, opening.executed_at.timestamp())
        weights, value = self.latest, result
        pieces = defaultdict(Decimal)
        for at, previous, marks in self.boundaries:
            if at <= start:
                break
            if at < end and previous != weights:
                checkpoint = marks.get(str(opening.pk))
                if checkpoint is None or weights is None:
                    return None
                checkpoint = Decimal(checkpoint)
                for wallet, amount in split(value - checkpoint, weights).items():
                    pieces[wallet] += amount
                value = checkpoint
            weights = previous
        if not weights and value != opening_value:
            return None
        for wallet, amount in split(value - opening_value, weights or {}).items():
            pieces[wallet] += amount
        return pieces
