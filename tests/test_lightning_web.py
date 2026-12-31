"""Tests for lightning_web.py (the read-only /status page). Plain Python.
Run: python3 tests/test_lightning_web.py"""
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import lightning_web as web  # noqa: E402

STATE = {"sensor": "ok", "storm_active": True, "strikes_today": 3,
         "last_strike": {"ts": 0, "distance_km": 8, "distance_mi": 5.0, "energy": 1200},
         "disturbers_last_hour": 1, "noise_last_hour": 0, "node_id": "x",
         "mqtt": {"linked": True, "via": "lan", "broker": "192.168.1.x", "chatty_wifi": "HomeWiFi"}}


def _state_file(ts):
    p = os.path.join(tempfile.mkdtemp(), "state.json")
    with open(p, "w") as f:
        json.dump(dict(STATE, ts=ts), f)
    return p


def test_status_shape_and_no_network_details():
    now = 1_000_000
    s = web.status(now=now, path=_state_file(now - 30))
    assert s["node"] == "lightning-node" and s["fresh"] and s["age_s"] == 30
    assert s["metrics"]["strikes_today"] == 3 and s["metrics"]["sensor"] == "ok"
    text = json.dumps(s)
    assert "mqtt" not in text and "broker" not in text and "HomeWiFi" not in text


def test_stale_or_missing_state():
    now = 1_000_000
    assert not web.status(now=now, path=_state_file(now - 600))["fresh"]
    s = web.status(now=now, path="/nonexistent/state.json")
    assert s["fresh"] is False and s["metrics"] == {}
    assert "not running" in web.page(s, now=now)


def test_page_reads_well():
    now = 1_000_000
    STATE["last_strike"]["ts"] = now - 300
    p = web.page(web.status(now=now, path=_state_file(now)), now=now)
    assert "Strikes today" in p and "5 min ago, about 5.0 mi away" in p and "answering" in p


def test_who_may_ask():
    for ok in ("127.0.0.1", "192.168.1.20", "10.0.0.5", "100.101.102.103", "::1",
               "::ffff:192.168.1.20", "fd7a:115c:a1e0::1"):
        assert web.allowed(ok), ok
    for no in ("8.8.8.8", "2001:4860:4860::8888", "garbage", "::ffff:8.8.8.8"):
        assert not web.allowed(no), no


def test_server_answers_and_is_read_only():
    web.STATE_FILE = _state_file(time.time())
    server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=5) as r:
            body = json.loads(r.read())
        assert body["metrics"]["strikes_today"] == 3
        req = urllib.request.Request(f"http://127.0.0.1:{port}/status", data=b"x", method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("POST should not work")
        except urllib.error.HTTPError as e:
            assert e.code == 501
    finally:
        server.shutdown()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
