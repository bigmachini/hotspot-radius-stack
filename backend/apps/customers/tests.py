from datetime import datetime, timezone as dt_timezone

from django.contrib.admin.sites import AdminSite
from django.test import TestCase, override_settings

from apps.ads.models import AdView, Campaign
from apps.payments.models import Payment
from apps.payments.tasks import receipt_text
from apps.plans.models import Plan

from .admin import CustomerAdmin
from .models import Customer, Subscription

# Stored times are UTC. Customers and staff must always see Nairobi time, 3 hours later.
UTC = datetime(2030, 12, 12, 12, 26, tzinfo=dt_timezone.utc)


@override_settings(TIME_ZONE="Africa/Nairobi", PORTAL_URL="https://wifi.kredoh.com")
class NairobiTimeTests(TestCase):
    def setUp(self):
        self.plan = Plan.objects.create(name="3 Hours", slug="3hr", price_kes=20, duration_minutes=180)
        self.customer = Customer.objects.create(phone="254712345678")
        self.payment = Payment.objects.create(phone="254712345678", plan=self.plan, amount=20,
                                              status=Payment.Status.SUCCESS)
        self.sub = Subscription.objects.create(customer=self.customer, plan=self.plan, payment=self.payment,
                                               radius_password="1234", expires_at=UTC)

    def test_admin_active_plan_column(self):
        self.assertEqual(CustomerAdmin(Customer, AdminSite()).current_plan(self.customer),
                         "3 Hours until 12 Dec 15:26")

    def test_sms_receipt(self):
        self.assertIn("active until 12 Dec 15:26.", receipt_text(self.sub))

    def test_payment_page(self):
        session = self.client.session
        session["payments"] = [self.payment.pk]
        session.save()
        status = self.client.get(f"/status/{self.payment.pk}/").json()
        self.assertEqual(status["expires_text"], "Thu 12 Dec, 15:26")

    def test_ad_view_name(self):
        view = AdView(campaign=Campaign(title="Soda"), started_at=UTC, status="completed")
        self.assertEqual(str(view), "Soda · completed · 12 Dec 15:26")
