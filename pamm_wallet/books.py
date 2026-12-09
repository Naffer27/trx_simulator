"""Execution policy of one isolated trading strategy."""
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from simulator.permission_levels import is_owner_root
from . import certification, services
from .models import BookChange, TerminalFill
from .terminal_venue import ADAPTER, INTERNAL_ADAPTER


def active(pool):
    return pool.book_changes.filter(effective_at__lte=timezone.now()).order_by("-effective_at", "-pk").first()


def supported(pool):
    return certification.adapter_path(pool) == ADAPTER


def route(pool, key):
    path = certification.adapter_path(pool)
    origin = TerminalFill.objects.filter(ticket__pool=pool, exit_key=key, rejected=False,
                                         closes__isnull=True).select_related("ticket").first()
    if origin:
        ticket = origin.ticket
        if not supported(pool):
            raise ValueError("Restablece el conector original antes de cerrar la posición.")
        return ticket.book, ticket.book_change_id, ticket.adapter
    policy = active(pool)
    book = policy.book if policy else "A"
    if book == "B" and not supported(pool):
        raise ValueError("La mesa interna no está disponible para esta cuenta.")
    return book, policy.pk if policy else None, INTERNAL_ADAPTER if book == "B" else path


@transaction.atomic
def propose(pool_id, actor, key, previous, book, reason, not_before):
    pool = services.locked_pool(pool_id)
    if not services.ops(actor) or is_owner_root(actor):
        raise PermissionDenied
    if not supported(pool) or book not in ("A", "B") or not 0 < len(reason.strip()) <= 240:
        raise ValueError("Selecciona un libro habilitado y escribe el motivo del cambio.")
    existing = BookChange.objects.filter(request_key=key).first()
    if existing:
        if (existing.pool_id, existing.proposed_by_id, existing.book, existing.reason, existing.not_before) != (
                pool_id, actor.pk, book, reason.strip(), not_before):
            raise ValueError("La referencia pertenece a otra propuesta.")
        return existing
    latest = pool.book_changes.order_by("-pk").first()
    now = timezone.now()
    if previous != (latest.pk if latest else 0):
        raise ValueError("La ficha cambió. Actualiza antes de proponer.")
    last_live = pool.book_changes.filter(withdrawn_at__isnull=True).order_by("-pk").first()
    if last_live and (not last_live.effective_at or last_live.effective_at > now):
        raise ValueError("Hay un cambio pendiente de firma o de vigencia.")
    if book == (last_live.book if last_live else "A"):
        raise ValueError("Ese libro ya está vigente.")
    if not_before and not_before <= now:
        raise ValueError("Selecciona una hora futura en UTC o deja el campo vacío.")
    return BookChange.objects.create(pool=pool, proposed_by=actor, request_key=key, book=book,
                                     reason=reason.strip(), not_before=not_before)


@transaction.atomic
def approve(pool_id, actor, pk):
    pool = services.locked_pool(pool_id)
    if not services.ops(actor) or not is_owner_root(actor):
        raise PermissionDenied
    change = pool.book_changes.select_for_update().get(pk=pk)
    if change.proposed_by_id == actor.pk:
        raise PermissionDenied("La segunda firma debe ser de otra persona.")
    if change.withdrawn_at:
        raise ValueError("Esta propuesta ya fue retirada.")
    if change.approved_by_id:
        return change
    if not supported(pool):
        raise ValueError("El conector cambió antes de la segunda firma.")
    now = timezone.now()
    change.approved_by = actor
    change.approved_at = now
    change.effective_at = max(change.not_before or now, now)
    change.save(update_fields=["approved_by", "approved_at", "effective_at"])
    return change


@transaction.atomic
def withdraw(pool_id, actor, pk):
    pool = services.locked_pool(pool_id)
    change = pool.book_changes.select_for_update().get(pk=pk)
    if not services.ops(actor) or actor.pk != change.proposed_by_id:
        raise PermissionDenied
    if change.approved_at:
        raise ValueError("El cambio ya tiene segunda firma.")
    if not change.withdrawn_at:
        change.withdrawn_at = timezone.now()
        change.save(update_fields=["withdrawn_at"])
