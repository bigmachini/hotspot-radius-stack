from django.contrib import admin
from django.utils.html import format_html
from unfold.admin import ModelAdmin, TabularInline

from apps.routers.access import RouterScopedAdmin

from .models import MpesaCallback, Payment, SmsMessage


class CallbackInline(TabularInline):
    model = MpesaCallback
    extra = 0
    fields = ("received_at", "remote_addr", "body")
    readonly_fields = fields
    can_delete = False


@admin.register(Payment)
class PaymentAdmin(RouterScopedAdmin, ModelAdmin):
    list_display = ("created_at", "phone", "plan", "amount", "status", "mpesa_receipt", "router")
    list_filter = ("status", "plan", "router")
    search_fields = ("phone", "mpesa_receipt", "checkout_request_id")
    date_hierarchy = "created_at"
    readonly_fields = [f.name for f in Payment._meta.fields]
    inlines = [CallbackInline]

    def has_add_permission(self, request):
        return False


@admin.register(MpesaCallback)
class MpesaCallbackAdmin(ModelAdmin):
    list_display = ("received_at", "checkout_request_id", "payment", "remote_addr")
    search_fields = ("checkout_request_id",)
    readonly_fields = ("payment", "checkout_request_id", "body", "remote_addr", "received_at")


@admin.register(SmsMessage)
class SmsMessageAdmin(RouterScopedAdmin, ModelAdmin):
    """Read-only log. The message shows the customer's PIN, so staff can read it out when an SMS fails."""
    list_display = ("created_at", "phone", "status", "message", "error", "delivery_status")
    fields = ("created_at", "phone", "status", "message", "error", "delivery_status", "delivery_status_desc",
              "unique_id", "template", "subscription", "updated_at")
    readonly_fields = ("message",)
    list_filter = ("status", "template")
    search_fields = ("phone", "unique_id")
    date_hierarchy = "created_at"
    router_lookup = "subscription__router"
    list_select_related = ("subscription__customer", "subscription__plan", "subscription__payment")

    @admin.display(description="Message", empty_value="-")
    def message(self, obj):
        # Wraps instead of stretching the table.
        return format_html('<div style="white-space:normal;min-width:260px">{}</div>', obj.text) if obj.text else None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
