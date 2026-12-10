from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("shared", "0121_affectedproduct_default_status_null"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="package",
            name="package_name_homepage_unique",
        ),
        migrations.AddIndex(
            model_name="package",
            index=models.Index(
                fields=["name", "homepage"], name="package_name_homepage_idx"
            ),
        ),
    ]
