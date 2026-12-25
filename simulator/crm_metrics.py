"""Owner CRM reporting. Queries only; no pricing, ledger writers or provider calls.

The period selects a registration cohort. Outcomes are observed through ``now``.
DEMO is an explicit activity scope, never a source of real deposits or earnings.
"""
from collections import defaultdict
from datetime import timedelta, timezone as dt_timezone
from decimal import Decimal
from statistics import median

from django.db.models import F, Sum
from django.utils import timezone

from .luma_models import LumaQuote
from .models import (
    BrokerLedger, Deposit, IBNetworkLink, KYCProfile, LotExecutionEvent,
    Position, Referral, ReferralAttribution, Trade, TraderScore,
    TradingAccount, WalletTransaction,
)
from .reporting_scope import scope_accounts, scope_ledger

PERIODS = {'month': 'Este mes', '7d': 'Últimos 7 días', '30d': 'Últimos 30 días', '90d': 'Últimos 90 días', 'all': 'Todo el historial'}
SOURCES = {'all': 'Todas', 'ib': 'IB / Sub-IB', 'unknown': 'Sin información'}
SCOPES = {'real': 'Cuentas reales', 'demo': 'Solo DEMO'}
ZERO = Decimal('0')


def percent(numerator, denominator):
    return round(100 * numerator / denominator, 1) if denominator else None


def month_start(value):
    return value.astimezone(dt_timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_after(value, offset):
    index = value.year * 12 + value.month - 1 + offset
    return value.replace(year=index // 12, month=index % 12 + 1)


def confirmed_deposits(user_ids, now):
    """One event per provider record; never count an internal wallet transfer.

    Luma's CREDITED state is checked against its unique wallet credit. Historical
    provider rows use their existing credited gate and actual confirmed amount.
    A legacy row linked to the very same Luma wallet entry is not counted twice.
    """
    events = defaultdict(list)
    luma = LumaQuote.objects.filter(
        user_id__in=user_ids, status='CREDITED', credited_at__lte=now,
        wallet_transaction__tx_type=WalletTransaction.TX_DEPOSIT,
        wallet_transaction__wallet__user_id=F('user_id'),
        wallet_transaction__amount=F('credit_usd'),
    )
    linked_legacy = set()
    for row in luma.values('user_id', 'credited_at', 'credit_usd', 'wallet_transaction__deposit_id'):
        events[row['user_id']].append((row['credited_at'], row['credit_usd'], 'Luma'))
        if row['wallet_transaction__deposit_id']:
            linked_legacy.add(row['wallet_transaction__deposit_id'])
    legacy = Deposit.objects.filter(
        user_id__in=user_ids, credited=True, credited_at__lte=now,
        challenge_product__isnull=True,
    ).exclude(pk__in=linked_legacy)
    for row in legacy.values('user_id', 'credited_at', 'confirmed_amount_usd', 'amount_usd'):
        amount = row['confirmed_amount_usd'] if row['confirmed_amount_usd'] is not None else row['amount_usd']
        if amount > 0:
            events[row['user_id']].append((row['credited_at'], amount, 'Histórico'))
    for items in events.values():
        items.sort(key=lambda item: item[0])
    return events


def build_metrics(*, period='month', source='all', ib='', account_scope='real', now=None):
    now = now or timezone.now()
    if period not in PERIODS or source not in SOURCES or account_scope not in SCOPES:
        raise ValueError('Filtro no válido.')
    referrals = list(Referral.objects.order_by('user__username').values('id', 'user__username'))
    if ib and (not str(ib).isdigit() or int(ib) not in {r['id'] for r in referrals}):
        raise ValueError('IB no válido.')
    start = {'month': month_start(now), '7d': now - timedelta(days=7), '30d': now - timedelta(days=30),
             '90d': now - timedelta(days=90), 'all': None}[period]
    from .onboarding import customers_at
    users = customers_at(now)
    if start:
        users = users.filter(date_joined__gte=start)
    if source == 'ib':
        users = users.filter(referral_attribution__isnull=False)
    elif source == 'unknown':
        users = users.filter(referral_attribution__isnull=True)
    if ib:
        users = users.filter(referral_attribution__referral_id=int(ib))
    if account_scope == 'demo':
        users = users.filter(pk__in=TradingAccount.objects.filter(account_type='DEMO').values('user_id'))
    joined = dict(users.values_list('id', 'date_joined'))
    user_ids = list(joined)
    accounts = scope_accounts(TradingAccount.objects.filter(user_id__in=user_ids), account_scope)
    account_ids = accounts.values('pk')
    deposits = confirmed_deposits(user_ids, now) if account_scope == 'real' else {}
    first = {uid: rows[0][0] for uid, rows in deposits.items()}
    activity = defaultdict(set)
    for uid, rows in deposits.items():
        activity[uid].update(item[0] for item in rows)
    # Opening and closing activity are both retained, including historical fills.
    for model, date_field in ((LotExecutionEvent, 'created_at'), (Trade, 'opened_at'),
                              (Trade, 'closed_at'), (Position, 'opened_at')):
        rows = model.objects.filter(account_id__in=account_ids, **{date_field + '__lte': now})
        for uid, date in rows.values_list('account__user_id', date_field):
            activity[uid].add(date)
    kyc = {row['user_id']: row for row in KYCProfile.objects.filter(user_id__in=user_ids).values(
        'user_id', 'status', 'submitted_at', 'reviewed_at')}
    attributed = dict(ReferralAttribution.objects.filter(referred_user_id__in=user_ids).values_list('referred_user_id', 'referral_id'))
    sub_ibs = set(IBNetworkLink.objects.values_list('child_id', flat=True))
    ib_names = {row['id']: row['user__username'] for row in referrals}
    ledger = scope_ledger(BrokerLedger.objects.filter(created_at__lte=now), account_scope).filter(
        source_account__user_id__in=user_ids).exclude(revenue_type=BrokerLedger.REV_ADJUSTMENT)
    result_by_user = dict(ledger.values('source_account__user_id').annotate(total=Sum('amount')).values_list('source_account__user_id', 'total'))

    def retention(ids):
        # Fixed day-30..59 window; incomplete windows never count as failures.
        eligible = [u for u in ids if u in first and first[u] + timedelta(days=60) <= now]
        retained = sum(any(first[u] + timedelta(days=30) <= t < first[u] + timedelta(days=60)
                           for t in activity[u]) for u in eligible)
        return percent(retained, len(eligible)), len(eligible)

    def summarize(ids):
        funded = [u for u in ids if u in first]
        amounts = [entry[1] for u in ids for entry in deposits.get(u, [])]
        r30, mature = retention(ids)
        return {'registrations': len(ids), 'ftd': len(funded) if account_scope == 'real' else None,
                'conversion': percent(len(funded), len(ids)) if account_scope == 'real' else None,
                'deposit_average': sum(amounts, ZERO) / len(amounts) if amounts else None,
                'ltv': sum((result_by_user.get(u, ZERO) for u in ids), ZERO) / len(ids)
                       if ids and account_scope == 'real' else None,
                'retention': r30, 'mature': mature}

    totals = summarize(user_ids)
    delays = [(first[u] - joined[u]).total_seconds() / 86400 for u in first if first[u] >= joined[u]]
    totals['days_to_ftd'] = round(median(delays), 1) if delays else None
    mature_funded = [u for u in first if first[u] + timedelta(days=30) <= now]
    totals['churn'] = percent(sum(max(activity[u]) < now - timedelta(days=30) for u in mature_funded), len(mature_funded))
    totals['deposits_total'] = sum((e[1] for entries in deposits.values() for e in entries), ZERO)

    groups = defaultdict(list)
    for uid in user_ids:
        groups[attributed.get(uid)].append(uid)
    sources = []
    for ref_id, ids in groups.items():
        label = ('Sub-IB' if ref_id in sub_ibs else 'IB') + ' · ' + ib_names[ref_id] if ref_id else 'Sin información'
        sources.append({'label': label, **summarize(ids)})
    sources.sort(key=lambda row: (-row['registrations'], row['label']))

    stages = [('Registro', len(user_ids)),
              ('KYC enviado', sum(bool(k['submitted_at'] and k['submitted_at'] <= now) for k in kyc.values())),
              ('KYC aprobado', sum(k['status'] == KYCProfile.STATUS_APPROVED for k in kyc.values())),
              ('Primer depósito', len(first) if account_scope == 'real' else None),
              ('Redepósito', sum(len(items) >= 2 for items in deposits.values()) if account_scope == 'real' else None)]
    funnel = [{'label': label, 'count': n, 'percentage': percent(n, len(user_ids)) if n is not None else None,
               'width': percent(n, len(user_ids)) or 0 if n is not None else 0} for label, n in stages]

    current_quotes = LumaQuote.objects.filter(user_id__in=user_ids, created_at__lte=now)
    pending_review = current_quotes.filter(status='REVIEW').count() if account_scope == 'real' else None
    waiting = current_quotes.filter(status__in=['WAITING', 'REQUESTING', 'QUOTED'],
                                     created_at__lte=now - timedelta(hours=24)).count() if account_scope == 'real' else None
    alerts = [
        {'title': 'Riesgo de inactividad', 'detail': 'Clientes con depósito, sin actividad en 14 días',
         'count': sum(max(activity[u]) < now - timedelta(days=14) for u in first), 'tone': 'amber'},
        {'title': 'Depósitos Luma en revisión', 'detail': 'Estado REVIEW; requieren revisar el registro', 'count': pending_review, 'tone': 'red'},
        {'title': 'Solicitudes Luma pendientes', 'detail': 'Más de 24 h; no demuestra que el cliente haya pagado', 'count': waiting, 'tone': 'amber'},
        {'title': 'KYC pendientes', 'detail': 'Más de 48 horas sin revisar',
         'count': sum(k['status'] == KYCProfile.STATUS_PENDING and bool(k['submitted_at']) and k['submitted_at'] <= now-timedelta(hours=48) for k in kyc.values()), 'tone': 'amber'},
        {'title': 'Registrados sin depositar', 'detail': 'Más de 7 días desde el registro',
         'count': sum(u not in first and joined[u] <= now-timedelta(days=7) for u in user_ids) if account_scope == 'real' else None, 'tone': 'neutral'},
    ]
    cohort_groups = defaultdict(list)
    for uid, date in first.items():
        cohort_groups[month_start(date)].append(uid)
    cohorts = []
    for month in sorted(cohort_groups, reverse=True)[:6]:
        ids = cohort_groups[month]
        cells = []
        for offset in range(4):
            begin, end = month_after(month, offset), month_after(month, offset + 1)
            value = percent(sum(any(begin <= t < end for t in activity[u]) for u in ids), len(ids)) if end <= now or offset == 0 else None
            cells.append({'value': value, 'pending': end > now and offset > 0,
                          'tone': 'strong' if value is not None and value >= 75 else 'medium' if value is not None and value >= 25 else 'soft'})
        cohorts.append({'month': month, 'count': len(ids), 'cells': cells})
    class_names = [('NORMAL', 'Normal'), ('CONSISTENT', 'Consistente'), ('ELITE', 'Élite'), ('SCALPER', 'Scalper'),
                   ('RISKY', 'Riesgoso'), ('GAMBLER', 'Apostador'), ('MARTINGALE', 'Martingala'), ('TOXIC', 'Tóxico')]
    counts = defaultdict(int)
    for code in TraderScore.objects.filter(account_id__in=account_ids).values_list('trader_class', flat=True):
        counts[code] += 1
    unclassified = accounts.count() - sum(counts.values())
    breakdown = dict(ledger.values('revenue_type').annotate(total=Sum('amount')).values_list('revenue_type', 'total')) if account_scope == 'real' else {}
    lots = LotExecutionEvent.objects.filter(account_id__in=account_ids, created_at__lte=now).aggregate(total=Sum('qty'))['total']
    from .ops_book_flow import report_liquidity
    return {'liquidity': report_liquidity(account_ids, now),
            'period': period, 'source': source, 'ib': str(ib), 'account_scope': account_scope,
            'periods': PERIODS, 'source_options': SOURCES, 'scopes': SCOPES,
            'ib_options': referrals, 'now': now, 'start': start, 'totals': totals,
            'funnel': funnel, 'alerts': alerts, 'sources': sources, 'cohorts': cohorts,
            'classes': [{'label': label, 'count': counts[code]} for code, label in class_names],
            'unclassified': unclassified, 'commission': breakdown.get('COMMISSION', ZERO),
            'spread': breakdown.get('SPREAD', ZERO), 'counterparty': breakdown.get('COUNTERPARTY_PNL', ZERO),
            'lots': lots or ZERO, 'is_demo': account_scope == 'demo'}
