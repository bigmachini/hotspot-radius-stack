import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.test.utils import override_settings

from apps.customers.phone import normalize_msisdn
from apps.payments.sms import send_sms


class Command(BaseCommand):
    help = "Send one real SMS (it costs a credit) to check the SMS settings, and print the provider's answer."

    def add_arguments(self, parser):
        parser.add_argument("phone", help="Your own number, e.g. 0712345678")
        parser.add_argument("--service-id", help="Try this BongaSMS service ID instead of BONGA_SERVICE_ID")

    def handle(self, *args, phone, service_id, **options):
        msisdn = normalize_msisdn(phone)
        if not msisdn:
            raise CommandError("Enter a phone number like 0712345678")
        bonga = {**settings.BONGA, "SERVICE_ID": service_id or settings.BONGA["SERVICE_ID"]}
        if settings.SMS["PROVIDER"] == "bongasms":
            self.stdout.write(f"BongaSMS, service ID {bonga['SERVICE_ID']}")
        try:
            with override_settings(BONGA=bonga):
                result = send_sms(msisdn, "Kredoh WiFi: this is a test message.")
        except requests.RequestException as exc:
            raise CommandError(f"No answer from the SMS provider: {type(exc).__name__}")
        if not result.ok:
            raise CommandError(f"Not sent. {result.error}")
        self.stdout.write(self.style.SUCCESS(f"Accepted (message ID {result.unique_id or 'not given'}). "
                                             "Check that it arrives."))
