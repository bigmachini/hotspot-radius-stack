from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path

admin.site.site_header = "Hotspot billing"
admin.site.site_title = "Hotspot billing"

urlpatterns = [
    path("admin/", admin.site.urls),
    path("health", lambda r: JsonResponse({"ok": True})),
    path("mpesa/", include("apps.payments.urls")),
    path("", include("apps.portal.urls")),
]
