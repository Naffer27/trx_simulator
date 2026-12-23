from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("pamm_wallet", "0024_position_protection")]
    operations = [migrations.AddField(model_name="movement", name="participation",
                                      field=models.JSONField(null=True, editable=False))]
