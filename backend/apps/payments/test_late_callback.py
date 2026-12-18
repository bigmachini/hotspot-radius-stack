from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from apps.plans.models import Plan

from .models import Payment
from .services import apply_result, handle_callback
from .tasks import reconcile_pending_payments
from .tests import callback_body

ITEMS = [{"Name": "Amount", "Value": 10}, {"Name": "MpesaReceiptNumber", "Value": "ULI2LATE01"},
         {"Name": "TransactionDate", "Value": 20261218060230}]


@mock.patch("apps.plans.signals.sync_plan_group")
class LateCallbackTests(TestCase):
    """The STK query settles a payment without a receipt; the callback comes afterwards."""

    def setUp(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="1 Hour", slug="late1", price_kes=10, duration_minutes=60)
        self.p = Payment.objects.create(phone="254712345600", plan=self.plan, amount=10,
                                        checkout_request_id="ws_late")

    def _settle_by_query(self, activate):
        with self.captureOnCommitCallbacks(execute=False):
            apply_result(self.p, "0", "The service request is processed successfully.", {"Amount": 10})
        self.p.refresh_from_db()
        self.assertEqual(self.p.status, Payment.Status.SUCCESS)
        self.assertEqual(self.p.mpesa_receipt, "")
        self.assertEqual(activate.call_count, 1)

    @mock.patch("apps.payments.services._queue_receipt")
    @mock.patch("apps.payments.services.activate_from_payment")
    def test_late_success_callback_fills_the_receipt_only(self, activate, queue, _sync):
        self._settle_by_query(activate)
        with self.captureOnCommitCallbacks(execute=True):
            handle_callback(callback_body("ws_late", 0, "ok", ITEMS))
            handle_callback(callback_body("ws_late", 0, "ok", ITEMS))  # Safaricom retry: no change
        self.p.refresh_from_db()
        self.assertEqual(self.p.status, Payment.Status.SUCCESS)
        self.assertEqual(self.p.mpesa_receipt, "ULI2LATE01")
        self.assertEqual(self.p.transaction_date.year, 2026)
        self.assertEqual(self.p.paid_amount, 10)
        self.assertEqual(activate.call_count, 1)  # no second activation
        queue.assert_not_called()  # no second SMS

    @mock.patch("apps.payments.services.activate_from_payment")
    def test_late_failure_callback_changes_nothing(self, activate, _sync):
        self._settle_by_query(activate)
        handle_callback(callback_body("ws_late", 1032, "Request cancelled by user"))
        self.p.refresh_from_db()
        self.assertEqual(self.p.status, Payment.Status.SUCCESS)
        self.assertEqual(self.p.result_code, "0")
        self.assertEqual(activate.call_count, 1)

    @mock.patch("apps.payments.services.activate_from_payment")
    def test_existing_receipt_is_kept(self, activate, _sync):
        with self.captureOnCommitCallbacks(execute=False):
            apply_result(self.p, 0, "ok", {"Amount": 10, "MpesaReceiptNumber": "FIRST00001"})
        handle_callback(callback_body("ws_late", 0, "ok", ITEMS))
        self.p.refresh_from_db()
        self.assertEqual(self.p.mpesa_receipt, "FIRST00001")

    def test_failed_payment_is_not_touched_by_a_late_success(self, _sync):
        apply_result(self.p, 1032, "Request cancelled by user")
        handle_callback(callback_body("ws_late", 0, "ok", ITEMS))
        self.p.refresh_from_db()
        self.assertEqual(self.p.status, Payment.Status.CANCELLED)
        self.assertEqual(self.p.mpesa_receipt, "")

    @mock.patch("apps.payments.tasks.daraja.stk_query")
    def test_query_waits_two_minutes_for_the_callback(self, query, _sync):
        query.return_value = {}  # still processing
        Payment.objects.filter(pk=self.p.pk).update(created_at=timezone.now() - timedelta(seconds=90))
        reconcile_pending_payments()
        query.assert_not_called()
        Payment.objects.filter(pk=self.p.pk).update(created_at=timezone.now() - timedelta(minutes=3))
        reconcile_pending_payments()
        query.assert_called_once_with("ws_late")
