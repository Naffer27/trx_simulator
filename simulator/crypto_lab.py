"""Isolated USDT ledger. A run owns its state. No ORM, PSP, network or real identifiers."""
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal as D, ROUND_HALF_EVEN

NETWORK = "USDT_TRC20"
CENT = D("0.01")
MICRO = D("0.000001")
ZERO = D(0)
SCENARIOS = (
    ("cycle", "Depósito y retiro"),
    ("unknown", "País sin confirmar"),
    ("exit", "Cliente sin vía de retiro"),
    ("short", "Ganancias sin cobertura en tesorería"),
    ("partial", "Importe incompleto"),
    ("over", "Importe superior al indicado"),
    ("route", "Red distinta de TRON"),
    ("late", "Confirmación tardía y repetida"),
    ("slots", "Importes de identificación agotados"),
    ("volume", "Lote con reintentos y demoras"),
)


def check_money(value):
    if not isinstance(value, D) or not value.is_finite() or value < 0 or value > D("9999999999.99"):
        raise ValueError("Importe fuera de rango.")
    if value != value.quantize(CENT):
        raise ValueError("Usa centavos completos.")


@dataclass(frozen=True)
class Rule:
    country: str
    network: str
    inbound: str
    outbound: str
    daily: D
    monthly: D

    def __post_init__(self):
        check_money(self.daily)
        check_money(self.monthly)
        if not ZERO < self.daily <= self.monthly:
            raise ValueError("Límites inconsistentes.")


@dataclass
class Ledger:
    rule: Rule
    country: str
    exit_ready: bool
    # Aggregate for this synthetic client, separately per direction.
    # Dates are UTC. The two buckets include requests already admitted.
    usage: Counter = field(default_factory=Counter)
    credits: D = ZERO
    gross_in: D = ZERO
    gross_out: D = ZERO
    fees: D = ZERO
    net_out: D = ZERO
    fractions: D = ZERO
    unallocated: D = ZERO
    profit: D = ZERO
    reserve: D = ZERO
    gap: D = ZERO
    accepted: dict = field(default_factory=dict)
    receipts: dict = field(default_factory=dict)
    states: dict = field(default_factory=dict)
    credited: set = field(default_factory=set)
    slots: set = field(default_factory=set)
    stats: Counter = field(default_factory=Counter)

    @property
    def balance(self):
        return self.credits + self.profit - self.gross_out

    @property
    def treasury(self):
        return self.gross_in - self.fractions + self.reserve - self.gross_out

    def gate(self, side, amount, day):
        check_money(amount)
        if side not in ("in", "out") or amount <= 0:
            raise ValueError("Movimiento no válido.")
        if not self.country or self.country != self.rule.country:
            return "País sin confirmar. Revisión manual."
        if self.rule.network != NETWORK:
            return "Red fuera del piloto."
        if side == "in" and self.rule.inbound != "allow":
            return "Depósito restringido." if self.rule.inbound == "deny" else "Depósito sujeto a revisión."
        if not self.exit_ready or self.rule.outbound != "allow":
            if side == "in":
                return "Sin salida habilitada. No emitir dirección."
            return "Salida pendiente de revisión. Escalar a tesorería para resolver la devolución."
        if side == "out" and not D(20) <= amount <= D(25):
            return "Retiro fuera del intervalo de ensayo de 20 a 25 USD."
        if side == "in" and amount > D(10000):
            return "Excede el techo técnico de depósito."
        if self.usage[side, day] + amount > self.rule.daily:
            return "Tope diario alcanzado."
        if self.usage[side, day.isoformat()[:7]] + amount > self.rule.monthly:
            return "Tope mensual alcanzado."
        return ""

    def admit(self, key, side, amount, day, suffix=0):
        request = side, amount, day, suffix
        if key in self.accepted:
            if self.accepted[key] != request:
                return "Solicitud repetida con datos diferentes."
            self.stats["duplicates"] += 1
            return ""
        reason = self.gate(side, amount, day)
        if reason:
            return reason
        if side == "in" and (not 1 <= suffix <= 9999 or (amount, suffix) in self.slots):
            return "Sin identificadores disponibles. No reutilizar importes anteriores."
        if side == "out":
            if self.balance < amount:
                return "Saldo ficticio insuficiente."
            self.gap = max(ZERO, amount - self.treasury)
            if self.gap:
                return "Falta cobertura. El retiro queda en revisión, sin débito."
        if side == "in":
            self.slots.add((amount, suffix))
        self.accepted[key] = request
        self.usage[side, day] += amount
        self.usage[side, day.isoformat()[:7]] += amount
        if side == "out":
            fee = (amount * D("0.015")).quantize(CENT, rounding=ROUND_HALF_EVEN)
            self.gross_out += amount
            self.fees += fee
            self.net_out += amount - fee
            self.stats["withdrawals"] += 1
        return ""

    def receive(self, key, tx, amount, network=NETWORK, confirmed=True):
        side, principal, _, suffix = self.accepted[key]
        if side != "in" or not amount.is_finite() or amount <= 0 or amount != amount.quantize(MICRO):
            raise ValueError("Recibo inválido.")
        if not confirmed:
            self.stats["delayed"] += 1
            return "Esperando confirmación."
        event = key, amount, network
        if tx in self.receipts:
            if self.receipts[tx] != event:
                return "Identificador en conflicto. Revisar."
            self.stats["duplicates"] += 1
            return self.states[tx]
        self.receipts[tx] = event
        fraction = suffix * MICRO
        if network != NETWORK:
            reason = "Red inesperada. Revisar sin acreditar."
        elif amount != principal + fraction or key in self.credited:
            self.unallocated += amount
            reason = "Importe distinto o segundo pago. Revisar sin acreditar."
        else:
            self.gross_in += amount
            self.credits += principal
            self.fractions += fraction
            self.stats["deposits"] += 1
            self.credited.add(key)
            reason = ""
        self.states[tx] = reason
        return reason

    def verify(self):
        if (self.balance < 0 or self.treasury < 0 or self.gross_out != self.net_out + self.fees
                or self.gross_in != self.credits + self.fractions
                or self.balance - self.treasury != self.profit - self.reserve):
            raise ValueError("El libro de ensayo no cuadra.")


def simulate(rule, scenario, amount, count=1, used_today=ZERO, used_month=ZERO,
             available=ZERO, backing=ZERO, suffix=123, *, day):
    for value in (amount, used_today, used_month, available, backing):
        check_money(value)
    if (scenario not in dict(SCENARIOS) or not 1 <= count <= 1000 or not 1 <= suffix <= 9999
            or used_today > used_month or amount <= 0):
        raise ValueError("Revisa el escenario, el volumen y los importes previos.")
    n = count if scenario == "volume" else 1
    book = Ledger(rule, "" if scenario == "unknown" else rule.country, scenario != "exit")
    for side in ("in", "out"):
        book.usage[side, day] = used_today
        book.usage[side, day.isoformat()[:7]] = used_month
    reason = ""
    if scenario == "short":
        book.profit, book.reserve = available, backing
        reason = book.admit("retiro", "out", amount, day)
    else:
        for index in range(n):
            number = 10000 if scenario == "slots" else suffix + index
            key, tx, payout = f"d{index}", f"t{index}", f"r{index}"
            reason = book.admit(key, "in", amount, day, number)
            if reason:
                break
            receipt = amount + number * MICRO
            receipt += {"partial": -MICRO, "over": MICRO}.get(scenario, ZERO)
            if scenario in ("late", "volume"):
                book.receive(key, tx, receipt, confirmed=False)
            reason = book.receive(key, tx, receipt, "otra" if scenario == "route" else NETWORK)
            if reason:
                break
            if scenario in ("late", "volume"):
                book.receive(key, tx, receipt)
            reason = book.admit(payout, "out", amount, day)
            if reason:
                break
            if scenario == "volume":
                book.admit(payout, "out", amount, day)
    book.verify()
    return dict(reason=reason, count=n, deposits=book.stats["deposits"],
        withdrawals=book.stats["withdrawals"], duplicates=book.stats["duplicates"],
        delayed=book.stats["delayed"], gross=book.gross_in, credits=book.credits,
        fraction=book.fractions, unallocated=book.unallocated, fee=book.fees, net=book.net_out,
        balance=book.balance, treasury=book.treasury, gap=book.gap, pending=max(ZERO,book.balance-book.treasury))
