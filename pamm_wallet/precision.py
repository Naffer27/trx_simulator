"""Statement accounting for a segregated demo treasury before investor subscriptions."""
from decimal import Decimal, ROUND_HALF_UP
from .models import TreasuryStatement

CENT = Decimal("0.01")


def require_empty_pool(pool, number):
    if pool.equity or pool.lots.exists() or pool.movements.filter(cancelled=False, period__lte=number).exists():
        raise ValueError("Este corte es de tesorería previa a los aportes. Revisa la titularidad del capital.")


def opening_for(pool, number, external):
    require_empty_pool(pool, number)
    previous = TreasuryStatement.objects.filter(period__pool=pool, period__number__lt=number, period__approved_at__isnull=False).order_by("-period__number").first()
    if previous:
        if previous.closing != external or previous.period.number + 1 != number:
            raise ValueError("La apertura de tesorería no coincide con su último saldo exacto.")
    elif number != 1:
        raise ValueError("Falta el saldo de apertura de tesorería.")
    return external


def bridge(opening, raw):
    closing = raw.equity
    before = opening.quantize(CENT, rounding=ROUND_HALF_UP)
    after = closing.quantize(CENT, rounding=ROUND_HALF_UP)
    return dict(owner="Tesorería de pruebas", opening_exact=format(opening,"f"),
                provider_equity=format(closing,"f"), available_exact=format(raw.withdrawable_cash,"f"),
                posted_equity=format(after,"f"), exact_result=format(closing-opening,"f"),
                cent_result=format(after-before,"f"), residual=format(closing-after,"f"))
