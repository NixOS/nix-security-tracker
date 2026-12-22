import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("shared", "0127_branch_attribute_change"),
    ]

    operations = [
        migrations.AddField(
            model_name="package",
            name="user_edited",
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name="packageclusterproposallink",
            name="package",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="cve_links",
                to="shared.package",
            ),
        ),
    ]
