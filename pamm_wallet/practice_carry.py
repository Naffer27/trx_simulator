"""Continue a signed mixed Practice statement, preserving each owner's fraction of a cent."""
from collections import defaultdict
from decimal import Decimal
from fractions import Fraction

from simulator.wallet_ledger import reconcile_wallet
from .allocation import cents, check, exact_display
from .models import PracticeRule


def prior_statement(pool, number):
    return pool.periods.filter(number=number - 1, approved_at__isnull=False,
                               fictitious_execution__allocation__isnull=False).first()


def holders(receipt):
    if "holders" in receipt:
        return receipt["holders"]
    return [receipt] if "wallet_id" in receipt else []


def issue(pool, movement, previous):
    nav = Fraction(previous.statement["nav"])
    check(nav > 0, "El último valor por unidad debe ser positivo.")
    pool.lots.create(wallet_id=movement.wallet_id, units=str(Fraction(movement.value) / nav),
                     high_water=str(nav), fee_version_id=movement.fee_version_id, client_fee_id=movement.client_fee_id)
    movement.settled = True
    movement.save(update_fields=["settled"])
    pool.equity += movement.value
    pool.save(update_fields=["equity"])
    check(reconcile_wallet(movement.wallet_id)["ok"], "El aporte no concilia con la billetera.")


def closing_balances(receipt, book):
    """Subtract cash actually posted. Keep a fully exited holder's sub-cent residual off risk."""
    capital = {row["wallet_id"]: Fraction(row["client_end"]) for row in holders(receipt)}
    inactive = {int(wallet): Fraction(value) for wallet, value in receipt.get("inactive_residuals", {}).items()}
    quantities = defaultdict(Fraction)
    for lot in book["lots"]:
        wallet = lot["wallet"]
        capital[wallet] -= Fraction(lot["fee"]) + Fraction(lot["redeemed"])
        quantities[wallet] += Fraction(lot["units"])
    for wallet in list(quantities):
        if not quantities[wallet]:
            residual = capital.pop(wallet)
            check(abs(residual) < Fraction(1, 100), "La liquidación a centavos requiere conciliación por titular.")
            if residual:
                inactive[wallet] = inactive.get(wallet, Fraction()) + residual
            del quantities[wallet]
    reserve = Fraction(receipt["reserve"]) - Fraction(book["fee"]) - Fraction(book["withdrawals"])
    check(sum(capital.values()) + sum(inactive.values()) + Fraction(receipt["treasury_end"])
          == Fraction(receipt["provider_closing"]) + reserve, "No cuadra la salida con la reserva del portal.")
    return capital, quantities, reserve, inactive


def redemption_receipt(receipt, book):
    _, _, reserve, inactive = closing_balances(receipt, book)
    check(reserve >= 0, "La reserva disponible en el portal no cubre los rescates y la comisión.")
    return dict(reserve_after=format(cents(reserve), ".2f"),
                inactive_residuals={str(w): str(v) for w, v in inactive.items() if v})


def opening(pool, number, external):
    previous = prior_statement(pool, number)
    check(previous is not None, "Falta el reparto firmado anterior.")
    rule = PracticeRule.objects.filter(pool=pool, number=number).first()
    check(rule and rule.policy in ("prorrata", "solo-inversor"), "Selecciona en Ops la modalidad del nuevo período.")
    cut = previous.fictitious_execution
    rec = cut["allocation"]
    book = previous.statement
    check(cut["account"] == pool.execution_account and Decimal(rec["provider_closing"]) == external,
          "La apertura de OANDA no coincide con el último extracto firmado.")
    clients, quantities, reserve, inactive = closing_balances(rec, book)
    treasury = Fraction(rec["treasury_end"])
    entries = []
    funded = Decimal(0)
    nav = Fraction(book["nav"])
    for m in pool.movements.filter(period=number, cancelled=False).select_related("entry").order_by("pk"):
        if m.kind == "rescate":
            check(not m.settled and not m.redemption_quote and not m.entry_id and m.accepted_at,
                  "El rescate de OANDA debe estar pendiente de valoración al cierre.")
            continue
        check(m.kind == "aporte" and m.settled and m.accepted_at and m.entry_id and not m.reversal_id and
              m.entry.wallet_id == m.wallet_id and m.entry.amount == -m.value and reconcile_wallet(m.wallet_id)["ok"],
              "Hay un movimiento sin conciliar en la apertura de OANDA.")
        clients[m.wallet_id] = clients.get(m.wallet_id, Fraction()) + Fraction(m.value)
        quantities[m.wallet_id] += Fraction(m.value) / nav
        funded += m.value
        entries.append((m.entry_id, m.accepted_at))
    actual = defaultdict(Fraction)
    names = {}
    for lot in pool.lots.select_related("wallet__user"):
        actual[lot.wallet_id] += Fraction(lot.units)
        names[lot.wallet_id] = lot.wallet.user.username
    check(actual == quantities and set(actual) == set(clients) and all(v > 0 for v in clients.values()) and
          pool.equity == Decimal(book["equity"]) + funded, "Las unidades o el capital de apertura cambiaron.")
    return clients, names, treasury, reserve + Fraction(funded), entries, rule, inactive


def split(pool, number, raw, external, first_fill):
    clients, names, treasury, reserve, entries, rule, inactive = opening(pool, number, external)
    check(all(when <= first_fill for _, when in entries) and rule.selected_at <= first_fill <= raw.as_of and
          raw.equity == raw.withdrawable_cash and raw.cash_on_hold == 0,
          "El aporte y la modalidad deben preceder a la ejecución y la cuenta debe estar plana.")
    total = sum(clients.values())
    basis = total + treasury if rule.policy == "prorrata" else total
    check(basis > 0 and treasury >= 0, "Capital participativo insuficiente.")
    change = Fraction(raw.equity - external)
    rows = []
    for wallet, capital in sorted(clients.items()):
        share = capital / basis
        pnl = change * share
        end = capital + pnl
        check(end >= 0, "Capital de inversor negativo.")
        rows.append(dict(wallet_id=wallet, holder=names[wallet], opening_exact=str(capital),
                         membership=str(share), ownership_pct=exact_display(100 * share),
                         client_pnl=str(pnl), client_display=exact_display(pnl), client_end=str(end)))
    investor_result = sum(Fraction(r["client_pnl"]) for r in rows)
    treasury_pnl = change - investor_result
    treasury_end = treasury + treasury_pnl
    gross = total + investor_result
    check(treasury_end >= 0 and gross + sum(inactive.values()) + treasury_end == Fraction(raw.equity) + reserve,
          "El cierre no concilia con OANDA y las reservas.")
    receipt = dict(mode=rule.policy, holders=rows, opening_entries=[pk for pk, _ in entries],
                reserve=format(cents(reserve), ".2f"), provider_closing=str(raw.equity), provider_result=str(raw.equity-external),
                client_posted=format(cents(gross), ".2f"), treasury_opening=str(treasury),
                prior_residual=exact_display(treasury - Fraction(cents(treasury))),
                treasury_pnl=str(treasury_pnl), treasury_display=exact_display(treasury_pnl), treasury_end=str(treasury_end))
    if inactive:
        receipt["inactive_residuals"] = {str(w): str(v) for w, v in inactive.items() if v}
    return receipt
