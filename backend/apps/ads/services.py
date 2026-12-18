"""Choosing an ad, checking a finished view and adding its minutes to the customer's package.

The server is the source of truth: the browser only reports "I finished", and
finish_view() checks the timing, the customer's active package, the daily cap and the budget
before adding anything.
"""
import hashlib
import hmac
import logging
import random
import re
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db import connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.customers.models import Subscription
from apps.customers.services import provision_subscription
from apps.radius import coa
from apps.radius.services import deprovision_user

from .models import AdView, Campaign, FreeAccess
log = logging.getLogger(__name__)

_MAC_RE = re.compile(r"^[0-9A-F]{12}$")


def normalise_mac(mac: str) -> str | None:
    """'aa-bb-cc-dd-ee-ff' / 'AA:BB:..' / 'aabb.ccdd.eeff' -> 'AA:BB:CC:DD:EE:FF', or None."""
    raw = re.sub(r"[^0-9A-Fa-f]", "", mac or "").upper()
    if not _MAC_RE.match(raw):
        return None
    return ":".join(raw[i:i + 2] for i in range(0, 12, 2))


def device_hash(mac: str) -> str | None:
    """HMAC-SHA256 of the normalised MAC. Only this is stored; the MAC itself never is."""
    norm = normalise_mac(mac)
    if not norm:
        return None
    return hmac.new(settings.AD_DEVICE_HASH_KEY.encode(), norm.encode(), hashlib.sha256).hexdigest()


def _today_start():
    return timezone.make_aware(datetime.combine(timezone.localdate(), time.min))


def completed_today(customer) -> int:
    return AdView.objects.filter(customer=customer, status=AdView.Status.COMPLETED,
                                 completed_at__gte=_today_start()).count()


def daily_cap_reached(customer) -> bool:
    return completed_today(customer) >= settings.AD_VIEWS_PER_CUSTOMER_PER_DAY


def eligible_campaigns(router, customer, now=None):
    """Active, in-date campaigns for this site with budget left that this customer hasn't seen recently."""
    now = now or timezone.now()
    qs = (Campaign.objects.with_stats()
          .filter(is_active=True, sponsor__is_active=True, starts_at__lte=now)
          .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now))
          .filter(remaining__gte=F("price_per_view_kes"))
          # Only uploaded videos whose length was checked: 30 s or shorter (1 s grace for rounding).
          .exclude(video="").filter(video_seconds__lte=settings.AD_MAX_VIDEO_SECONDS + 1))
    # Targeting through a subquery, so the routers join can't multiply the view counts.
    targeted = Campaign.routers.through.objects.values("campaign_id")
    untargeted = ~Q(pk__in=targeted)
    if router is not None:
        qs = qs.filter(untargeted | Q(pk__in=targeted.filter(router=router)))
    else:
        qs = qs.filter(untargeted)  # unknown site: only untargeted campaigns
    seen = AdView.objects.filter(customer=customer, status=AdView.Status.COMPLETED)
    if settings.AD_REPEAT_COOLDOWN_DAYS > 0:
        seen = seen.filter(completed_at__gte=now - timedelta(days=settings.AD_REPEAT_COOLDOWN_DAYS))
    qs = qs.exclude(pk__in=seen.values("campaign_id"))
    return list(qs)


def pick_campaign(router, customer) -> Campaign | None:
    """The eligible campaign with the most budget left (random on a tie), or None.
    Only for a customer with an active package: ads add time to it."""
    if customer is None or not customer.active_subscription() or daily_cap_reached(customer):
        return None
    eligible = eligible_campaigns(router, customer)
    exclusive = [c for c in eligible if c.exclusive]
    if exclusive:
        eligible = exclusive
    if not eligible:
        return None
    top = max(c.remaining for c in eligible)
    return random.choice([c for c in eligible if c.remaining == top])


def campaign_still_eligible(campaign: Campaign, router, customer) -> bool:
    return any(c.pk == campaign.pk for c in eligible_campaigns(router, customer))


def start_view(campaign: Campaign, router, customer, mac: str = "") -> AdView:
    return AdView.objects.create(campaign=campaign, router=router, customer=customer,
                                 device_hash=device_hash(mac) or "")


class Rejected(Exception):
    """The view can't be credited. `code` is one of REJECT_MESSAGES' keys."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _site_spiking(router, now) -> bool:
    return AdView.objects.filter(router=router, status=AdView.Status.COMPLETED,
                                 completed_at__gte=now - timedelta(hours=1)).count() \
        >= settings.AD_SITE_HOURLY_THRESHOLD


def finish_view(view: AdView, customer) -> Subscription:
    """Check and complete a view and add its minutes to the customer's active package.

    Raises Rejected("too_fast") without changing anything (they can wait and submit again).
    Other rejections mark the view rejected.
    """
    now = timezone.now()
    if view.status != AdView.Status.STARTED:
        raise Rejected("used")
    if customer is None or view.customer_id != customer.pk:
        raise Rejected("expired")
    watch = view.campaign.watch_seconds or settings.AD_MAX_VIDEO_SECONDS
    if (now - view.started_at).total_seconds() < watch:
        raise Rejected("too_fast")
    with transaction.atomic():
        # Serialise finishes per customer (daily cap) and per campaign (budget), so two
        # requests at once can't both pass the same check.
        with connection.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"ad-customer:{customer.pk}"])
        campaign = Campaign.objects.select_for_update().get(pk=view.campaign_id)
        view = AdView.objects.select_for_update().get(pk=view.pk)
        if view.status != AdView.Status.STARTED:
            raise Rejected("used")
        sub = customer.active_subscription()
        if sub:
            sub = Subscription.objects.select_for_update().get(pk=sub.pk)
        reason = None
        if not sub or sub.status != Subscription.Status.ACTIVE or sub.expires_at <= now:
            reason = "no_package"  # it ran out while they watched: nothing to add to
        elif daily_cap_reached(customer):
            reason = "cap"
        elif campaign.remaining_kes < campaign.price_per_view_kes:
            reason = "budget"
        if not reason:
            minutes = campaign.free_minutes
            sub.expires_at += timedelta(minutes=minutes)  # time only: the data cap stays as it was
            sub.save(update_fields=["expires_at"])
            provision_subscription(sub)
            view.status = AdView.Status.COMPLETED
            view.completed_at = now
            view.flagged = _site_spiking(view.router, now)
            view.subscription = sub
            view.minutes_added = minutes
            view.save(update_fields=["status", "completed_at", "flagged", "subscription", "minutes_added"])
    if reason:  # outside the transaction, so raising doesn't roll the rejection back
        AdView.objects.filter(pk=view.pk, status=AdView.Status.STARTED).update(
            status=AdView.Status.REJECTED, reject_reason=reason)
        raise Rejected(reason)
    log.info("Ad view %s: +%s min for subscription %s", view.pk, view.minutes_added, sub.pk)
    if view.flagged:
        log.warning("Ad view %s flagged: site %s over %s completed views/hour", view.pk,
                    view.router_id, settings.AD_SITE_HOURLY_THRESHOLD)
    return sub


def reconnect(sub: Subscription) -> None:
    """Drop the customer's live sessions so the next login picks up the new end time: the
    router fixes a session's length when it starts (FreeRADIUS caps it at Expiration)."""
    coa.disconnect_everywhere(sub.radius_username)


def end_expired_free_access() -> int:
    """Remove expired free logins (from the old free-WiFi flow) and kick anyone still online with one."""
    n = 0
    for access in FreeAccess.objects.filter(expires_at__lte=timezone.now()):
        deprovision_user(access.username)
        username = access.username
        transaction.on_commit(lambda u=username: coa.disconnect_everywhere(u))
        access.delete()
        n += 1
    return n


def purge_old_views() -> int:
    cutoff = timezone.now() - timedelta(days=settings.AD_VIEW_RETENTION_DAYS)
    deleted, _ = AdView.objects.filter(started_at__lt=cutoff).delete()
    return deleted
