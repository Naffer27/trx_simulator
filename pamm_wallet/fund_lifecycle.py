"""Eligibility checks for retiring a trader fund and ending a personal membership."""
from .models import FundAccessRequest, TerminalFill


def exit_blocker(pool, wallet):
    if pool.movements.filter(wallet=wallet, settled=False, cancelled=False).exists():
        return "Espera a que se liquiden tus aportes y rescates pendientes antes de salir."
    if pool.lots.filter(wallet=wallet).exclude(units="0").exists():
        return "Para salir, solicita el rescate total y espera a que se liquide."
    return ""


def retirement_blockers(pool):
    reasons = []
    if pool.access_requests.filter(status=FundAccessRequest.Status.PENDING).exists():
        reasons.append("Resuelve las solicitudes de acceso pendientes.")
    if pool.members.exclude(pk=pool.master_id).exists():
        reasons.append("Hay clientes con acceso. Cada uno debe liquidar su inversión y salir del fondo.")
    if pool.equity or pool.lots.exclude(units="0").exists():
        reasons.append("Quedan saldo o unidades en el fondo.")
    if pool.movements.filter(settled=False, cancelled=False).exists():
        reasons.append("Quedan aportes o rescates pendientes de liquidación.")
    if pool.periods.filter(approved_at__isnull=True, withdrawn_at__isnull=True).exists():
        reasons.append("Hay un cierre pendiente de resolución.")
    pending_orders = pool.instructions.exclude(status__in=("filled", "cancelled", "rejected"))
    open_positions = TerminalFill.objects.filter(ticket__pool=pool, rejected=False, closes__isnull=True, exit_fill__isnull=True)
    if (pending_orders.exists() or open_positions.exists()
            or pool.trialvenueorder_set.filter(completed_at__isnull=True).exists()
            or pool.instructions.filter(filled__gt=0, terminalfill__isnull=True).exists()):
        reasons.append("Quedan órdenes o posiciones de trading por conciliar.")
    return reasons
