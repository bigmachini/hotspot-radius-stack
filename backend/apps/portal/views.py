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

from apps.customers.models import Customer
from apps.payments.daraja import DarajaError
from apps.payments.models import Payment
from apps.payments.services import start_payment
from apps.plans.models import Plan
from apps.routers.models import Router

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
    link = hs.get("link_login", "")
    parsed = urlparse(link)
    # Only redirect to a plain router login URL, never to an arbitrary site
    if parsed.scheme not in ("http", "https") or not parsed.path.endswith("/login"):
        return None
    return f"{link}?{urlencode({'username': username, 'password': password, 'dst': hs.get('dst', '')})}"


def index(request):
    hs = _remember_router_params(request)
    form = BuyForm()
    return render(request, "portal/index.html", {"form": form, "plans": Plan.objects.filter(is_active=True),
                                                 "hs": hs, "relogin": ReloginForm()})


def buy(request):
    if request.method != "POST":  # e.g. a refresh or a shared link: show the plans again
        return redirect("portal-index")
    hs = request.session.get(SESSION_KEY, {})
    form = BuyForm(request.POST)
    if not form.is_valid():
        return render(request, "portal/index.html", {"form": form, "hs": hs, "relogin": ReloginForm(),
                                                     "plans": Plan.objects.filter(is_active=True)})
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
    return JsonResponse(data)


@require_POST
def relogin(request):
    """Customer already paid (e.g. new device or reconnect): phone + PIN."""
    hs = request.session.get(SESSION_KEY, {})
    form = ReloginForm(request.POST)
    if form.is_valid():
        customer = Customer.objects.filter(phone=form.cleaned_data["phone"]).first()
        sub = customer.active_subscription() if customer else None
        if sub and sub.radius_password == form.cleaned_data["pin"]:
            url = _router_login_url(hs, sub.radius_username, sub.radius_password)
            if url:
                return redirect(url)
            messages.info(request, "Connect to the WiFi and open any page to log in.")
            return redirect("portal-index")
    messages.error(request, "No active package for that phone and PIN.")
    return redirect("portal-index")
