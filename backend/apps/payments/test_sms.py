from datetime import timedelta
from io import StringIO
from unittest import mock

import requests
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from apps.customers.models import Customer, Subscription
from apps.plans.models import Plan

from .models import Payment, SmsMessage
from .services import _queue_receipt, apply_result
from .sms import delivery_outcome
from .tasks import fetch_sms_delivery, send_receipt_sms

PIN = "4821"
BONGA = {"CLIENT_ID": "77", "KEY": "k-test", "SECRET": "s-test", "SERVICE_ID": "1",
         "SEND_URL": "https://bonga.test/send", "DELIVERY_URL": "https://bonga.test/delivery"}
POST, GET = "apps.payments.sms.requests.post", "apps.payments.sms.requests.get"


def reply(body, code=200):
    return mock.Mock(status_code=code, json=mock.Mock(return_value=body))


def refused():
    return requests.ConnectionError(MaxRetryError(None, "/send", NewConnectionError(None, "refused")))


@override_settings(SMS={**settings.SMS, "PROVIDER": "bongasms"}, BONGA=BONGA)
class BongaSmsTests(TestCase):
    def setUp(self):
        self.plan = Plan.objects.create(name="1 Hour", slug="sms1", price_kes=10, duration_minutes=60)
        customer = Customer.objects.create(phone="254712345678")
        self.sub = Subscription.objects.create(customer=customer, plan=self.plan, radius_password=PIN,
                                               expires_at=timezone.now() + timedelta(hours=1))
        self.sms = SmsMessage.objects.create(subscription=self.sub, phone=customer.phone, template="receipt")

    def send(self):
        """Runs the task, and its retries, straight away."""
        with self.assertLogs(level="DEBUG") as logs:
            send_receipt_sms.apply(args=[self.sub.pk, self.sms.pk])
        self.sms.refresh_from_db()
        self.logs = "\n".join(logs.output)
        for private in (PIN, "k-test", "s-test"):
            self.assertNotIn(private, self.logs)
            # Text fields only: a timestamp's digits can match the PIN by chance.
            stored = [v for row in SmsMessage.objects.values() for v in row.values() if isinstance(v, str)]
            self.assertFalse(any(private in v for v in stored), private)

    def test_accepted(self):
        with mock.patch(POST, return_value=reply({"status": 222, "status_message": "ok", "unique_id": 991})) as post:
            self.send()
        self.assertEqual((self.sms.status, self.sms.unique_id, self.sms.error), ("sent", "991", ""))
        self.assertEqual(post.call_args.args, ("https://bonga.test/send",))
        fields = dict(post.call_args.kwargs["data"])
        self.assertIn(f"PIN {PIN}", fields.pop("txtMessage"))
        self.assertEqual(fields, {"apiClientID": "77", "key": "k-test", "secret": "s-test",
                                  "MSISDN": "254712345678", "serviceID": "1"})

    def test_request_is_a_url_encoded_form(self):
        with mock.patch("requests.Session.send", return_value=reply({"status": "222", "unique_id": "a"})) as send:
            self.send()
        req = send.call_args.args[0]
        self.assertEqual(req.headers["Content-Type"], "application/x-www-form-urlencoded")
        self.assertIn("MSISDN=254712345678&serviceID=1", req.body)

    def test_accepted_without_known_id_logs_field_names_only(self):
        with mock.patch(POST, return_value=reply({"status": "222", "ref": "zz-9"})):
            self.send()
        self.assertEqual((self.sms.status, self.sms.unique_id), ("sent", ""))
        self.assertIn("['ref', 'status']", self.logs)
        self.assertNotIn("zz-9", self.logs)

    def test_error_status_is_a_failure(self):
        with mock.patch(POST, return_value=reply({"status": 666, "status_message": "no credits"})) as post:
            self.send()
        self.assertEqual((self.sms.status, self.sms.error), ("failed", "666: no credits"))
        self.assertEqual(post.call_count, 1)

    def test_reply_that_is_not_json_is_a_failure(self):
        bad = mock.Mock(status_code=502, text="<h1>Bad\n gateway</h1>", json=mock.Mock(side_effect=ValueError))
        with mock.patch(POST, return_value=bad):
            self.send()
        self.assertEqual((self.sms.status, self.sms.error), ("failed", "Unexpected reply (HTTP 502): <h1>Bad gateway</h1>"))

    def test_server_error_reason_is_kept_without_private_details(self):
        crash = {"name": "Internal Server Error", "message": f"bad row k-test s-test Login: 0712, PIN {PIN}.",
                 "code": 0, "status": 500}
        with mock.patch(POST, return_value=reply(crash, 500)):
            self.send()  # also checks that no key or PIN is logged or stored
        self.assertEqual(self.sms.error, "500: Internal Server Error / bad row *** *** Login: 0712, PIN ****.")
        with mock.patch(POST, return_value=reply({"status": 500}, 500)):
            self.send()
        self.assertEqual(self.sms.error, "500: no reason given")

    def test_send_test_sms_command(self):
        ok, bad = reply({"status": 222, "unique_id": "t1"}), reply({"status": 666, "status_message": "bad service"})
        with mock.patch(POST, side_effect=[ok, bad, requests.ReadTimeout()]) as post:
            out = StringIO()
            call_command("send_test_sms", "0711234567", "--service-id", "42", stdout=out)
            fields = dict(post.call_args.kwargs["data"])
            self.assertEqual((fields["MSISDN"], fields["serviceID"]), ("254711234567", "42"))
            self.assertIn("service ID 42", out.getvalue())
            self.assertIn("Accepted (message ID t1)", out.getvalue())
            for error in ("666: bad service", "ReadTimeout"):
                with self.assertRaisesMessage(CommandError, error):
                    call_command("send_test_sms", "0711234567", stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command("send_test_sms", "12345")

    def test_retries_when_it_never_connected(self):
        ok = reply({"status": 222, "unique_id": "b"})
        with mock.patch(POST, side_effect=[refused(), requests.ConnectTimeout(), ok]) as post:
            self.send()
        self.assertEqual(post.call_count, 3)
        self.assertEqual((self.sms.status, self.sms.error), ("sent", ""))

    def test_gives_up_after_three_retries(self):
        with mock.patch(POST, side_effect=refused()) as post:
            self.send()
        self.assertEqual(post.call_count, 4)
        self.assertEqual((self.sms.status, self.sms.error), ("failed", "ConnectionError"))

    def test_no_retry_when_it_may_have_been_sent(self):
        for exc in (requests.ReadTimeout(), requests.ConnectionError(ProtocolError("reset"))):
            with self.subTest(exc=exc), mock.patch(POST, side_effect=exc) as post:
                self.send()
                self.assertEqual(post.call_count, 1)
                self.assertEqual(self.sms.status, "failed")
                self.assertIn("may still have been sent", self.sms.error)

    def test_missing_keys_send_nothing(self):
        with override_settings(BONGA={**BONGA, "SECRET": ""}), mock.patch(POST) as post:
            self.send()
        post.assert_not_called()
        self.assertEqual(self.sms.status, "failed")

    def test_plain_http_send_address_is_allowed(self):
        url = "http://bonga.test/v1/send-sms"
        with override_settings(BONGA={**BONGA, "SEND_URL": url}), \
                mock.patch(POST, return_value=reply({"status": 222, "unique_id": "h1"})) as post:
            self.send()
        self.assertEqual(post.call_args.args, (url,))
        self.assertEqual(self.sms.status, "sent")

    def test_queueing_logs_a_row_only_when_sms_is_on(self):
        SmsMessage.objects.all().delete()
        with mock.patch("apps.payments.tasks.send_receipt_sms.delay") as delay:
            with override_settings(SMS={**settings.SMS, "PROVIDER": ""}):
                _queue_receipt(self.sub.pk)
            delay.assert_called_once_with(self.sub.pk, None)
            self.assertFalse(SmsMessage.objects.exists())
            _queue_receipt(self.sub.pk)
        sms = SmsMessage.objects.get()
        self.assertEqual((sms.status, sms.phone), ("queued", "254712345678"))
        delay.assert_called_with(self.sub.pk, sms.pk)

    def test_sms_trouble_does_not_affect_the_payment(self):
        payment = Payment.objects.create(phone="254712345679", plan=self.plan, amount=10, checkout_request_id="ws_s")
        with mock.patch("apps.payments.tasks.send_receipt_sms.delay", side_effect=OSError("redis down")), \
                self.assertLogs("apps.payments.services", "ERROR"), self.captureOnCommitCallbacks(execute=True):
            apply_result(payment, 0, "OK", {"Amount": 10})
        payment.refresh_from_db()
        self.assertEqual(payment.status, "success")
        self.assertTrue(Subscription.objects.filter(payment=payment, status="active").exists())

    def mark_sent(self, **kwargs):
        SmsMessage.objects.filter(pk=self.sms.pk).update(**{"status": "sent", "unique_id": "991", **kwargs})

    def deliver(self, **get):
        with mock.patch(GET, **get) as m:
            fetch_sms_delivery()
        self.sms.refresh_from_db()
        return m

    def test_delivery_report_updates_the_log(self):
        for word, status in (("Delivered", "delivered"), ("UNDELIVERED", "undelivered"), ("Pending", "sent")):
            with self.subTest(word=word):
                self.mark_sent()
                get = self.deliver(return_value=reply({"status": 222, "delivery_status": word,
                                                       "delivery_status_desc": "desc"}))
                self.assertEqual(get.call_args.kwargs["params"],
                                 {"apiClientID": "77", "key": "k-test", "unique_id": "991"})
                self.assertEqual((self.sms.status, self.sms.delivery_status, self.sms.delivery_status_desc),
                                 (status, word, "desc"))

    def test_delivery_only_asks_about_recent_unfinished_messages(self):
        for change in ({"status": "delivered"}, {"status": "failed"}, {"unique_id": ""},
                       {"created_at": timezone.now() - timedelta(hours=25)}):
            with self.subTest(change=change):
                self.mark_sent(**change)
                self.deliver().assert_not_called()

    def test_delivery_errors_leave_the_message_and_hide_the_key(self):
        self.mark_sent()
        for get in ({"return_value": reply({"status": 666, "status_message": "not found"})},
                    {"side_effect": requests.ConnectionError("https://bonga.test/delivery?key=k-test")}):
            with self.subTest(get=get), self.assertLogs("apps.payments.tasks", "WARNING") as logs:
                self.deliver(**get)
                self.assertEqual(self.sms.status, "sent")
                self.assertNotIn("k-test", "".join(logs.output))

    def test_delivery_words(self):
        self.assertTrue(delivery_outcome("DeliveredToTerminal"))
        self.assertIs(delivery_outcome("Not Delivered"), False)
        self.assertIsNone(delivery_outcome("Submitted"))

    def test_admin_log_is_read_only(self):
        self.client.force_login(User.objects.create_superuser("boss", "boss@example.test", "pw-for-tests-only"))
        page = self.client.get(reverse("admin:payments_smsmessage_change", args=[self.sms.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('name="_save"', page.content.decode())
        self.assertEqual(self.client.get(reverse("admin:payments_smsmessage_add")).status_code, 403)

    def test_admin_shows_the_message_and_the_error(self):
        payment = Payment.objects.create(phone="254712345678", plan=self.plan, amount=10, mpesa_receipt="TLKADM1")
        Subscription.objects.filter(pk=self.sub.pk).update(payment=payment)
        SmsMessage.objects.filter(pk=self.sms.pk).update(status="failed", error="666: no credits")
        self.client.force_login(User.objects.create_superuser("boss", "boss@example.test", "pw-for-tests-only"))
        with mock.patch(POST, return_value=reply({"status": 222, "unique_id": "c"})) as post:
            send_receipt_sms.apply(args=[self.sub.pk])
        sent = post.call_args.kwargs["data"]["txtMessage"]
        self.assertIn(f"PIN {PIN}. Ref TLKADM1", sent)
        for url in (reverse("admin:payments_smsmessage_changelist"),
                    reverse("admin:payments_smsmessage_change", args=[self.sms.pk])):
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                self.assertIn(sent, html)
                self.assertIn("666: no credits", html)

    def test_message_is_blank_once_the_subscription_is_deleted(self):
        self.sub.delete()
        self.sms.refresh_from_db()
        self.assertEqual(self.sms.text, "")
        self.client.force_login(User.objects.create_superuser("boss", "boss@example.test", "pw-for-tests-only"))
        self.assertEqual(self.client.get(reverse("admin:payments_smsmessage_changelist")).status_code, 200)

    def test_staff_without_permission_cannot_see_messages(self):
        self.client.force_login(User.objects.create_user("clerk", password="pw-for-tests-only", is_staff=True))
        self.assertEqual(self.client.get(reverse("admin:payments_smsmessage_changelist")).status_code, 403)
