import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from . import daraja
from .models import Payment
from .services import apply_result
from .sms import send_sms

log = logging.getLogger(__name__)


@shared_task
def reconcile_pending_payments():
    """Ask Daraja about STK pushes whose callback never arrived."""
    now = timezone.now()
    pending = Payment.objects.filter(status=Payment.Status.PENDING,
                                     created_at__lt=now - timedelta(minutes=1))
    for p in pending:
        if not p.checkout_request_id:
            continue
        if p.created_at < now - timedelta(minutes=15):
            apply_result(p, "1037", "No result after 15 minutes")
            continue
        try:
            data = daraja.stk_query(p.checkout_request_id)
        except Exception:
            log.exception("STK query failed for %s", p.checkout_request_id)
            continue
        code = data.get("ResultCode")
        if code is None:  # still processing
            continue
        # Query results carry no receipt number; the callback fills it if it arrives.
        apply_result(p, code, data.get("ResultDesc", ""), {"Amount": p.amount} if str(code).strip() == "0" else None)


@shared_task
def send_receipt_sms(subscription_id: int):
    from apps.customers.models import Subscription

    sub = Subscription.objects.select_related("customer", "plan", "payment").get(pk=subscription_id)
    receipt = sub.payment.mpesa_receipt if sub.payment else ""
    send_sms(sub.customer.phone, receipt_text(sub, receipt))


def receipt_text(sub, receipt: str = "") -> str:
    paid = f"Paid {receipt}. " if receipt else "Paid. "
    return (f"{paid}WiFi {sub.plan.name} active until {timezone.localtime(sub.expires_at):%d %b %H:%M}. "
            f"Phone {sub.radius_username} PIN {sub.radius_password}. "
            f"Balance and top up: {settings.PORTAL_URL}/me/")
