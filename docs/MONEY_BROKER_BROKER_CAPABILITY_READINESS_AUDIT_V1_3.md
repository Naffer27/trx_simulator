# Money Broker — Broker Capability & Readiness Audit V1.3

## CANONICAL CURRENT READINESS DASHBOARD

> **Supersedes V1.2 and V1.2.1 for current state.** V1, V1.1, V1.2 y V1.2.1 quedan intactos como evidencia histórica — ninguno fue modificado ni borrado. V1.3 es un documento **completo y autosuficiente**: no remite a ningún documento anterior para ninguna información necesaria. Todo lo requerido para auditar el estado de Money Broker — métricas, matriz de 40 capacidades, gaps, blockers, cola de ejecución y horizonte — está contenido aquí.

**Fecha:** 2026-09-02 · **Tipo:** Documentación únicamente. Cero código. Cero tests. Cero modelos. Cero migraciones. Cero git.
**Ningún código ni capability cambió entre V1.2.1 y V1.3** — esta es una consolidación documental, no una nueva ronda de trabajo. Todas las cifras son idénticas a V1.2.1.

---

# PARTE I — EXECUTIVE CONTROL DASHBOARD

## MONEY BROKER — CURRENT HORIZON

```
B-BOOK LOCAL MVP READINESS
████████████████░░░░░░░░  80.8%   (63 / 78)

PRIVATE STAGING READINESS
███████████████░░░░░░░░░  66.7%   (30 / 45)

OVERALL BROKER READINESS
█████████░░░░░░░░░░░░░░░  36.5%   (73 / 200)

PRODUCTION READINESS
█████████░░░░░░░░░░░░░░░  36.5%   (73 / 200)
```

## ⭐ NEXT 3 BLOCKS

```
1. GOLDEN-MARKETDATA-CRYPTO-01    — certificar proveedor crypto definitivo
2. FIX-SNAPSHOTS-CONTRACT-SIZE-01 — corregir bug ops/reporting (barato, aislado)
3. ORDER-MANAGEMENT-V2A            — Pending Orders (Buy/Sell Limit, Buy/Sell Stop)
```

## Frase ejecutiva

> **Money Broker hoy es:** un broker B-Book local funcional. **NO** staging. **NO** production. **NO** A-Book real.

---

# PARTE II — ARITMÉTICA CANÓNICA

**Regla fija:** la única fuente de verdad para Overall/Production y el conteo por maturity es la lista canónica de 40 IDs (Parte III). La matriz de 40 capacidades es simultáneamente la fuente de evidencia Y la fuente de cálculo — no hay dos listas distintas.

### Count por maturity (canónico)

| Maturity | Count |
|---|---|
| 0 NOT STARTED | **8** |
| 1 FOUNDATION | **7** |
| 2 IMPLEMENTED | **9** |
| 3 VERIFIED LOCAL | **16** |
| 4 VERIFIED STAGING | **0** |
| 5 VERIFIED PRODUCTION | **0** |
| **Total** | **40** |

```
SUM_MATURITY = 8×0 + 7×1 + 9×2 + 16×3 = 0 + 7 + 18 + 48 = 73
OVERALL      = 73 / (40×5) × 100 = 73/200 × 100 = 36.5%
PRODUCTION   = 73 / (40×5) × 100 = 73/200 × 100 = 36.5%   (idéntico a Overall — mismo numerador/denominador)
```

---

# PARTE III — MATRIZ COMPLETA DE 40 CAPACIDADES

| ID | Capability | Domain | Real broker requirement | Money Broker current state | Mat. | Evidence | Evidence type | Known gap | Blocking scope | Next gate |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | Legal/Jurisdiction/Compliance Config | Compliance | Registro país/entidad, políticas de proveedor por jurisdicción, fail-closed | No existe ningún modelo/config — solo `KYCProfile.country` como texto libre sin política asociada | **0** | Grep exhaustivo (jurisdiction, compliance.policy, provider.policy) → 0 hits; `models.py:2059` | repo | Toda la feature es greenfield | PRODUCTION | Diseñar COMPLIANCE-CONFIG-01 |
| 2 | Client onboarding | Compliance | Registro, verificación de email, aceptación de términos, gating de beta | Real y wired end-to-end: registro, verify-email, accept-terms como gate delante de depósito/retiro/crear-cuenta/challenge, detección de términos obsoletos | **3** | `test_register_clean/test_terms_acceptance/test_email_verification/test_beta_access_gate/test_register_csrf/test_register_login_fix` → 77/77 OK | tests | Sin evidencia de staging | NON-BLOCKING | Deploy a staging |
| 3 | KYC / AML / 2FA | Compliance | Submit/approve/reject/resubmit auditado; screening AML; 2FA TOTP | KYC real (`KYCProfile`, ciclo completo, race conditions cubiertas) = 3; AML no existe = 0; 2FA real (setup/verify/disable, auditado) = 3. **Promedio del ID compuesto: (3+0+3)/3 = 2** | **2** | `test_audit03_compliance_trail + test_audit04a_2fa_trail` → 59/59 OK (1 skip Postgres-only); grep de AML → 0 hits | repo + tests | AML completamente ausente arrastra el promedio del ID; KYC/2FA individualmente están en 3 | PRODUCTION (por el sub-componente AML) | Definir alcance AML (AML-FOUNDATION-01) |
| 4 | Account / Product configuration | Trading | Tipos de cuenta, productos, challenges/funded | Real: `AccountProduct`, `ChallengeProduct` (reglas P1/P2 completas, funded terms, override de pricing por producto), `ChallengeEnrollment`, `FundedConfig` | **3** | `test_admin_challenge_control + test_challenge_purchase + test_account_products_flow` → 119/119 OK | tests | Sin evidencia de staging | NON-BLOCKING | Deploy a staging |
| 5 | Market data Forex | Market Data | Feed en vivo confiable, failover, fail-safe | Massive-only para EUR/USD, GBP/USD, USD/JPY, AUD/USD (arquitectura B2 de conexión compartida); Finnhub retirado del runtime Forex; guard contra regresión vía router dormido | **3 — VERIFIED LOCAL completo** | Commit `c84876e12744b424271ddd6d4eba2a8e615490a3` / tag `b2-massive-only-forex-runtime-v1`; suite dedicada + full suite 6415/0/0; log de aceptación manual real `/tmp/daphne_massive_only_acceptance_20260902_134316.log` (182 líneas, 4h11m: 0 Finnhub, 0 TimeoutError, 1 evento cold-start de 4 símbolos simultáneo, 0 liquidaciones) | repo + tests + manual | Ninguno pendiente | NON-BLOCKING | — |
| 6 | Market data Crypto | Market Data | Feed en vivo + failover, mismo estándar que Forex | BTCUSD/ETHUSD vía Binance→Kraken, REST fallback Binance→CoinGecko→Kraken; sin certificación equivalente a Forex | **2** | `symbol_specs.py:174-196`, `feeds.py:2228-2288`; cero test file dedicado a crypto | repo + manual | Binance HTTP 451 confirmado manualmente por el usuario (BTCUSD/ETHUSD, "Service unavailable from a restricted location") — no persistido en ningún log del repo, se acepta como manual operational evidence, no repo evidence | VPS/PRODUCTION | GOLDEN-MARKETDATA-CRYPTO-01 |
| 7 | Instrument catalog | Market Data | Fuente única de verdad de instrumentos | `symbol_specs.py`: 15 specs (6 enabled: 4 forex + 2 crypto) — es el catálogo runtime autoritativo. DB `Instrument` + `seed_instruments.py`: 15 filas en paralelo, nunca leído por ningún path de pricing/feed/orden en vivo (0 matches de `Instrument.objects` fuera de tests) | **2** | Lectura directa de `symbol_specs.py`; grep exhaustivo de `Instrument.objects` en `market_data/`, `spread_engine.py`, `consumers.py` → 0 hits | repo | Dos catálogos paralelos sin mecanismo de sincronización automática — riesgo de drift silencioso; el catálogo DB dormido no reduce este ID (no es el runtime real) pero es un gap arquitectónico anotado | VPS (al activar `MARKET_DATA_ROUTER_ENABLED`) | Unificar catálogos antes de activar el router nuevo |
| 8 | Pricing / Spread / Commission | Trading | Spread base+markup, dinámico, comisión configurable | Maduro: `spread_engine.py` (estático+dinámico vía `dynamic_spread.py`), `commercial_pricing.py`, `commission_for()` con fallback legacy documentado | **3** | 14 archivos de test dedicados (`test_spread_engine.py`, `test_dynamic_spread*.py`, `test_commercial_pricing*.py`, `test_pricing_context*.py` x6, `test_o6c1aa_unified_raw_execution_spread_fee.py`, `test_book05b_simulated_hedge_pricing.py`); parte de la suite 6415/0/0 | tests | `commission_for()` (consumers.py:2178) devuelve **float**, no Decimal — inconsistente con la disciplina Decimal reforzada en `pnl_engine.py` | NON-BLOCKING | Auditoría Decimal-discipline dedicada |
| 9 | Swap / Overnight Financing | Trading | Cargo/abono diario por posición abierta overnight | No existe — 0 código real. Todos los matches de "swap"/"overnight" en el repo son falsos positivos (comentarios de refactor, calendario de sesión de mercado `OVERNIGHT_CLOSURE`) | **0** | Grep exhaustivo repo-wide, 0 hits reales; 0 archivos `test_*swap*`/`test_*overnight*` | repo | Feature completa ausente, ni siquiera un stub o campo de modelo | PRODUCTION | BROKER-ECONOMICS-SWAP-01 |
| 10 | Order management | Trading | Validación en capas, tipos de orden | Real y en capas: allowlist→sesión de mercado→`get_validated_quote()` fail-safe→rate-limit 10/10s→SL/TP server-side→`_pretrade_check`→margin guard→riesgo→apertura atómica. Solo mercado, sin parámetro de tipo de orden en el payload | **3** | `simulator/consumers.py::TradingConsumer` (`order:new` L1365); parte de la suite 6415/0/0 | tests | Sin limit/stop (ver #12) | PRODUCTION (paridad) | ORDER-MANAGEMENT-V2A/V2B |
| 11 | Execution | Trading | Precio de ejecución con integridad garantizada | `_raw_exec_price()` es la única autoridad financiera, `source=="sim"` rechazado, separado estrictamente del markup client-facing | **3** | `test_o6c1aa_unified_raw_execution_spread_fee.py`(35), `test_o6c1w_price_integrity_gate.py`(40), `test_o6c1wb_live_execution_price_integrity.py`(17) = 92 tests dedicados | tests | Sin modelo de slippage — fill siempre al precio exacto cotizado | HYBRID-A-BOOK | — |
| 12 | Pending orders | Trading | Limit/Stop entry | No existe — 0 matches de `PendingOrder`/`LimitOrder`/`StopOrder` en modelos o consumers | **0** | Grep exhaustivo, 0 hits | repo | Feature completa ausente | PRODUCTION | ORDER-MANAGEMENT-V2A |
| 13 | Partial close | Trading | Reducir qty de una posición sin cerrarla completa | No existe — `_order_close` solo acepta `id`+`symbol`, nunca `qty` | **0** | `simulator/consumers.py::_order_close` (L2022); grep de "partial" → todos los hits son de otros dominios (pagos, stopout batch) | repo | Feature completa ausente | PRODUCTION | ORDER-MANAGEMENT-V2B |
| 14 | Leverage / Margin (general) | Risk | Cap por instrumento, leverage efectivo, margin-call | Real: `max_leverage` por asset class en `symbol_specs.py` (forex 500x, crypto 20x, metal/index 10-100x), `effective_leverage = min(account, spec)` | **3** | `test_fix03_margin_call_stopout_policy.py`(41), `test_fix04_maintenance_margin.py`(22) | tests | Ninguno nuevo (la corrección específica USD/JPY base/quote-aware ya está cerrada — ver #16) | NON-BLOCKING | — |
| 15 | PnL / Equity | Accounting | Motor único, sin fragmentación | `simulator/pnl_engine.py` — motor canónico único, documentado explícitamente como obligatorio para todo path real de PnL (unrealized WS, daemon, close manual, TP, SL, stop-out, liquidación) | **3** | `test_pnl_engine.py` (38 tests); consolidación post-fragmentación documentada | tests | Ninguno nuevo encontrado | NON-BLOCKING | — |
| 16 | Margin Call / Stop-Out | Risk | Umbral configurable, liquidación correcta, fail-safe ante precio faltante | Dos políticas reales: RETAIL (nivel de margen %) y CHALLENGE/FUNDED (drawdown desde peak). Fail-safe de precio (`get_validated_quote()` rechaza sim/stale) probado con evidencia manual real | **3** | `test_stopout_liquidation_outcome_integrity.py`(14); `risk_engine.py::check_equity_stopout()`; log de 16h (GOLDEN-MASSIVE-B2-STALE-01, 0 liquidaciones falsas, ~7.5h sin precio AUD/USD) + log de 4h11m (§5, 0 liquidaciones) | tests + manual | Ninguno nuevo | NON-BLOCKING | — |
| 17 | Ledger / Accounting | Accounting | Wallet con idempotencia real, un solo escritor | `simulator/broker_ledger.py` (BOOK-02), `Wallet.available_balance` documentado como materializado y de un solo escritor, idempotencia vía `UniqueConstraint` real (migración 0048) | **3** | Constraint de DB citada; docs BOOK_04/BOOK_05 confirman `Book.INTERNAL` como el único book real hoy | repo | Ninguno en el núcleo de ledger | NON-BLOCKING | — |
| 18 | Deposits | Payments | Webhook firmado, idempotente, multi-rail | NowPayments (solo cripto), HMAC-SHA512 verificado antes de leer DB, idempotente vía `select_for_update()`+flag `credited`, rate-limited. Distingue top-up regular de compra de challenge | **3** | `test_deposit.py`(8), `test_deposit_emails.py`(15), `test_deposit_status_challenge.py`(45), `test_nowpayments_secret.py`(13) = 81 tests | tests | Sin rail fiat — solo cripto | NON-BLOCKING (PRODUCTION si se exige fiat) | — |
| 19 | Withdrawals | Payments | Aprobación, límites, 2FA, sin doble pago | `WithdrawalRequest` con lifecycle completo, fondos reservados atómicamente al crear la solicitud, gates reales (KYC/email/términos/2FA/saldo/mínimo/rate-limit/solicitud-única/revisión admin). Tope diario: decisión de producto YA resuelta (eliminado, no bloqueado) | **3** | `test_withdrawals.py`(45), `test_withdrawal_status_emails.py`(20), `test_withdrawal_minimum.py`(9), `test_withdrawal_daily_limit.py`(14), `test_withdraw_2fa.py`(12), `test_withdraw_no_max_limit.py`(16) = 116 tests | tests | Sin rail fiat (igual que depósitos) | NON-BLOCKING | — |
| 20 | Payment Engine integration | Payments | Integración real (webhook, reconciliación) con un motor de pagos propio, separado, dentro de trx_sim | No existe — 0 matches de `PaymentEngine`/integración externa en `simulator/`. Lo que existe hoy es lo opuesto al target: `simulator/nowpayments.py` es un cliente de un procesador de terceros embebido directamente. **Nota:** el External Payment/Treasury Engine EXISTE como proyecto separado (`/Users/naffermoreno/Desktop/treasury_engine`) pero no fue inspeccionado ni auditado en ningún bloque — esta fila mide únicamente la integración dentro de trx_sim, nunca la existencia del proyecto externo | **0** | Grep, 0 hits; `trx_simulator/settings.py:955-1033` (guard de producción para NowPayments, concepto distinto) | repo | La integración objetivo no existe; el diseño actual (NowPayments embebido) requeriría extracción/reemplazo, no solo extensión | PRODUCTION | PAYMENT-ENGINE-INTEGRATION-AUDIT |
| 21 | Treasury / Settlement / Liquidity | Treasury | Ciclo completo con recuperación segura, nunca revivir dinero | El subsistema más maduro del repo: `TreasuryOperationRequest` con 7 tipos de operación, ciclo submit→review→execute→recover→cancel, TOTP-gated, detección de ejecuciones atascadas vía Celery Beat (15min, escalación a los 2700s), `mark_treasury_execution_failed()` nunca revive fondos. Esta fila mide el Treasury interno/operacional únicamente — el motor de pagos externo es un dominio distinto (ver #20) | **3** | 34 archivos de test dedicados (`test_o2e1_*` a `test_o4e4_*`); `docs/TREASURY_INCIDENT_RUNBOOK.md` completo, declara "ningún procedimiento es hipotético" (a nivel código) | repo + tests | El runbook no reclama haber manejado un incidente real en VPS/staging | VPS | Simulacro de incidente en staging real |
| 22 | B-Book accounting | Accounting | PnL de contraparte del broker, idempotente | `create_broker_counterparty_entry()` idempotente (constraint DB real, migración 0048), registra PnL de contraparte para todo trade cerrado incluyendo break-even exacto; `broker_floating_pnl` (no realizado) también existe, no solo realizado | **3** | `broker_ledger.py:56-86`; `snapshots.py:141`; `admin.py:4241-4242` | repo | Ninguno específico a esta área | NON-BLOCKING | — |
| 23 | Broker Risk / Exposure | Risk | Exposición gross/net, concentración, visibilidad de riesgo | `broker_exposure.py` (RISK-01) — fuente única de exposición no realizada, corrige un bug histórico real (4 sitios inconsistentes de cálculo de notional, 2 con bug de `contract_size` faltante). `broker_monitoring.py` — agregación read-only, umbrales de warning/crítico | **3** | `test_broker_exposure_engine.py`; docstring de RISK-01 documentando el hallazgo previo | repo + tests | `snapshots.py::_position_data()` (línea 55: `n = qty * price`, sin `contract_size`) tiene el MISMO bug sin corregir — **ops/reporting correctness bug, NO financial bug**: los 4 consumidores confirmados (`admin.py:4031` dashboard, `tasks.py:421` agregación, `views.py:332` gráfico de trader, `views.py:3038` timestamp de salud) son todos display/reporting, ninguno alimenta margen/PnL/stopout/validación de orden | LOCAL (fix barato y aislado) | FIX-SNAPSHOTS-CONTRACT-SIZE-01 |
| 24 | Routing V2 | Routing | Política real de asignación de book | Modelo real (`RoutingDecision`), caller real en `consumers.py` (detrás de `ROUTING_ENGINE_ENABLED=False`), pero la decisión es una constante hardcodeada: `Book.INTERNAL` es el único valor posible. Motores de política puros (BOOK-06k.1-4) existen pero están explícitamente sin conectar | **1** | `simulator/routing_engine.py`; `simulator/models.py:2582`; `trx_simulator/settings.py:767`; 9 archivos de test de la cadena BOOK-06k | repo + tests | Cero lógica de decisión real; BOOK-06k.5 (el bloque que conectaría todo) no existe | HYBRID-A-BOOK | BOOK-06k.5 |
| 25 | Book Authority / Manual Override | Routing | Decisión final auditable, override de staff con permisos | Solo existe la forma de auditoría (`RoutingDecision.book`, fila inmutable). Cero capacidad de override manual — sin modelo, sin permisos, sin UI | **1** | `simulator/models.py:2609-2617,2664`; grep negativo de override ligado a routing | repo | Toda la cadena "Manual/Risk Override" del Plan Maestro está ausente | HYBRID-A-BOOK | Diseño de Book Authority |
| 26 | A-Book / LP abstraction | External Execution | Conexión real a LP, confirmación/reconciliación | Infraestructura de simulación profunda y real (35 archivos de test BOOK-05/06): `LiquidityProvider`, `LiquidityDecision`, `LiquidityLedger`, `DealingDeskDecision` — todos con docstring propio disclaiming conectividad real. Sin adapter de LP, sin cliente de API externo | **1** | `simulator/liquidity_engine.py`, `dealing_desk.py`, `models.py:2693-2900+`; `docs/BOOK_05_IMPLEMENTATION_PLAN.md` | repo + tests | Por definición del Plan Maestro ("A-Book solo existe cuando riesgo real sale a un LP real"), esto **no es A-Book** sin importar el volumen de código | HYBRID-A-BOOK | LP sandbox adapter real |
| 27 | External hedge lifecycle | External Execution | Estados accepted/rejected/partial/full fill/cancel/timeout/retry | No existe como state machine — 0 matches de `external_order` o clase real de ejecución de Hedge | **0** | Grep exhaustivo, 0 hits | repo | Depende enteramente de que exista primero un LP real (#26) | HYBRID-A-BOOK | Junto con #26 |
| 28 | LP reconciliation | External Execution | Conciliación contra estado reportado por LP externo | No existe — no puede existir de forma significativa sin un LP real conectado (#26). Distinto de la reconciliación de proveedor de market-data (dominio separado) | **0** | Grep negativo | repo | Depende de #26 | HYBRID-A-BOOK | Junto con #26 |
| 29 | Trader Intelligence | Risk | Scoring de comportamiento, recomienda sin controlar el book | Real: `TraderScore` model, `intelligence_engine.py::compute_metrics()` (319 líneas), llamado tras cada cierre de posición real, alimenta `routing_profile`/`trader_class` como INPUT (no controla el book por sí solo, tal como exige el Plan Maestro) | **2** | `simulator/models.py:1464`, `intelligence_engine.py`, `risk_engine.py:711-728`, `admin.py:1319` | repo | Sin test file dedicado por nombre propio confirmado (solo cobertura indirecta vía tests BOOK-06k) — EVIDENCE DEBT (Parte VI) | NON-BLOCKING | Confirmar cobertura directa |
| 30 | Copy Trading | Trading | Master trader, followers, allocation, stop-copying | No existe — 0 matches de `copy_trading`/`CopyTrade`/`master_trader`/`follower` en todo el repo | **0** | Grep exhaustivo, 0 hits | repo | Feature completa ausente; decisión Build vs Buy pendiente | NON-BLOCKING (fuera de MVP explícitamente) | Decisión Build vs Buy |
| 31 | Financial Admin Dashboard | Accounting | Vista consolidada de economía del broker | 4 dashboards reales y separados en `admin.py` (revenue, control-center en vivo cada 10s con cache Redis 30s, analytics, treasury operacional) — no consolidados; el revenue dashboard excluye deliberadamente el PnL de contraparte B-Book | **2** | `admin.py:3797-3939,4353-4400,4583,3306`; 99 tests relacionados | repo + tests | Fragmentado en 4+ vistas; sin agregado de client equity/liabilities; sin volumen A-Book (no existe tampoco) | NON-BLOCKING | Consolidación (Plan Maestro Fase 14) |
| 32 | Trader UI / customization | UI | Temas, colores configurables, selector de mercados | UI real server-rendered (Bootstrap 5, `dashboard.html` 4261 líneas, buscador de cotizaciones, sidebar persistido en localStorage) — sin theme switcher, sin colores Long/Short configurables. Promedio del ID: base=2, V2/personalización=0 → (2+0)/2=1 | **1** | `simulator/templates/simulator/dashboard.html`, `base_app.html:8`; grep negativo de theme-switch JS | repo | Cero de lo que pide "Trader UI V2" (temas, favoritos/categorías, mejoras de Positions/Pending/Closed) existe | NON-BLOCKING (bloqueante solo para la fase Trader UI V2 específica) | Trader UI V2 |
| 33 | Mobile / responsive | UI | Responsive real, considerar PWA | Viewport meta presente, Bootstrap 5 (grid responsive por defecto), un solo media-query explícito. Sin PWA manifest | **1** | `base.html:7`, `base_app.html:7,354` | repo | Sin PWA; sin evidencia de QA móvil sistemático | NON-BLOCKING | — |
| 34 | Admin / Ops tooling | Infrastructure | Comandos operativos, admin customizado, runbooks | `admin.py` de 5862 líneas, 15 management commands reales (`assign_treasury_role`, `audit_instrument_profiles`, `audit_instrument_routes`, `audit_market_sessions`, `disable_2fa`, `market_data_status`, `populate_broker`, `probe_market_symbol`, `reset_peaks`, `seed_account_products`, `seed_broker_spread_configs`, `seed_instruments`, `seed_test_challenge_product`, `simulate_external_challenge_purchase`), runbooks reales (`BOOK06_CANARY_ROLLBACK_RUNBOOK.md`, `TREASURY_INCIDENT_RUNBOOK.md`) | **2** | Listado directo de `simulator/management/commands/` | repo | Sin evidencia de que estos runbooks se hayan ejercitado en un incidente real (solo documentados/ensayados) | VPS | Ensayo de runbook contra staging real |
| 35 | Support / Statements / History | Infrastructure | Sistema de tickets con estado/prioridad; historial/extracto de cuenta descargable | `SupportTicket` model real. Página de historial (`/history/`) existe. Exportación CSV/PDF de extracto NO existe. Promedio del ID: tickets=2, export=0 → (2+0)/2=1 | **1** | `simulator/models.py:2097`; `test_support_tickets.py` (24 tests); `simulator/templates/simulator/history.html`; grep negativo de `export_csv` | repo + tests | Sin capacidad de descargar extracto de cuenta | NON-BLOCKING | Implementar export |
| 36 | Security / Rate limiting / Audit trail | Infrastructure | Rate limiting real, audit trail financiero completo | Maduro y verificado esta sesión: `broker_audit.py` (decenas de EV_* event types), `ratelimit.py` (Redis real, fail-open), anti-fuerza-bruta admin login (O.4d-1) y TOTP treasury (O.4d-3) — incluyendo un gap real de aislamiento de test encontrado y corregido esta sesión (AUDIT04B-ORDER-FLAKE-01: claves Redis reales `admin_login_fail:*` persistían hasta 300s entre invocaciones de `manage.py test`, causando bloqueo 429 espurio en una segunda corrida — corregido con cleanup en setUp/tearDown) | **3** | Full suite 6415/0/0 (post-fix, esta sesión); `test_no_hardcoded_secrets.py`(3), `test_register_csrf.py`(10) | tests | Ninguno pendiente conocido | NON-BLOCKING | — |
| 37 | Monitoring / Observability | Infrastructure | Health checks, heartbeat, monitoreo externo | `GET /api/health/` y `/api/health/detail/` reales (incluyen señal de DB+Redis+backup); heartbeat de Celery Beat probado | **2** | `simulator/views.py:2573,2612`; `test_o4e2_celery_beat_heartbeat_foundation.py`(38), `test_o4e3_health_celery_beat_integration.py`(20) = 58 tests | tests | Sentry/UptimeRobot recomendados en `INFRA_PLAN_L1.md` pero NO conectados — solo planificados | VPS | Conectar monitoreo externo |
| 38 | Backups / Restore / DR | Infrastructure | Backup+restore probados de verdad, no solo scripteados | Scripts reales existen (`backup_postgres.sh`, `restore_postgres.sh`, `restore_drill.sh`, `media_restore_drill.sh` + systemd timers). Backup local de Postgres: implementado. Backup offsite: planificado, no implementado. El propio doc declara que el restore drill real "requiere al menos una corrida real y exitosa" | **2** | `docs/INFRA_PLAN_L1.md:25-28,242-330`; `deploy/scripts/*`, `deploy/systemd/*` | repo | Restore drill real nunca confirmado como ejecutado con éxito (gate autodeclarado); backup offsite de Postgres no implementado | VPS/PRODUCTION | Ejecutar `media_restore_drill.sh` con éxito documentado |
| 39 | VPS / Staging readiness | Infrastructure | Deploy real ejercitado de punta a punta | Plan de infra concreto y detallado (`INFRA_PLAN_L1.md`: Nginx+Daphne+PostgreSQL+Redis+Celery en un VPS, ~$20-25/mes, archivos de deploy "listos"). Cero evidencia de una corrida real en VPS/staging — el walkthrough funcional más completo (`SMOKE_TEST_K3_RESULTS.md`) declara explícitamente `Entorno: Local` | **2** | `docs/INFRA_PLAN_L1.md` completo; `docs/SMOKE_TEST_K3_RESULTS.md` (header de entorno); `docs/STAGING_READINESS_K4.md` (arquitectura, no ejecución). El resultado de la suite completa (6415 tests, 0 FAIL, 0 ERROR, 9 skipped) es **evidencia que respalda esta y otras filas verificadas por tests** — no es un ID canónico propio | repo + tests (indirecta) | Ningún VPS ha sido provisionado/ejercitado según evidencia del repo | VPS | Deploy real a VPS + smoke test en ese entorno |
| 40 | Production readiness (rollup) | Infrastructure | Todos los gates del Plan Maestro cerrados | Disciplina de ingeniería fuerte y consistente localmente (audit/design-lock antes de cada cambio financiero, separación estricta tests-pasan vs verificado-manualmente, ningún git por Claude) — pero cero ejecución en staging/producción en todo el repo | **1** | Comparación directa contra los gates de cierre del Plan Maestro (Parte VIII) | repo | Compliance-Config(0), integración Payment Engine(0), VPS(2, no ejecutado) — ninguno de los bloqueantes explícitos de producción está cerrado | PRODUCTION | Cerrar bloques 6-10 de la cola de ejecución (Parte VII) antes de reconsiderar |

**Verificación:** 40 filas presentes, IDs 1-40 sin omisiones ni repeticiones. Suma de maturity = 73 (ver Parte II).

---

# PARTE IV — B-BOOK LOCAL MVP READINESS (26 ítems)

**Definición del set:** capacidades necesarias para que Money Broker sea un broker B-Book local completo y funcional. Excluye explícitamente A-Book real/LP, external hedge lifecycle, LP reconciliation, routing híbrido avanzado, Book Authority avanzada, Copy Trading, producción real y staging real.

| # | Global ID | Capability | Current maturity | Required maturity | Gap | Next action |
|---|---|---|---|---|---|---|
| 1 | #2 | Onboarding | 3 | 3 | Ninguno | — |
| 2 | #3 (sub-componente KYC) | KYC | 3 | 3 | Ninguno | — |
| 3 | #3 (sub-componente 2FA) | 2FA | 3 | 3 | Ninguno | — |
| 4 | #4 | Account/Product config | 3 | 3 | Ninguno | — |
| 5 | #5 | Market data Forex | 3 | 3 | Ninguno | — |
| 6 | #6 | Market data Crypto | 2 | 3 | Certificar proveedor definitivo | GOLDEN-MARKETDATA-CRYPTO-01 |
| 7 | #7 | Instrument catalog (aplicable) | 2 | 3 | Confirmar aplicabilidad/unificar | Ver #7 en Parte III |
| 8 | #8 | Pricing/Spread/Commission | 3 | 3 | Ninguno | — |
| 9 | #9 | Swap/Overnight | 0 | 3 | No existe | BROKER-ECONOMICS-SWAP-01 |
| 10 | #10 | Market orders | 3 | 3 | Ninguno | — |
| 11 | #12 | Pending orders | 0 | 3 | No existe | ORDER-MANAGEMENT-V2A |
| 12 | #13 | Partial close | 0 | 3 | No existe | ORDER-MANAGEMENT-V2B |
| 13 | #11 | Execution | 3 | 3 | Ninguno | — |
| 14 | #14 | Leverage/Margin | 3 | 3 | Ninguno | — |
| 15 | #15 | PnL/Equity | 3 | 3 | Ninguno | — |
| 16 | #16 | Margin call/Stop-out | 3 | 3 | Ninguno | — |
| 17 | #17 | Ledger/Accounting | 3 | 3 | Ninguno | — |
| 18 | #18 | Deposits | 3 | 3 | Ninguno | — |
| 19 | #19 | Withdrawals | 3 | 3 | Ninguno | — |
| 20 | #21 | Internal Treasury | 3 | 3 | Ninguno | — |
| 21 | #22 | B-Book accounting | 3 | 3 | Ninguno | — |
| 22 | #23 | Broker risk/exposure | 3 | 3 | Ninguno (motor correcto; bug ops-only en snapshots.py no reduce este ítem) | FIX-SNAPSHOTS-CONTRACT-SIZE-01 (mejora calidad, no maturity) |
| 23 | #35 (sub-componente tickets+historial, excluye export) | Support/history | 2 | 3 | Export de extracto no existe | Implementar export |
| 24 | #36 | Security/audit | 3 | 3 | Ninguno | — |
| 25 | #32 (sub-componente base, excluye V2) | Trader UI base | 2 | 3 | Sin personalización (fuera de alcance MVP por diseño, pero limita el techo de este ítem) | Trader UI V2 (fuera de MVP) |
| 26 | *(sin Global ID — checklist transversal, Plan Maestro §12)* | Golden Scenarios | 1 | 3 | Mayoría de 9 sub-escenarios sin verificar (solo Forex y Stop-out mechanics sólidamente cerrados) | GOLDEN-BROKER-SCENARIOS-REMAINING |

```
B_BOOK_SCORE = 3+3+3+3+3+2+2+3+0+3+0+0+3+3+3+3+3+3+3+3+3+3+2+3+2+1 = 63
B_BOOK_MAX   = 26 × 3 = 78
B_BOOK_PERCENT = 63/78 × 100 = 80.77% → 80.8%
```

**Capacidades que impiden llegar a 100%** (8 de 26): #6 Crypto MD(2), #7 Instrument catalog(2), #9 Swap(0), #11 Pending orders(0), #12 Partial close(0), #23 Support/history(2), #25 Trader UI base(2), #26 Golden Scenarios(1).

---

# PARTE V — PRIVATE STAGING READINESS (15 ítems)

**Definición del set:** infraestructura + prerequisito de B-Book MVP necesarios para intentar un deploy real a una VPS privada de staging. No exige A-Book.

| # | Item | Current maturity | Target maturity | Evidence | Gap | Next action |
|---|---|---|---|---|---|---|
| 1 | B-Book MVP gates necesarios | 2 | 3 | Derivado de Parte IV: 80.8% completo, redondeado conservador porque 8 ítems siguen abiertos | 8 capacidades locales aún abiertas | Cerrar bloques 1-5 de la cola de ejecución (Parte VII) |
| 2 | VPS plan | 2 | 3 | `docs/INFRA_PLAN_L1.md` detallado y code-ready | Nunca ejecutado | PRIVATE-VPS-STAGING |
| 3 | PostgreSQL | 1 | 3 | Scripts de backup implementados para Postgres | NO es la DB usada en dev/test local hoy (suite corre sobre SQLite) — sin ejercicio real como motor primario | Provisionar y ejercitar Postgres real en staging |
| 4 | Redis | 3 | 3 | Verificado local extensivamente esta sesión — rate limiter, cache de market data, uso real y continuo | Ninguno local | — |
| 5 | Celery | 3 | 3 | Verificado local — Beat heartbeat, `observe_stuck_treasury_executions`, daemon offline de margen, 58 tests | Ninguno local | — |
| 6 | Daphne | 3 | 3 | Verificado local — usado en las sesiones reales de aceptación manual (incl. la de 4h11m de Forex) | Ninguno local | — |
| 7 | Nginx/TLS | 1 | 3 | Config existe (`deploy/nginx/trx_sim.conf`) | Nunca ejecutado | PRIVATE-VPS-STAGING |
| 8 | SMTP (entrega real de email) | 1 | 3 | Tests usan `locmem` backend (fake) | Entrega real de SMTP sin confirmar — NEEDS EVIDENCE (Parte VI) | Confirmar config real o enviar prueba desde staging |
| 9 | Monitoring | 2 | 3 | Health endpoints reales (`/api/health/`, `/api/health/detail/`); 58 tests | Sentry/UptimeRobot solo planificados, no conectados | Conectar monitoreo externo |
| 10 | Backups | 2 | 3 | Backup local de Postgres implementado | Offsite no implementado | Implementar backup offsite |
| 11 | Restore drill | 1 | 3 | Scripteado (`media_restore_drill.sh`) | Nunca confirmado exitoso — gate autodeclarado en `INFRA_PLAN_L1.md` | Ejecutar con éxito documentado |
| 12 | Health checks | 3 | 3 | `/api/health/` + `/api/health/detail/` reales, 58 tests | Ninguno local | — |
| 13 | Admin/ops tooling | 2 | 3 | 15 comandos + 2 runbooks reales | Nunca ejercitados en incidente real | Ensayo contra staging real |
| 14 | Secrets/config | 2 | 3 | Guard de producción real (`NOWPAYMENTS_IPN_SECRET` exigido si `DEBUG=False`), `test_no_hardcoded_secrets.py` | Nunca exercised en entorno desplegado real | Ejercitar en deploy real |
| 15 | External provider connectivity necesaria | 2 | 3 | Massive + NowPayments verificados desde esta máquina | Conectividad desde una IP de VPS real (incl. el propio riesgo 451 de Binance desde otra geografía) sin verificar | Verificar desde el entorno de staging |

```
STAGING_SCORE = 2+2+1+3+3+3+1+1+2+2+1+3+2+2+2 = 30
STAGING_MAX   = 15 × 3 = 45
STAGING_PERCENT = 30/45 × 100 = 66.67% → 66.7%
```

**Blockers exactos** (más débiles primero): PostgreSQL(1), Nginx/TLS(1), SMTP(1), Restore drill(1), luego el resto en maturity 2.

---

# PARTE VI — EVIDENCE DEBT

Capacidades que **parecen existir** (código real, conectado) pero **no pueden recibir maturity 3** por falta de evidencia dedicada:

| Capability | Current maturity | Evidence missing | Cheapest verification path |
|---|---|---|---|
| Trader Intelligence (#29) | 2 | Sin test file dedicado confirmado por nombre propio (solo cobertura indirecta vía tests BOOK-06k) | Confirmar que la suite BOOK-06k ejercita `intelligence_engine.py::compute_metrics()` directamente, o escribir un test mínimo confirmatorio |
| `broker_monitoring.py` | Implícito en #23 (=3), sin cobertura directa propia confirmada | Sin archivo de test identificado por nombre propio | Grep dirigido de `broker_monitoring` en `simulator/tests/`, o test mínimo de sus funciones de agregación read-only |
| Golden Scenarios — sub-escenarios de producto (#26 de la Parte IV) | 1 | Sin sesión de aceptación manual registrada por producto (ECN/No-Commission/VIP, SL/TP sync) | 3 sesiones manuales cortas, una por tipo de cuenta, confirmando spread/commission contra spec |
| SMTP — entrega real de email (ítem 8 de Parte V) | 1 | Tests usan `locmem` (fake); sin confirmación de un servidor SMTP real configurado/probado | Enviar un email de prueba real desde el entorno de staging una vez exista, o confirmar la config SMTP en `settings.py` fuera de tests |

No se encontraron más candidatos claros en esta revisión — el resto de capacidades con maturity 2 tienen una razón explícita distinta (código sin ejercitar en producción/staging, no "parece existir pero no se puede probar").

---

# PARTE VII — NEXT EXECUTION QUEUE (10 bloques completos)

Orden validado contra dependencias reales del repo. No se encontró ninguna dependencia dura que fuerce reordenar — se detectaron 2 dependencias de diseño (bloques 5 y 9), anotadas, sin forzar cambio.

### 1. GOLDEN-MARKETDATA-CRYPTO-01
- **Why now:** cierra la Fase 2A del Plan Maestro; el riesgo 451 ya está confirmado manualmente, falta decidir proveedor.
- **Depends on:** nada bloqueante.
- **Definition of Done:** proveedor crypto definitivo elegido y certificado con el mismo estándar que Forex (test dedicado + sesión manual real de aceptación).
- **Expected maturity delta:** #6 Market data Crypto 2→3.
- **Which bar moves:** Overall (+1pt → 37.0%), B-Book MVP (+1pt → 64/78 = 82.1%), grupo Crypto Market Data.
- **Blocking scope:** VPS/PRODUCTION.

### 2. FIX-SNAPSHOTS-CONTRACT-SIZE-01
- **Why now:** barato, aislado, ops-only — buen candidato a cerrar temprano sin abrir superficie de riesgo financiero.
- **Depends on:** nada.
- **Definition of Done:** `snapshots.py::_position_data()` multiplica por `contract_size`; los 4 consumidores confirmados (admin.py, tasks.py, views.py×2) muestran números correctos.
- **Expected maturity delta:** ninguno (fila #23 ya está en 3) — mejora la calidad/confianza del dato, no el score.
- **Which bar moves:** ninguna barra numérica; remueve un ítem de Known Gaps.
- **Blocking scope:** LOCAL.

### 3. ORDER-MANAGEMENT-V2A — Pending Orders
- **Why now:** paridad de features retail, sin dependencias en la cola.
- **Depends on:** nada bloqueante (infraestructura de validación de orden ya existe).
- **Definition of Done:** Buy/Sell Limit, Buy/Sell Stop implementados, validados, con tests dedicados.
- **Expected maturity delta:** #12 0→3.
- **Which bar moves:** Overall (+3pt → 39.5%), B-Book MVP (+3pt → 66/78 = 84.6%), Core Trading, grupo Order Management V2.
- **Blocking scope:** PRODUCTION (paridad).

### 4. ORDER-MANAGEMENT-V2B — Partial Close
- **Why now:** paridad de features retail; comparte superficie de código con V2A (consumers.py) — secuenciar después de V2A es recomendado por diseño, no por dependencia dura.
- **Depends on:** ninguna dependencia técnica dura de V2A; secuencial por prudencia de diseño.
- **Definition of Done:** `_order_close` acepta `qty` parcial, con tests dedicados.
- **Expected maturity delta:** #13 0→3.
- **Which bar moves:** igual que #3.
- **Blocking scope:** PRODUCTION (paridad).

### 5. GOLDEN-BROKER-SCENARIOS-REMAINING
- **Why now:** cierra la Fase 2B (Golden Acceptance).
- **Depends on:** **#1 (crypto certificado)** es dependencia dura para el sub-escenario crypto. Los sub-escenarios de producto (ECN/No-Commission/VIP) y SL/TP sync no dependen técnicamente de Pending Orders/Partial Close (#3/#4) — *nota de reordenamiento posible*: si se prioriza cerrar Golden Acceptance más rápido, este bloque podría adelantarse a justo después de #1, corriendo en paralelo con #3/#4. Se mantiene el orden porque también es válido priorizar paridad de features primero.
- **Definition of Done:** los 9 sub-escenarios del Plan Maestro §12 verificados manualmente, con evidencia registrada.
- **Expected maturity delta:** Golden Scenarios (pseudo-ítem, solo dentro de B-Book MVP) 1→3.
- **Which bar moves:** B-Book MVP únicamente (+2 en el sum local → 68/78 = 87.2%) — no mueve el Overall de 40 capacidades porque Golden Scenarios no es una fila propia de esa matriz.
- **Blocking scope:** LOCAL (cierre de aceptación).

### 6. PAYMENT-ENGINE-INTEGRATION-AUDIT
- **Why now:** es diagnóstico/diseño, no requiere que nada más esté cerrado.
- **Depends on:** nada.
- **Definition of Done:** Design Lock de la integración Money Broker↔External Payment Engine (dentro de trx_sim), sin tocar `treasury_engine`.
- **Expected maturity delta:** ninguno todavía — este bloque es auditoría/diseño; la implementación real (que movería #20 de 0→2) sería un bloque posterior.
- **Which bar moves:** ninguna todavía.
- **Blocking scope:** PRODUCTION.

### 7. BROKER-ECONOMICS-SWAP-01
- **Why now:** necesario para Broker Economics completo.
- **Depends on:** nada.
- **Definition of Done:** depende del alcance — si es solo definición de política de producto (sin código), no mueve maturity; si incluye un modelo/campo mínimo, mueve #9 0→1.
- **Expected maturity delta:** 0→1 (foundation) si incluye código; 0→0 si es solo política.
- **Which bar moves:** Overall (+0 a +1pt), B-Book MVP (+0 a +1pt), grupo Broker Economics.
- **Blocking scope:** PRODUCTION.

### 8. COMPLIANCE-CONFIG-01
- **Why now:** necesario antes de cualquier lanzamiento multi-jurisdicción.
- **Depends on:** nada.
- **Definition of Done:** primer modelo de jurisdicción/provider-policy con fail-closed y audit trail.
- **Expected maturity delta:** #1 0→1 (foundation, primera versión) o 0→2 (si queda completo y wired).
- **Which bar moves:** Overall, grupo Compliance.
- **Blocking scope:** PRODUCTION.

### 9. AML-FOUNDATION-01
- **Why now:** necesario antes de operar con dinero real en jurisdicción seria.
- **Depends on:** **recomendado secuenciar después de #8** si las reglas AML van a vivir dentro del mismo policy engine de compliance — dependencia de diseño, no estrictamente técnica (podría construirse standalone si se prefiere).
- **Definition of Done:** primer screening real (sanciones/PEP) conectado al onboarding/KYC.
- **Expected maturity delta:** sub-componente AML de #3 0→1 o 0→2, moviendo el promedio de #3 (KYC/AML/2FA) hacia arriba.
- **Which bar moves:** Overall, grupo Compliance/AML.
- **Blocking scope:** PRODUCTION.

### 10. PRIVATE-VPS-STAGING
- **Why now:** es el intento de deploy real — todo lo anterior son gates de preparación, no bloqueos técnicos duros para EMPEZAR a preparar infraestructura (el trabajo de `INFRA_PLAN_L1.md` puede prepararse en paralelo con los bloques 1-9), pero el Plan Maestro exige cerrar MUST-TEST local antes de intentarlo de verdad.
- **Depends on:** B-Book MVP en un estado razonable (Parte IV) + los 15 ítems de Parte V en mejor estado, especialmente PostgreSQL/Nginx/SMTP/restore-drill (los 4 más débiles).
- **Definition of Done:** deploy real ejecutado, smoke test corrido en ese entorno, primera capacidad certificable como VERIFIED STAGING (maturity 4).
- **Expected maturity delta:** potencialmente decenas de puntos — es el primer bloque capaz de mover CUALQUIER fila a maturity 4, algo que hoy es estructuralmente imposible (regla de "nadie recibe 4 hasta que haya un staging real").
- **Which bar moves:** Private Staging Readiness directamente; Overall y Production indirectamente cuando las filas empiecen a subir a 4.
- **Blocking scope:** VPS/PRODUCTION.

---

# PARTE VIII — DASHBOARD POR GRUPOS (19 grupos)

| Grupo | Maturity | Estado | Top blocker | Evidence type |
|---|---|---|---|---|
| Core Trading | 3 | **PASS** (local) | Falta Order Management V2 (limit/stop/partial) | tests |
| Forex Market Data | 3 | **PASS** (local, completo) | Ninguno | repo+tests+manual |
| Crypto Market Data | 2 | **PARTIAL** | Certificar proveedor definitivo (451 confirmado) | repo+manual |
| Client Accounting | 3 | **PASS** (local) | Bug ops en snapshots.py (no financiero) | repo+tests |
| Payments | 3 | **PASS** (local) | Solo cripto, sin rail fiat | tests |
| Internal Treasury | 3 | **PASS** (local) | Runbook nunca ejercitado en infra real | repo+tests |
| External Payment Engine Integration | 0 | **NOT READY** | Integración no existe dentro de trx_sim | repo |
| Broker Economics | 2 | **PARTIAL** | Swap/overnight = 0 | repo |
| Compliance Config | 0 | **NOT READY** | No existe | repo |
| AML | 0 | **NOT READY** | No existe | repo |
| Order Management V2 | 1 | **PARTIAL** | Solo Market existe; Limit/Stop/Partial = 0 | repo |
| Routing | 1 | **NOT READY** | Decisión hardcodeada a INTERNAL | repo+tests |
| Book Authority | 1 | **NOT READY** | Sin override manual | repo |
| A-Book / LP | 1 | **NOT READY** | Cero conectividad real | repo+tests |
| Trader Intelligence | 2 | **PARTIAL** | Sin test dedicado confirmado (evidence debt) | repo |
| Trader UI | 1 | **PARTIAL** | Sin personalización | repo |
| Copy Trading | 0 | **NOT READY** (fuera de MVP) | Build vs Buy pendiente | repo |
| Infra / VPS | 2 | **NOT READY** | Cero corrida real en VPS | repo |
| Production | 1 | **NOT READY** | Ningún gate del Plan Maestro cerrado | repo |

---

# PARTE IX — CAPABILITY DOMAINS

| Domain | Capacidades |
|---|---|
| **Trading** | #4 Account/Product config, #8 Pricing, #9 Swap, #10 Order mgmt, #11 Execution, #12 Pending orders, #13 Partial close, #30 Copy Trading |
| **Market Data** | #5 Forex, #6 Crypto, #7 Instrument catalog |
| **Risk** | #14 Leverage/Margin, #16 Stop-out, #23 Broker Risk/Exposure, #29 Trader Intelligence |
| **Accounting** | #15 PnL/Equity, #17 Ledger, #22 B-Book accounting, #31 Financial Admin Dashboard |
| **Payments** | #18 Deposits, #19 Withdrawals, #20 Payment Engine integration |
| **Treasury** | #21 Internal/Operational Treasury |
| **Compliance** | #1 Compliance Config, #2 Onboarding, #3 KYC/AML/2FA |
| **UI** | #32 Trader UI, #33 Mobile |
| **Infrastructure** | #34 Admin/Ops, #35 Support/Statements, #36 Security/Audit, #37 Monitoring, #38 Backups/DR, #39 VPS, #40 Production rollup |
| **Routing** | #24 Routing V2, #25 Book Authority |
| **External Execution** | #26 A-Book/LP, #27 Hedge lifecycle, #28 LP reconciliation |

Cada una de las 40 capacidades tiene exactamente un dominio principal — ninguna aparece en dos filas de esta tabla.

---

# PARTE X — PLAN MAESTRO UNIFICADO V2 VS REALIDAD

Comparación directa contra `Money_Broker_Plan_Maestro_Unificado_V2_ES` (PDF, Desktop, versión 2.0):

| Phase | Block | Plan status | Actual status | Evidence | Gap |
|---|---|---|---|---|---|
| 0 | Product Intent | MAYORMENTE HECHO | Consistente | Reglas de producto congeladas (leverage, contract_size) en `symbol_specs.py` | Ninguno |
| 1 | P1/P2 correctness | MAYORMENTE CERRADO | Consistente | El fix USD/JPY margin base/quote-aware de esta sesión es exactamente este tipo de corrección | Ninguno |
| 2A | Market Data — Forex | EN CURSO | **CLOSED / VERIFIED LOCAL** | Ver #5, Parte III | Ninguno |
| 2A | Market Data — Crypto | EN CURSO | **IN PROGRESS** | Ver #6, Parte III | Certificación de proveedor definitivo |
| 2B | Golden Acceptance | EN CURSO | **IN PROGRESS** | Forex cerrado; 8 de 9 sub-escenarios del Plan Maestro §12 sin verificar | Ver Parte IV #26 |
| 3 | Payment Engine Integration | PENDIENTE | **PENDING** | Ver #20, Parte III | Integración dentro de trx_sim = 0 |
| 4 | Private VPS Staging | PENDIENTE | **PENDING** | Ver Parte V | 66.7% de readiness, 4 ítems en maturity 1 |
| 5 | Broker Economics | PENDIENTE | **PARTIAL** | Pricing/comisión maduros (#8=3); swap ausente (#9=0) | Definir política de swap |
| 6 | Compliance Config | PENDIENTE | **NOT STARTED** | Ver #1, Parte III | Toda la feature es greenfield |
| 7 | Trader UI V2 | PENDIENTE | **NOT STARTED** (base existe) | Ver #32, Parte III | Personalización = 0 |
| 8 | Copy Trading | PENDIENTE | **NOT STARTED** | Ver #30, Parte III | 0 código |
| 9 | Routing V2 Runtime | PENDIENTE | **FOUNDATION** | Ver #24, Parte III | Decisión hardcodeada a INTERNAL |
| 10 | Book Authority | PENDIENTE | **FOUNDATION** | Ver #25, Parte III | Sin override manual real |
| 11 | A-Book Foundation | PENDIENTE | **NOT BUILT** | Ver #26-28, Parte III | Cero conectividad real a LP |
| 12 | External LP Staging | PENDIENTE | **PENDING** (depende de 11) | Ver #27-28, Parte III | No puede empezar sin #26 |
| 13 | Trader Intelligence / Value | PENDIENTE | **Más avanzado que el roadmap originalmente sugería** | Ver #29, Parte III | Ya implementado y conectado en producción-shadow; falta solo evidence debt (Parte VI) |
| 14 | Financial Admin Dashboard | PENDIENTE | **PARTIAL** (existe, fragmentado) | Ver #31, Parte III | Consolidación pendiente |
| 15 | More Instruments/Mobile | PENDIENTE | **PARTIAL** | Ver #7, #33, Parte III | 15 instrumentos (6 activos); responsive básico sin PWA |
| 16 | Private Beta | PENDIENTE | **PENDING** (depende de todo lo anterior) | — | — |
| 17 | Production Candidate | META | **NOT READY** | Ver #40, Parte III | Ningún gate de producción cerrado |

**¿Reordenar fases?** No se detectó ninguna inconsistencia que amerite reordenar las fases del Plan Maestro — el orden es coherente con las dependencias reales encontradas en el código.

---

# PARTE XI — HORIZONTE DEL PROYECTO

### HORIZON 1 — B-BOOK LOCAL MVP (80.8%)
**Qué significa:** Money Broker operando como un broker B-Book completo, verificado localmente, sin necesidad de staging ni de conectividad externa real.
**Qué falta:** los 8 ítems de la Parte IV bajo maturity 3 — crypto certificado, catálogo unificado, swap, pending orders, partial close, export de extracto, personalización de UI (parcial), Golden Scenarios restantes.
**Qué lo desbloquea:** cerrar los bloques 1-5 de la Next Execution Queue (Parte VII).

### HORIZON 2 — PRIVATE STAGING (66.7%)
**Qué significa:** Money Broker desplegado y ejercitado en una VPS privada real, con toda la infraestructura (Postgres, Redis, Celery, Daphne, Nginx/TLS, SMTP, monitoring, backups) probada de verdad, no solo scripteada.
**Qué falta:** los 11 ítems de la Parte V bajo maturity 3 — sobre todo PostgreSQL, Nginx/TLS, SMTP y el restore drill (los 4 más débiles, todos en maturity 1).
**Qué lo desbloquea:** completar Horizon 1 (razonablemente) + el bloque 10 (PRIVATE-VPS-STAGING) de la Next Execution Queue.

### HORIZON 3 — PRODUCTION CANDIDATE (36.5%)
**Qué significa:** Money Broker con todos los gates del Plan Maestro cerrados — Compliance Config real, AML real, integración de Payment Engine real, Broker Economics completo, y al menos una corrida real en staging/producción certificando maturity 4/5.
**Qué falta:** las 24 capacidades por debajo de maturity 3 en la matriz completa (Parte III) — no solo las del B-Book MVP, sino también Compliance, AML, integración de pagos, y la certificación real en staging.
**Qué lo desbloquea:** completar Horizon 1 y 2, más los bloques 6-9 de la Next Execution Queue (Payment Engine audit, Swap, Compliance, AML).

### HORIZON 4 — HYBRID / A-BOOK BROKER
**Qué significa:** Money Broker capaz de enrutar riesgo real a un Liquidity Provider externo, con reconciliación real, Book Authority con override auditable, y Routing V2 con lógica de decisión real (no hardcodeada a INTERNAL).
**Qué falta:** #24 Routing V2 (1), #25 Book Authority (1), #26 A-Book/LP (1), #27 Hedge lifecycle (0), #28 LP reconciliation (0) — toda la infraestructura de simulación ya existe (35 tests BOOK-05/06), pero cero conectividad real.
**Qué lo desbloquea:** BOOK-06k.5 (conectar la política de routing), diseño de Book Authority, y un LP sandbox adapter real — todo esto es **posterior** a Horizon 3 en el Plan Maestro, y no es un requisito para declarar Money Broker un B-Book local funcional ni para intentar staging.

---

# PARTE XII — CAMBIOS FUTUROS (historial de versiones)

| Version | Date | Overall | B-Book MVP | Private Staging | Production | Delta | Blocks closed since previous version |
|---|---|---|---|---|---|---|---|
| V1 | 2026-09-02 | N/A (sin barra agregada) | N/A (no existía) | N/A (no existía) | N/A | — | Primera auditoría de las 40 capacidades |
| V1.1 | 2026-09-02 | 36.5% | N/A (no existía) | N/A (no existía) | 36.5% | Overall: N/A→36.5% (primer cálculo) | Forex corregido a VERIFIED LOCAL completo; 451 reclasificado a manual evidence |
| V1.2 | 2026-09-02 | 36.5% | 80.8% | 66.7% | 36.5% | Overall +0.0 · B-Book/Staging: N/A→baseline | Payment Engine/Treasury separados interno-vs-externo; Order Mgmt V2 backlog explícito; snapshots.py reclasificado ops-only |
| V1.2.1 | 2026-09-02 | 36.5% | 80.8% | 66.7% | 36.5% | +0.0 en las 4 barras | Ninguno — reconciliación aritmética pura (tabla de conteo 44→40 corregida) |
| **V1.3** | **2026-09-02** | **36.5%** | **80.8%** | **66.7%** | **36.5%** | **+0.0 en las 4 barras** | **Ninguno — consolidación documental pura, cero trabajo de proyecto entre V1.2.1 y V1.3** |

**V1.3 es el baseline canónico** a partir del cual se medirán deltas reales en futuras versiones — cualquier movimiento de estas 4 barras en una V1.4+ deberá corresponder a un bloque cerrado de la Next Execution Queue (Parte VII), nunca a una reformulación documental.

---

# PARTE XIII — DEFINICIÓN EJECUTIVA

**Money Broker hoy NO es:**
- un broker terminado
- un broker en staging
- un broker en producción
- un A-Book real

**Money Broker hoy SÍ es:**
- un broker B-Book local funcional (80.8% de B-Book Local MVP Readiness)
- con un core de trading/accounting maduro: order management, execution, leverage/margin, PnL/equity, stop-out, ledger — todos en maturity 3, verificados localmente
- con market data Forex certificado (Massive-only, Finnhub retirado, verificado con tests + una sesión manual real de 4h11m sin ninguna liquidación falsa)
- con deposits/withdrawals/ledger operativos localmente (197 tests combinados, idempotencia real vía constraints de DB)
- con risk/margin/PnL/stopout verificados localmente, incluyendo evidencia manual de fail-safe sostenido durante sesiones reales de horas (16h y 4h11m, cero liquidaciones falsas)

**Gaps restantes, listados claramente:**
- Market data crypto sin certificar (Binance 451 confirmado manualmente, proveedor definitivo sin decidir)
- Features de orden retail ausentes: pending orders, partial close
- Compliance configurable por jurisdicción: no existe
- AML: no existe
- Broker economics incompleto: swap/overnight ausente
- Integración con un motor de pagos/tesorería externo: no existe dentro de trx_sim (el motor externo en sí es un proyecto separado, no auditado aquí)
- Infraestructura de staging: código listo, nunca ejercitada realmente (66.7% de Private Staging Readiness)
- Cualquier forma real de ejecución externa (A-Book/LP): infraestructura de simulación profunda, cero conectividad real

Ninguno de estos gaps es una sorpresa de esta auditoría — todos estaban ya nombrados, con distinto nivel de detalle, en el Plan Maestro Unificado V2 del propio proyecto.

---

*(Documento generado en modo solo lectura. Cero código. Cero tests. Cero modelos. Cero migraciones. Cero git add/commit/tag/push.)*
