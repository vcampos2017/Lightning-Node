"""Tests for lightning_display.py (the 16x2 LCD screen). Plain Python, no LCD.
Run: python3 tests/test_lightning_display.py"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import lightning_display as d  # noqa: E402

NOW = 1_000_000


def state(**kw):
    s = {"ts": NOW - 30, "sensor": "ok", "storm_active": False, "strikes_today": 0,
         "last_strike": None, "suspect_today": 0,
         "mqtt": {"linked": True, "broker": "192.168.1.x", "chatty_wifi": "HomeWiFi"}}
    s.update(kw)
    return s


def all_text(screens):
    return " | ".join(a + " / " + b for a, b in screens)


def test_every_line_fits():
    cases = [None, state(), state(ts=NOW - 900), state(sensor="missing"),
             state(storm_active=True, strikes_today=1234, suspect_today=99999,
                   last_strike={"ts": NOW - 200000, "distance_mi": 24.8})]
    for s in cases:
        for a, b in d.screens(s, NOW):
            assert len(a) <= 16 and len(b) <= 16, (a, b)
    a, b = d.zap_screen(state(last_strike={"ts": NOW, "distance_mi": 24.8}), NOW)
    assert len(a) <= 16 and len(b) <= 16


def test_quiet_day():
    text = all_text(d.screens(state(), NOW))
    assert "No storm" in text and "0 strikes today" in text
    assert "Last strike" not in text and "Noise" not in text


def test_storm_and_last_strike():
    s = state(storm_active=True, strikes_today=3,
              last_strike={"ts": NOW - 125, "distance_km": 8, "distance_mi": 5.0})
    text = all_text(d.screens(s, NOW))
    assert "STORM NEARBY" in text and "3 strikes today" in text
    assert "5.0mi, 2m ago" in text


def test_one_strike_is_singular():
    assert "1 strike today" in all_text(d.screens(state(strikes_today=1), NOW))


def test_suspect_strikes_never_counted_as_strikes():
    s = state(strikes_today=0, suspect_today=29,
              last_suspect={"ts": NOW - 60, "distance_km": 1, "reason": "noise"})
    text = all_text(d.screens(s, NOW))
    assert "0 strikes today" in text and "29 not counted" in text
    assert "Last strike" not in text


def test_stale_missing_and_sensor():
    assert "Waiting" in all_text(d.screens(None, NOW))
    assert "service running" in all_text(d.screens(state(ts=NOW - 900), NOW))
    assert "Sensor not" in all_text(d.screens(state(sensor="missing"), NOW))


def test_no_network_details_shown():
    s = state(storm_active=True, strikes_today=2, last_strike={"ts": NOW, "distance_mi": 3})
    text = all_text(d.screens(s, NOW))
    assert "192.168" not in text and "HomeWiFi" not in text


def test_read_state_handles_junk():
    p = os.path.join(tempfile.mkdtemp(), "s.json")
    assert d.read_state(p) is None
    with open(p, "w") as f:
        f.write("{not json")
    assert d.read_state(p) is None
    with open(p, "w") as f:
        json.dump(state(), f)
    assert d.read_state(p)["sensor"] == "ok"


def test_short_ago_and_miles():
    assert d.short_ago(5) == "5s" and d.short_ago(125) == "2m"
    assert d.short_ago(7200) == "2h" and d.short_ago(3 * 86400) == "3d"
    assert d.miles({"distance_mi": 0.6}) == "0.6mi" and d.miles({"distance_mi": 24.8}) == "25mi"
    assert d.miles({}) == "? mi"


class FakeI2C:
    def __init__(self):
        self.sent = []

    def write(self, data):
        self.sent.append(bytes(data))


def _decode_pcf(sent):
    """Rebuild (rs, byte) pairs from the PCF8574 writes, reading on enable's fall."""
    out, high, prev = [], None, 0
    for (b,) in sent:
        e = (b >> 2) & 1
        if prev and not e:
            nib = b >> 4
            if high is None:
                high = nib
            else:
                out.append((b & 1, (high << 4) | nib))
                high = None
        prev = e
    return out


def test_pcf8574_writes_text():
    i2c = FakeI2C()
    lcd = d.LCD(d.Backpack(i2c), sleep=lambda s: None)
    lcd.show("Hi", "there")
    pairs = _decode_pcf(i2c.sent)
    assert pairs[0] == (0, 0x80)
    text = bytes(v for rs, v in pairs if rs == 1).decode()
    assert text == "Hi".ljust(16) + "there".ljust(16)
    assert all(b[0] & 0x08 for b in i2c.sent)        # backlight stays on


def test_init_draws_the_bolt():
    i2c = FakeI2C()
    lcd = d.LCD(d.Backpack(i2c), sleep=lambda s: None)
    lcd.init()
    data = [v for rs, v in _decode_pcf(i2c.sent[4 * 2:]) if rs == 1]
    assert data == d.BOLT_PIXELS


def test_adafruit_backpack_pins():
    i2c = FakeI2C()
    lcd = d.LCD(d.AdafruitBackpack(i2c), sleep=lambda s: None)
    lcd.init()
    assert i2c.sent[0] == bytes([0x00, 0x00])        # all outputs
    rest = i2c.sent[1:]
    assert all(len(b) == 2 and b[0] == 0x09 for b in rest)
    assert all(b[1] & 0x80 for b in rest)             # backlight on
    assert not any(b[1] & 0x01 for b in rest)         # GP0 unused


def test_non_ascii_becomes_question_mark():
    i2c = FakeI2C()
    lcd = d.LCD(d.Backpack(i2c), sleep=lambda s: None)
    lcd.show("°", "")
    assert [v for rs, v in _decode_pcf(i2c.sent) if rs == 1][0] == ord("?")


if __name__ == "__main__":
    names = [n for n in sorted(globals()) if n.startswith("test_")]
    for n in names:
        globals()[n]()
        print("ok", n)
    print(f"{len(names)} tests passed")
