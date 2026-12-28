"""REAL only. The owner proposes a global policy, existing Ops countersigns it."""
from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction, IntegrityError
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from simulator import staff_access
from simulator.models import OwnerRoot, OpsAdminProfile, TOTPDevice
from simulator.permission_levels import is_owner_root, is_ops_admin
from simulator.two_factor import staff_require_2fa, totp_session_verified
from .models import RealBookEvent as Event


def approved_mode():
    # A fresh installation has no rows. Never default to an internal book.
    row = Event.objects.filter(action="approve").order_by("-revision").first()
    if row is None:
        return "A"
    source = Event.objects.filter(pk=row.pk - 1, action="propose", mode=row.mode).first()
    if not source or source.actor_id == row.actor_id or row.mode not in dict(Event.MODES):
        return "PAUSE"
    return row.mode


def role(request):
    user = request.user
    if not (user.is_authenticated and user.is_active and user.is_staff
            and totp_session_verified(request) and staff_access.fresh_session(user, request.session)
            and TOTPDevice.objects.filter(user=user, confirmed=True).exists()):
        return None
    if is_owner_root(user):
        return "owner"
    if is_ops_admin(user):
        return "ops"
    return None


class Change(forms.Form):
    revision = forms.IntegerField(min_value=0, max_value=2**63-2)
    action = forms.ChoiceField(choices=Event.ACTIONS)
    mode = forms.ChoiceField(choices=Event.MODES)
    reason = forms.CharField(min_length=5, max_length=240)
    confirm = forms.ChoiceField(choices=(("yes", "Confirmar"),))


@transaction.atomic
def record(request, *, action, mode, reason, revision, confirm):
    # Serialize even the first proposal without creating a default record.
    owner = OwnerRoot.objects.select_for_update().first()
    if not owner:
        raise PermissionDenied
    signer = role(request)
    if signer == "ops":
        if not OpsAdminProfile.objects.select_for_update().filter(
                user_id=request.user.pk, singleton_enforcer=True).exists():
            raise PermissionDenied
    if not signer or (signer == "owner") != (action in ("propose", "withdraw")):
        raise PermissionDenied
    latest = Event.objects.order_by("-revision").first()
    if revision != (latest.pk if latest else 0):
        raise ValidationError("La política cambió. Recarga el panel antes de firmar.")
    pending = latest if latest and latest.action == "propose" else None
    if action == "propose":
        if pending or mode == approved_mode():
            raise ValidationError("Hay una propuesta pendiente o la política ya está vigente.")
    else:
        if not pending or mode != pending.mode:
            raise ValidationError("Revisa la propuesta original antes de firmar.")
        if action in ("approve", "reject") and request.user.pk == pending.actor_id:
            raise PermissionDenied
        if action == "approve":
            if (pending.actor_id != owner.user_id
                    or not get_user_model().objects.filter(pk=owner.user_id, is_active=True, is_staff=True).exists()
                    or not TOTPDevice.objects.filter(user_id=owner.user_id, confirmed=True).exists()
                    or pending.staff_revision != staff_access.revision(owner.user_id)):
                raise ValidationError("La primera firma perdió vigencia. Retira o rechaza la propuesta.")
    Event.objects.create(revision=revision + 1, actor_id=request.user.pk,
                         action=action, mode=mode, reason=reason,
                         staff_revision=staff_access.revision(request.user.pk))


@never_cache
@staff_require_2fa
@require_http_methods(["GET", "POST"])
def panel(request, admin_site):
    signer = role(request)
    if not signer:
        raise PermissionDenied
    error = None
    if request.method == "POST":
        form = Change(request.POST)
        fields = set(request.POST) - {"csrfmiddlewaretoken"}
        if (fields != set(form.fields) or request.FILES or request.GET
                or any(len(request.POST.getlist(k)) != 1 for k in fields) or not form.is_valid()):
            error = "Revisa la política, el motivo y la confirmación. Solo se permite Libro A o pausa."
        else:
            try:
                record(request, **form.cleaned_data)
            except ValidationError as exc:
                error = exc.messages[0]
            except IntegrityError:
                error = "No se guardó la firma. Vuelve a comprobar la revisión vigente."
            else:
                messages.success(request, "Firma registrada. La ejecución real permanece desconectada.")
                return redirect("admin:pamm_real_books")
    history = list(Event.objects.order_by("-revision")[:20])
    latest = history[0] if history else None
    current = approved_mode()
    context = dict(admin_site.each_context(request), title="Ejecución PAMM REAL",
                   owner=signer == "owner", history=history, error=error,
                   revision=latest.pk if latest else 0, current=current,
                   pending=latest if latest and latest.action == "propose" else None)
    return render(request, "pamm_config/real_books.html", context, status=400 if error else 200)
