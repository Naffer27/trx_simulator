import csv
from uuid import UUID, uuid4

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError
from django.db.models import Count
from django.http import HttpResponse, HttpResponseNotAllowed
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect

from .close_models import ClosingEvent, ClosingTrial, SCENARIOS, advance, usd
from .psp_admin import Restricted


@admin.register(ClosingTrial)
class ClosingDesk(Restricted):
    readonly_fields = tuple(f.name for f in ClosingTrial._meta.fields)

    def has_change_permission(self, request, obj=None):
        return False

    @method_decorator(csrf_protect)
    def changelist_view(self, request, extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        if request.method == "POST":
            p = request.POST
            try:
                item = advance(UUID(p.get("id", "")), request.user.pk, int(p.get("revision", "")),
                               p.get("action"), p.get("scenario"), p.get("reason"))
            except (ValueError, IntegrityError, ClosingTrial.DoesNotExist, ClosingEvent.DoesNotExist):
                messages.error(request, "Revisa el estado, el soporte y el responsable del ensayo.")
                return redirect(request.path)
            return redirect(f"{request.path}?item={item.pk}")
        items = ClosingTrial.objects.order_by("-created_at")
        try:
            current = items.get(pk=UUID(request.GET["item"])) if request.GET.get("item") else items.first()
        except (ValueError, ClosingTrial.DoesNotExist):
            return HttpResponse("Ensayo desconocido", status=404)
        rows, events, cards = [], [], []
        if current:
            events = list(ClosingEvent.objects.filter(
                trial_id=current.pk, revision__lte=current.revision).order_by("revision"))
            report = current.report
            for r in report["rows"]:
                rows.append(dict(r, **{v: usd(r[v]) for v in ("money", "proof", "gap")},
                                 adjustment=usd(-r["gap"]) if not report["blocked"] else "—"))
            cards = [("Inicial", usd(report["opening"])), ("Final Money", usd(report["closing"])),
                     ("Según soporte", usd(report["observed"])), ("Diferencias", report["pending"])]
            if request.GET.get("csv") == "1":
                out = HttpResponse(content_type="text/csv; charset=utf-8")
                out["Content-Disposition"] = f'attachment; filename="ensayo-{current.id}.csv"'
                out["Cache-Control"] = "private, no-store"
                w = csv.writer(out)
                w.writerow(["ENSAYO USD", current.pk, current.title, current.label, current.created_at.isoformat()])
                w.writerows(cards)
                w.writerow(["Referencia", "Money", "Soporte", "Diferencia", "Control", "Ajuste posible"])
                for r in rows:
                    w.writerow([r[k] for k in ("ref", "money", "proof", "gap", "flag", "adjustment")])
                w.writerow(["Versión", "Fecha", "Personal", "Evento", "Motivo", "Propuesta por referencia"])
                for e in events:
                    w.writerow([e.revision, e.created_at.isoformat(), e.actor_id, e.label, e.detail,
                                " | ".join(a["ref"]+" "+usd(a["cents"]) for a in e.proposal)])
                return out
        counts = dict(ClosingTrial.objects.values_list("stage").annotate(n=Count("id")))
        return TemplateResponse(request, "admin/closing_lab.html", {
            **self.admin_site.each_context(request), "title": "Centro de Conciliación",
            "opts": self.model._meta, "scenarios": SCENARIOS.items(), "new_key": uuid4(),
            "recent": items[:30], "case": current, "events": events, "cards": cards, "rows": rows,
            "counts": counts, "owner": current and current.owner_id == request.user.pk,
        })
