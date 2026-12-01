"""Read-only company aggregates. Explicit allowlist; no client rows or identifiers."""
from .crm_metrics import build_metrics


TOTAL_KEYS = ('registrations', 'ftd', 'conversion', 'days_to_ftd', 'ltv',
              'retention', 'mature', 'churn', 'deposits_total')


def review_metrics():
    # One fixed cohort prevents filtering down to identifiable individuals.
    data = build_metrics(period='all', account_scope='real')
    result = {
        'as_of': data['now'],
        'totals': {key: data['totals'][key] for key in TOTAL_KEYS},
        'funnel': [{key: row[key] for key in ('label', 'count', 'percentage', 'width')}
                   for row in data['funnel']],
        'alerts': [{key: row[key] for key in ('title', 'detail', 'count', 'tone')}
                   for row in data['alerts']],
        'commission': data['commission'], 'spread': data['spread'],
        'counterparty': data['counterparty'], 'lots': data['lots'],
    }
    # Product copy is independent of internal provider state names.
    result['alerts'][1]['detail'] = 'Solicitudes que requieren revisión'
    return result
