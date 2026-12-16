from celery import shared_task
from django.db.models import Q
from django.utils import timezone

from apps.radius.services import bytes_used_since

from .models import Subscription
from .services import end_subscription


@shared_task
def expire_subscriptions():
    """Mark expired subscriptions and disconnect anyone still online.

    FreeRADIUS already refuses new logins after Expiration; this cleans up
    and kicks sessions that are still running.
    """
    n = 0
    for sub in Subscription.objects.filter(
        status=Subscription.Status.ACTIVE, expires_at__lte=timezone.now()
    ).select_related("customer"):
        end_subscription(sub, Subscription.Status.EXPIRED)
        n += 1
    return n


@shared_task
def enforce_data_caps():
    """End subscriptions whose plan has a data cap and which have used it up."""
    n = 0
    for sub in Subscription.objects.filter(
        Q(plan__data_limit_mb__isnull=False) | Q(data_limit_mb__isnull=False),
        status=Subscription.Status.ACTIVE,
    ).select_related("customer", "plan"):
        used = bytes_used_since(sub.radius_username, sub.starts_at)
        if used >= sub.applied_data_limit_mb * 1024 * 1024:
            end_subscription(sub, Subscription.Status.DATA_EXHAUSTED)
            n += 1
    return n
