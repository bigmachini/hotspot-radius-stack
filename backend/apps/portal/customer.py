"""Recognising a returning customer, and what their package has left.

A customer is recognised by a signed cookie that only this server can make. It is
set after a payment succeeds in this browser, or after the customer enters their
phone and PIN. MAC or IP addresses from the router are never trusted for this,
because anyone can put them in a URL.
"""
import logging
from datetime import timedelta

from django.core import signing
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from apps.customers.models import Customer, Subscription
from apps.customers.phone import display_format

log = logging.getLogger(__name__)

COOKIE = "hs_customer"
SALT = "portal.customer"
MAX_AGE = 90 * 24 * 3600

# Phone + PIN guesses allowed per phone number in the window below.
PIN_ATTEMPTS = 5
PIN_WINDOW = 15 * 60


def remember(request, response, customer: Customer) -> None:
    response.set_signed_cookie(COOKIE, str(customer.pk), salt=SALT, max_age=MAX_AGE,
                               secure=request.is_secure(), httponly=True, samesite="Lax")


def forget(response) -> None:
    response.delete_cookie(COOKIE, samesite="Lax")


def recognised(request) -> Customer | None:
    try:
        pk = request.get_signed_cookie(COOKIE, salt=SALT, max_age=MAX_AGE)
    except (KeyError, signing.BadSignature):
        return None
    return Customer.objects.filter(pk=pk).first()


def pin_locked(phone: str) -> bool:
    return cache.get(f"pinfail:{phone}", 0) >= PIN_ATTEMPTS


def pin_failed(phone: str) -> None:
    key = f"pinfail:{phone}"
    cache.add(key, 0, PIN_WINDOW)
    try:
        cache.incr(key)
    except ValueError:
        cache.set(key, 1, PIN_WINDOW)


def pin_ok(phone: str) -> None:
    cache.delete(f"pinfail:{phone}")


def check_pin(phone: str, pin: str) -> tuple[Subscription | None, str]:
    """Returns (active subscription, "") or (None, reason) where reason is locked/none/pin."""
    if pin_locked(phone):
        return None, "locked"
    customer = Customer.objects.filter(phone=phone).first()
    sub = customer.active_subscription() if customer else None
    if not sub:
        return None, "none"
    if not constant_time_compare(sub.radius_password, pin):
        pin_failed(phone)
        return None, "pin"
    pin_ok(phone)
    return sub, ""


def _bytes_used(sub: Subscription) -> int | None:
    from apps.radius.services import bytes_used_since
    try:
        with transaction.atomic():  # a savepoint, so a failure here can't break the request
            return bytes_used_since(sub.radius_username, sub.starts_at)
    except DatabaseError:
        log.exception("Could not read data usage for %s", sub.radius_username)
        return None


def _duration_text(delta: timedelta) -> str:
    minutes = max(int(delta.total_seconds() // 60), 0)
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days} day{'s' if days != 1 else ''} {hours} h"
    if hours:
        return f"{hours} h {mins} min"
    return f"{mins} min"


def _mb(n: float) -> str:
    return f"{n / 1024:.1f} GB" if n >= 1024 else f"{n:.0f} MB"


def package_status(customer: Customer) -> dict:
    """What the status card shows. `active` is False when there's nothing left."""
    sub = customer.active_subscription()
    data = {"phone": display_format(customer.phone), "active": bool(sub)}
    if not sub:
        last = customer.subscriptions.select_related("plan").first()
        data["last_plan"] = last.plan.name if last else ""
        return data
    used = _bytes_used(sub)
    limit_mb = sub.applied_data_limit_mb
    from apps.monitoring.outages import unseen_credit_text
    data.update(plan=sub.plan.name, credit=unseen_credit_text(customer), expires=sub.expires_at,
                time_left=_duration_text(sub.expires_at - timezone.now()),
                used=_mb(used / 1024 / 1024) if used is not None else None,
                limit=_mb(limit_mb) if limit_mb else None)
    if limit_mb and used is not None:
        left_mb = max(limit_mb - used / 1024 / 1024, 0)
        data.update(data_left=_mb(left_mb), data_pct=min(int(used / 1024 / 1024 * 100 / limit_mb), 100))
    return data
