"""SMS receipts through BongaSMS or Africa's Talking; empty SMS_PROVIDER disables it.

Messages contain the customer's PIN, so never log or store the text. Never log a request
exception's text either: the delivery report URL carries the API key.
"""
import logging
import re
from dataclasses import dataclass

import requests
from django.conf import settings
from urllib3.exceptions import NewConnectionError

log = logging.getLogger(__name__)

BONGA_OK = "222"  # 666 is an error, also sent with HTTP 200
# BongaSMS documents "unique_id"; the others are guesses in case the live reply differs.
BONGA_ID_KEYS = ("unique_id", "uniqueId", "uniqueID", "message_id", "messageId")

# BongaSMS doesn't document its delivery_status values. These are the usual ones, compared
# as lower-case letters only; anything else counts as not final yet.
DELIVERED = {"delivered", "deliveredtoterminal", "delivrd"}
UNDELIVERED = {"undelivered", "undeliverable", "undeliv", "notdelivered", "deliveryimpossible", "failed",
               "deliveryfailed", "rejected", "rejectd", "expired", "absentsubscriber", "senderidblocked"}


@dataclass
class SendResult:
    ok: bool
    unique_id: str = ""
    error: str = ""


class SmsError(Exception):
    """The provider answered, but not with a usable result."""


def never_connected(exc: Exception) -> bool:
    """True only if the request can't have reached the provider, so sending again can't double up."""
    if isinstance(exc, requests.ConnectTimeout):
        return True
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    return isinstance(exc, requests.ConnectionError) and isinstance(reason, NewConnectionError)


def send_sms(phone: str, message: str) -> SendResult:
    """ok means the provider accepted the message. Raises requests.RequestException on network errors."""
    cfg = settings.SMS
    if not cfg["PROVIDER"]:
        log.info("SMS disabled. Nothing sent to %s", phone)
        return SendResult(False, error="SMS is switched off")
    if cfg["PROVIDER"] == "bongasms":
        return _send_bonga(phone, message)
    if cfg["PROVIDER"] == "africastalking":
        host = "api.sandbox.africastalking.com" if cfg["USERNAME"] == "sandbox" else "api.africastalking.com"
        data = {"username": cfg["USERNAME"], "to": f"+{phone}", "message": message}
        if cfg["SENDER_ID"]:
            data["from"] = cfg["SENDER_ID"]
        r = requests.post(f"https://{host}/version1/messaging", data=data,
                          headers={"apiKey": cfg["API_KEY"], "Accept": "application/json"}, timeout=15)
        ok = r.status_code in (200, 201)
        return SendResult(ok, error="" if ok else f"HTTP {r.status_code}")
    return SendResult(False, error=f"Unknown SMS_PROVIDER {cfg['PROVIDER']}")


def _safe(text: str) -> str:
    """A provider's error text without our keys or a PIN, in case it quotes the request."""
    for private in (settings.BONGA["KEY"], settings.BONGA["SECRET"]):
        if private:
            text = text.replace(private, "***")
    return re.sub(r"(PIN\W{0,3})\d{4,6}", r"\1****", " ".join(text.split()))[:200]


def _bonga_reply(r) -> dict:
    """The reply as a dict if its status is 222, else SmsError."""
    try:
        body = r.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise SmsError(f"Unexpected reply (HTTP {r.status_code}): {_safe(r.text) or 'empty'}")
    if str(body.get("status")).strip() != BONGA_OK:
        # Their own errors use status_message. When their server crashes it's name, message and code instead.
        reason = (body.get("status_message") or body.get("status_description")
                  or " / ".join(str(body[k]) for k in ("name", "message", "code") if body.get(k)))
        raise SmsError(f"{body.get('status')}: {_safe(str(reason)) or 'no reason given'}")
    return body


def _send_bonga(phone: str, message: str) -> SendResult:
    cfg = settings.BONGA
    if not (cfg["CLIENT_ID"] and cfg["KEY"] and cfg["SECRET"]):
        return SendResult(False, error="BONGA_CLIENT_ID, BONGA_KEY or BONGA_SECRET is not set")
    if not cfg["SEND_URL"].startswith("https://"):  # it carries the API secret and the PIN
        return SendResult(False, error="BONGA_SEND_URL must be https")
    fields = {"apiClientID": cfg["CLIENT_ID"], "key": cfg["KEY"], "secret": cfg["SECRET"],
              "txtMessage": message, "MSISDN": phone, "serviceID": cfg["SERVICE_ID"]}
    # (None, value) makes requests send plain multipart/form-data fields, as their docs ask.
    # A redirect would turn the POST into a GET, so don't follow one.
    r = requests.post(cfg["SEND_URL"], files={k: (None, v) for k, v in fields.items()},
                      timeout=(10, 30), allow_redirects=False)  # their server can take over 15 s
    try:
        body = _bonga_reply(r)
    except SmsError as exc:
        return SendResult(False, error=str(exc))
    unique_id = next((str(body[k]) for k in BONGA_ID_KEYS if body.get(k)), "")
    if not unique_id:
        log.warning("BongaSMS accepted a message without a known id field; reply fields: %s", sorted(body))
    return SendResult(True, unique_id=unique_id)


def fetch_delivery(unique_id: str) -> tuple[str, str]:
    """(delivery_status, delivery_status_desc) from BongaSMS. Raises SmsError or requests.RequestException."""
    cfg = settings.BONGA
    if not cfg["DELIVERY_URL"].startswith("https://"):
        raise SmsError("BONGA_DELIVERY_URL must be https")
    r = requests.get(cfg["DELIVERY_URL"], timeout=10, allow_redirects=False,
                     params={"apiClientID": cfg["CLIENT_ID"], "key": cfg["KEY"], "unique_id": unique_id})
    body = _bonga_reply(r)
    return str(body.get("delivery_status") or ""), str(body.get("delivery_status_desc") or "")


def delivery_outcome(delivery_status: str) -> bool | None:
    """True delivered, False undelivered, None not final (or a word we don't know)."""
    word = re.sub(r"[^a-z]", "", delivery_status.lower())
    if word in DELIVERED:
        return True
    return False if word in UNDELIVERED else None
