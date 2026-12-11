"""Plan.devices becomes a real limit: add Port-Limit to the RADIUS groups of existing plans.

New and edited plans get it from apps.radius.services.sync_plan_group; signals don't fire here.
"""
from django.core.validators import MinValueValidator
from django.db import migrations, models


def add_port_limit(apps, schema_editor):
    if "radgroupreply" not in schema_editor.connection.introspection.table_names():
        return
    Plan = apps.get_model("plans", "Plan")
    RadGroupReply = apps.get_model("radius", "RadGroupReply")
    for plan in Plan.objects.all():
        group = f"plan_{plan.slug}"
        RadGroupReply.objects.filter(groupname=group, attribute="Port-Limit").delete()
        RadGroupReply.objects.create(groupname=group, attribute="Port-Limit", op=":=", value=str(plan.devices))


def remove_port_limit(apps, schema_editor):
    if "radgroupreply" in schema_editor.connection.introspection.table_names():
        apps.get_model("radius", "RadGroupReply").objects.filter(
            groupname__startswith="plan_", attribute="Port-Limit").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("plans", "0003_plan_devices_is_popular"),
        ("radius", "0001_initial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="plan",
            name="devices",
            field=models.PositiveSmallIntegerField(
                default=1, validators=[MinValueValidator(1)],
                help_text="Devices that can be online with one login at the same time, on each router. "
                          "Applies from the customer's next login."),
        ),
        migrations.RunPython(add_port_limit, remove_port_limit),
    ]
