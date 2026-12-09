"""Ownership at the start of an isolated Practice period."""
from decimal import Decimal as D
from fractions import Fraction as F
from django.db import transaction

from simulator.pamm_demo import OPENING_NAV
from simulator.wallet_ledger import reconcile_wallet
from .oanda_practice import ADAPTER
from .models import PracticeOpening, PracticeRule, TreasuryStatement

POLICIES = ("prorrata", "solo-inversor")


def check(ok, message):
    if not ok:
        raise ValueError(message)


def exact_display(value):
    f = F(value)
    return format(D(f.numerator) / D(f.denominator), ".12f")


def cents(value):
    f = F(value)
    scaled = abs(f) * 100
    n = (2 * scaled.numerator + scaled.denominator) // (2 * scaled.denominator)
    return D(n if f >= 0 else -n) / 100


def first_subscription(pool, number, kind):
    """Validate the investor entry while request_movement holds the fund lock."""
    from . import practice_carry
    prior = practice_carry.prior_statement(pool, number)
    if prior:
        rule = PracticeRule.objects.filter(pool=pool, number=number).first()
        check(rule and rule.policy in POLICIES and kind == "aporte" and not pool.instructions.filter(period=number).exists(),
              "Elige la modalidad y registra el aporte antes de operar.")
        return prior, rule.policy
    previous = TreasuryStatement.objects.filter(
        period__pool=pool, period__number=number - 1, period__approved_at__isnull=False
    ).first()
    rule = PracticeRule.objects.filter(pool=pool, number=number).first()
    check(previous is not None and rule and rule.policy in POLICIES,
          "Firma el cierre de Tesorería y selecciona la modalidad antes del aporte.")
    check(kind == "aporte" and not pool.instructions.filter(period=number).exists()
          and not pool.movements.filter(cancelled=False).exists() and not pool.lots.exists() and pool.equity == 0,
          "El ensayo admite un aporte inicial antes de la primera operación del inversor.")
    return previous, rule.policy


def issue(pool, movement, previous, policy):
    from . import practice_carry
    if not isinstance(previous, TreasuryStatement):
        return practice_carry.issue(pool, movement, previous)
    pool.lots.create(wallet_id=movement.wallet_id, units=str(F(movement.value) / OPENING_NAV),
                     high_water=str(OPENING_NAV), fee_version_id=movement.fee_version_id, client_fee_id=movement.client_fee_id)
    movement.settled = True
    movement.save(update_fields=["settled"])
    pool.equity = movement.value
    pool.save(update_fields=["equity"])
    check(reconcile_wallet(movement.wallet_id)["ok"], "La reserva del aporte no cuadra.")
    PracticeOpening.objects.create(pool=pool, number=movement.period, prior=previous, movement=movement, policy=policy)


def verified(pool, number, external):
    rec = PracticeOpening.objects.select_related("prior__period", "movement__wallet__user", "movement__entry").get(pool=pool, number=number)
    prev, m = rec.prior, rec.movement
    check(prev.period.pool_id == pool.pk and prev.period.number + 1 == number and prev.period.approved_at and
          prev.closing == external and m.pool_id == pool.pk and m.period == number and m.kind == "aporte" and m.settled and
          m.entry_id and not m.cancelled and not m.reversal_id and abs(m.entry.amount) == m.value and
          m.entry.wallet_id == m.wallet_id and pool.equity == m.value and pool.lots.count() == 1 and
          pool.lots.get().wallet_id == m.wallet_id and F(pool.lots.get().units) * OPENING_NAV == F(m.value) and
          rec.policy in POLICIES, "La apertura del proveedor, la reserva o la titularidad cambió.")
    return rec


def distribute(pool, number, raw, opening, opened_at):
    rec = verified(pool, number, opening)
    m, prev = rec.movement, rec.prior
    check(rec.created_at <= opened_at <= raw.as_of and raw.equity == raw.withdrawable_cash and raw.cash_on_hold == 0,
          "Falta una apertura previa a la ejecución o hay margen pendiente.")
    client, treasury = F(m.value), F(prev.closing)
    basis = client + treasury if rec.policy == "prorrata" else client
    result = F(raw.equity) - treasury
    client_pnl = result * client / basis
    treasury_pnl = result - client_pnl
    client_end, treasury_end = client + client_pnl, treasury + treasury_pnl
    check(client_end + treasury_end == F(raw.equity) + client, "El proveedor y la reserva no cuadran.")
    # Rational strings preserve every fractional cent; decimal text is for display only.
    return dict(mode=rec.policy, wallet_id=m.wallet_id, holder=m.wallet.user.username, membership=str(client/basis),
                ownership_pct=exact_display(100*client/basis), opening_entry=m.entry_id, opening_utc=rec.created_at.isoformat(),
                open_capital=format(m.value,".2f"), reserve=format(m.value,".2f"), previous_treasury=format(prev.closing,".4f"),
                prior_residual=format(prev.residual,".4f"), provider_result=format(raw.equity-opening,".4f"),
                provider_closing=format(raw.equity,".4f"), client_pnl=str(client_pnl), client_display=exact_display(client_pnl),
                client_end=str(client_end), client_posted=format(cents(client_end),".2f"), client_carry=str(client_end-F(cents(client_end))),
                treasury_pnl=str(treasury_pnl), treasury_display=exact_display(treasury_pnl),
                treasury_end=str(treasury_end), treasury_end_display=exact_display(treasury_end),
                treasury_carry=str(treasury_end-F(cents(treasury_end))))


@transaction.atomic
def select_rule(pool, actor, number, policy):
    from pamm_wallet import services
    from django.core.exceptions import PermissionDenied
    from django.utils import timezone
    if not services.ops(actor):
        raise PermissionDenied
    pool = services.locked_pool(pool.pk)
    from . import certification
    check(certification.adapter_path(pool) == ADAPTER and number == pool.next_period and policy in POLICIES,
          "Fondo, período o modalidad inválidos.")
    check(not pool.movements.filter(period=number, settled=True, cancelled=False).exists() and
          not pool.instructions.filter(period=number).exists() and not pool.periods.filter(number=number).exists(),
          "La participación del período ya está fijada.")
    PracticeRule.objects.update_or_create(pool=pool, number=number,
        defaults=dict(policy=policy, author=actor, selected_at=timezone.now()))
