from urllib.parse import urlencode
from uuid import UUID

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import HttpResponseBadRequest, HttpResponseNotAllowed
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect

from .antifraud import (ACTIONS, DONE, LABELS, REASONS, SCENARIOS, State,
                        choices, configure, overview, pilot, policy, review, scan)
from .fraud_models import FraudCase, FraudEvent, FraudPolicy
from .models import TOTPDevice
from .psp_admin import Restricted
from .two_factor import totp_session_verified


def reviewer(request):
    u = request.user
    return (u.is_active and u.is_staff and u.is_superuser and totp_session_verified(request)
            and TOTPDevice.objects.filter(user=u,confirmed=True).exists())


@admin.register(FraudCase)
class FraudDesk(Restricted):
    readonly_fields = tuple(f.name for f in FraudCase._meta.fields)

    def has_view_permission(self, request, obj=None):
        return reviewer(request)

    def has_change_permission(self, request, obj=None):
        return False

    def history_view(self, request, *args, **kwargs):
        raise PermissionDenied

    def change_view(self, request, *args, **kwargs):
        raise PermissionDenied

    @method_decorator(never_cache)
    @method_decorator(csrf_protect)
    def changelist_view(self, request, extra_context=None):
        if not reviewer(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET","POST"])
        if request.method == "POST":
            post = request.POST
            try:
                if post.get("action") == "configure":
                    scope = post.get("scope")
                    configure(scope, int(post.get("version","")), int(post.get("minutes","")),
                              int(post.get("movements","")), int(post.get("high","")),request.user.pk)
                    messages.success(request,"Reglas guardadas para los próximos análisis del ámbito seleccionado.")
                    return redirect(request.path+"?scope="+scope)
                if post.get("action") == "sample":
                    hits, changed = scan("sample", scenario=post.get("example"), persist=True, actor=request.user.pk)
                    case = hits[0] if hits else None
                    messages.success(request, "Caso de ensayo creado." if changed else
                                     "El ejemplo ya existe. Se conserva su revisión." if case else
                                     "Sin coincidencias. No se creó ningún caso.")
                else:
                    action, reason = post.get("decision", "").split("/")
                    case = review(UUID(post.get("case","")), int(post.get("revision","")),
                                  request.user.pk, action, reason)
                    messages.success(request, "Decisión registrada. Sin cambios en las cuentas.")
            except (ValueError, FraudCase.DoesNotExist):
                return HttpResponseBadRequest("Solicitud inválida o caso actualizado. Vuelve a cargar el Centro.")
            if case:
                return redirect(request.path+"?"+urlencode({"scope":case.scope,"case":case.pk})+"#detalle")
            return redirect(request.path)
        scope = request.GET.get("scope","sample")
        queue = request.GET.get("queue","all")
        filters = {"all":"Todos", "pending":"Pendientes", "high":"Prioridad alta", **dict(State.choices)}
        if scope not in ("sample","pilot") or queue not in filters:
            return HttpResponseBadRequest()
        rows = FraudCase.objects.filter(scope=scope)
        current, decisions, events = None, [], []
        if request.GET.get("case"):
            try:
                current = rows.get(pk=UUID(request.GET["case"]))
            except (ValueError, FraudCase.DoesNotExist):
                return HttpResponseBadRequest()
            for action, reasons in choices(current, request.user.pk).items():
                for reason in reasons:
                    decisions.append((action+"/"+reason, ACTIONS[action]+" · "+REASONS[reason]))
            for entry in FraudEvent.objects.filter(case_id=current.pk).order_by("-revision"):
                events.append((entry, ACTIONS[entry.action], REASONS[entry.reason],
                               ", ".join(LABELS[k] for k in entry.evidence["signals"])))
        if queue in ("pending","high"):
            rows = rows.exclude(state__in=DONE)
            if queue == "high":
                rows = rows.filter(priority=3)
        elif queue != "all":
            rows = rows.filter(state=queue)
        from django.db.models import Case, When, Value
        rows = rows.annotate(done=Case(When(state__in=DONE,then=Value(1)),default=Value(0)))
        page = Paginator(rows.order_by("done","-priority","-updated","pk"),20).get_page(request.GET.get("page"))
        for item in page.object_list:
            item.reasons = " · ".join(LABELS[k] for k in item.signals)
        try:
            active = bool(pilot())
        except ValueError:
            active = False
            messages.error(request,"Revisar la configuración de observación.")
        return TemplateResponse(request, "admin/fraud_center.html", {
            **self.admin_site.each_context(request), "title":"Centro Antifraude", "opts":self.model._meta,
            "rules":policy(scope), "versions":FraudPolicy.objects.filter(scope=scope).order_by("-version")[:10],
            "stats":overview(scope), "queue":queue, "filters":filters.items(), "scope":scope, "active":active,
            "page":page,"examples":SCENARIOS.items(), "case":current, "decisions":decisions, "events":events,
            "signals":[LABELS[x] for x in current.signals] if current else [],
        })
