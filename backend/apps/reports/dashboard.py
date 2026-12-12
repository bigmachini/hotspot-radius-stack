"""Admin home page (django-unfold DASHBOARD_CALLBACK): today's sales, who's online, revenue by plan."""
from datetime import timedelta

from django.contrib.humanize.templatetags.humanize import intcomma
from django.db import DatabaseError, transaction
from django.db.models import Count, Sum
from django.utils import timezone

from apps.customers.models import Subscription
from apps.payments.models import Payment
from apps.routers.access import scope


def _online_count(user) -> int | None:
    from apps.radius.models import RadAcct
    try:
        with transaction.atomic():  # savepoint: a missing radacct table mustn't break the page
            return scope(RadAcct.objects.filter(acctstoptime__isnull=True), user, "nasipaddress", "tunnel_ip").count()
    except DatabaseError:
        return None


def _kes(n) -> str:
    return f"KES {intcomma(int(n or 0))}"


def dashboard_callback(request, context):
    now = timezone.localtime()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    user = request.user  # site managers: only their routers
    paid = scope(Payment.objects.filter(status=Payment.Status.SUCCESS), user)
    today_paid = paid.filter(created_at__gte=today).aggregate(revenue=Sum("amount"), count=Count("id"))
    month = paid.filter(created_at__gte=now - timedelta(days=30))
    online = _online_count(user)
    active = scope(Subscription.objects.filter(status=Subscription.Status.ACTIVE, expires_at__gt=now), user).count()
    by_plan = list(month.values("plan__name").annotate(revenue=Sum("amount"), count=Count("id"))
                   .order_by("-revenue"))
    month_total = sum(r["revenue"] or 0 for r in by_plan)

    context.update(
        kpis=[
            {"title": "Sales today", "value": _kes(today_paid["revenue"]),
             "footer": f"{today_paid['count']} payments"},
            {"title": "Online now", "value": "-" if online is None else online,
             "footer": "open hotspot sessions"},
            {"title": "Active packages", "value": active, "footer": "paid and not expired"},
            {"title": "Last 30 days", "value": _kes(month_total),
             "footer": f"{sum(r['count'] for r in by_plan)} payments"},
        ],
        plan_table={
            "headers": ["Plan", "Payments", "Revenue", "Share"],
            "rows": [[r["plan__name"], r["count"], _kes(r["revenue"]),
                      f"{(r['revenue'] or 0) * 100 // month_total}%" if month_total else "-"] for r in by_plan],
        },
        recent_table={
            "headers": ["Time", "Phone", "Plan", "Amount", "Receipt"],
            "rows": [[f"{timezone.localtime(p.created_at):%d %b %H:%M}", p.phone, p.plan.name, _kes(p.amount),
                      p.mpesa_receipt or "-"]
                     for p in paid.select_related("plan").order_by("-created_at")[:10]],
        },
    )
    return context
