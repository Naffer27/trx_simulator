"""
simulator/withdrawal_emails.py

Central helper for user-facing withdrawal status notifications.
One function, one place — keeps subject/body format consistent across
the request view, admin approve/reject actions, and the NP callback.

Caller is always responsible for wrapping with try/except so a queuing
failure never aborts the parent transaction.
"""
import logging
from django.utils import timezone

logger = logging.getLogger("simulator.withdrawal_emails")

_BRAND = "Money Broker"

EVENT_REQUESTED = "requested"
EVENT_APPROVED  = "approved"
EVENT_REJECTED  = "rejected"
EVENT_COMPLETED = "completed"
EVENT_FAILED    = "failed"


def _mask(addr: str) -> str:
    if not addr or len(addr) <= 10:
        return addr
    return f"{addr[:6]}...{addr[-4:]}"


def send_withdrawal_status_email(wr, event: str, *, confirmed_amount=None, tx_hash="") -> None:
    """
    Queue a withdrawal status notification to the withdrawal owner's email.

    wr    — WithdrawalRequest instance (must have .user, .amount_usd,
             .crypto_currency, .wallet_address, .id, .admin_note loaded)
    event — one of EVENT_* constants
    confirmed_amount, tx_hash — WITHDRAWAL-E2E-02G FASE B, EVENT_COMPLETED
             only. Both optional; when present they come from real
             terminal provider evidence (never the pre-send estimate,
             never a create/verify HTTP response) — see
             payout_orchestrator._apply_result_without_refund(). Ignored
             for every other event.

    Returns silently if Celery is down (caller wraps with try/except).
    """
    from .tasks import send_email_async

    username = wr.user.username
    wr_id    = wr.id
    amount   = wr.amount_usd
    currency = wr.crypto_currency.upper()
    addr     = _mask(wr.wallet_address)
    now_str  = timezone.now().strftime("%Y-%m-%d %H:%M UTC")
    note     = getattr(wr, "admin_note", "") or ""

    if event == EVENT_REQUESTED:
        subject = f"Solicitud de retiro #{wr_id} recibida — {_BRAND}"
        body = (
            f"Hola {username},\n\n"
            f"Tu solicitud de retiro #{wr_id} fue recibida y está siendo revisada.\n\n"
            f"  Monto:        ${amount} USD\n"
            f"  Criptomoneda: {currency}\n"
            f"  Dirección:    {addr}\n"
            f"  Estado:       Pendiente\n"
            f"  Fecha:        {now_str}\n\n"
            f"Puedes consultar el estado en tu historial de retiros.\n\n"
            f"— {_BRAND}"
        )

    elif event == EVENT_APPROVED:
        subject = f"Retiro #{wr_id} autorizado — pago pendiente — {_BRAND}"
        body = (
            f"Hola {username},\n\n"
            f"Tu retiro #{wr_id} fue autorizado. El pago sigue pendiente de confirmación.\n\n"
            f"  Monto:     ${amount} USD\n"
            f"  Moneda:    {currency}\n"
            f"  Dirección: {addr}\n"
            f"  Estado:    Aprobado para trámite en tesorería\n"
            f"  Fecha:     {now_str}\n\n"
            f"Evita repetir la solicitud. Te avisaremos cuando se confirme el resultado.\n\n"
            f"— {_BRAND}"
        )

    elif event == EVENT_REJECTED:
        note_line = f"  Motivo:    {note}\n" if note else ""
        subject = f"Retiro #{wr_id} rechazado — fondos devueltos — {_BRAND}"
        body = (
            f"Hola {username},\n\n"
            f"Tu solicitud de retiro #{wr_id} fue rechazada por el equipo.\n"
            f"${amount} USD fueron devueltos a tu wallet.\n\n"
            f"  Monto:     ${amount} USD\n"
            f"  Moneda:    {currency}\n"
            f"  Estado:    Rechazado\n"
            f"  Fecha:     {now_str}\n"
            f"{note_line}"
            f"\nContacta a soporte para más información.\n\n"
            f"— {_BRAND}"
        )

    elif event == EVENT_COMPLETED:
        subject = f"Retiro #{wr_id} completado — {_BRAND}"
        # WITHDRAWAL-E2E-02G FASE B — confirmed_amount/tx_hash are the
        # provider's own terminal-evidence figures, never the pre-send
        # estimate. Lines are added only when present — an older/legacy
        # completion with neither still gets the original message.
        confirmed_line = f"  Cantidad enviada: {confirmed_amount} {currency}\n" if confirmed_amount is not None else ""
        hash_line       = f"  TX hash:          {tx_hash}\n" if tx_hash else ""
        body = (
            f"Hola {username},\n\n"
            f"Tu retiro #{wr_id} fue enviado exitosamente.\n\n"
            f"  Monto solicitado: ${amount} USD\n"
            f"  Moneda:           {currency}\n"
            f"  Dirección:        {addr}\n"
            f"{confirmed_line}"
            f"{hash_line}"
            f"  Estado:           Completado\n"
            f"  Fecha:            {now_str}\n\n"
            f"— {_BRAND}"
        )

    elif event == EVENT_FAILED:
        subject = f"Retiro #{wr_id} fallido — fondos devueltos — {_BRAND}"
        body = (
            f"Hola {username},\n\n"
            f"El pago de tu retiro #{wr_id} no pudo completarse.\n"
            f"${amount} USD fueron devueltos a tu wallet automáticamente.\n\n"
            f"  Monto:     ${amount} USD\n"
            f"  Moneda:    {currency}\n"
            f"  Estado:    Fallido\n"
            f"  Fecha:     {now_str}\n\n"
            f"Contacta a soporte si tienes dudas.\n\n"
            f"— {_BRAND}"
        )

    else:
        logger.warning(
            "[withdrawal_email] unknown event=%r wr=%d — skipped", event, wr_id
        )
        return

    send_email_async.delay(
        subject=subject,
        message=body,
        recipient_list=[wr.user.email],
    )
    logger.info(
        "[withdrawal_email] queued event=%s wr=%d", event, wr_id
    )


def send_withdrawal_otp_email(challenge, code: str) -> None:
    """
    Queue the one-time code email for a WithdrawalEmailOTPChallenge
    (WITHDRAWAL-SECURITY-EXTENSION-01). *code* is the plaintext code —
    never persisted anywhere (only challenge.code_hash is stored).

    Caller is always responsible for wrapping with try/except so a
    queuing failure never aborts the parent transaction (same contract
    as send_withdrawal_status_email above).
    """
    from .tasks import send_email_async
    from .models import WithdrawalEmailOTPChallenge

    username    = challenge.user.username
    expires_min = max(1, round((challenge.expires_at - timezone.now()).total_seconds() / 60))

    if challenge.purpose == WithdrawalEmailOTPChallenge.PURPOSE_ADDRESS_CHANGE:
        subject = f"Código de verificación — cambio de wallet — {_BRAND}"
        intro   = "Estás registrando una nueva dirección de retiro."
    else:
        subject = f"Código de verificación — retiro — {_BRAND}"
        intro   = "Estás confirmando una solicitud de retiro."

    body = (
        f"Hola {username},\n\n"
        f"{intro}\n\n"
        f"  Código: {code}\n\n"
        f"Este código vence en {expires_min} minutos y solo puede usarse una vez.\n"
        f"Si no fuiste tú, ignora este email y no compartas el código con nadie.\n\n"
        f"— {_BRAND}"
    )

    send_email_async.delay(
        subject=subject,
        message=body,
        recipient_list=[challenge.user.email],
    )
    logger.info(
        "[withdrawal_email] queued OTP email challenge=%d purpose=%s to=%s",
        challenge.id, challenge.purpose, challenge.user.email,
    )
