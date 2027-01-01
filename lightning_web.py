"""A tiny read-only web page for the lightning node, like the other nodes have.

    GET /status   JSON, the same shape as the greenhouse and rain nodes:
                  {"node": "lightning-node", "fresh": true, "age_s": 12,
                   "metrics": {"sensor": "ok", "storm_active": false,
                               "strikes_today": 0, "last_strike": null,
                               "disturbers_last_hour": 0, "noise_last_hour": 0}}
    GET /         a small page for people (refreshes every minute)

It only READS the state file lightning-bluesky already writes once a minute
(/dev/shm/lightning-node.json, see node_mqtt.py), so it never touches the
sensor and can't disturb detection or Bluesky posting. It runs as its own
little service (ops/lightning-web.service). Nothing can be changed through it.

Only the home network, Tailscale and the Pi itself may ask; anyone else gets 403.
The broker address and WiFi name in the state file are never shown.

Settings (environment):
    LIGHTNING_WEB_PORT     default 5000
    LIGHTNING_WEB_BIND     default 0.0.0.0
    LIGHTNING_STATUS_FILE  default /dev/shm/lightning-node.json

Try it: python3 lightning_web.py   then   curl http://localhost:5000/status
"""
from __future__ import annotations

import html
import ipaddress
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

STATE_FILE = os.getenv("LIGHTNING_STATUS_FILE", "/dev/shm/lightning-node.json")
PORT = int(os.getenv("LIGHTNING_WEB_PORT", "5000"))
BIND = os.getenv("LIGHTNING_WEB_BIND", "0.0.0.0")
STALE_SECONDS = 180          # the service writes its state every 60 s
SHOWN = ("sensor", "storm_active", "strikes_today", "last_strike",
         "disturbers_last_hour", "noise_last_hour",
         # strike_check.py: strikes not counted, the weather check, self-tuning
         "suspect_today", "last_suspect", "weather_check", "tuning")
TAILSCALE = ipaddress.ip_network("100.64.0.0/10")


def allowed(addr: str) -> bool:
    """Home network, Tailscale or this Pi only."""
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_link_local:
        return True
    if ip.version == 4 and ip in TAILSCALE:
        return True
    return ip.is_private and not ip.is_global


def read_state(path: Optional[str] = None) -> Optional[dict]:
    try:
        with open(path or STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def status(now: Optional[float] = None, path: Optional[str] = None) -> dict:
    now = time.time() if now is None else now
    state = read_state(path)
    if state is None:
        return {"node": "lightning-node", "fresh": False, "age_s": None,
                "metrics": {}, "note": "the lightning service hasn't written its state yet"}
    try:
        age = max(0, int(now - float(state.get("ts", 0))))
    except (TypeError, ValueError):
        age = None
    metrics = {k: state.get(k) for k in SHOWN if k in state}
    return {"node": "lightning-node", "fresh": age is not None and age <= STALE_SECONDS,
            "age_s": age, "metrics": metrics}


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s ago"
    if seconds < 90 * 60:
        return f"{seconds // 60} min ago"
    if seconds < 36 * 3600:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} days ago"


def page(s: dict, now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    m = s.get("metrics") or {}
    rows = []
    if not s.get("fresh"):
        rows.append(("Service", "not running (no fresh state)" if s.get("age_s") is None
                     else f"last heard {_ago(s['age_s'])}"))
    rows.append(("Sensor", {"ok": "answering", "missing": "not answering (check the wires)"}
                 .get(m.get("sensor"), str(m.get("sensor", "?")))))
    rows.append(("Storm", "yes, strikes nearby" if m.get("storm_active") else "no"))
    rows.append(("Strikes today", str(m.get("strikes_today", 0))))
    last = m.get("last_strike")
    if isinstance(last, dict) and last.get("ts"):
        far = f", about {last['distance_mi']} mi away" if last.get("distance_mi") is not None else ""
        rows.append(("Last strike", f"{_ago(now - float(last['ts']))}{far}"))
    if m.get("suspect_today"):
        rows.append(("Not counted today", f"{m['suspect_today']} suspect strikes"))
        sus = m.get("last_suspect")
        if isinstance(sus, dict) and sus.get("ts"):
            rows.append(("Last one not counted",
                         f"{_ago(now - float(sus['ts']))}: {sus.get('reason') or 'suspect'}"))
    if m.get("weather_check"):
        rows.append(("Weather service", str(m["weather_check"])))
    rows.append(("Disturbers, last hour", str(m.get("disturbers_last_hour", 0))))
    rows.append(("Noise, last hour", str(m.get("noise_last_hour", 0))))
    tun = m.get("tuning")
    if isinstance(tun, dict) and "watchdog" in tun:
        rows.append(("Noise defenses", f"watchdog {tun['watchdog']}, spike reject "
                     f"{tun.get('spike_reject')}, noise floor {tun.get('noise_floor')}"
                     + (" (raised by self-tuning)" if tun.get("raised") else "")))
    body = "\n".join(f"<tr><th>{html.escape(a)}</th><td>{html.escape(b)}</td></tr>" for a, b in rows)
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta http-equiv="refresh" content="60">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lightning node</title>
<style>body{{font-family:system-ui,sans-serif;background:#111827;color:#e5e7eb;margin:2rem}}
h1{{color:#facc15}}th{{text-align:left;padding:.3rem 1.2rem .3rem 0;color:#9ca3af;font-weight:normal}}
td{{padding:.3rem 0}}footer{{margin-top:2rem;color:#6b7280;font-size:.85rem}}</style></head>
<body><h1>&#9889; Lightning node</h1><table>
{body}
</table><footer>Read-only. JSON at <a href="/status" style="color:#93c5fd">/status</a>.</footer></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "lightning-node"
    sys_version = ""

    def _send(self, code: int, kind: str, text: str) -> None:
        data = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self):  # noqa: N802 (http.server's name)
        if not allowed(self.client_address[0]):
            return self._send(403, "text/plain; charset=utf-8", "home network only\n")
        path = self.path.split("?", 1)[0]
        if path == "/status":
            return self._send(200, "application/json", json.dumps(status()))
        if path in ("/", "/index.html"):
            return self._send(200, "text/html; charset=utf-8", page(status()))
        return self._send(404, "text/plain; charset=utf-8", "not here\n")

    do_HEAD = do_GET

    def log_message(self, fmt, *args):   # quiet: no per-request lines in the journal
        pass


def main() -> None:
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"Lightning web page on port {PORT} (read-only)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
