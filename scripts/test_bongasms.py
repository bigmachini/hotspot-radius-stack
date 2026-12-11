#!/usr/bin/env python3
"""Check BongaSMS on its own, without the Kredoh WiFi app. Needs only Python 3.

    python3 scripts/test_bongasms.py 0712345678

1. Sends a request with a fake key. Nothing is sent; BongaSMS should answer 666.
2. Sends ONE real SMS with your key (it costs a credit).

The client ID, key and secret come from BONGA_CLIENT_ID, BONGA_KEY and BONGA_SECRET if they
are set. Otherwise it asks for them; the key and secret stay hidden. It never prints or saves them.
"""
import argparse
import getpass
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Plain http: the key and secret travel unencrypted. --url tries another address.
URL = "http://167.172.14.50:4002/v1/send-sms"


def phone_number(text):
    digits = re.sub(r"\D", "", text)
    match = re.fullmatch(r"(?:254|0)?([17]\d{8})", digits)
    if not match:
        raise argparse.ArgumentTypeError("enter a number like 0712345678")
    return "254" + match[1]


def post(url, fields):
    """Returns (status, reply text). The status is BongaSMS's own (222, 666, 500) if it gave one."""
    start = time.time()
    request = urllib.request.Request(url, urllib.parse.urlencode(fields).encode(),
                                     {"User-Agent": "bongasms-test"})
    try:
        with urllib.request.urlopen(request, timeout=40) as reply:
            http, text = reply.status, reply.read().decode(errors="replace")
    except urllib.error.HTTPError as exc:
        http, text = exc.code, exc.read().decode(errors="replace")
    except OSError as exc:  # no connection, timeout, certificate problem
        print(f"   No answer: {getattr(exc, 'reason', None) or exc}")
        return None
    for name in ("key", "secret"):
        text = text.replace(fields[name], "***")
    print(f"   HTTP {http} in {time.time() - start:.1f} s: {text[:500].strip() or '(empty reply)'}")
    try:
        return str(json.loads(text)["status"])
    except (ValueError, KeyError, TypeError):
        return str(http)


def main():
    parser = argparse.ArgumentParser(description="Check BongaSMS without the Kredoh WiFi app.")
    parser.add_argument("phone", type=phone_number, help="your own number, e.g. 0712345678")
    parser.add_argument("--service-id", default=os.environ.get("BONGA_SERVICE_ID") or "4889")
    parser.add_argument("--url", default=URL, help="BongaSMS send address (default: %(default)s)")
    parser.add_argument("--message", default="Kredoh WiFi: this is a test message.")
    parser.add_argument("--check-only", action="store_true", help="only step 1: no real key, no SMS")
    args = parser.parse_args()

    client_id = os.environ.get("BONGA_CLIENT_ID") or input("Client ID: ").strip()
    fields = {"apiClientID": client_id, "key": "fake-key", "secret": "fake-secret",
              "txtMessage": args.message, "MSISDN": args.phone, "serviceID": args.service_id}
    print(f"\n{args.url}\nClient {client_id}, service ID {args.service_id}, to {args.phone}")

    print("\n1. Fake key (sends nothing)")
    fake = post(args.url, fields)
    if fake != "666":
        print("\nRESULT: BongaSMS didn't give its normal refusal (666), so the problem is the connection or "
              "their system, not your key.")
        return 1
    print("   Good: BongaSMS is reachable and refuses a wrong key.")
    if args.check_only:
        return 0

    fields["key"] = os.environ.get("BONGA_KEY") or getpass.getpass("\nKey (hidden): ").strip()
    fields["secret"] = os.environ.get("BONGA_SECRET") or getpass.getpass("Secret (hidden): ").strip()
    if not (fields["key"] and fields["secret"]):
        print("\nRESULT: no key or secret given, so no SMS was sent.")
        return 1
    print("\n2. Your key (one real SMS)")
    real = post(args.url, fields)
    if real == "222":
        print("\nRESULT: accepted. Check that the SMS arrives.")
        return 0
    if real == "666":
        print("\nRESULT: BongaSMS refused it. Its reason is in the reply above.")
    elif real is None:
        print("\nRESULT: no answer. The SMS may still have been sent, so check your phone before trying again.")
    else:
        print("\nRESULT: BongaSMS refuses a fake key properly but fails with yours. The fault is on their side: "
              "send them this output.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
