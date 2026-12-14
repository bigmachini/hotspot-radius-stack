"""Giving customers back the time they lost while their router was offline.

When a router answers again, the outage (last answered check -> first answered check) is recorded
and left PENDING for a few minutes: outages close together merge, and open RADIUS sessions get
time to send an interim update. settle_outages() then credits it, or holds it for the owner to
decide when every router went down together (more likely the server or VPN than the sites).
"""
import math
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.customers.models import Subscription
from apps.radius.models import RadAcct
from apps.radius.services import provision_user

from . import notify
from .models import Outage, RouterCheck, TimeCredit

MERGE_GAP = timedelta(minutes=10)    # outages closer than this count as one
SETTLE_AFTER = timedelta(minutes=10)  # wait for interim updates before deciding
NO_CHECKS_GAP = timedelta(minutes=15)  # the worker wasn't running: not an outage


def _minutes(delta: timedelta) -> int:
    return math.ceil(delta.total_seconds() / 60)


def _when(outage: Outage) -> str:
    start, end = timezone.localtime(outage.started_at), timezone.localtime(outage.ended_at)
    return f"{start:%H:%M}–{end:%H:%M}" if start.date() == end.date() else f"{start:%d %b %H:%M}–{end:%d %b %H:%M}"


def record_recovery(router, check: RouterCheck, history: list[RouterCheck]) -> Outage | None:
    """Called when `check` answered and the one before didn't. `history` is newest first."""
    started, newer = None, check
    for c in history:
        if newer.checked_at - c.checked_at > NO_CHECKS_GAP:
            started = None if c.reachable else newer.checked_at  # no checks for a while: not counted
            break
        if c.reachable:
            started = c.checked_at
            break
        newer = c
    if started is None or started >= check.checked_at:
        return None
    restarted = bool(check.uptime_seconds is not None
                     and check.uptime_seconds < (check.checked_at - started).total_seconds())
    previous = Outage.objects.filter(router=router, status=Outage.Status.PENDING,
                                     ended_at__gte=started - MERGE_GAP).order_by("-ended_at").first()
    if previous:
        previous.ended_at = check.checked_at
        previous.restarted = previous.restarted or restarted
        previous.save(update_fields=["ended_at", "restarted"])
        return previous
    outage, _ = Outage.objects.get_or_create(router=router, started_at=started,
                                             defaults={"ended_at": check.checked_at, "restarted": restarted})
    return outage


def _all_routers_down(outage: Outage) -> bool:
    """Every other router that was answering before this outage stopped answering during it."""
    from apps.routers.models import Router
    others = 0
    for router in Router.objects.filter(is_active=True).exclude(pk=outage.router_id):
        before = router.checks.filter(checked_at__lte=outage.started_at).order_by("-checked_at").first()
        if not (before and before.reachable):
            continue  # already down, or no checks: tells us nothing
        others += 1
        during = router.checks.filter(checked_at__gt=outage.started_at, checked_at__lt=outage.ended_at)
        if not during.filter(reachable=False).exists():
            return False
    return others > 0


def _bytes(qs):
    return qs.annotate(total=Coalesce(F("acctinputoctets"), 0) + Coalesce(F("acctoutputoctets"), 0))


def snapshot_sessions(router, check: RouterCheck) -> None:
    """On the first failed check: what the router last reported for each open session."""
    rows = _bytes(RadAcct.objects.filter(nasipaddress=router.tunnel_ip, acctstoptime__isnull=True))
    check.sessions = {r.acctuniqueid: [r.total, (r.acctupdatetime or r.acctstarttime).isoformat()]
                      for r in rows if r.acctstarttime}
    check.save(update_fields=["sessions"])


def _had_internet(sub: Subscription, outage: Outage) -> bool:
    """A session from before the outage that the router reported again afterwards, and that kept
    moving data in between: they were browsing (e.g. only the VPN dropped). A session that stayed
    open but moved almost nothing had no internet, and is credited like everyone else."""
    after = _bytes(RadAcct.objects.filter(username=sub.radius_username, nasipaddress=outage.router.tunnel_ip,
                                          acctstarttime__lte=outage.started_at,
                                          acctupdatetime__gt=outage.ended_at))
    snap = (RouterCheck.objects.filter(router=outage.router, checked_at__gt=outage.started_at,
                                       checked_at__lt=outage.ended_at, sessions__isnull=False)
            .order_by("checked_at").first())
    limit = settings.MONITOR["OUTAGE_MAX_KB_PER_MIN"] * 1024
    for row in after:
        before = (snap.sessions or {}).get(row.acctuniqueid) if snap else None
        if not before:
            continue  # nothing to compare with: credit them
        minutes = (row.acctupdatetime - datetime.fromisoformat(before[1])).total_seconds() / 60
        if minutes > 0 and (row.total - before[0]) / minutes >= limit:
            return True
    return False


@transaction.atomic
def give_time_back(outage: Outage) -> list[TimeCredit]:
    """Credit every paid package at this router that was running when the outage started."""
    outage = Outage.objects.select_for_update().get(pk=outage.pk)
    if outage.status == Outage.Status.CREDITED:
        return []
    now = timezone.now()
    credits = []
    subs = (Subscription.objects.select_related("customer", "plan")
            .filter(router=outage.router, status__in=[Subscription.Status.ACTIVE, Subscription.Status.EXPIRED,
                                                     Subscription.Status.SUPERSEDED],
                    starts_at__lte=outage.started_at, expires_at__gt=outage.started_at)
            .order_by("-expires_at"))
    done = set()
    for sub in subs:
        if sub.customer_id in done or _had_internet(sub, outage):
            continue
        done.add(sub.customer_id)
        lost = min(min(sub.expires_at, outage.ended_at) - outage.started_at, sub.plan.duration)
        minutes = _minutes(lost)
        if minutes < 1:
            continue
        # A newer purchase carries the remaining time: credit the package they have now.
        target = sub.customer.active_subscription() or sub
        before = target.expires_at
        target.expires_at = max(before, now) + timedelta(minutes=minutes)
        target.status = Subscription.Status.ACTIVE
        target.save(update_fields=["expires_at", "status"])
        provision_user(target.radius_username, target.radius_password, target.plan.radius_group, target.expires_at)
        credits.append(TimeCredit.objects.create(outage=outage, subscription=target, minutes=minutes,
                                                 expires_before=before, expires_after=target.expires_at))
    outage.status, outage.decided_at = Outage.Status.CREDITED, now
    outage.note = f"{len(credits)} customers given time back"
    outage.save(update_fields=["status", "decided_at", "note"])
    return credits


@transaction.atomic
def undo(outage: Outage) -> int:
    """Take back one outage's credits. Packages that end up in the past are ended by the usual task."""
    outage = Outage.objects.select_for_update().get(pk=outage.pk)
    if outage.status != Outage.Status.CREDITED:
        return 0
    n = 0
    for credit in outage.credits.select_related("subscription__customer", "subscription__plan"):
        sub = credit.subscription
        sub.expires_at -= timedelta(minutes=credit.minutes)
        sub.save(update_fields=["expires_at"])
        if sub.status == Subscription.Status.ACTIVE:
            provision_user(sub.radius_username, sub.radius_password, sub.plan.radius_group, sub.expires_at)
        n += 1
    outage.credits.all().delete()
    outage.status, outage.decided_at, outage.note = Outage.Status.UNDONE, timezone.now(), f"{n} credits undone"
    outage.save(update_fields=["status", "decided_at", "note"])
    return n


def settle_outages(now=None) -> None:
    now = now or timezone.now()
    for outage in Outage.objects.select_related("router").filter(status=Outage.Status.PENDING,
                                                                 ended_at__lte=now - SETTLE_AFTER):
        name = outage.router.name
        latest = outage.router.checks.order_by("-checked_at").first()
        if latest and not latest.reachable and latest.checked_at - outage.ended_at < MERGE_GAP + SETTLE_AFTER:
            continue  # down again soon after: wait, the two may merge
        if outage.duration < timedelta(minutes=settings.MONITOR["OFFLINE_MINUTES"]):
            outage.delete()  # a short drop: nothing to give back
        elif _all_routers_down(outage):
            outage.status, outage.note = Outage.Status.HELD, "All routers stopped answering at the same time"
            outage.save(update_fields=["status", "note"])
            notify.send_email(
                f"{name}: time NOT given back automatically",
                f"{name} and every other router stopped answering {_when(outage)}. That usually means the "
                f"server or the VPN was down, not the sites, so customers may have had internet all along.\n\n"
                f"If the sites really were down, give the time back in Admin → Monitoring → Outages: select "
                f"this outage, then 'Give time back'.")
        else:
            credits = give_time_back(outage)
            what = "power cut" if outage.restarted else "outage"
            body = f"{name} was offline {_when(outage)} ({_minutes(outage.duration)} min, {what}).\n\n"
            if credits:
                body += (f"{len(credits)} customers were given back {min(c.minutes for c in credits)}–"
                         f"{max(c.minutes for c in credits)} min "
                         f"({sum(c.minutes for c in credits)} min in all). Details in Admin → Monitoring → Outages.")
            else:
                body += "No customer had a package running there that was cut off, so no time was added."
            notify.send_email(f"{name}: {len(credits)} customers given time back", body)


def unseen_credit_text(customer) -> str | None:
    """The line for the customer's first portal visit after a credit; marks it seen."""
    credit = (TimeCredit.objects.select_related("outage__router", "subscription")
              .filter(subscription__customer=customer, seen_at=None, outage__status=Outage.Status.CREDITED)
              .order_by("-created_at").first())
    if not credit:
        return None
    TimeCredit.objects.filter(subscription__customer=customer, seen_at=None).update(seen_at=timezone.now())
    sub = customer.active_subscription()
    if not sub:
        return None
    reason = "of a power cut at" if credit.outage.restarted else "the WiFi at"
    tail = "" if credit.outage.restarted else " was offline"
    until = timezone.localtime(sub.expires_at)
    return (f"We added {credit.minutes} min to your package because {reason} {credit.outage.router.name}"
            f"{tail} {_when(credit.outage)}. Your package now runs until {until:%H:%M}"
            f"{'' if until.date() == timezone.localdate() else until.strftime(' on %a %d %b')}.")
