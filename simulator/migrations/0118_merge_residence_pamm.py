"""Join the independent residence and PAMM branches without changing data."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("simulator", "0116_merge_luma_pamm"),
        ("simulator", "0117_residence_proof"),
    ]
    operations = []
