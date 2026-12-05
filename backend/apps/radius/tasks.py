from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from .models import RadAcct


@shared_task
def close_stale_sessions():
    """Close radacct rows the router stopped updating (router rebooted, tunnel dropped).

    Without this, a session that never sent Accounting-Stop stays "online" forever.
    """
    cutoff = timezone.now() - timedelta(seconds=settings.RADIUS_INTERIM_INTERVAL * 3)
    return RadAcct.objects.filter(acctstoptime__isnull=True, acctupdatetime__lt=cutoff).update(
        acctstoptime=timezone.now(), acctterminatecause="Stale-Session"
    )
