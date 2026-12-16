import secrets

from django.db import models
from django.utils import timezone


class Customer(models.Model):
    """Identified by M-Pesa phone number. The phone is also the RADIUS username."""
    phone = models.CharField(max_length=12, unique=True, help_text="2547XXXXXXXX")
    name = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    def __str__(self):
        return self.phone

    @property
    def radius_username(self) -> str:
        return self.phone

    def active_subscription(self, subscriptions=None):
        return (self.subscriptions if subscriptions is None else subscriptions).filter(
            status=Subscription.Status.ACTIVE, expires_at__gt=timezone.now()
        ).order_by("-expires_at").first()


PIN_LENGTH = 4


def new_pin() -> str:
    """Random 4-digit PIN, e.g. "0427". Older 6-digit PINs stay valid until they expire."""
    return f"{secrets.randbelow(10**PIN_LENGTH):0{PIN_LENGTH}d}"


class Subscription(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active"
        EXPIRED = "expired"
        DATA_EXHAUSTED = "data_exhausted", "Data used up"
        SUPERSEDED = "superseded", "Replaced by a newer purchase"
        CANCELLED = "cancelled"

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="subscriptions")
    plan = models.ForeignKey("plans.Plan", on_delete=models.PROTECT, related_name="subscriptions")
    router = models.ForeignKey("routers.Router", on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="subscriptions", help_text="Site where it was bought")
    payment = models.OneToOneField("payments.Payment", on_delete=models.SET_NULL, null=True,
                                   blank=True, related_name="subscription")
    mac_address = models.CharField(max_length=17, blank=True)
    radius_password = models.CharField(max_length=32, default=new_pin)
    bonus_minutes = models.PositiveSmallIntegerField(
        default=0, verbose_name="Welcome bonus (min)",
        help_text="Extra minutes given because this was the customer's first purchase")
    # Set when the router it was bought at has its own speed or data cap for the package
    # (plans.PlanRouterPrice), kept as they were at purchase. Empty: the package's own.
    rate_limit = models.CharField(max_length=60, blank=True)
    data_limit_mb = models.PositiveIntegerField(null=True, blank=True, verbose_name="data limit (MB)")
    starts_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE,
                              db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "expires_at"])]

    def __str__(self):
        return f"{self.customer} · {self.plan.name} · {self.status}"

    @property
    def radius_username(self) -> str:
        return self.customer.radius_username

    @property
    def has_own_limits(self) -> bool:
        return bool(self.rate_limit or self.data_limit_mb)

    @property
    def applied_rate_limit(self) -> str:
        return self.rate_limit or self.plan.rate_limit

    @property
    def applied_data_limit_mb(self) -> int | None:
        return self.data_limit_mb or self.plan.data_limit_mb

    @property
    def is_live(self) -> bool:
        return self.status == self.Status.ACTIVE and self.expires_at > timezone.now()
