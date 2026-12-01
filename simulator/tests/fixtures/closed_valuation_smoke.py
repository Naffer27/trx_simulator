import django, hashlib, json, math
django.setup()
from django.db import connection, transaction
from django.template.loader import get_template
from market_data.contracts import OrderPolicy
from market_data.sessions.service import evaluate_market_session_for_symbol
from simulator.closed_market_valuation import value_positions
from simulator.broker_exposure import calculate_broker_exposure, REAL_MONEY_ACCOUNT_TYPES
from simulator.models import (TradingAccount, Position, Trade, PendingOrder,
    LedgerEntry, BrokerLedger, Wallet, WalletTransaction, Deposit, WithdrawalRequest,
    LastKnownMarketPrice)

MODELS = (TradingAccount, Position, Trade, PendingOrder, LedgerEntry, BrokerLedger,
          Wallet, WalletTransaction, Deposit, WithdrawalRequest, LastKnownMarketPrice)
def fingerprint():
    return {m.__name__: hashlib.sha256(json.dumps(list(m.objects.order_by('pk').values()),
        default=str, sort_keys=True).encode()).hexdigest() for m in MODELS}

with transaction.atomic():
    if connection.vendor == 'postgresql':
        with connection.cursor() as c:
            c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
    before = fingerprint()
    ids = set(Position.objects.filter(symbol='EUR/JPY').values_list('account_id', flat=True))
    assert ids, 'No representative EUR/JPY position; no automatic deployment.'
    for account in TradingAccount.objects.filter(pk__in=ids):
        positions = list(Position.objects.filter(account=account))
        assert evaluate_market_session_for_symbol('EUR/JPY').order_policy == OrderPolicy.MARKET_CLOSED
        mark = value_positions(account, positions)
        assert mark['valuation_indicative'] and mark['valuation_available']
        assert mark['balance'] == float(account.balance)
        assert {'EUR/JPY','USD/JPY'} <= {q['symbol'] for q in mark['valuation_marks']}
        assert all(math.isfinite(mark[k]) for k in ('equity','pnl_unreal','margin_used','free_margin'))
        print('MONEY: lectura cuenta', account.pk, json.dumps(mark, ensure_ascii=False))
    real = calculate_broker_exposure(risk_scope='real')
    demo = calculate_broker_exposure(risk_scope='demo')
    assert real.open_position_count == Position.objects.filter(account__account_type__in=REAL_MONEY_ACCOUNT_TYPES).count()
    assert demo.open_position_count == Position.objects.filter(account__account_type='DEMO').count()
    assert not set(real.by_account) & set(demo.by_account)
    assert 'EUR/JPY' in real.market_closed_frozen_symbols
    print('MONEY: cobertura real:', real.unpriced_position_count, 'posiciones sin valorar; demo y real separados.')
    assert real.unpriced_position_count == 0
    for name in ('simulator/home.html','simulator/trade/desktop_v2.html','simulator/trade/mobile.html'):
        get_template(name)
    assert before == fingerprint(), 'Financial rows changed during read-only smoke.'
    print('MONEY: READ ONLY OK; 11 conjuntos financieros y de precios sin cambios; plantillas validas.')
