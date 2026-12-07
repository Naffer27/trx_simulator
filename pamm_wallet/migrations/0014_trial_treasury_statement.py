import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('pamm_wallet', '0013_watermark_rule'),
    ]

    operations = [
        migrations.CreateModel(
            name='TreasuryStatement',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('source', models.CharField(max_length=180, unique=True)),
                ('opening', models.DecimalField(decimal_places=8, max_digits=24)),
                ('closing', models.DecimalField(decimal_places=8, max_digits=24)),
                ('pnl', models.DecimalField(decimal_places=8, max_digits=24)),
                ('posted', models.DecimalField(decimal_places=2, max_digits=18)),
                ('residual', models.DecimalField(decimal_places=8, max_digits=12)),
                ('period', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='treasury_entry', to='pamm_wallet.period')),
            ],
        ),
    ]
