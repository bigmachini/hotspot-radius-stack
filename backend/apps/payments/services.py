import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction

from apps.customers.models import Subscription
from apps.customers.services import activate_from_payment

from . import daraja
from .models import Payment, SmsMessage

log = logging.getLogger(__name__)

# Daraja result codes, compared as strings: Safaricom also sends non-numeric codes
# such as "GV50113", so only exactly "0" means paid.
SUCCESS_CODE = "0"
CANCELLED_CODES = {"1032"}          # request cancelled by user
TIMEOUT_CODES = {"1037", "1019"}    # no response from phone / transaction expired


def normalize_result_code(value) -> str:
    """Daraja sends ResultCode as an int or a string; store and compare it as a string."""
    if value is None:
        return ""
    return str(value).strip()[:20]


def start_payment(*, phone, plan, router=None, mac_address="", price_router=None) -> Payment:
    """price_router: the router whose price applies (None = the package's default price)."""
    amount = plan.price_for(price_router)
    payment = Payment.objects.create(
        phone=phone, plan=plan, router=router, mac_address=mac_address, amount=amount
    )
    try:
        resp = daraja.stk_push(phone, amount, f"WiFi {plan.slug}")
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
def apply_result(payment: Payment, result_code, result_desc: str, metadata: dict | None = None):
    """Record a final result for a payment (from the callback or an STK query).

    result_code may be an int or a string; anything other than "0" is a failure.
    """
    result_code = normalize_result_code(result_code)
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    if payment.status != Payment.Status.PENDING:
        return payment  # already final; callbacks can be retried by Safaricom

    payment.result_code = result_code
    payment.result_desc = (result_desc or "")[:255]
    if result_code == SUCCESS_CODE:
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
        sms = None
        if settings.SMS["PROVIDER"]:
            sms = SmsMessage.objects.create(subscription_id=subscription_id, template="receipt",
                                            phone=Subscription.objects.get(pk=subscription_id).customer.phone)
        send_receipt_sms.delay(subscription_id, sms.pk if sms else None)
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
    return apply_result(payment, cb.get("ResultCode"), cb.get("ResultDesc", ""), metadata)
