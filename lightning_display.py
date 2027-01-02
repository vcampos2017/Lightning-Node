"""A little 16x2 LCD screen for the lightning node, like the rain node's.

It shows, a few seconds each:
    - whether a storm is on and how many strikes today
    - the last strike: how far and how long ago
    - "ZAP!" right after a new strike (the backlight blinks twice)
    - how many strikes the noise check kept out today (suspect ones, never counted)
    - the node's name and address every third screen (handy for SSH after boot)

It only READS the state file lightning-bluesky already writes once a minute
(/dev/shm/lightning-node.json, see node_mqtt.py), so it never talks to the
lightning sensor and can't disturb detection or Bluesky posting. Strikes the
noise check didn't believe stay out of the strike lines, just like on Chatty.

Screens (I2C, bus 1, the same bus as the sensor; they have different addresses):
    pcf8574   the common blue/green 16x2 LCD with a black "I2C backpack"
              (PCF8574, address 0x27 or 0x3F), like the rain node's. Default.
    adafruit  an LCD on Adafruit's I2C/SPI character LCD backpack (MCP23008,
              address 0x20 with no jumpers soldered).

No libraries needed: it writes to /dev/i2c-1 directly. Runs as its own small
service (ops/lightning-display.service) with a watchdog, so a hung I2C write
restarts it.

Settings (environment, e.g. in the service file):
    LIGHTNING_LCD_KIND       pcf8574 (default) or adafruit
    LIGHTNING_LCD_ADDR       I2C address, e.g. 0x27 (default 0x27, or 0x20 for adafruit)
    LIGHTNING_LCD_BUS        I2C bus number (default 1)
    LIGHTNING_LCD_SECONDS    seconds per screen (default 5)
    LIGHTNING_LCD_FLASH      1 = blink the backlight on a new strike (default 1)
    LIGHTNING_STATUS_FILE    default /dev/shm/lightning-node.json

Try the screens without an LCD:  python3 lightning_display.py --print
"""
from __future__ import annotations

import fcntl
import json
import os
import socket
import sys
import time
from typing import Optional

STATE_FILE = os.getenv("LIGHTNING_STATUS_FILE", "/dev/shm/lightning-node.json")
KIND = os.getenv("LIGHTNING_LCD_KIND", "pcf8574").strip().lower()
BUS = int(os.getenv("LIGHTNING_LCD_BUS", "1"))
SCREEN_SECONDS = float(os.getenv("LIGHTNING_LCD_SECONDS", "5"))
FLASH = os.getenv("LIGHTNING_LCD_FLASH", "1").strip() not in ("0", "false", "no", "off")
BOOT_IP_SECONDS = 10
IP_EVERY_N_SCREENS = 3
STALE_SECONDS = 180          # the service writes its state every 60 s
WIDTH = 16
BOLT = "\x00"                # custom character 0: a little lightning bolt

# 5x8 pixels, top row first
BOLT_PIXELS = [0b00010, 0b00100, 0b01000, 0b11111, 0b00010, 0b00100, 0b01000, 0b00000]


def _default_addr() -> int:
    raw = os.getenv("LIGHTNING_LCD_ADDR", "").strip()
    if raw:
        return int(raw, 0)
    return 0x20 if KIND == "adafruit" else 0x27


# ---------------- What to show (pure, tested on a computer) ----------------

def read_state(path: Optional[str] = None) -> Optional[dict]:
    try:
        with open(path or STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def short_ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 48 * 3600:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def miles(strike: dict) -> str:
    mi = strike.get("distance_mi")
    if mi is None:
        return "? mi"
    try:
        mi = float(mi)
    except (TypeError, ValueError):
        return "? mi"
    return f"{mi:.1f}mi" if mi < 10 else f"{round(mi)}mi"


def fit(text: str) -> str:
    return str(text)[:WIDTH].ljust(WIDTH)


def _strike_ts(state: Optional[dict]) -> Optional[float]:
    last = (state or {}).get("last_strike")
    if isinstance(last, dict) and last.get("ts"):
        try:
            return float(last["ts"])
        except (TypeError, ValueError):
            return None
    return None


def screens(state: Optional[dict], now: float) -> list:
    """The screens to cycle through, as (line1, line2) pairs."""
    if state is None:
        return [(f"{BOLT} Lightning node", "Waiting for data")]
    try:
        age = now - float(state.get("ts", 0))
    except (TypeError, ValueError):
        age = STALE_SECONDS + 1
    if age > STALE_SECONDS:
        return [(f"{BOLT} Lightning node", f"No news for {short_ago(age)}"),
                ("Is the lightning", "service running?")]
    if state.get("sensor") == "missing":
        return [("Sensor not", "answering"), ("Check the wires", "to the AS3935")]

    out = []
    try:
        today = int(state.get("strikes_today") or 0)
    except (TypeError, ValueError):
        today = 0
    word = "strike" if today == 1 else "strikes"
    count = f"{today} {word} today"
    if len(count) > WIDTH:
        count = f"{today} today"
    if state.get("storm_active"):
        out.append((f"{BOLT} STORM NEARBY", count))
    else:
        out.append((f"{BOLT} No storm", count))

    last = state.get("last_strike")
    ts = _strike_ts(state)
    if ts is not None:
        out.append(("Last strike", f"{miles(last)}, {short_ago(now - ts)} ago"))

    try:
        kept_out = int(state.get("suspect_today") or 0)
    except (TypeError, ValueError):
        kept_out = 0
    if kept_out:
        out.append(("Noise filter", f"{kept_out} not counted"))
    return [(a[:WIDTH], b[:WIDTH]) for a, b in out]


def zap_screen(state: dict, now: float) -> tuple:
    last = state.get("last_strike") or {}
    return (f"{BOLT} ZAP! {BOLT}", f"{miles(last)} away, now")


def network_screen() -> tuple:
    return socket.gethostname()[:WIDTH], get_ip()


def get_ip() -> str:
    # Connecting a UDP socket sends nothing; it only picks the address in use.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "No network"


# ---------------- The LCD (HD44780 in 4-bit mode) ----------------

I2C_SLAVE = 0x0703


class I2C:
    def __init__(self, bus: int, addr: int):
        self.fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        fcntl.ioctl(self.fd, I2C_SLAVE, addr)

    def write(self, data: bytes) -> None:
        os.write(self.fd, data)


class Backpack:
    """Turns (4 data bits, RS, enable, backlight) into the backpack's pins."""
    kind = "pcf8574"

    def __init__(self, i2c):
        self.i2c = i2c

    def setup(self) -> None:
        pass

    def out(self, nibble: int, rs: int, enable: int, light: int) -> None:
        # PCF8574: P0 RS, P1 RW, P2 E, P3 backlight, P4-P7 D4-D7
        self.i2c.write(bytes([(nibble << 4) | (light << 3) | (enable << 2) | rs]))


class AdafruitBackpack(Backpack):
    kind = "adafruit"

    def setup(self) -> None:
        self.i2c.write(bytes([0x00, 0x00]))      # IODIR: every pin an output

    def out(self, nibble: int, rs: int, enable: int, light: int) -> None:
        # MCP23008: GP1 RS, GP2 E, GP3-GP6 D4-D7, GP7 backlight
        self.i2c.write(bytes([0x09, (light << 7) | (nibble << 3) | (enable << 2) | (rs << 1)]))


class LCD:
    def __init__(self, backpack: Backpack, sleep=time.sleep):
        self.pack = backpack
        self.sleep = sleep
        self.light = 1

    def _nibble(self, nibble: int, rs: int) -> None:
        self.pack.out(nibble, rs, 1, self.light)
        self.sleep(0.0005)
        self.pack.out(nibble, rs, 0, self.light)
        self.sleep(0.0001)

    def _byte(self, value: int, rs: int) -> None:
        self._nibble((value >> 4) & 0x0F, rs)
        self._nibble(value & 0x0F, rs)

    def command(self, value: int) -> None:
        self._byte(value, 0)

    def init(self) -> None:
        self.pack.setup()
        self.sleep(0.05)
        for nibble in (0x3, 0x3, 0x3, 0x2):       # wake up, then 4-bit mode
            self._nibble(nibble, 0)
            self.sleep(0.005)
        self.command(0x28)                         # 2 lines, 5x8
        self.command(0x0C)                         # display on, no cursor
        self.command(0x06)                         # move right after each letter
        self.command(0x01)                         # clear
        self.sleep(0.005)
        self.command(0x40)                         # custom character 0 = bolt
        for row in BOLT_PIXELS:
            self._byte(row, 1)

    def show(self, line1: str, line2: str) -> None:
        for addr, text in ((0x80, line1), (0xC0, line2)):
            self.command(addr)
            for ch in fit(text):
                code = ord(ch)
                self._byte(code if code < 128 else ord("?"), 1)

    def backlight(self, on: bool) -> None:
        self.light = 1 if on else 0
        self.pack.out(0, 0, 0, self.light)


def open_lcd(kind: str = KIND, bus: int = BUS, addr: Optional[int] = None) -> LCD:
    i2c = I2C(bus, _default_addr() if addr is None else addr)
    pack = AdafruitBackpack(i2c) if kind == "adafruit" else Backpack(i2c)
    return LCD(pack)


# ---------------- systemd watchdog (no library) ----------------

def notify(message: str) -> None:
    path = os.getenv("NOTIFY_SOCKET")
    if not path:
        return
    if path.startswith("@"):
        path = "\0" + path[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(path)
            s.send(message.encode())
    except OSError:
        pass


# ---------------- Main loop ----------------

class Screen:
    """The LCD with a retry: a loose wire re-initialises instead of crashing."""

    def __init__(self):
        self.lcd = None

    def _open(self) -> None:
        try:
            self.lcd = open_lcd()
            self.lcd.init()
        except OSError as e:
            print(f"LCD not answering ({e}); will try again", flush=True)
            self.lcd = None

    def show(self, line1: str, line2: str) -> None:
        for _ in range(2):
            if self.lcd is None:
                self._open()
            if self.lcd is None:
                return
            try:
                self.lcd.show(line1, line2)
                return
            except OSError as e:
                print(f"LCD write failed ({e}), re-initialising", flush=True)
                self.lcd = None
                time.sleep(0.5)

    def blink(self, times: int = 2) -> None:
        if self.lcd is None:
            return
        try:
            for _ in range(times):
                self.lcd.backlight(False)
                time.sleep(0.25)
                self.lcd.backlight(True)
                time.sleep(0.25)
        except OSError:
            self.lcd = None


def run() -> None:
    screen = Screen()
    notify("READY=1")
    host, ip = network_screen()
    screen.show(host, ip)
    notify("WATCHDOG=1")
    time.sleep(BOOT_IP_SECONDS)

    seen_strike = _strike_ts(read_state())
    tick = 0
    shown = 0
    while True:
        notify("WATCHDOG=1")
        now = time.time()
        state = read_state()
        ts = _strike_ts(state)
        if ts is not None and ts != seen_strike and state is not None:
            seen_strike = ts
            screen.show(*zap_screen(state, now))
            if FLASH:
                screen.blink()
            time.sleep(SCREEN_SECONDS)
            continue

        tick += 1
        if tick % IP_EVERY_N_SCREENS == 0:
            line1, line2 = network_screen()
        else:
            options = screens(state, now)
            line1, line2 = options[shown % len(options)]
            shown += 1
        screen.show(line1, line2)
        time.sleep(SCREEN_SECONDS)


def print_screens() -> None:
    now = time.time()
    state = read_state()
    for line1, line2 in screens(state, now) + [network_screen()]:
        print("+" + "-" * WIDTH + "+")
        for line in (line1, line2):
            print("|" + fit(line).replace(BOLT, "*") + "|")
    print("+" + "-" * WIDTH + "+")


if __name__ == "__main__":
    if "--print" in sys.argv[1:]:
        print_screens()
    else:
        try:
            run()
        except KeyboardInterrupt:
            pass
