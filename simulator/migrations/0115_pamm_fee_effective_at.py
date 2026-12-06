from django.conf import settings
from django.db import migrations, models
from django.utils import timezone


def preserve_publication_time(apps, schema_editor):
    rate = apps.get_model("simulator", "PammSuccessFee")
    rate.objects.using(schema_editor.connection.alias).update(effective_at=models.F("published_at"))


class Migration(migrations.Migration):
    dependencies = [("simulator", "0114_alter_brokerledger_revenue_type")]
    operations = [
        migrations.AddField("pammsuccessfee", "effective_at", models.DateTimeField(null=True)),
        migrations.AddField("pammsuccessfee", "withdrawn_at", models.DateTimeField(null=True, editable=False)),
        migrations.AddField("pammsuccessfee", "withdrawn_by", models.ForeignKey(
            settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")),
        migrations.RunPython(preserve_publication_time, migrations.RunPython.noop),
        migrations.AlterField("pammsuccessfee", "effective_at", models.DateTimeField(default=timezone.now)),
    ]
