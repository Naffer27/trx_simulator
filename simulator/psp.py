"""PSP controls. Provider choices in the laboratory cannot authorize a transfer."""
from decimal import Decimal, InvalidOperation
import os
from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .psp_models import PSPRoute, PSPIntent, CHANNELS

PAUSED = "Este canal de pago está en pausa. Intenta más tarde."
RELOAD = "Abre el formulario de nuevo para confirmar los datos del pago."


class PaymentBlocked(ValueError):
    pass


def rule(channel):
    if channel not in dict(CHANNELS):
        raise PaymentBlocked(PAUSED)
    return PSPRoute.objects.filter(channel=channel).order_by("-revision").first()


def source(channel):
    # Only the deployment may authorize a provider. Never derive a second
    # provider from the failure or deactivation of the first.
    if channel == "deposit":
        from .luma_payments import enabled
        if enabled():
            return "luma"
        if getattr(settings, "PSP_DEPOSIT_PROVIDER", os.getenv("PSP_DEPOSIT_PROVIDER")) == "nowpayments":
            return "nowpayments"
    elif channel == "challenge":
        # This is the separate existing crypto checkout, never the wallet.
        return "nowpayments"
    elif channel == "withdraw":
        provider = getattr(settings, "NEW_WITHDRAWAL_PROVIDER", None) or os.getenv("NEW_WITHDRAWAL_PROVIDER")
        if str(provider).strip().lower() == "luma_manual":
            return "luma"
    return ""


def check_amount(amount, cap):
    if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
        raise PaymentBlocked("Importe no válido.")
    if cap is not None and amount > cap:
        raise PaymentBlocked("El importe excede el máximo permitido para este canal.")


def guard(channel, provider, amount=None):
    """New requests only. Existing confirmations and reconciliation never use this gate."""
    current = rule(channel)
    if not provider or source(channel) != provider or (current and current.paused):
        raise PaymentBlocked(PAUSED)
    if amount is None:
        return
    check_amount(amount, current.ceiling if current else None)
    if channel == "deposit" and provider == "nowpayments":
        from .luma_controls import limit
        # An authorized secondary deposit route must respect the primary's
        # ceiling expressed in USD. No guessed rate or limit.
        try:
            rate = Decimal(str(getattr(settings, "LUMA_USD_PER_USDT", "0")))
            if not rate.is_finite() or not 0 < rate <= 100:
                raise PaymentBlocked(PAUSED)
            check_amount(amount, limit("deposit") * rate)
        except InvalidOperation as exc:
            raise PaymentBlocked(PAUSED) from exc


def form_token(user, product=None):
    payload = (user.pk, product.pk if product else None,
               str(product.price_usd) if product else None, str(uuid4()))
    return signing.dumps(payload, salt="psp.checkout.v1")


def claim(request, amount, currency, product=None):
    """Commit the dispatch claim BEFORE the network request. Unique key arbitrates races."""
    from .models import Deposit
    channel = "challenge" if product else "deposit"
    try:
        user_id, product_id, price, raw = signing.loads(
            request.POST.get("psp_form", ""), salt="psp.checkout.v1", max_age=3600)
        key = UUID(raw)
    except (signing.BadSignature, ValueError, TypeError, AttributeError):
        raise PaymentBlocked(RELOAD) from None
    if (user_id, product_id, price) != (request.user.pk, product.pk if product else None,
                                        str(amount) if product else None):
        raise PaymentBlocked(RELOAD)
    with transaction.atomic():
        # A concurrent insert can only win once. The losing savepoint
        # discards its provisional deposit before reading the winning claim.
        from django.db import IntegrityError
        try:
            with transaction.atomic():
                guard(channel, "nowpayments", amount)
                deposit = Deposit.objects.create(user=request.user, amount_usd=amount,
                    crypto_currency=currency, challenge_product=product, status=Deposit.STATUS_PENDING)
                PSPIntent.objects.create(pk=key, channel=channel, deposit_id=deposit.pk)
            return deposit, True
        except IntegrityError:
            previous = PSPIntent.objects.filter(pk=key, channel=channel).first()
            if not previous:
                raise
            existing = Deposit.objects.filter(pk=previous.deposit_id, user=request.user,
                amount_usd=amount, crypto_currency=currency, challenge_product=product).first()
            if not existing:
                raise PaymentBlocked(RELOAD)
            return existing, False


def dispatch(deposit, callback):
    """Never retry automatically. A callback may win the race with the HTTP response."""
    from . import nowpayments
    from .models import Deposit
    try:
        data = nowpayments.create_payment(deposit.amount_usd, deposit.crypto_currency, deposit.pk, callback)
        ref = str(data.get("payment_id") or "").strip()
        address = data.get("pay_address")
        due = Decimal(str(data.get("pay_amount")))
        if (not ref or len(ref) > 64 or not isinstance(address, str) or not address.strip()
                or len(address) > 128 or not due.is_finite() or due <= 0
                or data.get("payment_status", "waiting") != Deposit.STATUS_WAITING
                or str(data.get("order_id", deposit.pk)) != str(deposit.pk)
                or data.get("pay_currency", nowpayments.to_np_code(deposit.crypto_currency))
                   != nowpayments.to_np_code(deposit.crypto_currency)):
            raise ValueError("Unconfirmed response")
        expiry = data.get("expiration_estimate_date")
        with transaction.atomic():
            current = Deposit.objects.select_for_update().get(pk=deposit.pk)
            if current.credited or current.status != Deposit.STATUS_PENDING:
                return
            if current.nowpayments_payment_id and current.nowpayments_payment_id != ref:
                raise ValueError("Mismatched reference")
            Deposit.objects.filter(pk=deposit.pk).update(
                nowpayments_payment_id=ref, nowpayments_invoice_url=data.get("invoice_url") or "",
                pay_address=address, pay_amount=due, expires_at=parse_datetime(expiry) if expiry else None,
                status=Deposit.STATUS_WAITING)
            PSPIntent.objects.filter(deposit_id=deposit.pk, state="sending").update(
                state="linked", updated=timezone.now())
    except Exception:
        # A transport error (or malformed reply) is not proof of rejection.
        # The durable claim remains; a signed notification can still settle it.
        PSPIntent.objects.filter(deposit_id=deposit.pk, state="sending").update(
            state="review", updated=timezone.now())


def notified(pk):
    PSPIntent.objects.filter(deposit_id=pk).exclude(state="notified").update(
        state="notified", updated=timezone.now())


def exercise(channel, primary, reserve, cap, amount, paused, scenario):
    """Isolated synthetic checkout. No adapter, user, account or network I/O."""
    check_amount(amount, cap)
    events, claims, settled = [], {}, set()
    if paused:
        return ["Canal en pausa. Ninguna solicitud nueva."]
    if channel == "withdraw" and amount < 20:
        raise PaymentBlocked("El retiro simulado requiere un mínimo de 20 USD.")
    def open_order(key, route):
        if not route:
            events.append(f"{key} · Sin respaldo elegido. Solicitud detenida.")
        elif key in claims:
            events.append(f"{key} · Se conserva la referencia de {claims[key]}. No se reenvía.")
        else:
            claims[key] = route
            events.append(f"{key} · Solicitud ficticia de {amount:.2f} USD por {route}.")
    def confirm(key, route):
        if claims.get(key) != route or key in settled:
            events.append(f"{key} · Aviso de {route} descartado.")
        else:
            settled.add(key)
            events.append(f"{key} · Confirmada una sola vez por {route}.")
    open_order("A", primary)
    if scenario == "switch":
        events.append("Principal indisponible. Solo las solicitudes nuevas cambian de ruta.")
        open_order("B", reserve)
        if reserve:
            confirm("B", reserve)
            confirm("A", reserve)
        confirm("A", primary)
        events.append("Proveedor principal recuperado.")
        open_order("C", primary)
        confirm("C", primary)
    elif scenario == "timeout":
        events.append("A · Sin respuesta. En revisión, sin devolución automática.")
        open_order("A", reserve or primary)
        confirm("A", primary)
    elif scenario == "repeat":
        open_order("A", primary)
        confirm("A", primary)
        confirm("A", primary)
    else:
        raise PaymentBlocked("Selecciona un ensayo válido.")
    events.append(f"Solicitudes únicas {len(claims)} · Confirmaciones {len(settled)} · Pagos reales 0")
    return events
