from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from .services import fill_missing_routers


@shared_task
def fill_recent_routers():
    """Packages bought lately whose router is blank; `manage.py fill_routers` does older ones."""
    result = fill_missing_routers(since=timezone.now() - timedelta(days=2))
    return sum(result["filled"].values())
