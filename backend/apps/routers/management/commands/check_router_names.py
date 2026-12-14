from django.core.management.base import BaseCommand

from apps.monitoring.router_api import read_identity
from apps.routers.services import router_name_report


class Command(BaseCommand):
    help = ("Check that each active router's name in the admin matches the name its hotspot sends. "
            "Run before setting PORTAL_REQUIRE_HOTSPOT=true: a router that fails would block its customers from buying.")

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=30, help="How far back to look at payments (default 30)")
        parser.add_argument("--no-rest", action="store_true", help="Don't read /system identity from the routers")

    def handle(self, *args, days, no_rest, **options):
        rows = router_name_report(days=days, read_identity=None if no_rest else read_identity)
        problems = 0
        for row in rows:
            r = row["router"]
            bad = row["identity_matches"] is False or (row["unmatched"] and not row["matched"])
            unsure = row["identity"] is None and not row["matched"]
            line = (f"{r.name} ({r.tunnel_ip}): identity on router: {row['identity'] or 'not read'}; "
                    f"last {days} days: {row['matched']} sales matched, {row['unmatched']} bought there without a match")
            if bad:
                problems += 1
                self.stdout.write(self.style.ERROR(f"FIX  {line}"))
            elif unsure:
                self.stdout.write(self.style.WARNING(f"??   {line}"))
            else:
                self.stdout.write(self.style.SUCCESS(f"OK   {line}"))
        if problems:
            self.stdout.write(self.style.ERROR(
                f"{problems} router(s) to fix: make the admin name match the router's /system identity "
                "(or the other way round) before turning on PORTAL_REQUIRE_HOTSPOT."))
        else:
            self.stdout.write("No mismatches found. Routers marked ?? have no sales or readable identity yet: check them by hand.")
