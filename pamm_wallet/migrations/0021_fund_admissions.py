from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("pamm_wallet", "0020_fund_listing")]
    operations = [
        migrations.AddField(model_name="fundlisting", name="approval_required",
                            field=models.BooleanField(default=False)),
        migrations.AlterField(model_name="fundlisting", name="approval_required",
                              field=models.BooleanField(default=True)),
        migrations.CreateModel(name="FundAccessRequest", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("attempt", models.PositiveIntegerField(default=1)),
            ("status", models.CharField(choices=[("pending", "Pendiente"), ("approved", "Aceptada"),
                                                 ("rejected", "Rechazada")], default="pending", max_length=12)),
            ("requested_at", models.DateTimeField(auto_now_add=True)), ("decided_at", models.DateTimeField(null=True)),
            ("decided_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
            ("pool", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="access_requests", to="pamm_wallet.pool")),
            ("wallet", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="simulator.wallet")),
        ], options={"constraints": [
            models.UniqueConstraint(fields=("pool", "wallet", "attempt"), name="unique_pamm_admission_attempt"),
            models.UniqueConstraint(condition=models.Q(status="pending"), fields=("pool", "wallet"), name="one_pending_pamm_admission"),
        ]}),
    ]
