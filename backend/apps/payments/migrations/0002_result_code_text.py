from django.db import migrations, models


class Migration(migrations.Migration):
    """Daraja ResultCode can be non-numeric (e.g. "GV50113"), so store it as text."""

    dependencies = [
        ("payments", "0001_initial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="payment",
            name="result_code",
            field=models.CharField(blank=True, max_length=20, null=True),
        ),
    ]
