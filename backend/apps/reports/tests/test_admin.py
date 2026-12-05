"""Every admin page loads with the Unfold theme."""
from unittest import mock

from django.apps import apps
from django.contrib import admin
from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from apps.customers.models import Customer
from apps.payments.models import Payment
from apps.plans.models import Plan


class AdminPagesTests(TestCase):
    @classmethod
    def setUpClass(cls):
        # The RADIUS tables are unmanaged (created by postgres/init SQL), so make them for the test DB.
        cls.unmanaged = [m for m in apps.get_models() if not m._meta.managed and not m._meta.proxy]
        with connection.schema_editor() as editor:
            for model in cls.unmanaged:
                editor.create_model(model)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        with connection.schema_editor() as editor:
            for model in cls.unmanaged:
                editor.delete_model(model)

    def setUp(self):
        self.user = User.objects.create_superuser("boss", "boss@example.test", "pw-for-tests-only")
        self.client.force_login(self.user)
        with mock.patch("apps.plans.signals.sync_plan_group"):
            plan = Plan.objects.create(name="1 Hour", slug="adm1", price_kes=10, duration_minutes=60)
        Customer.objects.create(phone="254712345678")
        Payment.objects.create(phone="254712345678", plan=plan, amount=10, checkout_request_id="ws_adm",
                               status=Payment.Status.SUCCESS, mpesa_receipt="TLKADMIN")

    def test_dashboard(self):
        html = self.client.get(reverse("admin:index")).content.decode()
        self.assertIn("Kredoh WiFi", html)
        self.assertIn("portal/logo", html)
        self.assertIn("Sales today", html)
        self.assertIn("KES 10", html)
        self.assertIn("Revenue by plan", html)
        self.assertIn("TLKADMIN", html)
        for group in ("Sales", "Customers", "Network", "Reports"):
            self.assertIn(group, html)

    def test_every_changelist_and_add_page_loads(self):
        for model, model_admin in admin.site._registry.items():
            meta = model._meta
            with self.subTest(model=meta.label):
                url = reverse(f"admin:{meta.app_label}_{meta.model_name}_changelist")
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200, url)
                self.assertIn("unfold", resp.content.decode().lower())
                if model_admin.has_add_permission(resp.wsgi_request):
                    add = reverse(f"admin:{meta.app_label}_{meta.model_name}_add")
                    self.assertEqual(self.client.get(add).status_code, 200, add)

    def test_change_pages_load(self):
        for obj in (Payment.objects.get(), Customer.objects.get(), Plan.objects.get(slug="adm1"), self.user):
            meta = obj._meta
            url = reverse(f"admin:{meta.app_label}_{meta.model_name}_change", args=[obj.pk])
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_sales_report_ranges(self):
        url = reverse("admin:reports_salesreport_changelist")
        for q in ("", "?days=1", "?days=90", "?days=junk"):
            resp = self.client.get(url + q)
            self.assertEqual(resp.status_code, 200, q)
        self.assertIn("KES 10", self.client.get(url + "?days=7").content.decode())
