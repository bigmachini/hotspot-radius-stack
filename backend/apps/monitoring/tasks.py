from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from .checks import check_all
from .models import Report, RouterCheck
from .reports import make_report

KEEP_CHECKS_DAYS = 90


@shared_task
def check_routers():
    return check_all()


@shared_task
def send_reports():
    """At 07:00 Nairobi time: yesterday's report, and on Mondays last week's too. Old checks are trimmed."""
    make_report(Report.Period.DAILY)
    if timezone.localtime().weekday() == 0:
        make_report(Report.Period.WEEKLY)
    RouterCheck.objects.filter(checked_at__lt=timezone.now() - timedelta(days=KEEP_CHECKS_DAYS)).delete()
