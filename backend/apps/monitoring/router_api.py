"""Reading a MikroTik over its REST interface (RouterOS 7), through the WireGuard tunnel.

The REST login only needs to read. If it isn't set up, or the REST call fails, the router is still
counted as reachable when its WinBox port answers.
"""
import re
import socket
from dataclasses import dataclass, field

import requests
from django.conf import settings

UPTIME_PART = re.compile(r"(\d+)([wdhms])")
UPTIME_SECONDS = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_uptime(text: str) -> int | None:
    """RouterOS uptime like "1w2d3h4m5s" in seconds."""
    parts = UPTIME_PART.findall(text or "")
    return sum(int(n) * UPTIME_SECONDS[unit] for n, unit in parts) if parts else None


def _int(value):
    try:
        return int(str(value).rstrip("%"))
    except (TypeError, ValueError):
        return None


@dataclass
class Reading:
    reachable: bool = False
    error: str = ""
    values: dict = field(default_factory=dict)


def _port_open(host: str, port: int, timeout: float = 4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def read_identity(router) -> str | None:
    """The router's /system identity over REST, or None when the REST login isn't set up or fails."""
    cfg = settings.MONITOR
    if not (cfg["ROUTER_USER"] and cfg["ROUTER_PASSWORD"]):
        return None
    try:
        r = requests.get(f"http://{router.tunnel_ip}:{cfg['ROUTER_PORT']}/rest/system/identity",
                         auth=(cfg["ROUTER_USER"], cfg["ROUTER_PASSWORD"]), timeout=(4, 10))
        r.raise_for_status()
        return str(r.json().get("name", "")) or None
    except (requests.RequestException, ValueError, AttributeError):
        return None


def read_router(router) -> Reading:
    cfg = settings.MONITOR
    host = router.tunnel_ip
    if not (cfg["ROUTER_USER"] and cfg["ROUTER_PASSWORD"]):
        reachable = _port_open(host, cfg["WINBOX_PORT"])
        return Reading(reachable, "" if reachable else "No answer on the VPN", {})

    session = requests.Session()
    session.auth = (cfg["ROUTER_USER"], cfg["ROUTER_PASSWORD"])
    base = f"http://{host}:{cfg['ROUTER_PORT']}/rest"

    def get(path):
        r = session.get(f"{base}/{path}", timeout=(4, 10))
        r.raise_for_status()
        return r.json()

    def post(path, body, timeout=(4, 10)):
        r = session.post(f"{base}/{path}", json=body, timeout=timeout)
        r.raise_for_status()
        return r.json()

    try:
        res = get("system/resource")
    except requests.RequestException as exc:
        reachable = _port_open(host, cfg["WINBOX_PORT"])
        status = getattr(getattr(exc, "response", None), "status_code", None)
        error = f"REST refused the login (HTTP {status})" if status in (401, 403) else f"REST failed: {type(exc).__name__}"
        return Reading(reachable, error if reachable else "No answer on the VPN", {})

    values = {"uptime_seconds": parse_uptime(res.get("uptime")), "cpu_load": _int(res.get("cpu-load")),
              "free_memory": _int(res.get("free-memory")), "total_memory": _int(res.get("total-memory")),
              "version": str(res.get("version", ""))[:40]}
    problems = []

    def part(name, fn):  # one failing part must not lose the rest
        try:
            fn()
        except (requests.RequestException, ValueError, TypeError, KeyError, IndexError) as exc:
            problems.append(f"{name}: {type(exc).__name__}")

    def ports():
        values["ports"] = {i["name"]: str(i.get("running")) == "true"
                           for i in get("interface") if str(i.get("type", "ether")).startswith("ether")}

    def hotspot():
        values["active_users"] = len(get("ip/hotspot/active"))
        values["unpaid_devices"] = sum(1 for h in get("ip/hotspot/host") if str(h.get("authorized")) != "true")

    def ping():
        rows = post("ping", {"address": cfg["PING_HOST"], "count": "5"}, timeout=(4, 20))
        last = rows[-1]
        loss = _int(last.get("packet-loss"))
        if loss is None:
            sent, received = _int(last.get("sent")), _int(last.get("received"))
            loss = round(100 * (sent - received) / sent) if sent else None
        values["internet_loss"] = loss

    def radius():
        row = post("radius/monitor", {"numbers": "0", "once": ""})[0]
        values["radius_timeouts"] = _int(row.get("timeouts"))
        values["radius_rejects"] = _int(row.get("rejects"))

    for name, fn in (("ports", ports), ("hotspot", hotspot), ("ping", ping), ("radius", radius)):
        part(name, fn)
    return Reading(True, "; ".join(problems)[:255], values)
