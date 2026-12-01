import django.contrib.postgres.indexes
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("shared", "0116_unique_derivation_per_proposal"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="package",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["name"],
                name="package_name_trgm_idx",
                opclasses=["gin_trgm_ops"],
            ),
        ),
        migrations.AddIndex(
            model_name="packageattrpath",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["attrpath"],
                name="packageattrpath_trgm_idx",
                opclasses=["gin_trgm_ops"],
            ),
        ),
    ]
