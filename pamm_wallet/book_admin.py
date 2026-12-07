from datetime import timezone as utc
from uuid import uuid4
from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from simulator.permission_levels import is_owner_root
from . import books, services
from .models import BookChange, ExecutionPosting, Pool


class Proposal(forms.Form):
    key = forms.UUIDField(widget=forms.HiddenInput)
    previous = forms.IntegerField(widget=forms.HiddenInput)
    book = forms.ChoiceField(label="Libro para nuevas aperturas", choices=(("A", "A · Proveedor ficticio"), ("B", "B · Mesa interna")))
    reason = forms.CharField(label="Motivo", max_length=240)
    not_before = forms.DateTimeField(label="Vigente desde (UTC)", required=False,
                                    widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
                                    help_text="En blanco, se aplica al recibir la segunda firma.")


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
@timezone.override(utc.utc)
def settings_view(request, pool_id, admin_site=None):
    services.local_only()
    if not services.ops(request.user):
        raise PermissionDenied
    pool = get_object_or_404(Pool, pk=pool_id)
    history = pool.book_changes.select_related("proposed_by", "approved_by").order_by("-pk")
    latest = history.first()
    current = books.active(pool)
    action = request.POST.get("action")
    form = Proposal(request.POST if action == "propose" else None, initial={
        "key": uuid4(), "previous": latest.pk if latest else 0, "book": "A" if current and current.book == "B" else "B",
    })
    error = None
    if request.method == "POST":
        try:
            if action == "propose":
                if not form.is_valid():
                    raise ValueError("Revisa los campos indicados.")
                books.propose(pool.pk, request.user, **form.cleaned_data)
            elif action in ("approve", "withdraw"):
                change = get_object_or_404(BookChange, pk=forms.IntegerField(min_value=1).clean(request.POST.get("id")), pool=pool)
                handler = books.approve if action == "approve" else books.withdraw
                handler(pool.pk, request.user, change.pk)
            else:
                raise ValueError("Acción desconocida.")
        except (ValueError, forms.ValidationError) as exc:
            error = str(exc)
        else:
            return redirect(request.path)
    context = dict(pool=pool, page="ops", is_ops=True, history=history[:30], form=form, current=current,
                   supported=books.supported(pool), reviewer=is_owner_root(request.user), error=error,
                   entries=ExecutionPosting.objects.filter(fill__ticket__pool=pool).select_related(
                       "fill__ticket", "fill__closes").order_by("-pk")[:50])
    if admin_site:
        request.current_app = admin_site.name
        context.update(admin_site.each_context(request), title="Libro de ejecución · " + pool.name)
    return render(request, "pamm_wallet/admin_books.html" if admin_site else "pamm_wallet/books.html",
                  context, status=400 if error else 200)
