"""Proxy models so reports show up as pages in the Django admin."""
from apps.payments.models import Payment
from apps.radius.models import RadAcct


class SalesReport(Payment):
    class Meta:
        proxy = True
        verbose_name = "sales report"
        verbose_name_plural = "sales report"


class OnlineUser(RadAcct):
    class Meta:
        proxy = True
        managed = False
        verbose_name = "online user"
        verbose_name_plural = "online now"
