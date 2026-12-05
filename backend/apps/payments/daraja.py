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


def _password(timestamp: str) -> str:
    cfg = _cfg()
    return base64.b64encode(f"{cfg['SHORTCODE']}{cfg['PASSKEY']}{timestamp}".encode()).decode()


def _timestamp() -> str:
    return datetime.now(NAIROBI).strftime("%Y%m%d%H%M%S")


def callback_url() -> str:
    cfg = _cfg()
    return f"{cfg['CALLBACK_BASE_URL'].rstrip('/')}/mpesa/callback/{cfg['CALLBACK_TOKEN']}/"


def stk_push(phone: str, amount: int, description: str) -> dict:
    cfg = _cfg()
    ts = _timestamp()
    payload = {
        "BusinessShortCode": cfg["SHORTCODE"],
        "Password": _password(ts),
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
    ts = _timestamp()
    r = requests.post(
        f"{_base()}/mpesa/stkpushquery/v1/query",
        json={
            "BusinessShortCode": cfg["SHORTCODE"],
            "Password": _password(ts),
            "Timestamp": ts,
            "CheckoutRequestID": checkout_request_id,
        },
        headers={"Authorization": f"Bearer {access_token()}"},
        timeout=30,
    )
    return r.json() if r.content else {}
