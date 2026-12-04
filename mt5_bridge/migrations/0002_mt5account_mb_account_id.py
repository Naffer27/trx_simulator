from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("mt5_bridge", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="mt5account",
            name="mb_account_id",
            field=models.PositiveIntegerField(
                blank=True, null=True, unique=True,
                help_text="ID de la cuenta MB vinculada (vacio si es una cuenta MT5 suelta)",
            ),
        ),
    ]
