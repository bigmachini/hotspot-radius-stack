"""Daily and weekly reports. The figures are gathered here. Claude writes them up when
ANTHROPIC_API_KEY is set, otherwise a plain list goes out. Only totals are sent to Claude:
no phone numbers, PINs or MAC addresses."""
import json
import logging
from collections import Counter
from datetime import timedelta

import anthropic
from django.conf import settings
from django.db.models import Avg, Count, Max, Sum
from django.utils import timezone

from apps.customers.models import Customer
from apps.payments.models import Payment
from apps.radius.models import RadAcct
from apps.routers.models import Router

from . import notify
from .models import Alert, Report, RouterCheck

log = logging.getLogger(__name__)
GB = 1024 ** 3

SYSTEM_PROMPT = """You write the operations report for the owner of Kredoh WiFi, a small business in Kenya \
that sells pay-as-you-go hotspot WiFi through MikroTik routers at a few sites. Customers pay by M-Pesa.

You get the period's figures as JSON. Write a plain-text email (no Markdown tables, no code) that the owner \
can read on a phone in two minutes:
1. One or two sentences on how the period went overall.
2. Sales and customers, by site, with the busiest hours.
3. Router health: uptime, processor load, restarts and alerts. Say plainly if a router looks overloaded \
or unreliable, and whether it is time to upgrade it to a bigger model or newer RouterOS.
4. Up to three concrete things to do, most important first. If nothing needs doing, say so.

Use KES for money and Nairobi times. Use only the figures given: if something is missing, say it is not \
known rather than guessing. For a weekly report, compare with the previous week's figures and name the trends."""


def _sum(qs, field):
    return qs.aggregate(n=Sum(field))["n"] or 0


def gather(start, end) -> dict:
    paid = Payment.objects.filter(status=Payment.Status.SUCCESS, created_at__gte=start, created_at__lt=end)
    sessions = RadAcct.objects.filter(acctstarttime__gte=start, acctstarttime__lt=end)
    facts = {
        "from": timezone.localtime(start).strftime("%a %d %b %Y %H:%M"),
        "to": timezone.localtime(end).strftime("%a %d %b %Y %H:%M"),
        "sales_kes": _sum(paid, "amount"), "payments": paid.count(),
        "new_customers": Customer.objects.filter(created_at__gte=start, created_at__lt=end).count(),
        "packages_sold": {r["plan__name"]: r["n"] for r in paid.values("plan__name").annotate(n=Count("id"))},
        "payments_without_site": paid.filter(router=None).count(),
        "sites": [],
    }
    for router in Router.objects.filter(is_active=True):
        here = sessions.filter(nasipaddress=router.tunnel_ip)
        hours = Counter(timezone.localtime(t).hour for t in here.values_list("acctstarttime", flat=True))
        checks = RouterCheck.objects.filter(router=router, checked_at__gte=start, checked_at__lt=end)
        ok = checks.filter(reachable=True)
        load = ok.aggregate(avg=Avg("cpu_load"), max=Max("cpu_load"))
        latest = ok.order_by("-checked_at").first()
        alerts = Alert.objects.filter(router=router, opened_at__gte=start, opened_at__lt=end)
        site_paid = paid.filter(router=router)
        facts["sites"].append({
            "site": router.name, "model": router.model,
            "routeros": latest.version if latest else (router.routeros_version or "unknown"),
            "sales_kes": _sum(site_paid, "amount"), "payments": site_paid.count(),
            "customers_online": here.values("username").distinct().count(), "sessions": here.count(),
            "download_gb": round(_sum(here, "acctoutputoctets") / GB, 2),
            "upload_gb": round(_sum(here, "acctinputoctets") / GB, 2),
            "busiest_hours": [f"{h:02d}:00 ({n} logins)" for h, n in hours.most_common(3)],
            "checks": checks.count(),
            "reachable_pct": round(100 * ok.count() / checks.count()) if checks.count() else None,
            "cpu_avg_pct": round(load["avg"]) if load["avg"] is not None else None,
            "cpu_max_pct": load["max"],
            "memory_used_pct": (round(100 - 100 * latest.free_memory / latest.total_memory)
                                if latest and latest.free_memory and latest.total_memory else None),
            "most_phones_online": ok.aggregate(n=Max("active_users"))["n"],
            "restarts": alerts.filter(kind=Alert.Kind.RESTARTED).count(),
            "alerts": {Alert.Kind(k).label: n for k, n in Counter(alerts.values_list("kind", flat=True)).items()},
        })
    return facts


def plain_text(facts: dict, previous: dict | None = None) -> str:
    lines = [f"{facts['from']} to {facts['to']}", "",
             f"Sales: KES {facts['sales_kes']:,} from {facts['payments']} payments"
             + (f" (previous week KES {previous['sales_kes']:,})" if previous else ""),
             f"New customers: {facts['new_customers']}", ""]
    for s in facts["sites"]:
        lines += [f"{s['site']} ({s['model']}, RouterOS {s['routeros']})",
                  f"  Sales KES {s['sales_kes']:,}, {s['payments']} payments, {s['customers_online']} customers online",
                  f"  Data {s['download_gb']} GB down, {s['upload_gb']} GB up",
                  f"  Busiest: {', '.join(s['busiest_hours']) or '-'}",
                  f"  Reachable {s['reachable_pct'] if s['reachable_pct'] is not None else '?'}% of checks, "
                  f"processor avg {s['cpu_avg_pct'] if s['cpu_avg_pct'] is not None else '?'}% "
                  f"max {s['cpu_max_pct'] if s['cpu_max_pct'] is not None else '?'}%, restarts {s['restarts']}",
                  f"  Alerts: {', '.join(f'{k} x{n}' for k, n in s['alerts'].items()) or 'none'}", ""]
    return "\n".join(lines)


class NotWritten(Exception):
    pass


def claude_text(facts: dict, period: str, previous: dict | None) -> tuple[str, str]:
    """(text, model that wrote it). Raises NotWritten if Claude didn't produce a report."""
    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY, timeout=180.0)
    data = {"period": period, "this_period": facts}
    if previous:
        data["previous_period"] = previous
    try:
        response = client.beta.messages.create(
            model=settings.MONITOR["REPORT_MODEL"],
            max_tokens=16000,
            output_config={"effort": "medium"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # if this model declines, the API retries on a suitable one
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": f"Write the {period} report from these figures:\n\n"
                                                  + json.dumps(data, indent=1, ensure_ascii=False)}],
        )
    except anthropic.APIStatusError as exc:
        raise NotWritten(f"Claude API error {exc.status_code}") from exc
    except anthropic.APIConnectionError as exc:
        raise NotWritten(f"Claude API unreachable: {type(exc).__name__}") from exc
    if response.stop_reason == "refusal":
        raise NotWritten("Claude declined to write the report")
    text = "\n".join(b.text for b in response.content if b.type == "text").strip()
    if not text:
        raise NotWritten(f"Claude returned no text (stop reason {response.stop_reason})")
    if response.stop_reason == "max_tokens":
        text += "\n\n[Cut off at the length limit.]"
    return text, response.model


def make_report(period: str, now=None) -> Report | None:
    """The report ending at today's 07:00 Nairobi time. Once per period: None if it exists."""
    now = timezone.localtime(now or timezone.now())
    end = now.replace(hour=settings.MONITOR["REPORT_HOUR"], minute=0, second=0, microsecond=0)
    if end > now:
        end -= timedelta(days=1)
    length = timedelta(days=7 if period == Report.Period.WEEKLY else 1)
    start = end - length
    if Report.objects.filter(period=period, ends_at=end).exists():
        return None
    facts = gather(start, end)
    previous = gather(start - length, start) if period == Report.Period.WEEKLY else None
    report = Report(period=period, starts_at=start, ends_at=end, facts={"this": facts, "previous": previous})
    if settings.ANTHROPIC_API_KEY:
        try:
            report.text, report.written_by = claude_text(facts, period, previous)
        except NotWritten as exc:
            log.warning("AI report not written: %s", exc)
            report.error = str(exc)[:255]
    if not report.text:
        report.text = plain_text(facts, previous)
    report.save()
    title = f"{report.get_period_display()} report, {timezone.localtime(end):%a %d %b}"
    report.emailed = notify.send_email(title, report.text)
    report.save(update_fields=["emailed"])
    return report
