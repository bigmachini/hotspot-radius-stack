from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.customers.models import Customer, Subscription
from apps.customers.services import activate_from_payment
from apps.payments.models import Payment
from apps.plans.models import Plan
from apps.radius.models import RadAcct

from .models import Router
from .services import router_by_identity
from .tasks import fill_recent_routers

MAC = "0A:31:D1:98:5C:66"


class RouterTests(TestCase):
    def setUp(self):
        cache.clear()
        self.shop = Router.objects.create(name="kwetu-kwao", wg_peer_name="kwetu", tunnel_ip="10.8.0.4")
        self.other = Router.objects.create(name="router-1", wg_peer_name="router-1", tunnel_ip="10.8.0.2")
        self.plan = Plan.objects.create(name="3 Hours", slug="rt3", price_kes=20, duration_minutes=180)
        self.plan.router_prices.create(router=self.shop)
        self.n = 0

    def purchase(self, phone="254711234567", days_ago=0, mac=MAC, **kwargs):
        self.n += 1
        payment = Payment.objects.create(phone=phone, plan=self.plan, amount=20, mac_address=mac, status="success",
                                         checkout_request_id=f"ws_{self.n}", **kwargs)
        sub = activate_from_payment(payment)
        at = timezone.now() - timedelta(days=days_ago)
        Subscription.objects.filter(pk=sub.pk).update(starts_at=at, created_at=at, expires_at=at + timedelta(hours=3))
        sub.refresh_from_db()
        return sub

    def session(self, sub, ip, minutes=1, length=None, mac=MAC):
        self.n += 1
        start = sub.starts_at + timedelta(minutes=minutes)
        RadAcct.objects.create(acctsessionid=str(self.n), acctuniqueid=str(self.n), username=sub.radius_username,
                               nasipaddress=ip, acctstarttime=start, callingstationid=mac,
                               acctstoptime=start + timedelta(minutes=length) if length else None)

    def routers(self, sub):
        sub.refresh_from_db()
        sub.payment.refresh_from_db()
        return sub.router, sub.payment.router

    def test_identity_ignores_case_and_spaces(self):
        for identity in ("kwetu-kwao", "Kwetu-Kwao", " kwetu-kwao "):
            self.assertEqual(router_by_identity(identity), self.shop, identity)
        self.assertIsNone(router_by_identity(""))
        with self.assertLogs("apps.routers.services", "WARNING") as logs:
            self.assertIsNone(router_by_identity("fran-beauty-parlour"))
        self.assertIn("fran-beauty-parlour", logs.output[0])

    def test_name_check_finds_a_router_whose_name_never_matches(self):
        self.purchase(router=self.shop)                 # kwetu-kwao's name matched
        lost = self.purchase(phone="254722000111")      # bought at router-1, name didn't match
        self.session(lost, "10.8.0.2")
        out = StringIO()
        call_command("check_router_names", "--no-rest", stdout=out)
        lines = out.getvalue().splitlines()
        self.assertTrue(any(line.startswith("OK") and "kwetu-kwao" in line for line in lines), lines)
        self.assertTrue(any(line.startswith("FIX") and "router-1" in line and "1 bought there" in line
                            for line in lines), lines)

    def test_name_check_reads_identity_from_the_router(self):
        from .services import router_name_report
        rows = router_name_report(read_identity=lambda r: "Kwetu-Kwao" if r == self.shop else "kata-kiu")
        by_name = {row["router"].name: row["identity_matches"] for row in rows}
        self.assertEqual(by_name, {"kwetu-kwao": True, "router-1": False})

    @mock.patch("apps.payments.daraja.stk_push", return_value={"CheckoutRequestID": "ws_r", "MerchantRequestID": "m"})
    def test_purchase_records_the_router(self, _push):
        self.client.get("/", {"router": "Kwetu-Kwao", "mac": MAC, "link_login": "http://10.10.0.1/login"})
        self.client.post("/buy/", {"plan": self.plan.pk, "phone": "0711234567"})
        payment = Payment.objects.get()
        self.assertEqual(payment.router, self.shop)
        self.assertEqual(activate_from_payment(payment).router, self.shop)

    def test_filled_from_the_first_session(self):
        sub = self.purchase()
        self.session(sub, "10.8.0.4", length=5)
        self.session(sub, "10.8.0.2", minutes=30)
        self.assertEqual(fill_recent_routers(), 1)
        self.assertEqual(self.routers(sub), (self.shop, self.shop))
        self.assertEqual(fill_recent_routers(), 0)  # nothing left to do

    def test_buying_device_counts_before_others(self):
        sub = self.purchase()
        self.session(sub, "10.8.0.2", minutes=1, mac="AA:AA:AA:AA:AA:AA")
        self.session(sub, "10.8.0.4", minutes=2, mac=MAC.lower())
        fill_recent_routers()
        self.assertEqual(self.routers(sub), (self.shop, self.shop))

    def test_top_up_while_online_uses_the_running_session(self):
        sub = self.purchase()
        self.session(sub, "10.8.0.4", minutes=-60)
        fill_recent_routers()
        self.assertEqual(self.routers(sub), (self.shop, self.shop))

    def test_sessions_outside_the_package_are_ignored(self):
        sub = self.purchase(days_ago=1)
        self.session(sub, "10.8.0.4", minutes=-60, length=10)   # ended before it was bought
        self.session(sub, "10.8.0.4", minutes=200)              # started after it ran out
        self.assertEqual(fill_recent_routers(), 0)
        self.assertEqual(self.routers(sub), (None, None))

    def test_never_changes_a_router_already_set(self):
        sub = self.purchase(router=self.other)
        Payment.objects.filter(pk=sub.payment_id).update(router=None)
        self.session(sub, "10.8.0.4")
        fill_recent_routers()
        self.assertEqual(self.routers(sub), (self.other, self.other))

    def test_command_fills_old_purchases_and_explains_the_rest(self):
        old = self.purchase(days_ago=30)
        self.session(old, "10.8.0.4")
        self.purchase(phone="254711234568", days_ago=30)  # never logged in
        unknown = self.purchase(phone="254711234569", days_ago=30)
        self.session(unknown, "10.8.0.9")
        self.assertEqual(fill_recent_routers(), 0)  # too old for the regular job

        def run(*args):
            out = StringIO()
            call_command("fill_routers", *args, stdout=out, no_color=True)
            return out.getvalue()
        self.assertIn("Would fill: 1", run("--dry-run"))
        self.assertEqual(self.routers(old), (None, None))
        text = run()
        self.assertIn("Filled: 1\n  kwetu-kwao: 1", text)
        self.assertIn("never logged in to the WiFi: 1", text)
        self.assertIn("tunnel IP 10.8.0.9: 1", text)
        self.assertEqual(self.routers(old), (self.shop, self.shop))
        self.assertIn("Filled: 0", run())
