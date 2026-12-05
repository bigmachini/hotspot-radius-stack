from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.customers.models import Customer, Subscription
from apps.plans.models import Plan


@override_settings(HOTSPOT_LOGIN_URL="http://10.10.0.1/login")
class ReloginTests(TestCase):
    def setUp(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            plan = Plan.objects.create(name="1 Hour", slug="t1", price_kes=10, duration_minutes=60)
        self.customer = Customer.objects.create(phone="254712345678")
        self.sub = Subscription.objects.create(customer=self.customer, plan=plan, radius_password="123456",
                                               expires_at=timezone.now() + timedelta(hours=1))

    def post(self, phone="0712345678", pin="123456", **extra):
        return self.client.post("/relogin/", {"phone": phone, "pin": pin, **extra}, follow=False)

    def messages_after(self, resp):
        return [str(m) for m in self.client.get(resp["Location"]).context["messages"]]

    def test_no_router_params_falls_back_to_hotspot_login(self):
        resp = self.post()
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["Location"].startswith("http://10.10.0.1/login?"))
        self.assertIn("username=254712345678", resp["Location"])
        self.assertIn("password=123456", resp["Location"])

    def test_router_link_login_from_hidden_field_is_used(self):
        resp = self.post(link_login="http://10.10.0.1/login", dst="http://example.com/")
        self.assertTrue(resp["Location"].startswith("http://10.10.0.1/login?"))
        self.assertIn("dst=http%3A%2F%2Fexample.com%2F", resp["Location"])

    def test_wrong_pin_shows_error(self):
        resp = self.post(pin="000000")
        self.assertEqual(resp["Location"], "/")
        self.assertTrue(any("PIN doesn't match" in m for m in self.messages_after(resp)))

    def test_no_active_package_shows_error(self):
        self.sub.status = Subscription.Status.EXPIRED
        self.sub.save()
        resp = self.post()
        self.assertEqual(resp["Location"], "/")
        self.assertTrue(any("no active package" in m for m in self.messages_after(resp)))

    def test_link_to_other_site_is_rejected(self):
        resp = self.post(link_login="https://evil.example/steal")
        self.assertEqual(resp["Location"], "/")
