from django.db import migrations, models
class Migration(migrations.Migration):
 dependencies=[('simulator','0103_luma_quotes')]
 operations=[migrations.AlterField(model_name='lumaquote',name='expires_at',field=models.DateTimeField(null=True,blank=True))]
