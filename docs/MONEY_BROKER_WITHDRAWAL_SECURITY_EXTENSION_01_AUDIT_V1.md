# WITHDRAWAL-SECURITY-EXTENSION-01 — Auditoría Delta V1

**Base:** HEAD = origin/main = `4d5c88ab3efa7d061ccd979bafbd04cd58cb5121` (verificado)
**Alcance:** SOLO auditoría. No implementación. No git.
**Regla rectora:** extender el sistema de pagos/retiros existente (Payment-Engine-Integration-Audit confirmado como base), no reemplazarlo. No tocar `payout_orchestrator.py`, `payout_state_machine.py`, `payout_providers.py`, `wallet_ledger.py`, `funded_payouts.py`, Treasury Engine, salvo lo estrictamente necesario (ninguno de estos requiere cambios — ver más abajo).

---

## Regla por regla

### 1. Retiro mínimo normal = USD 1,000

- **EXISTE HOY:** `settings.MIN_WITHDRAWAL_USD` (`trx_simulator/settings.py:973`, default `25`, override por env), verificado en `withdraw_view` (`simulator/views.py:2355-2359`). Hay un **segundo piso redundante e independiente**: `WithdrawForm.amount_usd` tiene `min_value=Decimal("20")` hardcodeado (`simulator/forms.py:116`), no ligado al setting.
- **FALTA:** subir el default a 1000; unificar los dos pisos (hoy pueden divergir); la excepción Withdraw All (regla 2) debe poder saltarse este piso.
- **REUTILIZAR:** el mecanismo completo (setting + comparación en la vista) — mismo patrón, sin modelo nuevo.
- **CAMBIO MÍNIMO:** valor default + eliminar/alinear el mínimo hardcodeado del form + rama de excepción.

### 2. Excepción Withdraw All si `available_balance < 1,000`

- **EXISTE HOY:** `Wallet.available_balance` es materializado (`simulator/models.py:35`). `debit_wallet(wallet_id, amount, ...)` acepta cualquier Decimal positivo ≤ `available_balance` (`simulator/wallet_ledger.py:84-127`). No existe hoy ningún flag "retirar todo" en `WithdrawForm` ni en `withdraw_view`.
- **FALTA:** flag en el form + rama en la vista: si `withdraw_all=True` y `wallet.available_balance < MIN_WITHDRAWAL_USD`, usar `amount = wallet.available_balance` (leído bajo el mismo `select_for_update()` que ya se toma en `views.py:2370`) en vez del monto del form, y saltar el piso de 1000 solo en esa rama.
- **REUTILIZAR:** `debit_wallet()` tal cual, `available_balance` tal cual, el mismo orden de locks Wallet→WithdrawalRequest ya usado en `views.py:2367-2393`.
- **CAMBIO MÍNIMO (I):** solo `forms.py` + rama en `withdraw_view`. Cero cambios en `wallet_ledger.py`. Cero modelo nuevo.

### 3. TOTP actual + OTP por email nuevo

- **EXISTE HOY:** TOTP ya implementado y exigido en `views.py:2327-2341` vía `two_factor.verify_totp()`; `TOTPDevice` (`models.py:1838`). Lo que existe de "email" es de **otro propósito**:
  - `EmailVerification` (`models.py:1857`) = flag único "email confirmado" vía link firmado (`email_verification.py`, token de 48h, sin fila en DB por uso) — NO es un código de un solo uso por transacción.
  - `withdrawal_emails.py` = notificaciones de **estado** (solicitado/aprobado/...), no un código de desafío.
  - Grep de `OTP|otp_code|one_time|code_hash|expires_at` en todo `simulator/*.py` no arrojó ningún modelo con forma "código de 6 dígitos + expiración + intentos". El reset de password usa `default_token_generator` de Django (determinístico, no esta forma).
- **FALTA:** un modelo nuevo, pequeño, para el OTP de email por retiro (código hasheado, propósito, `expires_at`, `consumed_at`/intentos, ligado al `WithdrawalRequest` o a la acción).
- **REUTILIZAR:** `tasks.send_email_async` (ya usado por `withdrawal_emails.py`) para el envío; `two_factor.py` como plantilla estructural (generar → verificar); `withdrawal_emails.py` como plantilla para UNA función nueva de envío de OTP, sin tocar las funciones `EVENT_*` existentes.
- **CAMBIO MÍNIMO / F (sin tocar `payout_orchestrator.py`):** el orquestador solo recibe un `WithdrawalRequest` que YA está en `STATUS_PENDING` — no sabe ni le importa cómo llegó a existir. El OTP de email se verifica enteramente aguas arriba, dentro de `withdraw_view`, en el mismo punto donde ya se verifica TOTP (`views.py:2327-2341`), **antes** de `WithdrawalRequest.objects.create(...)`. Cero cambios en `payout_orchestrator.py`.

### 4. Wallet de destino debe estar previamente verificada/autorizada

- **EXISTE HOY:** `wallet_address` es un `CharField` libre (`models.py:733`), validado solo por `WithdrawForm.clean_wallet_address()` (`forms.py:147-151`, mínimo 20 caracteres). No existe ningún modelo de direcciones autorizadas/whitelisted por usuario en todo el codebase (grep sin resultados).
- **FALTA:** capacidad enteramente nueva — modelo de "dirección autorizada" (usuario + red + dirección) + el flujo de alta/verificación de esa dirección (regla 5) + el chequeo en `withdraw_view` de que `wallet_address` pertenece a esa lista antes de aceptar el retiro.
- **REUTILIZAR:** patrón `User` FK, choices de red ya en `currencies.py`, y los primitivos TOTP + email-OTP de la regla 3 para el propio flujo de verificación de la dirección.
- **CAMBIO MÍNIMO:** un modelo nuevo pequeño + un mini-flujo "verificar nueva dirección" (reutilizando los checks de la regla 3) + un lookup adicional en `withdraw_view`.

### 5. Cambio de wallet: TOTP + email OTP + validación red/address + cooldown configurable

- **EXISTE HOY:** no hay validadores de formato por red en ningún lado (grep sin resultados; no hay librería de direcciones instalada — revisé `requirements.txt` y `pip list`: no está `base58`, `bech32`, `coincurve`, `web3`, `eth-utils`, nada). No hay concepto de "cooldown" ligado a direcciones; lo único similar es `simulator/ratelimit.py`, un rate-limiter HTTP por ventana fija en Redis (login, POST de withdraw, etc.) — mecanismo distinto (throttling por request, no una regla de negocio "N horas desde el último cambio").
- **FALTA:** (a) validadores de formato por red — regex simple, sin dependencia nueva para chequeo básico (BTC: prefijo `1`/`3`/`bc1`; TRC20: prefijo `T`, base58, 34 chars) — **sin checksum real** salvo que se agregue una librería (ver preguntas abiertas); (b) campo de cooldown (p. ej. `last_address_change_at`) en el modelo nuevo de la regla 4.
- **REUTILIZAR:** TOTP + email OTP de la regla 3; patrón de `settings.py` (constante configurable por env, igual que `MIN_WITHDRAWAL_USD`) para la ventana de cooldown.
- **CAMBIO MÍNIMO:** dos funciones puras (validadores) + un campo + un chequeo en el flujo de cambio de dirección.

### 6. Soportar inicialmente USDT/TRC20 y BTC mainnet

- **EXISTE HOY:** `WITHDRAWAL_CURRENCY_MAP` (`currencies.py:32-38`) expone hoy 5 monedas para retiro: `btc, eth, usdttrc20, sol, bnbbsc`. El propio docstring del archivo dice "To add a currency: append here only" — ya es el punto único de control para deposit/withdrawal.
- **FALTA:** reducir `WITHDRAWAL_CURRENCY_MAP` a `{btc, usdttrc20}` para este lanzamiento.
- **REUTILIZAR:** el mecanismo de `currencies.py` completo — es exactamente el punto de extensión pensado para esto; ningún archivo/modelo nuevo.
- **CAMBIO MÍNIMO:** recortar el diccionario a 2 entradas.
- **Pregunta abierta (no decidir ahora):** `eth/sol/bnbbsc` están habilitadas hoy para retiro; quitarlas cambia comportamiento visible al usuario de inmediato (dropdown). Los `WithdrawalRequest` históricos con esas monedas no se ven afectados (CharField sin FK/constraint contra el mapa).

### 7 y 8. Segunda aprobación (>1,000) / aprobación única (=1,000)

- **EXISTE HOY:** `WithdrawalRequest.reviewed_by/reviewed_at` (`models.py:744-748`) son campos únicos, escritos **una sola vez**, dentro de `payout_orchestrator.submit_withdrawal_to_provider()` (`payout_orchestrator.py:144`) — que es el MISMO paso que envía el pago a NowPayments. En este sistema, "aprobar" y "enviar al proveedor" son **el mismo paso atómico**, ejecutado por `admin.py::approve_withdrawals` (`admin.py:1855-1918`), una acción bulk de Django Admin protegida solo por `superuser_required_action` (un solo admin, sin concepto de aprobador distinto, sin estado intermedio "primera aprobación" que frene antes del envío).
- **FALTA:** esta es la segunda capacidad genuinamente nueva del bloque — un gate de doble aprobación no existe hoy porque "aprobar" YA ES "enviar". Se necesita (a) un modelo pequeño de tracking de aprobaciones (1 fila por `WithdrawalRequest`, aprobador 1, timestamp, exige un staff DISTINTO para la 2ª cuando `amount_usd > 1000`), o (b) nuevos campos en `WithdrawalRequest` para un estado intermedio antes de llamar a `submit_withdrawal_to_provider()`.
- **REUTILIZAR:** patrón `superuser_required_action`; `AuditLog` + constantes `EV_WITHDRAW_*` (`audit.py:30-46`) para registrar cada paso de aprobación; la propia acción `approve_withdrawals` como plantilla para una nueva acción "primera aprobación" que se detiene antes de invocar al orquestador.
- **CAMBIO MÍNIMO / G (sin reescribir el flujo de `WithdrawalRequest`):** `submit_withdrawal_to_provider()` y su call site quedan exactamente igual; lo que se gatea es la **llamada** a esa función — `approve_withdrawals` solo procede a invocarla cuando la condición de aprobación está satisfecha para ese WR, usando el modelo/campo nuevo para trackear al "aprobador #1" por separado de `reviewed_by` (que sigue significando "quien disparó el envío" — el único para ≤1000, o el último para >1000). Cero cambios en `payout_state_machine.py` / `PayoutAttempt`.

### 9 y 10. Sin daily cap, sin máximo arbitrario por retiro

- **EXISTE HOY (decisión de producto YA tomada e implementada):** `settings.MAX_WITHDRAWAL_DAILY_USD` existe (`settings.py:971`, `=1500`) pero está **muerto** — cero referencias fuera de su propia definición (grep confirmado). `daily_used` (`views.py:103-111`) se calcula y se muestra en el template solo como info, sin bloquear nada. `test_withdrawal_daily_limit.py` y `test_withdraw_no_max_limit.py` ya afirman explícitamente "gate eliminado" / "no hay techo fijo — el dinero es del usuario". No existe ningún máximo por retiro en el código.
- **FALTA:** nada. Estas dos reglas no requieren cambio.
- **Nota:** `MAX_WITHDRAWAL_DAILY_USD` sin usar es un riesgo latente (alguien podría cablearlo por error a futuro) — limpieza opcional, no requerida por este bloque.

---

## H — Validación TRC20/BTC reutilizando dependencias actuales

No hay dependencias instaladas para validación de direcciones (`base58`, `bech32`, `coincurve`, `web3`, `eth-utils` — ninguna presente). La única validación reutilizable hoy es genérica (`len(addr) >= 20`, `forms.py:147-151`). Cualquier validación por red es delta nuevo: regex de formato (sin dependencia) o checksum real (con dependencia nueva) — decisión de Design Lock, ver preguntas abiertas.

---

## Archivos EXACTOS que cambiarían

**Se tocan:**
- `trx_simulator/settings.py` — default de `MIN_WITHDRAWAL_USD`; nueva constante de cooldown configurable.
- `simulator/currencies.py` — recortar `WITHDRAWAL_CURRENCY_MAP`.
- `simulator/forms.py` — `WithdrawForm` (quitar mínimo hardcodeado, agregar flag withdraw-all); form(s) nuevos para alta/cambio de dirección + ingreso de OTP.
- `simulator/models.py` — modelo(s) nuevos: OTP de email, dirección autorizada (con campo de cooldown), tracking de aprobación (o campos nuevos en `WithdrawalRequest`).
- `simulator/migrations/0077_*.py` (y posiblemente 0078/0079) — migraciones de lo anterior.
- `simulator/views.py` — `withdraw_view` (rama de mínimo/withdraw-all, paso de OTP por email, chequeo de whitelist de dirección); vista(s) nuevas para alta/cambio de dirección + verificación de OTP.
- `simulator/admin.py` — `approve_withdrawals` (gatear la llamada a `submit_withdrawal_to_provider()` tras la doble aprobación); posible acción nueva "primera aprobación".
- `simulator/audit.py` — nuevas constantes `EV_WITHDRAW_*` / `EV_ADDRESS_*` (aditivo).
- Módulo nuevo, p. ej. `simulator/withdrawal_otp.py` (misma forma que `two_factor.py`) — generar/enviar/verificar el OTP de email.
- Validadores de dirección por red — función(es) pura(s), nuevo archivo o dentro de `currencies.py`.
- `simulator/withdrawal_emails.py` — UNA función nueva para el email de OTP (aditivo; las funciones `EVENT_*` existentes no se tocan).

**NO se tocan:** `payout_orchestrator.py`, `payout_state_machine.py`, `payout_providers.py`, `wallet_ledger.py`, `funded_payouts.py`, Treasury Engine (fuera de alcance total).

---

## migration YES/NO

**YES.** Como mínimo 2, probablemente 3 tablas/campos nuevos:
1. OTP de email (regla 3).
2. Dirección autorizada + cooldown (reglas 4/5).
3. Tracking de doble aprobación (reglas 7/8) — salvo que se resuelva con campos nuevos en `WithdrawalRequest` en vez de modelo separado (decisión de Design Lock).

---

## Tests mínimos nuevos

- Mínimo elevado a 1000 + alineación form/settings (extender `test_withdrawal_minimum.py`).
- Withdraw All: balance<1000 → retira todo; balance≥1000 → rama no aplica, sigue el mínimo normal.
- OTP de email: requerido, código incorrecto bloquea, código expirado bloquea, código ligado a la acción específica.
- Dirección debe estar pre-verificada: dirección no verificada rechazada aunque TOTP+2FA sean correctos.
- Cambio de dirección: exige TOTP+email OTP+cooldown; intento antes de que expire el cooldown bloqueado.
- Validación de formato por red: BTC válido/inválido, TRC20 válido/inválido.
- Monedas de retiro recortadas a btc/usdttrc20 (las demás ya no aparecen en choices).
- Segunda aprobación: >1000 bloqueado tras 1 aprobación, liberado tras 2 admins DISTINTOS; mismo admin dos veces rechazado.
- Exactamente 1000 → una sola aprobación alcanza.
- Regresión: `test_withdraw_no_max_limit.py` y `test_withdrawal_daily_limit.py` deben seguir pasando sin modificar (no hay daily cap, no hay máximo arbitrario).

**Tests existentes reutilizables tal cual (no duplicar):** `test_withdraw_2fa.py`, `test_kyc_withdraw_gate.py`, `test_withdrawal_status_emails.py`, `test_withdrawals.py`, `test_withdraw_no_max_limit.py`, `test_withdrawal_daily_limit.py`, suite `fix02a*` de payout (orquestador no tocado, no requiere tests nuevos ahí).

---

## READY / NOT READY para Design Lock

**NOT READY todavía.** El delta está bien acotado (cero cambios en orquestador/state machine/providers/ledger/Treasury, reutilización real y suficiente de TOTP/KYC/`debit_wallet`/`AuditLog`/`available_balance`), pero hay dos capacidades genuinamente nuevas (modelo de OTP por email, gate de doble aprobación) y una zona gris (modelo de dirección autorizada) que necesitan decisión explícita antes de poder cerrar el Design Lock.

### Preguntas abiertas para el usuario (no inventar valores)

1. **Modelo de OTP:** ¿uno solo, genérico, que sirva tanto para retiro como para cambio de dirección, o dos modelos separados?
2. **Doble aprobación:** ¿modelo `WithdrawalApproval` separado (mejor para historial/auditoría), o dos campos nuevos directo en `WithdrawalRequest`?
3. **Recorte de monedas:** ¿se edita `WITHDRAWAL_CURRENCY_MAP` directamente (efecto inmediato en el dropdown), o se agrega un flag "habilitada hoy" separado para poder revertir sin deploy?
4. **Validación de dirección:** ¿solo formato por regex (sin nueva dependencia), o checksum real agregando una librería (base58/bech32)? Esto es relevante para seguridad de fondos: una dirección con formato válido pero checksum inválido puede destruir fondos on-chain de forma irrecuperable.
5. **Cooldown:** ¿valor default y dónde se configura (constante en `settings.py` vía env, como `MIN_WITHDRAWAL_USD`, o configurable desde admin)?

---

**STOP.** No implementar. No git.
