from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="portal-index"),
    path("buy/", views.buy, name="portal-buy"),
    path("wait/<int:pk>/", views.wait, name="portal-wait"),
    path("status/<int:pk>/", views.status, name="portal-status"),
    path("relogin/", views.relogin, name="portal-relogin"),
]
