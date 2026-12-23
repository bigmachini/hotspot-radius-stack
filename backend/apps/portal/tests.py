from datetime import timedelta
from unittest import mock

from django.conf import settings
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
        self.assertIn('value="0712 345 678"', home)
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
        html = self.client.get("/me/").content.decode()  # package ended: logged out
        self.assertIn("Show my package", html)
        self.assertNotIn("last one: 24 Hours", html)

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
    def text(self, plan_name, receipt="TLK1ABC234"):
        from datetime import datetime

        from apps.payments.tasks import receipt_text
        plan = Plan(name=plan_name, slug="t7", price_kes=250, duration_minutes=60)
        sub = Subscription(customer=Customer(phone="254711234567"), plan=plan, radius_password="4821",
                           expires_at=timezone.make_aware(datetime(2026, 12, 10, 14, 30)))
        with override_settings(PORTAL_URL="https://wifi.kredoh.com"):
            text = receipt_text(sub, receipt)
        self.assertLessEqual(len(text), 130)
        self.assertTrue(text.isascii())
        return text

    def test_receipt_wording(self):
        self.assertEqual(self.text("3 Hours"),
                         "Kredoh WiFi: 3 Hours active until 10 Dec 14:30. Login: 0711234567, PIN 4821. "
                         "Ref TLK1ABC234. Top up: wifi.kredoh.com/me/")
        self.assertEqual(self.text("3 Hours", receipt=""),
                         "Kredoh WiFi: 3 Hours active until 10 Dec 14:30. Login: 0711234567, PIN 4821. "
                         "Top up: wifi.kredoh.com/me/")

    def test_receipt_always_fits_one_sms(self):
        for name in ("Weekend Family Bundle 48h", "X" * 60, "Caf\u00e9 \U0001f389 \u2013 [Special]`"):
            for receipt in ("TLK1ABC234", "R" * 20, ""):
                with self.subTest(name=name, receipt=receipt):
                    text = self.text(name, receipt)
                    self.assertIn("Login: 0711234567, PIN 4821.", text)
                    self.assertIn("wifi.kredoh.com/me", text)

    def test_long_receipt_is_shortened_in_order(self):
        end = " active until 10 Dec 14:30. Login: 0711234567, PIN 4821. "
        self.assertEqual(self.text("N" * 30), f"Kredoh WiFi: {'N' * 30}{end}Top up: wifi.kredoh.com/me/")
        self.assertEqual(self.text("N" * 40), f"Kredoh WiFi: {'N' * 40}{end}wifi.kredoh.com/me")
        self.assertEqual(self.text("N" * 60), f"Kredoh WiFi: {'N' * 42}{end}wifi.kredoh.com/me")

    def test_plan_name_keeps_to_plain_sms_characters(self):
        self.assertIn("WiFi: Cafe - Special active", self.text("Caf\u00e9 \U0001f389 \u2013 [Special]`"))

    def test_no_provider_sends_nothing(self):
        from apps.payments.sms import send_sms
        with override_settings(SMS={"PROVIDER": "", "USERNAME": "", "API_KEY": "", "SENDER_ID": ""}), \
                mock.patch("apps.payments.sms.requests.post") as post, \
                self.assertLogs("apps.payments.sms", "INFO") as logs:
            self.assertFalse(send_sms("254700000001", "PIN 4821").ok)
        post.assert_not_called()
        self.assertNotIn("4821", "".join(logs.output))  # PINs stay out of the logs


class HeaderPillTests(TestCase):
    def test_already_paid_pill_links_to_relogin(self):
        html = self.client.get("/").content.decode()
        self.assertIn('href="#relogin" id="pill-relogin"', html)
        self.assertIn('id="relogin"', html)


@mock.patch("apps.radius.services.bytes_used_since", return_value=0)
class ReturningCustomerButtonsTests(TestCase):
    """The Buy now tiles and the Already paid tab do these jobs for a recognised customer."""
    PILL = 'id="pill-relogin"'
    BUY = ">Buy a package</a>"

    def setUp(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="1 Hour", slug="rc1", price_kes=10, duration_minutes=60)
        self.customer = Customer.objects.create(phone="254712345671")

    def subscribe(self, **kwargs):
        Subscription.objects.create(customer=self.customer, plan=self.plan, radius_password="1111", **kwargs)

    def get(self, path="/"):
        from django.http import HttpResponse
        from django.test import RequestFactory

        from . import customer as me_cookie
        response = HttpResponse()
        me_cookie.remember(RequestFactory().get("/"), response, self.customer)
        self.client.cookies[me_cookie.COOKIE] = response.cookies[me_cookie.COOKIE].value
        return self.client.get(path).content.decode()

    def test_no_active_package(self, _used):
        self.subscribe(status=Subscription.Status.EXPIRED, expires_at=timezone.now() - timedelta(hours=1))
        html = self.get()  # package ended: logged out, the page is the one strangers see
        self.assertNotIn("Welcome back", html)
        self.assertIn(self.PILL, html)
        self.assertIn(">Buy now</button>", html)
        self.assertIn('id="tab-relogin"', html)

    def test_active_package_keeps_its_buttons(self, _used):
        self.subscribe(expires_at=timezone.now() + timedelta(hours=1))
        self.get("/?link_login=http://10.10.0.1/login")  # logs in by itself the first time
        html = self.get("/?link_login=http://10.10.0.1/login")
        self.assertIn("Connect this device", html)
        self.assertIn(">Top up</a>", html)
        self.assertNotIn(self.PILL, html)

    def test_my_package_page_keeps_buy_link(self, _used):
        self.assertIn(self.BUY, self.get("/me/"))  # no plan tiles there

    def test_anonymous_visitor_keeps_header_button(self, _used):
        html = self.client.get("/").content.decode()
        self.assertIn(self.PILL, html)
        self.assertNotIn("Welcome back", html)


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


LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "pin-tests"}}


class FourDigitPinTests(TestCase):
    def test_new_pin_is_four_digits(self):
        from apps.customers.models import new_pin
        for _ in range(200):
            self.assertRegex(new_pin(), r"^\d{4}$")

    def test_relogin_form_accepts_four_and_six_digits(self):
        from .forms import ReloginForm
        for pin in ("0427", "583330"):
            self.assertTrue(ReloginForm({"phone": "0712345678", "pin": pin}).is_valid(), pin)
        for pin in ("123", "12345", "12a4"):
            form = ReloginForm({"phone": "0712345678", "pin": pin})
            self.assertFalse(form.is_valid(), pin)
            self.assertIn("pin", form.errors)


@override_settings(CACHES=LOCMEM, HOTSPOT_LOGIN_URL="http://10.10.0.1/login",
                   MPESA={**settings.MPESA, "CALLBACK_TOKEN": "cb-token"})
class FourDigitPurchaseTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.plan = Plan.objects.create(name="1 Hour", slug="pin1", price_kes=10, duration_minutes=60)

    @mock.patch("apps.payments.services._queue_receipt")
    @mock.patch("apps.payments.daraja.stk_push", return_value={"CheckoutRequestID": "ws_pin", "MerchantRequestID": "m"})
    def test_purchase_gives_four_digit_pin_in_radcheck(self, _push, _receipt):
        import json
        from apps.payments.models import Payment
        from apps.radius.models import RadCheck
        resp = self.client.post("/buy/", {"plan": self.plan.pk, "phone": "0712345678"})
        payment = Payment.objects.get()
        self.assertEqual(resp["Location"], f"/wait/{payment.pk}/")
        body = {"Body": {"stkCallback": {
            "MerchantRequestID": "m", "CheckoutRequestID": "ws_pin", "ResultCode": 0, "ResultDesc": "OK",
            "CallbackMetadata": {"Item": [{"Name": "Amount", "Value": 10},
                                          {"Name": "MpesaReceiptNumber", "Value": "TLKPIN1"}]}}}}
        with self.captureOnCommitCallbacks(execute=True):
            cb = self.client.post("/mpesa/callback/cb-token/", json.dumps(body), content_type="application/json")
        self.assertEqual(cb.status_code, 200)
        sub = Subscription.objects.get(payment=payment)
        self.assertRegex(sub.radius_password, r"^\d{4}$")
        radcheck = RadCheck.objects.get(username="254712345678", attribute="Cleartext-Password")
        self.assertEqual(radcheck.value, sub.radius_password)
        status = self.client.get(f"/status/{payment.pk}/").json()
        self.assertEqual(status["pin"], sub.radius_password)
        self.assertIn(f"password={sub.radius_password}", status["login_url"])


@override_settings(CACHES=LOCMEM, HOTSPOT_LOGIN_URL="http://10.10.0.1/login")
class OldPinAndLockoutTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        plan = Plan.objects.create(name="1 Hour", slug="pin2", price_kes=10, duration_minutes=60)
        self.customer = Customer.objects.create(phone="254712345678")
        self.sub = Subscription.objects.create(customer=self.customer, plan=plan, radius_password="583330",
                                               expires_at=timezone.now() + timedelta(hours=1))

    def relogin(self, pin):
        return self.client.post("/relogin/", {"phone": "0712345678", "pin": pin})

    def test_old_six_digit_pin_still_logs_in(self):
        resp = self.relogin("583330")
        self.assertTrue(resp["Location"].startswith("http://10.10.0.1/login?"))
        self.assertIn("password=583330", resp["Location"])
        self.assertIn("dst=https%3A%2F%2Fwww.google.com%2F", resp["Location"])

    def test_four_digit_pin_logs_in(self):
        Subscription.objects.filter(pk=self.sub.pk).update(radius_password="0427")
        resp = self.relogin("0427")
        self.assertIn("password=0427", resp["Location"])

    def test_five_wrong_pins_lock_out_even_the_right_pin(self):
        for _ in range(5):
            self.assertEqual(self.relogin("0000")["Location"], "/")
        resp = self.relogin("583330")
        self.assertEqual(resp["Location"], "/")
        msgs = [str(m) for m in self.client.get("/").context["messages"]]
        self.assertTrue(any("Too many wrong PINs" in m for m in msgs), msgs)


class PlanCardTests(TestCase):
    def setUp(self):
        self.plan = Plan.objects.create(name="24 Hours", slug="t24", price_kes=50, duration_minutes=1440,
                                        rate_limit="3M/8M", devices=2, is_popular=True)

    def test_card_shows_buy_now_speed_devices_and_tag(self):
        html = self.client.get("/").content.decode()
        self.assertIn(f'name="plan" value="{self.plan.pk}"', html)
        self.assertIn("Buy now", html)
        self.assertIn("Up to 8 Mbps", html)
        self.assertIn("2 devices", html)
        self.assertIn("Most popular", html)

    def test_buy_now_without_number_reopens_sheet_for_that_plan(self):
        # Without JavaScript, Buy now posts only the plan: ask for the number, don't charge.
        with mock.patch("apps.payments.daraja.stk_push") as push:
            html = self.client.post("/buy/", {"plan": self.plan.pk}).content.decode()
        push.assert_not_called()
        self.assertIn('id="pay-sheet" aria-labelledby="sheet-title" open data-reopen', html)
        self.assertIn('<span id="sheet-name">24 Hours</span>', html)

    def test_speed_label(self):
        self.assertEqual(Plan(rate_limit="2M/5M").speed_label, "5 Mbps")
        self.assertEqual(Plan(rate_limit="256k/512k").speed_label, "512 kbps")
        self.assertEqual(Plan(rate_limit="").speed_label, "")


class PhoneFormatTests(TestCase):
    STYLES = ("0711234567", "711234567", "254711234567", "+254711234567", "0711 234 567", "0711-234-567",
              "+254 711 234 567", "2540711234567", "+254 0711 234567", "+254 0711 234 567", "00254711234567",
              "0711.234.567", "(0711) 234567", "\u202a+254 711 234 567\u202c")
    WRONG = ("", "071123456", "07112345678", "25471123456", "0811234567", "+255711234567", "0711o34567",
             "+0711234567", "0254711234567")

    def test_every_style_becomes_254(self):
        from .forms import ReloginForm
        for phone in self.STYLES:
            with self.subTest(phone=phone):
                form = ReloginForm({"phone": phone, "pin": "4821"})
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.cleaned_data["phone"], "254711234567")

    def test_wrong_numbers_are_refused(self):
        from apps.customers.phone import normalize_msisdn
        for phone in self.WRONG:
            with self.subTest(phone=phone):
                self.assertIsNone(normalize_msisdn(phone))

    def test_display(self):
        from apps.customers.phone import display_format
        self.assertEqual(display_format("254711234567"), "0711 234 567")
        self.assertEqual(display_format("free3ca49cf9"), "free3ca49cf9")

    def test_login_box_has_a_hint(self):
        for path in ("/", "/me/"):
            html = self.client.get(path).content.decode()
            self.assertIn('placeholder="07XX XXX XXX"', html[html.index("Phone number"):])

    def test_payment_page_shows_the_local_number(self):
        from apps.payments.models import Payment
        plan = Plan.objects.create(name="1 Hour", slug="pf1", price_kes=10, duration_minutes=60)
        payment = Payment.objects.create(phone="254711234567", plan=plan, amount=10, status=Payment.Status.SUCCESS)
        Subscription.objects.create(customer=Customer.objects.create(phone="254711234567"), plan=plan,
                                    payment=payment, radius_password="4821",
                                    expires_at=timezone.now() + timedelta(hours=1))
        session = self.client.session
        session["payments"] = [payment.pk]
        session.save()
        html = self.client.get(f"/wait/{payment.pk}/").content.decode()
        self.assertIn("to 0711 234 567.", html)
        self.assertNotIn("254711234567", html)
        status = self.client.get(f"/status/{payment.pk}/").json()
        self.assertEqual((status["phone"], status["username"]), ("0711 234 567", "254711234567"))
        self.assertIn("username=254711234567", status["login_url"])  # the WiFi login still needs 254


@override_settings(HOTSPOT_LOGIN_URL="http://login.kredoh.com/login")
class RefusedLoginTests(TestCase):
    def page(self, error):
        resp = self.client.get("/", {"link_login": "http://10.10.0.1/login", "mac": "AA:BB:CC:DD:EE:FF",
                                     "router": "shop1", "login_error": error})
        return resp, [str(m) for m in resp.context["messages"]]

    def test_second_phone_is_told_to_log_out_the_first(self):
        resp, shown = self.page("no more sessions are allowed for user 254712345678")
        self.assertEqual(len(shown), 1)
        self.assertIn("already in use on another phone. Log out there first", shown[0])
        self.assertIn("http://login.kredoh.com/status", shown[0])
        html = resp.content.decode()
        self.assertLess(html.index("already in use on another phone"), html.index('id="buy"'))  # above the packages
        self.assertEqual(self.client.session["hotspot"]["link_login"], "http://10.10.0.1/login")

    def test_other_errors(self):
        for error, text in (("invalid username or password", "didn't accept that phone number and PIN"),
                            ("RADIUS server is not responding", "isn't answering"),
                            ("$(error-orig-esc)", "Please try again")):
            with self.subTest(error=error):
                self.assertIn(text, self.page(error)[1][0])

    def test_text_from_the_url_is_never_shown(self):
        resp, _ = self.page("<b>Send money to 0700000000</b>")
        self.assertNotIn("Send money", resp.content.decode())

    def test_no_message_without_an_error(self):
        self.assertEqual(self.page("")[1], [])


class CustomerCareTests(TestCase):
    def pages(self):
        from apps.payments.models import Payment
        plan = Plan.objects.create(name="1 Hour", slug="cc1", price_kes=10, duration_minutes=60)
        payment = Payment.objects.create(phone="254711234567", plan=plan, amount=10, status=Payment.Status.PENDING)
        session = self.client.session
        session["payments"] = [payment.pk]
        session.save()
        return [self.client.get(p).content.decode() for p in ("/", "/me/", f"/wait/{payment.pk}/")]

    def test_phone_and_email_on_bundles_status_and_payment_pages(self):
        for html in self.pages():
            self.assertIn('<a href="tel:+254753242124">0753 242 124</a>', html)
            self.assertIn('<a href="mailto:info@bigmachini.net">info@bigmachini.net</a>', html)

    @override_settings(SUPPORT_PHONE="", SUPPORT_EMAIL="")
    def test_hidden_when_both_empty(self):
        for html in self.pages():
            self.assertNotIn('id="care"', html)

    @override_settings(SUPPORT_PHONE="")
    def test_email_only(self):
        html = self.pages()[0]
        self.assertIn("mailto:info@bigmachini.net", html)
        self.assertNotIn("tel:", html[html.index('id="care"'):html.index("</footer>")])


@override_settings(PORTAL_REQUIRE_HOTSPOT=True)
class HotspotOnlyBuyingTests(TestCase):
    """With PORTAL_REQUIRE_HOTSPOT on, only phones that came through one of our hotspots can buy."""

    def setUp(self):
        from django.core.cache import cache

        from apps.routers.models import Router
        cache.clear()
        self.router = Router.objects.create(name="kwetu-kwao", wg_peer_name="kwetu", tunnel_ip="10.8.0.4")
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="1 Hour", slug="hs1", price_kes=10, duration_minutes=60)
        self.plan.router_prices.create(router=self.router)  # sold at this router

    def buy(self):
        return self.client.post("/buy/", {"plan": self.plan.pk, "phone": "0712345678"})

    @mock.patch("apps.payments.daraja.stk_push")
    def test_opened_directly_cannot_buy(self, push):
        html = self.client.get("/").content.decode()
        self.assertIn('id="need-hotspot"', html)
        self.assertIn("Connect to a Kredoh WiFi hotspot to buy", html)
        self.assertIn(" disabled>Buy now", html)
        response = self.buy()  # the endpoint refuses too, not just the page
        self.assertEqual(response["Location"], "/")
        push.assert_not_called()

    @mock.patch("apps.payments.daraja.stk_push")
    def test_unknown_router_name_cannot_buy(self, push):
        with self.assertLogs("apps.routers.services", "WARNING"):
            self.client.get("/", {"router": "someone-else", "link_login": "http://10.10.0.1/login"})
            self.buy()
        push.assert_not_called()

    @mock.patch("apps.payments.daraja.stk_push")
    def test_name_without_login_link_cannot_buy(self, push):
        self.client.get("/", {"router": "kwetu-kwao"})
        self.buy()
        push.assert_not_called()

    @mock.patch("apps.payments.daraja.stk_push", return_value={"CheckoutRequestID": "ws_hs", "MerchantRequestID": "m"})
    def test_through_our_hotspot_can_buy(self, push):
        from apps.payments.models import Payment
        html = self.client.get("/", {"router": "Kwetu-Kwao", "link_login": "http://10.10.0.1/login",
                                     "mac": "0A:31:D1:98:5C:66"}).content.decode()
        self.assertNotIn('id="need-hotspot"', html)
        self.buy()
        push.assert_called_once()
        self.assertEqual(Payment.objects.get().router, self.router)

    @mock.patch("apps.payments.daraja.stk_push", return_value={"CheckoutRequestID": "ws_staff", "MerchantRequestID": "m"})
    def test_staff_can_buy_for_testing(self, push):
        from django.contrib.auth import get_user_model
        staff = get_user_model().objects.create_user("tester", password="x", is_staff=True)
        self.client.force_login(staff)
        self.assertNotIn('id="need-hotspot"', self.client.get("/").content.decode())
        self.buy()
        push.assert_called_once()

    def test_already_paid_login_stays_open(self):
        html = self.client.get("/").content.decode()
        self.assertIn('action="/relogin/"', html)

    @override_settings(PORTAL_REQUIRE_HOTSPOT=False)
    @mock.patch("apps.payments.daraja.stk_push", return_value={"CheckoutRequestID": "ws_off", "MerchantRequestID": "m"})
    def test_off_by_default_anyone_can_buy(self, push):
        self.assertNotIn('id="need-hotspot"', self.client.get("/").content.decode())
        self.buy()
        push.assert_called_once()

    def hotspot_visit(self):
        self.client.get("/", {"router": "kwetu-kwao", "link_login": "http://10.10.0.1/login"})

    @mock.patch("apps.payments.daraja.stk_push")
    def test_hotspot_visit_long_ago_must_reconnect(self, push):
        self.hotspot_visit()
        with mock.patch("apps.portal.views.time.time", return_value=__import__("time").time() + 2 * 3600 + 60):
            html = self.client.get("/").content.decode()
            self.assertIn("Reconnect to the Kredoh WiFi and try again.", html)
            self.buy()
        push.assert_not_called()

    @mock.patch("apps.payments.daraja.stk_push", return_value={"CheckoutRequestID": "ws_hs2", "MerchantRequestID": "m"})
    def test_coming_through_again_renews_the_time(self, push):
        import time as clock
        later = clock.time() + 3 * 3600
        self.hotspot_visit()
        with mock.patch("apps.portal.views.time.time", return_value=later):
            self.hotspot_visit()  # back on the WiFi: the router sends them here again
            self.buy()
        push.assert_called_once()

    @mock.patch("apps.payments.daraja.stk_push")
    def test_old_session_without_a_time_must_reconnect(self, push):
        session = self.client.session
        session["hotspot"] = {"router": "kwetu-kwao", "link_login": "http://10.10.0.1/login"}
        session.save()
        self.buy()
        push.assert_not_called()

    @mock.patch("apps.payments.daraja.stk_push", return_value={"CheckoutRequestID": "ws_hs3", "MerchantRequestID": "m"})
    def test_staff_bypass_ignores_the_age(self, push):
        from django.contrib.auth import get_user_model
        self.client.force_login(get_user_model().objects.create_user("t2", password="x", is_staff=True))
        self.buy()
        push.assert_called_once()


@override_settings(HOTSPOT_LOGIN_URL="http://10.10.0.1/login")
@mock.patch("apps.radius.services.bytes_used_since", return_value=0)
class AutoReloginTests(TestCase):
    """A phone the router sends back to the portal logs in again by itself while its package
    is active; an ended package logs the customer out and forgets the saved phone and PIN."""
    FROM_ROUTER = {"link_login": "http://10.10.0.1/login", "router": "router-1", "dst": "http://example.com/"}

    def setUp(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="1 Hour", slug="ar1", price_kes=10, duration_minutes=60)
        self.customer = Customer.objects.create(phone="254712345672")
        self.sub = Subscription.objects.create(customer=self.customer, plan=self.plan, radius_password="4321",
                                               expires_at=timezone.now() + timedelta(hours=1))

    def recognise(self):
        from django.http import HttpResponse
        from django.test import RequestFactory

        from . import customer as me_cookie
        response = HttpResponse()
        me_cookie.remember(RequestFactory().get("/"), response, self.customer)
        self.client.cookies[me_cookie.COOKIE] = response.cookies[me_cookie.COOKIE].value

    def expire(self):
        self.sub.status = Subscription.Status.EXPIRED
        self.sub.expires_at = timezone.now() - timedelta(minutes=1)
        self.sub.save()

    def test_recognised_phone_is_logged_in_straight_away(self, _used):
        self.recognise()
        resp = self.client.get("/", self.FROM_ROUTER)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["Location"].startswith("http://10.10.0.1/login?"))
        self.assertIn("password=4321", resp["Location"])

    def test_only_once_so_a_refusing_router_cannot_loop(self, _used):
        self.recognise()
        self.assertEqual(self.client.get("/", self.FROM_ROUTER).status_code, 302)
        again = self.client.get("/", self.FROM_ROUTER)
        self.assertEqual(again.status_code, 200)
        self.assertIn("Connect this device", again.content.decode())  # the button still works

    def test_router_refusal_shows_the_error_and_stops(self, _used):
        self.recognise()
        resp = self.client.get("/", {**self.FROM_ROUTER, "login_error": "no more sessions are allowed for user"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.client.get("/", self.FROM_ROUTER).status_code, 200)

    def test_not_from_the_router_no_auto_login(self, _used):
        self.recognise()
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_saved_pin_in_browser_is_submitted_once(self, _used):
        html = self.client.get("/", self.FROM_ROUTER).content.decode()
        self.assertIn("Reconnecting you…", html)
        self.assertIn("f.submit()", html)
        self.assertNotIn("f.submit()", self.client.get("/", self.FROM_ROUTER).content.decode())
        self.assertNotIn("f.submit()", self.client.get("/").content.decode())  # off the hotspot

    def test_expired_package_logs_out_and_forgets(self, _used):
        self.recognise()
        self.expire()
        resp = self.client.get("/", self.FROM_ROUTER)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn('localStorage.removeItem("hotspot_login")', html)
        self.assertNotIn("Welcome back", html)
        self.assertEqual(resp.cookies["hs_customer"].value, "")
        self.assertNotIn("f.submit()", html)

    def test_expired_on_my_package_logs_out_and_forgets(self, _used):
        self.recognise()
        self.expire()
        resp = self.client.get("/me/")
        self.assertIn('localStorage.removeItem("hotspot_login")', resp.content.decode())
        self.assertIn("Show my package", resp.content.decode())
        self.assertEqual(resp.cookies["hs_customer"].value, "")

    def test_auto_submit_with_ended_package_forgets_saved_pin(self, _used):
        self.expire()
        resp = self.client.post("/relogin/", {"phone": "0712345672", "pin": "4321", "auto": "1"})
        html = self.client.get(resp["Location"]).content.decode()
        self.assertIn("Your package has ended", html)
        self.assertIn('localStorage.removeItem("hotspot_login")', html)

    def test_typed_login_does_not_forget(self, _used):
        self.expire()
        resp = self.client.post("/relogin/", {"phone": "0712345672", "pin": "4321"})
        self.assertNotIn("localStorage.removeItem", self.client.get(resp["Location"]).content.decode())
