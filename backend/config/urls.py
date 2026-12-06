from django.conf import settings
from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("health", lambda r: JsonResponse({"ok": True})),
    path("mpesa/", include("apps.payments.urls")),
    path("free/", include("apps.ads.urls")),
    path("", include("apps.portal.urls")),
]

if settings.SERVE_MEDIA:
    # Ad videos. In production nginx serves /media/ itself (README, "Sponsored free WiFi").
    from django.urls import re_path
    from django.views.static import serve

    urlpatterns.insert(0, re_path(r"^media/(?P<path>.*)$", serve, {"document_root": settings.MEDIA_ROOT}))
