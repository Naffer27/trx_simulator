"""Additive Lumayra integration. No changes to existing provider deposits."""
import uuid
from django.conf import settings
from django.db import models

class LumaQuote(models.Model):
    id = models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    customer_profile = models.JSONField(default=dict, blank=True, editable=False)
    confirmation_email_status = models.CharField(max_length=12, blank=True, default='', editable=False)
    confirmation_email_to = models.EmailField(blank=True, editable=False)
    confirmation_email_sent_at = models.DateTimeField(null=True, blank=True, editable=False)
    unique_amount = models.DecimalField(max_digits=18,decimal_places=6,null=True,blank=True,unique=True,editable=False)
    ROUTES = (
        ('USDT_TRC20', 'USDT · TRON (TRC20)'),
        ('USDT_ERC20', 'USDT · Ethereum (ERC-20)'),
        ('USDC_ERC20', 'USDC · Ethereum (ERC-20)'),
    )
    network = models.CharField(max_length=16, choices=ROUTES, db_default='USDT_TRC20', default='USDT_TRC20')
    @property
    def currency(self):
        return self.network.split('_', 1)[0]

    gross_usdt = models.DecimalField(max_digits=18,decimal_places=6)
    fee_usdt = models.DecimalField(max_digits=18,decimal_places=6)
    net_usdt = models.DecimalField(max_digits=18,decimal_places=6)
    usd_per_usdt = models.DecimalField(max_digits=18,decimal_places=8)
    credit_usd = models.DecimalField(max_digits=18,decimal_places=2)
    project_slug = models.CharField(max_length=80)
    customer_ref = models.CharField(max_length=100)
    intent_token = models.CharField(max_length=100,null=True,unique=True)
    pay_url = models.URLField(max_length=500,blank=True)
    status = models.CharField(max_length=20,default='QUOTED')
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    credited_at = models.DateTimeField(null=True)
    event_id = models.CharField(max_length=200,null=True,unique=True)
    tx_hash = models.CharField(max_length=64,null=True,unique=True)
    receipt_digest = models.CharField(max_length=64,blank=True)
    wallet_transaction = models.OneToOneField('WalletTransaction',null=True,on_delete=models.PROTECT)
    class Meta:
        constraints=[models.CheckConstraint(condition=models.Q(gross_usdt__gt=0,net_usdt__gt=0,fee_usdt__gte=0,usd_per_usdt__gt=0,credit_usd__gt=0),name='luma_quote_positive')]

from .luma_controls import LumaPolicy, LumaCase  # noqa: F401, E402
