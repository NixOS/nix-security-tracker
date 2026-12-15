from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("shared", "0120_alter_cvederivationclusterproposal_rejection_reason_and_more"),
    ]

    operations = [
        migrations.AlterField(
            model_name="affectedproduct",
            name="default_status",
            field=models.CharField(
                choices=[
                    ("affected", "affected"),
                    ("unaffected", "unaffected"),
                    ("unknown", "unknown"),
                ],
                default=None,
                max_length=126,
                null=True,
            ),
        ),
    ]
