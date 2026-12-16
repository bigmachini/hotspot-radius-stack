"""Packages are now sold only at the routers they are listed for. So nothing disappears, an
active package with no router rows yet is listed at every active router, with blank values
(the package's own). A package that already has router rows was set up for those routers on
purpose, so its rows are left exactly as they are."""
from django.db import migrations


def assign(apps, schema_editor):
    Plan = apps.get_model("plans", "Plan")
    Router = apps.get_model("routers", "Router")
    PlanRouterPrice = apps.get_model("plans", "PlanRouterPrice")
    for plan in Plan.objects.filter(is_active=True):
        if PlanRouterPrice.objects.filter(plan=plan).exists():
            continue
        for router in Router.objects.filter(is_active=True):
            PlanRouterPrice.objects.get_or_create(plan=plan, router=router)


class Migration(migrations.Migration):
    dependencies = [("plans", "0006_router_limits"), ("routers", "0003_router_watch_ports")]
    operations = [migrations.RunPython(assign, migrations.RunPython.noop)]
