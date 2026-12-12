from django.apps import AppConfig


class RoutersConfig(AppConfig):
    name = "apps.routers"
    verbose_name = "Routers"

    def ready(self):
        from . import signals  # noqa: F401
