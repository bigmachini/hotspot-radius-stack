from django.contrib import admin
from django.utils.html import format_html
from unfold.admin import ModelAdmin

from apps.routers.access import RouterScopedAdmin

from .models import Alert, Report, RouterCheck


class ReadOnly:
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Alert)
class AlertAdmin(RouterScopedAdmin, ReadOnly, ModelAdmin):
    list_display = ("opened_at", "router", "kind", "subject", "severity", "is_open_display", "resolved_at",
                    "notified")
    list_filter = ("kind", "severity", "router")
    search_fields = ("message",)
    date_hierarchy = "opened_at"

    @admin.display(description="Open", boolean=True)
    def is_open_display(self, obj):
        return obj.is_open


@admin.register(RouterCheck)
class RouterCheckAdmin(RouterScopedAdmin, ReadOnly, ModelAdmin):
    list_display = ("checked_at", "router", "reachable", "cpu_load", "memory", "active_users", "unpaid_devices",
                    "internet_loss", "uptime", "version", "error")
    list_filter = ("reachable", "router")
    date_hierarchy = "checked_at"

    @admin.display(description="Memory used")
    def memory(self, obj):
        if not (obj.free_memory and obj.total_memory):
            return "-"
        return f"{100 - 100 * obj.free_memory // obj.total_memory}%"

    @admin.display(description="Up for")
    def uptime(self, obj):
        if obj.uptime_seconds is None:
            return "-"
        days, rest = divmod(obj.uptime_seconds, 86400)
        return f"{days} d {rest // 3600} h" if days else f"{rest // 3600} h {rest % 3600 // 60} min"


@admin.register(Report)
class ReportAdmin(ReadOnly, ModelAdmin):
    """Covers every site, so only superusers see it (site managers have no permission for it)."""
    list_display = ("ends_at", "period", "written_by", "emailed", "error")
    list_filter = ("period",)
    fields = ("period", "starts_at", "ends_at", "written_by", "emailed", "error", "report")
    readonly_fields = ("report",)

    @admin.display(description="Report")
    def report(self, obj):
        return format_html('<div style="white-space:pre-wrap;max-width:70ch">{}</div>', obj.text)
