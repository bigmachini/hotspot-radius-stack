"""A router shows and sells only the packages assigned to it."""
from importlib import import_module
from unittest import mock

from django.apps import apps as django_apps
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from apps.payments.models import Payment
from apps.routers.models import Router

from .models import Plan, PlanRouterPrice

HOTSPOT = {"link_login": "http://10.10.0.1/login", "mac": "0A:31:D1:98:5C:66"}


class RouterAssignmentTests(TestCase):
    def setUp(self):
        cache.clear()
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.hour = Plan.objects.create(name="1 Hour", slug="ra1", price_kes=10, duration_minutes=60)
            self.day = Plan.objects.create(name="24 Hours", slug="ra24", price_kes=50, duration_minutes=1440)
        self.kata = Router.objects.create(name="kata-kiu", wg_peer_name="kata", tunnel_ip="10.8.0.4")
        self.empty = Router.objects.create(name="new-site", wg_peer_name="new", tunnel_ip="10.8.0.9")
        PlanRouterPrice.objects.create(plan=self.hour, router=self.kata)

    def test_router_shows_only_its_packages(self):
        html = self.client.get("/", {**HOTSPOT, "router": "kata-kiu"}).content.decode()
        self.assertIn(f'value="{self.hour.pk}"', html)
        self.assertNotIn(f'value="{self.day.pk}"', html)

    def test_router_with_nothing_assigned_shows_nothing(self):
        html = self.client.get("/", {**HOTSPOT, "router": "new-site"}).content.decode()
        self.assertIn("No packages are available at this WiFi yet.", html)
        self.assertNotIn('class="buy"', html)

    def test_unknown_router_shows_nothing(self):
        html = self.client.get("/", {**HOTSPOT, "router": "who-is-this"}).content.decode()
        self.assertIn("No packages are available at this WiFi yet.", html)

    def test_off_the_hotspot_shows_every_active_package(self):
        html = self.client.get("/").content.decode()
        self.assertIn(f'value="{self.hour.pk}"', html)
        self.assertIn(f'value="{self.day.pk}"', html)
        self.assertNotIn("No packages are available", html)

    @mock.patch("apps.payments.daraja.stk_push")
    def test_cannot_buy_a_package_the_router_does_not_sell(self, push):
        self.client.get("/", {**HOTSPOT, "router": "kata-kiu"})
        resp = self.client.post("/buy/", {"plan": self.day.pk, "phone": "0712345678"})
        self.assertEqual(resp["Location"], "/")
        push.assert_not_called()
        self.assertFalse(Payment.objects.exists())

    def test_admin_shows_where_each_package_is_sold(self):
        self.client.force_login(User.objects.create_superuser("boss", password="pw-for-tests-only"))
        html = self.client.get(reverse("admin:plans_plan_changelist")).content.decode()
        self.assertIn("kata-kiu: package defaults", html)
        self.assertIn("Not assigned", html)
        html = self.client.get(reverse("admin:routers_router_changelist")).content.decode()
        self.assertIn("None (add them on each package)", html)

    def test_migration_lists_unassigned_packages_everywhere_and_keeps_set_up_ones(self):
        PlanRouterPrice.objects.all().delete()
        # Set up for one router on purpose: stays there only.
        PlanRouterPrice.objects.create(plan=self.hour, router=self.kata, price_kes=15)
        Router.objects.create(name="old", wg_peer_name="old", tunnel_ip="10.8.0.10", is_active=False)
        migration = import_module("apps.plans.migrations.0007_assign_plans_to_routers")
        migration.assign(django_apps, None)
        pairs = set(PlanRouterPrice.objects.filter(plan__slug__startswith="ra")
                    .values_list("plan__slug", "router__name"))
        # The package with no rows goes to every active router; the set-up one is untouched.
        self.assertEqual(pairs, {("ra1", "kata-kiu"), ("ra24", "kata-kiu"), ("ra24", "new-site")})
        self.assertEqual(PlanRouterPrice.objects.get(plan=self.hour, router=self.kata).price_kes, 15)
