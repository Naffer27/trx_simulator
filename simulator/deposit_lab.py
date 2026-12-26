"""Fiat rehearsal. Only the three deposit_lab models may be written from this module."""
import csv
import io
import re
import uuid
from decimal import Decimal as D

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .aml import COUNTRIES
from .deposit_lab_models import (DepositPolicy as Policy, DepositTrial as Trial,
                                 DepositEvent as Event, CURRENCIES, METHODS, MODES, ENTITIES)

CLIENTS = tuple(f'SIM-{n:02d}' for n in range(1, 21))
HEADER = ('evento', 'referencia', 'titular', 'moneda', 'importe', 'coste')
ZERO = D('0.00')
STEPS = {
    'waiting': [('authenticate', 'Autenticar · 3DS simulado'), ('decline', 'Rechazar'), ('expire', 'Caducar')],
    'verified': [('authorize', 'Autorizar'), ('decline', 'Rechazar'), ('expire', 'Caducar')],
    'authorized': [('capture', 'Capturar'), ('expire', 'Caducar')],
    'captured': [('settle', 'Liquidar y conciliar')],
    'credited': [('refund', 'Solicitar devolución total'), ('dispute', 'Abrir disputa')],
    'dispute': [('win', 'Disputa ganada'), ('lose', 'Confirmar contracargo')],
    'refund_pending': [('approve', 'Aprobar devolución'), ('cancel', 'Cancelar solicitud')],
    'review': [('refund', 'Solicitar devolución del ingreso en revisión')],
}
NEXT = dict(authenticate='verified', authorize='authorized', capture='captured', expire='expired',
            decline='declined', settle='credited', refund='refund_pending', approve='refunded',
            dispute='dispute', win='credited', lose='lost')


class LabError(ValueError):
    pass


def check(ok, message):
    if not ok:
        raise LabError(message)


def money(raw, allow_zero=False):
    text = str(raw)
    check(re.fullmatch(r'[0-9]{1,9}(?:\.[0-9]{1,2})?', text), 'Importe inválido. Usa punto y hasta dos decimales.')
    value = D(text)
    check(allow_zero or value > 0, 'El importe debe ser positivo.')
    return value.quantize(D('0.01'))


def route(country, method, currency, entity):
    check(entity in dict(ENTITIES), 'Entidad desconocida.')
    check(method in dict(METHODS) and currency in dict(CURRENCIES), 'Método o moneda desconocidos.')
    check(country in COUNTRIES or country == '', 'País desconocido.')
    return dict(entity=entity, country=country, method=method, currency=currency)


def log(key, actor, kind, outcome, row=None, delta=ZERO, **snapshot):
    if row:
        snapshot.update(status=row.status, currency=row.currency, amount=str(row.amount),
                        received=str(row.received), cost=str(row.cost), balance=str(row.balance),
                        spent=str(row.spent), shortfall=str(row.shortfall), ib_review=row.ib_review)
    Event.objects.create(key=key, trial=row.pk if row else None, actor=actor, kind=kind,
                         outcome=outcome, delta=delta, snapshot=snapshot)


@transaction.atomic
def policy(actor, country, method, currency, mode, maximum, daily, monthly, version, entity="MB"):
    keys = route(country, method, currency, entity)
    check(country and mode in dict(MODES), 'Selecciona un país y una decisión.')
    maximum, daily, monthly = map(money, (maximum, daily, monthly))
    check(maximum <= daily <= monthly, 'El máximo por operación debe caber en el diario y este en el mensual.')
    old = Policy.objects.select_for_update().filter(**keys).first()
    check(version == (old.version if old else 0), 'La regla cambió. Vuelve a cargar la ficha.')
    item = old or Policy(**keys)
    item.version, item.actor, item.mode = version+1, actor, mode
    item.maximum, item.daily, item.monthly = maximum, daily, monthly
    item.save()
    log(f'rule:{item.pk}:{item.version}', actor, 'rule',
        f'{entity} · {country} · {item.get_method_display()} · {currency} · {item.get_mode_display()} · v{item.version}',
        **keys, mode=mode, maximum=str(maximum), daily=str(daily), monthly=str(monthly), version=item.version)
    return item


@transaction.atomic
def request_trial(actor, token, client, country, method, currency, amount, entity="MB"):
    keys = route(country, method, currency, entity)
    check(client in CLIENTS and isinstance(token, uuid.UUID), 'Usa un cliente de prueba y una referencia de ensayo.')
    amount = money(amount)
    # Serialize for a shared customer/method/currency budget even when changing countries.
    rules = list(Policy.objects.select_for_update().filter(entity=entity, method=method, currency=currency).order_by('pk'))
    current = next((x for x in rules if x.country == country), None)
    record = dict(**keys, actor=actor, amount=amount, client=client)
    prior = Trial.objects.filter(pk=token).first()
    if prior:
        check(all(getattr(prior,k)==v for k,v in record.items()), 'Referencia usada con otros datos.')
        return prior
    reason = ''
    if not country or not current:
        reason = 'Falta confirmar el país o su regla.'
    elif current.mode != 'allow':
        reason = 'Canal pausado.' if current.mode == 'pause' else 'La regla exige revisión.'
    elif amount > current.maximum:
        reason = 'Supera el máximo por operación.'
    else:
        start = timezone.now().replace(hour=0,minute=0,second=0,microsecond=0)
        usage = Trial.objects.filter(admitted=True, entity=entity, method=method, client=client, currency=currency)
        for since, limit, label in [(start,current.daily,'diario'),(start.replace(day=1),current.monthly,'mensual')]:
            total = usage.filter(created__gte=since).aggregate(v=Sum('amount'))['v'] or ZERO
            if total + amount > limit:
                reason = 'Supera el tope '+label+'.'
                break
    row = Trial.objects.create(id=token, **record, version=current.version if current else 0,
                               status='review' if reason else 'waiting', reason=reason, admitted=not reason)
    log('order:'+token.hex,actor,'order',reason or 'Solicitud de ensayo admitida',row,version=row.version)
    return row


def actions(row):
    if not row.admitted or (row.status=='review' and not row.received):
        return []
    steps = list(STEPS.get(row.status, []))
    if row.status == 'credited' and row.method == 'card':
        if not row.spent and row.balance >= D('0.02'):
            steps.append(('use', 'Simular uso del 50 % del saldo'))
        if row.spent:
            steps = [pair for pair in steps if pair[0] != 'refund']
    if row.ib_review:
        steps.append(('ib', 'Registrar revisión IB de ensayo'))
    if row.method == 'wire':
        return [x for x in steps if x[0] in ('refund','approve','cancel','expire','ib')]
    if row.status in ('declined','expired'):
        steps.append(('late','Simular aviso tardío'))
    elif row.status in ('waiting','verified','authorized','captured'):
        steps.append(('return','Simular regreso de la página de pago'))
    return steps


@transaction.atomic
def advance(actor, pk, command, token, cost='0'):
    check(isinstance(token,uuid.UUID), 'Evento inválido.')
    row = Trial.objects.select_for_update().get(pk=pk)
    key = 'action:'+token.hex
    charge = money(cost,True) if command=='settle' else ZERO
    old = Event.objects.filter(key=key).first()
    if old:
        check(old.trial==row.pk and old.actor==actor and old.kind==command and
              old.snapshot.get('charge')==str(charge), 'Este evento ya tiene otros datos.')
        return row
    if row.method == 'card' and command in ('return', 'late'):
        check(row.admitted and (command == 'return' or row.status in ('declined','expired')), 'Aviso incompatible con la solicitud.')
        log(key, actor, command, 'Retorno del navegador sin abono' if command == 'return'
            else 'Aviso tardío ignorado. Revisar con el adquirente.', row, charge=str(charge))
        return row
    check(command in dict(actions(row)), 'Acción incompatible con el estado actual. Recarga la ficha.')
    before = row.balance
    result = NEXT.get(command)
    if command=='settle':
        check(charge<=row.amount,'El coste supera el importe.')
        row.received, row.cost, row.balance = row.amount, charge, row.amount
    if command=='use':
        row.spent=(row.balance/2).quantize(D('0.01'))
        row.balance-=row.spent
        result=row.status
    if command=='ib':
        row.ib_review=False
        result=row.status
    if command=='refund':
        row.requester=actor
    if command in ('approve','cancel'):
        if command=='approve':
            check(row.requester and actor!=row.requester,'Se requiere otro superadministrador para aprobar.')
            row.ib_review=bool(row.balance)
            row.balance=ZERO
        else:
            result='credited' if row.balance else 'review'
        row.requester=None
    if command=='lose':
        row.balance=ZERO
        row.shortfall=row.spent
        row.ib_review=True
    row.status=result
    row.save()
    outcome={'use':'Uso de saldo simulado','ib':'Revisión IB registrada','win':'Disputa ganada',
             'cancel':'Solicitud cancelada'}.get(command,row.get_status_display())
    log(key,actor,command,outcome,row,row.balance-before,charge=str(charge))
    return row


def parse_csv(text):
    check(0<len(text)<=32000,'Usa de 1 a 100 movimientos de ensayo.')
    try:
        lines=list(csv.reader(io.StringIO(text.strip()),strict=True))
    except csv.Error as exc:
        raise LabError('CSV inválido.') from exc
    check(2<=len(lines)<=101 and tuple(lines[0])==HEADER, 'Respeta la cabecera de ejemplo y el máximo de 100 filas.')
    for n,fields in enumerate(lines[1:],2):
        msg=f'Fila {n} inválida. Usa solo referencias y titulares de ensayo.'
        check(len(fields)==6,msg)
        event,ref,holder,currency,amount,cost = fields
        check(re.fullmatch(r'TEST-[A-F0-9]{8,32}',event) and re.fullmatch(r'SIM-[a-f0-9]{32}',ref),msg)
        check(holder in CLIENTS and currency in dict(CURRENCIES),msg)
        amount,cost=money(amount),money(cost,True)
        check(cost<=amount,msg)
        yield event,uuid.UUID(hex=ref[4:]),holder,currency,amount,cost


@transaction.atomic
def import_statement(actor,text):
    lines=list(parse_csv(text))
    ids={line[1] for line in lines}
    rows={r.pk:r for r in Trial.objects.select_for_update().filter(pk__in=ids,method='wire').order_by('pk')}
    counts=dict(credited=0,review=0,duplicate=0)
    for key,pk,holder,currency,amount,cost in lines:
        row=rows.get(pk)
        signature=[pk.hex,holder,currency,str(amount),str(cost)]
        past=Event.objects.filter(key=key).first()
        if past:
            check(past.snapshot.get('line')==signature,'Identificador repetido con otros datos. Lote descartado.')
            counts['duplicate']+=1
            continue
        if row is None:
            log(key,actor,'wire_review','Sin solicitud bancaria identificada.',line=signature)
            counts['review']+=1
            continue
        issue=''
        if row.status!='waiting' or not row.admitted:
            issue='Entrada adicional o fuera de plazo. Revisar por separado.'
        elif row.client!=holder:
            issue='Titular diferente.'
        elif row.currency!=currency:
            issue='Moneda diferente.'
        elif amount!=row.amount:
            issue='Importe inferior.' if amount<row.amount else 'Importe superior.'
        if row.status=='waiting':
            row.status='review' if issue else 'credited'
            row.reason=issue
            if row.currency==currency:
                row.received,row.cost=amount,cost
            if not issue:
                row.balance=amount
            row.save()
        log(key,actor,'wire_review' if issue else 'wire_match',issue or 'Ingreso conciliado',row,
            ZERO if issue else amount,line=signature)
        counts['review' if issue else 'credited']+=1
    return counts
