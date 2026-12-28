from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("simulator", "0139_aml_center")]
    operations = [
        migrations.CreateModel(
            name="PartnerPolicyVersion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("actor_id", models.PositiveBigIntegerField()),
                ("reason", models.CharField(max_length=220)),
                ("summary", models.CharField(max_length=240)),
                ("config", models.JSONField()),
            ],
            options={"default_permissions": ()},
        ),
    ]
