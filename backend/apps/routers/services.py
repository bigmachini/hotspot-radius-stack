"""Working out which router (site) a customer is on."""
import logging
from collections import Counter

from django.db.models import Q

from apps.customers.models import Subscription
from apps.payments.models import Payment
from apps.radius.models import RadAcct

from .models import Router

log = logging.getLogger(__name__)


def router_by_identity(identity: str | None) -> Router | None:
    """The active router whose name is this /system identity, ignoring case and outer spaces."""
    identity = (identity or "").strip()
    if not identity:
        return None
    routers = Router.objects.filter(is_active=True)
    router = routers.filter(name=identity).first() or routers.filter(name__iexact=identity).first()
    if not router:
        log.warning("No active router in the admin is named %r, the identity the hotspot sent", identity[:80])
    return router


def _session_address(sub: Subscription) -> str | None:
    """Tunnel IP of the router the customer was on when the package started, or first used it on.

    The device that bought the package counts before any other device.
    """
    sessions = (RadAcct.objects.filter(username=sub.radius_username, acctstarttime__lte=sub.expires_at)
                .filter(Q(acctstoptime__isnull=True) | Q(acctstoptime__gte=sub.starts_at))
                .order_by("acctstarttime"))
    first = sub.mac_address and sessions.filter(callingstationid__iexact=sub.mac_address).first()
    first = first or sessions.first()
    return first.nasipaddress if first else None


def fill_missing_routers(since=None, dry_run=False) -> dict:
    """Set the router on packages (and their payments) that have none, from RADIUS accounting.

    Covers purchases where the hotspot's identity didn't arrive or match. Only fills blanks,
    so it's safe to repeat.
    """
    subs = Subscription.objects.filter(Q(router=None) | Q(payment__isnull=False, payment__router=None))
    if since:
        subs = subs.filter(created_at__gte=since)
    by_ip = {r.tunnel_ip: r for r in Router.objects.all()}
    result = {"filled": Counter(), "no_session": 0, "unknown_ips": Counter()}
    for sub in subs.select_related("customer", "router", "payment__router"):
        router = sub.router or (sub.payment.router if sub.payment else None)
        if not router:
            address = _session_address(sub)
            if not address:
                result["no_session"] += 1
                continue
            router = by_ip.get(address)
            if not router:
                result["unknown_ips"][address] += 1
                continue
        result["filled"][router.name] += 1
        if not dry_run:
            Subscription.objects.filter(pk=sub.pk, router=None).update(router=router)
            Payment.objects.filter(pk=sub.payment_id, router=None).update(router=router)
    return result
