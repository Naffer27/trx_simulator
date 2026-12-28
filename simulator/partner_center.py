"""Owner-controlled access to separate, read-only partner reports."""
from copy import deepcopy
from datetime import timezone as tz
from uuid import uuid4

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.paginator import Paginator
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_http_methods

from . import owner_finance, partner_pamm, staff_access
from .models import BrokerAuditEvent, OwnerRoot, PartnerPolicyVersion as Version, TOTPDevice
from .partner_reports import GROUPS, LABELS, cards
from .two_factor import staff_require_2fa, totp_session_verified

SALT = "simulator.partners.review.v1"
TEMPLATE = "simulator/partner_access.html"


def _owner(request):
    if not owner_finance.permitted(request) or not staff_access.fresh_session(request.user, request.session):
        raise PermissionDenied


def _current():
    version = Version.objects.order_by("-pk").first()
    if version is None:
        return 0, {"members": {}, "roles": {}}
    return version.pk, version.config


def _identity(user):
    return [user.date_joined.isoformat(), user.get_username(), user.totp_device.pk,
            staff_access.revision(user.pk)]


def _eligible(owner_id):
    return get_user_model().objects.filter(
        is_active=True, is_staff=True, totp_device__confirmed=True
    ).exclude(pk=owner_id).select_related("totp_device").order_by("username")


def _effective(config, key):
    row = config["members"].get(key)
    if not row:
        return set()
    rights = set(row["allow"])
    for role in row["roles"]:
        rights.update(config["roles"][role]["codes"])
    return (rights - set(row["deny"])) & LABELS.keys()


def _labels(rights):
    return [name for key, name in LABELS.items() if key in rights]


def _require(condition, message="Revisa los datos y vuelve a intentarlo."):
    if not condition:
        raise ValidationError(message)


def _text(data, key, limit):
    value = " ".join(data.get(key, "").split())
    _require(1 <= len(value) <= limit and value.isprintable(), "Revisa el nombre y el motivo del cambio.")
    return value


def _parse(post, config, rev, owner):
    _require(post.get("revision") == str(rev), "Esta versión cambió. Actualiza la página.")
    action, target = post.get("action"), post.get("target", "")
    roles = config["roles"]
    change = {"action": action, "target": target, "reason": _text(post, "reason", 220),
              "revision": rev, "actor": owner}
    accepted = {"csrfmiddlewaretoken", "revision", "action", "target", "reason"}
    if action == "role":
        _require(not target or target in roles)
        accepted.update({"name", "codes"})
        name = _text(post, "name", 60)
        _require(not any(k != target and r["name"].casefold() == name.casefold()
                         for k, r in roles.items()), "Ya hay un rol con ese nombre.")
        codes = set(post.getlist("codes"))
        _require(codes <= LABELS.keys())
        change.update(name=name, codes=sorted(codes), new_key=target or uuid4().hex)
    elif action == "delete":
        _require(target in roles)
        _require(not any(target in x["roles"] for x in config["members"].values()),
                 "Retira el rol de sus integrantes antes de eliminarlo.")
    elif action == "member":
        accepted.add("roles")
        _require(target.isascii() and target.isdigit() and len(target) <= 18)
        user = _eligible(owner).filter(pk=int(target)).first()
        _require(user and str(user.pk) == target, "Elige una cuenta de personal activa con doble factor.")
        ids = set(post.getlist("roles"))
        _require(ids <= roles.keys())
        row = {"identity": _identity(user), "roles": sorted(ids), "allow": [], "deny": []}
        for key in LABELS:
            accepted.add(key)
            mode = post.get(key)
            _require(mode in ("inherit", "allow", "deny"))
            if mode != "inherit":
                row[mode].append(key)
        change["member"] = row
    else:
        _require(action == "revoke" and target in config["members"])
    _require(set(post) <= accepted and all(len(post.getlist(k)) == 1
                                          for k in post if k not in ("roles", "codes")))
    return change


def _apply(config, change):
    new = deepcopy(config)
    action, key = change["action"], change["target"]
    roles, members = new["roles"], new["members"]
    if action == "role":
        roles[change["new_key"]] = {"name": change["name"], "codes": change["codes"]}
        summary = ("Editar rol · " if key else "Crear rol · ") + change["name"]
    elif action == "delete":
        summary = "Eliminar rol · " + roles.pop(key)["name"]
    elif action == "revoke":
        members.pop(key)
        summary = "Retirar consultas · personal #" + key
    else:
        members[key] = change["member"]
        summary = "Configurar consultas · " + change["member"]["identity"][1] + " · #" + key
    _require(new != config, "La configuración ya es la misma.")
    return new, summary


def _preview(request, config, change):
    proposed, summary = _apply(config, change)
    impacts = []
    for uid in sorted(config["members"].keys() | proposed["members"].keys()):
        before, after = _effective(config, uid), _effective(proposed, uid)
        if before != after or uid == change["target"]:
            impacts.append((uid, _labels(after - before), _labels(before - after), _labels(after)))
    row = change.get("member", {})
    return render(request, TEMPLATE, {
        "review": signing.dumps(change, salt=SALT, compress=True), "summary": summary,
        "reason": change["reason"], "impacts": impacts, "codes": _labels(change.get("codes", [])),
        "selected": [config["roles"][rid]["name"] for rid in row.get("roles", [])],
        "allowed": _labels(row.get("allow", [])), "denied": _labels(row.get("deny", [])),
    })


@transaction.atomic
def _publish(request):
    try:
        change = signing.loads(request.POST["review"], salt=SALT, max_age=300)
    except signing.BadSignature:
        raise ValidationError("Vista previa inválida o vencida. Revisa el cambio otra vez.")
    _require(request.POST.get("accept") == "yes" and change["actor"] == request.user.pk)
    if not OwnerRoot.objects.select_for_update().filter(user_id=request.user.pk).first():
        raise PermissionDenied
    _owner(request)
    rev, config = _current()
    _require(rev == change["revision"], "Esta versión cambió. Revisa los permisos actuales.")
    if change["action"] == "member":
        target = _eligible(request.user.pk).select_for_update().filter(pk=change["target"]).first()
        _require(target and _identity(target) == change["member"]["identity"],
                 "La cuenta cambió. Prepara una autorización nueva.")
    new, summary = _apply(config, change)
    Version.objects.create(actor_id=request.user.pk, reason=change["reason"], summary=summary, config=new)
    return redirect("simulator:partner_access")


@never_cache
@staff_require_2fa
@require_http_methods(["GET", "POST"])
@csrf_protect
def manage(request):
    _owner(request)
    rev, config = _current()
    if request.method == "POST":
        try:
            if "review" in request.POST:
                return _publish(request)
            return _preview(request, config, _parse(request.POST, config, rev, request.user.pk))
        except ValidationError as exc:
            return render(request, TEMPLATE, {"error": exc.messages[0]}, status=400)
    if request.GET.get("role") and not request.GET.get("member"):
        return _role_editor(request, rev, config)
    roles, members = config["roles"], config["members"]
    people = {str(u.pk): u for u in _eligible(request.user.pk)}
    rid, uid = request.GET.get("role", ""), request.GET.get("member", "")
    if (rid and rid not in roles) or (uid and uid not in people):
        return HttpResponseBadRequest("Selección no disponible.")
    rows = []
    for key, entry in members.items():
        person = people.get(key)
        valid = person and entry["identity"] == _identity(person)
        rows.append((key, person, valid, [roles[r]["name"] for r in entry["roles"]],
                     _labels(_effective(config, key)) if valid else []))
    return render(request, TEMPLATE, {
        "rev": rev, "roles": roles, "rid": rid, "role": roles.get(rid),
        "people": people, "rows": rows, "uid": uid, "member": members.get(uid),
        "chosen": people.get(uid), "groups": GROUPS,
        "history": Version.objects.defer("config").order_by("-pk")[:20],
    })


def dashboard_grants(request):
    """Use the same session, device and policy for navigation and for the report."""
    user = request.user
    if not (user.is_active and user.is_staff and totp_session_verified(request)
            and staff_access.fresh_session(user, request.session)
            and TOTPDevice.objects.filter(user=user, confirmed=True).exists()):
        raise PermissionDenied
    owner = owner_finance.permitted(request)
    if owner:
        grants = set(LABELS)
    else:
        _, config = _current()
        key = str(user.pk)
        if config["members"].get(key, {}).get("identity") != _identity(user):
            raise PermissionDenied
        grants = _effective(config, key)
    if not grants:
        raise PermissionDenied
    return owner, grants


@never_cache
@staff_require_2fa
@require_GET
def dashboard(request):
    owner, grants = dashboard_grants(request)
    tabs = [scope for scope, codes in GROUPS.items() if grants & codes.keys()]
    if not tabs or len(request.GET.getlist("scope")) > 1:
        raise PermissionDenied
    scope = request.GET.get("scope", tabs[0])
    if scope not in tabs:
        raise PermissionDenied
    # Respect both individual denies. No change to roles or policy versions.
    show_demo = {"pamm", "finance_demo"} <= grants
    show_real = {"pamm", "finance_real"} <= grants
    now = timezone.now().astimezone(tz.utc)
    summary = statement = None
    if scope == "real" and show_real:
        statement = partner_pamm.real_statement(now)
        summary = statement.summary
    elif scope == "general" and show_demo:
        summary = partner_pamm.summary()
    return render(request, "simulator/partner_dashboard.html", {
        "pamm_summary": summary,
        "pamm_link": scope == "demo" and show_demo,
        "pamm_real_link": scope == "general" and show_real,
        "owner": owner, "tabs": tabs, "scope": scope, "cards": cards(scope, grants, now=now, pamm=statement),
    })

def _role_editor(request, rev, config):
    roles = config["roles"]
    rid = request.GET.get("role", "")
    if rid and rid not in roles:
        return HttpResponseBadRequest("Selección no disponible.")
    return render(request, TEMPLATE, {
        "roles_only": True, "rev": rev, "roles": roles, "rid": rid,
        "role": roles.get(rid), "groups": GROUPS,
    })


@never_cache
@staff_require_2fa
@require_GET
def role_settings(request):
    _owner(request)
    return _role_editor(request, *_current())


@never_cache
@staff_require_2fa
@require_GET
def access_history(request):
    """Existing Admin sign-in events and partner policy changes. No session data."""
    _owner(request)
    from .broker_audit import ActorType, Category, EV_ADMIN_SITE_LOGIN_FAILED, EV_ADMIN_SITE_LOGIN_SUCCESS

    can_audit = admin.site.get_model_admin(BrokerAuditEvent).has_view_permission(request)
    tab = request.GET.get("tab", "admin" if can_audit else "socios")
    if tab == "admin":
        if not can_audit:
            raise PermissionDenied
        events = BrokerAuditEvent.objects.filter(
            category=Category.AUTHENTICATION, actor_type=ActorType.STAFF,
            event_type__in=(EV_ADMIN_SITE_LOGIN_SUCCESS, EV_ADMIN_SITE_LOGIN_FAILED),
        ).order_by("-timestamp", "-pk").values("timestamp", "event_type", "user_id")
    elif tab == "socios":
        events = Version.objects.order_by("-pk").values("pk", "summary", "reason", "created_at", "actor_id")
    else:
        return HttpResponseBadRequest("Historial no disponible.")
    page = Paginator(events, 25).get_page(request.GET.get("page"))
    return render(request, "simulator/partner_history.html", {
        "page": page, "tab": tab, "can_audit": can_audit, "success": EV_ADMIN_SITE_LOGIN_SUCCESS,
    })
