"""Transferencia wallet <-> cuenta desde el dashboard (helpers puros).

No mueve dinero: solo interpreta el formulario y arma las opciones. El
movimiento real lo hacen wallet_ledger.transfer_to_account /
transfer_to_wallet, que ya validan saldo, tipo de cuenta y registran ledger.
"""
from .dashboard_balance import REAL_TYPES

WALLET = "wallet"


def parse_endpoint(value):
    """'wallet' -> ('wallet', None); 'acc:12' -> ('account', 12); otro -> None."""
    v = (value or "").strip()
    if v == WALLET:
        return (WALLET, None)
    if v.startswith("acc:") and v[4:].isdigit():
        return ("account", int(v[4:]))
    return None


def direction_error(src, dst):
    """Mensaje (en español) si el par origen/destino no es válido; None si sí."""
    if src is None or dst is None:
        return "Elige de dónde sale el dinero y a dónde va."
    if src == dst:
        return "El origen y el destino no pueden ser el mismo."
    if src[0] == "account" and dst[0] == "account":
        return "Aún no se puede pasar dinero directo entre dos cuentas. Muévelo primero a tu wallet."
    return None


def transfer_options(wallet_available, accounts):
    """Opciones para los selectores: wallet primero, luego solo cuentas reales."""
    opts = [{"value": WALLET, "kind": "wallet", "label": "Wallet", "balance": wallet_available}]
    for a in accounts:
        if a.account_type in REAL_TYPES:
            opts.append({
                "value": f"acc:{a.id}", "kind": "account",
                "label": f"{a.account_type} #{a.id}", "balance": a.balance,
            })
    return opts
