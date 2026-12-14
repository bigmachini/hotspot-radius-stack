"""Site managers see only their routers' data, and can't change anything."""
from datetime import timedelta
from unittest import mock

from django.contrib import admin
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.customers.models import Customer, Subscription
from apps.payments.models import Payment, SmsMessage
from apps.plans.models import Plan
from apps.radius.models import RadAcct

from .access import MANAGER_GROUP
from .models import Router


def url(obj, view="change"):
    meta = obj._meta
    return reverse(f"admin:{meta.app_label}_{meta.model_name}_{view}", args=[obj.pk] if view == "change" else [])


class SiteManagerTests(TestCase):
    def setUp(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="1 Hour", slug="sm1", price_kes=10, duration_minutes=60)
        self.mine = Router.objects.create(name="kata-kiu", wg_peer_name="kata", tunnel_ip="10.8.0.4")
        self.theirs = Router.objects.create(name="router-1", wg_peer_name="r1", tunnel_ip="10.8.0.2")
        self.a = self.sale("254711111111", self.mine, 10, "MINE0001")
        self.b = self.sale("254722222222", self.theirs, 30, "THEIRS01")
        for n, (router, phone) in enumerate([(self.mine, "254711111111"), (self.theirs, "254722222222")]):
            RadAcct.objects.create(acctsessionid=f"s{n}", acctuniqueid=f"u{n}", username=phone,
                                   nasipaddress=router.tunnel_ip, acctstarttime=timezone.now())
        self.manager = User.objects.create_user("site", password="pw-for-tests-only", is_staff=True)
        self.manager.groups.add(Group.objects.get(name=MANAGER_GROUP))
        self.mine.managers.add(self.manager)
        self.client.force_login(self.manager)

    def sale(self, phone, router, amount, receipt):
        payment = Payment.objects.create(phone=phone, plan=self.plan, amount=amount, router=router,
                                         status=Payment.Status.SUCCESS, mpesa_receipt=receipt)
        customer = Customer.objects.create(phone=phone)
        sub = Subscription.objects.create(customer=customer, plan=self.plan, payment=payment, router=router,
                                          radius_password="1234", expires_at=timezone.now() + timedelta(hours=1))
        sms = SmsMessage.objects.create(phone=phone, subscription=sub)
        return {"payment": payment, "customer": customer, "subscription": sub, "sms": sms}

    def page(self, name):
        return self.client.get(reverse(f"admin:{name}_changelist")).content.decode()

    def test_lists_show_only_their_router(self):
        for name, mine, theirs in (("payments_payment", "MINE0001", "THEIRS01"),
                                   ("customers_customer", "254711111111", "254722222222"),
                                   ("customers_subscription", "254711111111", "254722222222"),
                                   ("payments_smsmessage", "254711111111", "254722222222"),
                                   ("reports_onlineuser", "254711111111", "254722222222"),
                                   ("routers_router", "kata-kiu", "router-1")):
            with self.subTest(name):
                html = self.page(name)
                self.assertIn(mine, html)
                self.assertNotIn(theirs, html)
        self.assertNotIn("10.8.0.2", self.page("reports_onlineuser"))  # no IP filter listing other sites

    def test_other_routers_records_cannot_be_opened(self):
        for key in ("payment", "customer", "subscription", "sms"):
            with self.subTest(key):
                self.assertEqual(self.client.get(url(self.a[key])).status_code, 200)
                resp = self.client.get(url(self.b[key]), follow=True)
                self.assertNotIn(self.b["payment"].phone, resp.content.decode())
        resp = self.client.get(url(self.theirs), follow=True)
        self.assertNotIn("10.8.0.2", resp.content.decode())

    def test_totals_cover_only_their_router(self):
        html = self.client.get(reverse("admin:index")).content.decode()
        self.assertIn("KES 10", html)
        self.assertNotIn("KES 30", html)
        self.assertNotIn("KES 40", html)
        self.assertNotIn("THEIRS01", html)
        report = self.page("reports_salesreport")
        self.assertIn("kata-kiu", report)
        self.assertNotIn("router-1", report)
        self.assertNotIn("Unknown", report)

    def test_view_only(self):
        self.assertEqual(self.client.get(url(self.plan, "add")).status_code, 403)
        resp = self.client.post(url(self.a["subscription"]), {"status": "cancelled"})
        self.assertEqual(resp.status_code, 403)
        self.a["subscription"].refresh_from_db()
        self.assertEqual(self.a["subscription"].status, "active")
        request = self.client.get(reverse("admin:index")).wsgi_request
        for model, model_admin in admin.site._registry.items():
            if model_admin.has_view_permission(request):
                with self.subTest(model._meta.label):
                    self.assertEqual(model_admin.get_actions(request), {})
                    self.assertFalse(model_admin.has_add_permission(request))
                    self.assertFalse(model_admin.has_change_permission(request))
                    self.assertFalse(model_admin.has_delete_permission(request))

    def test_sidebar_hides_pages_they_cannot_open(self):
        html = self.client.get(reverse("admin:index")).content.decode()
        for shown in ("payments_payment", "monitoring_alert", "monitoring_routercheck"):
            self.assertIn(reverse(f"admin:{shown}_changelist"), html)
        self.assertRegex(html, r'href="/admin/"[^>]*>\s*<span[^>]*>\s*dashboard\s*</span>')
        for hidden in ("payments_mpesacallback", "radius_radacct", "auth_user", "ads_campaign",
                       "monitoring_report"):
            self.assertNotIn(reverse(f"admin:{hidden}_changelist"), html)
        self.assertEqual(self.client.get(reverse("admin:radius_radacct_changelist")).status_code, 403)

    def test_customer_page_shows_only_purchases_here(self):
        Subscription.objects.create(customer=self.a["customer"], plan=self.plan, router=self.theirs,
                                    radius_password="9999", expires_at=timezone.now() + timedelta(days=2))
        html = self.client.get(url(self.a["customer"])).content.decode()
        self.assertIn("kata-kiu", html)
        self.assertNotIn("router-1", html)
        listing = self.page("customers_customer")
        until_mine = f"{timezone.localtime(self.a['subscription'].expires_at):%d %b %H:%M}"
        self.assertIn(f"1 Hour until {until_mine}", listing)

    def test_manager_without_routers_sees_nothing(self):
        self.mine.managers.clear()
        self.assertNotIn("MINE0001", self.page("payments_payment"))
        self.assertIn("KES 0", self.client.get(reverse("admin:index")).content.decode())

    def test_superuser_sees_everything(self):
        self.client.force_login(User.objects.create_superuser("boss", "b@example.test", "pw-for-tests-only"))
        self.assertIn("THEIRS01", self.page("payments_payment"))
        self.assertIn("KES 40", self.client.get(reverse("admin:index")).content.decode())
        self.assertIn("managers", self.client.get(url(self.mine)).content.decode())
