"""Private paper ledger. No foreign keys to trading, cash or payment tables."""
from django.db import models as m


def amount(default=0):
    return m.DecimalField(max_digits=26, decimal_places=8, default=default, null=default is None)


class Paper(m.Model):
    class Meta:
        abstract = True
        default_permissions = ()


class CopyControl(Paper):
    enabled = m.BooleanField(default=True)
    fee_cap = m.PositiveSmallIntegerField(default=30)
    lot_cap = amount(1)
    leverage = m.PositiveSmallIntegerField(default=100)
    heartbeat = m.DateTimeField(null=True)
    faults = m.PositiveIntegerField(default=0)


class CopySource(Paper):
    owner = m.PositiveBigIntegerField(db_index=True)
    account = m.PositiveBigIntegerField(unique=True)
    alias = m.CharField(max_length=38, unique=True)
    style = m.CharField(max_length=32)
    fee = m.PositiveSmallIntegerField()
    state = m.CharField(max_length=12, default="review")
    version = m.PositiveIntegerField(default=1)
    since = m.DateTimeField(auto_now_add=True)

    class Meta(Paper.Meta):
        verbose_name = "Centro de Copy Trading · DEMO"
        verbose_name_plural = verbose_name


class CopyBook(Paper):
    owner = m.PositiveBigIntegerField(unique=True)
    initial = amount()
    balance = amount()
    limit = m.PositiveSmallIntegerField()
    leverage = m.PositiveSmallIntegerField()
    halted = m.BooleanField(default=False)
    opened = m.DateTimeField(auto_now_add=True)


class CopyLink(Paper):
    book = m.ForeignKey(CopyBook, on_delete=m.PROTECT)
    source = m.ForeignKey(CopySource, on_delete=m.PROTECT)
    accepted = m.PositiveIntegerField()
    rate = m.PositiveSmallIntegerField()
    sizes = m.JSONField()
    since = m.DateTimeField()
    active = m.BooleanField(default=True)
    gross = amount()
    peak = amount()
    fees = amount()

    class Meta(Paper.Meta):
        unique_together = (("book", "source"),)


class CopyLeg(Paper):
    link = m.ForeignKey(CopyLink, on_delete=m.PROTECT)
    origin = m.PositiveBigIntegerField()
    position = m.PositiveBigIntegerField(null=True)
    symbol = m.CharField(max_length=12)
    side = m.CharField(max_length=4)
    sent = m.DateTimeField()
    received = m.DateTimeField(auto_now_add=True)
    source_qty = amount()
    source_price = amount()
    lots = amount()
    remaining = amount()
    entry = amount()
    contract = amount()
    step = amount()
    leverage = m.PositiveIntegerField(default=1)
    stop = amount(None)
    target = amount(None)
    net = amount()
    state = m.CharField(max_length=12, db_index=True)
    reason = m.CharField(max_length=128, blank=True)
    closing = m.BooleanField(default=False)
    detached = m.BooleanField(default=False)

    class Meta(Paper.Meta):
        unique_together = (("link", "origin"),)


class CopyRecord(Paper):
    when = m.DateTimeField(auto_now_add=True)
    actor = m.PositiveBigIntegerField(default=0)
    source = m.PositiveBigIntegerField(default=0, db_index=True)
    book = m.PositiveBigIntegerField(default=0, db_index=True)
    leg = m.PositiveBigIntegerField(default=0)
    action = m.CharField(max_length=42)
    detail = m.CharField(max_length=360, blank=True)
    qty = amount()
    price = amount()
    result = amount()
    commission = amount()
