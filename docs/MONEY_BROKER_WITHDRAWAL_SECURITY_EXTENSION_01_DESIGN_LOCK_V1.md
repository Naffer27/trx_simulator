# WITHDRAWAL-SECURITY-EXTENSION-01 — Design Lock V1

Base: HEAD = origin/main = `4d5c88ab3efa7d061ccd979bafbd04cd58cb5121`. Construido sobre `MONEY_BROKER_WITHDRAWAL_SECURITY_EXTENSION_01_AUDIT_V1.md` + las 10 decisiones aprobadas. Solo diseño — no implementación, no migration, no git.

---

## A. Flujo exacto final

1. Usuario abre `/withdraw/`. Gates en el ORDEN ACTUAL, sin reordenar (`views.py:2322-2345`: email verificado → términos → 2FA/TOTP → KYC). La instrucción original sugería KYC antes de TOTP; se preserva el orden real del código porque reordenar precedencia de errores existente no es parte de este bloque y podría romper aserciones de `test_kyc_withdraw_gate.py`/`test_withdraw_2fa.py`. **Nota de desviación, no decisión — confirmar si el orden importa para el usuario.**
2. Validación de monto: `amount_usd < 1000` y `withdraw_all=False` → **REJECT** (regla 7, sin excepción). `withdraw_all=True` → válido sin impor­tar el monto mostrado (el monto real se recalcula en el paso de débito, ver P).
3. Validación de dirección: `wallet_address` debe resolver a una `VerifiedWithdrawalWallet` **ACTIVE** del usuario para el `(asset, network)` elegido (regla 4). Si no existe ninguna → error, no se ofrece texto libre.
4. Guard de challenge único: igual que el guard actual de "un solo `WithdrawalRequest` PENDING" (`views.py:2372-2377`), se agrega un guard análogo — un solo `WithdrawalEmailOTPChallenge` no-terminal (`PENDING`/`VERIFIED`) por usuario a la vez.
5. Se crea `WithdrawalEmailOTPChallenge` con el payload congelado (user, amount_usd, withdraw_all, asset, network, wallet_address, code_hash, expires_at, attempts=0, max_attempts, created_at, last_sent_at).
6. Se envía el email con el código (nueva función en `withdrawal_emails.py`, vía `tasks.send_email_async`, igual que hoy).
7. Nueva vista `withdraw_otp_verify_view` recibe SOLO `{challenge_id, code}`. Verifica hash+expiración+intentos.
8. Si el código es correcto: dentro del MISMO bloque atómico que hoy usa `views.py:2367-2393` (lock de `Wallet` → guard → `debit_wallet()` → `WithdrawalRequest.objects.create()`), se crea el `WithdrawalRequest` **usando exclusivamente los valores congelados en el challenge** — el POST de verificación no puede alterar amount/asset/network/address. `challenge.verified_at` y `challenge.used_at` se marcan en la misma transacción.
9. `WithdrawalRequest.required_approvals` se computa en ese instante: `2` si `amount_usd > 1000`, `1` si `amount_usd <= 1000` (incluye el caso `withdraw_all` con balance < 1000).
10. Todo lo posterior (aprobación admin, `submit_withdrawal_to_provider()`, webhook, refund, reconciliación) es exactamente el pipeline de hoy, con el único agregado del gate de doble aprobación (ver K).

## B. Qué se reutiliza SIN cambios

`payout_orchestrator.py`, `payout_state_machine.py`, `payout_providers.py`, `wallet_ledger.py` (`credit_wallet`/`debit_wallet`/`transfer_to_wallet`/`reconcile_wallet`), `funded_payouts.py`, `currencies.py`, `NowPaymentsAdapter`, `PayoutAttempt`/`PayoutWebhookEvent`, el webhook firmado + idempotencia + refund compensatorio, `KYCProfile`, `TOTPDevice`/`two_factor.py`, `EmailVerification`/`TermsAcceptance`, `WalletTransaction`/`LedgerEntry`/`TradingAccount` (nunca tocados — regla 9), `AuditLog` (solo constantes nuevas, aditivo), `ratelimit.py` (el decorator ya cubre el POST de `/withdraw/`, se reutiliza tal cual para las nuevas vistas), el patrón `select_for_update()+transaction.atomic()` en todos los puntos nuevos, el patrón `hashlib.sha256(...).hexdigest()` ya usado en `auth_password_views.py:45` para el `code_hash`, y el patrón de daemon periódico de `tasks.py:1490` (expiry sweep de `PendingOrder`) como plantilla para el sweep de activación de cooldown.

## C. `WithdrawalEmailOTPChallenge` — exacto

```
id
user               FK(User, CASCADE, related_name="withdrawal_otp_challenges")
purpose            CharField choices: WITHDRAWAL | ADDRESS_CHANGE   # un solo modelo, reutilizado para ambos flujos (rule 3 y rule 6)
amount_usd         DecimalField(12,2)              # mirror de WithdrawalRequest.amount_usd
withdraw_all       BooleanField(default=False)
asset              CharField                        # p.ej. "BTC" / "USDT"
network            CharField                        # p.ej. "BTC_MAINNET" / "TRC20"
wallet_address      CharField(max_length=200)
code_hash          CharField(max_length=64)         # sha256 hexdigest — NUNCA texto plano
expires_at         DateTimeField
attempts           PositiveSmallIntegerField(default=0)
max_attempts       PositiveSmallIntegerField        # desde settings.WITHDRAWAL_OTP_MAX_ATTEMPTS
last_sent_at       DateTimeField                    # throttle de resend
created_at         DateTimeField(auto_now_add=True)
verified_at        DateTimeField(null=True)
used_at            DateTimeField(null=True)         # momento exacto en que produjo un WithdrawalRequest / VerifiedWithdrawalWallet
status             CharField choices: PENDING | VERIFIED | USED | EXPIRED | LOCKED
```

Meta: índice `(user, status)` (mismo patrón que `wr_user_status_idx`, `models.py:762`); constraint parcial único — a lo sumo una fila no-terminal (`PENDING`/`VERIFIED`) por `user` (mismo mecanismo que el índice parcial de `PayoutAttempt` sobre `NON_TERMINAL_STATUSES`).

Verificación con `hmac.compare_digest` (constant-time), no `==`.

## D. `VerifiedWithdrawalWallet` — exacto

```
id
user                 FK(User, CASCADE, related_name="verified_withdrawal_wallets")
asset                CharField
network              CharField
address              CharField(max_length=200)
status               CharField choices: PENDING_COOLDOWN | ACTIVE | DEACTIVATED | REJECTED
created_at           DateTimeField(auto_now_add=True)
updated_at           DateTimeField(auto_now=True)
verified_at          DateTimeField(null=True)        # cuando pasó TOTP+OTP+validación de formato
cooldown_until       DateTimeField(null=True)         # fijado en verified_at + settings.WALLET_ADDRESS_CHANGE_COOLDOWN_HOURS, congelado, no recalculado si el setting cambia después
activated_at         DateTimeField(null=True)
deactivated_at       DateTimeField(null=True)
created_by_challenge FK(WithdrawalEmailOTPChallenge, null=True, SET_NULL)   # trazabilidad
```

Meta: constraint parcial único — a lo sumo una fila `ACTIVE` por `(user, asset, network)`; constraint parcial único — a lo sumo una fila `PENDING_COOLDOWN` por `(user, asset, network)` (evita doble alta en paralelo durante el cooldown). Mismo mecanismo que el índice parcial de `PayoutAttempt`.

La wallet **no existe como fila** hasta que su propio `WithdrawalEmailOTPChallenge(purpose=ADDRESS_CHANGE)` es verificado — nace ya `PENDING_COOLDOWN`, nunca "sin verificar".

## E. Campos mínimos nuevos en `WithdrawalRequest`

```
required_approvals   PositiveSmallIntegerField(default=1)   # 1 o 2, calculado al crear
first_approved_by    FK(User, null=True, SET_NULL, related_name="withdrawals_first_approved")
first_approved_at    DateTimeField(null=True)
second_approved_by   FK(User, null=True, SET_NULL, related_name="withdrawals_second_approved")
second_approved_at   DateTimeField(null=True)
otp_challenge        OneToOneField(WithdrawalEmailOTPChallenge, null=True, SET_NULL, related_name="withdrawal_request")   # mismo patrón que debit_tx, models.py:751-754
```

`reviewed_by`/`reviewed_at` (ya existentes, `models.py:744-748`) **no cambian de significado**: siguen siendo escritos por `payout_orchestrator.py:144`, sin tocar ese archivo — coinciden con `second_approved_by` cuando `required_approvals==2`, o con `first_approved_by` cuando `required_approvals==1`.

## F. Migration exacta y non-destructive

Tres migraciones nuevas, puramente aditivas, sin `RunPython`, sin `AlterField` destructivo, sin `RemoveField`:

- `0077_withdrawal_email_otp_challenge.py` — `CreateModel(WithdrawalEmailOTPChallenge)`.
- `0078_verified_withdrawal_wallet.py` — `CreateModel(VerifiedWithdrawalWallet)` (depende de 0077 por el FK `created_by_challenge`).
- `0079_withdrawal_request_approval_fields.py` — `AddField` × 6 sobre `WithdrawalRequest` (los 5 de la sección E + nada más). `required_approvals` con `default=1` cubre todas las filas históricas sin backfill — preserva exactamente el comportamiento de una sola aprobación para cualquier `WithdrawalRequest` preexistente.

Ninguna migración toca `Wallet`, `WalletTransaction`, `TradingAccount`, `LedgerEntry`, `PayoutAttempt`, `PayoutWebhookEvent` ni ninguna tabla del payout engine.

## G. Punto exacto de creación de `WithdrawalRequest`

Dentro de la nueva `withdraw_otp_verify_view`, en el bloque atómico que reemplaza literalmente a `views.py:2367-2393` (mismo lock de `Wallet`, mismo guard, mismo `debit_wallet()`, mismo `WithdrawalRequest.objects.create()`) — la diferencia es que los cinco valores del `create()` (`amount_usd`, `crypto_currency`/asset+network, `wallet_address`) se leen del `challenge`, no de `request.POST`.

## H. Punto exacto de `debit_wallet()`

Misma llamada, misma firma (`wallet_ledger.py:84`), reubicada dentro de `withdraw_otp_verify_view`, en la misma posición relativa que ocupa hoy (justo antes de `WithdrawalRequest.objects.create()`, dentro del lock de `Wallet`). Cero cambios en `wallet_ledger.py`.

## I. Punto exacto de first approval

Nueva acción de admin `first_approve_withdrawals` (junto a `approve_withdrawals`, `admin.py:1855`). Por cada WR `PENDING` seleccionado con `required_approvals==2` y `first_approved_by is None`: `select_for_update()` sobre el WR (mismo lock que usa `submit_withdrawal_to_provider()` en `payout_orchestrator.py:138`), set `first_approved_by=request.user`, `first_approved_at=now()`, `save()`. **No llama a `submit_withdrawal_to_provider()`.** Si `required_approvals==1`, mensaje informativo — no hace nada (se usa la acción normal).

## J. Punto exacto de second approval

La acción `approve_withdrawals` existente (`admin.py:1855-1918`) gana un guard único, insertado justo después de `pending = queryset.filter(status=PENDING)` y antes del loop que llama a `submit_withdrawal_to_provider()`. Para cada WR: si `required_approvals==2`, exige `first_approved_by is not None` y `first_approved_by != request.user`; si se cumple, set `second_approved_by=request.user`, `second_approved_at=now()` y recién entonces continúa al flujo actual. Si `required_approvals==1`, comportamiento idéntico al de hoy, sin ningún guard.

## K. Gate exacto previo a `payout_orchestrator`

Es el mismo guard de J — el único `if` nuevo insertado en `admin.py:1883` (justo antes de `result = submit_withdrawal_to_provider(...)`). Todo lo que ocurre desde esa línea en adelante es 100% el código de hoy, sin modificar.

## L. Validación TRC20

Nuevo archivo `simulator/address_validators.py`, **solo stdlib** (`hashlib`, ya usado igual en `auth_password_views.py:45` — no se agrega dependencia). Base58Check puro: decodificar alfabeto base58, separar payload (21 bytes) + checksum (4 bytes), verificar `checksum == SHA256(SHA256(payload))[:4]`, verificar byte de versión `0x41` (mainnet TRON, el que produce el prefijo `T`), verificar longitud decodificada. Sin llamadas de red.

## M. Validación BTC

Mismo archivo, **solo mainnet**:
- Legacy P2PKH (`1...`): Base58Check, versión `0x00`.
- P2SH (`3...`): Base58Check, versión `0x05`.
- Bech32 SegWit v0 (`bc1q...`): checksum Bech32 puro (BIP-173, sin librería), `hrp` debe ser `bc` (mainnet) — rechaza `tb1` (testnet).
- Bech32m Taproot (`bc1p...`, BIP-350): mismo mecanismo con la constante Bech32m.
Rechaza cualquier variante testnet (`m`/`n`/`2` legacy, `tb1` bech32). Cuáles de estos 4 formatos habilitar realmente depende de qué acepte NowPayments para payouts — **no verificado en este audit** (sin llamada a su API), ver riesgo V.1.

## N. Config withdrawal-specific de rutas

Auditado: `WITHDRAWAL_CURRENCY_MAP`/`WITHDRAWAL_CHOICES` (`currencies.py:32-40`) **NO es exclusivo del flujo de Wallet** — también lo consume `views.py:2222` para validar `crypto_currency` en la creación de cuentas `FUNDED_INTERNAL` (feature distinta, payout de cuentas fondeadas). Editarlo cambiaría ese flujo también — exactamente el riesgo que la instrucción pedía evitar.

**Punto correcto:** una constante nueva, exclusiva de este bloque, `settings.WALLET_WITHDRAWAL_ENABLED_ASSETS` (env-configurable, mismo patrón de parseo que `ALLOWED_HOSTS_EXTRA` en `settings.py:112`: `[x.strip() for x in os.getenv(...).split(",") if x.strip()]`), consumida SOLO por `WithdrawForm`/`withdraw_view`/la creación del challenge. `currencies.py` y `views.py:2222` quedan intocados.

## O. Cooldown implementation

`settings.WALLET_ADDRESS_CHANGE_COOLDOWN_HOURS` (env-configurable, default `24`, mismo patrón `int(os.getenv(...))` que `MAX_WITHDRAWAL_DAILY_USD`, `settings.py:971`). Se congela en `cooldown_until = verified_at + timedelta(hours=...)` en el momento de la verificación — un cambio posterior del setting no altera cooldowns ya en curso (mismo principio que `TermsAcceptance` versionando en el momento de aceptación, `models.py:1877-1891`).

Activación: **lazy-on-read** (en el lookup de "wallet ACTIVE para user+asset+network" dentro de `withdraw_view`, si hay una `PENDING_COOLDOWN` con `cooldown_until` ya pasado, se activa ahí mismo) **+ sweep periódico de Celery** como respaldo, mismo patrón que el daemon de expiración de `PendingOrder` (`tasks.py:1490`).

## P. Withdraw-all

`withdraw_all` se congela en el challenge, pero el **monto real debitado** se lee fresco: `Wallet.available_balance` bajo `select_for_update()` en el momento exacto de `debit_wallet()` (mismo timing de lock que hoy, `views.py:2370`) — no el snapshot del momento en que se creó el challenge (el balance pudo moverse en el ínterin). Nunca usa `TradingAccount.balance`. No modifica `transfer_to_wallet()` ni el bloqueo por posiciones abiertas — ese código no participa en este flujo.

## Q. Refunds / cancel / OTP expiration

Ningún dinero se mueve mientras existe solo el `challenge` — `debit_wallet()` únicamente corre después de verificar el código. Por eso: un challenge expirado (`expires_at` vencido, default `settings.WITHDRAWAL_OTP_EXPIRY_MINUTES`) o bloqueado (`attempts >= max_attempts`) simplemente no produce nada — el usuario reinicia desde el form (challenge nuevo, payload nuevo, cumpliendo "no permitir cambiar amount/wallet/network sin challenge nuevo"). Ningún refund nuevo se introduce: el único camino de refund sigue siendo el existente en `payout_orchestrator.py` (`credit_wallet(TX_CORRECTION)` sobre un `WithdrawalRequest` ya creado y debitado).

## R. Concurrency / races

- Dos challenges simultáneos del mismo usuario → bloqueado por el constraint parcial único (C).
- Balance moviéndose entre creación del challenge y verificación → resuelto leyendo `available_balance` fresco bajo lock en el momento del débito (P), no confiando en el snapshot congelado para el monto real.
- Dos admins aprobando en paralelo / doble "primera aprobación" → `select_for_update()` sobre el `WithdrawalRequest` en el momento de escribir `first_approved_by`/`second_approved_by`, mismo orden de lock que ya usa `payout_orchestrator.py:138`.
- Dos `VerifiedWithdrawalWallet` activas para el mismo `(user, asset, network)` → constraint parcial único (D) + transición de activación dentro de un bloque atómico con `select_for_update()` sobre ambas filas (la nueva y la vieja `ACTIVE`), mismo estilo que `wallet_ledger.py`.

## S. Backwards compatibility

- `WithdrawalRequest` históricos: `required_approvals` default `1` — comportamiento de hoy preservado sin backfill.
- El contrato HTTP de `/withdraw/` cambia de un paso a dos pasos **por diseño** (eso es literalmente lo que piden las reglas 1 y 3) — esto SÍ rompe el contrato actual de `withdraw_view`, no solo agrega. Los tests `test_withdrawals.py`, `test_withdraw_2fa.py`, `test_kyc_withdraw_gate.py`, `test_withdrawal_status_emails.py`, `test_withdrawal_minimum.py` necesitan actualizarse para manejar el flujo de dos pasos, no solo seguir pasando tal cual.
- `test_withdraw_no_max_limit.py` / `test_withdrawal_daily_limit.py`: sin cambios (regla 8 es no-op).
- Flujo `FUNDED_INTERNAL` (`views.py:2222`, `funded_payouts.py`): sin ningún impacto — allowlist distinta (N), nunca toca `WithdrawalEmailOTPChallenge`/`VerifiedWithdrawalWallet`.

## T. Archivos productivos exactos

**Se tocan:**
- `trx_simulator/settings.py` — `MIN_WITHDRAWAL_USD` → 1000; nuevas: `WALLET_WITHDRAWAL_ENABLED_ASSETS`, `WALLET_ADDRESS_CHANGE_COOLDOWN_HOURS`, `WITHDRAWAL_OTP_EXPIRY_MINUTES`, `WITHDRAWAL_OTP_MAX_ATTEMPTS`, `WITHDRAWAL_OTP_RESEND_COOLDOWN_SECONDS`.
- `simulator/models.py` — `WithdrawalEmailOTPChallenge`, `VerifiedWithdrawalWallet`, 6 campos nuevos en `WithdrawalRequest`.
- `simulator/migrations/0077_*.py`, `0078_*.py`, `0079_*.py`.
- `simulator/address_validators.py` (nuevo).
- `simulator/withdrawal_otp.py` (nuevo).
- `simulator/verified_wallets.py` (nuevo).
- `simulator/forms.py` — `WithdrawForm` + `WithdrawOTPVerifyForm` (nuevo) + form(s) de alta/cambio de wallet (nuevo).
- `simulator/views.py` — `withdraw_view` (tramo final reemplazado), `withdraw_otp_verify_view` (nuevo), vistas de alta/cambio de `VerifiedWithdrawalWallet` (nuevo).
- `simulator/admin.py` — `approve_withdrawals` (gate nuevo en `admin.py:1883`), `first_approve_withdrawals` (nuevo).
- `simulator/audit.py` — constantes nuevas (aditivo).
- `simulator/withdrawal_emails.py` — una función nueva (aditivo).
- `simulator/tasks.py` — una tarea periódica nueva (sweep de cooldown).
- Templates: `simulator/templates/simulator/withdraw.html` (nuevo paso de OTP) + template(s) nuevos para alta/cambio de wallet.

**NO se tocan:** `payout_orchestrator.py`, `payout_state_machine.py`, `payout_providers.py`, `wallet_ledger.py`, `funded_payouts.py`, `currencies.py`, Treasury Engine.

## U. Tests exactos (nuevos, mínimos)

- `test_withdrawal_email_otp_challenge.py` — payload congelado, `code_hash` nunca plano, expiración, lockout por intentos, resend cooldown, unicidad por usuario.
- `test_withdrawal_two_step_flow.py` — flujo completo; el WR usa exactamente los datos del challenge; `debit_wallet()` se llama una sola vez en el punto correcto.
- `test_verified_withdrawal_wallet.py` — alta (TOTP+OTP+validación), cooldown, activación (lazy y sweep), desactivación de la anterior, unicidad ACTIVE por ruta, rechazo de retiro a wallet no-ACTIVE/en cooldown.
- `test_address_validators.py` — BTC (4 formatos, válidos/checksum roto/testnet/longitud) + TRC20 (válido/checksum roto/versión incorrecta/longitud).
- `test_withdrawal_second_approval.py` — ≤1000 con 1; >1000 bloqueado tras 1, liberado tras 2 admins distintos; mismo admin rechazado; `submit_withdrawal_to_provider()` no se invoca hasta cumplirse la condición.
- `test_withdrawal_minimum_and_withdraw_all.py` — manual <1000 siempre rechazado; withdraw_all retira exactamente `available_balance` bajo lock.
- Actualizar (no reescribir): `test_withdrawals.py`, `test_withdraw_2fa.py`, `test_kyc_withdraw_gate.py`, `test_withdrawal_status_emails.py`, `test_withdrawal_minimum.py`.
- Regresión sin tocar: `test_withdraw_no_max_limit.py`, `test_withdrawal_daily_limit.py`, suite `fix02a*`.

## V. Riesgos

1. Cambio de contrato HTTP (1 paso → 2 pasos) es intencional pero rompe tests/frontend actuales — requiere actualizar template además de backend.
2. Formatos BTC realmente aceptados por NowPayments para payout **no verificados** en este audit (no se llamó su API) — confirmar antes de habilitar los 4 formatos de M.
3. Un checksum local válido no prueba que la dirección exista/esté activa on-chain — reduce errores de tipeo, no elimina el riesgo de dirección válida pero equivocada (riesgo preexistente, no resuelto ni empeorado por este diseño).
4. Cooldown 24h con activación lazy: si nadie golpea el endpoint relevante y el sweep de Celery falla, la activación se retrasa — mitigado por el sweep, pero merece el mismo monitoreo que el `pending_daemon` existente.
5. Fricción de UX: 24h de espera para una wallet nueva es lo pedido, pero vale confirmarlo con negocio antes de construir.

## W. Orden de implementación sugerido (no autorizado)

1. Migraciones aditivas (0077-0079) + modelos.
2. `address_validators.py` + tests (puro, sin DB).
3. `withdrawal_otp.py` + `WithdrawalEmailOTPChallenge` + tests.
4. `VerifiedWithdrawalWallet` + alta/cooldown/activación + tests.
5. Reescritura de `withdraw_view` + nueva `withdraw_otp_verify_view` + tests del flujo de dos pasos.
6. Gate de doble aprobación en `admin.py` + tests.
7. `WALLET_WITHDRAWAL_ENABLED_ASSETS` + ajuste de `WithdrawForm`.
8. Actualización de tests existentes afectados por el cambio de contrato HTTP.
9. Suite completa + ladder de verificación habitual.

## X. READY / NOT READY

**READY para Design Lock final**, con dos puntos no bloqueantes para el lock pero sí para implementar con confianza total:

1. Confirmar con NowPayments qué formatos de payout BTC acepta realmente (solo afecta QUÉ subset de M se habilita, no el mecanismo de validación).
2. Confirmar si `withdraw_all` debe estar disponible también con `available_balance >= 1000` (la regla 7 solo lo especifica para `<1000`) — si el negocio quiere "vaciar wallet" como opción general, es un flag de UI independiente, no cambia el diseño.

Ningún punto de este diseño requiere tocar `payout_orchestrator`, `payout_state_machine`, `payout_providers`, `wallet_ledger`, `funded_payouts`, `currencies.py` (compartido) ni Treasury Engine. Cada capacidad nueva tiene un punto de inserción preciso, verificado contra código real (no supuesto).

---

**STOP.** No implementar. No migration todavía. No git.
