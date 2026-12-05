"""Send RFC 5176 Disconnect / CoA requests to MikroTik routers over WireGuard.

The router needs:  /radius incoming set accept=yes port=3799
"""
import logging
from pathlib import Path

from django.conf import settings
from pyrad.client import Client, Timeout
from pyrad.dictionary import Dictionary
from pyrad.packet import CoAACK, CoARequest, DisconnectACK, DisconnectRequest

log = logging.getLogger(__name__)
DICTIONARY = Path(__file__).with_name("dictionary")


def _client(nas_ip: str) -> Client:
    c = Client(server=nas_ip, secret=settings.RADIUS_SECRET.encode(),
               dict=Dictionary(str(DICTIONARY)), coaport=settings.RADIUS_COA_PORT)
    c.timeout = 3
    c.retries = 2
    return c


def disconnect(nas_ip: str, username: str, framed_ip: str | None = None) -> bool:
    client = _client(nas_ip)
    req = client.CreateCoAPacket(code=DisconnectRequest)
    req["User-Name"] = username
    if framed_ip:
        req["Framed-IP-Address"] = framed_ip
    try:
        reply = client.SendPacket(req)
    except Timeout:
        log.warning("Disconnect timeout: %s on %s", username, nas_ip)
        return False
    ok = reply.code == DisconnectACK
    log.info("Disconnect %s on %s: %s", username, nas_ip, "ACK" if ok else "NAK")
    return ok


def change_rate(nas_ip: str, username: str, rate_limit: str) -> bool:
    client = _client(nas_ip)
    req = client.CreateCoAPacket(code=CoARequest)
    req["User-Name"] = username
    req["Mikrotik-Rate-Limit"] = rate_limit
    try:
        reply = client.SendPacket(req)
    except Timeout:
        log.warning("CoA timeout: %s on %s", username, nas_ip)
        return False
    return reply.code == CoAACK


def disconnect_everywhere(username: str) -> int:
    """Disconnect every open session for a user, on whichever router it is on."""
    from .services import open_sessions

    count = 0
    for s in open_sessions(username):
        if disconnect(s.nasipaddress, username, s.framedipaddress):
            count += 1
    return count
