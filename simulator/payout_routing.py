"""Explicit routing for NEW withdrawals. Historical attempts retain their provider."""
import os
from django.conf import settings
from .payout_providers import ProviderError


def new_withdrawal_adapter(withdrawal):
    # Missing or unknown config must never send money to the legacy provider.
    provider = str(getattr(settings, 'NEW_WITHDRAWAL_PROVIDER', None)
                   or os.getenv('NEW_WITHDRAWAL_PROVIDER', 'disabled')).strip().lower()
    if provider != 'luma_manual':
        raise ProviderError('Envío de retiros nuevos detenido; requiere configurar Luma manual.')
    from .luma_pilot import allowed
    if not allowed(withdrawal.user):
        raise ProviderError('Esta cuenta no está habilitada para el ensayo de retiros Luma.')
    # A saved pause must not strand a previously debited withdrawal.
    # Admission and the final pre-debit check are in the OTP flow.
    if not getattr(withdrawal, "pk", None):
        from .psp import guard, PaymentBlocked
        try:
            guard("withdraw", "luma", getattr(withdrawal, "amount_usd", None))
        except PaymentBlocked as exc:
            raise ProviderError(str(exc)) from exc
    # Registration is explicit. No fallback to NOWPayments on missing adapter.
    from .payout_providers import get_adapter_for_provider
    try:
        return get_adapter_for_provider('luma_manual')
    except ValueError as exc:
        raise ProviderError('Conexión de retiro manual Luma pendiente de completar.') from exc
