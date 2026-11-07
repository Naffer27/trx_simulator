"""Visual presentation only: preserves recipients, amounts, tokens and text."""
import re
from email.utils import formataddr, parseaddr
from urllib.parse import urlsplit
from django.conf import settings
from django.template.loader import render_to_string
from django.utils.html import urlize
from django.utils.safestring import mark_safe


def branded_sender(value=None):
    return formataddr(('Money Broker', parseaddr(value or settings.DEFAULT_FROM_EMAIL)[1]))


def branded_subject(subject):
    subject = subject.replace('TRX Simulator', 'Money Broker')
    return subject if 'Money Broker' in subject else 'Money Broker | ' + subject


def branded_text(message):
    return re.sub(r'(?m)^— TRX Simulator$', '— Money Broker', message)


def notification_html(subject, message):
    title = re.sub(r'\s*[—|–-]\s*Money Broker$','',subject)
    title = re.sub(r'^Money Broker\s*[—|–-]\s*','',title)
    blocks=[]
    for paragraph in message.split('\n\n'):
        if not paragraph.strip():continue
        if paragraph.strip() in ('— Money Broker','— TRX Simulator'):continue
        code=re.fullmatch(r'\s*Código:\s*(\d{4,8})\s*',paragraph)
        html = mark_safe(urlize(paragraph, autoescape=True).replace('<a ', '<a style="color:#52637b;text-decoration:underline;word-break:break-word;" '))
        blocks.append({'kind':'code' if code else 'text','value':code.group(1) if code else paragraph,'html':html})
    lower=subject.lower()
    category='TU CUENTA';label='Ver mi cuenta'
    if any(word in lower for word in ('código','verifica','contraseña','password')):
        category='SEGURIDAD';label='Verificar mi correo'
    elif 'retiro' in lower:category='RETIROS'
    elif 'depósito' in lower:category='DEPÓSITOS'
    elif 'kyc' in lower or 'identidad' in lower:category='VERIFICACIÓN DE IDENTIDAD'
    elif 'ticket' in lower or 'soporte' in lower:category='ATENCIÓN AL CLIENTE'
    elif 'challenge' in lower:category='TU CHALLENGE'
    # Only promote an existing first-party HTTPS link to a button. All original
    # text/links remain in the body; no token or URL is generated or modified.
    action=''
    trusted={'moneybrokersglobal.com','www.moneybrokersglobal.com'}
    for candidate in re.findall(r'https://[^\s<>]+',message):
        candidate=candidate.rstrip('.,;)')
        try:
            parsed=urlsplit(candidate)
            valid=parsed.hostname in trusted and not parsed.username and not parsed.password and parsed.port in (None,443)
        except ValueError:
            valid=False
        if valid:
            action=candidate;break
    return render_to_string('simulator/emails/notification.html',{
        'title':title,'category':category,'blocks':blocks,'action_url':action,'action_label':label})
