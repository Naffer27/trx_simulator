import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("simulator", "0137_identity")]
    operations = [
        migrations.CreateModel(
            name="ResidenceFollowUp",
            fields=[
                ("proof", models.OneToOneField(db_constraint=False,
                    on_delete=django.db.models.deletion.CASCADE, primary_key=True,
                    related_name="followup", serialize=False, to="simulator.residenceproof")),
                ("country", models.CharField(max_length=100)),
                ("audience", models.CharField(blank=True, max_length=64)),
                ("event", models.CharField(blank=True, max_length=12)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("due_at", models.DateTimeField(db_index=True, null=True)),
            ],
            options={"default_permissions": ()},
        ),
    ]
