from django.urls import path

from . import views

urlpatterns = [
    path("", views.offer, name="ads-offer"),
    path("start/", views.start, name="ads-start"),
    path("watch/", views.watch, name="ads-watch"),
    path("finish/", views.finish, name="ads-finish"),
]
