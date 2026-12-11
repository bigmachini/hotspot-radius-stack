from importlib import import_module

from django.apps import apps
from django.db import connection
from django.test import TestCase

from apps.radius.models import RadGroupReply

from .models import Plan


class DeviceLimitTests(TestCase):
    def limits(self, plan):
        return list(RadGroupReply.objects.filter(groupname=plan.radius_group, attribute="Port-Limit")
                    .values_list("op", "value"))

    def test_saving_a_plan_sets_the_limit(self):
        plan = Plan.objects.create(name="Family", slug="fam", price_kes=50, duration_minutes=60)
        self.assertEqual(self.limits(plan), [(":=", "1")])
        plan.devices = 3
        plan.save()
        self.assertEqual(self.limits(plan), [(":=", "3")])

    def test_migration_adds_it_to_existing_plans_and_keeps_the_rest(self):
        plan = Plan.objects.create(name="Family", slug="fam", price_kes=50, duration_minutes=60, devices=2,
                                   rate_limit="2M/5M")
        RadGroupReply.objects.filter(attribute="Port-Limit").delete()
        migration = import_module("apps.plans.migrations.0004_devices_port_limit")
        with connection.schema_editor(atomic=False) as editor:
            for _ in range(2):
                migration.add_port_limit(apps, editor)
                self.assertEqual(self.limits(plan), [(":=", "2")])
            self.assertTrue(RadGroupReply.objects.filter(groupname="plan_fam", value="2M/5M").exists())
            migration.remove_port_limit(apps, editor)
        self.assertEqual(self.limits(plan), [])
