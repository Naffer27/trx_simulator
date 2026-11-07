# Money Broker — Broker Capability & Readiness Audit V1.1

> **Supersedes V1 for current project readiness state.** V1 (`MONEY_BROKER_BROKER_CAPABILITY_READINESS_AUDIT_V1.md`) queda intacto como evidencia histórica — no fue modificado ni borrado.

**Fecha:** 2026-09-02 (update/reconciliation sobre V1, mismo día)
**Tipo:** Auditoría de solo lectura. Cero modificaciones a código, tests, modelos o migraciones. Cero git.
**Regla de evidencia (reforzada en V1.1):** cada fila declara explícitamente su **tipo de evidencia**:
- **repo** — código leído directamente (archivo:línea)
- **tests** — corrida real de `manage.py test`, conteo citado
- **manual** — evidencia operativa registrada (log real citado, o reporte directo del usuario sobre una sesión que él ejecutó) — nunca inventada
- **external-project-reference** — información sobre `treasury_engine` u otro proyecto separado, **no auditado en este bloque, no inspeccionado, no verificado aquí**

Sin evidencia suficiente de ningún tipo → **NEEDS EVIDENCE**, explícito, nunca omitido.

---

## A. Cambios respecto a V1 (resumen)

1. **Market Data Forex**: corregido de "3, con gap de aceptación manual pendiente" a **3, VERIFIED LOCAL completo** — la corrida manual limpia post B2-cleanup ya ocurrió y quedó registrada en un log real (`/tmp/daphne_massive_only_acceptance_20260902_134316.log`).
2. **Crypto Binance 451**: reclasificado de UNKNOWN/NEEDS EVIDENCE a **manual operational evidence CONFIRMADA** (no persistida en el repo) — maturity no cambia (sigue en 2), pero el estado de la evidencia sí.
3. **Payment Engine**: separado en dos filas — el motor externo como `external-project-reference` (no auditado aquí, no tocado), y la integración Money Broker↔motor externo como su propia fila (0, dentro de trx_sim).
4. **Treasury**: separado explícitamente en Internal Treasury (repo, maturity 3) vs External Payment/Treasury Engine (proyecto aparte, sin auditar).
5. **Pending Orders / Partial Close**: se mantienen en 0, pero ahora aparecen dentro de un backlog explícito "Order Management V2" con 6 sub-ítems.
6. **`snapshots.py::contract_size`**: re-auditado. El bug **sigue presente** (línea 55, `n = qty * price`, sin `contract_size`). Reclasificado con precisión: **ops/reporting correctness bug**, NO financial correctness bug — los 4 consumidores confirmados son todos de display/dashboard, ninguno alimenta margen, PnL, stopout o validación de orden.
7. **Matriz**: columnas nuevas — `Evidence type` y `Blocking scope` (LOCAL / VPS / PRODUCTION / HYBRID-A-BOOK / NON-BLOCKING) reemplazan el booleano "Bloqueante".
8. **Top blockers**: reordenados según el orden de ejecución propuesto por el usuario, ajustado solo donde la evidencia del repo lo justifica (ver §L).
9. **Conclusión ejecutiva**: se agrega una definición explícita de qué ES y qué NO ES Money Broker hoy (§M).

---

## B. Correcciones de hechos desactualizados (detalle)

### 1. Market Data Forex — evidencia manual verificada

**Commit y tag confirmados en el repo** (verificado con `git cat-file -t` y `git show --stat`):
```
commit c84876e12744b424271ddd6d4eba2a8e615490a3
tag    b2-massive-only-forex-runtime-v1
"refactor: make Massive the sole forex runtime provider"
 market_data/feeds.py                               |  624 +++++---
 simulator/tests/test_fix05b3_massive_forex_live.py | 1520 ++++++++++++--------
 ...st_o6c1ae_forex_provider_symbol_and_failover.py |   65 +-
```
`git log` confirma además que esta sesión completa (B2-FOREX-PROVIDER-CLEANUP-01, el fix de margen USD/JPY, y el fix de aislamiento AUDIT04B) ya fue comiteada por el proceso separado del usuario — el working tree está limpio salvo los dos archivos protegidos y este documento.

**Log de aceptación manual leído y verificado directamente** — `/tmp/daphne_massive_only_acceptance_20260902_134316.log` (182 líneas, span 17:43:17 → 21:54:39, ~4h11m):
- `grep -ci finnhub` → **0** (confirma "Finnhub Forex: 0 referencias").
- `grep -ci TimeoutError` → **0** (confirma "Redis TimeoutError: 0").
- Líneas `[feed] Massive <symbol> ...` confirman actividad real de Massive para los 4 pares (EUR/USD, GBP/USD, USD/JPY, AUD/USD).
- **Exactamente un evento de cold-start** a las 17:43:19: `[stopout] skipped this tick for account=55 — unpriced position symbol(s) ['AUD/USD', 'EUR/USD', 'GBP/USD', 'USD/JPY'] (fail-safe: equity is incomplete, not evaluating)` — coincide con exactamente lo descrito por el usuario.
- **Hallazgo adicional no mencionado por el usuario, verificado ahora**: entre 21:03:21 y 21:03:57 hay una ventana separada de staleness aislada a AUD/USD solamente (no los 4 símbolos) — el fail-safe se comportó igual de correcto (`skipped this tick`, nunca evaluó stopout con datos incompletos).
- `grep -iE "liquidat(ed|ion executed)|stopout.*(executed|triggered)"` → **0 matches** — ninguna liquidación se ejecutó en toda la sesión, confirmando "sin falsa liquidación".

**Conclusión**: Market Data Forex pasa de "3 con gap pendiente" a **3, VERIFIED LOCAL completo**. Se elimina el gap "falta corrida manual limpia post B2 cleanup".

### 2. Crypto Binance 451

**Repo evidence**: el fallback/routing crypto (Binance→Kraken→CoinGecko REST) existe en código (`market_data/feeds.py:2228-2288`), y un comentario en el código (`feeds.py:2236`) reconoce el riesgo geográfico ("Binance REST may be geo-blocked in some regions"). **No hay ningún log persistido en el repo/tmp que muestre el 451 real** — se buscó explícitamente y no se encontró.

**Manual operational evidence (reportada por el usuario, no verificable por mí desde el repo)**: Binance BTCUSD/ETHUSD devolviendo HTTP 451 "Service unavailable from a restricted location..." de forma repetida durante sesiones reales de Daphne. **No hay archivo de log de esa sesión específica disponible para verificación directa** — se registra como manual evidence confirmada por el usuario, explícitamente NO como repo evidence.

**Conclusión**: Crypto Market Data se mantiene en **maturity 2 (IMPLEMENTED/PARTIAL)** — el riesgo 451 ya no es UNKNOWN, es una realidad operativa confirmada manualmente. El gap real pasa a ser: certificar un proveedor crypto operativo definitivo (Massive y/o Kraken, evaluando abandonar o mantener Binance).

### 3. Payment Engine — semántica corregida

Confirmado: `/Users/naffermoreno/Desktop/treasury_engine` **no fue inspeccionado ni tocado**, per instrucción explícita.

- **External Payment/Treasury Engine** — EXISTS AS SEPARATE PROJECT. Estado no auditado en este bloque. Evidence type: `external-project-reference`. No se afirma ninguna capacidad de ese proyecto que no esté respaldada por material disponible aquí (no hay tal material aquí, por diseño del bloque).
- **Money Broker ↔ External Payment Engine Integration** — dentro de trx_sim: **0, NOT STARTED**. Esto es lo que la fila mide — la integración, no la existencia del proyecto externo. Evidencia: 0 matches de `PaymentEngine`/integración externa en `simulator/`; lo que existe (`simulator/nowpayments.py`) es un cliente de un procesador de pagos de terceros embebido, un concepto distinto.

### 4. Treasury interno vs externo — separado explícitamente

- **A. Money Broker Internal/Operational Treasury** — `TreasuryOperationRequest`, ciclo submit→review→execute→recover→cancel, TOTP-gated, detección de ejecuciones atascadas. Maturity **3, VERIFIED LOCAL**, evidence type `repo`+`tests` (34 archivos de test).
- **B. External Payment/Treasury Engine** — proyecto separado, integración pendiente (ver punto 3 arriba). No son la misma cosa y no se tratan como tal en esta versión.

### 5. Order Management V2 — backlog explícito

| Sub-capacidad | Estado |
|---|---|
| Market Orders | Existente (VERIFIED LOCAL) |
| Buy Limit | Pendiente (0) |
| Sell Limit | Pendiente (0) |
| Buy Stop | Pendiente (0) |
| Sell Stop | Pendiente (0) |
| Partial Close | Pendiente (0) |

No se implementa nada de esto en este bloque — solo se documenta como backlog de paridad retail.

### 6. `snapshots.py::contract_size` — re-auditado con precisión

**Confirmado que el bug sigue presente.** `simulator/snapshots.py::_position_data()`, línea 55:
```python
n = qty * price          # notional: qty * price (per exposure_engine convention)
```
Sin multiplicar por `contract_size` — el comentario que dice "per exposure_engine convention" es **incorrecto**: `exposure_engine.py`'s fórmula real SÍ incluye `contract_size` (documentado explícitamente en `broker_exposure.py:1-30`, que audita este mismo hallazgo con precisión: "notional = qty * price, ALSO missing contract_size, despite a comment claiming 'per exposure_engine convention' (it is not)").

**Consumidores confirmados** (grep exhaustivo de `BrokerEquitySnapshot`/`AccountEquitySnapshot` fuera de tests y del propio `snapshots.py`):
1. `simulator/admin.py:4031` — `eq_snap` alimenta el contexto del **Broker Control Center** (dashboard admin, "Q2 — live operational state"). **Display.**
2. `simulator/tasks.py:421` — `net_exposure`/`gross_long`/`gross_short` del último snapshot se copian hacia una nueva fila `BrokerRevenueSnapshot`. **Reporting/agregación, no decisión.**
3. `simulator/views.py:332` — `AccountEquitySnapshot` alimenta `equity_curve` para un gráfico en la página de cuenta del trader. **Display.**
4. `simulator/views.py:3038` — `last_snapshot` se muestra como timestamp del último snapshot exitoso en una página de estado/salud. **Display.**

**Ningún consumidor confirmado alimenta margen, PnL, stopout, o validación de orden** — esos paths usan `pnl_engine.py`/`risk_engine.py` (corregidos esta sesión) y `broker_exposure.py` (RISK-01, ya correcto, no afectado por este bug).

**Clasificación final: ops/reporting correctness bug — NO financial correctness bug.** Severidad real: el dashboard de ops y el gráfico de equity del trader muestran una cifra de exposición/notional subestimada para cualquier instrumento con `contract_size != 1` (todo par FX aquí = 100000) — engañoso para quien lo mira, pero no puede causar un fill, margen, o liquidación incorrectos.

---

## C. Escala de madurez (sin cambios)

| Nivel | Significado |
|---|---|
| 0 | NOT STARTED |
| 1 | FOUNDATION |
| 2 | IMPLEMENTED |
| 3 | VERIFIED LOCAL |
| 4 | VERIFIED STAGING |
| 5 | VERIFIED PRODUCTION |

**Regla estricta reafirmada:** nadie recibe 4 o 5 — `docs/INFRA_PLAN_L1.md` línea 288 ("L.3 Deploy Staging") sigue sin marcar; no ha cambiado desde V1.

---

## D. Matriz de 40 capacidades (V1.1)

| # | Capability | Real requirement | Current state | Maturity | Evidence | Evidence type | Known gaps | Blocking scope | Next gate |
|---|---|---|---|---|---|---|---|---|---|
| 1 | Legal/Jurisdiction/Compliance Config | Registro país/entidad, políticas de proveedor por jurisdicción, fail-closed | No existe ningún modelo/config | **0** | Grep exhaustivo, 0 hits; `models.py:2059` | repo | Toda la feature es greenfield | PRODUCTION | Diseñar COMPLIANCE-CONFIG-01 |
| 2 | Client onboarding | Registro, email verify, términos, beta gate | Real y wired end-to-end | **3** | 77/77 OK (corrida real) | tests | Sin staging | NON-BLOCKING | Deploy a staging |
| 3a | KYC (documentos) | Submit/approve/reject/resubmit auditado | Real, con cobertura de race conditions | **3** | 59/59 OK (1 skip) | tests | Sin staging | NON-BLOCKING | Deploy a staging |
| 3b | AML | Screening sanciones/PEP | No existe | **0** | Grep, 0 hits | repo | Feature completa ausente | PRODUCTION | Definir alcance |
| 3c | 2FA (trader-side) | Setup/verify/disable TOTP | Real, auditado | **3** | Incluido en 59/59 | tests | Sin staging | NON-BLOCKING | Deploy a staging |
| 4 | Account / Product config | Tipos de cuenta, challenges/funded | Real, con override de pricing por producto | **3** | 119/119 OK | tests | Sin staging | NON-BLOCKING | Deploy a staging |
| 5 | Market data Forex | Feed en vivo confiable, failover, fail-safe | Massive-only 4 pares, Finnhub retirado, guard anti-regresión | **3 — VERIFIED LOCAL completo** | Commit `c84876e`/tag `b2-massive-only-forex-runtime-v1`; suite dedicada + full suite 6415/0/0; log de aceptación 4h11m real (0 Finnhub, 0 TimeoutError, 1 evento cold-start 4-símbolos, 0 liquidaciones) | repo + tests + manual | Ninguno pendiente | NON-BLOCKING | — |
| 6 | Market data Crypto | Feed en vivo + failover, mismo estándar que Forex | Binance→Kraken→CoinGecko REST | **2** | `symbol_specs.py:174-196`, `feeds.py:2228-2288`; 0 test dedicado | repo | Binance HTTP 451 confirmado manualmente (no persistido en repo); sin certificación equivalente a Forex | VPS/PRODUCTION | GOLDEN-MARKETDATA-CRYPTO-01, decidir proveedor definitivo |
| 7 | Instrument catalog | Fuente única de verdad | `symbol_specs.py` (15, 6 activos) + DB `Instrument` paralelo dormido | **2** runtime / **1** DB | Grep de `Instrument.objects`, 0 hits fuera de tests | repo | Dos catálogos sin sync automático | VPS (al activar router nuevo) | Unificar antes de `MARKET_DATA_ROUTER_ENABLED` |
| 8 | Pricing / Spread / Commission | Spread+markup, dinámico, comisión | Maduro, 14 archivos de test | **3** | Parte de suite 6415/0/0 | tests | `commission_for()` devuelve float, no Decimal | NON-BLOCKING | Auditoría Decimal-discipline aparte |
| 9 | Swap / Overnight Financing | Cargo/abono overnight | No existe, 0 hits reales | **0** | Grep exhaustivo | repo | Feature completa ausente | PRODUCTION | Definir política antes de Broker Economics |
| 10 | Order management (Market) | Validación en capas | Real, en capas, solo mercado | **3** | Parte de suite 6415/0/0 | tests | Sin limit/stop | PRODUCTION (paridad) | Ver Order Mgmt V2 |
| 11 | Execution | Integridad de precio de ejecución | `_raw_exec_price()` única autoridad | **3** | 92 tests dedicados | tests | Sin modelo de slippage | HYBRID-A-BOOK (cuando exista) | — |
| 12 | Pending orders (Buy/Sell Limit, Buy/Sell Stop) | Limit/Stop entry | No existe | **0** | Grep, 0 hits | repo | Feature completa ausente | PRODUCTION | Diseño + implementación (Order Mgmt V2) |
| 13 | Partial close | Reducir qty sin cerrar completo | No existe | **0** | `_order_close` solo id+symbol | repo | Feature completa ausente | PRODUCTION | Diseño + implementación (Order Mgmt V2) |
| 14 | Leverage / Margin (general) | Cap por instrumento, leverage efectivo | Real, por asset class | **3** | 63 tests (fix03+fix04) | tests | Ninguno nuevo | NON-BLOCKING | — |
| 15 | PnL / Equity | Motor único sin fragmentación | `pnl_engine.py` canónico | **3** | 38 tests | tests | Ninguno | NON-BLOCKING | — |
| 16 | Margin Call / Stop-Out | Umbral configurable, fail-safe | RETAIL+CHALLENGE, fail-safe probado con log real | **3** | 14 tests + log de 16h + log de 4h11m (§B.1) | tests + manual | Ninguno | NON-BLOCKING | — |
| 17 | Ledger / Accounting | Wallet idempotente, un solo escritor | Real, constraint DB (migración 0048) | **3** | Constraint citada | repo | Ninguno en el núcleo | NON-BLOCKING | — |
| 18 | Deposits | Webhook firmado, idempotente | NowPayments, HMAC-SHA512, idempotente | **3** | 81 tests | tests | Sin rail fiat | NON-BLOCKING (PRODUCTION si se exige fiat) | — |
| 19 | Withdrawals | Aprobación, límites, 2FA | Lifecycle completo; tope diario decisión YA resuelta (eliminado) | **3** | 116 tests | tests | Sin rail fiat | NON-BLOCKING | — |
| 20a | External Payment/Treasury Engine | Servicio propio separado | EXISTS AS SEPARATE PROJECT — no auditado aquí | **N/A** | — | external-project-reference | Fuera de alcance de este audit | — | Auditoría dedicada al proyecto externo, si se solicita |
| 20b | Money Broker ↔ External Payment Engine Integration | Integración real (webhook, reconciliación) dentro de trx_sim | No existe — 0 matches de integración | **0** | Grep, 0 hits; `nowpayments.py` es un concepto distinto (procesador embebido) | repo | La integración objetivo no existe | PRODUCTION | Diseño de integración |
| 21a | Internal/Operational Treasury | Ciclo completo, recuperación segura | El subsistema más maduro del repo | **3** | 34 archivos de test; runbook completo | repo + tests | Runbook nunca ejercitado contra infra real | VPS | Simulacro de incidente en staging |
| 22 | B-Book accounting | PnL de contraparte, idempotente | Real, constraint DB, incl. floating | **3** | Constraint + docstring citados | repo | Ninguno específico | NON-BLOCKING | — |
| 23 | Broker Risk / Exposure | Exposición gross/net, visibilidad | `broker_exposure.py` correcto; `snapshots.py` con bug ops-only (ver §B.6) | **3** (motor correcto) | `test_broker_exposure_engine.py`; re-auditoría §B.6 | repo + tests | Bug ops/reporting en `snapshots.py` (no financiero) | LOCAL (fix barato y aislado) | Corregir `snapshots.py::_position_data()` |
| 24 | Routing V2 | Política real de asignación de book | Modelo real, decisión hardcodeada a INTERNAL | **1** | `routing_engine.py`, 9 tests de la cadena BOOK-06k | repo + tests | Cero lógica de decisión real | HYBRID-A-BOOK | BOOK-06k.5 |
| 25 | Book Authority / Manual Override | Override auditable de staff | Solo la forma de auditoría existe | **1** | `models.py:2609-2617` | repo | Cero override real | HYBRID-A-BOOK | Diseño de Book Authority |
| 26-28 | A-Book/LP abstraction, hedge lifecycle, LP reconciliation | Conexión real a LP, reconciliación | Simulación profunda, cero conectividad real | **1 / 0 / 0** | `liquidity_engine.py`, `dealing_desk.py`, 35 tests BOOK-05/06 | repo + tests | Por definición del Plan Maestro, esto no es A-Book | HYBRID-A-BOOK | LP sandbox adapter real |
| 29 | Trader Intelligence | Scoring, recomienda sin controlar | Real, conectado, llamado tras cada cierre | **2** | `intelligence_engine.py`, `risk_engine.py:711-728` | repo | Sin test dedicado por nombre propio confirmado | NON-BLOCKING | Confirmar cobertura directa |
| 30 | Copy Trading | Master/follower | No existe | **0** | Grep, 0 hits | repo | Feature completa ausente | NON-BLOCKING (fuera de MVP) | Decisión Build vs Buy |
| 31 | Financial Admin Dashboard | Vista consolidada | 4 dashboards reales, no consolidados | **2** | 99 tests relacionados | repo + tests | Fragmentado | NON-BLOCKING | Consolidación (Fase 14) |
| 32 | Trader UI / customization | Temas, colores configurables | UI base real; sin personalización | **2** base / **0** V2 | `dashboard.html` 4261 líneas | repo | Cero de "Trader UI V2" existe | NON-BLOCKING | Trader UI V2 |
| 33 | Mobile / responsive | Responsive real, PWA | Básico, sin PWA | **1-2** | Viewport+Bootstrap5+1 media-query | repo | Sin PWA, sin QA móvil sistemático | NON-BLOCKING | — |
| 34 | Admin / Ops tooling | Comandos, runbooks | 15 comandos, 2 runbooks reales | **2-3** | Listado directo de `management/commands/` | repo | Sin ejercicio en incidente real | VPS | Ensayo contra staging real |
| 35a | Support tickets | Sistema de tickets | Real | **2-3** | 24 tests | tests | Ninguno mayor | NON-BLOCKING | — |
| 35b | Statements / History export | CSV/PDF descargable | Historial existe; export no | **2** hist / **0** export | Grep negativo de export_csv | repo | Sin descarga de extracto | NON-BLOCKING | Implementar export |
| 36 | Security / Rate limiting / Audit trail | Rate limiting real, audit completo | Maduro, gap de aislamiento encontrado y corregido esta sesión | **3** | Full suite 6415/0/0 post-fix (AUDIT04B-ORDER-FLAKE-01) | tests | Ninguno pendiente | NON-BLOCKING | — |
| 37 | Monitoring / Observability | Health checks, monitoreo externo | Health endpoints reales; Sentry/UptimeRobot no conectados | **2-3** | 58 tests (heartbeat Celery Beat) | tests | Monitoreo externo solo planificado | VPS | Conectar antes de ir en vivo |
| 38 | Backups / Restore / DR | Backup+restore probados de verdad | Scripts reales; restore drill nunca confirmado exitoso | **2** | `INFRA_PLAN_L1.md` (gate autodeclarado) | repo | Restore drill sin confirmar; offsite Postgres no implementado | VPS/PRODUCTION | Ejecutar `media_restore_drill.sh` con éxito documentado |
| 39a | VPS / Staging readiness | Deploy real de punta a punta | Plan de infra detallado; cero corrida real | **2** | `INFRA_PLAN_L1.md`, `SMOKE_TEST_K3_RESULTS.md` (Entorno: Local) | repo | Ningún VPS provisionado según evidencia | VPS | Deploy real + smoke test en ese entorno |
| 39b | Full suite (precondición técnica) | Suite en verde | 6415 tests, 0 FAIL, 0 ERROR, 9 skipped | **3** | Corrida real post AUDIT04B-fix | tests | Ninguno | NON-BLOCKING | — |
| 40 | Production readiness (rollup) | Gates del Plan Maestro §17 cerrados | Disciplina fuerte local; cero ejecución en staging/producción | **1** | Comparación directa vs §17 | repo | Compliance(0), integración Payment Engine(0), VPS(2 no ejecutado) | PRODUCTION | Cerrar Fases 3-6 antes de reconsiderar |

---

## E. Readiness dashboard actualizado

| Grupo | Maturity | Estado | Top blocker | Evidence type |
|---|---|---|---|---|
| CORE TRADING | 3 | **PASS** (local) | Falta Order Mgmt V2 (limit/stop/partial) | tests |
| FOREX MARKET DATA | 3 | **PASS** (local, completo) | Ninguno | repo+tests+manual |
| CRYPTO MARKET DATA | 2 | **PARTIAL** | Certificar proveedor definitivo (451 confirmado) | repo+manual |
| CLIENT ACCOUNTING | 3 | **PASS** (local) | Bug ops en `snapshots.py` (no financiero) | repo+tests |
| PAYMENTS | 3 | **PASS** (local) | Solo cripto, sin rail fiat | tests |
| INTERNAL TREASURY | 3 | **PASS** (local) | Runbook nunca ejercitado en infra real | repo+tests |
| EXTERNAL PAYMENT ENGINE INTEGRATION | 0 | **NOT READY** | Integración no existe dentro de trx_sim | repo |
| BROKER ECONOMICS | 2 | **PARTIAL** | Swap/overnight = 0 | repo |
| COMPLIANCE CONFIG | 0 | **NOT READY** | No existe | repo |
| AML | 0 | **NOT READY** | No existe | repo |
| ORDER MANAGEMENT V2 | 1 | **PARTIAL** | Solo Market existe; Limit/Stop/Partial = 0 | repo |
| ROUTING | 1 | **NOT READY** | Decisión hardcodeada a INTERNAL | repo+tests |
| BOOK AUTHORITY | 1 | **NOT READY** | Sin override manual | repo |
| A-BOOK / LP | 1 | **NOT READY** | Cero conectividad real | repo+tests |
| TRADER INTELLIGENCE | 2 | **PARTIAL** | Sin test dedicado confirmado | repo |
| TRADER UI | 2 | **PARTIAL** | Sin personalización | repo |
| COPY TRADING | 0 | **NOT READY** (fuera de MVP) | Build vs Buy pendiente | repo |
| INFRA / VPS | 2 | **NOT READY** | Cero corrida real en VPS | repo |
| PRODUCTION | 1 | **NOT READY** | Ningún gate §17 cerrado | repo |

---

## F. Visual Readiness Progress (nuevo en V1.1)

**Metodología** — nada de esto es un porcentaje subjetivo: es la suma de la madurez ya asignada en la matriz §D, dividida entre el máximo matemáticamente posible.

```
MAX_SCORE = 40 capacidades × 5 (VERIFIED PRODUCTION) = 200
OVERALL_SCORE = Σ(maturity de cada capacidad) / MAX_SCORE × 100
```

Para las 5 filas compuestas de la matriz (que agrupan sub-capacidades con maturity distinta — p.ej. "KYC/AML/2FA" = 3/0/3, "Trader UI/customization" = 2/0), se usó el **promedio** de sus sub-componentes como el número único de esa fila para este cálculo — nunca se ocultó un componente en 0 dentro de un promedio sin declararlo explícitamente aquí:

| Fila compuesta | Sub-componentes | Promedio usado |
|---|---|---|
| #3 KYC/AML/2FA | KYC=3, AML=0, 2FA=3 | **2** |
| #20 Payment Engine integration | (fila ya única: integración interna=0; el motor externo es N/A, no se promedia) | **0** |
| #21 Treasury/Settlement/Liquidity | (fila ya única: Internal Treasury=3; el motor externo es N/A, no se promedia) | **3** |
| #26-28 A-Book/LP/hedge/reconciliation | 1, 0, 0 — mostrados como 3 renglones separados en la suma (no promediados, porque son 3 sub-capacidades genuinamente distintas del Plan Maestro) | **1+0+0** |
| #32 Trader UI/customization | base=2, V2=0 | **1** |
| #35 Support/Statements | tickets=2, export=0 | **1** |

### A. Overall Broker Readiness

```
Money Broker Overall Readiness
█████████░░░░░░░░░░░░░░░  36.5%   (73 / 200 puntos de madurez)
```

### B. Barras por grupo

(13 grupos — cada uno: Σ maturity de sus capacidades / (n_capacidades × 5). Barras de 25 caracteres, 1 bloque ≈ 4%.)

```
Core Trading             (7 cap.)  ██████████░░░░░░░░░░░░░  42.9%
Market Data              (3 cap.)  ███████████░░░░░░░░░░░░  46.7%
Client Accounting        (5 cap.)  ███████████████░░░░░░░░  60.0%
Payments / Treasury      (4 cap.)  ███████████░░░░░░░░░░░░  45.0%
Broker Economics         (2 cap.)  ███████░░░░░░░░░░░░░░░░  30.0%
Compliance               (2 cap.)  █████░░░░░░░░░░░░░░░░░░  20.0%
Routing / Book Authority (2 cap.)  █████░░░░░░░░░░░░░░░░░░  20.0%
A-Book / LP              (3 cap.)  ██░░░░░░░░░░░░░░░░░░░░░░   6.7%
Trader Intelligence      (1 cap.)  ██████████░░░░░░░░░░░░░  40.0%
Trader UI                (2 cap.)  █████░░░░░░░░░░░░░░░░░░  20.0%
Copy Trading             (1 cap.)  ░░░░░░░░░░░░░░░░░░░░░░░░   0.0%
Infrastructure           (7 cap.)  ██████████░░░░░░░░░░░░░  40.0%
Production               (1 cap.)  █████░░░░░░░░░░░░░░░░░░  20.0%
```

Composición exacta de cada grupo (para que la suma sea auditable): Core Trading = #10,11,12,13,14,15,16. Market Data = #5,6,7. Client Accounting = #2,4,17,22,23. Payments/Treasury = #18,19,20,21. Broker Economics = #8,9. Compliance = #1,3. Routing/Book Authority = #24,25. A-Book/LP = #26,27,28. Trader Intelligence = #29. Trader UI = #32,33. Copy Trading = #30. Infrastructure = #31,34,35,36,37,38,39. Production = #40.

### C. Tres barras de perspectiva

**Ninguna de estas barras es una certeza comercial** — son indicadores de madurez técnica/capability readiness únicamente.

```
LOCAL READINESS       (% de capacidades con maturity ≥ 3)
██████████░░░░░░░░░░░░░░  40.0%   (16 / 40 capacidades)

STAGING READINESS     (ponderado contra techo objetivo = maturity 4)
███████████░░░░░░░░░░░░░  45.6%   (73 / 160 puntos)

PRODUCTION READINESS  (ponderado contra techo objetivo = maturity 5 — matemáticamente igual al Overall Score, mismo denominador)
█████████░░░░░░░░░░░░░░░  36.5%   (73 / 200 puntos)
```

### D. Delta histórico

```
Previous: N/A — V1.1 es el primer baseline oficial con esta metodología, sin historia previa que comparar
Current:  36.5%
Delta:    N/A

Formato listo para próximas versiones:
Previous: 36.5%  ·  Current: XX.X%  ·  Delta: +X.X pts
```

### E. Progress to next milestone

**NEXT MILESTONE: VERIFIED LOCAL B-BOOK BROKER**
Capacidades por debajo de maturity 3 relevantes a este milestone específicamente (excluye A-Book, Routing avanzado, Compliance multi-jurisdicción, AML y Copy Trading — esos pertenecen a milestones posteriores, per §G):
- **#6** Market data Crypto (2→3) — certificar proveedor definitivo (451 ya confirmado manualmente)
- **#9** Swap/Overnight Financing (0) — definir política mínima
- **#12** Pending orders (0) — Buy/Sell Limit, Buy/Sell Stop
- **#13** Partial close (0)
- **#23** (nota, no baja la maturity de la fila): `snapshots.py::contract_size` — bug ops/reporting a corregir para un acceptance realmente limpio

**NEXT MILESTONE: PRIVATE STAGING READY**
- **#21** Internal Treasury — ensayar el runbook contra infraestructura real, no solo local
- **#34** Admin/Ops tooling — ensayar los runbooks en un incidente real de staging
- **#37** Monitoring — conectar Sentry/UptimeRobot (hoy solo planificado)
- **#38** Backups/DR — ejecutar `media_restore_drill.sh` con éxito documentado (gate autodeclarado en `INFRA_PLAN_L1.md`)
- **#39** VPS/Staging — primer deploy real + smoke test en ese entorno

**NEXT MILESTONE: PRODUCTION CANDIDATE**
- **#1** Compliance/Jurisdiction/Provider Policy (0)
- **#3** AML (0, sub-componente de KYC/AML/2FA)
- **#20** Payment Engine integration dentro de trx_sim (0)
- **#24-25** Routing V2 / Book Authority (1/1) — solo si se persigue el modelo híbrido
- **#26-28** A-Book/LP real (1/0/0) — solo si se persigue el modelo híbrido
- **#40** Production readiness rollup — depende de que todo lo anterior cierre primero

---

## G. Top blockers — reordenados según el plan de ejecución real

Se evaluó el orden propuesto por el usuario contra la evidencia del repo. **No se encontró ninguna razón técnica para reordenarlo** — se adopta tal cual, con una precisión agregada en el punto 2 (severidad real del bug, confirmada en §B.6):

1. **Crypto market data certification** — cierra la Fase 2A del Plan Maestro; Binance 451 ya confirmado manualmente, hace falta decidir proveedor definitivo.
2. **`snapshots.py::contract_size` correctness** — confirmado como bug real y aún presente; **ops/reporting-only** (no financiero), pero barato y aislado de corregir — buen candidato a cerrar temprano.
3. **Pending Orders** (Buy/Sell Limit, Buy/Sell Stop) — paridad de features retail.
4. **Partial Close** — paridad de features retail.
5. **Golden Scenarios restantes** — Forex ya cerrado (§B.1); faltan crypto, gold/metals, ECN/No-Commission/VIP, SL/TP sync, ciclo completo depósito→trade→close→PnL→ledger→withdrawal (Plan Maestro §12).
6. **Payment Engine integration audit/design** — dentro de trx_sim, no el proyecto externo.
7. **Swap / Overnight Financing** — necesario para Broker Economics completo.
8. **Compliance/Jurisdiction/Provider Policy** — necesario antes de cualquier lanzamiento multi-jurisdicción.
9. **AML** — necesario antes de operar con dinero real en jurisdicción seria.
10. **Private VPS / restore drill** — el propio `INFRA_PLAN_L1.md` declara el restore drill como gate explícito antes de producción.

**A-Book, Book Authority y Routing avanzado se mantienen como bloqueantes de broker híbrido/producción avanzada — NO se presentan como blockers inmediatos de la aceptación local B-Book**, consistente con el orden del Plan Maestro (Fases 9-12, después de VPS/Broker Economics/Compliance/UI/Copy Trading).

---

## H. Plan Maestro Unificado V2 vs realidad (actualizado)

| Fase | Bloque | Estado actualizado |
|---|---|---|
| 2A | Market Data — Forex | **CLOSED / VERIFIED LOCAL** (completo, sin gaps pendientes) |
| 2A | Market Data — Crypto | **IN PROGRESS** (451 confirmado manualmente, proveedor definitivo sin decidir) |
| 2B | Golden Acceptance | **IN PROGRESS** (Forex cerrado, resto pendiente) |
| 3 | Payment Engine integration | **PENDING** (dentro de trx_sim; motor externo es proyecto aparte no auditado) |
| 4 | Private VPS Staging | **PENDING** |
| 5 | Broker Economics | **PARTIAL** (pricing/comisión maduros, swap=0) |
| 6 | Compliance Config | **NOT STARTED** |
| 7 | Trader UI V2 | **NOT STARTED** (base existe) |
| 8 | Copy Trading | **NOT STARTED** |
| 9 | Routing V2 | **FOUNDATION** |
| 10 | Book Authority | **FOUNDATION** (sin override manual) |
| 11 | A-Book real | **NOT BUILT** (simulación profunda, cero conectividad real) |
| 13 | Trader Intelligence | **Más avanzado que el roadmap originalmente sugería** — ya implementado y conectado en producción-shadow |

**No se reordenaron fases** — no se encontró razón técnica demostrada en el repo que justifique alterar el orden del Plan Maestro §16.

---

## I. Cross-referencia de conceptos (sin cambios respecto a V1, reafirmado)

Confirmado nuevamente que el código distingue correctamente: Trading Equity vs Withdrawable Balance vs Treasury Liquidity vs Settled Cash; Trader Intelligence vs Broker Risk vs Routing Policy vs Book Assignment vs A-Book execution; Market Data Provider vs Liquidity Provider vs Payment Provider. Ver V1 §5 para el detalle completo — no cambió en esta revisión.

---

## J. Definición ejecutiva del estado real del broker

**Money Broker hoy NO es:**
- un broker terminado
- un broker en staging
- un broker en producción
- un A-Book real

**Money Broker hoy SÍ es**, con la evidencia reunida en V1 y V1.1:

> Un broker B-Book local funcional, con un núcleo de trading y accounting maduro y verificado localmente (orden, ejecución, margen, PnL, stopout, ledger — todos con evidencia de tests real y, en el caso del stopout fail-safe, con evidencia manual de sesiones reales de horas sin ninguna liquidación falsa). El market data Forex está certificado y cerrado, con evidencia de código, tests y una sesión manual real de más de 4 horas. Pero el broker todavía está incompleto en: certificación de market data crypto, features de orden retail (limit/stop/partial close), compliance configurable por jurisdicción, AML, broker economics completo (swap/overnight), integración con un motor de pagos/tesorería externo, infraestructura de staging ejercitada realmente, y cualquier forma real de ejecución externa (A-Book/LP). Ninguno de estos gaps es una sorpresa de esta auditoría — todos estaban ya nombrados, con distinto nivel de detalle, en el Plan Maestro Unificado V2 del propio proyecto.

---

## K. Inconsistencias restantes / NEEDS EVIDENCE

- **Binance HTTP 451**: confirmado manualmente por el usuario, pero sin un archivo de log específico de esa sesión disponible para verificación directa por mí en este bloque — la ocurrencia se acepta como manual evidence, no como repo evidence, exactamente como pide la regla de clasificación.
- **Trader Intelligence (fila 29)**: sin test file dedicado confirmado por nombre propio — la cobertura indirecta vía tests BOOK-06k no fue verificada línea por línea en este bloque. NEEDS EVIDENCE para una afirmación de "verified local" más fuerte.
- **`broker_monitoring.py`**: cobertura de test directa no confirmada con un archivo de test propio identificado — NEEDS EVIDENCE, heredado de V1, sin resolver en esta revisión.
- **External Payment/Treasury Engine** (`treasury_engine`): por diseño, cero evidencia recolectada — no fue inspeccionado, per instrucción explícita del usuario. Cualquier afirmación sobre su estado requeriría una auditoría dedicada y separada.

---

*(Documento generado en modo solo lectura. Cero modificaciones a código, tests, modelos o migraciones. Cero git add/commit/tag/push.)*
