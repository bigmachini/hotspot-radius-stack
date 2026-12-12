from datetime import timedelta

from django.contrib import admin, messages
from django.contrib.auth.admin import GroupAdmin as BaseGroupAdmin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group, User
from django.contrib.humanize.templatetags.humanize import intcomma
from django.db.models import Count, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone
from unfold.admin import ModelAdmin
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm

from apps.payments.models import Payment
from apps.radius import coa
from apps.routers.access import RouterScopedAdmin, scope
from apps.routers.models import Router

from .models import OnlineUser, SalesReport


@admin.register(SalesReport)
class SalesReportAdmin(RouterScopedAdmin, ModelAdmin):
    change_list_template = "admin/reports/sales.html"

    def has_add_permission(self, request):
        return False

    def changelist_view(self, request, extra_context=None):
        # "days" is ours, not a model field: take it out so the changelist doesn't reject it.
        params = request.GET.copy()
        try:
            days = max(1, min(int(params.pop("days", ["30"])[0]), 366))
        except ValueError:
            days = 30
        request.GET = params
        since = timezone.now() - timedelta(days=days)
        paid = scope(Payment.objects.filter(status=Payment.Status.SUCCESS, created_at__gte=since), request.user)
        routers = {r.pk: r.name for r in scope(Router.objects.all(), request.user, "pk")}
        by_router = list(paid.values("router").annotate(revenue=Sum("amount"), count=Count("id"))
                         .order_by("-revenue"))
        for row in by_router:
            row["name"] = routers.get(row["router"], "Unknown")
        by_day = (paid.annotate(day=TruncDate("created_at")).values("day")
                  .annotate(revenue=Sum("amount"), count=Count("id")).order_by("-day"))
        by_plan = (paid.values("plan__name").annotate(revenue=Sum("amount"), count=Count("id"))
                   .order_by("-revenue"))

        def table(first, rows, key):
            return {"headers": [first, "Payments", "KES"],
                    "rows": [[r[key], r["count"], intcomma(r["revenue"] or 0)] for r in rows]}

        extra_context = {
            **(extra_context or {}),
            "title": f"Sales, last {days} days",
            "days": days,
            "day_choices": [(1, "Today"), (7, "7 days"), (30, "30 days"), (90, "90 days")],
            "total": paid.aggregate(revenue=Sum("amount"), count=Count("id")),
            "day_table": table("Day", by_day, "day"),
            "plan_table": table("Plan", by_plan, "plan__name"),
            "router_table": table("Router", by_router, "name"),
        }
        return super().changelist_view(request, extra_context)


@admin.register(OnlineUser)
class OnlineUserAdmin(RouterScopedAdmin, ModelAdmin):
    router_lookup, router_value = "nasipaddress", "tunnel_ip"
    manager_hidden_filters = ("nasipaddress",)  # it would list every router's IP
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



# Staff users and groups, re-registered so they use the Unfold theme too.
admin.site.unregister(User)
admin.site.unregister(Group)


@admin.register(User)
class UserAdmin(BaseUserAdmin, ModelAdmin):
    form = UserChangeForm
    add_form = UserCreationForm
    change_password_form = AdminPasswordChangeForm


@admin.register(Group)
class GroupAdmin(BaseGroupAdmin, ModelAdmin):
    pass
