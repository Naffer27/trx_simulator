# Money Broker — Broker Capability & Readiness Audit V1.2.1

> **Supersedes V1.2 for current project readiness state.** V1, V1.1 y V1.2 quedan intactos como evidencia histórica — ninguno fue modificado ni borrado. V1.2.1 es una **reconciliación aritmética y de IDs únicamente** — no cambia código, no cambia tests, no cambia la maturity de ninguna capacidad salvo que exista un error documental demostrado (no lo hubo — ver §I).

**Fecha:** 2026-09-02 (reconciliación sobre V1.2, mismo día)
**Tipo:** Documentación únicamente. Cero código. Cero tests. Cero git.

---

## Resumen del error encontrado

V1.2 declaró en su tabla "Capability count por maturity": `0=9, 1=5, 2=11, 3=19`, que suma **44**, no 40. Causa raíz identificada con precisión: la tabla se construyó contando las **filas expandidas** de la matriz visual (que desglosa sub-componentes con letras — `3a/3b/3c`, `35a/35b`, `39a/39b`, más una fila "Full suite" que **no es una de las 40 capacidades canónicas**, sino evidencia de otras filas) en lugar de contarse desde la **lista canónica de 40 IDs**. Los cálculos de las barras (Overall, B-Book MVP, Private Staging) **sí** se habían construido correctamente desde la lista canónica de 40 — por eso el 36.5% no cambia con esta corrección (ver demostración matemática en §A-§D). Se corrige aquí exclusivamente la tabla de conteo por maturity y se documenta el mapeo de IDs con total transparencia para que nunca vuelva a ocurrir.

---

## A. Canonical capability count — las 40 filas, una por una

| ID | Capability | Maturity | Nota de cálculo |
|---|---|---|---|
| 1 | Legal/Jurisdiction/Compliance Config | 0 | — |
| 2 | Client onboarding | 3 | — |
| 3 | KYC / AML / 2FA | **2** | Promedio de sub-componentes: KYC=3, AML=0, 2FA=3 → (3+0+3)/3 = 2.0 |
| 4 | Account/Product configuration | 3 | — |
| 5 | Market data Forex | 3 | — |
| 6 | Market data Crypto | 2 | — |
| 7 | Instrument catalog | 2 | Usa el valor del catálogo runtime (symbol_specs.py); el catálogo DB dormido es un gap anotado, no un ID separado |
| 8 | Pricing/Spread/Commission | 3 | — |
| 9 | Swap/Overnight Financing | 0 | — |
| 10 | Order management | 3 | — |
| 11 | Execution | 3 | — |
| 12 | Pending orders | 0 | — |
| 13 | Partial close | 0 | — |
| 14 | Leverage/Margin | 3 | — |
| 15 | PnL/Equity | 3 | — |
| 16 | Margin Call/Stop-Out | 3 | — |
| 17 | Ledger/Accounting | 3 | — |
| 18 | Deposits | 3 | — |
| 19 | Withdrawals | 3 | — |
| 20 | Payment Engine integration | **0** | Mide la integración DENTRO de trx_sim únicamente. El External Payment/Treasury Engine (proyecto separado) NO es un ID numérico propio — es referencia contextual adjunta a este ID, sin valor numérico |
| 21 | Treasury/Settlement/Liquidity | **3** | Mide el Internal/Operational Treasury únicamente (mismo criterio que #20) |
| 22 | B-Book accounting | 3 | — |
| 23 | Broker Risk/Exposure | 3 | Motor (`broker_exposure.py`) correcto; el bug de `snapshots.py` es un gap anotado, no reduce este ID |
| 24 | Routing V2 | 1 | — |
| 25 | Book Authority/Manual Override | 1 | — |
| 26 | A-Book/LP abstraction | 1 | — |
| 27 | External hedge lifecycle | 0 | — |
| 28 | LP reconciliation | 0 | — |
| 29 | Trader Intelligence | 2 | — |
| 30 | Copy Trading | 0 | — |
| 31 | Financial Admin Dashboard | 2 | — |
| 32 | Trader UI / customization | **1** | Promedio: base=2, V2/personalización=0 → (2+0)/2 = 1.0 |
| 33 | Mobile / responsive | 1 | — |
| 34 | Admin/Ops tooling | 2 | — |
| 35 | Support / Statements / History | **1** | Promedio: tickets=2, export=0 → (2+0)/2 = 1.0 |
| 36 | Security/Rate limiting/Audit trail | 3 | — |
| 37 | Monitoring/Observability | 2 | — |
| 38 | Backups/Restore/DR | 2 | — |
| 39 | VPS/Staging readiness | **2** | Mide el estado de la infraestructura de staging únicamente. "Full suite 6415/0/0" es EVIDENCIA que respalda este y otros IDs (#10,#36, etc.) — **no es un ID canónico propio**, es la razón por la que esta corrección elimina la fila "39b" que existía en V1.2 |
| 40 | Production readiness (rollup) | 1 | — |

**COUNT = 40** ✓ (verificado por construcción — se listaron exactamente 40 IDs, ninguno repetido, ninguno omitido).

---

## B. Count por maturity (CORREGIDO)

| Maturity | IDs | Count |
|---|---|---|
| 0 | #1, #9, #12, #13, #20, #27, #28, #30 | **8** |
| 1 | #24, #25, #26, #32, #33, #35, #40 | **7** |
| 2 | #3, #6, #7, #29, #31, #34, #37, #38, #39 | **9** |
| 3 | #2, #4, #5, #8, #10, #11, #14, #15, #16, #17, #18, #19, #21, #22, #23, #36 | **16** |

**Verificación:** 8 + 7 + 9 + 16 = **40** ✓ (antes: 9+5+11+19 = 44 — incorrecto)

**"DOCUMENTATION CORRECTION — NOT PROJECT PROGRESS."** Ninguna capacidad cambió de estado real — solo se corrigió el método de conteo (contar desde los 40 IDs canónicos, no desde las filas expandidas de la matriz visual).

---

## C. Maturity point sum

```
SUM_MATURITY = 8×0 + 7×1 + 9×2 + 16×3
             =   0 +   7 +  18 +  48
             = 73
```

---

## D. Corrected Overall

```
OVERALL = SUM_MATURITY / (40 × 5) × 100
        = 73 / 200 × 100
        = 36.5%
```

**Confirmado, no corregido** — el 73/200 = 36.5% de V1.2 ya estaba calculado correctamente desde la lista canónica de 40 (demostrado arriba en §A-§C, reproducible con calculadora simple). El error de V1.2 estaba aislado a la tabla de conteo (§B), no a esta barra.

```
Money Broker Overall Readiness
█████████░░░░░░░░░░░░░░░  36.5%   (73 / 200 puntos)
```

---

## E. Corrected B-Book Local MVP

**26 ítems, cada uno con su Global Capability ID explícito — sin reutilización ambigua** (donde un ítem usa un sub-componente de un ID compuesto, se etiqueta explícitamente como tal, nunca se confunde con el valor blended del ID completo):

| # | Global Capability ID | B-Book MVP Item | Maturity |
|---|---|---|---|
| 1 | #2 | Onboarding | 3 |
| 2 | #3 (sub-componente KYC) | KYC | 3 |
| 3 | #3 (sub-componente 2FA) | 2FA | 3 |
| 4 | #4 | Account/Product config | 3 |
| 5 | #5 | Market data Forex | 3 |
| 6 | #6 | Market data Crypto | 2 |
| 7 | #7 | Instrument catalog (aplicable) | 2 |
| 8 | #8 | Pricing/Spread/Commission | 3 |
| 9 | #9 | Swap/Overnight | 0 |
| 10 | #10 | Market orders | 3 |
| 11 | #12 | Pending orders | 0 |
| 12 | #13 | Partial close | 0 |
| 13 | #11 | Execution | 3 |
| 14 | #14 | Leverage/Margin | 3 |
| 15 | #15 | PnL/Equity | 3 |
| 16 | #16 | Margin call/Stop-out | 3 |
| 17 | #17 | Ledger/Accounting | 3 |
| 18 | #18 | Deposits | 3 |
| 19 | #19 | Withdrawals | 3 |
| 20 | #21 | Internal Treasury | 3 |
| 21 | #22 | B-Book accounting | 3 |
| 22 | #23 | Broker risk/exposure | 3 |
| 23 | #35 (sub-componente tickets+historial, excluye export) | Support/history | 2 |
| 24 | #36 | Security/audit | 3 |
| 25 | #32 (sub-componente base, excluye V2/personalización) | Trader UI base | 2 |
| 26 | *(sin Global ID — checklist transversal de aceptación, Plan Maestro §12)* | Golden Scenarios | 1 |

**Nota sobre AML:** deliberadamente ausente de este listado — el AML sub-componente de #3 queda fuera del alcance del B-Book MVP local, tal como especificó el usuario al definir el set.

```
B_BOOK_SCORE = 3+3+3+3+3+2+2+3+0+3+0+0+3+3+3+3+3+3+3+3+3+3+2+3+2+1 = 63
B_BOOK_MAX   = 26 × 3 = 78
B_BOOK_PERCENT = 63 / 78 × 100 = 80.77% → 80.8%
```

**Confirmado, no corregido** — 63/78 = 80.8% coincide exactamente con V1.2.

```
B-BOOK LOCAL MVP READINESS
████████████████░░░░░░░░  80.8%   (63 / 78)
```

---

## F. Corrected Private Staging

**15 ítems** (ninguno de estos es un Global Capability ID de la lista de 40 — son componentes de infraestructura; donde referencian una capacidad canónica, se anota):

| # | Item | Referencia | Maturity |
|---|---|---|---|
| 1 | B-Book MVP gates necesarios | Derivado de §E (80.8%, redondeado conservador) | 2 |
| 2 | VPS plan | — | 2 |
| 3 | PostgreSQL | — | 1 |
| 4 | Redis | — | 3 |
| 5 | Celery | — | 3 |
| 6 | Daphne | — | 3 |
| 7 | Nginx/TLS | — | 1 |
| 8 | SMTP (entrega real) | — | 1 |
| 9 | Monitoring | Global #37 | 2 |
| 10 | Backups | Global #38 (parcial) | 2 |
| 11 | Restore drill | Sub-componente de Global #38 | 1 |
| 12 | Health checks | — | 3 |
| 13 | Admin/ops tooling | Global #34 | 2 |
| 14 | Secrets/config | — | 2 |
| 15 | External provider connectivity | — | 2 |

```
STAGING_SCORE = 2+2+1+3+3+3+1+1+2+2+1+3+2+2+2 = 30
STAGING_MAX   = 15 × 3 = 45
STAGING_PERCENT = 30 / 45 × 100 = 66.67% → 66.7%
```

**Confirmado, no corregido** — 30/45 = 66.7% coincide exactamente con V1.2.

```
PRIVATE STAGING READINESS
███████████████░░░░░░░░░  66.7%   (30 / 45)
```

---

## G. Corrected Production

```
PRODUCTION = SUM_MATURITY / (40 × 5) × 100 = 73 / 200 × 100 = 36.5%
```
Matemáticamente idéntico a Overall (§D) — mismo numerador, mismo denominador, mismo techo objetivo (maturity 5).

```
PRODUCTION READINESS
█████████░░░░░░░░░░░░░░░  36.5%   (73 / 200)
```

---

## Todas las barras — resumen reproducible

| Barra | Numerator | Denominator | Fórmula | Percentage |
|---|---|---|---|---|
| Overall | 73 | 200 | SUM_MATURITY(40 IDs) / (40×5) × 100 | **36.5%** |
| B-Book Local MVP | 63 | 78 | B_BOOK_SCORE / (26×3) × 100 | **80.8%** |
| Private Staging | 30 | 45 | STAGING_SCORE / (15×3) × 100 | **66.7%** |
| Production | 73 | 200 | SUM_MATURITY(40 IDs) / (40×5) × 100 | **36.5%** |

Cada una reproducible con calculadora simple a partir de las tablas §A, §E y §F.

---

## Delta vs V1.2

| Barra | V1.2 | V1.2.1 | Delta | Naturaleza |
|---|---|---|---|---|
| Overall | 36.5% | 36.5% | +0.0 pts | Sin cambio — el error estaba aislado a la tabla de conteo (§B), no a esta barra |
| B-Book Local MVP | 80.8% | 80.8% | +0.0 pts | Sin cambio |
| Private Staging | 66.7% | 66.7% | +0.0 pts | Sin cambio |
| Production | 36.5% | 36.5% | +0.0 pts | Sin cambio |
| **Tabla count-por-maturity** | 9/5/11/19 (suma 44, incorrecta) | 8/7/9/16 (suma 40, correcta) | — | **DOCUMENTATION CORRECTION — NOT PROJECT PROGRESS** |

Ningún código ni capability cambió desde V1.2. Ninguna barra numérica se movió. La única corrección real es la tabla de conteo por maturity, que nunca debió sumar 44.

---

## H. IDs corregidos — mapeo definitivo (para no repetir el error)

Regla fijada de aquí en adelante: **la lista canónica de 40 IDs (§A) es la ÚNICA fuente para calcular Overall/Production y la tabla de conteo por maturity.** La matriz visual detallada (heredada de V1.1/V1.2, que desglosa sub-componentes con sufijos de letra para dar contexto legible — `3a/3b/3c` para KYC/AML/2FA, `35a/35b` para tickets/export, etc.) es material de **presentación/evidencia**, nunca de **conteo**. Específicamente:

- `3a` (KYC), `3b` (AML), `3c` (2FA) → todos son sub-componentes de **Global #3** únicamente. Nunca contar 3 veces.
- `20a` (External Payment Engine, N/A) no tiene valor numérico — no participa en ninguna suma. `20b` es **Global #20**.
- `21a` (Internal Treasury) es **Global #21** — no existe un "21b" numérico (el External Engine es referencia, no un ID).
- `26-28` (A-Book/LP, hedge lifecycle, LP reconciliation) **sí son 3 IDs canónicos distintos** (#26, #27, #28) — contarlos 3 veces es correcto, no es un error.
- `35a` (tickets), `35b` (export) → ambos son sub-componentes de **Global #35** únicamente.
- `39a` (VPS/infra), `39b` ("full suite") → `39a` es **Global #39**. **"Full suite" NUNCA fue un ID canónico** — es evidencia (cita el resultado 6415/0/0 como respaldo de #10, #36 y otras filas verificadas por tests), y se elimina como fila contable a partir de V1.2.1.

---

## I. Otras inconsistencias encontradas (más allá de la solicitada)

- **`33 Mobile/responsive`**: en V1.1/V1.2 se usó indistintamente "1" y "1-2" en distintos lugares del documento (matriz vs. tablas de cálculo). Se fija en **1** para todo cómputo a partir de V1.2.1 (conservador, consistente con "básico, sin PWA").
- **`34 Admin/Ops tooling` y `37 Monitoring`**: mostrados como "2-3" en la matriz visual (rango, no un solo número) pero usados como "2" en los cómputos desde el inicio — ya eran consistentes, se aclara aquí para que quede explícito y no se preste a confusión futura.
- **B-Book MVP ítem #23 ("Support/history")**: en V1.2 se usó el valor "2" sin aclarar que es un sub-componente de Global #35 (cuyo valor blended completo es 1, no 2). Corregido en §E con la etiqueta explícita "sub-componente tickets+historial, excluye export" — el valor numérico (2) no cambia, pero ahora la procedencia es inequívoca.
- No se encontraron inconsistencias adicionales en Private Staging, Capability Domain, ni Next Execution Queue.

---

## Next Execution Queue (sin cambios — no depende de los errores aritméticos corregidos)

```
1. Crypto Market Data Certification
2. snapshots.py contract_size fix
3. Pending Orders
4. Partial Close
5. Golden Scenarios restantes
6. Payment Engine Integration Audit
7. Swap/Overnight Financing
8. Compliance Config
9. AML Foundation
10. Private VPS Staging
```
La cola de ejecución se basó en análisis de gaps y dependencias reales del repo, no en la tabla de conteo que contenía el error — se mantiene exactamente igual que en V1.2. Ver `MONEY_BROKER_BROKER_CAPABILITY_READINESS_AUDIT_V1_2.md` §J para el detalle completo de cada bloque (Why now / Depends on / DoD / Expected maturity delta / Which bar moves / Blocking scope), que permanece válido sin cambios.

---

## J. READY / NOT READY para dashboard oficial

**READY.** Las cuatro barras (Overall, B-Book Local MVP, Private Staging, Production) están ahora reconciliadas con demostración aritmética completa y reproducible desde la lista canónica de 40 capacidades, sin IDs ambiguos ni doble conteo. La única corrección real fue una tabla de presentación (conteo por maturity, 44→40) — ninguna barra numérica cambió, confirmando que el 36.5%/80.8%/66.7% de V1.2 ya eran correctos en su origen.

---

*(Documento generado en modo solo lectura. Cero código. Cero tests. Cero git add/commit/tag/push.)*
