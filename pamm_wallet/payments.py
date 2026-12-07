"""External cash legs for the local portal. The counterparty is simulated in SQLite."""
from decimal import Decimal
from uuid import UUID

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from simulator.models import Deposit, PayoutAttempt, WalletTransaction, WithdrawalRequest
from simulator.payout_orchestrator import get_or_create_webhook_event, process_webhook_event
from simulator.payout_providers import ProviderPayoutEvent
from simulator.payout_state_machine import create_and_submit_payout_attempt
from simulator.wallet_ledger import credit_wallet, debit_wallet, get_or_create_wallet
from simulator.withdrawal_economics import calculate_withdrawal_fee
from .models import TrialPayment
from .services import local_only, money, ops


@transaction.atomic
def submit(actor, kind, value, key):
    local_only()
    if not actor.is_authenticated or not actor.is_active:
        raise PermissionDenied
    if kind not in ("deposit", "withdraw"):
        raise ValueError("Selecciona un movimiento válido.")
    amount = money(value)
    if amount >= 10**10:
        raise ValueError("El importe excede el límite del registro en USD.")
    key = UUID(str(key))
    previous = TrialPayment.objects.select_related("deposit", "withdrawal").filter(pk=key).first()
    if previous:
        record = previous.deposit if kind == "deposit" else previous.withdrawal
        if not record or record.user_id != actor.pk or record.amount_usd != amount:
            raise ValueError("Esta referencia ya se usó para otra solicitud.")
        return previous
    wallet, _ = get_or_create_wallet(actor)
    if wallet.currency != "USD":
        raise ValueError("La prueba requiere una billetera en USD.")
    if kind == "deposit":
        now = timezone.now()
        deposit = Deposit.objects.create(user=actor, amount_usd=amount, confirmed_amount_usd=amount,
                                        crypto_currency="usdttrc20", status=Deposit.STATUS_FINISHED,
                                        credited=True, credited_at=now, confirmed_at=now)
        credit_wallet(wallet.pk, amount, WalletTransaction.TX_DEPOSIT, deposit=deposit,
                      note=f"Depósito de prueba #{deposit.pk}", initiated_by=actor)
        return TrialPayment.objects.create(key=key, deposit=deposit)

    rate, fee, net = calculate_withdrawal_fee(amount)
    entry = debit_wallet(wallet.pk, amount, WalletTransaction.TX_WITHDRAW,
                         note=f"Retiro de prueba {key}", initiated_by=actor)
    withdrawal = WithdrawalRequest.objects.create(
        user=actor, amount_usd=amount, crypto_currency="usdttrc20", wallet_address="destino-ficticio-local",
        fee_rate=rate, fee_amount=fee, net_amount=net, debit_tx=entry, required_approvals=2,
    )
    return TrialPayment.objects.create(key=key, withdrawal=withdrawal)


@transaction.atomic
def sign_withdrawal(actor, withdrawal_id, step):
    local_only()
    if not ops(actor):
        raise PermissionDenied
    wr = WithdrawalRequest.objects.select_for_update().get(pk=withdrawal_id, trialpayment__isnull=False)
    if actor.pk == wr.user_id:
        raise PermissionDenied
    now = timezone.now()
    if step == "first":
        if wr.first_approved_by_id == actor.pk:
            return wr
        if wr.first_approved_by_id or wr.status != wr.STATUS_PENDING:
            raise ValueError("El retiro ya pasó por la primera firma.")
        wr.first_approved_by, wr.first_approved_at = actor, now
        wr.save(update_fields=("first_approved_by", "first_approved_at", "updated_at"))
    elif step == "second":
        if wr.first_approved_by_id == actor.pk:
            raise PermissionDenied
        if wr.status == wr.STATUS_COMPLETED and wr.second_approved_by_id == actor.pk:
            return wr
        if not wr.first_approved_by_id or wr.status != wr.STATUS_PENDING:
            raise ValueError("La segunda firma requiere un retiro pendiente con primera firma.")
        wr.second_approved_by, wr.second_approved_at = actor, now
        wr.reviewed_by, wr.reviewed_at = actor, now
        wr.save(update_fields=("second_approved_by", "second_approved_at", "reviewed_by", "reviewed_at",
                               "updated_at"))
        complete_trial_payout(wr, actor)
    else:
        raise ValueError("Selecciona una firma válida.")
    return wr

def complete_trial_payout(wr, actor):
    """Deliver fictitious provider receipts through the broker's payout state machine."""
    from trx_simulator.celery import app as celery_app
    local_only()
    if celery_app.conf.broker_url != "memory://":
        raise ValueError("La cola del entorno de pruebas debe ser local.")
    attempt = create_and_submit_payout_attempt(
        wr, provider="pamm_trial", requested_asset="USDT", requested_network="TRC20",
        destination_address=wr.wallet_address, requested_amount_usd=wr.net_amount, actor=actor,
    )
    reference = f"local-pamm-{attempt.pk}"
    attempt.provider_reference = reference
    attempt.save(update_fields=["provider_reference"])
    for status in (PayoutAttempt.STATUS_PROCESSING, PayoutAttempt.STATUS_COMPLETED):
        deliver_notice(attempt, {"id": reference, "status": status, "amount": str(wr.net_amount)})
    wr.refresh_from_db()
    if wr.status != wr.STATUS_COMPLETED:
        raise ValueError("El proveedor ficticio no confirmó el retiro.")

def deliver_notice(attempt, payload):
    """Deliver or redeliver a receipt to the private trial provider's regular pipeline."""
    local_only()
    if (attempt.provider != "pamm_trial" or not attempt.provider_reference
            or payload.get("id") != attempt.provider_reference):
        raise ValueError("El aviso no corresponde al intento de pago ficticio.")
    raw = payload["status"]
    normalized = {"processing": "processing", "rejected": "failed", "failed": "failed",
                  "completed": "completed"}.get(raw)
    amount = payload.get("amount")
    notice = ProviderPayoutEvent(
        provider=attempt.provider, provider_reference=attempt.provider_reference, provider_batch_id="",
        normalized_status=normalized, raw_status=raw,
        provider_amount=Decimal(str(amount)) if amount is not None else None,
        occurred_at=timezone.now(), raw_event_payload=payload,
    )
    receipt, _ = get_or_create_webhook_event(notice)
    process_webhook_event(receipt.pk)
    return receipt.pk
