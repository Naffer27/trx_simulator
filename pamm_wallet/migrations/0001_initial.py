import django.db.models.deletion
from decimal import Decimal
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        ('simulator', '0112_review_full_access'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='Pool',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=80)),
                ('execution_account', models.CharField(max_length=100, unique=True)),
                ('equity', models.DecimalField(decimal_places=2, default=Decimal('0'), max_digits=18)),
                ('next_period', models.PositiveIntegerField(default=1)),
                ('master', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='simulator.wallet')),
            ],
        ),
        migrations.CreateModel(
            name='Lot',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('units', models.TextField()),
                ('high_water', models.TextField()),
                ('wallet', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='simulator.wallet')),
                ('pool', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='lots', to='pamm_wallet.pool')),
            ],
        ),
        migrations.CreateModel(
            name='Period',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('number', models.PositiveIntegerField()),
                ('gross', models.DecimalField(decimal_places=2, max_digits=18)),
                ('free_cash', models.DecimalField(decimal_places=2, max_digits=18)),
                ('valuation_ref', models.CharField(max_length=180)),
                ('valued_at', models.DateTimeField()),
                ('prepared_at', models.DateTimeField(auto_now_add=True)),
                ('approved_at', models.DateTimeField(null=True)),
                ('statement', models.JSONField()),
                ('approved_by', models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('fee_entry', models.OneToOneField(null=True, on_delete=django.db.models.deletion.PROTECT, to='simulator.wallettransaction')),
                ('prepared_by', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('pool', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='periods', to='pamm_wallet.pool')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('pool', 'number'), name='pamm_period_once'), models.UniqueConstraint(fields=('pool', 'valuation_ref'), name='pamm_valuation_once')],
            },
        ),
        migrations.CreateModel(
            name='Movement',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('period', models.PositiveIntegerField()),
                ('key', models.UUIDField(unique=True)),
                ('kind', models.CharField(choices=[('aporte', 'Aporte en USD'), ('rescate', 'Rescate en %')], max_length=12)),
                ('value', models.DecimalField(decimal_places=2, max_digits=18)),
                ('settled', models.BooleanField(default=False)),
                ('cancelled', models.BooleanField(default=False)),
                ('entry', models.OneToOneField(null=True, on_delete=django.db.models.deletion.PROTECT, to='simulator.wallettransaction')),
                ('reversal', models.OneToOneField(null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='simulator.wallettransaction')),
                ('wallet', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='simulator.wallet')),
                ('pool', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='movements', to='pamm_wallet.pool')),
            ],
            options={
                'constraints': [models.UniqueConstraint(condition=models.Q(('cancelled', False), ('kind', 'rescate')), fields=('pool', 'wallet', 'period'), name='pamm_one_redemption_per_period')],
            },
        ),
    ]
