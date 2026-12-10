from django.contrib import admin
from unfold.admin import ModelAdmin, TabularInline

from .models import MpesaCallback, Payment, SmsMessage


class CallbackInline(TabularInline):
    model = MpesaCallback
    extra = 0
    fields = ("received_at", "remote_addr", "body")
    readonly_fields = fields
    can_delete = False


@admin.register(Payment)
class PaymentAdmin(ModelAdmin):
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
class SmsMessageAdmin(ModelAdmin):
    """Read-only log."""
    list_display = ("created_at", "phone", "template", "status", "delivery_status", "error")
    list_filter = ("status", "template")
    search_fields = ("phone", "unique_id")
    date_hierarchy = "created_at"
    list_select_related = ("subscription",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
