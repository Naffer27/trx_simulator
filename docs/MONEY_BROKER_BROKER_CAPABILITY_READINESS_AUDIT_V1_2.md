# Money Broker — Broker Capability & Readiness Audit V1.2

> **Supersedes V1.1 for current project readiness state.** V1 y V1.1 quedan intactos como evidencia histórica — ninguno fue modificado ni borrado. V1.2 es la versión de control operativo consolidada: incorpora todo lo correcto de V1.1 sin degradarlo, y agrega las barras B-Book MVP / Private Staging, la cola de ejecución, el dominio de cada capacidad y la deuda de evidencia.

**Fecha:** 2026-09-02 (consolidación sobre V1.1, mismo día — ningún código ni capability cambió desde V1.1)
**Tipo:** Documentación únicamente. Cero modificaciones a código, tests, modelos o migraciones. Cero git.

---

## ⭐ NEXT 3 BLOCKS

```
1. GOLDEN-MARKETDATA-CRYPTO-01   — certificar proveedor crypto definitivo
2. FIX-SNAPSHOTS-CONTRACT-SIZE-01 — corregir bug ops/reporting (barato, aislado)
3. ORDER-MANAGEMENT-V2A          — Pending Orders (Buy/Sell Limit, Buy/Sell Stop)
```
*(Orden final validado — ver §J para la cola completa de 10 bloques con dependencias.)*

---

## A. Las cuatro barras — qué mide cada una (no mezclar)

| Barra | Qué mide | Techo objetivo | Incluye |
|---|---|---|---|
| **Overall Broker Readiness** | Madurez contra el proyecto COMPLETO (las 40 capacidades, incluyendo A-Book/Copy Trading/Compliance/Producción) | maturity 5 | Las 40 capacidades sin excepción |
| **B-Book Local MVP Readiness** | Qué tan cerca está la PRIMERA versión local operativa (broker B-Book funcional, sin A-Book ni staging) | maturity 3 (= 100%, el objetivo es VERIFIED LOCAL, no producción) | 26 capacidades específicas — ver §B |
| **Private Staging Readiness** | Qué tan listo está para intentar un deploy real a una VPS privada de staging | maturity 3 | 15 ítems de infraestructura+prerequisito MVP — ver §C |
| **Production Readiness** | Madurez contra el lanzamiento real | maturity 5 | Las 40 capacidades — matemáticamente igual a Overall (mismo numerador y denominador) |

---

## B. Overall Broker Readiness

```
Money Broker Overall Readiness
█████████░░░░░░░░░░░░░░░  36.5%   (73 / 200 puntos de madurez)
```
**Delta vs V1.1:** Previous 36.5% → Current 36.5% → **Delta +0.0 pts**. Ningún código ni capability cambió desde V1.1 — el score no sube solo por mejorar documentación, per instrucción explícita.

---

## C. B-Book Local MVP Readiness (NUEVO)

**Definición del set** (26 capacidades, tomadas literalmente de la lista del usuario, mapeadas a filas de la matriz de 40 — excluye explícitamente A-Book real, LP, external hedge lifecycle, LP reconciliation, routing híbrido avanzado, Book Authority avanzada para A-Book, Copy Trading, producción real y staging real):

| # | Capability | Maturity | Nota |
|---|---|---|---|
| 1 | Onboarding | 3 | — |
| 2 | KYC | 3 | Sub-componente propio, sin mezclar con AML (AML queda fuera del alcance MVP) |
| 3 | 2FA | 3 | — |
| 4 | Account/Product config | 3 | — |
| 5 | Market data Forex | 3 | VERIFIED LOCAL completo |
| 6 | Market data Crypto | 2 | Sin certificar |
| 7 | Instrument catalog (aplicable) | 2 | Catálogo runtime (symbol_specs.py); el catálogo DB dormido no es "aplicable" a un B-Book local |
| 8 | Pricing/Spread/Commission | 3 | — |
| 9 | Swap/Overnight | 0 | No existe |
| 10 | Market orders | 3 | — |
| 11 | Pending orders | 0 | No existe |
| 12 | Partial close | 0 | No existe |
| 13 | Execution | 3 | — |
| 14 | Leverage/Margin | 3 | — |
| 15 | PnL/Equity | 3 | — |
| 16 | Margin call/Stop-out | 3 | — |
| 17 | Ledger/Accounting | 3 | — |
| 18 | Deposits | 3 | — |
| 19 | Withdrawals | 3 | — |
| 20 | Internal Treasury | 3 | Solo el interno — el External Payment/Treasury Engine no es parte del B-Book MVP local |
| 21 | B-Book accounting | 3 | — |
| 22 | Broker risk/exposure | 3 | Motor correcto (broker_exposure.py); ver bug ops-only en snapshots.py como nota, no como reductor de esta fila |
| 23 | Support/history | 2 | Tickets reales (2-3) + historial existe pero sin export — se usa 2 |
| 24 | Security/audit | 3 | — |
| 25 | Trader UI base | 2 | UI funcional, sin personalización (esa parte es V2, fuera de MVP) |
| 26 | Golden Scenarios | 1 | Ver metodología abajo |

**Metodología de "Golden Scenarios" (única entrada que no es una fila 1-40 directa):** de los 9 sub-escenarios nombrados en el Plan Maestro §12 (Forex; Margin Call/Stop-out; Crypto BTC/ETH; Gold/metals; producto ECN; producto No-Commission; producto VIP; SL/TP sync de chart; ciclo completo depósito→trade→close→PnL→ledger→withdrawal), **2 están sólidamente cerrados** (Forex — evidencia de §Forex row; Stop-out mechanics — evidencia de fila 16), varios están **parcialmente evidenciados** por suites de test existentes pero nunca corridos como un walkthrough de aceptación unificado (ciclo completo, boundary de withdrawal), y varios están **totalmente sin verificar** (productos ECN/No-Commission/VIP, sync de SL/TP en el chart, crypto, gold/metals). Maturity asignada: **1 (FOUNDATION)** — conservador, disclosed, no inventado.

```
B-BOOK LOCAL MVP READINESS
████████████████░░░░░░░░  80.8%   (63 / 78 puntos — 26 capacidades × techo 3)
```

**Capacidades que impiden llegar a 100%** (8 de 26, todas por debajo de maturity 3):
- #6 Market data Crypto (2) — falta certificación
- #7 Instrument catalog aplicable (2) — falta unificación/confirmación de aplicabilidad
- #9 Swap/Overnight (0) — no existe
- #11 Pending orders (0) — no existe
- #12 Partial close (0) — no existe
- #23 Support/history (2) — falta export de extracto
- #25 Trader UI base (2) — sin personalización (fuera de alcance MVP por diseño, pero limita el techo de esta fila específica)
- #26 Golden Scenarios (1) — mayoría de sub-escenarios sin verificar

**Baseline:** V1.2 es el primer baseline oficial de esta barra — no existía en V1 ni V1.1.

---

## D. Private Staging Readiness (NUEVO)

**Definición del set** (15 ítems, per instrucción del usuario — incluye el gate de B-Book MVP como prerequisito, no exige A-Book):

| # | Ítem | Maturity | Evidencia / nota |
|---|---|---|---|
| 1 | B-Book Local MVP gates necesarios | 2 | 80.8% completo (§C) — redondeado conservador a 2/3 porque 8 capacidades siguen abiertas |
| 2 | VPS plan | 2 | `INFRA_PLAN_L1.md` detallado y code-ready; nunca ejecutado |
| 3 | PostgreSQL | 1 | Scripts de backup implementados; Postgres NO es la DB usada en dev/test local hoy (suite corre sobre SQLite) — sin ejercicio real como motor primario |
| 4 | Redis | 3 | Verificado local extensivamente esta sesión — rate limiter, cache de market data, uso real y continuo |
| 5 | Celery | 3 | Verificado local — Beat heartbeat, `observe_stuck_treasury_executions`, daemon offline de margen, 58 tests |
| 6 | Daphne | 3 | Verificado local — usado en las sesiones reales de aceptación manual (incl. la de 4h11m de §Forex) |
| 7 | Nginx/TLS | 1 | Config existe (`deploy/nginx/trx_sim.conf`), nunca ejecutado |
| 8 | SMTP (entrega real de email) | 1 | Tests usan `locmem` backend (fake); entrega real de SMTP **sin confirmar — NEEDS EVIDENCE** |
| 9 | Monitoring | 2 | Health endpoints reales; Sentry/UptimeRobot solo planificados |
| 10 | Backups | 2 | Backup local de Postgres implementado; offsite no implementado |
| 11 | Restore drill | 1 | Scripteado; nunca confirmado exitoso — gate autodeclarado en `INFRA_PLAN_L1.md` |
| 12 | Health checks | 3 | `/api/health/` + `/api/health/detail/` reales, 58 tests |
| 13 | Admin/ops tooling | 2 | 15 comandos + 2 runbooks reales; nunca ejercitados en incidente real |
| 14 | Secrets/config | 2 | Guard de producción real (`NOWPAYMENTS_IPN_SECRET` exigido si `DEBUG=False`), `test_no_hardcoded_secrets.py`; nunca exercised en entorno desplegado real |
| 15 | External provider connectivity necesaria | 2 | Massive + NowPayments verificados desde esta máquina; conectividad desde una IP de VPS real (incl. el propio riesgo 451 de Binance desde otra geografía) **sin verificar** |

```
PRIVATE STAGING READINESS
███████████████░░░░░░░░░  66.7%   (30 / 45 puntos — 15 ítems × techo 3)
```

**Blockers exactos** (por debajo de maturity 3, ordenados de más a menos débil):
1. **PostgreSQL** (1) — nunca ejercitado como motor primario real
2. **Nginx/TLS** (1) — config sin ejecutar
3. **SMTP** (1) — entrega real sin confirmar
4. **Restore drill** (1) — nunca confirmado exitoso (gate autodeclarado)
5. **B-Book MVP gates** (2) — 8 capacidades locales aún abiertas (§C)
6. **VPS plan** (2) — code-ready, sin ejecutar
7. **Monitoring** (2) — externo no conectado
8. **Backups** (2) — offsite pendiente
9. **Admin/ops tooling** (2) — sin ensayo real
10. **Secrets/config** (2) — sin ejercicio en entorno desplegado
11. **External provider connectivity** (2) — sin verificar desde IP de VPS

**Baseline:** V1.2 es el primer baseline oficial de esta barra — no existía en V1 ni V1.1.

---

## E. Production Readiness (sin cambios respecto a V1.1)

```
PRODUCTION READINESS
█████████░░░░░░░░░░░░░░░  36.5%   (73 / 200 puntos — matemáticamente igual al Overall Score)
```
Mide el lanzamiento real — techo objetivo maturity 5, mismo numerador/denominador que Overall. No se mezcla con B-Book MVP (techo 3, subset de 26 capacidades) ni con Private Staging (techo 3, 15 ítems de infra).

---

## F. Capability count por maturity (sin cambios respecto a V1.1)

| Maturity | Count (de 40) |
|---|---|
| 0 NOT STARTED | 9 |
| 1 FOUNDATION | 5 |
| 2 IMPLEMENTED | 11 |
| 3 VERIFIED LOCAL | 19 |
| 4 VERIFIED STAGING | 0 |
| 5 VERIFIED PRODUCTION | 0 |

---

## G. Matriz de 40 capacidades (conservada íntegra de V1.1, sin degradar)

| # | Capability | Real requirement | Current state | Maturity | Evidence | Evidence type | Known gaps | Blocking scope | Next gate |
|---|---|---|---|---|---|---|---|---|---|
| 1 | Legal/Jurisdiction/Compliance Config | Registro país/entidad, políticas de proveedor por jurisdicción, fail-closed | No existe ningún modelo/config | **0** | Grep exhaustivo, 0 hits; `models.py:2059` | repo | Toda la feature es greenfield | PRODUCTION | Diseñar COMPLIANCE-CONFIG-01 |
| 2 | Client onboarding | Registro, email verify, términos, beta gate | Real y wired end-to-end | **3** | 77/77 OK (corrida real) | tests | Sin staging | NON-BLOCKING | Deploy a staging |
| 3a | KYC (documentos) | Submit/approve/reject/resubmit auditado | Real, con cobertura de race conditions | **3** | 59/59 OK (1 skip) | tests | Sin staging | NON-BLOCKING | Deploy a staging |
| 3b | AML | Screening sanciones/PEP | No existe | **0** | Grep, 0 hits | repo | Feature completa ausente | PRODUCTION | Definir alcance |
| 3c | 2FA (trader-side) | Setup/verify/disable TOTP | Real, auditado | **3** | Incluido en 59/59 | tests | Sin staging | NON-BLOCKING | Deploy a staging |
| 4 | Account / Product config | Tipos de cuenta, challenges/funded | Real, con override de pricing por producto | **3** | 119/119 OK | tests | Sin staging | NON-BLOCKING | Deploy a staging |
| 5 | Market data Forex | Feed en vivo confiable, failover, fail-safe | Massive-only 4 pares, Finnhub retirado, guard anti-regresión | **3 — VERIFIED LOCAL completo** | Commit `c84876e`/tag `b2-massive-only-forex-runtime-v1`; suite dedicada + full suite 6415/0/0; log de aceptación 4h11m real | repo + tests + manual | Ninguno pendiente | NON-BLOCKING | — |
| 6 | Market data Crypto | Feed en vivo + failover, mismo estándar que Forex | Binance→Kraken→CoinGecko REST | **2** | `symbol_specs.py:174-196`, `feeds.py:2228-2288`; 0 test dedicado | repo | Binance HTTP 451 confirmado manualmente (no persistido en repo); sin certificación equivalente a Forex | VPS/PRODUCTION | GOLDEN-MARKETDATA-CRYPTO-01 |
| 7 | Instrument catalog | Fuente única de verdad | `symbol_specs.py` (15, 6 activos) + DB `Instrument` paralelo dormido | **2** runtime / **1** DB | Grep de `Instrument.objects`, 0 hits fuera de tests | repo | Dos catálogos sin sync automático | VPS (al activar router nuevo) | Unificar antes de `MARKET_DATA_ROUTER_ENABLED` |
| 8 | Pricing / Spread / Commission | Spread+markup, dinámico, comisión | Maduro, 14 archivos de test | **3** | Parte de suite 6415/0/0 | tests | `commission_for()` devuelve float, no Decimal | NON-BLOCKING | Auditoría Decimal-discipline aparte |
| 9 | Swap / Overnight Financing | Cargo/abono overnight | No existe, 0 hits reales | **0** | Grep exhaustivo | repo | Feature completa ausente | PRODUCTION | Definir política |
| 10 | Order management (Market) | Validación en capas | Real, en capas, solo mercado | **3** | Parte de suite 6415/0/0 | tests | Sin limit/stop | PRODUCTION (paridad) | Ver Order Mgmt V2 |
| 11 | Execution | Integridad de precio de ejecución | `_raw_exec_price()` única autoridad | **3** | 92 tests dedicados | tests | Sin modelo de slippage | HYBRID-A-BOOK | — |
| 12 | Pending orders | Limit/Stop entry | No existe | **0** | Grep, 0 hits | repo | Feature completa ausente | PRODUCTION | Order Mgmt V2A |
| 13 | Partial close | Reducir qty sin cerrar completo | No existe | **0** | `_order_close` solo id+symbol | repo | Feature completa ausente | PRODUCTION | Order Mgmt V2B |
| 14 | Leverage / Margin (general) | Cap por instrumento, leverage efectivo | Real, por asset class | **3** | 63 tests (fix03+fix04) | tests | Ninguno nuevo | NON-BLOCKING | — |
| 15 | PnL / Equity | Motor único sin fragmentación | `pnl_engine.py` canónico | **3** | 38 tests | tests | Ninguno | NON-BLOCKING | — |
| 16 | Margin Call / Stop-Out | Umbral configurable, fail-safe | RETAIL+CHALLENGE, fail-safe probado con log real | **3** | 14 tests + logs de 16h y 4h11m | tests + manual | Ninguno | NON-BLOCKING | — |
| 17 | Ledger / Accounting | Wallet idempotente, un solo escritor | Real, constraint DB (migración 0048) | **3** | Constraint citada | repo | Ninguno en el núcleo | NON-BLOCKING | — |
| 18 | Deposits | Webhook firmado, idempotente | NowPayments, HMAC-SHA512, idempotente | **3** | 81 tests | tests | Sin rail fiat | NON-BLOCKING | — |
| 19 | Withdrawals | Aprobación, límites, 2FA | Lifecycle completo; tope diario YA resuelto (eliminado) | **3** | 116 tests | tests | Sin rail fiat | NON-BLOCKING | — |
| 20a | External Payment/Treasury Engine | Servicio propio separado | EXISTS AS SEPARATE PROJECT — no auditado aquí | **N/A** | — | external-project-reference | Fuera de alcance | — | Auditoría dedicada, si se solicita |
| 20b | Money Broker ↔ External Payment Engine Integration | Integración real dentro de trx_sim | No existe | **0** | Grep, 0 hits | repo | Integración objetivo no existe | PRODUCTION | Diseño de integración |
| 21a | Internal/Operational Treasury | Ciclo completo, recuperación segura | El subsistema más maduro del repo | **3** | 34 archivos de test; runbook completo | repo + tests | Runbook nunca ejercitado contra infra real | VPS | Simulacro de incidente en staging |
| 22 | B-Book accounting | PnL de contraparte, idempotente | Real, constraint DB, incl. floating | **3** | Constraint + docstring citados | repo | Ninguno específico | NON-BLOCKING | — |
| 23 | Broker Risk / Exposure | Exposición gross/net, visibilidad | `broker_exposure.py` correcto; `snapshots.py` con bug ops-only | **3** (motor) | `test_broker_exposure_engine.py` | repo + tests | Bug ops/reporting en snapshots.py (no financiero) | LOCAL | FIX-SNAPSHOTS-CONTRACT-SIZE-01 |
| 24 | Routing V2 | Política real de asignación de book | Modelo real, decisión hardcodeada a INTERNAL | **1** | `routing_engine.py`, 9 tests BOOK-06k | repo + tests | Cero lógica de decisión real | HYBRID-A-BOOK | BOOK-06k.5 |
| 25 | Book Authority / Manual Override | Override auditable de staff | Solo la forma de auditoría existe | **1** | `models.py:2609-2617` | repo | Cero override real | HYBRID-A-BOOK | Diseño de Book Authority |
| 26-28 | A-Book/LP, hedge lifecycle, LP reconciliation | Conexión real a LP, reconciliación | Simulación profunda, cero conectividad real | **1/0/0** | `liquidity_engine.py`, `dealing_desk.py`, 35 tests | repo + tests | No es A-Book por definición del plan | HYBRID-A-BOOK | LP sandbox adapter real |
| 29 | Trader Intelligence | Scoring, recomienda sin controlar | Real, conectado, llamado tras cada cierre | **2** | `intelligence_engine.py`, `risk_engine.py:711-728` | repo | Sin test dedicado confirmado — EVIDENCE DEBT | NON-BLOCKING | Confirmar cobertura |
| 30 | Copy Trading | Master/follower | No existe | **0** | Grep, 0 hits | repo | Feature completa ausente | NON-BLOCKING (fuera MVP) | Build vs Buy |
| 31 | Financial Admin Dashboard | Vista consolidada | 4 dashboards reales, no consolidados | **2** | 99 tests relacionados | repo + tests | Fragmentado | NON-BLOCKING | Consolidación |
| 32 | Trader UI / customization | Temas, colores configurables | UI base real; sin personalización | **2** base / **0** V2 | `dashboard.html` 4261 líneas | repo | Cero de V2 existe | NON-BLOCKING | Trader UI V2 |
| 33 | Mobile / responsive | Responsive real, PWA | Básico, sin PWA | **1-2** | Viewport+Bootstrap5+1 media-query | repo | Sin PWA | NON-BLOCKING | — |
| 34 | Admin / Ops tooling | Comandos, runbooks | 15 comandos, 2 runbooks reales | **2-3** | Listado directo | repo | Sin ejercicio en incidente real | VPS | Ensayo real |
| 35a | Support tickets | Sistema de tickets | Real | **2-3** | 24 tests | tests | Ninguno mayor | NON-BLOCKING | — |
| 35b | Statements / History export | CSV/PDF descargable | Historial existe; export no | **2** hist / **0** export | Grep negativo | repo | Sin export | NON-BLOCKING | Implementar export |
| 36 | Security / Rate limiting / Audit trail | Rate limiting real, audit completo | Maduro, gap corregido esta sesión | **3** | Full suite 6415/0/0 post-fix | tests | Ninguno pendiente | NON-BLOCKING | — |
| 37 | Monitoring / Observability | Health checks, monitoreo externo | Health endpoints reales; externo no conectado | **2-3** | 58 tests | tests | Sentry/UptimeRobot sin conectar | VPS | Conectar |
| 38 | Backups / Restore / DR | Backup+restore probados de verdad | Scripts reales; restore drill sin confirmar | **2** | `INFRA_PLAN_L1.md` | repo | Restore drill sin confirmar | VPS/PRODUCTION | Ejecutar drill con éxito |
| 39a | VPS / Staging readiness | Deploy real de punta a punta | Plan de infra detallado; cero corrida real | **2** | `INFRA_PLAN_L1.md`, `SMOKE_TEST_K3_RESULTS.md` | repo | Ningún VPS provisionado | VPS | Deploy real + smoke test |
| 39b | Full suite (precondición técnica) | Suite en verde | 6415 tests, 0/0, 9 skipped | **3** | Corrida real post AUDIT04B-fix | tests | Ninguno | NON-BLOCKING | — |
| 40 | Production readiness (rollup) | Gates §17 cerrados | Disciplina fuerte local; cero staging/producción | **1** | Comparación vs §17 | repo | Compliance(0), integración(0), VPS(2) | PRODUCTION | Cerrar Fases 3-6 |

---

## H. Capability Domain (NUEVO)

| Domain | Capacidades |
|---|---|
| **Trading** | #4 Account/Product config, #8 Pricing, #9 Swap, #10 Order mgmt, #11 Execution, #12 Pending orders, #13 Partial close, #30 Copy Trading |
| **Market Data** | #5 Forex, #6 Crypto, #7 Instrument catalog |
| **Risk** | #14 Leverage/Margin, #16 Stop-out, #23 Broker Risk/Exposure, #29 Trader Intelligence |
| **Accounting** | #15 PnL/Equity, #17 Ledger, #22 B-Book accounting, #31 Financial Admin Dashboard |
| **Payments** | #18 Deposits, #19 Withdrawals, #20b Payment Engine integration |
| **Treasury** | #21a Internal Treasury (#20a External Engine = fuera de dominio, referencia externa) |
| **Compliance** | #1 Compliance Config, #2 Onboarding, #3 KYC/AML/2FA |
| **UI** | #32 Trader UI, #33 Mobile |
| **Infrastructure** | #34 Admin/Ops, #35 Support/Statements, #36 Security/Audit, #37 Monitoring, #38 Backups/DR, #39a VPS, #40 Production rollup |
| **Routing** | #24 Routing V2, #25 Book Authority |
| **External Execution** | #26 A-Book/LP, #27 Hedge lifecycle, #28 LP reconciliation |

---

## I. Readiness dashboard por grupo (conservado de V1.1)

| Grupo | Maturity | Estado | Top blocker | Evidence type |
|---|---|---|---|---|
| CORE TRADING | 3 | PASS | Falta Order Mgmt V2 | tests |
| FOREX MARKET DATA | 3 | PASS (completo) | Ninguno | repo+tests+manual |
| CRYPTO MARKET DATA | 2 | PARTIAL | Certificar proveedor definitivo | repo+manual |
| CLIENT ACCOUNTING | 3 | PASS | Bug ops en snapshots.py (no financiero) | repo+tests |
| PAYMENTS | 3 | PASS | Solo cripto, sin rail fiat | tests |
| INTERNAL TREASURY | 3 | PASS | Runbook nunca ejercitado en infra real | repo+tests |
| EXTERNAL PAYMENT ENGINE INTEGRATION | 0 | NOT READY | Integración no existe dentro de trx_sim | repo |
| BROKER ECONOMICS | 2 | PARTIAL | Swap/overnight = 0 | repo |
| COMPLIANCE CONFIG | 0 | NOT READY | No existe | repo |
| AML | 0 | NOT READY | No existe | repo |
| ORDER MANAGEMENT V2 | 1 | PARTIAL | Solo Market existe | repo |
| ROUTING | 1 | NOT READY | Decisión hardcodeada a INTERNAL | repo+tests |
| BOOK AUTHORITY | 1 | NOT READY | Sin override manual | repo |
| A-BOOK / LP | 1 | NOT READY | Cero conectividad real | repo+tests |
| TRADER INTELLIGENCE | 2 | PARTIAL | Sin test dedicado confirmado | repo |
| TRADER UI | 2 | PARTIAL | Sin personalización | repo |
| COPY TRADING | 0 | NOT READY (fuera MVP) | Build vs Buy pendiente | repo |
| INFRA / VPS | 2 | NOT READY | Cero corrida real en VPS | repo |
| PRODUCTION | 1 | NOT READY | Ningún gate §17 cerrado | repo |

---

## J. NEXT EXECUTION QUEUE

Se validó el orden propuesto (10 bloques) contra dependencias reales del repo. **No se encontró ninguna dependencia dura que fuerce reordenar** — se detectaron 2 dependencias de diseño (no bloqueantes técnicamente) anotadas en los bloques 5 y 9.

**1. GOLDEN-MARKETDATA-CRYPTO-01**
- Why now: cierra la Fase 2A del Plan Maestro; el riesgo 451 ya está confirmado manualmente, falta decidir proveedor.
- Depends on: nada bloqueante.
- Definition of Done: proveedor crypto definitivo elegido y certificado con el mismo estándar que Forex (test dedicado + sesión manual real).
- Expected maturity delta: #6 Market data Crypto 2→3.
- Which bar moves: Overall (+1pt→37.0%), B-Book MVP (+1pt→64/78=82.1%), grupo Market Data, dashboard CRYPTO MARKET DATA.
- Blocking scope: VPS/PRODUCTION.

**2. FIX-SNAPSHOTS-CONTRACT-SIZE-01**
- Why now: barato, aislado, ops-only — buen candidato a cerrar temprano sin abrir superficie de riesgo financiero.
- Depends on: nada.
- Definition of Done: `snapshots.py::_position_data()` multiplica por `contract_size`; los 4 consumidores confirmados (admin.py, tasks.py, views.py x2) muestran números correctos.
- Expected maturity delta: ninguno (fila #23 ya está en 3) — mejora calidad/confianza del dato, no el score.
- Which bar moves: ninguna barra numérica; remueve un ítem de Known Gaps.
- Blocking scope: LOCAL.

**3. ORDER-MANAGEMENT-V2A — Pending Orders**
- Why now: paridad de features retail, no depende de nada más en la cola.
- Depends on: nada bloqueante (infraestructura de validación de orden ya existe).
- Definition of Done: Buy/Sell Limit, Buy/Sell Stop implementados, validados, con tests dedicados.
- Expected maturity delta: #12 0→3.
- Which bar moves: Overall (+3pt→39.5%), B-Book MVP (+3pt→66/78=84.6%), Core Trading, ORDER MANAGEMENT V2 dashboard row.
- Blocking scope: PRODUCTION (paridad).

**4. ORDER-MANAGEMENT-V2B — Partial Close**
- Why now: paridad de features retail; comparte superficie de código con V2A (consumers.py) — secuenciar después de V2A es recomendado por diseño, no por dependencia dura.
- Depends on: ninguna dependencia técnica dura de V2A; secuencial por prudencia de diseño.
- Definition of Done: `_order_close` acepta `qty` parcial, con tests dedicados.
- Expected maturity delta: #13 0→3.
- Which bar moves: igual que #3.
- Blocking scope: PRODUCTION (paridad).

**5. GOLDEN-BROKER-SCENARIOS-REMAINING**
- Why now: cierra la Fase 2B (Golden Acceptance).
- Depends on: **#1 (crypto certificado)** es dependencia dura para el sub-escenario crypto. Los sub-escenarios de producto (ECN/No-Commission/VIP) y SL/TP sync **no dependen técnicamente** de Pending Orders/Partial Close (#3/#4) — *nota de reordenamiento posible*: si se prioriza cerrar Golden Acceptance más rápido, este bloque podría adelantarse a justo después de #1, corriendo en paralelo con #3/#4. Se mantiene el orden del usuario porque también es válido priorizar paridad de features primero.
- Definition of Done: los 9 sub-escenarios del Plan Maestro §12 verificados manualmente, con evidencia registrada.
- Expected maturity delta: Golden Scenarios (pseudo-ítem, solo dentro de B-Book MVP) 1→3.
- Which bar moves: B-Book MVP únicamente (+2 en el sum local → 68/78=87.2%) — no mueve el Overall de 40 capacidades porque Golden Scenarios no es una fila propia de esa matriz.
- Blocking scope: LOCAL (cierre de aceptación).

**6. PAYMENT-ENGINE-INTEGRATION-AUDIT**
- Why now: es diagnóstico/diseño, no requiere que nada más esté cerrado.
- Depends on: nada.
- Definition of Done: Design Lock de la integración Money Broker↔External Payment Engine (dentro de trx_sim), sin tocar `treasury_engine`.
- Expected maturity delta: **ninguno todavía** — este bloque es auditoría/diseño; la implementación real (que movería #20b de 0→2) sería un bloque posterior.
- Which bar moves: ninguna todavía.
- Blocking scope: PRODUCTION.

**7. BROKER-ECONOMICS-SWAP-01**
- Why now: necesario para Broker Economics completo.
- Depends on: nada.
- Definition of Done: depende del alcance — si es solo definición de política de producto (sin código), no mueve maturity; si incluye un modelo/campo mínimo, mueve #9 0→1.
- Expected maturity delta: 0→1 (foundation) si incluye código; 0→0 si es solo política.
- Which bar moves: Overall (+0 a +1pt), B-Book MVP (+0 a +1pt), Broker Economics group.
- Blocking scope: PRODUCTION.

**8. COMPLIANCE-CONFIG-01**
- Why now: necesario antes de cualquier lanzamiento multi-jurisdicción.
- Depends on: nada.
- Definition of Done: primer modelo de jurisdicción/provider-policy con fail-closed y audit trail.
- Expected maturity delta: #1 0→1 (foundation, si es una primera versión) o 0→2 (si queda completo y wired).
- Which bar moves: Overall, Compliance group.
- Blocking scope: PRODUCTION.

**9. AML-FOUNDATION-01**
- Why now: necesario antes de operar con dinero real en jurisdicción seria.
- Depends on: **recomendado secuenciar después de #8** si las reglas AML van a vivir dentro del mismo policy engine de compliance — dependencia de diseño, no estrictamente técnica (podría construirse standalone si se prefiere).
- Definition of Done: primer screening real (sanciones/PEP) conectado al onboarding/KYC.
- Expected maturity delta: #3 (AML sub-componente) 0→1 o 0→2.
- Which bar moves: Overall, Compliance group.
- Blocking scope: PRODUCTION.

**10. PRIVATE-VPS-STAGING**
- Why now: es el intento de deploy real — todo lo anterior son gates de preparación, no bloqueos técnicos duros para EMPEZAR a preparar infraestructura (el trabajo de `INFRA_PLAN_L1.md` puede prepararse en paralelo con los bloques 1-9), pero el Plan Maestro exige cerrar MUST-TEST local antes de intentarlo de verdad.
- Depends on: B-Book MVP en un estado razonable (§C) + los 15 ítems de §D en mejor estado, especialmente PostgreSQL/Nginx/SMTP/restore-drill (los 4 más débiles).
- Definition of Done: deploy real ejecutado, smoke test corrido en ese entorno, primera capacidad certificable como VERIFIED STAGING (maturity 4).
- Expected maturity delta: potencialmente decenas de puntos — es el primer bloque capaz de mover CUALQUIER fila a maturity 4, algo que hoy es estructuralmente imposible (regla de "nadie recibe 4").
- Which bar moves: Private Staging Readiness directamente; Overall y Production indirectamente cuando las filas empiecen a subir a 4.
- Blocking scope: VPS/PRODUCTION.

---

## K. Evidence Debt

Capacidades que **parecen existir** (código real, conectado) pero **no pueden recibir maturity 3** por falta de evidencia dedicada:

| Capacidad | Maturity actual | Evidencia faltante | Camino de verificación más barato |
|---|---|---|---|
| **Trader Intelligence** (#29) | 2 | Sin test file dedicado confirmado por nombre propio (solo cobertura indirecta vía tests BOOK-06k) | Correr/confirmar explícitamente que la suite BOOK-06k ejercita `intelligence_engine.py::compute_metrics()` directamente, o escribir un test mínimo confirmatorio |
| **`broker_monitoring.py`** | Implícito en #23 (3), pero sin cobertura directa propia confirmada | Sin archivo de test identificado por nombre propio | Grep dirigido de `broker_monitoring` en `simulator/tests/`, o test mínimo de sus funciones de agregación read-only |
| **Golden Scenarios — sub-escenarios de producto** (ECN/No-Commission/VIP, SL/TP sync) | 1 (dentro de B-Book MVP) | Sin sesión de aceptación manual registrada por producto | 3 sesiones manuales cortas, una por tipo de cuenta, confirmando spread/commission contra spec |
| **SMTP — entrega real de email** | 1 (dentro de Private Staging) | Tests usan `locmem` (fake); sin confirmación de un servidor SMTP real configurado/probado | Enviar un email de prueba real desde el entorno de staging una vez exista, o confirmar la config SMTP en `settings.py` fuera de tests |

No se encontraron más candidatos claros en esta revisión — el resto de capacidades con maturity 2 tienen una razón explícita distinta (código sin ejercitar en producción/staging, no "parece existir pero no se puede probar").

---

## L. Plan Maestro alignment (conservado de V1.1)

| Fase | Bloque | Estado |
|---|---|---|
| 2A | Market Data — Forex | **CLOSED / VERIFIED LOCAL** |
| 2A | Market Data — Crypto | **IN PROGRESS** |
| 2B | Golden Acceptance | **IN PROGRESS** |
| 3 | Payment Engine integration | **PENDING** |
| 4 | Private VPS Staging | **PENDING** |
| 5 | Broker Economics | **PARTIAL** |
| 6 | Compliance Config | **NOT STARTED** |
| 7 | Trader UI V2 | **NOT STARTED** (base existe) |
| 8 | Copy Trading | **NOT STARTED** |
| 9 | Routing V2 | **FOUNDATION** |
| 10 | Book Authority | **FOUNDATION** |
| 11 | A-Book real | **NOT BUILT** |
| 13 | Trader Intelligence | **Más avanzado que el roadmap sugería** |

No se reordenaron fases del Plan Maestro. §J (arriba) es el desglose accionable de las Fases 2A(resto)/2B/3/5/6 inmediatas — no reemplaza al Plan Maestro, lo hace ejecutable en el corto plazo.

---

## M. Definición ejecutiva (conservada de V1.1)

**Money Broker hoy NO es:** un broker terminado · un broker en staging · un broker en producción · un A-Book real.

**Money Broker hoy SÍ es:** un broker B-Book local funcional, con un núcleo de trading y accounting maduro y verificado localmente (80.8% de B-Book Local MVP Readiness), market data Forex certificado, pero todavía incompleto en market data crypto, features de orden retail (limit/stop/partial close), compliance configurable, AML, broker economics completo (swap), integración de pagos externa, e infraestructura de staging real (66.7% de Private Staging Readiness, con Postgres/Nginx/SMTP/restore-drill como las piezas más débiles).

---

## N. Inconsistencias restantes / NEEDS EVIDENCE

- **Binance HTTP 451** — confirmado manualmente, sin log específico disponible para verificación directa.
- **SMTP real** — sin confirmación de entrega real fuera del backend de test `locmem` (nuevo hallazgo de V1.2, ver §K).
- **Trader Intelligence / `broker_monitoring.py`** — evidence debt formal, ver §K.
- **External Payment/Treasury Engine** (`treasury_engine`) — cero evidencia por diseño, no inspeccionado.

---

*(Documento generado en modo solo lectura. Cero modificaciones a código, tests, modelos o migraciones. Cero git add/commit/tag/push.)*
