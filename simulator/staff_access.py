"""Staff policy. No account mutations, staff grants or provider calls on installation."""
import os
import re
from contextvars import ContextVar
from functools import wraps
from urllib.parse import unquote, urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, logout
from django.contrib.auth.models import Group, Permission
from django.contrib.auth.signals import user_logged_in
from django.core.exceptions import PermissionDenied
from django.db import connections
from django.db.models import Q
from django.db.models.signals import m2m_changed, post_delete, pre_delete, pre_save, post_save
from django.dispatch import receiver
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

from .models import StaffAccessEvent, TOTPDevice
from .permission_levels import is_ops_admin
from .treasury_permissions import TREASURY_PERMISSION_CODENAMES
from .two_factor import totp_session_verified

User = get_user_model()
FIRST = "can_first_approve_withdrawal"
FINAL = "can_final_approve_withdrawal"
OPS = "can_view_ops"
SIGNATURES = (FIRST, FINAL)
SESSION_KEY = "_staff_revision"
STAFF_API = frozenset(("health_detail", "metrics", "broker_monitoring",
                       "broker_snapshots", "np_supported_currencies"))
acting_user = ContextVar("staff_actor", default=None)


def enforced():
    # Obligatory on every deployed instance. Development can exercise both policies.
    return (settings.APP_ENV != "development" or
            getattr(settings, "STAFF_ACCESS_ENFORCED",
                    os.environ.get("STAFF_ACCESS_ENFORCED", "0") == "1"))


def sensitive_permissions():
    return Permission.objects.filter(
        Q(content_type__app_label="simulator", content_type__model="treasuryoperationrequest",
          codename__in=TREASURY_PERMISSION_CODENAMES) |
        Q(content_type__app_label="simulator", content_type__model="staffaccessevent",
          codename__in=SIGNATURES)
    )


def financial_roles(uid):
    """Explicit direct and inherited roles. Superuser status is reported separately."""
    return set(sensitive_permissions().filter(
        Q(user__pk=uid) | Q(group__user__pk=uid)
    ).values_list("codename", flat=True))


def revision(uid):
    return StaffAccessEvent.objects.filter(subject_id=uid).order_by("-pk").values_list(
        "pk", flat=True).first() or 0


def changed(ids, source, *, actor_id=None, using="default"):
    if not enforced():
        return
    StaffAccessEvent.objects.using(using).bulk_create([
        StaffAccessEvent(subject_id=uid, actor_id=actor_id or acting_user.get(), source=source)
        for uid in sorted({i for i in ids if i})
    ])


@receiver(user_logged_in, dispatch_uid="mb.staff.login")
def bind_revision(sender, request, user, **kwargs):
    if enforced() and request is not None and (user.is_staff or user.has_perm("simulator.is_customer_support") or is_ops_admin(user)):
        sequence = revision(user.pk)
        if sequence or user.is_staff:
            request.session[SESSION_KEY] = sequence


def fresh_session(user, session):
    return session.get(SESSION_KEY, 0) == revision(user.pk)


def require_staff_session(request, get_response):
    if not enforced():
        return get_response(request)
    user = request.user
    if user.is_authenticated and (user.is_staff or SESSION_KEY in request.session):
        if not fresh_session(user, request.session):
            logout(request)
            if request.method != "GET" or request.path_info.startswith("/api/"):
                return JsonResponse({"error": "session_expired"}, status=401)
            return redirect("simulator:login")
    token = acting_user.set(user.pk if user.is_authenticated else None)
    try:
        return get_response(request)
    finally:
        acting_user.reset(token)


def return_path(request):
    """Only keep non-sensitive, bounded Treasury filters on a staff GET."""
    name = request.resolver_match.url_name
    path = request.path
    if "admin" not in request.resolver_match.namespaces or not request.META.get("QUERY_STRING"):
        return path
    if name == "simulator_treasuryoperationrequest_changelist":
        from .models import TreasuryOperationRequest as Operation
        def allowed_status(value):
            return value in dict(Operation.STATUS_CHOICES)

        checks = {
            "status": allowed_status,
            "status__exact": allowed_status,
            "o": re.compile(r"-?[0-9]{1,2}(?:\.-?[0-9]{1,2}){0,7}").fullmatch,
            "p": re.compile(r"[0-9]{1,6}").fullmatch,
        }
    elif name == "treasury_request_execute":
        checks = {"ref": re.compile(r"[A-Za-z0-9_-]{1,64}").fullmatch}
    else:
        return path
    kept = [(k, vs[0]) for k, vs in request.GET.lists()
            if k in checks and len(vs) == 1 and checks[k](vs[0])]
    return path + ("?" + urlencode(kept) if kept else "")


def consume_return_path(request):
    """Consume at most once. Only a local absolute path may follow 2FA."""
    value = request.session.pop("2fa_next", None)
    if isinstance(value, str) and len(value) <= 2048 and value.startswith("/"):
        decoded = unquote(value)
        if ("\\" not in decoded and not decoded.startswith("//")
                and not any(ord(c) < 32 for c in decoded)
                and url_has_allowed_host_and_scheme(value, allowed_hosts=set())):
            return value
    return reverse("simulator:home")


@receiver(post_delete, sender=TOTPDevice, dispatch_uid="mb.staff.totp.removed")
def revoke_staff_device(sender, instance, using, **kwargs):
    # Same transaction as self-service removal or emergency recovery.
    if (enforced() and instance.confirmed and
            User.objects.using(using).filter(pk=instance.user_id, is_staff=True).exists()):
        changed([instance.user_id], "staff.totp.removed", using=using)


def check_view(request):
    if not enforced() or not request.user.is_authenticated:
        return
    match, user = request.resolver_match, request.user
    name = match.url_name
    admin = "admin" in match.namespaces and name not in ("login", "logout")
    staff = request.path_info.startswith("/staff/")
    is_api = name in STAFF_API
    ops = is_api or request.path_info.startswith("/staff/ops/")
    media = user.is_staff and request.path_info.startswith("/secure-media/")
    if not (admin or staff or is_api or media):
        return
    if not user.is_active:
        raise PermissionDenied
    if not user.is_staff:
        if staff and not ops:
            # Support and owner-only views have independent role checks.
            if not (is_ops_admin(user) or user.has_perm("simulator.is_customer_support")):
                raise PermissionDenied
            if not fresh_session(user, request.session):
                logout(request)
                return redirect("simulator:login")
        else:
            # Leave the existing Admin login challenge and API status codes in place.
            return
    if ops and not (is_ops_admin(user) or user.has_perm("simulator." + OPS)):
        if is_api:
            return JsonResponse({"error": "forbidden"}, status=403)
        raise PermissionDenied("Se requiere acceso a Operaciones.")
    device = TOTPDevice.objects.filter(user=user, confirmed=True).exists()
    if not device or not totp_session_verified(request):
        if is_api:
            return JsonResponse({"error": "2fa_required"}, status=403)
        if media or request.method != "GET" or (admin and name.startswith("simulator_residence")):
            raise PermissionDenied("Verifique el segundo factor para continuar.")
        if request.method == "GET":
            request.session["2fa_next"] = return_path(request)
        return redirect("simulator:totp_verify" if device else "simulator:totp_setup")
    # A previously combined assignment must be resolved before finance actions.
    if admin and request.method not in ("GET", "HEAD", "OPTIONS") and not user.is_superuser:
        if len(financial_roles(user.pk)) > 1:
            raise PermissionDenied("El propietario debe revisar la combinación de permisos.")


def can_sign(request, code):
    user = request.user
    if not enforced():
        return user.is_superuser
    if not (user.is_active and user.is_staff and code in SIGNATURES and
            hasattr(getattr(request, "session", None), "get") and
            totp_session_verified(request) and fresh_session(user, request.session) and
            TOTPDevice.objects.filter(user=user, confirmed=True).exists()):
        return False
    return user.is_superuser or financial_roles(user.pk) == {code}


def signature(code):
    def decorate(fn):
        @wraps(fn)
        def wrapped(modeladmin, request, queryset):
            if not can_sign(request, code):
                modeladmin.message_user(request, "Se requiere la firma autorizada y el segundo factor.", messages.ERROR)
                return
            own = queryset.filter(user_id=request.user.pk)
            if own.exists():
                modeladmin.message_user(request, "Se excluyeron los retiros propios.", messages.WARNING)
                queryset = queryset.exclude(user_id=request.user.pk)
            return fn(modeladmin, request, queryset)
        return wrapped
    return decorate


def _lock(using):
    db = connections[using]
    if db.vendor == "postgresql":
        # Serialize only administrative role edits, within Django's m2m transaction.
        with db.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(22001, 122)")


def _affected(sender, instance, reverse, pk_set, using):
    if sender == Group.permissions.through:
        groups = (instance.group_set.using(using).all() if reverse and pk_set is None
                  else Group.objects.using(using).filter(pk__in=pk_set if reverse else [instance.pk]))
        return list(User.objects.using(using).filter(groups__in=groups).values_list("pk", flat=True).distinct())
    if reverse:
        return list(pk_set) if pk_set is not None else list(instance.user_set.using(using).values_list("pk", flat=True))
    return [instance.pk]


def _roles_added(sender, instance, reverse, pk_set, using):
    if sender == User.groups.through:
        groups = [instance.pk] if reverse else pk_set
        query = Q(group__pk__in=groups)
    else:
        query = Q(pk__in=[instance.pk] if reverse else pk_set)
    return set(sensitive_permissions().using(using).filter(query).values_list("codename",flat=True))


@receiver(m2m_changed, sender=User.groups.through, dispatch_uid="mb.staff.groups")
@receiver(m2m_changed, sender=User.user_permissions.through, dispatch_uid="mb.staff.direct")
@receiver(m2m_changed, sender=Group.permissions.through, dispatch_uid="mb.staff.inherited")
def roles_changed(sender, instance, action, reverse, pk_set, using, **kwargs):
    if not enforced() or action not in ("pre_add", "pre_clear", "pre_remove") or pk_set == set():
        return
    _lock(using)
    ids = _affected(sender, instance, reverse, pk_set, using)
    if action == "pre_add":
        added = _roles_added(sender, instance, reverse, pk_set, using)
        if added and sender == Group.permissions.through:
            group_ids = pk_set if reverse else [instance.pk]
            for group_id in group_ids:
                existing = set(sensitive_permissions().using(using).filter(
                    group__pk=group_id).values_list("codename",flat=True))
                if len(existing | added) > 1:
                    raise PermissionDenied("Un grupo solo puede tener una función financiera.")
        if added and any(len(financial_roles(uid) | added) > 1 for uid in ids):
            raise PermissionDenied("La persona ya tiene otra función financiera directa o heredada.")
    # The revision and relation commit or roll back together.
    changed(ids, sender._meta.model_name + "." + action[4:], using=using)


@receiver(pre_delete, sender=Group, dispatch_uid="mb.staff.group.deleted")
def group_deleted(sender, instance, using, **kwargs):
    if enforced():
        _lock(using)
        changed(instance.user_set.using(using).values_list("pk",flat=True), "group.deleted", using=using)


@receiver(pre_save, sender=User, dispatch_uid="mb.staff.status.before")
def remember_status(sender, instance, raw, update_fields, using, **kwargs):
    instance._mb_staff_changed = False
    fields = {"is_superuser", "is_staff", "is_active"}
    if not enforced() or raw or not instance.pk or (update_fields and fields.isdisjoint(update_fields)):
        return
    old = sender.objects.using(using).filter(pk=instance.pk).values(*fields).first()
    if old and any(old[k] != getattr(instance,k) for k in fields if not update_fields or k in update_fields):
        instance._mb_staff_changed = (old["is_staff"] or instance.is_staff or old["is_superuser"]
                                      or instance.is_superuser or bool(revision(instance.pk)))


@receiver(post_save, sender=User, dispatch_uid="mb.staff.status.after")
def status_changed(sender, instance, using, **kwargs):
    if getattr(instance, "_mb_staff_changed", False):
        changed([instance.pk], "staff.status", using=using)
