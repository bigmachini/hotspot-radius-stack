import logging

from django.db import transaction
from django.utils import timezone

from apps.radius import coa
from apps.radius.services import deprovision_user, provision_user

from .models import Customer, Subscription

log = logging.getLogger(__name__)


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
        expires_at=start_from + payment.plan.duration,
    )
    provision_user(sub.radius_username, sub.radius_password, sub.plan.radius_group, sub.expires_at)
    log.info("Activated %s until %s", sub.radius_username, sub.expires_at)
    return sub


def end_subscription(sub: Subscription, status: str) -> None:
    """Expire a subscription, remove the RADIUS login and kick live sessions."""
    sub.status = status
    sub.save(update_fields=["status"])
    # Only remove the login if no newer subscription replaced it
    if not sub.customer.active_subscription():
        deprovision_user(sub.radius_username)
        transaction.on_commit(lambda: coa.disconnect_everywhere(sub.radius_username))
