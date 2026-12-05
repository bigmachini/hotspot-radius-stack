from datetime import timedelta

from django.contrib import admin, messages
from django.db.models import Count, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from apps.payments.models import Payment
from apps.radius import coa
from apps.routers.models import Router

from .models import OnlineUser, SalesReport


@admin.register(SalesReport)
class SalesReportAdmin(admin.ModelAdmin):
    change_list_template = "admin/reports/sales.html"

    def has_add_permission(self, request):
        return False

    def changelist_view(self, request, extra_context=None):
        days = int(request.GET.get("days", 30))
        since = timezone.now() - timedelta(days=days)
        paid = Payment.objects.filter(status=Payment.Status.SUCCESS, created_at__gte=since)
        routers = {r.pk: r.name for r in Router.objects.all()}
        by_router = list(paid.values("router").annotate(revenue=Sum("amount"), count=Count("id"))
                         .order_by("-revenue"))
        for row in by_router:
            row["name"] = routers.get(row["router"], "Unknown")
        extra_context = {
            **(extra_context or {}),
            "title": f"Sales, last {days} days",
            "days": days,
            "total": paid.aggregate(revenue=Sum("amount"), count=Count("id")),
            "by_day": paid.annotate(day=TruncDate("created_at")).values("day")
                          .annotate(revenue=Sum("amount"), count=Count("id")).order_by("-day"),
            "by_plan": paid.values("plan__name").annotate(revenue=Sum("amount"), count=Count("id"))
                           .order_by("-revenue"),
            "by_router": by_router,
        }
        return super().changelist_view(request, extra_context)


@admin.register(OnlineUser)
class OnlineUserAdmin(admin.ModelAdmin):
    list_display = ("username", "nasipaddress", "framedipaddress", "callingstationid",
                    "acctstarttime", "minutes", "mb_used")
    list_filter = ("nasipaddress",)
    search_fields = ("username", "callingstationid")
    actions = ["kick"]

    def get_queryset(self, request):
        return super().get_queryset(request).filter(acctstoptime__isnull=True)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="Minutes")
    def minutes(self, obj):
        return (obj.acctsessiontime or 0) // 60

    @admin.display(description="MB")
    def mb_used(self, obj):
        return round(obj.total_bytes / 1048576, 1)

    @admin.action(description="Disconnect selected sessions")
    def kick(self, request, queryset):
        ok = sum(coa.disconnect(s.nasipaddress, s.username, s.framedipaddress) for s in queryset)
        messages.info(request, f"Disconnected {ok} of {queryset.count()} sessions.")

