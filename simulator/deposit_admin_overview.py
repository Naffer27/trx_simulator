"""Read-only admin presentation of existing provider records and ledger entries.

No synchronization, provider calls, callbacks, or accounting writes belong here.
"""
from uuid import UUID

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import (
    Case, CharField, Count, DecimalField, F, IntegerField, Min, OuterRef, Q,
    Subquery, Sum, Value, When,
)
from django.db.models.functions import Cast, Coalesce
from django.http import HttpResponseBadRequest, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import path, reverse

from .luma_models import LumaQuote
from .models import Deposit, WalletTransaction


LUMA_STATES = {
    'QUOTED': 'Cotización sin pago',
    'REQUESTING': 'Solicitando instrucciones',
    'WAITING': 'Esperando pago',
    'REVIEW': 'Requiere revisión',
    'CREDITED': 'Abonado',
    'FAILED': 'Fallido',
    'EXPIRED': 'Expirado',
    'CANCELLED': 'Cancelado',
}
STATES = dict(Deposit.STATUS_CHOICES) | LUMA_STATES
USD = DecimalField(max_digits=18, decimal_places=2)
COLUMNS = (
    'provider', 'source_id', 'customer_id', 'customer_name', 'expected_usd',
    'booked_usd', 'state_code', 'recorded_at', 'booked_at', 'reference',
    'chain_tx', 'entry_id', 'entry_count',
)


def can_view_luma(user):
    return user.has_perm('simulator.view_lumaquote') or user.has_perm('simulator.change_lumaquote')


class UnifiedDepositAdminMixin:
    def get_urls(self):
        opts = self.model._meta
        return [
            path('legacy/', self.admin_site.admin_view(self.legacy_deposits_view),
                 name=f'{opts.app_label}_{opts.model_name}_legacy'),
            path('luma/<uuid:quote_id>/', self.admin_site.admin_view(self.luma_deposit_view),
                 name=f'{opts.app_label}_{opts.model_name}_luma'),
        ] + super().get_urls()

    def legacy_deposits_view(self, request):
        return super().changelist_view(request)

    def _url(self, name, *args):
        return reverse(f'{self.admin_site.name}:{name}', args=args)

    def _context(self, request, title):
        return {
            **self.admin_site.each_context(request),
            'opts': self.model._meta, 'title': title,
            'media': self.media,
            'overview_url': self._url('simulator_deposit_changelist'),
            'legacy_url': self._url('simulator_deposit_legacy'),
        }

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        if request.method != 'GET':
            return HttpResponseNotAllowed(['GET'])
        # A Deposit foreign-key chooser must continue returning Deposit IDs only.
        if '_popup' in request.GET:
            return super().changelist_view(request, extra_context)
        provider = request.GET.get('provider', '')
        state = request.GET.get('state', '')
        search = request.GET.get('q', '').strip()[:200]
        if provider not in ('', 'luma', 'nowpayments') or (state and state not in STATES):
            return HttpResponseBadRequest('Filtro no válido.')
        luma_allowed = can_view_luma(request.user)
        if provider == 'luma' and not luma_allowed:
            raise PermissionDenied
        legacy = self.get_queryset(request).order_by()
        luma = LumaQuote.objects.order_by()
        if state:
            legacy = legacy.filter(status=state)
            luma = luma.filter(status=state)
        if search:
            legacy_match = Q(user__username__icontains=search) | Q(nowpayments_payment_id__icontains=search)
            if search.isdecimal() and len(search) < 19:
                legacy_match |= Q(pk=int(search))
            legacy = legacy.filter(legacy_match)
            luma_match = Q(user__username__icontains=search) | Q(tx_hash__icontains=search) | Q(event_id__icontains=search)
            try:
                luma_match |= Q(pk=UUID(search))
            except ValueError:
                pass
            luma = luma.filter(luma_match)

        entries = (WalletTransaction.objects.filter(deposit_id=OuterRef('pk'), tx_type='DEPOSIT')
                   .order_by().values('deposit_id'))
        legacy_rows = legacy.annotate(
            provider=Value('nowpayments', output_field=CharField()),
            source_id=Cast('pk', CharField()), customer_id=F('user_id'),
            customer_name=F('user__username'), expected_usd=Cast('amount_usd', USD),
            booked_usd=Subquery(entries.annotate(total=Sum('amount')).values('total')[:1], output_field=USD),
            state_code=F('status'), recorded_at=F('created_at'), booked_at=F('credited_at'),
            reference=Coalesce('nowpayments_payment_id', Value(''), output_field=CharField()),
            chain_tx=Value('', output_field=CharField()),
            entry_id=Subquery(entries.annotate(first_id=Min('pk')).values('first_id')[:1]),
            entry_count=Coalesce(Subquery(entries.annotate(n=Count('pk')).values('n')[:1]), Value(0)),
        ).values(*COLUMNS)
        # Only the existing, linked ledger entry determines the amount booked.
        luma_rows = luma.annotate(
            provider=Value('luma', output_field=CharField()),
            source_id=Cast('pk', CharField()), customer_id=F('user_id'),
            customer_name=F('user__username'), expected_usd=Cast('credit_usd', USD),
            booked_usd=Cast('wallet_transaction__amount', USD),
            state_code=F('status'), recorded_at=F('created_at'), booked_at=F('credited_at'),
            reference=Cast('pk', CharField()), chain_tx=Coalesce('tx_hash', Value(''), output_field=CharField()),
            entry_id=F('wallet_transaction_id'),
            entry_count=Case(When(wallet_transaction_id__isnull=False, then=Value(1)),
                             default=Value(0), output_field=IntegerField()),
        ).values(*COLUMNS)
        if provider == 'nowpayments' or not luma_allowed:
            rows = legacy_rows
        elif provider == 'luma':
            rows = luma_rows
        else:
            rows = legacy_rows.union(luma_rows, all=True)
        page = Paginator(rows.order_by('-recorded_at', 'provider', 'source_id'), 50).get_page(request.GET.get('p'))
        for row in page.object_list:
            row['state_label'] = STATES.get(row['state_code'], row['state_code'])
            if row['provider'] == 'luma':
                row['source_id'] = str(UUID(row['source_id']))
                row['reference'] = row['source_id']
                row['provider_label'] = 'Luma'
                row['detail_url'] = self._url('simulator_deposit_luma', row['source_id'])
            else:
                row['provider_label'] = 'NowPayments'
                row['reference'] = row['reference'] or f"Depósito #{row['source_id']}"
                row['detail_url'] = self._url('simulator_deposit_change', row['source_id'])
            row['ledger_url'] = (self._url('simulator_wallettransaction_change', row['entry_id'])
                                 if row['entry_id'] and request.user.has_perm('simulator.view_wallettransaction') else '')
        params = request.GET.copy()
        params.pop('p', None)
        context = {
            **self._context(request, 'Depósitos — todos los proveedores'),
            **(extra_context or {}), 'page_obj': page,
            'provider': provider, 'state': state, 'search': search,
            'states': STATES.items(), 'luma_allowed': luma_allowed,
            'page_query': params.urlencode(),
        }
        return TemplateResponse(request, 'admin/simulator/deposit/overview.html', context)

    def luma_deposit_view(self, request, quote_id):
        if not self.has_view_or_change_permission(request) or not can_view_luma(request.user):
            raise PermissionDenied
        if request.method != 'GET':
            return HttpResponseNotAllowed(['GET'])
        quote = get_object_or_404(LumaQuote.objects.select_related('user', 'wallet_transaction'), pk=quote_id)
        context = {
            **self._context(request, 'Depósito Luma'), 'quote': quote,
            'state_label': LUMA_STATES.get(quote.status, quote.status),
            'ledger_url': (self._url('simulator_wallettransaction_change', quote.wallet_transaction_id)
                           if quote.wallet_transaction_id and request.user.has_perm('simulator.view_wallettransaction') else ''),
        }
        return TemplateResponse(request, 'admin/simulator/deposit/luma_detail.html', context)
