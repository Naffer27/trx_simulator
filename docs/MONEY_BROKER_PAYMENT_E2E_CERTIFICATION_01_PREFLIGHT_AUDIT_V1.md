# PAYMENT-E2E-CERTIFICATION-01 — Pre-Flight Audit V1

Base verificada: HEAD = origin/main = `50f3930ff78e81a99d7c43beccd4a818556d89fc`, tag `withdrawal-security-extension-01-v1` ✓. Protegidos verificados por MD5 (`test_book06j1...py`, `db.sqlite3.backup_before_0069_0072`) — intactos. Solo auditoría — no implementación, no DB, no pagos, no git.

---

## 1. Runtime

`INSTALLED_APPS` tiene `"daphne"` como primera entrada (`settings.py:122`) — convención de Django Channels que hace que `manage.py runserver` sirva automáticamente bajo ASGI/WebSocket. **No hace falta un proceso `daphne` separado en local** (eso es solo para producción, detrás de nginx, ver `deploy/systemd/daphne.service`).

| Servicio | Necesario | Comando local exacto |
|---|---|---|
| Redis | **Sí** — broker de Celery, canal de WebSocket, rate limiting, cache de precios | Ya corriendo (`redis-cli ping` → `PONG`, verificado ahora). Si no: `redis-server` (fuera del venv, es un binario de sistema/brew). |
| App server (ASGI+WS) | **Sí** | `./.venv/bin/python manage.py runserver` |
| Celery worker | **Sí, crítico** — sin worker, `send_email_async.delay(...)` se encola en Redis y NUNCA se ejecuta → el código OTP por email jamás llegaría, bloqueando el retiro | `./.venv/bin/celery -A trx_simulator worker --loglevel=INFO` |
| Celery beat | Opcional para la certificación manual — solo mueve tareas periódicas de reconciliación/sweep (`reconcile_deposits`, `reconcile_withdrawals`, `sweep_verified_wallets`, daemon de posiciones), no el camino síncrono de las vistas. Recomendado si además quieres certificar el circuito de reconciliación automática. | `./.venv/bin/celery -A trx_simulator beat --scheduler redbeat.RedBeatScheduler --loglevel=INFO` |

Nada de esto se arrancó — solo se verificó Redis con `ping`.

---

## 2. NOWPayments

**Variables (SET/NOT SET, sin valores):**

| Variable | Estado |
|---|---|
| `NOWPAYMENTS_API_KEY` | SET |
| `NOWPAYMENTS_IPN_SECRET` | SET |
| `NOWPAYMENTS_CALLBACK_URL` (override real usado por el código) | SET |
| `NOWPAYMENTS_WEBHOOK_URL` (definida en `settings.py:974`) | SET — **pero no la consume ningún código**, ver hallazgo abajo |
| `NOWPAYMENTS_EMAIL` (JWT payout) | SET |
| `NOWPAYMENTS_PASSWORD` (JWT payout) | SET |
| `WITHDRAWAL_OTP_HASH_KEY` | NOT SET — cae a `SECRET_KEY` (fallback documentado y esperado) |
| `APP_ENV` | `development` (no seteada explícitamente, default) |
| `DEBUG` | `True` |

**Hallazgo 1 — variable muerta:** `settings.py:974` define `NOWPAYMENTS_WEBHOOK_URL` pero **ningún archivo la lee** (grep en todo `simulator/*.py`, cero hits de uso real). El override que el código SÍ usa es `NOWPAYMENTS_CALLBACK_URL`, leído directamente por `nowpayments.py::_resolve_callback_url()`. `.env.example` documenta la variable equivocada (`NOWPAYMENTS_WEBHOOK_URL`) — quien siga ese ejemplo al pie de la letra configuraría una variable que el código ignora.

**Hallazgo 2 — override de URL completa, no de host:** `_resolve_callback_url()` (`nowpayments.py:52-79`) — si `NOWPAYMENTS_CALLBACK_URL` está seteada, **reemplaza literalmente toda la URL** (no solo el host) para depósito Y para retiro por igual, porque `create_payment()` y `create_payout_with_token()` llaman a la misma función con su propio `generated_url` pero el override ignora ese argumento. Si se usa un túnel (ngrok) con un valor fijo para probar depósito y retiro en la misma sesión, **ambos webhooks apuntarían literalmente a la misma URL** salvo que se cambie la variable entre pruebas. Hay que decidir esto antes de certificar ambos flujos con túnel.

**Hallazgo 3 — CRÍTICO — sin sandbox, hardcodeado a producción:** `nowpayments.py:25` → `_BASE = "https://api.nowpayments.io/v1"`, constante fija. Grep de `"sandbox"` en todo el proyecto (`.py`, `.env.example`) → **cero resultados**. El código **no tiene ningún mecanismo de sandbox** — sea cual sea la API key configurada, toda llamada (`create_payment`, `create_payout_with_token`, `estimate_price`) golpea el NowPayments de **producción real**. Esto determina directamente la categorización de la sección 10.

---

## 3. Cuenta de prueba

Revisé los 47 usuarios no-superuser existentes. **Ninguno** tiene simultáneamente KYC aprobado + TOTP confirmado + wallet verificada — eso es esperado, esos son pasos del propio procedimiento E2E, no pre-condiciones a falsear.

**Candidata recomendada: `smoketest_01` (id=35)** — nombre explícitamente de prueba, sin datos de persona real.

| Campo | Valor |
|---|---|
| user id | 35 |
| Wallet | `$50.00` disponible, `$0.00` pending, USD |
| TradingAccount #41 | tipo `CHALLENGE`, tier `10K`, balance `$10,000`, equity `$10,000`, **status `Suspendido`** |
| Posiciones abiertas | 0 |
| KYC | sin perfil (no iniciado) |
| 2FA/TOTP | no confirmado |
| Email verificado | Sí |
| Términos aceptados | Sí |
| Wallets verificadas | 0 |
| Retiros previos | 0 (historial limpio, sin interferencia del guard de "un pendiente a la vez") |

**Gap a resolver como PARTE del procedimiento** (no antes): aprobar KYC, enrolar TOTP, registrar+verificar wallet de retiro. Además, la única `TradingAccount` existente es tipo `CHALLENGE` (reglas de profit target/drawdown, no apta para una prueba mínima simple) y está **Suspendido** — para E2E-02/03/04 conviene crear una cuenta `RETAIL`/`STANDARD` nueva para este usuario en vez de reactivar la CHALLENGE existente. Nada de esto se tocó.

Usuarios reales descartados a propósito (`naffer`, `Pedro`, `Miguel`, etc. — nombres/emails de personas reales) para no mezclar certificación técnica con cuentas de producción reales.

---

## 4. Deposit flow — trace exacto

```
GET/POST /deposit/          → deposit_view()                         (views.py:1581)
  gates: email verificado → términos aceptados
  Deposit.objects.create(status=STATUS_PENDING)                       (models.py — Deposit)
  log_audit(EV_DEPOSIT_CREATED)
  _np.create_payment(amount_usd, crypto_currency, deposit.id, callback_url)   ← LLAMADA REAL A NOWPAYMENTS PROD
  Deposit actualizado: nowpayments_payment_id, pay_address, pay_amount, status=STATUS_WAITING
  redirect → /deposit/<id>/  (deposit_status_view)

POST /deposit/callback/     → deposit_callback()                      (views.py:1687)
  1. HMAC-SHA512 verificado ANTES de tocar la DB — nowpayments.py::verify_ipn_signature()
  2. Deposit localizado por nowpayments_payment_id, fallback por order_id (pk)
  3. log_audit(EV_DEPOSIT_CALLBACK) — se registra CADA intento, incluso duplicados
  4. transaction.atomic() + Deposit.objects.select_for_update()
  5. Gate de idempotencia: if deposit.credited: return {"ok": True, "idempotent": True}  ← aquí se certifica idempotencia
  6. if payment_status in Deposit.CREDITED_STATUSES ({finished, confirmed}):
       credit_wallet(wallet.id, credit_amount, WalletTransaction.TX_DEPOSIT, deposit=deposit)
       Deposit.credited = True, credited_at, confirmed_at
```

**Idempotencia — cómo certificarla:** reenviar el MISMO payload de IPN (mismo `payment_id`, firma válida) dos veces seguidas. Primera vez → `credited=True` + `WalletTransaction` creada + `Wallet.available_balance` sube. Segunda vez → `{"ok": true, "idempotent": true}`, **cero** `WalletTransaction` nueva, balance sin cambio. Esto es 100% local (no requiere un segundo pago real) una vez que se tiene un IPN firmado válido.

---

## 5. Wallet → Trading (transfer_to_account)

```
wallet_ledger.py::transfer_to_account(wallet_id, trading_account_id, amount, ...)
  1. InternalTransfer.objects.create(status=ST_PENDING)
  2. transaction.atomic():
       InternalTransfer → ST_PROCESSING
       TradingAccount.objects.select_for_update()
       debit_wallet(wallet_id, amount, TX_TRANSFER_OUT)     ← su propio select_for_update(Wallet)
       TradingAccount.balance += amount; equity = balance (sin posiciones abiertas, equity==balance)
       LedgerEntry.objects.create(event_type=EV_DEPOSIT, meta={"source":"wallet_transfer", ...})
       InternalTransfer → ST_COMPLETED
  3. Excepción en cualquier punto → InternalTransfer → ST_FAILED, rollback completo
```

**Controles:** `InsufficientFunds` si `Wallet.available_balance < amount` (levantado dentro de `debit_wallet()`); orden de lock Wallet→TradingAccount (single global choke point del archivo); no hay chequeo de KYC/2FA en esta función — es movimiento interno entre estructuras propias del mismo usuario, sin salida al exterior.

---

## 6. Trading test — propuesta mínima (NO ejecutar)

- **Instrumento:** `EUR/USD` — spec confirmada (`market_data/symbol_specs.py:78`): `min_lot=0.01`, `lot_step=0.01`, `contract_size=100000`.
- **Tamaño:** `0.01` lotes (el mínimo permitido) — exposición nocional ≈ $1,000, pip value ≈ $0.10, riesgo trivial.
- **Cuenta:** una `TradingAccount` tipo `RETAIL` o `STANDARD` nueva (no la `CHALLENGE` Suspendido existente) — sin reglas de profit-target/drawdown de challenge que compliquen la certificación.
- **Balances a observar:** `TradingAccount.balance`/`.equity`/`.margin_used` antes y después de abrir; después de cerrar, `balance` debe reflejar el P&L exacto de la orden (positivo o negativo mínimo, según dirección del precio).
- **Ledger a revisar:** `LedgerEntry` con `event_type=EV_REALIZED` (o el equivalente de cierre) en la cuenta; `BrokerLedger` con `revenue_type=REV_SPREAD` (y `REV_COMMISSION` si la cuenta cobra comisión) generado por la operación — confirma que el spread/comisión se contabilizó exactamente una vez.
- **Position/Trade:** confirmar `Position` se crea al abrir y se elimina al cerrar; `Trade` (fill) queda con `entry_price`/`exit_price`/`profit_loss` consistentes.

---

## 7. Trading → Wallet (transfer_to_wallet)

```
wallet_ledger.py::transfer_to_wallet(wallet_id, trading_account_id, amount, ...)
  open_positions = Position.objects.filter(account=account).count()
  if open_positions > 0:
      raise ValueError("... Close all positions before withdrawing to wallet.")   ← BLOQUEO CONFIRMADO
  if account.balance < amount:
      raise InsufficientFunds(...)
  → LedgerEntry(event_type=EV_WITHDRAW, meta={"destination":"wallet_transfer",...})
  → credit_wallet(wallet_id, amount, TX_TRANSFER_IN)
  → InternalTransfer → ST_COMPLETED
```

**Confirmado:** con posiciones abiertas, la función levanta `ValueError` de inmediato (antes de cualquier lock/escritura) — el flujo NO permite retirar capital que respalda posiciones activas. Sin posiciones abiertas, transfiere sin fricción adicional (no exige KYC/2FA — es movimiento interno).

---

## 8. Withdrawal flow — trace completo (desde commit 50f3930, WITHDRAWAL-SECURITY-EXTENSION-01)

```
POST /withdraw/ → withdraw_view()
  gates: email → términos → TOTP (2FA) → KYC
  requiere: VerifiedWithdrawalWallet ACTIVA del usuario para el asset/network elegido
  monto: manual ≥ $1,000 (MIN_WITHDRAWAL_USD) O withdraw_all=True (usa available_balance)
  create_challenge() → WithdrawalEmailOTPChallenge(purpose=WITHDRAWAL, status=PENDING)
     payload congelado: amount_usd/withdraw_all/asset/network/wallet_address
     code_hash = HMAC-SHA256(key, "challenge_id:user_id:purpose:code")   ← fix de hardening reciente
  email con código de 6 dígitos (withdrawal_emails.py::send_withdrawal_otp_email)
  redirect → /withdraw/otp/

POST /withdraw/otp/ → withdraw_otp_verify_view() → _finalize()
  verify_challenge(challenge_id, code, user)     ← self-contained, su propia transacción
  transaction.atomic():
    Wallet.select_for_update()
    guard: sin otro WithdrawalRequest PENDING
    final_amount = available_balance fresco (si withdraw_all) o amount_usd congelado
    debit_wallet(TX_WITHDRAW)
    WithdrawalRequest.objects.create(status=PENDING, required_approvals = 2 if final_amount>1000 else 1,
                                      otp_challenge=challenge)
    mark_challenge_used(challenge)               ← status USED, single-use

Admin — Django Admin actions (WithdrawalRequestAdmin):
  required_approvals==1 → approve_withdrawals() aprueba y envía directo (comportamiento histórico, sin cambios)
  required_approvals==2 (>$1,000):
    first_approve_withdrawals() → first_approved_by/at, NO llama al orquestador
    approve_withdrawals() por un admin DISTINTO → second_approved_by/at → recién ahí:
      submit_withdrawal_to_provider() (payout_orchestrator.py, sin modificar)
        → NowPaymentsAdapter.create_payout()      ← LLAMADA REAL A NOWPAYMENTS PROD (payout real de crypto)
        → PayoutAttempt(status=SUBMITTED → PROCESSING)
        → WithdrawalRequest.status = PROCESSING, reviewed_by/at

POST /withdraw/callback/ → withdraw_payout_callback()
  HMAC verificado → PayoutWebhookEvent (inbox durable) → process_webhook_event()
  → PayoutAttempt/WithdrawalRequest → COMPLETED, o FAILED (con credit_wallet(TX_CORRECTION) de refund), o UNKNOWN
```

---

## 9. Test cases manuales

| Caso | Qué certifica | Categoría (ver sección 10) |
|---|---|---|
| E2E-01 | Depósito completo (invoice real O callback simulado + idempotencia) | B/C según sub-modo |
| E2E-02 | `Wallet → TradingAccount` vía `transfer_to_account()` | A |
| E2E-03 | Trade mínimo (0.01 lote EUR/USD) abrir+cerrar, `LedgerEntry`/`BrokerLedger` | A |
| E2E-04 | `TradingAccount → Wallet` vía `transfer_to_wallet()`, con y sin posición abierta | A |
| E2E-05 | Retiro exactamente `$1,000` → una sola aprobación | B (hasta antes de `submit_withdrawal_to_provider`) / C (si se aprueba y se envía de verdad) |
| E2E-06 | Retiro `>$1,000` → doble aprobación, mismo admin rechazado, admin distinto autoriza | B / C (igual que arriba) |
| E2E-07 | Código OTP incorrecto / expirado → bloqueo, `attempts` incrementa, sin debitar | A |
| E2E-08 | Reenviar el mismo IPN de depósito dos veces → sin doble crédito | A (con IPN sintético firmado) / C (si viene de un pago real) |
| E2E-09 | Reenviar el mismo webhook de payout dos veces → sin doble refund/reconciliación duplicada | A (con webhook sintético firmado) / C (si viene de un payout real) |

---

## 10. Safety — categorización

**A. Totalmente local/mock (sin tocar NowPayments real):**
- E2E-02, E2E-03, E2E-04 (todo interno: Wallet↔TradingAccount↔trading).
- E2E-07 (OTP es 100% interno — no involucra a NowPayments en absoluto).
- E2E-08/E2E-09 en su variante "sintética": construir un JSON de IPN a mano, firmarlo con `hmac.new(NOWPAYMENTS_IPN_SECRET, ...)` (la misma clave que ya está configurada) y postearlo directo a `/deposit/callback/` o `/withdraw/callback/` — certifica firma + idempotencia + máquina de estados **sin gastar un centavo ni tocar la API real**. Esto es exactamente lo que ya hacen los tests automatizados del repo (`test_fix02a2_webhook.py`, etc.).
- E2E-05/E2E-06 **hasta el punto de la segunda aprobación** (crear el `WithdrawalRequest`, primera/segunda aprobación) — nada de esto llama a NowPayments todavía; el gate de doble aprobación existe exactamente para frenar ANTES de esa llamada.

**B. Requiere provider (sandbox) — no disponible en este código:**
- No aplica realmente, porque el código **no tiene sandbox** (Hallazgo 3, sección 2). Cualquier cosa que antes hubiera sido "B" en un proyecto con sandbox real, acá cae directo en C.

**C. Requiere dinero/crypto real (NO ejecutar sin autorización explícita):**
- **Crear un depósito real** vía `deposit_view` → `_np.create_payment()` genera una dirección de depósito real y espera un pago real.
- **Aprobar un retiro hasta el final** (segunda aprobación completa para >$1,000, o la única aprobación para =$1,000) → dispara `submit_withdrawal_to_provider()` → `NowPaymentsAdapter.create_payout()` → payout real de crypto desde el balance de NowPayments de producción.
- Recibir un callback **real** de NowPayments (a diferencia del sintético firmado a mano) para E2E-01/E2E-08/E2E-09 en su variante "de verdad".

---

## 11. RESULTADO

**A. READY / NOT READY:** **READY para certificación E2E en modo A/local únicamente.** NOT READY para cualquier paso que toque NowPayments real (categoría C) sin tu autorización explícita — y aunque la autorices, el código no ofrece manera de hacerlo en sandbox (Hallazgo 3), así que esa autorización sería literalmente autorizar dinero/crypto real.

**B. Servicios a abrir:**
1. Redis (ya corriendo)
2. `./.venv/bin/python manage.py runserver` (ASGI/WS vía daphne automático)
3. `./.venv/bin/celery -A trx_simulator worker --loglevel=INFO` (crítico — sin esto el OTP por email nunca llega)
4. `./.venv/bin/celery -A trx_simulator beat --scheduler redbeat.RedBeatScheduler --loglevel=INFO` (opcional, solo si también quieres certificar reconciliación automática)

**C. Estado de configuración NowPayments:** API key, IPN secret, callback override, y credenciales de payout (email/password) — todos **SET**. `WITHDRAWAL_OTP_HASH_KEY` NOT SET (fallback esperado a `SECRET_KEY`). Hallazgos: (1) `NOWPAYMENTS_WEBHOOK_URL` está seteada pero el código no la usa — la real es `NOWPAYMENTS_CALLBACK_URL`; (2) el override de callback reemplaza la URL completa, no solo el host — mismo valor se aplicaría a depósito y retiro; (3) **cero soporte de sandbox — todo hardcodeado a `https://api.nowpayments.io/v1` de producción.**

**D. Cuenta recomendada:** `smoketest_01` (user id 35) — wallet con $50, email verificado, términos aceptados, sin retiros previos. Faltan (a completar como parte del procedimiento, no antes): aprobación KYC, enrolamiento TOTP, registro+verificación de wallet de retiro, y una `TradingAccount` RETAIL/STANDARD nueva (la CHALLENGE existente está Suspendido).

**E. Procedimiento paso a paso** (modo A/local, sin tocar NowPayments real):
1. Levantar Redis + `runserver` + Celery worker.
2. Aprobar KYC de `smoketest_01` desde el admin (o el flujo normal si se prefiere).
3. Enrolar TOTP para `smoketest_01` (flujo real de `/account/2fa/setup/`).
4. Registrar y verificar una wallet TRC20 (flujo real de `/withdraw/wallets/register/` + `/withdraw/wallets/otp/` — el código real de OTP corre, el worker de Celery entrega el email real; para cooldown, avanzar `cooldown_until` en el mismo estilo que los tests, o esperar 24h reales, o bajar `WALLET_ADDRESS_CHANGE_COOLDOWN_HOURS` temporalmente vía env — decisión tuya, no la tomo).
5. Crear una `TradingAccount` RETAIL/STANDARD nueva para el usuario.
6. E2E-01 en modo sintético: construir y firmar un IPN de depósito a mano, postearlo a `/deposit/callback/` dos veces (idempotencia).
7. E2E-02: transferir de Wallet a la nueva TradingAccount.
8. E2E-03: abrir y cerrar 0.01 lote EUR/USD.
9. E2E-04: transferir de vuelta a Wallet (con y sin posición abierta, para confirmar el bloqueo).
10. E2E-05/06: solicitar retiro real por el flujo completo hasta justo antes de la aprobación final — verificar OTP, verificar `required_approvals`, verificar el gate de aprobación (con y sin doble aprobación) — **detenerse ahí**, no dar la aprobación final que dispara el payout real.
11. E2E-07: probar código OTP incorrecto y expirado en un challenge separado.
12. E2E-08/09 en modo sintético: IPN de payout firmado a mano, postear dos veces.

**F. Qué observar en cada paso:** ver columnas "Balances a observar" / "Ledger a revisar" en secciones 4-8 arriba — resumen: `Wallet.available_balance`, `WalletTransaction` (tipo y monto), `TradingAccount.balance/equity`, `LedgerEntry`, `BrokerLedger`, `WithdrawalRequest.status/required_approvals/first_approved_by/second_approved_by`, `WithdrawalEmailOTPChallenge.status/attempts`, `VerifiedWithdrawalWallet.status`, `AuditLog` por cada evento, y en el admin: `PayoutAttempt` (si se llega hasta ahí).

**G. Qué puede probarse en sandbox:** nada, porque no existe sandbox en este código (Hallazgo 3) — todo lo "no-C" de este plan es en realidad **local/sintético**, no sandbox del proveedor.

**H. Qué requeriría dinero real:** crear un depósito real y esperar el pago; aprobar un retiro hasta el final (la aprobación que dispara `submit_withdrawal_to_provider()`); recibir callbacks reales de NowPayments en lugar de sintéticos firmados a mano.

**I. Riesgos/bloqueantes:**
1. **Sin Celery worker corriendo, el retiro completo es imposible de certificar** (el email OTP nunca llega) — bloqueante operativo, no de código.
2. **Sin sandbox en el código**, cualquier intento de "probar el proveedor de verdad" es dinero/crypto real — no hay término medio.
3. El override de callback URL (`NOWPAYMENTS_CALLBACK_URL`) es de string completo, no de host — si se decide usar un túnel para probar depósito y retiro reales en la misma sesión, hay que coordinarlo manualmente.
4. La única `TradingAccount` de la cuenta candidata es CHALLENGE y está Suspendido — no reactivable sin código nuevo o reactivación manual (fuera de este audit).
5. `WALLET_ADDRESS_CHANGE_COOLDOWN_HOURS` (24h real) bloquea usar una wallet recién registrada de inmediato — necesita una decisión tuya sobre cómo saltarlo para la certificación (esperar, o bajar el valor por env temporalmente).

---

**STOP.** No implementado. No ejecutado. No git.
