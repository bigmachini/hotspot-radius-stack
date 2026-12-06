"""Sponsored free WiFi: a customer watches a short ad, answers a poll, and gets free minutes.

Privacy rules this app keeps:
  - Devices are known only by `device_hash`, an HMAC of the MAC address (see services.device_hash).
    The raw MAC is never stored in these tables.
  - Poll answers are only ever counted in PollTally (campaign, option, site, day). Nothing links
    an answer to an AdView or a device.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Value
from django.db.models.functions import Coalesce
from django.utils import timezone


class Sponsor(models.Model):
    class Kind(models.TextChoices):
        POLITICAL = "political"
        BRAND = "brand"
        NGO = "ngo", "NGO"
        COUNTY = "county", "County government"

    name = models.CharField(max_length=120)
    contact = models.CharField(max_length=200, blank=True, help_text="Contact person, phone or email")
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.BRAND)
    is_active = models.BooleanField("active", default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


BILLABLE = Q(views__status="completed", views__flagged=False)


class CampaignQuerySet(models.QuerySet):
    def with_stats(self):
        """Adds billable_views, spent and remaining (KES). Flagged views are never billed."""
        money = DecimalField(max_digits=12, decimal_places=2)
        return self.annotate(
            billable_views=Count("views", filter=BILLABLE),
        ).annotate(
            spent=ExpressionWrapper(F("billable_views") * F("price_per_view_kes"), output_field=money),
        ).annotate(
            remaining=ExpressionWrapper(F("budget_kes") - Coalesce(F("spent"), Value(Decimal("0")),
                                                                   output_field=money),
                                        output_field=money),
        )


class Campaign(models.Model):
    sponsor = models.ForeignKey(Sponsor, on_delete=models.PROTECT, related_name="campaigns")
    title = models.CharField(max_length=120)
    video = models.FileField(upload_to="ads/", blank=True,
                             help_text="MP4 (H.264) about 30 s, kept small (under ~5 MB) for slow links.")
    video_url = models.URLField(blank=True, help_text="Instead of an upload. The host must be in the "
                                                      "router's walled garden.")
    sponsored_label = models.CharField(
        "'Sponsored by' label", max_length=120, blank=True,
        help_text="Shown above the ad. Empty: \"Sponsored by <sponsor name>\".")
    poll_question = models.CharField(max_length=200)
    budget_kes = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(0)])
    price_per_view_kes = models.DecimalField(max_digits=8, decimal_places=2,
                                             validators=[MinValueValidator(Decimal("0.01"))])
    free_minutes = models.PositiveIntegerField(default=20, validators=[MinValueValidator(1)])
    starts_at = models.DateTimeField(default=timezone.now)
    ends_at = models.DateTimeField(null=True, blank=True, help_text="Empty: runs until the budget is used.")
    is_active = models.BooleanField("active", default=True)
    routers = models.ManyToManyField("routers.Router", blank=True, related_name="campaigns",
                                     verbose_name="sites",
                                     help_text="Sites that show this campaign. None selected: every site.")
    exclusive = models.BooleanField(
        default=False, help_text="While it has budget, no other campaign is shown at its sites.")
    created_at = models.DateTimeField(auto_now_add=True)

    objects = CampaignQuerySet.as_manager()

    class Meta:
        ordering = ["-starts_at"]

    def __str__(self):
        return f"{self.title} ({self.sponsor})"

    def clean(self):
        if not self.video and not self.video_url:
            raise ValidationError("Upload a video or give a video URL.")
        if self.ends_at and self.ends_at <= self.starts_at:
            raise ValidationError({"ends_at": "Must be after the start."})

    @property
    def label(self) -> str:
        return self.sponsored_label or f"Sponsored by {self.sponsor.name}"

    @property
    def video_src(self) -> str:
        return self.video.url if self.video else self.video_url

    # Stats for the admin. Billable = completed and not flagged.
    def billable_views_count(self) -> int:
        return self.views.filter(status=AdView.Status.COMPLETED, flagged=False).count()

    @property
    def spent_kes(self) -> Decimal:
        return self.billable_views_count() * self.price_per_view_kes

    @property
    def remaining_kes(self) -> Decimal:
        return self.budget_kes - self.spent_kes


class PollOption(models.Model):
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="options")
    text = models.CharField(max_length=120)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "pk"]

    def __str__(self):
        return self.text


class AdView(models.Model):
    """One showing of an ad to one device. Holds no MAC, IP, phone or poll answer."""

    class Status(models.TextChoices):
        STARTED = "started"
        COMPLETED = "completed"
        REJECTED = "rejected"

    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="views")
    device_hash = models.CharField(max_length=64, db_index=True)
    router = models.ForeignKey("routers.Router", on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="ad_views", verbose_name="site")
    started_at = models.DateTimeField(default=timezone.now, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.STARTED)
    flagged = models.BooleanField(default=False, help_text="Abnormal spike at the site: not billed.")
    reject_reason = models.CharField(max_length=40, blank=True)

    class Meta:
        ordering = ["-started_at"]
        indexes = [models.Index(fields=["device_hash", "status", "completed_at"]),
                   models.Index(fields=["router", "status", "completed_at"])]

    def __str__(self):
        return f"{self.campaign.title} · {self.status} · {self.started_at:%d %b %H:%M}"


class PollTally(models.Model):
    """Aggregated poll answers. Incremented with F(); never linked to a device or an AdView."""
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="tallies")
    option = models.ForeignKey(PollOption, on_delete=models.CASCADE, related_name="tallies")
    router = models.ForeignKey("routers.Router", on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="+", verbose_name="site")
    date = models.DateField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name_plural = "poll tallies"
        constraints = [models.UniqueConstraint(fields=["campaign", "option", "router", "date"],
                                               nulls_distinct=False, name="ads_polltally_unique_cell")]

    def __str__(self):
        return f"{self.option} · {self.date} · {self.count}"


class FreeAccess(models.Model):
    """A RADIUS login handed out for a completed ad, until it is removed after expiry.

    Deliberately not linked to AdView, so the ad history can't be joined to RADIUS accounting.
    """
    username = models.CharField(max_length=32, unique=True)
    router = models.ForeignKey("routers.Router", on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        verbose_name_plural = "free access logins"

    def __str__(self):
        return self.username
