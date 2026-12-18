"""Sponsored minutes: a paying customer with an active package watches a short video ad
(30 s at most) and the campaign's minutes are added to that package.

Privacy rules this app keeps:
  - Each view is linked to the customer and the package it added time to, for our own records.
    Sponsors only ever see totals (views, devices, spend), never who watched.
  - Devices are known only by `device_hash`, an HMAC of the MAC address (see services.device_hash).
    The raw MAC is never stored in these tables.
  - Polls are no longer asked. PollOption and PollTally keep earlier answers (counted per campaign,
    option, site and day, never linked to an AdView or a device) and get no new ones.
"""
import math
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MinValueValidator
from django.db import models
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from .video import VideoError, mp4_duration


def duration_text(seconds: float) -> str:
    """41.2 -> "41 s", 372 -> "6 min 12 s"."""
    s = int(round(seconds))
    return f"{s // 60} min {s % 60} s" if s >= 60 else f"{s} s"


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
                             validators=[FileExtensionValidator(["mp4", "m4v", "mov"])],
                             help_text="MP4 (H.264), at most AD_MAX_VIDEO_SECONDS long (30 s by default), "
                                       "ideally under 5 MB for slow links.")
    video_seconds = models.FloatField("video length (s)", null=True, blank=True, editable=False)
    video_bytes = models.PositiveBigIntegerField("video size (bytes)", null=True, blank=True, editable=False)
    # No longer offered: a linked video's length can't be checked. Kept for older campaigns.
    video_url = models.URLField(blank=True, editable=False)
    sponsored_label = models.CharField(
        "'Sponsored by' label", max_length=120, blank=True,
        help_text="Shown above the ad. Empty: \"Sponsored by <sponsor name>\".")
    poll_question = models.CharField(max_length=200, blank=True, editable=False)  # polls are no longer asked
    budget_kes = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(0)])
    price_per_view_kes = models.DecimalField(max_digits=8, decimal_places=2,
                                             validators=[MinValueValidator(Decimal("0.01"))])
    free_minutes = models.PositiveIntegerField(
        "minutes added per view", default=20, validators=[MinValueValidator(1)],
        help_text="Added to the customer's current package after they watch the whole ad.")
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
        if not self.video:
            raise ValidationError({"video": "Upload the ad video (MP4, 30 seconds or shorter)."})
        if self.ends_at and self.ends_at <= self.starts_at:
            raise ValidationError({"ends_at": "Must be after the start."})
        self._check_new_video()

    def _check_new_video(self):
        """Read the length of a newly uploaded video and refuse it if it's too long."""
        if not self.video:
            self.video_seconds = self.video_bytes = None
            return
        if getattr(self.video, "_committed", True):
            return  # already stored and checked
        try:
            seconds = mp4_duration(self.video.file)
        except VideoError:
            raise ValidationError({"video": "We couldn't read this video's length. Upload an MP4 (H.264) "
                                             "file, e.g. exported with HandBrake or ffmpeg."})
        limit = settings.AD_MAX_VIDEO_SECONDS
        if seconds > limit + 1:  # 1 s grace for encoder rounding
            raise ValidationError({"video": f"Video must be {limit} seconds or shorter. This one is "
                                             f"{duration_text(seconds)}; trim it first."})
        self.video_seconds = round(seconds, 1)
        self.video_bytes = self.video.size

    @property
    def video_length_text(self) -> str:
        return duration_text(self.video_seconds) if self.video_seconds is not None else "-"

    @property
    def watch_seconds(self) -> int | None:
        """How long the customer watches before getting the free minutes: the video's length."""
        if self.video_seconds is None:
            return None
        return max(1, min(math.ceil(self.video_seconds), settings.AD_MAX_VIDEO_SECONDS))

    @property
    def video_size_text(self) -> str:
        return f"{self.video_bytes / 1024 / 1024:.1f} MB" if self.video_bytes else "-"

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
    """One showing of an ad to one customer. Holds no MAC, IP or poll answer."""

    class Status(models.TextChoices):
        STARTED = "started"
        COMPLETED = "completed"
        REJECTED = "rejected"

    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="views")
    customer = models.ForeignKey("customers.Customer", on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="ad_views")
    subscription = models.ForeignKey("customers.Subscription", on_delete=models.SET_NULL, null=True,
                                     blank=True, related_name="ad_views",
                                     help_text="The package the minutes were added to")
    minutes_added = models.PositiveIntegerField(default=0)
    device_hash = models.CharField(max_length=64, db_index=True, blank=True)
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
                   models.Index(fields=["customer", "status", "completed_at"]),
                   models.Index(fields=["router", "status", "completed_at"])]

    def __str__(self):
        return f"{self.campaign.title} · {self.status} · {timezone.localtime(self.started_at):%d %b %H:%M}"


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
    """A RADIUS login handed out for a completed ad by the old flow, until it is removed after
    expiry. No new ones are made: ads now add time to the customer's own package.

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
