from datetime import time
from zoneinfo import available_timezones

from django import forms
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from . import weekly_calendar
from .models import Pool
from .services import local_only


class CalendarForm(forms.Form):
    weekday = forms.TypedChoiceField(label="Día del corte", coerce=int,
                                    choices=list(enumerate(day.capitalize() for day in weekly_calendar.WEEKDAYS)))
    local_time = forms.TimeField(label="Hora local", input_formats=["%H:%M"],
                                 widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}))
    zone_name = forms.ChoiceField(label="Zona horaria", choices=lambda: [(z, z) for z in sorted(available_timezones())])
    previous = forms.IntegerField(min_value=0, widget=forms.HiddenInput())


@require_http_methods(["GET", "POST"])
def calendar_view(request, pool_id, *, admin_site):
    local_only()
    pool = get_object_or_404(Pool, pk=pool_id)
    request.current_app = admin_site.name
    rules = weekly_calendar.rules_for(pool)
    latest = rules[0] if rules else None
    initial = dict(weekday=latest.weekday if latest else 4, local_time=latest.local_time if latest else time(17),
                   zone_name=latest.zone_name if latest else "America/New_York", previous=latest.pk if latest else 0)
    form = CalendarForm(request.POST if request.method == "POST" else None, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            saved = weekly_calendar.configure(pool_id, request.user, **form.cleaned_data)
        except ValueError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f"Calendario guardado desde el período {saved.from_period}.")
            return redirect(request.path)
    number, _ = weekly_calendar.receiving_period(rules, pool.next_period, timezone.now())
    return TemplateResponse(request, "pamm_wallet/admin_calendar.html", {
        **admin_site.each_context(request), "title": f"Calendario semanal · {pool.name}", "pool": pool,
        "form": form, "rules": rules, "number": number, "deadline": weekly_calendar.display_cutoff(rules, number),
    }, status=400 if form.errors else 200)
