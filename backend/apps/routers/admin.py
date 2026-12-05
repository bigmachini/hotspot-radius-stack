from django.contrib import admin
from unfold.admin import ModelAdmin

from apps.radius.models import RadAcct

from .models import Router


@admin.register(Router)
class RouterAdmin(ModelAdmin):
    list_display = ("name", "location", "tunnel_ip", "wg_peer_name", "online_users", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "location", "tunnel_ip")

    @admin.display(description="Online now")
    def online_users(self, obj):
        return RadAcct.objects.filter(nasipaddress=obj.tunnel_ip, acctstoptime__isnull=True).count()
