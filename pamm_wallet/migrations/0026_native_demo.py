from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("pamm_wallet", "0025_movement_participation")]
    operations = [migrations.AddField(model_name="pool", name="trading_account",
                  field=models.OneToOneField(to="simulator.tradingaccount", null=True, editable=False,
                  related_name="pamm_master_pool", on_delete=models.PROTECT))]
