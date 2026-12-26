"""Manual Luma adapter: creates reservations only, polls chain-proven settlement."""
import hashlib
import os
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse
import requests
from django.conf import settings
from django.utils import timezone
from .payout_providers import (ProviderError, ProviderAuthError, ProviderResponseError,
    ProviderTimeoutError, PayoutSubmissionResult, PayoutLookupResult, PayoutLookupOutcome)


class LumaManualAdapter:
    provider_name='luma_manual'
    capabilities={'supports_external_idempotency': True, 'supports_lookup_by_provider_reference': True,
        'supports_lookup_by_provider_request_id': True, 'supports_lookup_by_batch': False, 'supports_webhooks': False}

    def estimate(self, amount_usd, asset):
        amount=Decimal(str(amount_usd))
        if asset.lower() != 'usdttrc20' or not amount.is_finite() or amount <= 0:
            raise ProviderError('El ensayo admite únicamente USDT TRC20.')
        if Decimal(str(getattr(settings,'LUMA_USD_PER_USDT','0'))) != Decimal('1'):
            raise ProviderError('El retiro requiere la cotización interna acordada 1:1.')
        return amount

    def _connection(self):
        base=getattr(settings,'LUMA_API_BASE','').rstrip('/')
        key=getattr(settings,'LUMA_API_KEY','')
        if urlparse(base).scheme!='https' or not key:
            raise ProviderAuthError('Luma no está configurada; no se realizó ninguna solicitud.')
        return base, {'Authorization':'Bearer '+key}

    def _payload(self, attempt):
        w=attempt.withdrawal_request
        from .luma_pilot import allowed
        from .luma_controls import permits
        if not allowed(w.user) or not permits(w.amount_usd,'withdraw'):
            raise ProviderAuthError('Retiro fuera del ensayo habilitado; no se envió.')
        if w.net_amount is None or w.net_amount != attempt.provider_amount:
            raise ProviderAuthError('El neto no coincide con el importe reservado; no se envió.')
        self.estimate(w.net_amount,attempt.requested_asset)
        return dict(id='money-withdrawal-'+str(w.pk), customer_id='money-user:'+str(w.user_id),
            gross=str(w.amount_usd), broker_fee=str(w.amount_usd-w.net_amount), net=str(w.net_amount),
            destination=attempt.destination_address, currency='USDT', network='USDT_TRC20')

    def _validate(self, data, expected):
        if not isinstance(data,dict): raise ProviderResponseError('Respuesta Luma inválida.')
        try:
            for k in ('id','customer_id','destination','currency','network'):
                if data[k]!=expected[k]: raise ValueError()
            for k in ('gross','broker_fee','net'):
                if Decimal(str(data[k]))!=Decimal(expected[k]): raise ValueError()
            fee, retained=Decimal(str(data['luma_fee'])),Decimal(str(data['merchant_retained']))
            if (not fee.is_finite() or not retained.is_finite() or fee<0 or retained<0
                    or fee+retained!=Decimal(expected['broker_fee'])): raise ValueError()
        except (KeyError,TypeError,ValueError,InvalidOperation):
            raise ProviderResponseError('La respuesta no coincide con el retiro; conservar reserva.') from None
        return data

    def create_payout(self, attempt, *, callback_url=''):
        payload=self._payload(attempt);base,headers=self._connection()
        headers['Idempotency-Key']=payload['id']
        headers['X-Money-Reservation']='1'
        try:
            response=requests.post(base+'/api/v1/withdrawals/',json=payload,headers=headers,
                                   timeout=15,allow_redirects=False)
            # Even a rejection after POST is reconciled; never guess whether it reserved funds.
            if response.status_code not in (200,201): raise ProviderResponseError('Luma no confirmó la reserva; requiere conciliación.')
            data=self._validate(response.json(),payload)
        except requests.RequestException:
            raise ProviderTimeoutError('Resultado desconocido; no repetir con otro identificador.') from None
        except ValueError:
            raise ProviderResponseError('Respuesta Luma ilegible; conservar reserva.') from None
        return PayoutSubmissionResult(True,payload['id'],'',Decimal(payload['net']),data['status'])

    def lookup_payout(self, attempt):
        try:
            # Existing payouts must reconcile even after the pilot is disabled.
            w=attempt.withdrawal_request
            expected=dict(id='money-withdrawal-'+str(w.pk),customer_id='money-user:'+str(w.user_id),
                gross=str(w.amount_usd),broker_fee=str(w.amount_usd-w.net_amount),net=str(w.net_amount),
                destination=attempt.destination_address,currency='USDT',network='USDT_TRC20')
            if any(ref and ref != expected['id'] for ref in
                   (getattr(attempt,'provider_reference',''), getattr(w,'np_payout_id',''))):
                return PayoutLookupResult(PayoutLookupOutcome.AMBIGUOUS)
            base,headers=self._connection()
            response=requests.get(base+'/api/v1/withdrawals/'+expected['id']+'/',headers=headers,timeout=15,allow_redirects=False)
            if response.status_code==404:
                from .luma_controls import report
                report(f'RET-{w.pk}','Referencia sin confirmación. No reenviar ni devolver sin comprobante.')
                return PayoutLookupResult(PayoutLookupOutcome.NOT_FOUND)
            if response.status_code!=200: return PayoutLookupResult(PayoutLookupOutcome.UNAVAILABLE)
            body=response.json()
            if isinstance(body,dict) and body.get('status')=='NOT_RESERVED':
                # A 404, 422 or bare negative response is NEVER proof of no reservation.
                if (all(body.get(k)==expected[k] for k in ('id','customer_id','destination','currency','network'))
                        and all(Decimal(str(body[k]))==Decimal(expected[k]) for k in ('gross','broker_fee','net'))
                        and body.get('safe_refund') is True and body.get('chain_verified') is False
                        and body.get('tx_hash')==''):
                    return PayoutLookupResult(PayoutLookupOutcome.FOUND_FAILED,expected['id'],'','NOT_RESERVED',body)
                return PayoutLookupResult(PayoutLookupOutcome.AMBIGUOUS)
            data=self._validate(body,expected)
            status=data['status']; outcome=PayoutLookupOutcome.AMBIGUOUS
            if (status in ('REQUESTED','UNDER_REVIEW','APPROVED','PROCESSING')
                    and data.get('safe_refund') is False and data.get('chain_verified') is False
                    and data.get('tx_hash')==''):
                outcome=PayoutLookupOutcome.FOUND_PROCESSING
            elif (status=='COMPLETED' and data.get('chain_verified') is True and data.get('safe_refund') is False
                  and re.fullmatch(r'[0-9a-f]{64}',data.get('tx_hash',''))):
                outcome=PayoutLookupOutcome.FOUND_COMPLETED
            elif (status in ('REJECTED','FAILED','CANCELED') and data.get('safe_refund') is True
                  and data.get('chain_verified') is False and data.get('tx_hash')==''):
                outcome=PayoutLookupOutcome.FOUND_FAILED
            return PayoutLookupResult(outcome,expected['id'],'',status,
                {**data,'amount':data['net'],'hash':data.get('tx_hash','')})
        except (requests.RequestException,ProviderError,ValueError,KeyError,TypeError,InvalidOperation):
            return PayoutLookupResult(PayoutLookupOutcome.AMBIGUOUS)


def record_luma_cost(attempt, receipt):
    """Called inside the same completion transaction as Money's fee revenue."""
    from .models import ProviderCostRecord
    from .provider_cost_economics import record_provider_cost_revenue
    if attempt.provider!='luma_manual': return
    if not receipt or receipt.get('chain_verified') is not True:
        raise ProviderResponseError('Falta el comprobante contable Luma.')
    value=Decimal(receipt['luma_fee'])
    fingerprint=hashlib.sha256(('luma-withdrawal-fee:'+str(attempt.withdrawal_request_id)).encode()).hexdigest()
    record,created=ProviderCostRecord.objects.get_or_create(cost_fingerprint=fingerprint,defaults=dict(
        provider='luma_manual',operation_type='WITHDRAWAL',cost_type='PROVIDER_SERVICE',
        provider_reference=receipt['id'],amount=value,currency='USDT',usd_value=value.quantize(Decimal('.01')),
        quality='ACTUAL',is_final=True,occurred_at=timezone.now(),
        meta={'withdrawal_id':attempt.withdrawal_request_id,'tx_hash':receipt['tx_hash'],
              'contract_usd_per_usdt':'1','source':'Luma confirmed manual payout'}))
    if record.amount!=value: raise ProviderResponseError('La comisión Luma cambió; revisar.')
    if created: record_provider_cost_revenue(record)
