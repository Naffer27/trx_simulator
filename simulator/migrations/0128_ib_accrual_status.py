"""IB fractional receipts only add a display choice to the migration state."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("simulator", "0127_customer_opening")]
    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.AlterField(
                    model_name="ibcommissionobligation",
                    name="status",
                    field=models.CharField(
                        choices=[
                            ("ACCRUED", "Fracción acumulada"),
                            ("PENDING", "Pending"),
                            ("APPROVED", "Approved"),
                            ("CREDITED", "Credited"),
                            ("CANCELLED", "Cancelled"),
                            ("REVERSED", "Reversed"),
                        ],
                        db_index=True, default="PENDING", max_length=10,
                    ),
                ),
            ],
        ),
    ]
