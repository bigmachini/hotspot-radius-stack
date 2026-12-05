"""SMS receipts. Africa's Talking is wired up as an example; empty SMS_PROVIDER disables it."""
import logging

import requests
from django.conf import settings

log = logging.getLogger(__name__)


def send_sms(phone: str, message: str) -> bool:
    cfg = settings.SMS
    if not cfg["PROVIDER"]:
        log.info("SMS disabled. Would send to %s: %s", phone, message)
        return False
    if cfg["PROVIDER"] == "africastalking":
        host = "api.sandbox.africastalking.com" if cfg["USERNAME"] == "sandbox" else "api.africastalking.com"
        data = {"username": cfg["USERNAME"], "to": f"+{phone}", "message": message}
        if cfg["SENDER_ID"]:
            data["from"] = cfg["SENDER_ID"]
        r = requests.post(f"https://{host}/version1/messaging", data=data,
                          headers={"apiKey": cfg["API_KEY"], "Accept": "application/json"}, timeout=15)
        return r.status_code in (200, 201)
    raise ValueError(f"Unknown SMS provider {cfg['PROVIDER']}")
