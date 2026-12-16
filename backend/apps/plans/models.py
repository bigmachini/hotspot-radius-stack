from datetime import timedelta

from django.core.validators import MinValueValidator, RegexValidator
from django.db import models

rate_limit_validator = RegexValidator(
    r"^\d+[kKmM]?/\d+[kKmM]?( .*)?$",
    "MikroTik rate limit as upload/download, e.g. 2M/5M",
)


def speed_label(rate_limit: str) -> str:
    """Download speed from a rate limit, e.g. 2M/5M -> 5 Mbps. Empty when there is no limit."""
    if not rate_limit:
        return ""
    down = rate_limit.split()[0].split("/")[-1]
    num, unit = (down[:-1], down[-1].upper()) if down[-1] in "kKmM" else (down, "")
    return {"M": f"{num} Mbps", "K": f"{num} kbps"}.get(unit, f"{int(num) // 1_000_000 or num} Mbps")


def data_label(mb) -> str:
    if not mb:
        return "Unlimited"
    return f"{mb // 1024} GB" if mb % 1024 == 0 else (f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb} MB")


RATE_HELP = "upload/download as MikroTik sees it, e.g. 2M/5M"
DATA_HELP = "Total data cap for the purchase. Empty for unlimited."


class Plan(models.Model):
    """A package a customer can buy, e.g. 1 hour for KES 10.

    Saving a plan writes its RADIUS group (radgroupreply) via a signal.
    """
    name = models.CharField(max_length=60)
    slug = models.SlugField(max_length=40, unique=True, help_text="RADIUS group is plan_<slug>")
    price_kes = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    duration_minutes = models.PositiveIntegerField(help_text="How long access lasts after payment")
    data_limit_mb = models.PositiveIntegerField(
        null=True, blank=True, help_text=DATA_HELP)
    rate_limit = models.CharField(
        max_length=60, blank=True, validators=[rate_limit_validator],
        help_text=RATE_HELP)
    devices = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1)],
        help_text="Devices that can be online with one login at the same time, on each router. "
                  "Applies from the customer's next login.")
    is_popular = models.BooleanField(default=False, help_text="Tag as 'Most popular' on the login page")
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "price_kes"]

    def __str__(self):
        # Name only: the price depends on the router (PlanRouterPrice), and admin lists such as
        # Payments put this beside the amount actually charged.
        return self.name

    def router_row(self, router):
        """This package's row for a router (its own price, speed or data cap there), or None."""
        if router is None:
            return None
        rows = getattr(self, "_router_prices", None)
        if rows is None:  # not prefetched: one query
            return self.router_prices.filter(router=router).first()
        return next((r for r in rows if r.router_id == router.pk), None)

    def price_for(self, router) -> int:
        """What this package costs at a router: its own price there, else the default price."""
        row = self.router_row(router)
        return row.price_kes if row and row.price_kes else self.price_kes

    def limits_for(self, router) -> tuple[str, int | None]:
        """(rate limit, data cap MB) at a router that sets its own, else ("", None): the package's."""
        row = self.router_row(router)
        return (row.rate_limit, row.data_limit_mb) if row else ("", None)

    def apply_router(self, router) -> "Plan":
        """For display only (never saved): price, speed and data cap as they are at this router."""
        row = self.router_row(router)
        self.price = row.price_kes if row and row.price_kes else self.price_kes
        if row and row.rate_limit:
            self.rate_limit = row.rate_limit
        if row and row.data_limit_mb:
            self.data_limit_mb = row.data_limit_mb
        return self

    @property
    def radius_group(self) -> str:
        return f"plan_{self.slug}"

    @property
    def speed_label(self) -> str:
        return speed_label(self.rate_limit)

    @property
    def data_label(self) -> str:
        return data_label(self.data_limit_mb)

    @property
    def duration(self) -> timedelta:
        return timedelta(minutes=self.duration_minutes)


class PlanRouterPrice(models.Model):
    """A package's price, speed and data cap at one router. Anything left empty, and any router
    without a row, uses the package's own value."""
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name="router_prices")
    router = models.ForeignKey("routers.Router", on_delete=models.CASCADE, related_name="plan_prices")
    price_kes = models.PositiveIntegerField(validators=[MinValueValidator(1)], null=True, blank=True,
                                            verbose_name="Price (KES)", help_text="Empty: the package's price")
    rate_limit = models.CharField(max_length=60, blank=True, validators=[rate_limit_validator],
                                  help_text=f"{RATE_HELP}. Empty: the package's speed")
    data_limit_mb = models.PositiveIntegerField(null=True, blank=True, verbose_name="Data limit (MB)",
                                                help_text="Total data cap for the purchase. Empty: the package's cap")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["plan", "router"], name="one_price_per_plan_router")]
        ordering = ["router__name"]
        verbose_name = "price at a router"
        verbose_name_plural = "prices per router"

    def __str__(self):
        return f"{self.plan.name} at {self.router}: {self.summary()}"

    def summary(self) -> str:
        parts = [f"KES {self.price_kes}" if self.price_kes else "",
                 self.rate_limit, data_label(self.data_limit_mb) if self.data_limit_mb else ""]
        return ", ".join(p for p in parts if p) or "package defaults"
