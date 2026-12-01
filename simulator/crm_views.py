"""Private, GET-only owner dashboard. No trading or payment commands."""
import csv
from io import StringIO

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .crm_metrics import build_metrics
from .permission_levels import is_owner_root
from .two_factor import totp_session_verified


def csv_cell(value):
    # Protect spreadsheet exports even when a referral username starts a formula.
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return '' if value is None else value


@never_cache
@login_required
@require_GET
def crm_metrics_view(request):
    if not request.user.is_active or not is_owner_root(request.user):
        raise PermissionDenied
    if settings.TOTP_STAFF_REQUIRED and not totp_session_verified(request):
        from .models import TOTPDevice
        request.session['2fa_next'] = request.get_full_path()
        destination = 'simulator:totp_verify' if TOTPDevice.objects.filter(user=request.user, confirmed=True).exists() else 'simulator:totp_setup'
        return redirect(destination)
    if request.GET.get('format', 'html') not in ('html', 'csv'):
        return HttpResponseBadRequest('Formato no válido.')
    try:
        context = build_metrics(period=request.GET.get('period', 'month'),
                                source=request.GET.get('source', 'all'), ib=request.GET.get('ib', ''),
                                account_scope=request.GET.get('account_scope', 'real'))
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    if request.GET.get('format') == 'csv':
        stream = StringIO(newline='')
        writer = csv.writer(stream)
        writer.writerow(['Fuente / IB', 'Registros', 'FTD', 'Conversión %', 'Depósito promedio USD',
                         'LTV observado USD', 'Retención 30 días %', 'Período de registro', 'Ámbito', 'Consultado UTC'])
        for row in context['sources']:
            values = [row[key] for key in ('label', 'registrations', 'ftd', 'conversion', 'deposit_average', 'ltv', 'retention')]
            writer.writerow([csv_cell(v) for v in values + [context['period'], context['account_scope'], context['now'].isoformat()]])
        response = HttpResponse('\ufeff' + stream.getvalue(), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="money-metricas-clientes.csv"'
        return response
    return render(request, 'simulator/crm_metrics.html', context)
