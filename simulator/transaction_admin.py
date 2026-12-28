"""Staff view and four-eyes policy publication. No payment actions."""
from datetime import datetime
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, OuterRef, Exists, Subquery
from django.http import HttpResponseBadRequest, HttpResponseNotAllowed, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone

from . import transaction_monitor as monitor
from .aml_models import ComplianceRun, MonitorPolicy, MonitorCycle
from .models import WalletTransaction as Tx, WithdrawalRequest, PayoutAttempt
from .luma_models import LumaQuote

SALT = "simulator.transaction.policy.v1"


class Rules(forms.Form):
    count = forms.IntegerField(label="Movimientos en 24 h", min_value=2, max_value=10000)
    minutes = forms.IntegerField(label="Minutos entre depósito y solicitud",min_value=1,max_value=1440)
    volume = forms.DecimalField(label="Importe acumulado por sentido en USD",min_value=0,max_digits=14,decimal_places=2)
    pieces = forms.IntegerField(label="Partes para revisar fraccionamiento",min_value=2,max_value=100)
    multiplier = forms.IntegerField(label="Múltiplo frente al promedio diario anterior",min_value=0,max_value=100)
    high_percent = forms.IntegerField(label="Porcentaje del umbral para riesgo alto",min_value=1,max_value=100)

    def clean(self):
        data = super().clean()
        if data.get("multiplier")==1 or (not data.get("volume") and data.get("multiplier")):
            self.add_error("multiplier","Usa 0 para desactivar o un múltiplo de 2 a 100 con importe positivo.")
        if "volume" in data:
            data["volume"] = format(data["volume"],"f")
        return data


def config(request, model_admin):
    if not model_admin.has_view_permission(request):
        raise PermissionDenied
    if request.method not in ("GET","POST"):
        return HttpResponseNotAllowed(["GET","POST"])
    can = request.user.is_superuser and model_admin.has_change_permission(request)
    uid = request.user.pk
    current = monitor.current()
    base = current.pk if current else 0
    params = current.parameters if current else monitor.DEFAULTS
    form = Rules(initial=params)
    token = preview = None
    if request.method == "POST":
        if not can:
            raise PermissionDenied
        action = request.POST.get("action")
        try:
            if int(request.POST.get("base","")) != base:
                return HttpResponse("Actualiza la política antes de continuar.",status=409)
            if action in ("simulate","restore"):
                restore = None
                if action=="restore":
                    restore = int(request.POST.get("version",""))
                    old = MonitorPolicy.objects.get(pk=restore,effective__isnull=False).parameters if restore else monitor.DEFAULTS
                    form = Rules(old)
                else:
                    form = Rules(request.POST)
                if form.is_valid():
                    preview = form.cleaned_data
                    token = signing.dumps([uid,base,preview,restore],salt=SALT)
            elif action in ("submit","approve"):
                with transaction.atomic():
                    ComplianceRun.objects.get_or_create(pk=1)
                    ComplianceRun.objects.select_for_update().get(pk=1)
                    live = monitor.current()
                    if (live.pk if live else 0)!=base:
                        return HttpResponse("La versión ha cambiado.",status=409)
                    if action=="submit":
                        author,source,settings,restore = signing.loads(request.POST.get("token",""),salt=SALT,max_age=900)
                        if (uid,base)!=(author,source):
                            raise PermissionDenied
                        proposal = MonitorPolicy.objects.create(base=base,proposed_by=uid,
                                                              parameters=settings,restored_from=restore)
                        model_admin.log_addition(request,proposal,"Propuesta de monitorización")
                    else:
                        proposal = MonitorPolicy.objects.select_for_update().get(
                            pk=int(request.POST.get("version","")),base=base,effective__isnull=True)
                        if proposal.proposed_by==uid:
                            raise PermissionDenied
                        proposal.approved_by=uid
                        proposal.effective=timezone.now()
                        proposal.save(update_fields=["approved_by","effective"])
                        model_admin.log_change(request,proposal,"Aprobación independiente para actividad nueva")
                messages.success(request,"Propuesta pendiente de segunda firma." if action=="submit" else "Versión aprobada.")
                return redirect("admin:simulator_transaction_monitor")
            else:
                raise ValueError
        except (ValueError,TypeError,signing.BadSignature,MonitorPolicy.DoesNotExist):
            return HttpResponseBadRequest("Revisa la versión o repite la simulación.")
    rows = monitor.queue().exclude(user_id=uid).exclude(state="closed").order_by("-priority","due","-pk")
    status = request.GET.get("filter")
    if status=="high":
        rows=rows.filter(priority=2)
    elif status=="late":
        rows=rows.filter(due__lt=timezone.now())
    elif status=="escalated":
        rows=rows.filter(state="escalate")
    proposals = MonitorPolicy.objects.filter(effective__isnull=True,base=base).order_by("-pk") if can else []
    cycles = list(MonitorCycle.objects.order_by("-pk")[:15])
    for cycle in cycles:
        cycle.steps = [(v,cycle.stages.get(k,"pendiente")) for k,v in monitor.STAGES.items()]
    return render(request,"admin/transaction_monitor.html",{
        **model_admin.admin_site.each_context(request),"title":"Monitorización de transacciones",
        "can":can,"base":base,"form":form,"params":params,"token":token,"preview":preview,
        "simulated":list(monitor.simulate(preview)) if preview else [],
        "pending":proposals,"versions":MonitorPolicy.objects.filter(effective__isnull=False).order_by("-pk")[:20],
        "cycles":cycles,"health":monitor.health(),
        "cases":Paginator(rows,25).get_page(request.GET.get("page")),"filter":status or ""})


def details(request, alert):
    if alert.rule not in monitor.RULES:
        return {}
    info = alert.observations.order_by("-pk")
    latest = info.first()
    if latest is None:
        return {"legacy":True}
    if not request.user.has_perm("simulator.view_wallettransaction"):
        return {"restricted":True}
    event=latest
    if request.GET.get("event","").isdecimal() and len(request.GET["event"])<=18:
        event=info.filter(pk=int(request.GET["event"])).first() or latest
    start = datetime.fromisoformat(event.parameters["begin"])
    rows = Tx.objects.filter(wallet__user_id=alert.user_id, created_at__range=(start,event.occurred),
        tx_type__in=("DEPOSIT","WITHDRAW")).filter(Q(created_at__lt=event.occurred)|Q(pk__lte=event.posting))
    if alert.rule=="flow":
        rows=rows.filter(pk__in=[event.first,event.posting])
    elif alert.rule in ("volume","split","deviation"):
        rows=rows.filter(tx_type=event.parameters["direction"])
        if alert.rule=="split":
            threshold=Decimal(event.parameters["threshold"])
            rows=rows.filter(amount__gt=-threshold,amount__lt=threshold)
    wr=WithdrawalRequest.objects.filter(user_id=alert.user_id,debit_tx_id=OuterRef("pk"))
    rows=rows.annotate(is_luma=Exists(LumaQuote.objects.filter(wallet_transaction_id=OuterRef("pk"),user_id=alert.user_id)),
                       request_id=Subquery(wr.values("pk")[:1]),status=Subquery(wr.values("status")[:1]))
    page=Paginator(rows.only("pk","created_at","amount","tx_type","deposit_id").order_by("-created_at","-pk"),20).get_page(request.GET.get("ledger"))
    captions=dict(pending="Solicitado",approved="Aprobado",processing="En proceso",
                  completed="Pagado",rejected="Rechazado",failed="Fallido")
    for tx in page:
        tx.refund=""
        if tx.tx_type=="DEPOSIT":
            tx.caption="Abono Luma" if tx.is_luma else ("Depósito confirmado" if tx.deposit_id else "Depósito sin enlace")
            continue
        tx.caption=captions.get(tx.status,"Solicitud por conciliar")
        if tx.status in ("failed","rejected"):
            match=Q(note=f"Refund — retiro #{tx.request_id} rechazado por admin")
            for attempt,ref in PayoutAttempt.objects.filter(withdrawal_request_id=tx.request_id).values_list("pk","provider_reference"):
                match |= Q(note__startswith=f"Refund — payout attempt #{attempt} failed (")
                if ref:
                    match |= Q(note=f"Refund — payout #{ref} failed")
            refunds=list(Tx.objects.filter(match,wallet__user_id=alert.user_id,tx_type="CORRECTION",
                              amount=-tx.amount,created_at__gte=tx.created_at).values_list("pk",flat=True)[:2])
            tx.refund=f"Posible devolución #{refunds[0]} · verificar" if len(refunds)==1 else "Devolución por conciliar"
    from .close_models import ClosingTrial
    from django.contrib import admin
    return {"event":event,"events":Paginator(info,10).get_page(request.GET.get("history")),
            "ledger":page,"can_close_desk":admin.site.get_model_admin(ClosingTrial).has_view_permission(request)}
