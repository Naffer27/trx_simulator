"""Separate due diligence records. No accounting or trading state lives here."""
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

USER = settings.AUTH_USER_MODEL


class CountryRule(models.Model):
    code = models.CharField("País", unique=True, max_length=2)
    min_age = models.PositiveSmallIntegerField(
        "Edad mínima", null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(120)])
    restricted = models.BooleanField("Jurisdicción restringida", default=False)
    enforce = models.BooleanField(
        "Aplicar a nuevas entradas reales", default=False,
        help_text="Solo para país identificado. Limita nuevas altas reales, depósitos y fondeo. "
                  "Se conservan registro, demo, salida de fondos y posiciones existentes.")
    reference = models.CharField("Referencia de la política aprobada", max_length=120)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "regla territorial"
        verbose_name_plural = "reglas de país y edad"

    def __str__(self):
        return self.code


class DueDiligence(models.Model):
    """Each declaration is immutable. Review state is separate from identity approval."""
    class State(models.TextChoices):
        NEW = "new", "Por revisar"
        REVIEW = "review", "Revisión reforzada"
        UPDATE = "update", "Actualización solicitada"
        DONE = "done", "Revisada"

    class Risk(models.TextChoices):
        LOW = "low", "Bajo"
        MEDIUM = "medium", "Medio"
        HIGH = "high", "Alto"

    class Result(models.TextChoices):
        PENDING = "pending", "Sin comprobar"
        NEGATIVE = "negative", "Sin coincidencias documentadas"
        POSSIBLE = "possible", "Posible coincidencia"
        MATCH = "match", "Coincidencia confirmada"

    profile = models.ForeignKey("simulator.KYCProfile", on_delete=models.PROTECT, related_name="declarations")
    country = models.CharField("País", max_length=2)
    data = models.BinaryField(editable=False)
    expires = models.DateField("Vencimiento del documento", null=True)
    submitted_at = models.DateTimeField("Envío", auto_now_add=True)
    state = models.CharField("Estado", max_length=10, choices=State.choices, default=State.NEW)
    risk = models.CharField("Riesgo", max_length=10, choices=Risk.choices, blank=True)
    pep = models.CharField("PEP", max_length=12, choices=Result.choices, default=Result.PENDING)
    sanctions = models.CharField("Sanciones", max_length=12, choices=Result.choices, default=Result.PENDING)
    reviewer = models.ForeignKey(USER, null=True, on_delete=models.PROTECT, related_name="+")
    reviewed_at = models.DateTimeField(null=True)
    next_check = models.DateField("Próxima revisión", null=True)
    revision = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "expediente de cumplimiento"
        verbose_name_plural = "expedientes de cumplimiento"
        ordering = ["-id"]

    def __str__(self):
        return f"Expediente #{self.pk}"


class ComplianceAlert(models.Model):
    class State(models.TextChoices):
        NEW = "new", "Abierta"
        CHECK = "check", "En investigación"
        ESCALATE = "escalate", "Escalada"
        CLOSED = "closed", "Resuelta"

    class Rule(models.TextChoices):
        FLOW = "flow", "Retiro solicitado tras depósito"
        REPEATED = "repeated", "Frecuencia de movimientos"
        VOLUME = "volume", "Volumen acumulado"
        SPLIT = "split", "Posible fraccionamiento"
        DEVIATION = "deviation", "Variación frente al historial"
        PEP = "pep", "Revisión de declaración PEP"
        MATCH = "match", "Revisión de coincidencia"
        COUNTRY = "country", "Revisión territorial"
        AGE = "age", "Revisión de edad"
        EXPIRING = "expiring", "Documento próximo a vencer"
        EXPIRED = "expired", "Documento vencido"
        REVIEW = "review", "Revisión periódica pendiente"
        MISSING = "missing", "Faltan datos de cumplimiento"

    user = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    rule = models.CharField("Señal", choices=Rule.choices, max_length=12)
    source = models.CharField(max_length=100)
    created_at = models.DateTimeField("Detección", auto_now_add=True)
    state = models.CharField("Estado", choices=State.choices, max_length=12, default=State.NEW)
    reviewer = models.ForeignKey(USER, on_delete=models.PROTECT, null=True, related_name="+")
    revision = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "alerta de cumplimiento"
        verbose_name_plural = "alertas de cumplimiento"
        ordering = ["-id"]
        constraints = [models.UniqueConstraint(fields=["user", "rule", "source"], name="aml_event_once")]

    def __str__(self):
        return f"Alerta #{self.pk}"


class ComplianceEntry(models.Model):
    """Private, append-only via the application. Free text is always sealed."""
    review = models.ForeignKey(DueDiligence, null=True, related_name="entries", on_delete=models.PROTECT)
    alert = models.ForeignKey(ComplianceAlert, null=True, related_name="entries", on_delete=models.PROTECT)
    author = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    record = models.BinaryField(editable=False)

    class Meta:
        default_permissions = ()
        constraints = [models.CheckConstraint(
            condition=(models.Q(review__isnull=False, alert__isnull=True) |
                       models.Q(review__isnull=True, alert__isnull=False)), name="aml_single_parent")]


class ComplianceRun(models.Model):
    """Durable watermark, exclusively for the local monitor."""
    last_success = models.DateTimeField(null=True)
    class Meta:
        default_permissions = ()


class AMLSource(models.Model):
    """Versioned, independently approved offline catalogue. No network or inferred jurisdiction."""
    kind = models.CharField(max_length=10, choices=[("pep", "PEP"), ("sanctions", "Sanciones")])
    authority = models.CharField(max_length=80)
    version = models.CharField(max_length=60)
    issued = models.DateField()
    valid_until = models.DateField()
    digest = models.CharField(max_length=64, unique=True)
    records = models.PositiveIntegerField()
    payload = models.BinaryField()
    author_id = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True)
    approver_id = models.PositiveBigIntegerField(null=True)
    approved = models.DateTimeField(null=True)

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=("kind", "authority", "version"), name="aml_version_once"),
            models.CheckConstraint(condition=~models.Q(author_id=models.F("approver_id")),
                                   name="aml_distinct_publisher"),
        ]


class AMLCheck(models.Model):
    """Immutable result. A binding changes when the identity, sources or review cycle change."""
    review_id = models.PositiveBigIntegerField(db_index=True)
    binding = models.CharField(max_length=64)
    fingerprint = models.CharField(max_length=64)
    created = models.DateTimeField(auto_now_add=True)
    complete = models.BooleanField()
    candidate = models.BooleanField()
    evidence = models.BinaryField()

    class Meta:
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("review_id", "binding"), name="aml_check_once")]


class AMLProposal(models.Model):
    review_id = models.PositiveBigIntegerField(db_index=True)
    revision = models.PositiveIntegerField()
    author_id = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True)
    check_id = models.PositiveBigIntegerField()
    payload = models.BinaryField()
    status = models.CharField(max_length=12, default="pending")
    signer_id = models.PositiveBigIntegerField(null=True)
    decided = models.DateTimeField(null=True)

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=("review_id", "revision"), name="aml_proposal_once"),
            models.CheckConstraint(condition=~models.Q(author_id=models.F("signer_id")),
                                   name="aml_distinct_signer"),
        ]


class MonitorPolicy(models.Model):
    """Append-only proposals. Only countersigned versions take effect."""
    base = models.PositiveBigIntegerField(default=0)
    parameters = models.JSONField()
    proposed_by = models.PositiveBigIntegerField()
    proposed_at = models.DateTimeField(auto_now_add=True)
    approved_by = models.PositiveBigIntegerField(null=True)
    effective = models.DateTimeField(null=True, db_index=True)
    restored_from = models.PositiveBigIntegerField(null=True)

    class Meta:
        default_permissions = ()


class MonitorCycle(models.Model):
    started = models.DateTimeField(db_index=True)
    finished = models.DateTimeField(null=True)
    complete = models.BooleanField(default=False)
    stages = models.JSONField(default=dict)
    version = models.PositiveBigIntegerField(default=0)
    created_count = models.PositiveIntegerField(default=0)
    reopened = models.PositiveIntegerField(default=0)
    updated = models.PositiveIntegerField(default=0)

    class Meta:
        default_permissions = ()


class MonitorEvidence(models.Model):
    """Immutable link to the triggering posting. Never copies payment addresses."""
    alert = models.ForeignKey(ComplianceAlert, on_delete=models.PROTECT,
                              db_constraint=False, related_name="observations")
    posting = models.PositiveBigIntegerField()
    first = models.PositiveBigIntegerField()
    occurred = models.DateTimeField()
    detected = models.DateTimeField(auto_now_add=True)
    version = models.PositiveBigIntegerField()
    amount = models.DecimalField(max_digits=30, decimal_places=2)
    number = models.PositiveIntegerField()
    priority = models.PositiveSmallIntegerField()
    due = models.DateTimeField()
    action = models.CharField(max_length=12)
    parameters = models.JSONField()

    class Meta:
        default_permissions = ()
        unique_together = (("alert", "posting"),)
        indexes = [models.Index(fields=["alert","-occurred","-posting"], name="mb34_recent")]


# Point 35. Standalone tables. No relationship can cascade to a customer,
# ledger, order, KYC or legacy country rule.
class GeoPolicy(models.Model):
    code = models.CharField(max_length=2, db_index=True)
    minimum = models.PositiveSmallIntegerField(null=True)
    channels = models.JSONField()
    reference = models.CharField(max_length=150)
    until = models.DateField(null=True)
    base = models.PositiveBigIntegerField(default=0)
    restored = models.PositiveBigIntegerField(null=True)
    author = models.PositiveBigIntegerField()
    proposed = models.DateTimeField(auto_now_add=True)
    reviewer = models.PositiveBigIntegerField(null=True)
    decided = models.DateTimeField(null=True)
    comment = models.CharField(max_length=180, blank=True)
    published = models.DateTimeField(null=True, db_index=True)

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=("code", "base"), condition=models.Q(published__isnull=False),
                                    name="geo_one_approved_successor"),
            models.CheckConstraint(condition=~models.Q(author=models.F("reviewer")), name="geo_distinct_signers"),
        ]


class GeoDeclaration(models.Model):
    subject = models.PositiveBigIntegerField(db_index=True)
    code = models.CharField(max_length=2)
    encrypted = models.BinaryField()
    created = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        default_permissions = ()


class GeoObservation(models.Model):
    fingerprint = models.CharField(max_length=64, unique=True)
    subject = models.PositiveBigIntegerField(db_index=True)
    channel = models.CharField(max_length=24)
    origin = models.CharField(max_length=32)
    code = models.CharField(max_length=2, blank=True)
    source = models.CharField(max_length=24)
    reason = models.CharField(max_length=32)
    result = models.CharField(max_length=12)
    version = models.PositiveBigIntegerField()
    occurred = models.DateTimeField()
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    state = models.CharField(max_length=12, db_index=True, default="open")
    revision = models.PositiveIntegerField(default=0)
    assigned = models.PositiveBigIntegerField(null=True)

    class Meta:
        default_permissions = ()


class GeoReview(models.Model):
    observation = models.PositiveBigIntegerField(db_index=True)
    actor = models.PositiveBigIntegerField()
    decision = models.CharField(max_length=12)
    reason = models.CharField(max_length=200)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()


class GeoCycle(models.Model):
    started = models.DateTimeField()
    finished = models.DateTimeField(null=True)
    result = models.CharField(max_length=12)
    count = models.PositiveIntegerField(default=0)

    class Meta:
        default_permissions = ()
