from django.apps import apps
from django.db import connection
from django.test.runner import DiscoverRunner


class UnmanagedTablesRunner(DiscoverRunner):
    """Create the FreeRADIUS tables (unmanaged models) in the test database."""

    def setup_databases(self, **kwargs):
        result = super().setup_databases(**kwargs)
        with connection.schema_editor() as editor:
            for model in apps.get_app_config("radius").get_models():
                if not model._meta.managed and not model._meta.proxy:
                    editor.create_model(model)
        return result
