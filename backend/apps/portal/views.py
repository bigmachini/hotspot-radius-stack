"""Captive portal.

The router's hotspot login.html redirects here with its login URL and the
client's MAC/IP (see mikrotik/hotspot/login.html). After payment we send the
browser back to the router's /login with the username and PIN, and the router
authenticates them against FreeRADIUS.
"""
import logging
import time
from datetime import timedelta
from urllib.parse import urlencode, urlparse

from django.conf import settings
from django.core.cache import cache
from django.contrib import messages
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.customers.phone import display_format
from apps.payments.daraja import DarajaError
from apps.payments.models import Payment
from apps.payments.services import start_payment
from apps.plans.models import Plan
from apps.routers.services import router_by_identity

from . import customer as me_cookie
from .forms import BuyForm, ReloginForm

log = logging.getLogger(__name__)
SESSION_KEY = "hotspot"
# How long one STK prompt blocks another to the same phone (Safaricom prompts time out in about a minute).
STK_WINDOW = timedelta(seconds=90)


def _remember_router_params(request):
    """Keep the router's parameters in the session across portal pages."""
    keys = ("link_login", "dst", "mac", "ip", "router")
    if any(k in request.GET for k in keys):
        # "at" dates the visit, so buying can require a recent pass through the hotspot.
        request.session[SESSION_KEY] = {**{k: request.GET.get(k, "") for k in keys}, "at": time.time()}
    return request.session.get(SESSION_KEY, {})


def _router_login_url(hs: dict, username: str, password: str, dst: str | None = None) -> str | None:
    # The router's own login link if we have it, else the configured hotspot login page.
    link = hs.get("link_login", "") or settings.HOTSPOT_LOGIN_URL
    parsed = urlparse(link)
    # Only redirect to a plain router login URL, never to an arbitrary site
    if parsed.scheme not in ("http", "https") or not parsed.path.endswith("/login"):
        return None
    # Always land on AFTER_LOGIN_URL: the router's dst is usually a phone's captive-portal
    # check URL (connectivitycheck, captive.apple.com and so on), which makes no sense to show.
    return f"{link}?{urlencode({'username': username, 'password': password, 'dst': dst or settings.AFTER_LOGIN_URL})}"


def _hotspot_is_recent(hs) -> bool:
    """Whether this browser came through a hotspot within HOTSPOT_PARAMS_MAX_AGE."""
    try:
        return time.time() - float(hs.get("at") or 0) <= settings.HOTSPOT_PARAMS_MAX_AGE.total_seconds()
    except (TypeError, ValueError):
        return False


def _buying_router(request, hs):
    """(may buy, router) for this browser. With PORTAL_REQUIRE_HOTSPOT on, only a phone that came
    through one of our hotspots recently (router name matching an active router, plus its login link)
    may buy; signed-in staff always may, for testing."""
    router = router_by_identity(hs.get("router"))
    if not settings.PORTAL_REQUIRE_HOTSPOT or (request.user.is_authenticated and request.user.is_staff):
        return True, router
    return bool(router and hs.get("link_login") and _hotspot_is_recent(hs)), router


def _hotspot_expired(hs) -> bool:
    """Came through a hotspot once, but too long ago: they should reconnect, not find one."""
    return bool(hs.get("router") and hs.get("link_login")) and not _hotspot_is_recent(hs)


def _bonus_upto() -> str:
    """Longest package that gets the welcome bonus, in words: "1 day", "12 hours"."""
    hours = settings.NEW_CUSTOMER_BONUS_MAX_PACKAGE_HOURS
    if hours % 24 == 0:
        days = hours // 24
        return f"{days} day{'s' if days != 1 else ''}"
    return f"{hours} hour{'s' if hours != 1 else ''}"


def _price_router(hs):
    """The router whose prices apply: the one the hotspot sent this browser from, within
    HOTSPOT_PARAMS_MAX_AGE. Otherwise None, the packages' default prices."""
    return router_by_identity(hs.get("router")) if _hotspot_is_recent(hs) else None


def _at_hotspot(hs) -> bool:
    """The browser came from a router's hotspot recently (it sent the router's name)."""
    return bool(hs.get("router")) and _hotspot_is_recent(hs)


def _plans_with_prices(hs):
    """The packages to show. At a hotspot: only those assigned to that router (a row in its
    per-router list), at its price, speed and data cap; none for a router with nothing
    assigned or a name the system doesn't know. Elsewhere: every active package at its own price."""
    plans = Plan.objects.filter(is_active=True)
    router = _price_router(hs)
    if _at_hotspot(hs):
        if router is None:
            return []
        plans = plans.filter(router_prices__router=router)
    plans = list(plans)
    for p in plans:
        p.apply_router(router)  # price, speed and data cap at this router
    return plans


def _portal_context(request, hs, form=None, customer=None):
    if form is None:
        form = BuyForm(initial={"phone": display_format(customer.phone)} if customer else None)
    return {"form": form, "plans": _plans_with_prices(hs), "hs": hs,
            "welcome_bonus": settings.NEW_CUSTOMER_BONUS_MINUTES,
            "welcome_bonus_upto": _bonus_upto(),
            "can_buy": _buying_router(request, hs)[0], "hotspot_expired": _hotspot_expired(hs),
            "at_hotspot": _at_hotspot(hs),
            "relogin": ReloginForm(auto_id="relogin_%s"),
            "me": me_cookie.package_status(customer) if customer else None}


def _ad_offer(request, hs):
    from apps.ads.views import ad_offer_for  # apps.ads imports this module
    return ad_offer_for(request, hs)


# A remembered login is tried automatically at most once in this long per browser session,
# so a router that keeps refusing it (device limit, say) can't bounce the customer in a loop.
AUTO_LOGIN_KEY = "auto_login_at"
AUTO_LOGIN_GAP = 120


def _expired_login(request, customer) -> bool:
    """A remembered customer whose package has ended is forgotten (cookie and saved PIN)."""
    return customer is not None and customer.active_subscription() is None


def _render_index(request, hs, form=None, auto_relogin=False):
    customer = me_cookie.recognised(request)
    forget = _expired_login(request, customer)
    if forget:
        customer = None
    context = _portal_context(request, hs, form, customer)
    context.update(ad_offer=_ad_offer(request, hs) if context["me"] else None,
                   auto_relogin=auto_relogin and not customer and not forget,
                   forget_saved=forget or request.session.pop("forget_saved", False))
    response = render(request, "portal/index.html", context)
    if forget:
        me_cookie.forget(response)
    return response


def _may_auto_login(request) -> bool:
    last = request.session.get(AUTO_LOGIN_KEY, 0)
    if time.time() - last < AUTO_LOGIN_GAP:
        return False
    request.session[AUTO_LOGIN_KEY] = time.time()
    return True


def _login_refused_message(error: str) -> str:
    """What to tell a customer whose login the router refused.

    `error` is the router's own text, sent by mikrotik/hotspot/login.html. Anyone can put
    anything in a URL, so it only picks one of our messages and is never shown itself.
    """
    error = error.lower()
    if "more sessions" in error:  # "no more sessions are allowed for user ..."
        status_url = settings.HOTSPOT_LOGIN_URL.removesuffix("/login") + "/status"
        return (f"This package is already in use on another phone. Log out there first: on that phone, open "
                f"{status_url} and tap \"Log out this device\". Then log in again here. "
                f"You don't need to pay again.")
    if "invalid" in error or "password" in error:
        return ("The WiFi didn't accept that phone number and PIN. Check the PIN from your payment or SMS. "
                "Your package may also have ended.")
    if "not responding" in error or "timeout" in error:
        return "The WiFi login isn't answering right now. Please try again in a minute."
    return "The WiFi couldn't log you in. Please try again."


def index(request):
    """The bundles page. When the router sends a phone here that isn't logged in and the phone
    has a remembered login with an active package, it is logged in again straight away: by the
    "My package" cookie here, or by the phone and PIN saved in the browser (the page submits
    them once). A login the router refuses is not tried again for a while."""
    error = request.GET.get("login_error", "").strip()
    hs = _remember_router_params(request)
    if error:
        log.info("Login refused by router %r: %r", request.GET.get("router", "")[:80], error[:150])
        messages.error(request, _login_refused_message(error))
        request.session[AUTO_LOGIN_KEY] = time.time()  # don't try again straight away
        return _render_index(request, hs)
    from_router = bool(request.GET.get("link_login"))
    customer = me_cookie.recognised(request)
    sub = customer.active_subscription() if customer else None
    if from_router and sub and _may_auto_login(request):
        url = _router_login_url(hs, sub.radius_username, sub.radius_password)
        if url:
            log.info("Auto login: sending %s to router login %s", sub.radius_username, urlparse(url).netloc)
            return redirect(url)
    return _render_index(request, hs, auto_relogin=from_router and _may_auto_login(request))


def buy(request):
    if request.method != "POST":  # e.g. a refresh or a shared link: show the plans again
        return redirect("portal-index")
    hs = request.session.get(SESSION_KEY, {})
    allowed, router = _buying_router(request, hs)
    if not allowed:
        messages.error(request, "Reconnect to the Kredoh WiFi and try again." if _hotspot_expired(hs)
                       else "Connect to a Kredoh WiFi hotspot to buy a package.")
        return redirect("portal-index")
    form = BuyForm(request.POST)
    if not form.is_valid():
        return _render_index(request, hs, form)  # e.g. Buy now without a number: ask for it
    phone = form.cleaned_data["phone"]
    if form.cleaned_data["plan"].pk not in {p.pk for p in _plans_with_prices(hs)}:
        messages.error(request, "That package isn't sold at this WiFi. Pick one of the packages shown.")
        return redirect("portal-index")
    # One M-Pesa prompt per phone at a time: double taps, refreshes and a second device
    # must not send several STK pushes. A recent pending payment from this browser is
    # reused; one from anywhere else is refused (its wait page would show their PIN).
    recent = (Payment.objects.filter(phone=phone, status=Payment.Status.PENDING,
                                     created_at__gte=timezone.now() - STK_WINDOW)
              .order_by("-created_at").first())
    if recent and recent.pk in request.session.get("payments", []):
        return redirect("portal-wait", pk=recent.pk)
    # The short lock covers two taps that arrive together, before either payment row exists.
    if recent or not cache.add(f"stk-lock:{phone}", 1, 15):
        messages.error(request, "We've just sent an M-Pesa prompt to that number. Check your phone, "
                                "or try again in a minute.")
        return redirect("portal-index")
    try:
        payment = start_payment(phone=phone, plan=form.cleaned_data["plan"],
                                router=router, mac_address=hs.get("mac", "")[:17], price_router=_price_router(hs))
    except DarajaError as exc:
        cache.delete(f"stk-lock:{phone}")  # nothing was sent, so let them retry straight away
        log.warning("STK push failed: %s", exc)
        messages.error(request, "We couldn't send the M-Pesa prompt. Please try again.")
        return redirect("portal-index")
    request.session.setdefault("payments", []).append(payment.pk)
    request.session.modified = True
    return redirect("portal-wait", pk=payment.pk)


def _own_payment(request, pk) -> Payment:
    if pk not in request.session.get("payments", []):
        raise Http404
    return Payment.objects.select_related("plan").get(pk=pk)


def wait(request, pk):
    payment = _own_payment(request, pk)
    return render(request, "portal/wait.html", {"payment": payment, "phone": display_format(payment.phone)})


def status(request, pk):
    payment = _own_payment(request, pk)
    data = {"status": payment.status, "message": payment.result_desc}
    if payment.status == Payment.Status.SUCCESS and hasattr(payment, "subscription"):
        sub = payment.subscription
        hs = request.session.get(SESSION_KEY, {})
        data.update(username=sub.radius_username, phone=display_format(sub.radius_username), pin=sub.radius_password,
                    expires=sub.expires_at.isoformat(),
                    expires_text=f"{timezone.localtime(sub.expires_at):%a %d %b, %H:%M}", bonus=sub.bonus_minutes, sms=bool(settings.SMS.get("PROVIDER")),
                    login_url=_router_login_url(hs, sub.radius_username, sub.radius_password))
        response = JsonResponse(data)
        me_cookie.remember(request, response, sub.customer)  # recognise this browser from now on
        return response
    return JsonResponse(data)


@require_POST
def relogin(request):
    """Customer already paid (e.g. new device or reconnect): phone + PIN."""
    hs = _remember_router_params(request)
    # Router parameters can also come back as hidden fields from the form.
    for k in ("link_login", "dst", "mac", "ip", "router"):
        if request.POST.get(k) and not hs.get(k):
            hs[k] = request.POST[k]
    request.session[SESSION_KEY] = hs
    form = ReloginForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter your phone number and the 4-digit PIN from your payment.")
        return redirect("portal-index")
    sub, why = me_cookie.check_pin(form.cleaned_data["phone"], form.cleaned_data["pin"])
    if not sub:
        log.info("Relogin: %s for %s", why, form.cleaned_data["phone"])
        auto = request.POST.get("auto") == "1"
        if auto and why in ("none", "pin"):
            # The details saved in this browser no longer work (package ended): forget them.
            request.session["forget_saved"] = True
            messages.error(request, "Your package has ended. Choose a new package below." if why == "none"
                           else PIN_ERRORS[why])
        else:
            messages.error(request, PIN_ERRORS[why])
        return redirect("portal-index")
    return _send_to_router(request, hs, sub)


PIN_ERRORS = {
    "none": "There's no active package for that phone number. It may have expired.",
    "pin": "That PIN doesn't match. Use the PIN shown after payment (or in your SMS).",
    "locked": "Too many wrong PINs. Please wait 15 minutes and try again.",
}


def _send_to_router(request, hs, sub):
    url = _router_login_url(hs, sub.radius_username, sub.radius_password)
    if not url:
        messages.error(request, "We couldn't reach the WiFi login. Connect to the WiFi and try again.")
        response = redirect("portal-index")
    else:
        log.info("Login: sending %s to router login %s", sub.radius_username, urlparse(url).netloc)
        response = redirect(url)
    me_cookie.remember(request, response, sub.customer)
    return response


@require_POST
def connect(request):
    """A recognised customer connects this device without typing the PIN."""
    hs = _remember_router_params(request)
    customer = me_cookie.recognised(request)
    sub = customer.active_subscription() if customer else None
    if not sub:
        messages.error(request, "There's no active package to connect with. Choose a package below.")
        return redirect("portal-index")
    return _send_to_router(request, hs, sub)


def me(request):
    """Package status. Recognised browsers see it straight away; others enter phone + PIN."""
    if request.method == "POST":
        form = ReloginForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Enter your phone number and the 4-digit PIN from your payment.")
            return render(request, "portal/me.html", {"relogin": form})
        sub, why = me_cookie.check_pin(form.cleaned_data["phone"], form.cleaned_data["pin"])
        if not sub:
            messages.error(request, PIN_ERRORS[why])
            return render(request, "portal/me.html", {"relogin": form})
        response = redirect("portal-me")
        me_cookie.remember(request, response, sub.customer)
        return response
    customer = me_cookie.recognised(request)
    if _expired_login(request, customer):  # package ended: log out and forget the saved PIN
        response = render(request, "portal/me.html", {"relogin": ReloginForm(), "forget_saved": True})
        me_cookie.forget(response)
        return response
    if not customer:
        return render(request, "portal/me.html", {"relogin": ReloginForm()})
    hs = request.session.get(SESSION_KEY, {})
    return render(request, "portal/me.html", {"me": me_cookie.package_status(customer), "hs": hs,
                                             "ad_offer": _ad_offer(request, hs)})


@require_POST
def forget_me(request):
    response = redirect("portal-me")
    me_cookie.forget(response)
    return response
