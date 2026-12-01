"""Read-only classification: unlinked entries are never assumed to be real."""
from .models import TradingAccount

ACCOUNT_SCOPES = {
    "real": "Cuentas reales",
    "demo": "DEMO",
    "prop": "Challenge / Funded",
    "unassigned": "Sin cuenta asociada",
    "other": "Otros tipos de cuenta",
}

def normalize_scope(scope):
    return scope if scope in ACCOUNT_SCOPES else "real"


def scope_accounts(qs, scope, prefix=""):
    """Apply the same classification to accounts or an account FK.

    Unlinked broker revenue remains a separate category; it is never silently
    treated as real trading revenue. No writes or execution-policy changes.
    """
    field = prefix + "account_type"
    real = TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES
    if scope == "real":
        return qs.filter(**{field + "__in": real})
    if scope == "demo":
        return qs.filter(**{field: "DEMO"})
    if scope == "prop":
        return qs.filter(**{field + "__in": ["CHALLENGE", "FUNDED"]})
    if scope == "unassigned":
        return qs.none()
    if scope == "other":
        return qs.exclude(**{field + "__in": [*real, "DEMO", "CHALLENGE", "FUNDED"]})
    raise ValueError("Unknown account scope")


def reporting_exposure(scope):
    from .broker_exposure import calculate_broker_exposure
    ids = scope_accounts(TradingAccount.objects.all(), scope).values_list("pk", flat=True)
    return calculate_broker_exposure(account_ids=list(ids))

def scope_ledger(qs, scope):
    real = TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES
    if scope == "real":
        return qs.filter(source_account__account_type__in=real)
    if scope == "demo":
        return qs.filter(source_account__account_type="DEMO")
    if scope == "prop":
        return qs.filter(source_account__account_type__in=["CHALLENGE", "FUNDED"])
    if scope == "unassigned":
        return qs.filter(source_account__isnull=True)
    if scope == "other":
        return qs.filter(source_account__isnull=False).exclude(
            source_account__account_type__in=[*real, "DEMO", "CHALLENGE", "FUNDED"])
    raise ValueError("Unknown account scope")
