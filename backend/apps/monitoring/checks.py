"""The 5-minute router checks and the alert rules. Each problem has at most one open Alert:
it is sent when it opens, closes when the problem clears, and its recovery is sent if it was."""
from datetime import timedelta

from django.conf import settings
from django.db.models import Q

from apps.radius.models import RadAcct
from apps.routers.models import Router

from . import notify, outages
from .models import Alert, RouterCheck
from .router_api import read_router

K, S = Alert.Kind, Alert.Severity


def _duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    days, rest = divmod(minutes, 1440)
    hours, minutes = divmod(rest, 60)
    parts = [f"{days} d"] * bool(days) + [f"{hours} h"] * bool(hours) + [f"{minutes} min"] * (not days)
    return " ".join(parts) or "0 min"


class Rules:
    def __init__(self, router: Router, check: RouterCheck):
        self.router, self.check, self.now = router, check, check.checked_at
        self.cfg = settings.MONITOR
        self.history = list(router.checks.exclude(pk=check.pk).filter(
            checked_at__gte=self.now - timedelta(days=2)).order_by("-checked_at")[:600])
        self.previous_ok = next((c for c in self.history if c.reachable), None)

    # --- opening and closing ---
    def open(self, kind, message, severity=S.WARNING, subject=""):
        if Alert.objects.filter(router=self.router, kind=kind, subject=subject, resolved_at=None).exists():
            return
        alert = Alert.objects.create(router=self.router, kind=kind, subject=subject, severity=severity,
                                     message=message)
        title = f"{self.router.name}: {alert.get_kind_display()}{f' ({subject})' if subject else ''}"
        alert.notified = notify.deliver(title, message, severity)
        alert.save(update_fields=["notified"])

    def event(self, kind, message, severity=S.INFO):
        """Something that happened once, such as a restart: recorded already closed."""
        alert = Alert.objects.create(router=self.router, kind=kind, severity=severity, message=message,
                                     resolved_at=self.now)
        alert.notified = notify.deliver(f"{self.router.name}: {alert.get_kind_display()}", message, severity)
        alert.save(update_fields=["notified"])

    def close(self, kind, message, subject=""):
        alert = Alert.objects.filter(router=self.router, kind=kind, subject=subject, resolved_at=None).first()
        if not alert:
            return
        alert.resolved_at = self.now
        alert.save(update_fields=["resolved_at"])
        if alert.notified:
            notify.deliver(f"{self.router.name}: {message}",
                           f"{message}. It started {_duration(self.now - alert.opened_at)} before.\n\n{alert.message}",
                           alert.severity)

    # --- the rules ---
    def run(self):
        if not self.check.reachable:
            if not self.history or self.history[0].reachable:
                outages.snapshot_sessions(self.router, self.check)
            self.offline()
            return
        if self.history and not self.history[0].reachable:
            outages.record_recovery(self.router, self.check, self.history)
        self.close(K.OFFLINE, "back online")
        for rule in (self.restarted, self.ports, self.cpu, self.loss, self.radius, self.accounting):
            rule()

    def offline(self):
        start = self.now
        for c in self.history:  # newest first: walk back to the first check of this outage
            if c.reachable:
                break
            start = c.checked_at
        if self.now - start >= timedelta(minutes=self.cfg["OFFLINE_MINUTES"]):
            self.open(K.OFFLINE, f"{self.router.name} ({self.router.tunnel_ip}) hasn't answered over the VPN "
                                 f"for {_duration(self.now - start)}. Customers there may have no internet "
                                 f"or can't log in. Check its power and internet line.", S.CRITICAL)

    def restarted(self):
        before, now_up = self.previous_ok and self.previous_ok.uptime_seconds, self.check.uptime_seconds
        if before and now_up is not None and now_up < before:
            self.event(K.RESTARTED, f"{self.router.name} restarted about {_duration(timedelta(seconds=now_up))} "
                                    f"ago (power cut, crash or a manual reboot). Phones online there were "
                                    f"disconnected.")

    def ports(self):
        previous = self.history[0] if self.history else None
        for port in self.router.watched_ports:
            up = self.check.ports.get(port)
            if up is None:
                continue
            if up:
                self.close(K.PORT_DOWN, f"{port} has a link again", subject=port)
            elif previous and previous.ports.get(port) is False:  # down two checks running: not a flap
                self.open(K.PORT_DOWN, f"{port} on {self.router.name} has had no link for over 5 minutes. "
                                       f"If the outdoor access point is on it, its customers have no WiFi. "
                                       f"Check its cable and power.", subject=port)

    def cpu(self):
        limit = self.cfg["CPU_ALERT"]
        recent = [self.check] + [c for c in self.history if c.reachable][:2]
        if self.check.cpu_load is not None and self.check.cpu_load < limit:
            self.close(K.CPU_HIGH, "processor load back to normal")
        elif len(recent) == 3 and all((c.cpu_load or 0) > limit for c in recent):
            self.open(K.CPU_HIGH, f"{self.router.name}'s processor has been above {limit}% for 15 minutes "
                                  f"(now {self.check.cpu_load}%). Customers will see slow browsing. Too many "
                                  f"users for this model, or something on the network is flooding it.")

    def loss(self):
        limit, loss = self.cfg["LOSS_ALERT"], self.check.internet_loss
        before = self.previous_ok.internet_loss if self.previous_ok else None
        if loss is not None and loss < limit:
            self.close(K.INTERNET_LOSS, "internet line is stable again")
        elif loss is not None and before is not None and before >= limit:
            self.open(K.INTERNET_LOSS, f"{self.router.name}'s internet line is losing {loss}% of packets "
                                       f"(and {before}% 5 minutes earlier). Pages will be slow and logins can "
                                       f"time out. Usually the provider's line or modem.")

    def radius(self):
        prev = self.previous_ok
        if not prev:
            return
        for kind, field, limit, text in (
                (K.RADIUS_TIMEOUTS, "radius_timeouts", self.cfg["TIMEOUTS_ALERT"],
                 "login requests got no answer from the login server in the last 5 minutes. Customers may "
                 "be unable to log in. Check the VPN and the server."),
                (K.LOGIN_FAILURES, "radius_rejects", self.cfg["REJECTS_ALERT"],
                 "logins were refused in the last 5 minutes. Wrong PINs, expired packages or phones "
                 "already in use, or someone guessing PINs.")):
            now_n, before = getattr(self.check, field), getattr(prev, field)
            if now_n is None or before is None or now_n < before:  # unknown, or the router restarted
                continue
            if now_n - before >= limit:
                self.open(kind, f"{now_n - before} {text}")
            else:
                self.close(kind, "logins back to normal")

    def accounting(self):
        if not self.check.active_users:
            self.close(K.RADIUS_STALE, "usage reports arriving again")
            return
        since = self.now - timedelta(minutes=15)
        fresh = RadAcct.objects.filter(Q(acctupdatetime__gte=since) | Q(acctstarttime__gte=since),
                                       nasipaddress=self.router.tunnel_ip).exists()
        if fresh:
            self.close(K.RADIUS_STALE, "usage reports arriving again")
        else:
            self.open(K.RADIUS_STALE, f"{self.check.active_users} phones are online at {self.router.name}, but "
                                      f"the server has had no usage report from it for 15 minutes. Data limits "
                                      f"and Online now won't update. Check the router's RADIUS settings and VPN.")


def check_router(router: Router) -> RouterCheck:
    reading = read_router(router)
    check = RouterCheck.objects.create(router=router, reachable=reading.reachable, error=reading.error,
                                       **reading.values)
    Rules(router, check).run()
    return check


def check_all() -> int:
    n = 0
    for router in Router.objects.filter(is_active=True):
        check_router(router)
        n += 1
    outages.settle_outages()
    return n
