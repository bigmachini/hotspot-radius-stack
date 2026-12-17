from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.payments.models import Payment
from apps.plans.models import Plan
from apps.routers.access import MANAGER_GROUP
from apps.routers.models import Router

from .models import Customer, Subscription


class CustomerRouterColumnTests(TestCase):
    def setUp(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="1 Hour", slug="cr1", price_kes=20, duration_minutes=60)
        self.kata = Router.objects.create(name="kata-kiu", wg_peer_name="kata", tunnel_ip="10.8.0.4")
        self.whistle = Router.objects.create(name="whistle-edge", wg_peer_name="wh", tunnel_ip="10.8.0.2")
        self.alice = Customer.objects.create(phone="254711000301")
        self.bob = Customer.objects.create(phone="254711000302")
        now = timezone.now()
        self._sub(self.alice, self.kata, now - timedelta(days=3), amount=15)
        self._sub(self.alice, self.whistle, now - timedelta(days=1), amount=10)
        self._sub(self.bob, self.whistle, now - timedelta(days=2), amount=10)

    def _sub(self, customer, router, when, amount):
        pay = Payment.objects.create(phone=customer.phone, plan=self.plan, router=router, amount=amount,
                                     status=Payment.Status.SUCCESS,
                                     checkout_request_id=f"cr_{customer.pk}_{router.pk}")
        sub = Subscription.objects.create(customer=customer, plan=self.plan, router=router, payment=pay,
                                          starts_at=when, expires_at=when + timedelta(hours=1),
                                          status=Subscription.Status.EXPIRED)
        Subscription.objects.filter(pk=sub.pk).update(created_at=when)

    def _list(self, **params):
        return self.client.get(reverse("admin:customers_customer_changelist"), params).content.decode()

    def test_first_and_last_router_and_filter(self):
        self.client.force_login(User.objects.create_superuser("boss", password="pw-for-tests-only"))
        html = self._list()
        self.assertIn("First router", html)
        self.assertIn("Last router", html)
        # Filter: customers who first bought at kata-kiu -> only alice.
        html = self._list(first_router="kata-kiu")
        self.assertIn("254711000301", html)
        self.assertNotIn("254711000302", html)
        html = self._list(first_router="whistle-edge")
        self.assertIn("254711000302", html)
        self.assertNotIn("254711000301", html)
        detail = self.client.get(reverse("admin:customers_customer_change", args=[self.alice.pk])).content.decode()
        self.assertIn("Paid (KES)", detail)
        self.assertIn(">15<", detail.replace(" ", "").replace("\n", ""))
        self.assertNotIn("KES 20", detail)

    def test_site_manager_sees_only_their_own_router_names(self):
        manager = User.objects.create_user("site", password="pw-for-tests-only", is_staff=True)
        manager.groups.add(Group.objects.get(name=MANAGER_GROUP))
        self.whistle.managers.add(manager)
        self.client.force_login(manager)
        html = self._list()
        self.assertIn("whistle-edge", html)
        self.assertNotIn("kata-kiu", html)  # alice first bought at kata-kiu: not shown to this manager
