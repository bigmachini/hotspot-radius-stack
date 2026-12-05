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
        self.assertIn("dst=https%3A%2F%2Fwww.google.com%2F", resp["Location"])  # not the phone's check URL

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


MB = 1024 * 1024


@override_settings(HOTSPOT_LOGIN_URL="http://wifi.example/login")
@mock.patch("apps.radius.services.bytes_used_since", return_value=300 * MB)
class CustomerStatusTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="24 Hours", slug="t24", price_kes=50, duration_minutes=1440,
                                            data_limit_mb=1000)
        self.customer = Customer.objects.create(phone="254712345678")
        self.sub = Subscription.objects.create(customer=self.customer, plan=self.plan, radius_password="123456",
                                               expires_at=timezone.now() + timedelta(hours=5, minutes=30))

    def login_with_pin(self, pin="123456"):
        return self.client.post("/me/", {"phone": "0712345678", "pin": pin})

    def test_unrecognised_visitor_sees_pin_form_not_status(self, _used):
        html = self.client.get("/me/").content.decode()
        self.assertIn("Show my package", html)
        self.assertNotIn("Time left", html)
        self.assertNotIn("Time left", self.client.get("/").content.decode())

    def test_phone_and_pin_shows_status_and_remembers_browser(self, _used):
        resp = self.login_with_pin()
        self.assertRedirects(resp, "/me/", fetch_redirect_response=False)
        cookie = resp.cookies["hs_customer"]
        self.assertTrue(cookie["httponly"])
        html = self.client.get("/me/").content.decode()
        self.assertIn("24 Hours", html)
        self.assertIn("5 h 29 min", html)
        self.assertIn("700 MB", html)  # data left
        self.assertIn("300 MB used of 1000 MB", html)
        # The home page now shows the status card and a top-up, prefilled with the phone.
        home = self.client.get("/").content.decode()
        self.assertIn("Time left", home)
        self.assertIn("Top up", home)
        self.assertIn('value="0712345678"', home)
        self.assertNotIn(">123456<", home)  # the PIN is never shown on the status card

    def test_wrong_pin_does_not_recognise(self, _used):
        resp = self.login_with_pin("000000")
        self.assertNotIn("hs_customer", resp.cookies)
        self.assertIn("PIN doesn&#x27;t match", resp.content.decode())

    def test_pin_guessing_is_limited(self, _used):
        for _ in range(5):
            self.login_with_pin("000000")
        resp = self.login_with_pin()  # even the right PIN is refused while locked
        self.assertNotIn("hs_customer", resp.cookies)
        self.assertIn("Too many wrong PINs", resp.content.decode())

    def test_forged_cookie_is_ignored(self, _used):
        self.client.cookies["hs_customer"] = str(self.customer.pk)
        self.assertIn("Show my package", self.client.get("/me/").content.decode())
        # MAC/IP from the URL are not trusted either.
        self.assertNotIn("Time left", self.client.get("/", {"mac": "AA:BB:CC:DD:EE:FF", "ip": "10.10.0.5"})
                         .content.decode())

    def test_forget_me_clears_cookie(self, _used):
        self.login_with_pin()
        self.client.post("/me/forget/")
        self.assertIn("Show my package", self.client.get("/me/").content.decode())

    def test_payment_success_remembers_browser(self, _used):
        from apps.payments.models import Payment
        p = Payment.objects.create(phone="254712345678", plan=self.plan, amount=50, checkout_request_id="ws_s",
                                   status=Payment.Status.SUCCESS)
        self.sub.payment = p
        self.sub.save()
        session = self.client.session
        session["payments"] = [p.pk]
        session.save()
        resp = self.client.get(f"/status/{p.pk}/")
        self.assertIn("hs_customer", resp.cookies)
        self.assertIn("Time left", self.client.get("/").content.decode())

    def test_recognised_customer_connects_without_pin(self, _used):
        self.login_with_pin()
        self.client.get("/", {"link_login": "http://wifi.example/login", "router": "router-1"})
        self.assertIn("Connect this device", self.client.get("/").content.decode())
        resp = self.client.post("/connect/")
        self.assertTrue(resp["Location"].startswith("http://wifi.example/login?"))
        self.assertIn("password=123456", resp["Location"])

    def test_connect_without_cookie_is_refused(self, _used):
        resp = self.client.post("/connect/")
        self.assertEqual(resp["Location"], "/")

    def test_expired_customer_sees_buy_prompt(self, _used):
        self.login_with_pin()
        self.sub.status = Subscription.Status.EXPIRED
        self.sub.save()
        html = self.client.get("/me/").content.decode()
        self.assertIn("no active package", html)
        self.assertIn("last one: 24 Hours", html)

    def test_unlimited_plan_shows_usage(self, _used):
        Plan.objects.filter(pk=self.plan.pk).update(data_limit_mb=None)
        self.login_with_pin()
        html = self.client.get("/me/").content.decode()
        self.assertIn("Unlimited", html)
        self.assertIn("300 MB used so far", html)

    def test_relogin_also_remembers_browser(self, _used):
        resp = self.client.post("/relogin/", {"phone": "0712345678", "pin": "123456"})
        self.assertIn("hs_customer", resp.cookies)


class ReceiptTextTests(TestCase):
    @override_settings(PORTAL_URL="https://wifi.kredoh.com")
    def test_receipt_has_package_expiry_pin_and_link(self):
        from apps.payments.tasks import receipt_text
        with mock.patch("apps.plans.signals.sync_plan_group"):
            plan = Plan.objects.create(name="7 Days", slug="t7", price_kes=250, duration_minutes=60)
        sub = Subscription.objects.create(customer=Customer.objects.create(phone="254700000001"), plan=plan,
                                          radius_password="654321", expires_at=timezone.now() + timedelta(days=7))
        text = receipt_text(sub, "TLK1ABC")
        self.assertIn("Paid TLK1ABC", text)
        self.assertIn("7 Days", text)
        self.assertIn("PIN 654321", text)
        self.assertIn("https://wifi.kredoh.com/me/", text)
        self.assertLessEqual(len(text), 160 * 2)

    def test_no_provider_sends_nothing(self):
        from apps.payments.sms import send_sms
        with override_settings(SMS={"PROVIDER": "", "USERNAME": "", "API_KEY": "", "SENDER_ID": ""}), \
                mock.patch("apps.payments.sms.requests.post") as post:
            self.assertFalse(send_sms("254700000001", "hi"))
        post.assert_not_called()


class HeaderPillTests(TestCase):
    def test_already_paid_pill_links_to_relogin(self):
        html = self.client.get("/").content.decode()
        self.assertIn('href="#relogin" id="pill-relogin"', html)
        self.assertIn('id="relogin"', html)


@mock.patch("apps.radius.services.bytes_used_since", return_value=0)
class AppLinkTests(TestCase):
    APP = "play.google.com/store/apps/details?id=com.kredoh.app"

    def test_footer_links_to_app(self, _used):
        self.assertIn(self.APP, self.client.get("/").content.decode())

    def test_status_page_shows_app_card(self, _used):
        from django.core.cache import cache
        cache.clear()
        with mock.patch("apps.plans.signals.sync_plan_group"):
            plan = Plan.objects.create(name="1 Hour", slug="app1", price_kes=10, duration_minutes=60)
        c = Customer.objects.create(phone="254712345670")
        Subscription.objects.create(customer=c, plan=plan, radius_password="111111",
                                    expires_at=timezone.now() + timedelta(hours=1))
        self.client.post("/me/", {"phone": "0712345670", "pin": "111111"})
        html = self.client.get("/me/").content.decode()
        self.assertIn("Get the Kredoh app", html)
        self.assertIn('class="applink"', html)
        self.assertIn("google-play-badge", html)


class AppLinkTemplateTests(TestCase):
    def test_comment_is_not_rendered(self):
        from django.template.loader import render_to_string
        html = render_to_string("portal/_app_link.html")
        self.assertNotIn("walled garden", html)
        self.assertIn("Get it on Google Play", html)


class DoubleTapTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="1 Hour", slug="dt1", price_kes=10, duration_minutes=60)

    def buy(self, client=None):
        return (client or self.client).post("/buy/", {"plan": self.plan.pk, "phone": "0712345678"})

    @mock.patch("apps.payments.daraja.stk_push", return_value={"CheckoutRequestID": "ws_dt", "MerchantRequestID": "m"})
    def test_second_tap_reuses_pending_payment(self, push):
        from apps.payments.models import Payment
        first = self.buy()
        second = self.buy()
        self.assertEqual(push.call_count, 1)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(first["Location"], second["Location"])

    @mock.patch("apps.payments.daraja.stk_push", return_value={"CheckoutRequestID": "ws_dt2", "MerchantRequestID": "m"})
    def test_other_browser_is_refused_and_cannot_see_payment(self, push):
        from django.test import Client
        self.buy()
        other = self.buy(Client())
        self.assertEqual(other["Location"], "/")
        self.assertEqual(push.call_count, 1)

    @mock.patch("apps.payments.daraja.stk_push", side_effect=[{"CheckoutRequestID": "ws_dt3a", "MerchantRequestID": "m"},
                                                              {"CheckoutRequestID": "ws_dt3b", "MerchantRequestID": "m"}])
    def test_can_pay_again_after_cancel(self, push):
        from apps.payments.models import Payment
        self.buy()
        Payment.objects.update(status=Payment.Status.CANCELLED)
        from django.core.cache import cache
        cache.clear()  # the 15 s double-tap lock has passed
        self.buy()
        self.assertEqual(push.call_count, 2)

    @mock.patch("apps.payments.daraja.stk_push")
    def test_failed_push_releases_lock(self, push):
        from apps.payments.daraja import DarajaError
        push.side_effect = [DarajaError("down"), {"CheckoutRequestID": "ws_dt4", "MerchantRequestID": "m"}]
        self.buy()
        self.buy()
        self.assertEqual(push.call_count, 2)

    def test_pay_button_blocks_after_tap(self):
        html = self.client.get("/").content.decode()
        self.assertIn('id="pay-btn"', html)
        self.assertIn("btn.disabled = true", html)
