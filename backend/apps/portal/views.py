"""Captive portal.

The router's hotspot login.html redirects here with its login URL and the
client's MAC/IP (see mikrotik/hotspot/login.html). After payment we send the
browser back to the router's /login with the username and PIN, and the router
authenticates them against FreeRADIUS.
"""
import logging
from urllib.parse import urlencode, urlparse

from django.conf import settings
from django.contrib import messages
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from apps.payments.daraja import DarajaError
from apps.payments.models import Payment
from apps.payments.services import start_payment
from apps.plans.models import Plan
from apps.routers.models import Router

from . import customer as me_cookie
from .forms import BuyForm, ReloginForm

log = logging.getLogger(__name__)
SESSION_KEY = "hotspot"


def _remember_router_params(request):
    """Keep the router's parameters in the session across portal pages."""
    keys = ("link_login", "dst", "mac", "ip", "router")
    if any(k in request.GET for k in keys):
        request.session[SESSION_KEY] = {k: request.GET.get(k, "") for k in keys}
    return request.session.get(SESSION_KEY, {})


def _router_login_url(hs: dict, username: str, password: str) -> str | None:
    # The router's own login link if we have it, else the configured hotspot login page.
    link = hs.get("link_login", "") or settings.HOTSPOT_LOGIN_URL
    parsed = urlparse(link)
    # Only redirect to a plain router login URL, never to an arbitrary site
    if parsed.scheme not in ("http", "https") or not parsed.path.endswith("/login"):
        return None
    return f"{link}?{urlencode({'username': username, 'password': password, 'dst': hs.get('dst', '')})}"


def _portal_context(request, hs, form=None):
    customer = me_cookie.recognised(request)
    if form is None:
        form = BuyForm(initial={"phone": f"0{customer.phone[3:]}"} if customer else None)
    return {"form": form, "plans": Plan.objects.filter(is_active=True), "hs": hs, "relogin": ReloginForm(),
            "me": me_cookie.package_status(customer) if customer else None}


def index(request):
    hs = _remember_router_params(request)
    return render(request, "portal/index.html", _portal_context(request, hs))


def buy(request):
    if request.method != "POST":  # e.g. a refresh or a shared link: show the plans again
        return redirect("portal-index")
    hs = request.session.get(SESSION_KEY, {})
    form = BuyForm(request.POST)
    if not form.is_valid():
        return render(request, "portal/index.html", _portal_context(request, hs, form))
    router = Router.objects.filter(name=hs.get("router"), is_active=True).first() if hs.get("router") else None
    try:
        payment = start_payment(phone=form.cleaned_data["phone"], plan=form.cleaned_data["plan"],
                                router=router, mac_address=hs.get("mac", "")[:17])
    except DarajaError as exc:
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
    return render(request, "portal/wait.html", {"payment": payment})


def status(request, pk):
    payment = _own_payment(request, pk)
    data = {"status": payment.status, "message": payment.result_desc}
    if payment.status == Payment.Status.SUCCESS and hasattr(payment, "subscription"):
        sub = payment.subscription
        hs = request.session.get(SESSION_KEY, {})
        data.update(username=sub.radius_username, pin=sub.radius_password,
                    expires=sub.expires_at.isoformat(), sms=bool(settings.SMS.get("PROVIDER")),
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
        messages.error(request, "Enter your phone number and the 6-digit PIN from your payment.")
        return redirect("portal-index")
    sub, why = me_cookie.check_pin(form.cleaned_data["phone"], form.cleaned_data["pin"])
    if not sub:
        log.info("Relogin: %s for %s", why, form.cleaned_data["phone"])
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
            messages.error(request, "Enter your phone number and the 6-digit PIN from your payment.")
            return render(request, "portal/me.html", {"relogin": form})
        sub, why = me_cookie.check_pin(form.cleaned_data["phone"], form.cleaned_data["pin"])
        if not sub:
            messages.error(request, PIN_ERRORS[why])
            return render(request, "portal/me.html", {"relogin": form})
        response = redirect("portal-me")
        me_cookie.remember(request, response, sub.customer)
        return response
    customer = me_cookie.recognised(request)
    if not customer:
        return render(request, "portal/me.html", {"relogin": ReloginForm()})
    return render(request, "portal/me.html", {"me": me_cookie.package_status(customer),
                                             "hs": request.session.get(SESSION_KEY, {})})


@require_POST
def forget_me(request):
    response = redirect("portal-me")
    me_cookie.forget(response)
    return response
