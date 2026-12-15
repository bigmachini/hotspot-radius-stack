from datetime import timedelta

from django.core.validators import MinValueValidator, RegexValidator
from django.db import models

rate_limit_validator = RegexValidator(
    r"^\d+[kKmM]?/\d+[kKmM]?( .*)?$",
    "MikroTik rate limit as upload/download, e.g. 2M/5M",
)


class Plan(models.Model):
    """A package a customer can buy, e.g. 1 hour for KES 10.

    Saving a plan writes its RADIUS group (radgroupreply) via a signal.
    """
    name = models.CharField(max_length=60)
    slug = models.SlugField(max_length=40, unique=True, help_text="RADIUS group is plan_<slug>")
    price_kes = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    duration_minutes = models.PositiveIntegerField(help_text="How long access lasts after payment")
    data_limit_mb = models.PositiveIntegerField(
        null=True, blank=True, help_text="Total data cap for the purchase. Empty for unlimited.")
    rate_limit = models.CharField(
        max_length=60, blank=True, validators=[rate_limit_validator],
        help_text="upload/download as MikroTik sees it, e.g. 2M/5M")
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
        return f"{self.name} (KES {self.price_kes})"

    def price_for(self, router) -> int:
        """What this package costs at a router: its own price there, else the default price."""
        if router is None:
            return self.price_kes
        prices = getattr(self, "_router_prices", None)
        if prices is None:  # not prefetched: one query
            row = self.router_prices.filter(router=router).values_list("price_kes", flat=True).first()
            return row if row is not None else self.price_kes
        return next((rp.price_kes for rp in prices if rp.router_id == router.pk), self.price_kes)

    @property
    def radius_group(self) -> str:
        return f"plan_{self.slug}"

    @property
    def speed_label(self) -> str:
        """Download speed from the rate limit, e.g. 2M/5M -> 5 Mbps. Empty when there is no limit."""
        if not self.rate_limit:
            return ""
        down = self.rate_limit.split()[0].split("/")[-1]
        num, unit = (down[:-1], down[-1].upper()) if down[-1] in "kKmM" else (down, "")
        return {"M": f"{num} Mbps", "K": f"{num} kbps"}.get(unit, f"{int(num) // 1_000_000 or num} Mbps")

    @property
    def data_label(self) -> str:
        if not self.data_limit_mb:
            return "Unlimited"
        mb = self.data_limit_mb
        return f"{mb // 1024} GB" if mb % 1024 == 0 else (f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb} MB")

    @property
    def duration(self) -> timedelta:
        return timedelta(minutes=self.duration_minutes)


class PlanRouterPrice(models.Model):
    """A package's price at one router. Routers without a row charge the package's default price."""
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name="router_prices")
    router = models.ForeignKey("routers.Router", on_delete=models.CASCADE, related_name="plan_prices")
    price_kes = models.PositiveIntegerField(validators=[MinValueValidator(1)], verbose_name="Price (KES)")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["plan", "router"], name="one_price_per_plan_router")]
        ordering = ["router__name"]
        verbose_name = "price at a router"
        verbose_name_plural = "prices per router"

    def __str__(self):
        return f"{self.plan.name} at {self.router}: KES {self.price_kes}"
