"""Choosing an ad, checking a finished view and granting the free minutes.

The server is the source of truth: the browser only reports "I finished", and
finish_view() checks the timing, the daily cap and the budget before granting anything.
"""
import hashlib
import hmac
import logging
import random
import re
import secrets
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.radius import coa
from apps.radius.services import deprovision_user, provision_free_user

from .models import AdView, Campaign, FreeAccess, PollOption, PollTally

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


def completed_today(dhash: str) -> int:
    return AdView.objects.filter(device_hash=dhash, status=AdView.Status.COMPLETED,
                                 completed_at__gte=_today_start()).count()


def daily_cap_reached(dhash: str) -> bool:
    return completed_today(dhash) >= settings.FREE_SESSIONS_PER_DEVICE_PER_DAY


def eligible_campaigns(router, dhash: str, now=None):
    """Active, in-date campaigns for this site with budget left that this device hasn't seen recently."""
    now = now or timezone.now()
    qs = (Campaign.objects.with_stats()
          .filter(is_active=True, sponsor__is_active=True, starts_at__lte=now)
          .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now))
          .filter(remaining__gte=F("price_per_view_kes")))
    # Targeting through a subquery, so the routers join can't multiply the view counts.
    targeted = Campaign.routers.through.objects.values("campaign_id")
    untargeted = ~Q(pk__in=targeted)
    if router is not None:
        qs = qs.filter(untargeted | Q(pk__in=targeted.filter(router=router)))
    else:
        qs = qs.filter(untargeted)  # unknown site: only untargeted campaigns
    seen = AdView.objects.filter(device_hash=dhash, status=AdView.Status.COMPLETED)
    if settings.AD_REPEAT_COOLDOWN_DAYS > 0:
        seen = seen.filter(completed_at__gte=now - timedelta(days=settings.AD_REPEAT_COOLDOWN_DAYS))
    qs = qs.exclude(pk__in=seen.values("campaign_id"))
    return list(qs)


def pick_campaign(router, dhash: str | None) -> Campaign | None:
    """The eligible campaign with the most budget left (random on a tie), or None."""
    if not dhash or daily_cap_reached(dhash):
        return None
    eligible = eligible_campaigns(router, dhash)
    exclusive = [c for c in eligible if c.exclusive]
    if exclusive:
        eligible = exclusive
    if not eligible:
        return None
    top = max(c.remaining for c in eligible)
    return random.choice([c for c in eligible if c.remaining == top])


def campaign_still_eligible(campaign: Campaign, router, dhash: str) -> bool:
    return any(c.pk == campaign.pk for c in eligible_campaigns(router, dhash))


def start_view(campaign: Campaign, router, dhash: str) -> AdView:
    return AdView.objects.create(campaign=campaign, router=router, device_hash=dhash)


class Rejected(Exception):
    """The view can't be credited. `code` is one of REJECT_MESSAGES' keys."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _site_spiking(router, now) -> bool:
    return AdView.objects.filter(router=router, status=AdView.Status.COMPLETED,
                                 completed_at__gte=now - timedelta(hours=1)).count() \
        >= settings.AD_SITE_HOURLY_THRESHOLD


def increment_tally(campaign: Campaign, option: PollOption, router, date) -> None:
    """Add one answer to the (campaign, option, site, day) counter. No device is recorded."""
    lookup = dict(campaign=campaign, option=option, router=router, date=date)
    updated = PollTally.objects.filter(**lookup).update(count=F("count") + 1)
    if updated:
        return
    try:
        with transaction.atomic():
            PollTally.objects.create(count=1, **lookup)
    except IntegrityError:  # another request created the row first
        PollTally.objects.filter(**lookup).update(count=F("count") + 1)


def finish_view(view: AdView, option: PollOption, mac: str) -> FreeAccess:
    """Check and complete a view, count the poll answer and grant free access.

    Raises Rejected("too_fast") without changing anything (they can wait and submit again).
    Other rejections mark the view rejected.
    """
    now = timezone.now()
    if view.status != AdView.Status.STARTED:
        raise Rejected("used")
    if option.campaign_id != view.campaign_id:
        raise Rejected("bad_option")
    if (now - view.started_at).total_seconds() < settings.AD_MIN_WATCH_SECONDS:
        raise Rejected("too_fast")
    norm_mac = normalise_mac(mac)
    with transaction.atomic():
        # Serialise finishes per device (daily cap) and per campaign (budget), so two
        # requests at once can't both pass the same check.
        with connection.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"ad-device:{view.device_hash}"])
        campaign = Campaign.objects.select_for_update().get(pk=view.campaign_id)
        view = AdView.objects.select_for_update().get(pk=view.pk)
        if view.status != AdView.Status.STARTED:
            raise Rejected("used")
        reason = None
        if not norm_mac or device_hash(norm_mac) != view.device_hash:
            reason = "device"
        elif daily_cap_reached(view.device_hash):
            reason = "cap"
        elif campaign.remaining_kes < campaign.price_per_view_kes:
            reason = "budget"
        if not reason:
            view.status = AdView.Status.COMPLETED
            view.completed_at = now
            view.flagged = _site_spiking(view.router, now)
            view.save(update_fields=["status", "completed_at", "flagged"])
            increment_tally(campaign, option, view.router, timezone.localdate(now))
            access = grant_free_access(campaign.free_minutes, view.router, norm_mac)
    if reason:  # outside the transaction, so raising doesn't roll the rejection back
        AdView.objects.filter(pk=view.pk, status=AdView.Status.STARTED).update(
            status=AdView.Status.REJECTED, reject_reason=reason)
        raise Rejected(reason)
    if view.flagged:
        log.warning("Ad view %s flagged: site %s over %s completed views/hour", view.pk,
                    view.router_id, settings.AD_SITE_HOURLY_THRESHOLD)
    return access


def grant_free_access(minutes: int, router, mac: str | None) -> FreeAccess:
    """Create a one-off RADIUS login good for `minutes`, like a paid package but without a phone."""
    expires = timezone.now() + timedelta(minutes=minutes)
    username = f"free{secrets.token_hex(4)}"
    password = f"{secrets.randbelow(10**6):06d}"
    access = FreeAccess.objects.create(username=username, router=router, expires_at=expires)
    access.password = password  # not stored on the model; only needed for the router redirect
    provision_free_user(username, password, expires, minutes * 60,
                        mac=mac if settings.AD_BIND_LOGIN_TO_MAC else None,
                        rate_limit=settings.AD_FREE_RATE_LIMIT)
    return access


def end_expired_free_access() -> int:
    """Remove expired free logins and kick anyone still online with one."""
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
