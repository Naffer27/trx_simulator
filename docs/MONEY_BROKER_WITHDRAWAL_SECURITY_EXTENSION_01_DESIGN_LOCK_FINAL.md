# WITHDRAWAL-SECURITY-EXTENSION-01 — Design Lock FINAL

Base: HEAD = origin/main = `4d5c88ab3efa7d061ccd979bafbd04cd58cb5121`. Cierra los 2 puntos abiertos de `..._DESIGN_LOCK_V1.md`. Solo diseño — no implementación, no migration, no git.

---

## 1. Tabla final de formatos BTC (mainnet, payout NowPayments)

| Formato | Prefijo | Veredicto |
|---|---|---|
| P2PKH legacy | `1...` | **NOT VERIFIED** |
| P2SH | `3...` | **NOT VERIFIED** |
| Bech32 SegWit v0 | `bc1q...` | **NOT VERIFIED** |
| Bech32m Taproot | `bc1p...` | **NOT VERIFIED** |

**Evidencia revisada (código real + fuentes accesibles):**
- `simulator/nowpayments.py` y `simulator/payout_providers.py` — cero validación, regex o comentario sobre formato de dirección BTC en la integración real con NowPayments. Solo implementan `POST /v1/payout`; nunca `POST /v1/payout/validate-address` (endpoint que NowPayments sí expone públicamente para validar direcciones antes de pagar, pero que este codebase no usa hoy — hallazgo nuevo, no integrado).
- `WithdrawForm.clean_wallet_address()` (`forms.py:147-151`) — único chequeo hoy: longitud mínima 20 caracteres, sin distinción de formato.
- Suite de tests: ~25 archivos usan `bc1q...` en el 100% de sus fixtures de dirección BTC; ninguno usa `1...` ni `3...`. Evidencia **circunstancial y débil**: son tests unitarios con NowPayments completamente mockeado (nunca golpean la red real) — prueban la convención del autor de los fixtures, no una restricción real del proveedor.
- Documentación oficial: `api-docs.nowpayments.io` no resuelve DNS; el Postman documenter público está renderizado por JS (WebFetch solo recupera el título); varios artículos del Help Center (Zendesk) devuelven 403; ningún blog post público de NowPayments indexado especifica qué formatos de dirección BTC acepta su payout.

Sin evidencia suficiente en ninguna fuente accesible desde este entorno → los 4 formatos quedan **NOT VERIFIED**, por regla explícita ("si no existe evidencia suficiente: marcar NOT VERIFIED").

**Recomendación operativa (no una decisión técnica, para tu aprobación):** habilitar al lanzamiento solo `Bech32 SegWit v0 (bc1q...)` — el único formato con algún precedente (aunque débil) en este codebase — y dejar los otros 3 apagados en el allowlist de `WALLET_WITHDRAWAL_ENABLED_ASSETS` hasta confirmar con NowPayments (soporte o su propio endpoint `/v1/payout/validate-address`) cuáles aceptan realmente. El validador local (`address_validators.py`, sección L/M del Design Lock V1) puede implementar los 4 igual — la restricción de cuáles están *habilitados* es un dato de configuración, no del validador.

---

## 2. Regla final de Withdraw All

- Retiro parcial `< $1,000` → **REJECT**, sin excepción.
- Retiro parcial `>= $1,000` → permitido (aprobación según monto).
- **WITHDRAW ALL** → permitido siempre por el monto exacto de `Wallet.available_balance`, sea mayor o menor a $1,000. Ya no está condicionado a `available_balance < 1000`.
- WITHDRAW ALL `> $1,000` → doble aprobación (mismo umbral que cualquier retiro).
- WITHDRAW ALL `<= $1,000` → una sola aprobación.
- KYC, TOTP, email OTP, wallet verificada, cooldown y approvals aplican exactamente igual para withdraw_all — sin ninguna excepción.

**Efecto sobre el mecanismo ya diseñado (Design Lock V1):** ninguno estructural. La sección E ya calcula `required_approvals` a partir del `amount_usd` *final* escrito en el `WithdrawalRequest`, no del flag `withdraw_all` — y la sección P ya especifica que ese monto final se lee fresco de `available_balance` bajo lock en el momento del débito (`views.py:2370`), no del snapshot congelado en el challenge. Es decir: el mecanismo de aprobación ya era agnóstico a si el monto vino de un input manual o de "retirar todo" — solo se amplía la condición de UI que antes limitaba withdraw_all a "solo si balance < 1000" (era la sección A/P de V1 y la pregunta abierta X.2, ahora cerrada). No se agrega ningún campo, archivo ni migración nueva por este punto.

---

## 3. Resto del Design Lock V1

Queda **intacto**. Secciones B (reutilización sin cambios), C (`WithdrawalEmailOTPChallenge`), D (`VerifiedWithdrawalWallet`), E (campos en `WithdrawalRequest`), F (3 migraciones aditivas), G-K (puntos exactos de creación/debit/approval/gate), L-M (validadores de dirección — el mecanismo no cambia, solo qué formatos están *habilitados*, ver punto 1), N (allowlist withdrawal-specific), O (cooldown 24h), Q-S (refunds/concurrencia/compat), T (archivos), U (tests), V (riesgos), W (orden de implementación) — sin cambios. `payout_orchestrator.py`, `payout_state_machine.py`, `payout_providers.py`, `wallet_ledger.py`, `funded_payouts.py`, `currencies.py`, Treasury Engine — siguen sin tocarse.

---

## 4. READY / NOT READY

**READY para implementación.**

El único punto que quedaba técnicamente abierto (formatos BTC) se resuelve con NOT VERIFIED por regla explícita del propio usuario — eso no es un bloqueante de diseño, es una decisión de **configuración de lanzamiento** (qué subset de `WALLET_WITHDRAWAL_ENABLED_ASSETS` se enciende primero), no del mecanismo. El mecanismo de validación (L/M) soporta los 4 formatos igual; la incertidumbre está en cuál(es) NowPayments acepta, y eso se resuelve operativamente (confirmar con el proveedor, o llamar a su `/v1/payout/validate-address` antes de habilitar un formato) sin rediseñar nada.

## 5. Lista exacta de archivos previstos (sin cambios respecto a V1)

**Se tocan:**
`trx_simulator/settings.py`, `simulator/models.py`, `simulator/migrations/0077_*.py` / `0078_*.py` / `0079_*.py`, `simulator/address_validators.py` (nuevo), `simulator/withdrawal_otp.py` (nuevo), `simulator/verified_wallets.py` (nuevo), `simulator/forms.py`, `simulator/views.py`, `simulator/admin.py`, `simulator/audit.py`, `simulator/withdrawal_emails.py`, `simulator/tasks.py`, templates de `/withdraw/` + alta/cambio de wallet.

**NO se tocan:** `payout_orchestrator.py`, `payout_state_machine.py`, `payout_providers.py`, `wallet_ledger.py`, `funded_payouts.py`, `currencies.py`, Treasury Engine.

---

**STOP.** No implementar. No git.
