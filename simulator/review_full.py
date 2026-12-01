"""Allowlisted, aggregate reads for the expanded review room.

Never call Ops: its original view writes Redis peaks and includes client rows,
free-form audit details, internal errors, and administrative links.
"""
from datetime import timedelta
from django.conf import settings
from django.db import connection
from django.utils import timezone

from .investor_review import review_metrics
from .models import (SupportTicket, KYCProfile, WithdrawalRequest, TradingAccount,
                     Position, BrokerEquitySnapshot, AuditLog)
from .reporting_scope import scope_accounts


def system_health():
    result = {'database': 'No disponible', 'queue': None, 'connections': None,
              'cache': 'No disponible'}
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            if cursor.fetchone() == (1,):
                result['database'] = 'Disponible'
    except Exception:
        pass
    url = getattr(settings, 'REDIS_URL', '')
    if url:
        try:
            import redis
            with redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1) as client:
                if client.ping():
                    result['cache'] = 'Disponible'
                    result['queue'] = max(0, client.llen('celery'))
                    result['connections'] = max(0, int(client.get('trx:metrics:ws_connections') or 0))
        except Exception:
            pass  # Never send exception messages, hosts, credentials or raw task failures.
    return result


def ops_aggregates():
    now = timezone.now()
    withdrawals = WithdrawalRequest.objects.filter(status__in=['pending', 'processing'])
    real_accounts = scope_accounts(TradingAccount.objects.all(), 'real')
    positions = Position.objects.filter(account_id__in=real_accounts.values('pk'))
    return {
        'as_of': now,
        'support_pending': SupportTicket.objects.filter(status__in=['open', 'pending', 'pending_support', 'pending_customer', 'escalated']).count(),
        'kyc_pending': KYCProfile.objects.filter(status=KYCProfile.STATUS_PENDING).count(),
        'withdrawals_pending': withdrawals.count(),
        'withdrawals_stuck': withdrawals.filter(created_at__lte=now-timedelta(hours=48)).count(),
        'real_accounts': real_accounts.count(), 'open_positions': positions.count(),
        'last_snapshot_at': BrokerEquitySnapshot.objects.order_by('-taken_at').values_list('taken_at', flat=True).first(),
        'health': system_health(),
        'audit_events_24h': AuditLog.objects.filter(created_at__gte=now-timedelta(hours=24)).count(),
        'auth_events_24h': AuditLog.objects.filter(created_at__gte=now-timedelta(hours=24), event_type__startswith='auth.').count(),
    }


def full_metrics():
    # Keep the established global cohort. No user, IB or date selectors reach SQL.
    return review_metrics()
