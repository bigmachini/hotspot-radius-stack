from django.contrib import admin
from unfold.admin import ModelAdmin

from apps.radius.models import RadAcct

from .access import RouterScopedAdmin, sees_everything
from .models import Router


@admin.register(Router)
class RouterAdmin(RouterScopedAdmin, ModelAdmin):
    router_lookup = "pk"
    list_display = ("name", "location", "tunnel_ip", "wg_peer_name", "online_users", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "location", "tunnel_ip")
    filter_horizontal = ("managers",)

    def get_exclude(self, request, obj=None):
        return None if sees_everything(request.user) else ("managers",)

    @admin.display(description="Online now")
    def online_users(self, obj):
        return RadAcct.objects.filter(nasipaddress=obj.tunnel_ip, acctstoptime__isnull=True).count()
