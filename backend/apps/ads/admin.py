from django.conf import settings
from django.contrib import admin, messages
from django.contrib.humanize.templatetags.humanize import intcomma
from django.db.models import Count, Q
from unfold.admin import ModelAdmin

from .models import AdView, Campaign, Sponsor


@admin.register(Sponsor)
class SponsorAdmin(ModelAdmin):
    list_display = ("name", "kind", "contact", "is_active")
    list_filter = ("kind", "is_active")
    search_fields = ("name", "contact")


@admin.register(Campaign)
class CampaignAdmin(ModelAdmin):
    list_display = ("title", "sponsor", "video_length", "video_size", "starts_at", "ends_at",
                    "price_per_view_kes", "budget_kes",
                    "spent_list", "remaining_list", "is_active")
    list_filter = ("is_active", "sponsor", "exclusive")
    search_fields = ("title", "sponsor__name")
    filter_horizontal = ("routers",)
    readonly_fields = ("video_length", "video_size", "completed_views", "unique_devices", "completion_rate", "flagged_views",
                       "spent", "remaining")
    fieldsets = (
        (None, {"fields": ("sponsor", "title", "sponsored_label", "video", "video_length", "video_size")}),
        ("Budget and schedule", {"fields": ("budget_kes", "price_per_view_kes", "free_minutes",
                                            "starts_at", "ends_at", "is_active")}),
        ("Targeting", {"fields": ("routers", "exclusive")}),
        ("Results", {"fields": ("completed_views", "unique_devices", "completion_rate", "flagged_views",
                                "spent", "remaining")}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("sponsor").with_stats()

    @admin.display(description="Video length", ordering="video_seconds")
    def video_length(self, obj):
        if obj.video_seconds is None and obj.video_url:
            return "Link (not shown: upload the video)"
        return obj.video_length_text

    @admin.display(description="Video size", ordering="video_bytes")
    def video_size(self, obj):
        return obj.video_size_text

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if "video" in form.changed_data and obj.video_bytes \
                and obj.video_bytes > settings.AD_VIDEO_WARN_MB * 1024 * 1024:
            messages.warning(request, f"The video is {obj.video_size_text}. Every viewer downloads it over the "
                                      f"hotspot; under {settings.AD_VIDEO_WARN_MB:g} MB loads much faster.")

    @admin.display(description="Spent (KES)", ordering="spent")
    def spent_list(self, obj):
        return intcomma(obj.spent or 0)

    @admin.display(description="Remaining (KES)", ordering="remaining")
    def remaining_list(self, obj):
        return intcomma(obj.remaining)

    def _counts(self, obj):
        if not hasattr(obj, "_view_counts"):
            obj._view_counts = obj.views.aggregate(
                started=Count("id"),
                completed=Count("id", filter=Q(status=AdView.Status.COMPLETED)),
                flagged=Count("id", filter=Q(status=AdView.Status.COMPLETED, flagged=True)),
                devices=Count("device_hash", filter=Q(status=AdView.Status.COMPLETED), distinct=True),
            )
        return obj._view_counts

    @admin.display(description="Completed views")
    def completed_views(self, obj):
        return self._counts(obj)["completed"] if obj.pk else "-"

    @admin.display(description="Unique devices")
    def unique_devices(self, obj):
        return self._counts(obj)["devices"] if obj.pk else "-"

    @admin.display(description="Completion rate (completed / started)")
    def completion_rate(self, obj):
        if not obj.pk:
            return "-"
        c = self._counts(obj)
        return f"{c['completed'] * 100 / c['started']:.0f}%" if c["started"] else "-"

    @admin.display(description="Flagged views (not billed)")
    def flagged_views(self, obj):
        return self._counts(obj)["flagged"] if obj.pk else "-"

    @admin.display(description="Spent (KES)")
    def spent(self, obj):
        return intcomma(obj.spent_kes) if obj.pk else "-"

    @admin.display(description="Remaining (KES)")
    def remaining(self, obj):
        return intcomma(obj.remaining_kes) if obj.pk else "-"


@admin.register(AdView)
class AdViewAdmin(ModelAdmin):
    list_display = ("campaign", "customer", "router", "status", "added", "flagged", "started_at",
                    "completed_at", "device")
    list_filter = ("status", "flagged", "campaign", "router")
    search_fields = ("customer__phone",)
    date_hierarchy = "started_at"
    list_select_related = ("campaign", "customer", "router")

    @admin.display(description="Minutes added", ordering="minutes_added")
    def added(self, obj):
        return f"+{obj.minutes_added} min" if obj.minutes_added else "-"

    @admin.display(description="Device (hash)")
    def device(self, obj):
        return obj.device_hash[:10] or "-"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
