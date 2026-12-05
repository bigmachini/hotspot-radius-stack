"""Seed three starter packages so the portal has something to sell on a fresh database.

Runs only when there are no plans yet, so it never overwrites plans edited in the admin.
Prices and speeds are examples: change them in Django admin > Plans.
Signals don't fire in migrations, so the matching RADIUS groups (radgroupreply rows,
plan_<slug>) are written here too, the same way apps.radius.services.sync_plan_group does.
"""
from django.conf import settings
from django.db import migrations

SAMPLE_PLANS = [
    # name, slug, price KES, minutes, rate limit (upload/download), sort order
    ("1 Hour", "1hr", 10, 60, "2M/5M", 10),
    ("24 Hours", "24hr", 50, 24 * 60, "3M/8M", 20),
    ("7 Days", "7day", 250, 7 * 24 * 60, "3M/10M", 30),
]


def seed(apps, schema_editor):
    Plan = apps.get_model("plans", "Plan")
    if Plan.objects.exists():
        return
    has_radius_tables = "radgroupreply" in schema_editor.connection.introspection.table_names()
    RadGroupReply = apps.get_model("radius", "RadGroupReply")
    interim = str(getattr(settings, "RADIUS_INTERIM_INTERVAL", 300))
    for name, slug, price, minutes, rate, order in SAMPLE_PLANS:
        Plan.objects.create(name=name, slug=slug, price_kes=price, duration_minutes=minutes,
                            rate_limit=rate, is_active=True, sort_order=order)
        if has_radius_tables:
            group = f"plan_{slug}"
            RadGroupReply.objects.filter(groupname=group).delete()
            RadGroupReply.objects.bulk_create([
                RadGroupReply(groupname=group, attribute="Acct-Interim-Interval", op=":=", value=interim),
                RadGroupReply(groupname=group, attribute="Mikrotik-Rate-Limit", op=":=", value=rate),
            ])


def unseed(apps, schema_editor):
    # Leave plans in place on rollback: they may have been edited or bought.
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("plans", "0001_initial"),
        ("radius", "0001_initial"),
    ]

    operations = [migrations.RunPython(seed, unseed)]
