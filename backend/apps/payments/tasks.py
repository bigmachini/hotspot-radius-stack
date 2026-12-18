import logging
import re
import unicodedata
from datetime import timedelta

import requests
from celery import shared_task
from django.conf import settings
from django.utils import timezone

from apps.customers.phone import local_format

from . import daraja
from .models import Payment, SmsMessage
from .services import apply_result
from .sms import SmsError, delivery_outcome, fetch_delivery, never_connected, send_sms

log = logging.getLogger(__name__)

SMS_MAX_CHARS = 130  # one SMS holds 160


@shared_task
def reconcile_pending_payments():
    """Ask Daraja about STK pushes whose callback never arrived."""
    now = timezone.now()
    # Give the callback 2 minutes first: only it carries the M-Pesa receipt number.
    pending = Payment.objects.filter(status=Payment.Status.PENDING,
                                     created_at__lt=now - timedelta(minutes=2))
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
        # Query results carry no receipt number; a later callback fills it in (services._fill_late_receipt).
        apply_result(p, code, data.get("ResultDesc", ""), {"Amount": p.amount} if str(code).strip() == "0" else None)


# acks_late off: if the worker dies mid-send, a lost SMS is better than a second paid one.
@shared_task(bind=True, acks_late=False, max_retries=3)
def send_receipt_sms(self, subscription_id: int, sms_id: int | None = None):
    """sms_id is the SmsMessage log row, if any (none while SMS is switched off)."""
    from apps.customers.models import Subscription

    sub = Subscription.objects.select_related("customer", "plan", "payment").get(pk=subscription_id)
    row = SmsMessage.objects.filter(pk=sms_id)
    try:
        result = send_sms(sub.customer.phone, subscription_receipt(sub))
    except requests.RequestException as exc:
        # The exception's type only: its text can carry request details.
        name = type(exc).__name__
        if never_connected(exc) and self.request.retries < self.max_retries:
            row.update(error=f"Could not connect ({name}), trying again", updated_at=timezone.now())
            raise self.retry(exc=exc, countdown=30 * 2 ** self.request.retries)
        # After e.g. a read timeout the SMS may have gone out, so it isn't sent again.
        unsure = "" if never_connected(exc) else "; it may still have been sent"
        log.error("Receipt SMS for subscription %s failed: %s", subscription_id, name)
        row.update(status=SmsMessage.Status.FAILED, error=f"{name}{unsure}", updated_at=timezone.now())
        return
    if not result.ok and settings.SMS["PROVIDER"]:
        log.error("Receipt SMS for subscription %s refused: %s", subscription_id, result.error)
    row.update(status=SmsMessage.Status.SENT if result.ok else SmsMessage.Status.FAILED,
               unique_id=result.unique_id[:100], error=result.error[:255], updated_at=timezone.now())


@shared_task
def fetch_sms_delivery():
    """Ask BongaSMS what became of the last day's messages that have no final result yet."""
    if settings.SMS["PROVIDER"] != "bongasms":
        return
    # Longest unchecked first, so a backlog can't starve the rest.
    waiting = (SmsMessage.objects.filter(status=SmsMessage.Status.SENT,
                                         created_at__gte=timezone.now() - timedelta(hours=24))
               .exclude(unique_id="").order_by("updated_at")[:50])
    for sms in waiting:
        try:
            status, desc = fetch_delivery(sms.unique_id)
        except requests.RequestException as exc:
            log.warning("SMS delivery reports unavailable: %s", type(exc).__name__)  # the URL has the API key
            return
        except SmsError as exc:
            log.warning("No delivery report for SMS %s: %s", sms.pk, exc)
            sms.save(update_fields=["updated_at"])
            continue
        sms.delivery_status, sms.delivery_status_desc = status[:50], desc[:255]
        outcome = delivery_outcome(status)
        if outcome is not None:
            sms.status = SmsMessage.Status.DELIVERED if outcome else SmsMessage.Status.UNDELIVERED
        sms.save(update_fields=["delivery_status", "delivery_status_desc", "status", "updated_at"])


def _sms_plain(text: str) -> str:
    """Only characters that take one place in an SMS.

    One character outside the GSM-7 alphabet (an emoji, a curly quote, a backtick) cuts the
    one-SMS limit from 160 to 70, and the brackets and symbols removed below count double.
    """
    text = text.translate(str.maketrans("\u2018\u2019\u201c\u201d\u2013\u2014", "''\"\"--"))
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[`^{}\\\[\]~|]", " ", text).split())


def _bonus_receipt(sub, plan: str, receipt: str, link: str, top_up: str) -> str:
    """A first purchase's receipt always says the welcome bonus was added. Tighter wording
    makes room; if still too long, "Top up:" goes first, then the M-Pesa reference, then the
    plan name is shortened. The expiry time already includes the bonus."""
    def text(plan: str, end: str) -> str:
        return (f"Kredoh WiFi: {plan} +{sub.bonus_minutes}min bonus, till "
                f"{timezone.localtime(sub.expires_at):%d %b %H:%M}. "
                f"Login {local_format(sub.radius_username)} PIN {sub.radius_password}. {end}")

    ref = [f"Ref {receipt}. {top_up}", f"Ref {receipt}. {link}"] if receipt else []
    for end in ref + [top_up, link]:
        message = text(plan, end)
        if len(message) <= SMS_MAX_CHARS:
            return message
    return text(plan[:max(SMS_MAX_CHARS - len(text("", link)), 0)].rstrip(), link)


def subscription_receipt(sub) -> str:
    return receipt_text(sub, sub.payment.mpesa_receipt if sub.payment else "")


def receipt_text(sub, receipt: str = "") -> str:
    """At most SMS_MAX_CHARS, so each receipt is billed as one SMS."""
    plan = _sms_plain(sub.plan.name)
    link = f"{settings.PORTAL_URL.split('://')[-1]}/me"

    def text(plan: str, end: str) -> str:
        return (f"Kredoh WiFi: {plan} active until {timezone.localtime(sub.expires_at):%d %b %H:%M}. "
                f"Login: {local_format(sub.radius_username)}, PIN {sub.radius_password}. {end}")

    top_up = f"Top up: {link}/"
    if getattr(sub, "bonus_minutes", 0):
        return _bonus_receipt(sub, plan, receipt, link, top_up)
    # Too long: leave out the reference (M-Pesa texts it too), then "Top up", then shorten the plan name.
    for end in ([f"Ref {receipt}. {top_up}"] if receipt else []) + [top_up, link]:
        message = text(plan, end)
        if len(message) <= SMS_MAX_CHARS:
            return message
    return text(plan[:max(SMS_MAX_CHARS - len(text("", link)), 0)].rstrip(), link)
