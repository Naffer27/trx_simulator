from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("pamm_config", "0001_initial"),
        ("simulator", "0019_wallet_system"),
    ]

    operations = [
        migrations.CreateModel(
            name="WalletPracticeDeposit",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("ledger_user", models.CharField(max_length=150)),
                ("entry_id", models.PositiveBigIntegerField(unique=True)),
                ("amount_usd", models.DecimalField(decimal_places=2, max_digits=18)),
                ("credited_at", models.DateTimeField()),
                ("wallet", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                    related_name="practice_deposits", to="simulator.wallet")),
            ],
            options={"ordering": ("-credited_at", "-pk")},
        ),
    ]
