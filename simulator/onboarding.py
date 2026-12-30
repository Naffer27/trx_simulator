"""Durable customer registration, opening receipts and independent mail handoff."""
import logging
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .email_verification import make_email_token
from .models import CustomerNotice, EmailVerification, OpeningReceipt, TradingAccount

log = logging.getLogger(__name__)


def customers_at(now):
    return get_user_model().objects.filter(
        is_staff=False, is_superuser=False, date_joined__lte=now
    )


def opening_key(request, product, amount):
    value = request.POST.get("opening_id")
    if value is not None:
        return str(UUID(value))
    # Old tabs before deployment have no form ID. Deduplicate identical requests
    # in that session. Reloading the catalogue always gives a fresh explicit ID.
    session = request.session.session_key
    if not session:
        raise ValueError("Missing session")
    return "legacy:" + salted_hmac(
        "mb.opening.v1", f"{session}|{product.pk}|{amount:.2f}", algorithm="sha256"
    ).hexdigest()


def reserve_opening(user, product, amount, key):
    # The row is inserted and completed in the account transaction. A concurrent
    # INSERT waits on the unique constraint. A rollback frees the key for retry.
    return OpeningReceipt.objects.get_or_create(
        user_id=user.pk, request_key=key,
        defaults={"product_id": product.pk, "amount": amount},
    )


def _audience(user):
    return salted_hmac("mb.customer.notice", user.email.strip().lower(), algorithm="sha256").hexdigest()


def remember(user, kind, account_id=None):
    return CustomerNotice.objects.create(
        kind=kind, user_id=user.pk, account_id=account_id, audience=_audience(user)
    ).pk


def _mail(row):
    user = get_user_model().objects.filter(pk=row.user_id, is_active=True).first()
    if not user or not user.email or _audience(user) != row.audience:
        return None
    if row.kind == "verify":
        if not EmailVerification.objects.filter(user=user, verified=False).exists():
            return None
        url = settings.SITE_URL.rstrip("/") + reverse(
            "simulator:verify_email", args=[make_email_token(user.pk)]
        )
        return dict(
            subject="Verifica tu email — Money Broker",
            message=(f"Hola {user.username},\n\nVerifica tu email visitando el siguiente enlace:\n{url}\n\n"
                     "El enlace expira en 48 horas.\n\nSi no creaste esta cuenta, ignora este mensaje."),
            recipient_list=[user.email],
        )
    if row.kind == "staff":
        destination = settings.ADMINS[0][1] if settings.ADMINS else None
        if not destination:
            raise ValueError("Missing registration destination")
        return dict(
            subject="📢 Nuevo usuario registrado",
            message=(f"Un nuevo usuario ha creado cuenta:\n\n- Usuario: {user.username}\n"
                     f"- Email: {user.email}\n"),
            recipient_list=[destination],
        )
    if row.kind != "account":
        return None
    account = TradingAccount.objects.select_related("account_product").filter(
        pk=row.account_id, user=user
    ).first()
    if not account or not account.account_product:
        return None
    amount = OpeningReceipt.objects.get(user_id=user.pk, account_id=account.pk).amount
    product = account.account_product
    if account.account_type == "DEMO":
        from .context_processors import _charts_base
        site = settings.SITE_URL.rstrip("/")
        accounts_url = site + reverse("simulator:accounts")
        chart_url = (_charts_base() or site) + reverse("simulator:dashboard_v2_account", args=[account.pk])
        return dict(
            subject="Tu cuenta Demo fue creada — Money Broker",
            message=(
                f"Hola {user.username},\n\nTu {account.product_name_snapshot} #{account.pk} está lista.\n\n"
                f"Saldo inicial virtual de USD {amount:.2f}\n"
                f"Apalancamiento 1:{account.leverage_snapshot}\n"
                f"Plataforma {product.platform_label}\n"
                f"Spread típico de {account.spread_pips_snapshot} pips\n"
                f"Comisión de apertura por lote de USD {account.commission_per_lot_snapshot}\n\n"
                "Esta cuenta utiliza fondos virtuales. Los límites pueden variar según el instrumento.\n\n"
                f"Mis cuentas en Money\n{accounts_url}\n\n"
                f"Abrir la DEMO en MB Charts\n{chart_url}\n\n"
                "Si es tu primera vez, configura Authy desde tu panel de Money para entrar a Charts.\n\n"
                "— Money Broker"
            ),
            recipient_list=[user.email],
        )
    mode = "Real"
    return dict(
        subject=f"Tu cuenta {mode} fue creada — Money Broker",
        message=(
            f"Hola {user.username},\n\nTu cuenta ha sido creada exitosamente.\n\n"
            f"  Producto       : {account.product_name_snapshot}\n"
            f"  Plataforma     : {product.platform_label}\n"
            f"  Account ID     : #{account.id}\n"
            f"  Tipo interno   : {account.account_type}\n"
            f"  Balance inicial: ${amount:.2f}\n"
            f"  Apalancamiento : 1:{account.leverage_snapshot}\n"
            f"  Spread típico  : {account.spread_pips_snapshot} pips\n"
            f"  Comisión/lote  : ${account.commission_per_lot_snapshot}/lote\n\n"
            f"  Acceder al dashboard: /dashboard/{account.id}/\n  Login: /login/\n\n— Money Broker"
        ),
        recipient_list=[user.email],
    )


def handoff(pk):
    """Called after the durable write. Celery handles delivery after acknowledgement."""
    try:
        with transaction.atomic():
            row = CustomerNotice.objects.select_for_update(skip_locked=True).filter(
                pk=pk, state="pending", due_at__lte=timezone.now()
            ).first()
            if not row:
                return "skipped"
            row.attempts += 1
            try:
                from .tasks import send_email_async
                payload = _mail(row)
                if payload:
                    send_email_async.delay(**payload)
                    row.state = "queued"
                else:
                    row.state = "cancelled"
            except Exception as exc:
                if row.attempts >= 9:
                    row.state = "failed"
                row.due_at = timezone.now() + timedelta(minutes=min(60, 2 ** row.attempts))
                log.warning("customer_notice id=%s state=%s error=%s", pk, row.state, type(exc).__name__)
            row.save(update_fields=["attempts", "state", "due_at"])
            return row.state
    except Exception as exc:
        log.error("customer_notice id=%s deferred error=%s", pk, type(exc).__name__)
        return "deferred"


def customer_card(site, request, user):
    """Use each registered admin's permission AND row scope. Never include documents."""
    from .models import KYCProfile, ReferralAttribution
    from .reporting_scope import scope_accounts

    def visible(model):
        if not site.is_registered(model):
            return None
        manager = site.get_model_admin(model)
        if manager.has_view_or_change_permission(request):
            return manager.get_queryset(request)
        return None

    fields = []
    checks = visible(EmailVerification)
    if checks is not None:
        checked = checks.filter(user=user).values_list("verified", flat=True).first()
        fields.append(("Correo", {True: "Verificado", False: "Pendiente", None: "Sin registro"}[checked]))
    identities = visible(KYCProfile)
    if identities is not None:
        kyc = identities.filter(user=user).only("status").first()
        fields.append(("Identidad", kyc.get_status_display() if kyc else "Sin iniciar"))
    accounts = visible(TradingAccount)
    if accounts is not None:
        owned = accounts.filter(user=user)
        for scope, label in (("demo", "DEMO"), ("real", "Reales"), ("prop", "Fondeo")):
            fields.append((label, scope_accounts(owned, scope).count()))
    referrals = visible(ReferralAttribution)
    if referrals is not None:
        linked = referrals.filter(referred_user=user).exists()
        fields.append(("Afiliación IB", "Vinculada" if linked else "Sin vínculo"))
    return fields
