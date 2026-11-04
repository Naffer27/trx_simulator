"""OWNER-AUTH NOV-2026 — sube los límites de las RiskRule YA existentes de
cuentas de broker (RETAIL/ECN/STANDARD/DEMO/CRYPTO) a los nuevos topes de
risk_engine._retail_risk_defaults(): posiciones 200, lote saldo/1000 máx 50.

Seguridad:
  * Por defecto SOLO MUESTRA lo que haría (dry-run). No escribe nada.
  * Para aplicar:  APPLY=1 python manage.py shell < scripts/raise_retail_risk_limits_nov2026.py
  * Solo SUBE valores, nunca baja (si un admin puso algo mayor, se respeta).
  * Retos (CHALLENGE/FUNDED) no se tocan.
  * El tope de cripto no se guarda en RiskRule (se calcula), no requiere datos.

Uso (dry-run):  python manage.py shell < scripts/raise_retail_risk_limits_nov2026.py
"""
import os
from decimal import Decimal, ROUND_DOWN
from django.db import transaction
from simulator.models import RiskRule, MARGIN_ENGINE_TYPES
from simulator.risk_engine import _retail_risk_defaults

APPLY = os.environ.get("APPLY") == "1"
changes = []
for rule in RiskRule.objects.select_related("account").order_by("account_id"):
    acc = rule.account
    if getattr(acc, "account_type", None) not in MARGIN_ENGINE_TYPES:
        continue
    bal = Decimal(str(acc.initial_balance or acc.balance or 1000))
    d = _retail_risk_defaults(bal)
    new_lot = max(rule.max_lot_size, Decimal(d["max_lot_size"]).quantize(Decimal("0.01"), rounding=ROUND_DOWN))
    new_pos = max(rule.max_open_positions, d["max_open_positions"])
    if new_lot != rule.max_lot_size or new_pos != rule.max_open_positions:
        changes.append((rule, rule.max_lot_size, new_lot, rule.max_open_positions, new_pos))

print(f"{'MODO: APLICAR' if APPLY else 'MODO: SOLO VER (dry-run)'} — {len(changes)} cuentas a actualizar")
for rule, ol, nl, op, np in changes:
    print(f"  cuenta {rule.account_id:>5} [{rule.account.account_type}] lote {ol} -> {nl} | posiciones {op} -> {np}")

if APPLY and changes:
    with transaction.atomic():
        for rule, ol, nl, op, np in changes:
            rule.max_lot_size = nl
            rule.max_open_positions = np
            rule.save(update_fields=["max_lot_size", "max_open_positions", "updated_at"])
    print("Aplicado.")
elif not APPLY:
    print("Nada escrito. Para aplicar: APPLY=1 python manage.py shell < scripts/raise_retail_risk_limits_nov2026.py")
