"""One package, a different price at each router."""
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from apps.payments.models import Payment
from apps.routers.access import MANAGER_GROUP
from apps.routers.models import Router

from .models import Plan, PlanRouterPrice

HOTSPOT = {"link_login": "http://10.10.0.1/login", "mac": "0A:31:D1:98:5C:66"}


class RouterPriceTests(TestCase):
    def setUp(self):
        cache.clear()
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="3 Hours", slug="rp3", price_kes=20, duration_minutes=180)
        self.kata = Router.objects.create(name="kata-kiu", wg_peer_name="kata", tunnel_ip="10.8.0.4")
        self.other = Router.objects.create(name="router-1", wg_peer_name="r1", tunnel_ip="10.8.0.2")
        PlanRouterPrice.objects.create(plan=self.plan, router=self.kata, price_kes=15)
        PlanRouterPrice.objects.create(plan=self.plan, router=self.other)  # sold there at the default price

    def test_price_at_a_router_or_the_default(self):
        self.assertEqual(self.plan.price_for(self.kata), 15)
        self.assertEqual(self.plan.price_for(self.other), 20)
        self.assertEqual(self.plan.price_for(None), 20)

    def test_bundles_page_shows_the_routers_price(self):
        html = self.client.get("/", {**HOTSPOT, "router": "kata-kiu"}).content.decode()
        self.assertIn('data-price="15"', html)
        html = self.client.get("/", {**HOTSPOT, "router": "router-1"}).content.decode()
        self.assertIn('data-price="20"', html)

    def test_off_the_hotspot_shows_the_default_price(self):
        self.assertIn('data-price="20"', self.client.get("/").content.decode())

    @mock.patch("apps.payments.daraja.stk_push", return_value={"CheckoutRequestID": "ws_rp", "MerchantRequestID": "m"})
    def test_buying_charges_the_routers_price(self, push):
        self.client.get("/", {**HOTSPOT, "router": "kata-kiu"})
        self.client.post("/buy/", {"plan": self.plan.pk, "phone": "0712345678", "price": "1"})  # a sent price is ignored
        self.assertEqual(push.call_args.args[1], 15)
        payment = Payment.objects.get()
        self.assertEqual((payment.amount, payment.router), (15, self.kata))

    @mock.patch("apps.payments.daraja.stk_push", return_value={"CheckoutRequestID": "ws_rp2", "MerchantRequestID": "m"})
    def test_other_router_pays_the_default(self, push):
        self.client.get("/", {**HOTSPOT, "router": "router-1"})
        self.client.post("/buy/", {"plan": self.plan.pk, "phone": "0712345678"})
        self.assertEqual(push.call_args.args[1], 20)
        self.assertEqual(Payment.objects.get().amount, 20)


class RouterPriceAdminTests(TestCase):
    def setUp(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="3 Hours", slug="ra3", price_kes=20, duration_minutes=180)
        self.kata = Router.objects.create(name="kata-kiu", wg_peer_name="kata", tunnel_ip="10.8.0.4")
        self.other = Router.objects.create(name="router-1", wg_peer_name="r1", tunnel_ip="10.8.0.2")
        PlanRouterPrice.objects.create(plan=self.plan, router=self.kata, price_kes=15)
        PlanRouterPrice.objects.create(plan=self.plan, router=self.other, price_kes=25)
        self.manager = User.objects.create_user("site", password="pw-for-tests-only", is_staff=True)
        self.manager.groups.add(Group.objects.get(name=MANAGER_GROUP))
        self.kata.managers.add(self.manager)

    def test_superuser_sees_all_router_prices(self):
        self.client.force_login(User.objects.create_superuser("boss", password="pw-for-tests-only"))
        html = self.client.get(reverse("admin:plans_plan_changelist")).content.decode()
        self.assertIn("kata-kiu: KES 15", html)
        self.assertIn("router-1: KES 25", html)

    def test_site_manager_sees_only_their_routers_price(self):
        self.client.force_login(self.manager)
        html = self.client.get(reverse("admin:plans_plan_changelist")).content.decode()
        self.assertIn("Price at your site", html)
        self.assertIn("kata-kiu: KES 15", html)
        self.assertNotIn("router-1", html)
        page = self.client.get(reverse("admin:plans_plan_change", args=[self.plan.pk])).content.decode()
        self.assertNotIn("router-1", page)
        self.assertNotIn('name="router_prices-0-price_kes"', page)  # read-only


class PlanNameTests(TestCase):
    def test_payments_list_shows_the_charged_amount_not_the_default_price(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            plan = Plan.objects.create(name="1 Hour", slug="pn1", price_kes=10, duration_minutes=60)
        Payment.objects.create(phone="254711000999", plan=plan, amount=5, status=Payment.Status.SUCCESS,
                               checkout_request_id="ws_pn1")
        self.assertEqual(str(plan), "1 Hour")
        self.client.force_login(User.objects.create_superuser("boss", password="pw-for-tests-only"))
        html = self.client.get(reverse("admin:payments_payment_changelist")).content.decode()
        self.assertNotIn("KES 10", html)

    def test_subscriptions_show_what_was_paid_and_got_and_plans_say_default_price(self):
        from datetime import timedelta

        from django.utils import timezone

        from apps.customers.models import Customer, Subscription
        with mock.patch("apps.plans.signals.sync_plan_group"):
            plan = Plan.objects.create(name="3 Hours", slug="pn3", price_kes=20, duration_minutes=180,
                                       rate_limit="2M/5M", data_limit_mb=2048)
        router = Router.objects.create(name="whistle", wg_peer_name="wh", tunnel_ip="10.8.0.9")
        pay = Payment.objects.create(phone="254711000998", plan=plan, router=router, amount=10,
                                     status=Payment.Status.SUCCESS, checkout_request_id="ws_pn3")
        customer = Customer.objects.create(phone="254711000998")
        own = Subscription.objects.create(customer=customer, plan=plan, router=router, payment=pay,
                                          rate_limit="2M/3M", expires_at=timezone.now() + timedelta(hours=3))
        self.client.force_login(User.objects.create_superuser("boss2", password="pw-for-tests-only"))
        html = self.client.get(reverse("admin:customers_subscription_changelist")).content.decode()
        for text in ("Paid (KES)", "2M/3M", "2 GB"):
            self.assertIn(text, html)
        self.assertNotIn("KES 20", html)
        detail = self.client.get(reverse("admin:customers_subscription_change", args=[own.pk])).content.decode()
        self.assertIn("2M/3M", detail)
        # No payment (e.g. a credit) and no router values: the package's own.
        own.payment = None
        own.rate_limit = ""
        own.save()
        html = self.client.get(reverse("admin:customers_subscription_changelist")).content.decode()
        self.assertIn("Free", html)
        self.assertIn("2M/5M", html)
        html = self.client.get(reverse("admin:plans_plan_changelist")).content.decode()
        self.assertIn("Default price (KES)", html)
