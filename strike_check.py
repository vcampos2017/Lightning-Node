"""Is that strike real? The strike check and the sensor's self-tuning.

The AS3935 hears electrical noise too: pumps, fans, LED drivers, switching power
supplies. Near them it can report "lightning" on a clear day (2027-01-01, in
the greenhouse: 29 "strikes" at 1 km and 206 disturbers an hour, no storm
anywhere). Those must not reach Chatty ("Boom! About 1 mile away") or Bluesky.

Every strike the chip reports gets a verdict before it counts:

  1. The weather service (api.weather.gov, free, no key) is asked in the
     background every NOAA_CACHE_TTL_S (10 min), never in the sensor loop:
     a thunderstorm / tornado / flash flood alert for the spot, thunder in the
     hourly forecast for the next NOAA_FORECAST_HOURS (3), or thunder at the
     nearest weather station right now (its METAR: TS, VCTS, or "Thunder" in
     the description).
       storms likely  -> the strike counts ("confirmed")
       all quiet      -> "suspect: no storms nearby per the weather service"
  2. No answer from the weather service (no NOAA_LAT/NOAA_LON set, offline):
     the node decides on its own. Lots of disturbers in the last 10 minutes
     (STRIKE_NOISY_DISTURBERS, 10) means something nearby is making noise, so
     the strike is "suspect: lots of electrical noise nearby"; otherwise it
     counts.

Suspect strikes are kept in the strike log (verdict and reason) and shown as
"suspect_today" / "last_suspect" on the status page, so nothing is hidden, but
strikes_today, last_strike and storm_active (what Chatty and Bluesky use) only
ever hold strikes that count. STRIKE_CHECK=0 turns the check off (every strike
counts, as before).

Honest limit: a surprise storm with no thunder in the forecast, no alert and
none at the station yet would be marked suspect until the next weather check
sees it (the station usually reports thunder within the hour).

Self-tuning (AutoTune): when the chip keeps hearing noise (AUTO_TUNE_DISTURBERS,
30 disturbers in 30 minutes) or the check keeps rejecting strikes (3 suspects in
30 minutes), the watchdog threshold and spike rejection go up one step, at most
every 30 minutes, up to AS3935_AUTO_MAX (8; 15 is the chip's top, but high
values miss real, distant lightning). Repeated "noise level too high" raises the
noise floor (up to 7). Never while the weather service says storms are likely
(real storms make disturbers too). After 7 quiet days it steps back down toward
the settings in ~/.bluesky_env. The levels are kept in sensor_tuning.json next
to this file, so a restart keeps them; delete that file to start over.
AS3935_AUTO_TUNE=0 turns it off.

Nothing here touches the sensor or the network by itself: lightning_bluesky.py
feeds it counts and applies the levels. Plain Python, tested on a computer.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))


def _on(name: str, default: str = "1") -> bool:
    return os.getenv(name, default).strip().lower() not in ("0", "false", "no", "off", "")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)).strip(), 0)
    except ValueError:
        return default


CHECK_ON = _on("STRIKE_CHECK")
NOISY_DISTURBERS = _int("STRIKE_NOISY_DISTURBERS", 10)   # in the last 10 minutes
NOISY_WINDOW_S = 10 * 60

THUNDER_WORDS = ("thunder", "t-storm", "tstorm", "lightning")
ALERT_WORDS = ("thunderstorm", "tornado", "flash flood")
DEFAULT_AGENT = "lightning-node (self-hosted weather station)"

Fetch = Callable[[str], dict]


def _http_json(url: str, agent: str, timeout_s: float = 8.0) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": agent,
        "Accept": "application/geo+json, application/json;q=0.9, */*;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


_METAR_TS = re.compile(r"^(\+|-|VC)?[A-Z]*TS[A-Z]*$")


def metar_thunder(raw: str) -> bool:
    """True if a METAR reports a thunderstorm (TS, +TSRA, VCTS...). The
    remarks after RMK are skipped: "TSNO" there means the sensor is off."""
    body = (raw or "").upper().split(" RMK")[0]
    for tok in body.split()[2:]:  # skip "METAR"/station and time groups safely
        if _METAR_TS.match(tok) and not tok.startswith("TSNO"):
            return True
    return False


class Weather:
    """What the weather service says about storms near the node.

    plausible() -> (True | False | None, reason). None = no answer (not set
    up, offline, or the last good check is older than max_age_s)."""

    def __init__(self, lat: Optional[float], lon: Optional[float],
                 agent: str = DEFAULT_AGENT, hours: int = 3,
                 every_s: int = 600, max_age_s: int = 1800,
                 fetch: Optional[Fetch] = None, clock: Callable[[], float] = time.time):
        self.lat, self.lon = lat, lon
        self.agent = agent or DEFAULT_AGENT
        self.hours = max(1, hours)
        self.every_s = max(60, every_s)
        self.max_age_s = max_age_s
        self.fetch = fetch or (lambda url: _http_json(url, self.agent))
        self.clock = clock
        self._urls: Optional[dict] = None
        self._result: Optional[Tuple[bool, str]] = None
        self._checked_at = 0.0
        self._last_error = ""
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    @classmethod
    def from_env(cls) -> "Weather":
        def f(name):
            try:
                return float(os.getenv(name, "").strip())
            except ValueError:
                return None
        return cls(f("NOAA_LAT"), f("NOAA_LON"),
                   agent=os.getenv("NOAA_USER_AGENT", "").strip(),
                   hours=_int("NOAA_FORECAST_HOURS", 3),
                   every_s=_int("NOAA_CACHE_TTL_S", 600))

    @property
    def configured(self) -> bool:
        return self.lat is not None and self.lon is not None and _on("NOAA_ENABLED")

    def _point_urls(self) -> dict:
        if self._urls is None:
            p = self.fetch(f"https://api.weather.gov/points/{self.lat:.4f},{self.lon:.4f}")
            props = (p or {}).get("properties") or {}
            urls = {"hourly": props.get("forecastHourly"), "station": None}
            st = props.get("observationStations")
            if st:
                feats = (self.fetch(st) or {}).get("features") or []
                if feats:
                    sid = ((feats[0] or {}).get("properties") or {}).get("stationIdentifier")
                    if sid:
                        urls["station"] = f"https://api.weather.gov/stations/{sid}/observations/latest"
            self._urls = urls
        return self._urls

    def check(self) -> Tuple[Optional[bool], str]:
        """Ask the weather service now (blocking). Keeps the answer."""
        if not self.configured:
            return None, "no NOAA_LAT/NOAA_LON set, so no weather check"
        try:
            urls = self._point_urls()
            signals = []
            alerts = self.fetch(
                f"https://api.weather.gov/alerts/active?point={self.lat:.4f},{self.lon:.4f}")
            for feat in (alerts or {}).get("features") or []:
                ev = (((feat or {}).get("properties") or {}).get("event") or "")
                if any(w in ev.lower() for w in ALERT_WORDS):
                    signals.append(f"alert: {ev}")
                    break
            if urls.get("hourly"):
                periods = (((self.fetch(urls["hourly"]) or {}).get("properties") or {})
                           .get("periods") or [])
                for per in periods[:self.hours]:
                    text = f"{per.get('shortForecast') or ''} {per.get('detailedForecast') or ''}".lower()
                    if any(w in text for w in THUNDER_WORDS):
                        signals.append(f"forecast: {per.get('shortForecast')}")
                        break
            if urls.get("station"):
                try:
                    props = (self.fetch(urls["station"]) or {}).get("properties") or {}
                    desc = (props.get("textDescription") or "")
                    present = " ".join(str((w or {}).get("weather") or "")
                                       for w in props.get("presentWeather") or [])
                    if (metar_thunder(props.get("rawMessage") or "")
                            or "thunder" in desc.lower() or "thunder" in present.lower()):
                        signals.append(f"station: {desc or 'thunder'}")
                except Exception:
                    pass  # the station is a bonus; alerts + forecast still count
            ok = bool(signals)
            reason = ("storms likely (" + "; ".join(signals) + ")") if ok else \
                "no storms nearby per the weather service"
        except urllib.error.HTTPError as e:
            self._last_error = f"weather service error {e.code}"
            return self.plausible()
        except Exception as e:
            self._last_error = f"weather service unreachable ({type(e).__name__})"
            return self.plausible()
        with self._lock:
            self._result = (ok, reason)
            self._checked_at = self.clock()
            self._last_error = ""
        return ok, reason

    def plausible(self) -> Tuple[Optional[bool], str]:
        """The last answer, if it's fresh enough. Never blocks."""
        if not self.configured:
            return None, "no NOAA_LAT/NOAA_LON set, so no weather check"
        with self._lock:
            if self._result and self.clock() - self._checked_at <= self.max_age_s:
                return self._result
            return None, self._last_error or "no weather check yet"

    def start(self) -> None:
        """Keep the answer fresh in a background thread (daemon)."""
        if not self.configured or self._thread is not None:
            return

        def run():
            while True:
                self.check()
                time.sleep(self.every_s)
        self._thread = threading.Thread(target=run, name="weather-check", daemon=True)
        self._thread.start()


def judge(weather: Tuple[Optional[bool], str], disturbers_10min: int,
          enabled: bool = CHECK_ON, noisy: int = NOISY_DISTURBERS) -> Tuple[bool, str]:
    """(counts?, reason) for one strike the chip reported."""
    if not enabled:
        return True, "strike check off"
    ok, reason = weather
    if ok is True:
        return True, reason
    if ok is False:
        return False, reason
    if disturbers_10min >= noisy:
        return False, f"lots of electrical noise nearby ({disturbers_10min} disturbers in 10 min)"
    return True, f"quiet sensor ({reason})"


class AutoTune:
    """Raises the chip's noise defenses when it keeps hearing noise."""

    STEP_GAP_S = 30 * 60
    QUIET_DAYS_S = 7 * 86400
    BUSY_DISTURBERS = 30   # in 30 minutes
    BUSY_SUSPECTS = 3      # in 30 minutes
    BUSY_NOISE = 5         # "noise level too high" in 30 minutes

    def __init__(self, watchdog: int, spike_reject: int, noise_floor: int,
                 max_level: int = 8, path: Optional[str] = None, enabled: bool = True,
                 busy_disturbers: Optional[int] = None):
        self.base = {"watchdog": watchdog, "spike_reject": spike_reject, "noise_floor": noise_floor}
        self.max_level = max(0, min(15, max_level))
        self.path = path
        self.enabled = enabled
        if busy_disturbers is not None:
            self.BUSY_DISTURBERS = busy_disturbers
        self.levels = dict(self.base)
        self.last_change = 0.0
        self.last_busy = 0.0
        self.note = ""
        if enabled:
            self._load()

    @classmethod
    def from_env(cls, watchdog: int, spike_reject: int, noise_floor: int) -> "AutoTune":
        return cls(watchdog, spike_reject, noise_floor,
                   max_level=_int("AS3935_AUTO_MAX", 8),
                   path=os.getenv("AS3935_TUNING_FILE", os.path.join(HERE, "sensor_tuning.json")),
                   enabled=_on("AS3935_AUTO_TUNE"),
                   busy_disturbers=_int("AUTO_TUNE_DISTURBERS", 30))

    def _load(self) -> None:
        if not self.path:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return
        for k in ("watchdog", "spike_reject"):
            v = saved.get(k)
            if isinstance(v, int):
                self.levels[k] = max(self.base[k], min(max(self.max_level, self.base[k]), v))
        v = saved.get("noise_floor")
        if isinstance(v, int):
            self.levels["noise_floor"] = max(self.base["noise_floor"], min(7, v))
        self.last_change = float(saved.get("last_change") or 0)
        self.last_busy = float(saved.get("last_busy") or 0)
        self.note = str(saved.get("note") or "")

    def _save(self) -> None:
        if not self.path:
            return
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dict(self.levels, last_change=self.last_change,
                               last_busy=self.last_busy, note=self.note), f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def step(self, now: float, disturbers_30m: int, noise_30m: int, suspects_30m: int,
             storms_likely: bool) -> Optional[str]:
        """Call about once a minute. Returns a sentence when the levels changed."""
        if not self.enabled:
            return None
        busy = disturbers_30m >= self.BUSY_DISTURBERS or suspects_30m >= self.BUSY_SUSPECTS
        noisy = noise_30m >= self.BUSY_NOISE
        if busy or noisy:
            self.last_busy = now
        if storms_likely or now - self.last_change < self.STEP_GAP_S:
            return None
        changed = []
        if busy:
            for k in ("watchdog", "spike_reject"):
                if self.levels[k] < self.max_level:
                    self.levels[k] += 1
                    changed.append(k)
        if noisy and self.levels["noise_floor"] < 7:
            self.levels["noise_floor"] += 1
            changed.append("noise_floor")
        if changed:
            why = (f"{disturbers_30m} disturbers" if busy and disturbers_30m >= self.BUSY_DISTURBERS
                   else f"{suspects_30m} suspect strikes" if busy else f"{noise_30m} noise alarms")
            self.note = f"raised for noise ({why} in 30 min)"
            self.last_change = now
            self._save()
            return f"Sensor tuning up ({why} in 30 min): {self.describe()}"
        if (now - max(self.last_change, self.last_busy) >= self.QUIET_DAYS_S
                and self.levels != self.base):
            for k in self.levels:
                if self.levels[k] > self.base[k]:
                    self.levels[k] -= 1
            self.note = "stepping back down after a quiet week"
            self.last_change = now
            self._save()
            return f"Sensor tuning down (a quiet week): {self.describe()}"
        return None

    def describe(self) -> str:
        return (f"watchdog={self.levels['watchdog']} spike_reject={self.levels['spike_reject']} "
                f"noise_floor={self.levels['noise_floor']}")

    def summary(self) -> dict:
        return dict(self.levels, auto=self.enabled, raised=self.levels != self.base)


def count_since(stamps, now: float, seconds: float) -> int:
    return sum(1 for t in stamps if now - t <= seconds)


if __name__ == "__main__":
    # Try the weather check from the Pi: python3 strike_check.py
    w = Weather.from_env()
    if not w.configured:
        print("Set NOAA_LAT and NOAA_LON (rounded to 2 decimals) in ~/.bluesky_env first.")
        print("For a test: set -a; source ~/.bluesky_env; set +a; python3 strike_check.py")
    else:
        ok, reason = w.check()
        print({True: "Storms likely: strikes count.",
               False: "No storms nearby: strikes would be marked suspect.",
               None: "No answer from the weather service."}[ok])
        print("  " + reason)
