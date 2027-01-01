#!/usr/bin/env python3
"""Tune the AS3935's antenna to 500 kHz (finds the right AS3935_TUN_CAP).

The AS3935 only tells lightning from noise well when its antenna circuit
resonates at 500 kHz (within 3.5%). It has 16 tuning capacitor steps
(TUN_CAP 0-15). Embedded Adventures writes the right value for each MOD-1016
on its bag; if that's lost, this measures it:

  - the chip is asked to put its antenna frequency, divided by 128, on the IRQ
    pin (DISP_LCO, LCO_FDIV), about 3,900 pulses a second;
  - the Pi counts the pulses on GPIO 17 (pin 11) for each step 0-15;
  - the step closest to 500 kHz wins.

It needs the IRQ wire (MOD-1016 IRQ -> Pi pin 11, GPIO 17) and the lightning
service stopped (only one program may talk to the chip). Afterward the chip is
put back to normal and its internal clocks recalibrated; the service sets the
rest up again when it starts.

    sudo systemctl stop lightning-bluesky
    .venv/bin/python as3935_tune.py            # measure and show the table
    .venv/bin/python as3935_tune.py --save     # ...and write AS3935_TUN_CAP to ~/.bluesky_env
    sudo systemctl start lightning-bluesky

Settings: AS3935_ADDRESS (0x03), AS3935_IRQ_GPIO (17), GPIO_CHIP (0; a Pi 5
uses 4 on older kernels). Needs smbus2 and lgpio (python3-lgpio, installed with
python3-rpi-lgpio).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

TARGET_HZ = 500_000
TOLERANCE = 0.035
DIVIDER = 128          # LCO_FDIV = 0b11
COUNT_SECONDS = 1.0


def best_cap(freqs: dict) -> tuple:
    """(tun_cap, Hz, within tolerance?) closest to 500 kHz; (None, None, False)
    when nothing was measured."""
    good = {c: f for c, f in freqs.items() if f and f > 0}
    if not good:
        return None, None, False
    cap = min(good, key=lambda c: abs(good[c] - TARGET_HZ))
    hz = good[cap]
    return cap, hz, abs(hz - TARGET_HZ) / TARGET_HZ <= TOLERANCE


def save_env(cap: int, path: str) -> None:
    """Set AS3935_TUN_CAP=<cap> in the env file, keeping every other line."""
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    out, done = [], False
    for line in lines:
        if line.strip().startswith("AS3935_TUN_CAP="):
            if not done:
                out.append(f"AS3935_TUN_CAP={cap}")
                done = True
            continue
        out.append(line)
    if not done:
        out.append(f"AS3935_TUN_CAP={cap}")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def service_running(name: str = "lightning-bluesky") -> bool:
    try:
        r = subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "active"
    except Exception:
        return False


def measure(address: int, gpio: int, chip: int) -> dict:
    import lgpio  # noqa: WPS433 (only on the Pi)
    from smbus2 import SMBus

    freqs = {}
    bus = SMBus(1)
    h = lgpio.gpiochip_open(chip)

    def rd(reg):
        for _ in range(5):
            try:
                return bus.read_i2c_block_data(address, 0x00, 9)[reg]
            except OSError:
                time.sleep(0.05)
        raise OSError(f"no answer from the AS3935 at 0x{address:02X}")

    def wr(reg, val):
        for _ in range(5):
            try:
                bus.write_byte_data(address, reg, val & 0xFF)
                return
            except OSError:
                time.sleep(0.05)
        raise OSError(f"no answer from the AS3935 at 0x{address:02X}")

    try:
        lgpio.gpio_claim_alert(h, gpio, lgpio.RISING_EDGE)
        cb = lgpio.callback(h, gpio, lgpio.RISING_EDGE)  # no function: it just counts
        wr(0x03, (rd(0x03) & 0x3F) | 0xC0)              # LCO_FDIV = 128
        for cap in range(16):
            wr(0x08, (rd(0x08) & 0x10) | 0x80 | cap)     # DISP_LCO on + TUN_CAP
            time.sleep(0.05)                             # let it settle
            cb.reset_tally()
            t0 = time.monotonic()
            time.sleep(COUNT_SECONDS)
            n = cb.tally()
            hz = n / (time.monotonic() - t0) * DIVIDER
            freqs[cap] = hz
            mark = " <- within 3.5%" if abs(hz - TARGET_HZ) / TARGET_HZ <= TOLERANCE else ""
            print(f"  TUN_CAP {cap:2d}: {hz / 1000:7.1f} kHz{mark}", flush=True)
        cb.cancel()
    finally:
        try:
            wr(0x08, rd(0x08) & 0x1F)                     # all DISP_ bits off
            wr(0x03, rd(0x03) & 0x3F)                     # divider back to 16
        except OSError:
            pass
        lgpio.gpiochip_close(h)
        bus.close()
    return freqs


def finish(address: int, cap: int) -> None:
    """Write the chosen TUN_CAP and recalibrate the chip's clocks."""
    from smbus2 import SMBus
    with SMBus(1) as bus:
        r8 = bus.read_i2c_block_data(address, 0x00, 9)[8]
        bus.write_byte_data(address, 0x08, (r8 & 0x10) | cap)
        time.sleep(0.002)
        bus.write_byte_data(address, 0x3D, 0x96)          # CALIB_RCO
        time.sleep(0.002)
        r8 = bus.read_i2c_block_data(address, 0x00, 9)[8]
        bus.write_byte_data(address, 0x08, r8 | 0x40)     # DISP_SRCO (bit 6) on...
        time.sleep(0.002)
        bus.write_byte_data(address, 0x08, r8 & 0xBF)     # ...and off
        time.sleep(0.002)


def main(argv) -> int:
    address = int(os.getenv("AS3935_ADDRESS", "0x03"), 0)
    gpio = int(os.getenv("AS3935_IRQ_GPIO", "17"))
    chip = int(os.getenv("GPIO_CHIP", "0"))
    env_path = os.path.expanduser("~/.bluesky_env")

    if service_running():
        print("The lightning service is running. Stop it first:")
        print("  sudo systemctl stop lightning-bluesky")
        return 2
    print(f"Measuring the AS3935 antenna at 0x{address:02X} (IRQ on GPIO {gpio}), about 20 s...")
    try:
        freqs = measure(address, gpio, chip)
    except ImportError as e:
        print(f"Missing a library ({e}). Run this with the venv: .venv/bin/python as3935_tune.py")
        return 1
    except OSError as e:
        print(f"Couldn't talk to the sensor: {e}")
        return 1

    cap, hz, ok = best_cap(freqs)
    if cap is None:
        print("\nNo pulses on the IRQ pin at all. Is the IRQ wire connected to pin 11 (GPIO 17)?")
        print("Without it, use the TUN_CAP value written on the MOD-1016's bag.")
        return 1
    finish(address, cap)
    print(f"\nBest: TUN_CAP {cap} at {hz / 1000:.1f} kHz "
          f"({(hz - TARGET_HZ) / TARGET_HZ * 100:+.1f}% from 500 kHz).")
    if not ok:
        print("That's outside the chip's 3.5% window, so the antenna may be damaged or a wire is long/loose;"
              " detection will be weaker. It's still the best step.")
    if "--save" in argv:
        save_env(cap, env_path)
        print(f"Saved AS3935_TUN_CAP={cap} in ~/.bluesky_env.")
    else:
        print(f"To use it: run again with --save, or add AS3935_TUN_CAP={cap} to ~/.bluesky_env.")
    print("Then: sudo systemctl start lightning-bluesky")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
