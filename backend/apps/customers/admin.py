from django.contrib import admin, messages
from django.utils import timezone
from unfold.admin import ModelAdmin, TabularInline

from .models import Customer, Subscription
from .services import end_subscription


class SubscriptionInline(TabularInline):
    model = Subscription
    extra = 0
    fields = ("plan", "router", "starts_at", "expires_at", "status")
    readonly_fields = fields
    can_delete = False
    show_change_link = True


@admin.register(Customer)
class CustomerAdmin(ModelAdmin):
    list_display = ("phone", "name", "created_at", "current_plan")
    search_fields = ("phone", "name")
    inlines = [SubscriptionInline]

    @admin.display(description="Active plan")
    def current_plan(self, obj):
        sub = obj.active_subscription()
        return f"{sub.plan.name} until {timezone.localtime(sub.expires_at):%d %b %H:%M}" if sub else "-"


@admin.register(Subscription)
class SubscriptionAdmin(ModelAdmin):
    list_display = ("customer", "plan", "router", "starts_at", "expires_at", "status")
    list_filter = ("status", "plan", "router")
    search_fields = ("customer__phone", "mac_address")
    date_hierarchy = "starts_at"
    raw_id_fields = ("customer", "payment")
    actions = ["cancel_and_disconnect"]

    @admin.action(description="Cancel and disconnect")
    def cancel_and_disconnect(self, request, queryset):
        for sub in queryset.filter(status=Subscription.Status.ACTIVE):
            end_subscription(sub, Subscription.Status.CANCELLED)
        messages.success(request, "Cancelled. Live sessions are being disconnected.")
