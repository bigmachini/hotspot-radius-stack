"""Write RADIUS rows for plans and subscriptions.

FreeRADIUS reads these on every Access-Request, so changes take effect on the
customer's next login. Use apps.radius.coa to change a session that is already online.
"""
from datetime import datetime

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import RadAcct, RadCheck, RadGroupReply, RadReply, RadUserGroup

FOUR_GB = 2**32


def expiration_value(dt: datetime) -> str:
    """Format for FreeRADIUS's Expiration attribute, in the server's local time zone.

    rlm_expiration rejects logins after this time and caps Session-Timeout
    to the time remaining, so access ends even if the Celery worker is down.
    """
    return timezone.localtime(dt).strftime("%d %b %Y %H:%M:%S")


def reply_rows(rate_limit: str, data_limit_mb: int | None, devices: int) -> list[tuple[str, str]]:
    """RADIUS reply attributes for a package: speed, devices and data limit per session."""
    rows = [
        ("Acct-Interim-Interval", str(settings.RADIUS_INTERIM_INTERVAL)),
        # Devices online at once per login. MikroTik's hotspot uses it instead of the user
        # profile's shared-users, and counts per router, not across sites.
        ("Port-Limit", str(devices)),
    ]
    if rate_limit:
        rows.append(("Mikrotik-Rate-Limit", rate_limit))
    if data_limit_mb:
        total = data_limit_mb * 1024 * 1024
        rows.append(("Mikrotik-Total-Limit", str(total % FOUR_GB)))
        if total >= FOUR_GB:
            rows.append(("Mikrotik-Total-Limit-Gigawords", str(total // FOUR_GB)))
    return rows


@transaction.atomic
def sync_plan_group(plan) -> None:
    """Mirror a Plan into radgroupreply (speed, devices and per-session data limit)."""
    group = plan.radius_group
    RadGroupReply.objects.filter(groupname=group).delete()
    RadGroupReply.objects.bulk_create(
        [RadGroupReply(groupname=group, attribute=a, op=":=", value=v)
         for a, v in reply_rows(plan.rate_limit, plan.data_limit_mb, plan.devices)]
    )


@transaction.atomic
def provision_user(username: str, password: str, group: str, expires_at: datetime,
                   replies: list[tuple[str, str]] | None = None) -> None:
    """Create or replace the RADIUS login for a paid subscription.

    Normally the login joins the package's group, which holds its speed, devices and data
    limit (see sync_plan_group). With `replies` (a router with its own speed or data cap)
    the login gets those as its own attributes and no group, because a group's := values
    would replace the login's own.
    """
    RadCheck.objects.filter(username=username).delete()
    RadReply.objects.filter(username=username).delete()
    RadUserGroup.objects.filter(username=username).delete()

    RadCheck.objects.bulk_create([
        RadCheck(username=username, attribute="Cleartext-Password", op=":=", value=password),
        RadCheck(username=username, attribute="Expiration", op=":=", value=expiration_value(expires_at)),
    ])
    if replies:
        RadReply.objects.bulk_create([RadReply(username=username, attribute=a, op=":=", value=v) for a, v in replies])
    else:
        RadUserGroup.objects.create(username=username, groupname=group, priority=1)


@transaction.atomic
def provision_free_user(username: str, password: str, expires_at: datetime, session_seconds: int,
                        mac: str | None = None, rate_limit: str = "") -> None:
    """A one-off login for sponsored free WiFi (apps.ads): no plan group, limits set per user.

    Session-Timeout ends the session; Expiration stops it being reused. With `mac`
    ("AA:BB:CC:DD:EE:FF", as MikroTik sends Calling-Station-Id) the login only works
    from that device.
    """
    RadCheck.objects.filter(username=username).delete()
    RadReply.objects.filter(username=username).delete()
    RadUserGroup.objects.filter(username=username).delete()
    checks = [
        RadCheck(username=username, attribute="Cleartext-Password", op=":=", value=password),
        RadCheck(username=username, attribute="Expiration", op=":=", value=expiration_value(expires_at)),
    ]
    if mac:
        checks.append(RadCheck(username=username, attribute="Calling-Station-Id", op="==", value=mac))
    RadCheck.objects.bulk_create(checks)
    replies = [
        RadReply(username=username, attribute="Session-Timeout", op=":=", value=str(session_seconds)),
        RadReply(username=username, attribute="Acct-Interim-Interval", op=":=",
                 value=str(settings.RADIUS_INTERIM_INTERVAL)),
    ]
    if rate_limit:
        replies.append(RadReply(username=username, attribute="Mikrotik-Rate-Limit", op=":=", value=rate_limit))
    RadReply.objects.bulk_create(replies)


@transaction.atomic
def deprovision_user(username: str) -> None:
    """Remove the login so the user cannot sign in again."""
    RadCheck.objects.filter(username=username).delete()
    RadReply.objects.filter(username=username).delete()
    RadUserGroup.objects.filter(username=username).delete()


def open_sessions(username: str):
    return RadAcct.objects.filter(username=username, acctstoptime__isnull=True)


def bytes_used_since(username: str, since: datetime) -> int:
    total = 0
    for row in RadAcct.objects.filter(username=username, acctstarttime__gte=since).only(
        "acctinputoctets", "acctoutputoctets"
    ):
        total += row.total_bytes
    return total
