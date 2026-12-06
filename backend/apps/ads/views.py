"""Portal pages for sponsored free WiFi: consent -> watch -> poll -> router login.

The device is known from the router's MAC parameter, hashed (services.device_hash). That
parameter can be typed into a URL, so it is used only for the daily cap and no-repeat rule,
never to identify a customer, and the free login is bound to the same MAC on the RADIUS side
(AD_BIND_LOGIN_TO_MAC), so a made-up MAC gets a login that its real device can't use.
"""
import logging

from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.portal.views import SESSION_KEY, _remember_router_params, _router_login_url
from apps.routers.models import Router

from . import services
from .forms import PollForm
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
    "bad_option": "Choose one of the answers to continue.",
    "expired": "Your ad session has expired. Please start again.",
}


def _router(hs):
    name = hs.get("router")
    return Router.objects.filter(name=name, is_active=True).first() if name else None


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
    return render(request, "ads/offer.html", {"campaign": campaign,
                                              "min_seconds": settings.AD_MIN_WATCH_SECONDS})


@require_POST
def start(request):
    """The customer agreed: record the start time on the server."""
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


def _watch_page(request, view, form=None, status=200):
    elapsed = (timezone.now() - view.started_at).total_seconds()
    return render(request, "ads/watch.html", {
        "view": view, "campaign": view.campaign,
        "form": form or PollForm(campaign=view.campaign),
        "wait_seconds": max(int(settings.AD_MIN_WATCH_SECONDS - elapsed + 0.999), 0),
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
    form = PollForm(request.POST, campaign=view.campaign)
    if not form.is_valid():
        return _watch_page(request, view, form, status=400)
    hs = request.session.get(SESSION_KEY, {})
    try:
        access = services.finish_view(view, form.cleaned_data["option"], hs.get("mac", ""))
    except services.Rejected as exc:
        if exc.code == "too_fast":
            messages.error(request, "Please watch the whole ad before answering.")
            return _watch_page(request, view, form, status=400)
        log.info("Ad view %s rejected: %s", view.pk, exc.code)
        return _reject(request, exc.code)
    request.session.pop(VIEW_KEY, None)
    url = _router_login_url(hs, access.username, access.password)
    if url:
        log.info("Free access %s: sending to router login", access.username)
        return redirect(url)
    return render(request, "ads/ready.html", {"access": access, "minutes": view.campaign.free_minutes})
