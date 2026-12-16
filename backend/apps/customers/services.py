import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.radius import coa
from apps.radius.services import deprovision_user, provision_user, reply_rows

from .models import Customer, Subscription

log = logging.getLogger(__name__)


def welcome_bonus_minutes(customer, payment) -> int:
    """NEW_CUSTOMER_BONUS_MINUTES for a phone number's first paid package, else 0.

    New = no earlier successful payment and no earlier package for this number. Only packages up to
    NEW_CUSTOMER_BONUS_MAX_PACKAGE_HOURS long qualify; a longer first package uses up the chance.
    """
    from apps.payments.models import Payment

    minutes = settings.NEW_CUSTOMER_BONUS_MINUTES
    if minutes <= 0 or payment.plan.duration_minutes > settings.NEW_CUSTOMER_BONUS_MAX_PACKAGE_HOURS * 60:
        return 0
    paid_before = (Payment.objects.filter(phone=payment.phone, status=Payment.Status.SUCCESS)
                   .exclude(pk=payment.pk).exists())
    if paid_before or customer.subscriptions.exists():
        return 0
    return minutes


def provision_subscription(sub: Subscription) -> None:
    """Write (or rewrite) the RADIUS login for a subscription, with its router's limits if it has any."""
    replies = (reply_rows(sub.applied_rate_limit, sub.applied_data_limit_mb, sub.plan.devices)
               if sub.has_own_limits else None)
    provision_user(sub.radius_username, sub.radius_password, sub.plan.radius_group, sub.expires_at, replies)


@transaction.atomic
def activate_from_payment(payment) -> Subscription:
    """Called once a payment succeeds. Creates the subscription and the RADIUS login.

    If the customer still has time left, the new purchase is added on top of it
    and the plan (speed, data cap) switches to the one just bought.
    """
    existing = Subscription.objects.filter(payment=payment).first()
    if existing:  # callback and status query can both report success
        return existing

    customer, _ = Customer.objects.get_or_create(phone=payment.phone)
    bonus = welcome_bonus_minutes(customer, payment)
    now = timezone.now()
    start_from = now
    current = (customer.subscriptions.select_for_update()
               .filter(status=Subscription.Status.ACTIVE, expires_at__gt=now).first())
    if current:
        start_from = current.expires_at
        current.status = Subscription.Status.SUPERSEDED
        current.save(update_fields=["status"])

    sub = Subscription.objects.create(
        customer=customer,
        plan=payment.plan,
        router=payment.router,
        payment=payment,
        mac_address=payment.mac_address,
        starts_at=now,
        expires_at=start_from + payment.plan.duration + timedelta(minutes=bonus),
        bonus_minutes=bonus,
        # The router's own speed / data cap for this package, if it sets any.
        rate_limit=(limits := payment.plan.limits_for(payment.router))[0],
        data_limit_mb=limits[1],
    )
    provision_subscription(sub)
    log.info("Activated %s until %s%s", sub.radius_username, sub.expires_at,
             f" (+{bonus} min welcome bonus)" if bonus else "")
    return sub


def end_subscription(sub: Subscription, status: str) -> None:
    """Expire a subscription, remove the RADIUS login and kick live sessions."""
    sub.status = status
    sub.save(update_fields=["status"])
    # Only remove the login if no newer subscription replaced it
    if not sub.customer.active_subscription():
        deprovision_user(sub.radius_username)
        transaction.on_commit(lambda: coa.disconnect_everywhere(sub.radius_username))
