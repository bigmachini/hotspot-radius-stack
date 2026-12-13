from django.contrib import admin
from django.template.defaultfilters import filesizeformat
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


class TrafficColumns:
    """Download and Upload, from the customer's side. The router reports them every interim
    update (RADIUS_INTERIM_INTERVAL), so they can be a few minutes behind."""

    @admin.display(description="Download", ordering="acctoutputoctets")
    def download(self, obj):
        return filesizeformat(obj.acctoutputoctets or 0)  # router's output = sent to the phone

    @admin.display(description="Upload", ordering="acctinputoctets")
    def upload(self, obj):
        return filesizeformat(obj.acctinputoctets or 0)

@admin.register(RadAcct)
class RadAcctAdmin(TrafficColumns, ReadOnlyAdmin):
    list_display = ("username", "nasipaddress", "framedipaddress", "callingstationid",
                    "acctstarttime", "acctstoptime", "acctsessiontime", "download", "upload",
                    "acctterminatecause")
    list_filter = ("nasipaddress", "acctterminatecause")
    search_fields = ("username", "callingstationid", "framedipaddress")
    date_hierarchy = "acctstarttime"


@admin.register(RadPostAuth)
class RadPostAuthAdmin(ReadOnlyAdmin):
    list_display = ("username", "reply", "callingstationid", "authdate")
    list_filter = ("reply",)
    search_fields = ("username", "callingstationid")
    exclude = ("pass_field",)
