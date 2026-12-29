import csv
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.db.models import Count
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST
from . import privacy, privacy_vault
from .models import KYCProfile
from .privacy_models import KINDS, PrivacyAccess, PrivacyCase


@never_cache
@csrf_protect
@require_POST
@sensitive_variables()
def reveal(request):
    try:
        pk = privacy.natural(request.POST.get("profile"))
    except ValidationError:
        return HttpResponseBadRequest()
    if not privacy.staff(request) or not request.user.has_perm("simulator.reveal_kyc_number"):
        privacy.trace(request.user,"número","identity",pk,"denegado")
        raise PermissionDenied
    profile = get_object_or_404(KYCProfile,pk=pk)
    if not privacy.can_read(request,profile,reveal=True):
        privacy.trace(request.user,"número","identity",pk,"denegado")
        raise PermissionDenied
    try:
        value = privacy_vault.number(profile)
    except privacy_vault.VaultUnavailable:
        privacy.trace(request.user,"número","identity",pk,"error")
        return HttpResponse("No se pudo abrir el dato protegido.",status=503)
    privacy.trace(request.user,"número","identity",pk)
    response = render(request,"admin/privacy_reveal.html",{
        "title":"Consulta protegida", "number":value, "pk":pk})
    response["Referrer-Policy"]="no-referrer"
    return response


@never_cache
@csrf_protect
@require_http_methods(["GET","POST"])
def center(request):
    if not privacy.allowed(request):
        raise PermissionDenied
    if request.method == "POST":
        if request.POST.get("op") == "export":
            if not privacy.allowed(request,"export_privacy"):
                privacy.trace(request.user,"resumen CSV","session",0,"denegado")
                raise PermissionDenied
            response = HttpResponse(content_type="text/csv; charset=utf-8",
                                    headers={"Content-Disposition":'attachment; filename="privacidad.csv"'})
            output = csv.writer(response)
            output.writerow(["Categoría","Resultado","Total"])
            output.writerows(PrivacyAccess.objects.values_list("kind","outcome").annotate(
                total=Count("pk")).order_by("kind","outcome"))
            privacy.trace(request.user,"resumen CSV","session")
            return response
        try:
            privacy.apply(request)
        except (ValidationError,IntegrityError) as err:
            reason = err.messages[0] if isinstance(err,ValidationError) else "Referencia ya registrada."
            privacy.trace(request.user,"solicitud","session",0,"rechazada")
            return HttpResponseBadRequest(reason, content_type="text/plain; charset=utf-8")
        messages.success(request,"Control registrado. Los expedientes siguen intactos.")
        return redirect("admin:simulator_privacy_center")
    privacy.trace(request.user,"panel","session")
    cases = PrivacyCase.objects.order_by("-pk")
    return render(request,"admin/privacy_center.html",{
        **admin.site.each_context(request), **privacy.inventory(),
        "title":"Centro de Protección de Datos","kinds":KINDS,"actions":PrivacyCase.ACTIONS,
        "cases":cases.filter(state__in=["pending","held"]), "recent":cases.exclude(state__in=["pending","held"])[:10],
        "logs":PrivacyAccess.objects.order_by("-pk")[:20],
        "manage":request.user.has_perm("simulator.manage_privacy"),
        "approve":request.user.has_perm("simulator.approve_privacy"),
        "export":request.user.has_perm("simulator.export_privacy")})
