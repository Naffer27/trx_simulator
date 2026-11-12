"""Read-only classification: unlinked entries are never assumed to be real."""
from .models import TradingAccount

ACCOUNT_SCOPES = {
    "real": "Cuentas reales",
    "demo": "DEMO",
    "prop": "Challenge / Funded",
    "unassigned": "Sin cuenta asociada",
    "other": "Otros tipos de cuenta",
}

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
