"""Account-scoped gold permissions. Never changes the global registry."""
import os

from .demo_terms import has_demo_catalogue


def gold_demo_allowed(account_id, account_type, currency='USD', allowed_symbols=None):
    if os.getenv('MASSIVE_GOLD_DATA_ENABLED', '').strip() != '1':
        return False
    if account_type != 'DEMO' or currency != 'USD' or not account_id:
        return False
    # New demos have a frozen catalogue. Legacy demos keep their exact ID gate.
    if has_demo_catalogue(allowed_symbols):
        return str(account_id).isascii() and str(account_id).isdigit() and int(account_id) > 0
    raw = os.getenv('GOLD_DEMO_ACCOUNT_IDS', '').strip()
    parts = raw.split(',') if raw else []
    if not parts or any(not part.strip().isdigit() or int(part.strip()) <= 0 for part in parts):
        return False
    if allowed_symbols is not None and 'XAU/USD' not in allowed_symbols:
        return False
    return str(account_id) in {str(int(part.strip())) for part in parts}


def gold_demo_for_account(account):
    return gold_demo_allowed(account.pk, account.account_type, account.currency,
                             account.allowed_symbols_snapshot)


def gold_trading_allowed(account_id, account_type, currency='USD', allowed_symbols=None):
    """Real gold requires its own explicit opt-in."""
    if account_type == 'DEMO':
        return gold_demo_allowed(account_id, account_type, currency, allowed_symbols)
    return (
        os.getenv('MASSIVE_GOLD_DATA_ENABLED', '').strip() == '1'
        and os.getenv('GOLD_REAL_TRADING_ENABLED', '').strip() == '1'
        and account_type in ('RETAIL', 'STANDARD', 'ECN')
        and currency == 'USD'
        and bool(account_id)
        and (allowed_symbols is None or 'XAU/USD' in allowed_symbols)
    )


def gold_trading_for_account(account):
    return gold_trading_allowed(account.pk, account.account_type, account.currency,
                                account.allowed_symbols_snapshot)
