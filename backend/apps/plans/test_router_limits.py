"""A router can set its own speed and data cap for a package; empty fields use the package's."""
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.customers.services import activate_from_payment, provision_subscription
from apps.customers.tasks import enforce_data_caps
from apps.payments.models import Payment
from apps.radius.models import RadReply, RadUserGroup
from apps.routers.models import Router

from .models import Plan, PlanRouterPrice

HOTSPOT = {"link_login": "http://10.10.0.1/login", "mac": "0A:31:D1:98:5C:66"}


@override_settings(NEW_CUSTOMER_BONUS_MINUTES=0)
class RouterLimitTests(TestCase):
    def setUp(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="3 Hours", slug="rl3", price_kes=20, duration_minutes=180,
                                            rate_limit="2M/5M")
        self.kata = Router.objects.create(name="kata-kiu", wg_peer_name="kata", tunnel_ip="10.8.0.4")
        self.other = Router.objects.create(name="router-1", wg_peer_name="r1", tunnel_ip="10.8.0.2")
        self.row = PlanRouterPrice.objects.create(plan=self.plan, router=self.kata, rate_limit="3M/8M",
                                                  data_limit_mb=2048)
        PlanRouterPrice.objects.create(plan=self.plan, router=self.other)
        self.n = 0

    def pay(self, router):
        self.n += 1
        return Payment.objects.create(phone=f"25471100011{self.n}", plan=self.plan, router=router, amount=20,
                                      status=Payment.Status.SUCCESS, checkout_request_id=f"ws_rl{self.n}")

    def replies(self, sub):
        return dict(RadReply.objects.filter(username=sub.radius_username).values_list("attribute", "value"))

    def test_empty_price_uses_the_packages(self):
        self.assertEqual(self.plan.price_for(self.kata), 20)

    def test_bundles_page_shows_the_routers_speed_and_cap(self):
        html = self.client.get("/", {**HOTSPOT, "router": "kata-kiu"}).content.decode()
        self.assertIn("2 GB data", html)
        html = self.client.get("/", {**HOTSPOT, "router": "router-1"}).content.decode()
        self.assertIn("Up to 5 Mbps", html)

    def test_purchase_at_the_router_gets_its_limits(self):
        sub = activate_from_payment(self.pay(self.kata))
        self.assertEqual((sub.rate_limit, sub.data_limit_mb), ("3M/8M", 2048))
        r = self.replies(sub)
        self.assertEqual(r["Mikrotik-Rate-Limit"], "3M/8M")
        self.assertEqual(r["Mikrotik-Total-Limit"], str(2048 * 1024 * 1024))
        self.assertEqual(r["Port-Limit"], "1")
        # Not in the package's group, whose := values would replace these.
        self.assertFalse(RadUserGroup.objects.filter(username=sub.radius_username).exists())

    def test_purchase_elsewhere_uses_the_package_group(self):
        sub = activate_from_payment(self.pay(self.other))
        self.assertEqual((sub.rate_limit, sub.data_limit_mb), ("", None))
        self.assertEqual(self.replies(sub), {})
        self.assertTrue(RadUserGroup.objects.filter(username=sub.radius_username, groupname="plan_rl3").exists())

    def test_later_changes_do_not_alter_a_bought_package(self):
        sub = activate_from_payment(self.pay(self.kata))
        self.row.rate_limit, self.row.data_limit_mb = "1M/1M", None
        self.row.save()
        sub.refresh_from_db()
        provision_subscription(sub)  # e.g. outage time given back
        self.assertEqual(self.replies(sub)["Mikrotik-Rate-Limit"], "3M/8M")
        self.assertEqual(sub.applied_data_limit_mb, 2048)

    @mock.patch("apps.customers.tasks.end_subscription")
    @mock.patch("apps.customers.tasks.bytes_used_since", return_value=2048 * 1024 * 1024)
    def test_data_cap_from_the_router_is_enforced(self, _used, end):
        sub = activate_from_payment(self.pay(self.kata))  # the package itself has no cap
        enforce_data_caps()
        self.assertEqual(end.call_args.args[0].pk, sub.pk)

    def test_admin_lists_the_routers_values(self):
        self.client.force_login(User.objects.create_superuser("boss", password="pw-for-tests-only"))
        html = self.client.get(reverse("admin:plans_plan_changelist")).content.decode()
        self.assertIn("kata-kiu: 3M/8M, 2 GB", html)
        html = self.client.get(reverse("admin:plans_plan_change", args=[self.plan.pk])).content.decode()
        self.assertIn("router_prices-0-rate_limit", html)
        self.assertIn("router_prices-0-data_limit_mb", html)
