from django.core.management.base import BaseCommand

from apps.routers.services import fill_missing_routers


class Command(BaseCommand):
    help = "Fill in the router on past packages and payments that have none, from RADIUS sessions. Safe to repeat."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Show what would change without saving it")

    def handle(self, *args, dry_run, **options):
        result = fill_missing_routers(dry_run=dry_run)
        self.stdout.write(f"{'Would fill' if dry_run else 'Filled'}: {sum(result['filled'].values())}")
        for name, count in result["filled"].most_common():
            self.stdout.write(f"  {name}: {count}")
        if result["no_session"]:
            self.stdout.write(f"Left blank, the customer never logged in to the WiFi: {result['no_session']}")
        for address, count in result["unknown_ips"].most_common():
            self.stdout.write(self.style.WARNING(
                f"Left blank, no router in the admin has tunnel IP {address}: {count}. "
                "Set it under Routers, then run this again."))
