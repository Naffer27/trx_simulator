"""Second pass over signed trial documents and actual postings. Never creates entries."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from fractions import Fraction

from django.core.exceptions import ObjectDoesNotExist
from simulator.models import BrokerLedger, WalletTransaction as Tx
from .ledger import reconcile_wallet
from simulator.pamm_demo import OPENING_NAV


class Mismatch(ValueError):
    pass


def check(ok, explanation):
    if not ok:
        raise Mismatch(explanation)


def cash(value):
    check(type(value) in (str, Decimal, int), "Formato de importe no válido.")
    amount = Decimal(value)
    check(amount.is_finite() and amount >= 0 and amount == amount.quantize(Decimal('.01')),
          "Importe negativo o con fracciones de centavo.")
    return amount


def match_entry(entry, wallet, amount, kind):
    if amount == 0:
        check(entry is None, "Hay un asiento para un importe nulo.")
    else:
        check(entry is not None and (entry.wallet_id, entry.amount, entry.tx_type) == (wallet, amount, kind),
              "El importe, el sentido o el destinatario del movimiento no coincide.")


def check_movements(period, report, moves, *, immediate=False):
    subscriptions = {row['movement']: row for row in report['subscriptions']}
    check(len(subscriptions) == len(report['subscriptions']), "Aporte duplicado en el cierre.")
    payments = report['payouts'].copy()
    deposits = withdrawn = Decimal(0)
    debits = defaultdict(Decimal)
    by_wallet = defaultdict(Decimal)
    for row in report['lots']:
        by_wallet[row['wallet']] += cash(row['redeemed'])
    for move in moves:
        check(move.pool_id == period.pool_id and move.period == period.number and move.settled
              and not move.cancelled and move.reversal_id is None, "Solicitud sin liquidar o devuelta.")
        if move.kind == 'aporte':
            if immediate:
                # A practice subscription debits the wallet and issues units BEFORE the cut.
                match_entry(move.entry, move.wallet_id, -move.value, Tx.TX_TRANSFER_OUT)
                continue
            item = subscriptions.pop(move.pk, None)
            check(item is not None and (item['wallet'], cash(item['cash'])) == (move.wallet_id, move.value)
                  and Fraction(item['units']) * Fraction(report['nav']) == Fraction(move.value),
                  "El aporte no corresponde a las unidades emitidas.")
            match_entry(move.entry, move.wallet_id, -move.value, Tx.TX_TRANSFER_OUT)
            deposits += move.value
        else:
            key = str(move.pk)
            check(move.kind == 'rescate' and key in payments, "Falta el rescate solicitado.")
            amount = cash(payments.pop(key))
            if move.redemption_quote:
                check(amount == cash(move.redemption_quote['net']), "El precio fijado al solicitar cambió.")
            match_entry(move.entry, move.wallet_id, amount, Tx.TX_TRANSFER_IN)
            debits[move.wallet_id] += amount
            withdrawn += amount
    check(not subscriptions and not payments, "Hay movimientos sin solicitud.")
    check(all(by_wallet[w] == debits[w] for w in by_wallet.keys() | debits.keys()),
          "El rescate se asignó a otra participación.")
    check((deposits, withdrawn) == (cash(report['deposits']), cash(report['withdrawals'])),
          "Los totales de aportes o rescates difieren del libro.")


def split_fees(pool, report, fee, share):
    """Reconstruct each accepted percentage pair, rounding once per cohort."""
    from ..models import TotalGainSplit
    rows = [row for row in report['lots'] if row.get('total_gain_split')]
    if not rows:
        check('total_gain_split' not in report, "Reparto sin condiciones aceptadas.")
        return (fee * share / 100).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    terms = {r.fee_version_id: (r.trader_percent, r.fee_version.percent)
             for r in TotalGainSplit.objects.filter(pool=pool, fee_version_id__in={
                 row['fee_version'] for row in rows}).select_related('fee_version')}
    groups = defaultdict(list)
    for row in rows:
        key = cash(row.get('gain_trader_percent', '50')), cash(row.get('fee_percent', '55'))
        check(terms.get(row['fee_version']) == key and key[0] <= key[1] <= 100
              and Fraction(row['fee_base']) >= 0, "El porcentaje aceptado no coincide.")
        groups[key].append(row)
    special = earned = Decimal(0)
    base = Fraction()
    for (rate, total), lots in groups.items():
        charged = sum(cash(r['fee']) for r in lots)
        eligible = sum(Fraction(r['fee_base']) for r in lots)
        target = Decimal(int(eligible * Fraction(rate) + Fraction(1, 2))) / 100
        earned += charged if rate == total else min(charged, target)
        special += charged
        base += eligible
    summary = report['total_gain_split']
    check(Fraction(summary['base']) == base and
          tuple(cash(summary[k]) for k in ('fee', 'trader', 'broker', 'legacy_fee')) ==
          (special, earned, special - earned, fee - special), "El reparto especial no cuadra.")
    return earned + ((fee - special) * share / 100).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)


def check_distribution(pool, period, report, moves):
    """Tie each realized gain to a different saved credit, never a redemption or a fee."""
    expected = defaultdict(Decimal)
    seen = set()
    for lot in report['lots']:
        wallet = str(lot['wallet'])
        gain = cash(lot['wallet_profit'])
        check(lot['lot'] not in seen and
              Fraction(cash(lot['net']) - cash(lot['redeemed']) - gain)
              == Fraction(lot['units']) * Fraction(report['nav']),
              "El abono no corresponde al valor retirado del lote.")
        seen.add(lot['lot'])
        expected[wallet] += gain
    check(set(report['investors']) == set(expected) and
          all(cash(report['investors'][w]['wallet_profit']) == v for w, v in expected.items()),
          "El recibo no coincide con el abono a cartera.")
    paid = {w: amount for w, amount in expected.items() if amount}
    ids = report['profit_entries']
    check({w: cash(v) for w, v in report['wallet_profits'].items()} == paid
          and cash(report['wallet_profit_total']) == sum(paid.values()) and set(ids) == set(paid),
          "Faltan abonos o el total distribuido a cartera difiere de los lotes.")
    other = {period.fee_entry_id, *(m.entry_id for m in moves)}
    check(all(type(v) is int and v > 0 for v in ids.values())
          and len(set(ids.values())) == len(ids) and not other.intersection(ids.values()),
          "Se reutilizó un asiento de cartera.")
    if 'profit_reference' in report:
        note = f"Ganancia PAMM · fondo {pool.pk} · cierre {period.pk}"
        check(note == report['profit_reference'] and
              set(Tx.objects.filter(note=note).values_list('pk', flat=True)) == set(ids.values()),
              "El libro incluye un abono adicional o falta uno del cierre.")
    else:
        # Existing statements used a human-readable note instead of the immutable pool and period IDs.
        note = f"Ganancia PAMM · {pool.name} · período {period.number}"
    entries = Tx.objects.in_bulk(ids.values())
    for holder, key in ids.items():
        entry = entries.get(key)
        match_entry(entry, int(holder), paid[holder], Tx.TX_TRANSFER_IN)
        check(entry.initiated_by_id == period.approved_by_id and not entry.deposit_id
              and not entry.internal_transfer_id and
              entry.note == note,
              "El asiento pertenece a otro cierre.")
        check(reconcile_wallet(int(holder))['ok'], "La cartera abonada no cuadra con su libro.")
    receipt = period.fictitious_execution
    if 'native_account' in receipt:
        from simulator.models import LedgerEntry
        check(pool.trading_account_id == receipt['native_account'], "La maestra de ensayo no coincide.")
        debits = list(LedgerEntry.objects.filter(account_id=pool.trading_account_id, meta__period=period.pk,
                      meta__source='pamm_settlement', meta__kind='investor_profits').values_list('event_type', 'amount'))
        check(debits == ([(LedgerEntry.EV_WITHDRAW, -sum(paid.values()))] if paid else []),
              "La salida de la maestra de ensayo no coincide con las carteras.")


def check_fees(pool, period, report):
    fee = cash(report['fee'])
    check(sum(cash(lot['fee']) for lot in report['lots']) == fee,
          "Las comisiones individuales no suman el total.")
    check(not any(cash(row['fee']) for row in report['lots'] if row['wallet'] == pool.master_id),
          "Se cargó una comisión al capital del propio gestor.")
    share = Decimal(100)
    if 'contract' in report and report['contract'] is None:
        check('total_gain_split' in report and cash(report['master_share']) == share
              and report['contract_master'] == pool.master_id, "Falta el contrato del gestor.")
    elif 'contract' in report:
        contract = pool.master_contracts.filter(pk=report['contract'], master_id=pool.master_id,
                                                from_period__lte=period.number).first()
        check(contract is not None and report['contract_master'] == pool.master_id
              and contract.share_percent == cash(report['master_share']), "El contrato del gestor no coincide.")
        share = contract.share_percent
    master = split_fees(pool, report, fee, share)
    broker = fee - master
    check((cash(report.get('master_fee', fee)), cash(report.get('broker_fee', 0))) == (master, broker),
          "El reparto no corresponde al contrato.")
    match_entry(period.fee_entry, pool.master_id, master, Tx.TX_TRANSFER_IN)
    entry = period.broker_fee_entry
    if broker:
        check(entry is not None and entry.revenue_type == BrokerLedger.REV_PAMM_SUCCESS_FEE
              and entry.amount == broker and entry.meta.get('pool') == pool.pk
              and entry.meta.get('period') == period.pk and entry.meta.get('contract') == report['contract'],
              "El ingreso del bróker no corresponde a este cierre.")
    else:
        check(entry is None, "El ingreso del bróker no estaba previsto.")


def balances(rows, *, opening=False):
    """Group by holder, accepted terms and high-water mark, allowing merged lots."""
    result = defaultdict(Fraction)
    for row in rows:
        units = Fraction(row['before' if opening else 'units'])
        if units:
            peak = Fraction(row['opening_high' if opening else 'high'])
            check(units > 0 and peak >= 0, "Participación o máximo no válido.")
            result[row['wallet'], row.get('fee_version'), row.get('client_fee'), peak] += units
    return dict(result)


def ending(report):
    return balances(report['lots'] + [dict(row, high=row.get('high', report['nav']))
                                      for row in report['subscriptions']])


def check_totals(period, report):
    gross, free = cash(report['gross']), cash(report['free_cash'])
    outflow = cash(report['fee']) + cash(report['withdrawals'])
    outflow += cash(report.get('wallet_profit_total', 0))
    equity = cash(report['equity'])
    check((period.gross, period.free_cash) == (gross, free) and outflow <= free <= gross,
          "El efectivo disponible o la valoración no coincide.")
    check(equity == gross - outflow + cash(report['deposits']),
          "El patrimonio de cierre no cuadra con los flujos.")
    check(sum(ending(report).values()) * Fraction(report['nav']) == Fraction(equity),
          "El valor de las unidades difiere del patrimonio.")
    if report.get('hwm_method') == 'investor' or 'wallet_profits' in report:
        receipts = report['investors']
        ownership = defaultdict(Fraction)
        fees = defaultdict(Decimal)
        peaks = defaultdict(Fraction)
        for row in report['lots'] + report['subscriptions']:
            holder = str(row['wallet'])
            ownership[holder] += Fraction(row['units']) * Fraction(report['nav'])
            peaks[holder] += Fraction(row['units']) * Fraction(row.get('high', report['nav']))
            fees[holder] += cash(row.get('fee', 0))
        check(set(receipts) == set(ownership), "Faltan recibos individuales.")
        for holder, item in receipts.items():
            check(abs(ownership[holder] - Fraction(cash(item['value']))) < Fraction(1, 100)
                  and fees[holder] == cash(item['fee']) and peaks[holder] == Fraction(item['peak']),
                  "La participación, el máximo o la comisión del inversor no coincide.")
        for field, expected in [('gross', gross), ('value', equity), ('fee', cash(report['fee']))]:
            check(sum(cash(receipt[field]) for receipt in receipts.values()) == expected,
                  "Los recibos individuales difieren del total del fondo.")


def verify_posting(pool, period, moves):
    report = period.statement
    check(period.pool_id == pool.pk and period.approved_at and not period.withdrawn_at
          and period.prepared_by_id != period.approved_by_id and period.approved_by_id,
          "Se requieren dos firmas distintas.")
    check(not any(k in report for k in ('profit_entries', 'wallet_profits', 'wallet_profit_total')),
          "Un reparto a cartera requiere el cierre diario.")
    check_totals(period, report)
    check_movements(period, report, moves, immediate="allocation" in period.fictitious_execution)
    check_fees(pool, period, report)


def verify_daily(pool, period, moves):
    """Validate the dedicated, non-interactive actor separately from manual approvals."""
    receipt = period.fictitious_execution
    actor = period.approved_by
    check(period.pool_id == pool.pk and period.approved_at and not period.withdrawn_at and actor
          and period.prepared_by_id == actor.pk and actor.username == "pamm-cierre-automatico"
          and not actor.is_active and not actor.is_staff and not actor.has_usable_password()
          and receipt.get('source') == 'daily_demo' and receipt.get('account') == pool.execution_account
          and period.valuation_ref == f"daily-demo:{pool.pk}:{period.number}",
          "El actor o la referencia del cierre automático no coincide.")
    report = period.statement
    check_totals(period, report)
    check_movements(period, report, moves, immediate=True)
    check_fees(pool, period, report)
    if any(k in report for k in ('profit_entries', 'wallet_profits', 'wallet_profit_total')) or 'open_lots' in receipt:
        check_distribution(pool, period, report, moves)
    fills = list(pool.instructions.filter(period=period.number).values_list("terminalfill__pk", flat=True))
    check(None not in fills and sorted(fills) == sorted(receipt['fills']),
          "Las ejecuciones del día no coinciden con el extracto.")


def check_instant_units(previous, current, moves):
    """Shares bought during a session enter at the NAV at purchase, before the cut."""
    issued = defaultdict(Fraction)
    for key in current.keys() | previous.keys():
        delta = current.get(key, 0) - previous.get(key, 0)
        check(delta >= 0, "Faltan unidades al abrir el período.")
        if delta:
            issued[key[:3]] += delta * key[3]
    deposits = defaultdict(Fraction)
    for move in moves:
        if move.kind == 'aporte':
            deposits[move.wallet_id, move.fee_version_id, move.client_fee_id] += Fraction(move.value)
    check(issued == deposits, "Los aportes inmediatos no coinciden con las unidades al precio de entrada.")


def inspect_close(pool, period):
    """Read a signed manual cut, its predecessor and its linked wallet entries."""
    from ..services import local_only
    local_only()
    if not isinstance(period.statement, dict) or not isinstance(period.fictitious_execution, dict):
        return 'error', 'El cierre no contiene un extracto válido.'
    daily = period.fictitious_execution.get('source') == 'daily_demo'
    try:
        moves = list(pool.movements.filter(period=period.number, cancelled=False).select_related('entry'))
        if daily:
            verify_daily(pool, period, moves)
        else:
            verify_posting(pool, period, moves)
        report = period.statement
        previous = (pool.periods.get(number=period.number - 1, approved_at__isnull=False).statement
                    if period.number > 1 else None)
        opening = cash(previous['equity']) if previous else Decimal(0)
        carried = ending(previous) if previous else {}
        if daily:
            current = balances(report['lots'], opening=True)
            check_instant_units(carried, current, moves)
            carried = current
            opening += sum(m.value for m in moves if m.kind == 'aporte')
        elif 'allocation' in period.fictitious_execution:
            nav = Fraction(previous['nav']) if opening else OPENING_NAV
            for move in moves:
                if move.kind == 'aporte':
                    key = move.wallet_id, move.fee_version_id, move.client_fee_id, nav
                    carried[key] = carried.get(key, 0) + Fraction(move.value) / nav
                    opening += move.value
        check(opening == cash(report['opening']) and carried == balances(report['lots'], opening=True),
              "La apertura no coincide con los aportes, unidades y máximos del cierre anterior.")
        if pool.next_period == period.number + 1:
            lots = [dict(wallet=lot.wallet_id, units=lot.units, high=lot.high_water,
                         fee_version=lot.fee_version_id, client_fee=lot.client_fee_id) for lot in pool.lots.all()]
            added = list(pool.movements.filter(period=pool.next_period, kind="aporte", settled=True, cancelled=False))
            check_instant_units(ending(report), balances(lots), added)
            check(pool.equity == cash(report['equity']) + sum(m.value for m in added),
                  "El patrimonio vigente no coincide con el último cierre.")
        holders = {pool.master_id, *(m.wallet_id for m in moves), *(r['wallet'] for r in report['lots'])}
        check(all(reconcile_wallet(w)['ok'] for w in holders), "Una cartera no cuadra con sus movimientos.")
    except Mismatch as exc:
        return 'error', str(exc)
    except (KeyError, AttributeError, TypeError, ValueError, InvalidOperation, ZeroDivisionError, ObjectDoesNotExist):
        return 'error', 'Faltan datos válidos para confirmar el cierre.'
    if daily:
        return 'ok', 'Cierre diario automático. Ejecuciones, participaciones, comisiones y asientos conciliados.'
    return 'ok', 'Importes, participaciones, comisiones y asientos conciliados.'
