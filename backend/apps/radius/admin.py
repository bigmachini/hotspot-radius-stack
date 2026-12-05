from django.contrib import admin
from unfold.admin import ModelAdmin

from .models import RadAcct, RadCheck, RadGroupReply, RadPostAuth, RadReply, RadUserGroup


@admin.register(RadCheck)
class RadCheckAdmin(ModelAdmin):
    list_display = ("username", "attribute", "op", "value")
    search_fields = ("username",)


@admin.register(RadReply)
class RadReplyAdmin(ModelAdmin):
    list_display = ("username", "attribute", "op", "value")
    search_fields = ("username",)


@admin.register(RadUserGroup)
class RadUserGroupAdmin(ModelAdmin):
    list_display = ("username", "groupname", "priority")
    search_fields = ("username", "groupname")


@admin.register(RadGroupReply)
class RadGroupReplyAdmin(ModelAdmin):
    list_display = ("groupname", "attribute", "op", "value")
    list_filter = ("groupname",)


class ReadOnlyAdmin(ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RadAcct)
class RadAcctAdmin(ReadOnlyAdmin):
    list_display = ("username", "nasipaddress", "framedipaddress", "callingstationid",
                    "acctstarttime", "acctstoptime", "acctsessiontime", "mb_used",
                    "acctterminatecause")
    list_filter = ("nasipaddress", "acctterminatecause")
    search_fields = ("username", "callingstationid", "framedipaddress")
    date_hierarchy = "acctstarttime"

    @admin.display(description="MB")
    def mb_used(self, obj):
        return round(obj.total_bytes / 1048576, 1)


@admin.register(RadPostAuth)
class RadPostAuthAdmin(ReadOnlyAdmin):
    list_display = ("username", "reply", "callingstationid", "authdate")
    list_filter = ("reply",)
    search_fields = ("username", "callingstationid")
    exclude = ("pass_field",)
