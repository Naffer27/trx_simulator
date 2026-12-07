import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('pamm_wallet', '0014_trial_treasury_statement'),
    ]

    operations = [
        migrations.CreateModel(
            name='PracticeRule',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('pool', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='pamm_wallet.pool')),
                ('number', models.PositiveIntegerField()),
                ('policy', models.CharField(max_length=20)),
                ('author', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
                ('selected_at', models.DateTimeField()),
            ],
            options={
                'unique_together': {('pool', 'number')},
            },
        ),
        migrations.CreateModel(
            name='PracticeOpening',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('pool', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='pamm_wallet.pool')),
                ('number', models.PositiveIntegerField()),
                ('policy', models.CharField(max_length=20)),
                ('movement', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, to='pamm_wallet.movement')),
                ('prior', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='pamm_wallet.treasurystatement')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'unique_together': {('pool', 'number')},
            },
        ),
    ]
