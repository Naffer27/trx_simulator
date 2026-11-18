from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [('simulator', '0106_deposit_confirmation_profile')]
    operations = [migrations.AddField(model_name=model, name='execution_terms',
                  field=models.JSONField(null=True, blank=True, editable=False))
                  for model in ('position', 'trade')]
