"""Portal pages for sponsored minutes: consent -> watch -> minutes added -> reconnect.

Only a customer the portal recognises (the signed "My package" cookie, set after paying or
entering phone + PIN) with an active package is offered an ad. The minutes go onto that
package. Limits (daily cap, no-repeat) are per customer, not per device.
"""
import logging

from django.conf import settings
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.portal import customer as me_cookie
from apps.portal.views import SESSION_KEY, _remember_router_params, _router_login_url
from apps.routers.services import router_by_identity

from . import services
from .models import AdView, Campaign

log = logging.getLogger(__name__)

OFFER_KEY = "ad_offer"
VIEW_KEY = "ad_view"

REJECT_MESSAGES = {
    "no_package": "Ads add time to an active package. Buy a package with M-Pesa first.",
    "cap": "You've watched today's ads. Come back tomorrow, or top up with M-Pesa.",
    "none": "There are no sponsored minutes available right now. You can top up with M-Pesa.",
    "budget": "This sponsored offer has just ended. You can top up with M-Pesa.",
    "used": "That ad has already been used. Start again to watch another.",
    "expired": "Your ad session has expired. Please start again.",
}


def _customer(request):
    return me_cookie.recognised(request)


def _router(hs, customer=None):
    """The site the customer is at, else the one their package was bought at."""
    router = router_by_identity(hs.get("router"))
    if router is None and customer is not None:
        sub = customer.active_subscription()
        router = sub.router if sub else None
    return router


def _reject(request, code):
    request.session.pop(VIEW_KEY, None)
    request.session.pop(OFFER_KEY, None)
    messages.error(request, REJECT_MESSAGES[code])
    return redirect("portal-me" if code != "no_package" else "portal-index")


def ad_offer_for(request, hs) -> Campaign | None:
    """For the portal pages: the campaign this customer would see, if any. Never raises."""
    try:
        customer = _customer(request)
        return services.pick_campaign(_router(hs, customer), customer) if customer else None
    except Exception:  # the M-Pesa page must keep working whatever happens here
        log.exception("Could not check for a sponsored offer")
        return None


def offer(request):
    """Consent screen: who sponsors the ad and how many minutes it adds."""
    hs = _remember_router_params(request)
    customer = _customer(request)
    if not customer or not customer.active_subscription():
        return _reject(request, "no_package")
    if services.daily_cap_reached(customer):
        return _reject(request, "cap")
    campaign = services.pick_campaign(_router(hs, customer), customer)
    if not campaign:
        return _reject(request, "none")
    request.session[OFFER_KEY] = campaign.pk
    return render(request, "ads/offer.html", {"campaign": campaign})


@require_POST
def start(request):
    """The customer agreed: record the start time on the server.

    The consent page sends this with fetch (header X-Ad-Start) while the video is already
    playing, so it starts with the tap itself: phones and the Mac/iPhone WiFi login window
    don't autoplay video on a freshly opened page. That call gets JSON instead of a redirect;
    a refusal's message stays in the session for the page it sends the customer to.
    """
    resp = _start(request)
    if request.headers.get("X-Ad-Start") != "1":
        return resp
    view = _own_view(request)
    if resp["Location"] == reverse("ads-watch") and view:
        return JsonResponse({"ok": True, "wait": _wait_seconds(view)})
    return JsonResponse({"ok": False, "next": resp["Location"]})


def _start(request):
    hs = request.session.get(SESSION_KEY, {})
    customer = _customer(request)
    if not customer or not customer.active_subscription():
        return _reject(request, "no_package")
    campaign = Campaign.objects.filter(pk=request.session.get(OFFER_KEY)).first()
    if not campaign:
        return _reject(request, "expired")
    if services.daily_cap_reached(customer):
        return _reject(request, "cap")
    router = _router(hs, customer)
    if not services.campaign_still_eligible(campaign, router, customer):
        return _reject(request, "none")
    view = services.start_view(campaign, router, customer, hs.get("mac", ""))
    request.session[VIEW_KEY] = view.pk
    request.session.pop(OFFER_KEY, None)
    return redirect("ads-watch")


def _own_view(request) -> AdView | None:
    pk = request.session.get(VIEW_KEY)
    return AdView.objects.select_related("campaign__sponsor").filter(pk=pk).first() if pk else None


def _wait_seconds(view) -> int:
    elapsed = (timezone.now() - view.started_at).total_seconds()
    watch = view.campaign.watch_seconds or settings.AD_MAX_VIDEO_SECONDS
    return max(int(watch - elapsed + 0.999), 0)


def _watch_page(request, view, status=200):
    return render(request, "ads/watch.html", {
        "view": view, "campaign": view.campaign, "wait_seconds": _wait_seconds(view),
    }, status=status)


def watch(request):
    view = _own_view(request)
    if not view or view.status != AdView.Status.STARTED:
        return _reject(request, "expired")
    return _watch_page(request, view)


@require_POST
def finish(request):
    view = _own_view(request)
    if not view:
        return _reject(request, "expired")
    hs = request.session.get(SESSION_KEY, {})
    try:
        sub = services.finish_view(view, _customer(request))
    except services.Rejected as exc:
        if exc.code == "too_fast":
            messages.error(request, "Please watch the whole ad first.")
            return _watch_page(request, view, status=400)
        log.info("Ad view %s rejected: %s", view.pk, exc.code)
        return _reject(request, exc.code)
    request.session.pop(VIEW_KEY, None)
    until = timezone.localtime(sub.expires_at)
    messages.success(request, f"Thanks for watching: we added {view.campaign.free_minutes} min. "
                              f"Your package now runs until {until:%H:%M}.")
    # The router fixed this phone's session length at login, so log it in again with the new
    # end time. Off the WiFi (no router login link) there's no session to refresh.
    url = _router_login_url(hs, sub.radius_username, sub.radius_password,
                            request.build_absolute_uri(reverse("portal-me")))
    if hs.get("link_login") and url:
        services.reconnect(sub)
        log.info("Ad view %s: reconnecting %s for the new end time", view.pk, sub.radius_username)
        return redirect(url)
    return redirect("portal-me")
