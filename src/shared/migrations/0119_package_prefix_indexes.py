import django.contrib.postgres.indexes
import django.db.models.functions.comparison
import django.db.models.functions.text
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("shared", "0118_word_similarity_threshold"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="package",
            index=models.Index(
                django.contrib.postgres.indexes.OpClass(
                    django.db.models.functions.text.Upper(
                        django.db.models.functions.comparison.Cast(
                            "name", output_field=models.TextField()
                        )
                    ),
                    name="text_pattern_ops",
                ),
                name="package_name_prefix_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="packageattrpath",
            index=models.Index(
                django.contrib.postgres.indexes.OpClass(
                    django.db.models.functions.text.Upper(
                        django.db.models.functions.comparison.Cast(
                            "attrpath", output_field=models.TextField()
                        )
                    ),
                    name="text_pattern_ops",
                ),
                name="packageattrpath_prefix_idx",
            ),
        ),
    ]
