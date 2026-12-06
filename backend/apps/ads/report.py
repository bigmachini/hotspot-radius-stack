"""Sponsor poll report: answer counts by site and day, with small groups hidden."""
from collections import defaultdict

from django.conf import settings

from .models import Campaign, PollTally

HIDDEN = "<{n}"


def _cell(value: int, minimum: int):
    """A count, or "<5" when fewer than MIN_REPORT_GROUP people are behind it (0 is shown as 0)."""
    if 0 < value < minimum:
        return HIDDEN.format(n=minimum)
    return value


def poll_report(campaign: Campaign) -> dict:
    """{"headers": [...], "rows": [[site, day, option counts..., total], ...], "totals": [...]}.

    Any count from fewer than MIN_REPORT_GROUP answers is replaced by "<5", including row
    and overall totals.
    """
    minimum = settings.MIN_REPORT_GROUP
    options = list(campaign.options.all())
    grid = defaultdict(lambda: defaultdict(int))
    sites = {}
    for t in PollTally.objects.filter(campaign=campaign).select_related("router"):
        key = (t.router_id, t.date)
        sites[t.router_id] = t.router.name if t.router else "Unknown site"
        grid[key][t.option_id] += t.count
    rows = []
    totals = defaultdict(int)
    for (router_id, day) in sorted(grid, key=lambda k: (k[1], sites[k[0]]), reverse=True):
        counts = grid[(router_id, day)]
        row = [sites[router_id], day.isoformat()]
        for o in options:
            row.append(_cell(counts.get(o.pk, 0), minimum))
            totals[o.pk] += counts.get(o.pk, 0)
        row.append(_cell(sum(counts.values()), minimum))
        rows.append(row)
    total_row = ["All sites", "All days"] + [_cell(totals[o.pk], minimum) for o in options]
    total_row.append(_cell(sum(totals.values()), minimum))
    return {"headers": ["Site", "Day"] + [o.text for o in options] + ["Total"],
            "rows": rows, "totals": total_row, "minimum": minimum}
