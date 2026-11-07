# WITHDRAWAL-SECURITY-EXTENSION-01 — Design Lock Correction 1

Base: HEAD = origin/main = `4d5c88ab3efa7d061ccd979bafbd04cd58cb5121`. Corrige `..._DESIGN_LOCK_FINAL.md`. Solo diseño — no implementación, no migration, no git.

---

## Corrección 1 — BTC

Retirada la recomendación de habilitar `Bech32 bc1q` al lanzamiento basada en los fixtures de test. Corregido: esos fixtures corren contra NowPayments completamente mockeado — nunca prueban compatibilidad real del payout, solo son la convención arbitraria de quien escribió los tests. **Bitcoin-valid ≠ NOWPayments-supported.**

**Regla final:** el validador local (`address_validators.py`, sección L/M del Design Lock V1) puede implementar correctamente los 4 formatos Bitcoin — eso es un hecho técnico, no depende de NowPayments. Pero **BTC queda DISABLED para producción** hasta que la compatibilidad real del payout de NowPayments esté confirmada por una fuente autoritativa (soporte del proveedor, o su propio endpoint `POST /v1/payout/validate-address` — documentado aquí como posible verificación posterior, **sin integrarlo ahora**, sin autorización para ampliar el bloque).

Esto ya encaja sin fricción en el mecanismo diseñado en `N` (Design Lock V1): `WALLET_WITHDRAWAL_ENABLED_ASSETS` es exactamente el punto de control pensado para esto — una lista env-configurable, independiente de `currencies.py`. Al lanzamiento:

```
WALLET_WITHDRAWAL_ENABLED_ASSETS = usdttrc20   # BTC omitido → disabled
```

Habilitar BTC después es cambiar esa variable de entorno — cero cambio de arquitectura, cero migración nueva, cero redeploy de lógica. El validador de direcciones BTC (L/M) se construye igual desde el principio (queda listo y testeado), solo no se ofrece como opción en el formulario mientras el asset no esté en el allowlist.

## Corrección 2 — Git / documentos

Registrado para la fase de implementación (aún no autorizada): los documentos nuevos de auditoría/Design Lock (`docs/MONEY_BROKER_WITHDRAWAL_SECURITY_EXTENSION_01_*.md`) son archivos adicionales fuera del snapshot untracked original de la sesión. Cuando llegue la implementación:
- Staging selectivo archivo por archivo — nunca `git add .` ni `git add -A`.
- No incluir documentación/audits en ningún commit salvo autorización explícita y separada.
- Preservar todos los protegidos existentes (`simulator/tests/test_book06j1_population_engine_close_race.py`, `db.sqlite3.backup_before_0069_0072`).

No se ejecutó ninguna acción de git en esta corrección ni en las anteriores.

## Fuera de scope — registrado solamente

**BROKER-TREASURY-AND-DISTRIBUTIONS-01** — follow-up futuro, NO auditar ni implementar dentro de este bloque. Alcance a futuro: ganancias reales del broker, `BrokerLedger` vs. cash real de la empresa, Broker Treasury, distribuciones/pagos a propietarios (Naffer/Ernesto), balance/comisiones de IB, depósitos internos de earnings a IB, retiros de IB, separación estricta entre fondos de clientes / revenue del broker / fondos distribuibles. Queda anotado, no abierto.

---

## Confirmación

1. **Design Lock FINAL actualizado conceptualmente** — con las 2 correcciones anteriores.
2. **USDT/TRC20 = enabled** inicialmente (único asset en `WALLET_WITHDRAWAL_ENABLED_ASSETS` al lanzamiento).
3. **BTC withdrawal = disabled** hasta confirmación real de soporte por parte de NowPayments — el validador se construye completo, pero el asset no se ofrece hasta habilitarse vía configuración.
4. **Ningún cambio adicional de arquitectura** — el mecanismo de `WALLET_WITHDRAWAL_ENABLED_ASSETS` (sección N, Design Lock V1) ya cubre esto tal como estaba diseñado; no se agrega archivo, campo, modelo ni migración nueva por esta corrección.
5. **READY para implementación.**

---

**STOP.** No implementar. No git.
