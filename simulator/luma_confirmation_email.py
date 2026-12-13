"""Persistent confirmation outbox. Never changes balances or financial states.

Claim before SMTP to prevent concurrent/duplicate delivery. A transport failure
or interrupted SENDING state requires operator review: blindly retrying an
ambiguous SMTP acceptance could deliver duplicate mail. Historical rows remain
blank and are never automatically mailed.
"""
import logging
from email.utils import parseaddr, formataddr
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import timezone
from .luma_models import LumaQuote

logger = logging.getLogger(__name__)


def confirmation_content(q):
    context = {
        'username': q.user.get_username(),
        'amount': format(q.credit_usd, '.2f'),
        'route': q.get_network_display(),
        'gross': format(q.gross_usdt, '.6f'),
        'reference': str(q.pk),
        'date': q.credited_at.strftime('%d/%m/%Y %H:%M UTC'),
        'accounts_url': 'https://moneybrokersglobal.com/accounts/',
    }
    subject = 'Money Broker | Depósito confirmado'
    text = (f"Hola {context['username']},\n\n"
            f"Tu depósito ha sido confirmado. Hemos acreditado ${context['amount']} USD en tu cartera Money.\n"
            f"Recibido: {context['gross']} {context['route']}.\n"
            f"Fecha: {context['date']}\nReferencia: {context['reference']}\n\n"
            f"Entra en Mis cuentas para consultar tu saldo y transferirlo a la cuenta que elijas.\n"
            f"{context['accounts_url']}\n\nGracias por confiar en Money Broker.\n"
            "¿Necesitas ayuda? soporte@moneybrokersglobal.com")
    return subject, text, render_to_string('simulator/emails/luma_deposit_confirmed.html', context)


def send_pending_confirmations(limit=50):
    sent = review = 0
    ids = list(LumaQuote.objects.filter(status='CREDITED', confirmation_email_status='PENDING')
               .order_by('credited_at').values_list('pk', flat=True)[:limit])
    for pk in ids:
        q = LumaQuote.objects.select_related('user').get(pk=pk)
        try:
            subject, text, html = confirmation_content(q)
        except Exception:
            logger.exception('Cannot render deposit confirmation quote=%s', pk)
            continue  # Nothing handed to SMTP; a later pass may render safely.
        claimed = LumaQuote.objects.filter(pk=pk, status='CREDITED', confirmation_email_status='PENDING').update(confirmation_email_status='SENDING')
        if not claimed:
            continue
        try:
            sender = formataddr(('Money Broker', parseaddr(settings.DEFAULT_FROM_EMAIL)[1]))
            mail = EmailMultiAlternatives(subject, text, sender,
                [q.confirmation_email_to], reply_to=['soporte@moneybrokersglobal.com'],
                headers={'Message-ID': f'<deposit-{q.pk}@moneybrokersglobal.com>'})
            mail.attach_alternative(html, 'text/html')
            if mail.send(fail_silently=False) != 1:
                raise RuntimeError('SMTP did not confirm delivery acceptance')
        except Exception:
            LumaQuote.objects.filter(pk=pk, confirmation_email_status='SENDING').update(confirmation_email_status='REVIEW')
            logger.exception('Deposit confirmation requires review quote=%s', pk)
            review += 1
        else:
            LumaQuote.objects.filter(pk=pk, confirmation_email_status='SENDING').update(
                confirmation_email_status='SENT', confirmation_email_sent_at=timezone.now())
            sent += 1
    return {'sent': sent, 'review': review}
