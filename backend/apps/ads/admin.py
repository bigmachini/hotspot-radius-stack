import csv

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.humanize.templatetags.humanize import intcomma
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from unfold.admin import ModelAdmin, TabularInline

from .models import AdView, Campaign, FreeAccess, PollOption, Sponsor
from .report import poll_report


@admin.register(Sponsor)
class SponsorAdmin(ModelAdmin):
    list_display = ("name", "kind", "contact", "is_active")
    list_filter = ("kind", "is_active")
    search_fields = ("name", "contact")


class PollOptionInline(TabularInline):
    model = PollOption
    extra = 3
    fields = ("text", "order")


@admin.register(Campaign)
class CampaignAdmin(ModelAdmin):
    list_display = ("title", "sponsor", "video_length", "video_size", "starts_at", "ends_at",
                    "price_per_view_kes", "budget_kes",
                    "spent_list", "remaining_list", "is_active")
    list_filter = ("is_active", "sponsor", "exclusive")
    search_fields = ("title", "sponsor__name")
    filter_horizontal = ("routers",)
    inlines = [PollOptionInline]
    readonly_fields = ("video_length", "video_size", "completed_views", "unique_devices", "completion_rate", "flagged_views",
                       "spent", "remaining", "report_link")
    fieldsets = (
        (None, {"fields": ("sponsor", "title", "sponsored_label", "video", "video_length", "video_size",
                           "video_url", "poll_question")}),
        ("Budget and schedule", {"fields": ("budget_kes", "price_per_view_kes", "free_minutes",
                                            "starts_at", "ends_at", "is_active")}),
        ("Targeting", {"fields": ("routers", "exclusive")}),
        ("Results", {"fields": ("completed_views", "unique_devices", "completion_rate", "flagged_views",
                                "spent", "remaining", "report_link")}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("sponsor").with_stats()

    @admin.display(description="Video length", ordering="video_seconds")
    def video_length(self, obj):
        if obj.video_seconds is None and obj.video_url:
            return "Not checked (URL)"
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
        if "video_url" in form.changed_data and obj.video_url:
            messages.info(request, "Video URLs aren't length-checked. Make sure the ad is "
                                   f"{settings.AD_MAX_VIDEO_SECONDS} s or shorter.")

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

    @admin.display(description="Poll report")
    def report_link(self, obj):
        if not obj.pk:
            return "-"
        url = reverse("admin:ads_campaign_report", args=[obj.pk])
        return format_html('<a href="{}">Answers by site and day</a> · <a href="{}?format=csv">CSV</a>', url, url)

    def get_urls(self):
        return [path("<int:pk>/report/", self.admin_site.admin_view(self.report_view),
                     name="ads_campaign_report")] + super().get_urls()

    def report_view(self, request, pk):
        campaign = get_object_or_404(Campaign.objects.select_related("sponsor"), pk=pk)
        if not self.has_view_permission(request, campaign):
            return HttpResponse(status=403)
        report = poll_report(campaign)
        if request.GET.get("format") == "csv":
            response = HttpResponse(content_type="text/csv")
            response["Content-Disposition"] = f'attachment; filename="poll-report-campaign-{campaign.pk}.csv"'
            writer = csv.writer(response)
            writer.writerow([campaign.poll_question])
            writer.writerow(report["headers"])
            writer.writerows(report["rows"])
            writer.writerow(report["totals"])
            return response
        context = {
            **self.admin_site.each_context(request),
            "title": f"Poll report: {campaign.title}",
            "campaign": campaign,
            "opts": self.model._meta,
            "report": report,
            "table": {"headers": report["headers"], "rows": report["rows"] + [report["totals"]]},
        }
        return TemplateResponse(request, "admin/ads/report.html", context)


@admin.register(AdView)
class AdViewAdmin(ModelAdmin):
    list_display = ("campaign", "router", "status", "flagged", "started_at", "completed_at", "device")
    list_filter = ("status", "flagged", "campaign", "router")
    date_hierarchy = "started_at"

    @admin.display(description="Device (hash)")
    def device(self, obj):
        return obj.device_hash[:10]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(FreeAccess)
class FreeAccessAdmin(ModelAdmin):
    list_display = ("username", "router", "created_at", "expires_at")
    list_filter = ("router",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
