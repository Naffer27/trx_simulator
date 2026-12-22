"""Join independent Luma and PAMM branches without changing existing rows."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("simulator", "0113_luma_deposit_network"),
        ("simulator", "0115_pamm_fee_effective_at"),
    ]
    operations = []
