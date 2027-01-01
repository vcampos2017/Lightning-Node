"""Tests for strike_check.py (is that strike real? + self-tuning) and a
simulated run of lightning_bluesky.py's sensor loop with a fake AS3935.
Plain Python, no network, no Pi. Run: python3 tests/test_strike_check.py"""
import json
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
import strike_check as sc  # noqa: E402
import as3935_tune  # noqa: E402

PT = "https://api.weather.gov/points/"


def fake_nws(alerts=(), hourly=("Sunny",), station=None):
    calls = []

    def fetch(url):
        calls.append(url)
        if url.startswith(PT):
            return {"properties": {"forecastHourly": "H", "observationStations": "S"}}
        if url == "S":
            return {"features": [{"properties": {"stationIdentifier": "KXYZ"}}]}
        if "alerts/active" in url:
            return {"features": [{"properties": {"event": e}} for e in alerts]}
        if url == "H":
            return {"properties": {"periods": [{"shortForecast": t, "detailedForecast": ""}
                                               for t in hourly]}}
        if url.endswith("/observations/latest"):
            if station is None:
                raise OSError("station down")
            return {"properties": station}
        raise AssertionError(url)
    fetch.calls = calls
    return fetch


def weather(fetch, lat=10.0, lon=-20.0, clock=None):
    return sc.Weather(lat, lon, fetch=fetch, clock=clock or (lambda: 1000.0))


def test_quiet_day_means_suspect():
    w = weather(fake_nws(hourly=("Sunny", "Mostly Clear", "Clear")))
    ok, why = w.check()
    assert ok is False and "no storms" in why
    counts, reason = sc.judge(w.plausible(), disturbers_10min=0, enabled=True)
    assert not counts and "no storms" in reason


def test_thunder_in_forecast_alert_or_station_counts():
    for kw in (dict(hourly=("Sunny", "Chance Showers And Thunderstorms")),
               dict(alerts=("Severe Thunderstorm Warning",)),
               dict(station={"textDescription": "Thunderstorms and Rain"}),
               dict(station={"textDescription": "Rain", "rawMessage": "KXYZ 012151Z 18010KT 5SM VCTS RA"})):
        w = weather(fake_nws(**kw))
        ok, why = w.check()
        assert ok is True and "storms likely" in why, (kw, why)
        assert sc.judge((ok, why), disturbers_10min=50, enabled=True)[0]  # noise can't veto a real storm


def test_forecast_only_looks_a_few_hours_ahead():
    w = weather(fake_nws(hourly=("Sunny", "Sunny", "Sunny", "Thunderstorms")))
    assert w.check()[0] is False


def test_metar_parsing():
    assert sc.metar_thunder("KXYZ 012151Z 18010KT 10SM -TSRA BKN030CB")
    assert sc.metar_thunder("KXYZ 012151Z 18010KT 10SM TS")
    assert not sc.metar_thunder("KXYZ 012151Z 18010KT 10SM CLR 20/10 A3000 RMK AO2 TSNO")
    assert not sc.metar_thunder("KXYZ 012151Z 18010KT 10SM RA OVC010")
    assert not sc.metar_thunder("")


def test_no_location_or_offline_falls_back_to_noise_rule():
    w = sc.Weather(None, None, fetch=fake_nws())
    assert w.plausible()[0] is None and not w.configured
    assert sc.judge(w.plausible(), 34, enabled=True, noisy=10) == (
        False, "lots of electrical noise nearby (34 disturbers in 10 min)")
    assert sc.judge(w.plausible(), 2, enabled=True, noisy=10)[0]

    def down(url):
        raise OSError("offline")
    w = weather(down)
    assert w.check()[0] is None and "unreachable" in w.plausible()[1]


def test_old_answer_goes_stale():
    t = [1000.0]
    w = weather(fake_nws(hourly=("Thunderstorms",)), clock=lambda: t[0])
    assert w.check()[0] is True
    t[0] += 1700
    assert w.plausible()[0] is True
    t[0] += 200
    assert w.plausible()[0] is None


def test_point_lookup_is_cached():
    f = fake_nws()
    w = weather(f)
    w.check()
    w.check()
    assert sum(1 for u in f.calls if u.startswith(PT)) == 1


def test_check_off_counts_everything():
    assert sc.judge((False, "no storms"), 500, enabled=False)[0]


def test_autotune_raises_then_waits_and_caps():
    path = os.path.join(tempfile.mkdtemp(), "tuning.json")
    t = sc.AutoTune(3, 3, 1, max_level=5, path=path)
    now = 10_000_000.0
    assert t.step(now, disturbers_30m=5, noise_30m=0, suspects_30m=0, storms_likely=False) is None
    msg = t.step(now, 103, 0, 0, False)
    assert msg and t.levels == {"watchdog": 4, "spike_reject": 4, "noise_floor": 1}
    assert t.step(now + 60, 103, 0, 0, False) is None          # 30 min between steps
    t.step(now + 1800, 103, 0, 0, False)
    t.step(now + 3600, 103, 0, 0, False)
    t.step(now + 5400, 103, 0, 0, False)
    assert t.levels["watchdog"] == 5 and t.levels["spike_reject"] == 5   # capped
    # restart keeps it
    t2 = sc.AutoTune(3, 3, 1, max_level=5, path=path)
    assert t2.levels["watchdog"] == 5 and t2.summary()["raised"]


def test_autotune_suspects_noise_and_storms():
    t = sc.AutoTune(3, 3, 1, path=None)
    assert t.step(1e7, 0, 0, 3, False) and t.levels["watchdog"] == 4     # 3 suspect strikes
    assert t.step(1e7 + 1800, 0, 6, 0, False) and t.levels["noise_floor"] == 2
    t3 = sc.AutoTune(3, 3, 1, path=None)
    assert t3.step(1e7, 300, 0, 0, storms_likely=True) is None           # real storm: hands off
    off = sc.AutoTune(3, 3, 1, path=None, enabled=False)
    assert off.step(1e7, 300, 9, 9, False) is None and off.levels["watchdog"] == 3


def test_autotune_steps_down_after_a_quiet_week():
    t = sc.AutoTune(3, 3, 1, path=None)
    t.step(1e7, 100, 0, 0, False)
    assert t.levels["watchdog"] == 4
    assert t.step(1e7 + 6 * 86400, 0, 0, 0, False) is None
    assert "down" in t.step(1e7 + 7 * 86400 + 60, 0, 0, 0, False)
    assert t.levels == t.base


def test_tuner_picks_closest_and_saves_env():
    freqs = {c: 440_000 + c * 8_000 for c in range(16)}   # 440..560 kHz
    cap, hz, ok = as3935_tune.best_cap(freqs)
    assert cap == 7 or cap == 8
    assert ok
    assert as3935_tune.best_cap({c: 0 for c in range(16)})[0] is None
    assert not as3935_tune.best_cap({0: 300_000})[2]
    env = os.path.join(tempfile.mkdtemp(), "env")
    with open(env, "w") as f:
        f.write("NOAA_LAT=00.00\nAS3935_TUN_CAP=1\n# note\n")
    as3935_tune.save_env(9, env)
    text = open(env).read()
    assert "AS3935_TUN_CAP=9" in text and "AS3935_TUN_CAP=1\n" not in text and "NOAA_LAT=00.00" in text


# ---------- the real sensor loop, with a fake chip ----------

class FakeChip:
    """Plays a script of interrupt reasons, then stops the loop."""

    def __init__(self, script, distance=1):
        self.script = list(script)
        self.distance = distance
        self.registers = [0] * 9
        self.i2cbus = types.SimpleNamespace(close=lambda: None)
        self.writes = []

    def get_interrupt(self):
        if not self.script:
            raise KeyboardInterrupt
        return self.script.pop(0)

    def get_distance(self):
        return self.distance

    def get_energy(self):
        return 157557

    def read_data(self):
        pass

    def set_byte(self, reg, val):
        self.writes.append((reg, val))

    def set_noise_floor(self, v):
        self.writes.append(("nf", v))


def _load_node(tmp):
    """Import lightning_bluesky with stand-ins for the Pi-only libraries."""
    home = os.path.join(tmp, "home")
    os.makedirs(home)
    with open(os.path.join(home, ".bluesky_credentials.ini"), "w") as f:
        f.write("[bluesky]\nhandle = test.example\napp_password = x\n[app]\ndry_run = true\n")
    os.environ.update(HOME=home, LIGHTNING_MQTT="0", NOAA_LAT="", NOAA_LON="",
                      AS3935_TUNING_FILE=os.path.join(tmp, "tuning.json"),
                      LIGHTNING_STATUS_FILE="")
    rpi = types.ModuleType("RPi")
    gpio = types.ModuleType("RPi.GPIO")
    gpio.BCM = 11
    gpio.setmode = lambda *a, **k: None
    rpi.GPIO = gpio
    lib = types.ModuleType("RPi_AS3935")

    class Base:
        def __init__(self, address, bus):
            raise OSError("no sensor in tests")
    lib.RPi_AS3935 = Base
    sys.modules.update({"RPi": rpi, "RPi.GPIO": gpio, "RPi_AS3935": lib})
    sys.modules.pop("RPi_AS3935.RPi_AS3935", None)
    os.chdir(tmp)
    import importlib
    if "lightning_bluesky" in sys.modules:
        return importlib.reload(sys.modules["lightning_bluesky"])
    import lightning_bluesky
    return lightning_bluesky


def _run(node, chip, weather=(None, "no weather check")):
    node.sensor = chip
    node.WEATHER.plausible = lambda: weather
    node.WEATHER.start = lambda: None
    node.noaa_storm_plausible = lambda: weather
    node.time.sleep = lambda s: None
    node.publish = lambda *a, **k: None
    node.main_loop()


def test_sensor_loop_rejects_noise_strikes_and_counts_real_ones():
    tmp = tempfile.mkdtemp()
    node = _load_node(tmp)
    # 12 disturbers then a "strike" at 1 km, no weather service: suspect
    _run(node, FakeChip([4] * 12 + [8]))
    st = node.net_state()
    assert st["strikes_today"] == 0 and st["last_strike"] is None and not st["storm_active"]
    assert st["suspect_today"] == 1 and "electrical noise" in st["last_suspect"]["reason"]
    assert st["disturbers_last_hour"] == 12
    assert len(node.STRIKE_HISTORY) == 0
    log = [json.loads(x) for x in open(os.path.join(tmp, "lightning_telemetry.jsonl"))]
    assert log[-1]["verdict"] == "suspect"

    # weather service says no storms: suspect even on a quiet sensor
    _run(node, FakeChip([8]), weather=(False, "no storms nearby per the weather service"))
    assert node.net_state()["suspect_today"] == 2 and node.net_state()["strikes_today"] == 0

    # weather service says storms: the strikes count, even with noise around
    _run(node, FakeChip([4] * 20 + [8, 8, 8], distance=12), weather=(True, "storms likely (forecast)"))
    st = node.net_state()
    assert st["strikes_today"] == 3 and st["last_strike"]["distance_km"] == 12 and st["storm_active"]
    assert st["weather_check"] in ("storms likely", "unknown")  # plausible() was swapped above
    assert json.loads(open(os.path.join(tmp, "lightning_telemetry.jsonl")).read().splitlines()[-1])[
        "verdict"] == "confirmed"


def test_tune_step_writes_new_levels_to_the_chip():
    tmp = tempfile.mkdtemp()
    node = _load_node(tmp)
    chip = FakeChip([])
    node.sensor = chip
    node.WEATHER.plausible = lambda: (None, "x")
    for _ in range(40):
        node.net_note("disturber")
    base = node.TUNER.levels["watchdog"]
    node.tune_step()
    assert node.TUNER.levels["watchdog"] == base + 1
    assert (0x01, base + 1) in chip.writes and (0x02, node.TUNER.levels["spike_reject"]) in chip.writes
    assert os.path.exists(os.path.join(tmp, "tuning.json"))
    assert node.net_state()["tuning"]["raised"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
