from django.core.validators import MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("plans", "0002_seed_sample_plans"),
    ]

    operations = [
        migrations.AddField(
            model_name="plan",
            name="devices",
            field=models.PositiveSmallIntegerField(
                default=1, validators=[MinValueValidator(1)],
                help_text="Devices shown on the login page. The router's hotspot user profile (shared-users) "
                          "must allow at least this many."),
        ),
        migrations.AddField(
            model_name="plan",
            name="is_popular",
            field=models.BooleanField(default=False, help_text="Tag as 'Most popular' on the login page"),
        ),
    ]
