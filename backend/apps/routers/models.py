from django.conf import settings
from django.db import models


class Router(models.Model):
    """A MikroTik hotspot site. It reaches the cloud over WireGuard.

    The RADIUS shared secret is the same for all routers (RADIUS_SECRET in .env),
    matching freeradius/raddb/clients.conf.
    """
    name = models.CharField(max_length=80, unique=True)
    location = models.CharField(max_length=160, blank=True)
    wg_peer_name = models.SlugField(
        max_length=40, unique=True,
        help_text="Label for this router's peer on your WireGuard server, e.g. router1.")
    tunnel_ip = models.GenericIPAddressField(
        protocol="IPv4", unique=True,
        help_text="Router's WireGuard IP, e.g. 10.13.13.2. RADIUS requests arrive from this IP.")
    model = models.CharField(max_length=60, blank=True, default="RB951Ui-2HnD")
    routeros_version = models.CharField(max_length=20, blank=True)
    is_active = models.BooleanField(default=True)
    watch_ports = models.CharField(
        max_length=100, blank=True, default="ether2",
        help_text="Ports to alert on when they lose their link, comma-separated, e.g. ether2 for the outdoor "
                  "access point. Empty: none.")
    notes = models.TextField(blank=True)
    managers = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="managed_routers",
        help_text="Staff who see this router's payments, customers and sessions in the admin (view only). "
                  "Give them staff status and the \"Site manager\" group.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.tunnel_ip})"

    @property
    def watched_ports(self) -> list[str]:
        return [p.strip() for p in self.watch_ports.split(",") if p.strip()]
