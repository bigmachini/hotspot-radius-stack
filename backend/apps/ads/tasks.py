from celery import shared_task

from . import services


@shared_task
def end_expired_free_access():
    """Remove free (sponsored) RADIUS logins once their minutes are up."""
    return services.end_expired_free_access()


@shared_task
def purge_old_ad_views():
    """Delete AdView rows older than AD_VIEW_RETENTION_DAYS. Poll tallies are kept."""
    return services.purge_old_views()
