from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("pamm_wallet", "0021_fund_admissions")]
    operations = [
        migrations.AddField("pool", "retired_at", models.DateTimeField(null=True, editable=False)),
    ]
