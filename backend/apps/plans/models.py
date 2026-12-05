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
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "price_kes"]

    def __str__(self):
        return f"{self.name} (KES {self.price_kes})"

    @property
    def radius_group(self) -> str:
        return f"plan_{self.slug}"

    @property
    def duration(self) -> timedelta:
        return timedelta(minutes=self.duration_minutes)
