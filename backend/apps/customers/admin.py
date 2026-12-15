from django.contrib import admin, messages
from django.utils import timezone
from unfold.admin import ModelAdmin, TabularInline

from apps.routers.access import RouterScopedAdmin, scope, sees_everything

from .models import Customer, Subscription
from .services import end_subscription


class SubscriptionInline(TabularInline):
    model = Subscription
    extra = 0
    fields = ("plan", "router", "starts_at", "expires_at", "status")
    readonly_fields = fields
    can_delete = False
    show_change_link = True

    def get_queryset(self, request):  # a site manager sees only purchases at their routers
        return scope(super().get_queryset(request), request.user)


@admin.register(Customer)
class CustomerAdmin(RouterScopedAdmin, ModelAdmin):
    router_lookup = "subscriptions__router"
    list_display = ("phone", "name", "created_at", "current_plan")
    search_fields = ("phone", "name")
    inlines = [SubscriptionInline]

    def get_list_display(self, request):
        if sees_everything(request.user):
            return super().get_list_display(request)

        @admin.display(description="Active plan")
        def plan_here(obj):  # only a package from their own routers
            return self.current_plan(obj, scope(obj.subscriptions.all(), request.user))
        return ("phone", "name", "created_at", plan_here)

    @admin.display(description="Active plan")
    def current_plan(self, obj, subscriptions=None):
        sub = obj.active_subscription(subscriptions)
        return f"{sub.plan.name} until {timezone.localtime(sub.expires_at):%d %b %H:%M}" if sub else "-"


class WelcomeBonusFilter(admin.SimpleListFilter):
    title = "welcome bonus"
    parameter_name = "bonus"

    def lookups(self, request, model_admin):
        return [("yes", "Got the welcome bonus"), ("no", "No bonus")]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(bonus_minutes__gt=0)
        if self.value() == "no":
            return queryset.filter(bonus_minutes=0)
        return queryset


@admin.register(Subscription)
class SubscriptionAdmin(RouterScopedAdmin, ModelAdmin):
    list_display = ("customer", "plan", "router", "starts_at", "expires_at", "bonus_minutes", "status")
    list_filter = ("status", "plan", "router", WelcomeBonusFilter)
    search_fields = ("customer__phone", "mac_address")
    date_hierarchy = "starts_at"
    raw_id_fields = ("customer", "payment")
    actions = ["cancel_and_disconnect"]

    @admin.action(description="Cancel and disconnect")
    def cancel_and_disconnect(self, request, queryset):
        for sub in queryset.filter(status=Subscription.Status.ACTIVE):
            end_subscription(sub, Subscription.Status.CANCELLED)
        messages.success(request, "Cancelled. Live sessions are being disconnected.")
