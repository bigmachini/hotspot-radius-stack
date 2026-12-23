import json
from unittest import mock

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from apps.plans.models import Plan

from .models import MpesaCallback, Payment
from .services import apply_result

TOKEN = "test-token"


def callback_body(checkout_id, code, desc, items=None):
    cb = {"MerchantRequestID": "m-1", "CheckoutRequestID": checkout_id,
          "ResultCode": code, "ResultDesc": desc}
    if items is not None:
        cb["CallbackMetadata"] = {"Item": items}
    return {"Body": {"stkCallback": cb}}


# Saving a Plan syncs RADIUS groups, and activating a subscription writes RADIUS rows;
# the test database has no RADIUS tables, so both are stubbed out.
@mock.patch("apps.plans.signals.sync_plan_group")
class ResultCodeTests(TestCase):
    def setUp(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="Test", slug="test", price_kes=10, duration_minutes=60)

    def make_payment(self, checkout_id):
        return Payment.objects.create(phone="254712345678", plan=self.plan, amount=10,
                                      checkout_request_id=checkout_id)

    @mock.patch("apps.payments.services.activate_from_payment")
    def test_numeric_zero_is_success(self, activate, _sync):
        p = self.make_payment("ws_ok")
        items = [{"Name": "Amount", "Value": 10}, {"Name": "MpesaReceiptNumber", "Value": "TLK1ABC"},
                 {"Name": "TransactionDate", "Value": 20261205151500}]
        with self.captureOnCommitCallbacks(execute=False):
            apply_result(p, 0, "The service request is processed successfully.",
                         {i["Name"]: i["Value"] for i in items})
        p.refresh_from_db()
        self.assertEqual(p.status, Payment.Status.SUCCESS)
        self.assertEqual(p.result_code, "0")
        self.assertEqual(p.mpesa_receipt, "TLK1ABC")
        activate.assert_called_once()

    def test_numeric_cancel_code(self, _sync):
        p = self.make_payment("ws_cancel")
        apply_result(p, 1032, "Request cancelled by user")
        p.refresh_from_db()
        self.assertEqual(p.status, Payment.Status.CANCELLED)
        self.assertEqual(p.result_code, "1032")

    def test_string_numeric_timeout_code(self, _sync):
        p = self.make_payment("ws_timeout")
        apply_result(p, "1037", "DS timeout user cannot be reached")
        p.refresh_from_db()
        self.assertEqual(p.status, Payment.Status.TIMEOUT)

    def test_non_numeric_code_is_failure(self, _sync):
        p = self.make_payment("ws_gv")
        apply_result(p, "GV50113", "Some Daraja error")
        p.refresh_from_db()
        self.assertEqual(p.status, Payment.Status.FAILED)
        self.assertEqual(p.result_code, "GV50113")
        self.assertEqual(p.result_desc, "Some Daraja error")

    def post_callback(self, data):
        with self.settings(MPESA={**settings.MPESA, "CALLBACK_TOKEN": TOKEN}):
            return self.client.post(reverse("mpesa-callback", args=[TOKEN]), data=data,
                                    content_type="application/json")

    def test_callback_with_string_code_is_acknowledged(self, _sync):
        p = self.make_payment("ws_CO_cb")
        resp = self.post_callback(json.dumps(callback_body("ws_CO_cb", "GV50113", "Some Daraja error")))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"ResultCode": 0, "ResultDesc": "Accepted"})
        p.refresh_from_db()
        self.assertEqual(p.status, Payment.Status.FAILED)
        self.assertEqual(p.result_code, "GV50113")
        self.assertEqual(MpesaCallback.objects.get().payment, p)

    def test_callback_bad_json_still_acknowledged(self, _sync):
        resp = self.post_callback("not json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["ResultCode"], 0)


class BuyGetTests(TestCase):
    def test_get_buy_redirects_to_portal(self):
        resp = self.client.get("/buy/")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], reverse("portal-index"))


class DarajaPasswordTests(TestCase):
    def test_get_password_matches_daraja_format(self):
        import base64
        from .daraja import get_password
        password, ts = get_password("174379", "passkey")
        self.assertRegex(ts, r"^\d{14}$")
        self.assertEqual(base64.b64decode(password).decode(), f"174379passkey{ts}")

    def test_get_password_failure_returns_none(self):
        from .daraja import get_password
        self.assertIsNone(get_password(None, "passkey"))  # None + str raises inside

    def test_stk_push_uses_same_timestamp_for_password(self):
        import base64
        from . import daraja
        cfg = {**settings.MPESA, "SHORTCODE": "174379", "PASSKEY": "pk", "ENV": "sandbox",
               "CALLBACK_BASE_URL": "https://example.test", "CALLBACK_TOKEN": "t"}
        resp = mock.Mock(status_code=200, content=b"{}")
        resp.json.return_value = {"ResponseCode": "0", "CheckoutRequestID": "ws_1"}
        with self.settings(MPESA=cfg), mock.patch.object(daraja, "access_token", return_value="tok"), \
                mock.patch.object(daraja.requests, "post", return_value=resp) as post:
            daraja.stk_push("254712345678", 10, "WiFi test")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(base64.b64decode(payload["Password"]).decode(), f"174379pk{payload['Timestamp']}")

    def test_password_failure_raises_daraja_error(self):
        from . import daraja
        with mock.patch.object(daraja, "get_password", return_value=None):
            with self.assertRaises(daraja.DarajaError):
                daraja._password_and_timestamp()


class WaitPageTests(TestCase):
    def test_wait_page_renders_without_auto_redirect(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            plan = Plan.objects.create(name="Test", slug="test2", price_kes=10, duration_minutes=60)
        p = Payment.objects.create(phone="254712345678", plan=plan, amount=10, checkout_request_id="ws_w")
        session = self.client.session
        session["payments"] = [p.pk]
        session.save()
        resp = self.client.get(reverse("portal-wait", args=[p.pk]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn("Connect now", html)
        self.assertIn("Connecting automatically in", html)  # no SMS: time to note the PIN
        self.assertIn("Connecting you now… Your PIN is on its way by SMS.", html)  # SMS on: straight away
        self.assertIn("Copy phone and PIN", html)
        self.assertIn("Get the Kredoh app", html)
        self.assertNotIn("setTimeout(() => location.href", html)
        status = self.client.get(reverse("portal-status", args=[p.pk])).json()
        self.assertEqual(status["status"], "pending")
