"""Portal pages for sponsored free WiFi: consent -> watch -> router login.

The device is known from the router's MAC parameter, hashed (services.device_hash). That
parameter can be typed into a URL, so it is used only for the daily cap and no-repeat rule,
never to identify a customer, and the free login is bound to the same MAC on the RADIUS side
(AD_BIND_LOGIN_TO_MAC), so a made-up MAC gets a login that its real device can't use.
"""
import logging

from django.conf import settings
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.portal.views import SESSION_KEY, _remember_router_params, _router_login_url, remember_free_wifi
from apps.routers.services import router_by_identity

from . import services
from .models import AdView, Campaign

log = logging.getLogger(__name__)

OFFER_KEY = "ad_offer"
VIEW_KEY = "ad_view"

REJECT_MESSAGES = {
    "no_device": "Free WiFi works when you open this page from the WiFi login. Connect to the WiFi and try again.",
    "cap": "You've used today's free sessions on this device. Buy a package with M-Pesa to keep browsing.",
    "none": "There are no sponsored sessions available right now. You can still buy a package with M-Pesa.",
    "budget": "This sponsored session has just ended. You can buy a package with M-Pesa.",
    "device": "We couldn't match this device to the ad you watched. Please start again.",
    "used": "That ad has already been used. Start again to watch another, or pay with M-Pesa.",
    "expired": "Your ad session has expired. Please start again.",
}


def _router(hs):
    return router_by_identity(hs.get("router"))


def _reject(request, code):
    request.session.pop(VIEW_KEY, None)
    request.session.pop(OFFER_KEY, None)
    messages.error(request, REJECT_MESSAGES[code])
    return redirect("portal-index")


def free_offer_available(hs) -> Campaign | None:
    """For the login page: the campaign this device would see, if any. Never raises."""
    try:
        return services.pick_campaign(_router(hs), services.device_hash(hs.get("mac", "")))
    except Exception:  # the M-Pesa page must keep working whatever happens here
        log.exception("Could not check for a sponsored offer")
        return None


def offer(request):
    """Consent screen: who sponsors the ad and what is shared."""
    hs = _remember_router_params(request)
    dhash = services.device_hash(hs.get("mac", ""))
    if not dhash:
        return _reject(request, "no_device")
    if services.daily_cap_reached(dhash):
        return _reject(request, "cap")
    campaign = services.pick_campaign(_router(hs), dhash)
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
    dhash = services.device_hash(hs.get("mac", ""))
    if not dhash:
        return _reject(request, "no_device")
    campaign = Campaign.objects.filter(pk=request.session.get(OFFER_KEY)).first()
    if not campaign:
        return _reject(request, "expired")
    if services.daily_cap_reached(dhash):
        return _reject(request, "cap")
    router = _router(hs)
    if not services.campaign_still_eligible(campaign, router, dhash):
        return _reject(request, "none")
    view = services.start_view(campaign, router, dhash)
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
        access = services.finish_view(view, hs.get("mac", ""))
    except services.Rejected as exc:
        if exc.code == "too_fast":
            messages.error(request, "Please watch the whole ad first.")
            return _watch_page(request, view, status=400)
        log.info("Ad view %s rejected: %s", view.pk, exc.code)
        return _reject(request, exc.code)
    request.session.pop(VIEW_KEY, None)
    remember_free_wifi(request, access.expires_at)
    # Land on "My package", which shows the free time left (in the same browser, so no PIN needed).
    url = _router_login_url(hs, access.username, access.password, request.build_absolute_uri(reverse("portal-me")))
    if url:
        log.info("Free access %s: sending to router login", access.username)
        return redirect(url)
    return render(request, "ads/ready.html", {"access": access, "minutes": view.campaign.free_minutes})
