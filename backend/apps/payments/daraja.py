"""Minimal Safaricom Daraja client: OAuth token, STK push, STK query.

Check field names against the current Daraja docs before going live:
https://developer.safaricom.co.ke/
"""
import base64
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.core.cache import cache

log = logging.getLogger(__name__)
NAIROBI = ZoneInfo("Africa/Nairobi")
BASE_URLS = {
    "sandbox": "https://sandbox.safaricom.co.ke",
    "production": "https://api.safaricom.co.ke",
}


class DarajaError(Exception):
    pass


def _cfg():
    return settings.MPESA


def _base() -> str:
    return BASE_URLS[_cfg()["ENV"]]


def access_token() -> str:
    token = cache.get("daraja_token")
    if token:
        return token
    cfg = _cfg()
    r = requests.get(
        f"{_base()}/oauth/v1/generate",
        params={"grant_type": "client_credentials"},
        auth=(cfg["CONSUMER_KEY"], cfg["CONSUMER_SECRET"]),
        timeout=15,
    )
    if r.status_code != 200:
        raise DarajaError(f"OAuth failed: {r.status_code} {r.text[:200]}")
    data = r.json()
    token = data["access_token"]
    cache.set("daraja_token", token, int(data.get("expires_in", 3599)) - 60)
    return token


def get_password(business_short_code: str, pass_key: str):
    """Daraja STK password: base64(shortcode + passkey + timestamp).

    Returns (password, timestamp), or None if it fails. The timestamp is Nairobi
    time, as Daraja expects, whatever the container's own time zone is.
    """
    try:
        timestamp = datetime.now(NAIROBI).strftime("%Y%m%d%H%M%S")
        data_to_encode = business_short_code + pass_key + timestamp
        decode_password = base64.b64encode(data_to_encode.encode()).decode("utf-8")
        return decode_password, timestamp
    except Exception as ex:
        log.exception(ex)
        log.error("get_password Ex", extra={"error": str(ex)})


def _password_and_timestamp() -> tuple[str, str]:
    cfg = _cfg()
    result = get_password(str(cfg["SHORTCODE"]), str(cfg["PASSKEY"]))
    if result is None:
        raise DarajaError("Could not build the Daraja password (check MPESA_SHORTCODE and MPESA_PASSKEY)")
    return result


def callback_url() -> str:
    cfg = _cfg()
    return f"{cfg['CALLBACK_BASE_URL'].rstrip('/')}/mpesa/callback/{cfg['CALLBACK_TOKEN']}/"


def stk_push(phone: str, amount: int, description: str) -> dict:
    cfg = _cfg()
    password, ts = _password_and_timestamp()
    payload = {
        "BusinessShortCode": cfg["SHORTCODE"],
        "Password": password,
        "Timestamp": ts,
        "TransactionType": cfg["TRANSACTION_TYPE"],
        "Amount": int(amount),
        "PartyA": phone,
        "PartyB": cfg["PARTY_B"],
        "PhoneNumber": phone,
        "CallBackURL": callback_url(),
        "AccountReference": cfg["ACCOUNT_REFERENCE"][:12],
        "TransactionDesc": description[:13],
    }
    r = requests.post(
        f"{_base()}/mpesa/stkpush/v1/processrequest",
        json=payload,
        headers={"Authorization": f"Bearer {access_token()}"},
        timeout=30,
    )
    data = r.json() if r.content else {}
    if r.status_code != 200 or str(data.get("ResponseCode")) != "0":
        raise DarajaError(data.get("errorMessage") or data.get("ResponseDescription") or r.text[:200])
    return data  # MerchantRequestID, CheckoutRequestID, CustomerMessage, ...


def stk_query(checkout_request_id: str) -> dict:
    cfg = _cfg()
    password, ts = _password_and_timestamp()
    r = requests.post(
        f"{_base()}/mpesa/stkpushquery/v1/query",
        json={
            "BusinessShortCode": cfg["SHORTCODE"],
            "Password": password,
            "Timestamp": ts,
            "CheckoutRequestID": checkout_request_id,
        },
        headers={"Authorization": f"Bearer {access_token()}"},
        timeout=30,
    )
    return r.json() if r.content else {}
