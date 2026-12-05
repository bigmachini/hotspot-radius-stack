import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from django.db import transaction

from apps.customers.services import activate_from_payment

from . import daraja
from .models import Payment

log = logging.getLogger(__name__)

# Daraja result codes that mean the customer did not pay
CANCELLED_CODES = {1032}          # request cancelled by user
TIMEOUT_CODES = {1037, 1019}      # no response from phone / transaction expired


def start_payment(*, phone, plan, router=None, mac_address="") -> Payment:
    payment = Payment.objects.create(
        phone=phone, plan=plan, router=router, mac_address=mac_address, amount=plan.price_kes
    )
    try:
        resp = daraja.stk_push(phone, plan.price_kes, f"WiFi {plan.slug}")
    except Exception as exc:
        payment.status = Payment.Status.FAILED
        payment.result_desc = str(exc)[:255]
        payment.save(update_fields=["status", "result_desc", "updated_at"])
        raise
    payment.merchant_request_id = resp.get("MerchantRequestID", "")
    payment.checkout_request_id = resp.get("CheckoutRequestID")
    payment.save(update_fields=["merchant_request_id", "checkout_request_id", "updated_at"])
    return payment


def _parse_metadata(items) -> dict:
    return {i.get("Name"): i.get("Value") for i in items or []}


def _parse_mpesa_date(value):
    if not value:
        return None
    return datetime.strptime(str(value), "%Y%m%d%H%M%S").replace(tzinfo=ZoneInfo("Africa/Nairobi"))


@transaction.atomic
def apply_result(payment: Payment, result_code: int, result_desc: str, metadata: dict | None = None):
    """Record a final result for a payment (from the callback or an STK query)."""
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    if payment.status != Payment.Status.PENDING:
        return payment  # already final; callbacks can be retried by Safaricom

    payment.result_code = result_code
    payment.result_desc = (result_desc or "")[:255]
    if result_code == 0:
        md = metadata or {}
        paid = md.get("Amount")
        payment.paid_amount = int(float(paid)) if paid is not None else None
        payment.mpesa_receipt = md.get("MpesaReceiptNumber", "") or ""
        payment.transaction_date = _parse_mpesa_date(md.get("TransactionDate"))
        if payment.paid_amount is not None and payment.paid_amount < payment.amount:
            payment.status = Payment.Status.FAILED
            payment.result_desc = f"Underpaid: {payment.paid_amount} < {payment.amount}"
        else:
            payment.status = Payment.Status.SUCCESS
    elif result_code in CANCELLED_CODES:
        payment.status = Payment.Status.CANCELLED
    elif result_code in TIMEOUT_CODES:
        payment.status = Payment.Status.TIMEOUT
    else:
        payment.status = Payment.Status.FAILED
    payment.save()

    if payment.status == Payment.Status.SUCCESS:
        sub = activate_from_payment(payment)
        transaction.on_commit(lambda: _queue_receipt(sub.pk))
    return payment


def _queue_receipt(subscription_id: int) -> None:
    from .tasks import send_receipt_sms

    try:
        send_receipt_sms.delay(subscription_id)
    except Exception:  # never let SMS problems affect payment processing
        log.exception("Could not queue SMS receipt for subscription %s", subscription_id)


def handle_callback(body: dict):
    cb = body.get("Body", {}).get("stkCallback", {})
    checkout_id = cb.get("CheckoutRequestID")
    payment = Payment.objects.filter(checkout_request_id=checkout_id).first()
    if not payment:
        log.warning("Callback for unknown CheckoutRequestID %s", checkout_id)
        return None
    metadata = _parse_metadata(cb.get("CallbackMetadata", {}).get("Item"))
    return apply_result(payment, int(cb.get("ResultCode", -1)), cb.get("ResultDesc", ""), metadata)
