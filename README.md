# 🌩️ Lightning Node (Raspberry Pi + AS3935 + Bluesky)

Lightning detection project for Raspberry Pi using the **AS3935** sensor.
Logs every strike as JSON telemetry, posts storm alerts to Bluesky (cross-checked
against NOAA/NWS storm data), and attaches a storm summary chart when a storm ends.

---

## ⚡ Features

- Real-time lightning strike detection using the AS3935 (I²C)
- Distance reported in **kilometers and miles**
- Structured JSON telemetry to `lightning_telemetry.jsonl` (one line per strike)
- Automatic posting to **Bluesky** using `atproto`, with:
  - a NOAA/NWS "storm plausible?" gate so sensor false alarms don't get posted
  - one "storm detected" post per storm, follow-ups at most every 3 hours, and a
    "conditions have quieted" post after 2 quiet hours
  - rate limits that survive restarts (`posting_state.json`)
  - **dry-run mode by default**: logs what it *would* post
- Optional PNG chart of storm activity (`storm_summary.png`), uploaded with the storm summary
- Optional enrichment from other nodes: temperature/humidity from greenhouse-node,
  rainfall from rain-node (skipped automatically if they're offline)
- CEU-style PASS node identity:
  - Node ID (e.g., `PASS-LN-01`)
  - Region label (e.g., `Greater Harmony Hills`)
  - Channel label (e.g., `Atmospheric Telemetry`)

---

## 🧱 Hardware

- Raspberry Pi (Zero / 3 / 4 / 5)
- AS3935 lightning sensor module (I²C version, address `0x03`)
- Jumper wires
- Optional: E-ink display HAT for a local PASS dashboard

---

## 🔧 Setup

See **[INSTALL.md](INSTALL.md)** for the full setup on current Raspberry Pi OS
(I²C, virtual environment, credentials, NOAA settings, systemd service).

Quick version:

```bash
git clone https://github.com/vcampos2017/lightning-node.git ~/Lightning-Node
cd ~/Lightning-Node
sudo apt install -y python3-venv python3-rpi-lgpio python3-matplotlib python3-smbus2 i2c-tools
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
pip install -r requirements.txt
```

---

## 🖥️ Status at SSH login

`lightning_status.py` prints a short summary when you log in, like the rain and
greenhouse nodes: a yellow LIGHTNING banner with the Pi's name and address,
whether the AS3935 answers (or "missing ... check the wires" while it's
unplugged), strikes today and the last one (how far, how long ago), a storm in
progress, false alarms filtered in the last hour, whether Bluesky is in practice
(dry run) or live and whether the NOAA check has a location, the services
(lightning-bluesky, node-wifi, tailscale, and the MQTT link to Chatty over lan or
tailscale), the WiFi network, signal and internet, and the Pi's temperature and
uptime.

The service writes its state to `/dev/shm/lightning-node.json` (in RAM, no
secrets) once a minute and right after a strike; if it's stopped, the screen
counts strikes from `lightning_telemetry.jsonl` instead. It never reads or
prints the Bluesky password, needs no venv, and changes nothing.

```bash
python3 ~/Lightning-Node/lightning_status.py
```

To show it every time you log in over SSH, run this once:

```bash
grep -q lightning_status ~/.bashrc || echo '[ -n "$SSH_CONNECTION" ] && python3 ~/Lightning-Node/lightning_status.py' >> ~/.bashrc
```

Tests: `python3 tests/test_lightning_status.py`

---

## 🌐 Web page (GET /status)

Like the greenhouse and rain nodes, the lightning node can answer `GET :5000/status` with
JSON (`{"node": "lightning-node", "fresh": true, "metrics": {"sensor", "storm_active",
"strikes_today", "last_strike", "disturbers_last_hour", "noise_last_hour"}}`), plus a small
page for people at `/`. `lightning_web.py` only reads the state file the main service writes
once a minute, so it never touches the sensor. Read-only, home network / Tailscale / the Pi
itself only, plain Python (no venv), its own service:

```bash
sudo cp ops/lightning-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lightning-web
curl -s localhost:5000/status
```

`LIGHTNING_WEB_PORT` (5000) changes the port. Tests: `python3 tests/test_lightning_web.py`

---

## 🔁 Never stuck off the node network

It never stays stuck (2026-11-19, after the lightning node said "can't reach Chatty" for
two days and a plain restart fixed it): each "can't reach Chatty" line says why the last
try failed, and when the problem is on the node's side (the program ran out of open files,
or a brand-new program reaches her board while this one hasn't for 15 minutes,
`MQTT_RESTART_MINUTES`) it ends itself so systemd starts it fresh. Once per Pi,
`sudo python3 broker_link.py install lightning-bluesky` adds a systemd drop-in: always restart, and a
watchdog that restarts the service if the link thread hangs. `python3 broker_link.py check`
asks her board for a hello from a fresh program.

The cause that time: every retry for the unplugged AS3935 left the I2C bus file open, one
per minute, until the program had none left (about 17 hours). `lightning_bluesky.py` now
closes it.

## 📶 WiFi keeper

`wifi_keeper.py` keeps the node on the best saved WiFi that really reaches the
internet (the same keeper Chatty uses). Every minute it checks the internet;
after two misses it tries the other saved networks, strongest first, and if
none works it reconnects and, every few rounds, switches WiFi off and on. It
also moves off a weak signal when a saved network is much stronger, leaves WiFi
alone on a working cable, and turns WiFi power saving off. As a last resort,
after 30 minutes offline with the home router not answering either, it restarts
the Pi (at most 3 times a day; never when only the internet is down). The
installer also turns on the Pi's hardware watchdog, so a frozen Pi restarts
itself after about 15 seconds, and keeps the system log across restarts. Each
restart is noted with what the Pi saw just before in
`/var/lib/node-wifi/restarts.log` (also shown by `--status`). It works with
NetworkManager (Bookworm/Trixie) and older wpa_supplicant setups, and never
reads or prints passwords.

```bash
bash install_wifi_keeper.sh                 # once: installs node-wifi.service
sudo python3 wifi_keeper.py --status        # saved networks and signals
journalctl -u node-wifi -f                  # what it's doing
```

Home WiFi: with `NODE_WIFI_HOME=HomeWiFi` in `/etc/node-wifi.env`, the node
prefers the network Chatty and the other nodes are on. On another network with
home in range at 30%+ (`NODE_WIFI_HOME_MIN`) for 3 checks, it moves home (at most
every 15 min); if home has no internet it goes straight back and waits longer
before the next try (30 min, doubling up to 4 h). On home it only leaves below
30%, and when offline home is tried first.

Settings (all optional) go in `/etc/node-wifi.env`; see the top of `wifi_keeper.py`.
Tests: `python3 tests/test_wifi_keeper.py`.

---

## 🔒 Privacy & Sensitive Data Policy

This repository intentionally excludes private or sensitive information.

Do **not** commit:
- Street addresses or precise physical locations
- Exact latitude/longitude for private locations
- API keys, tokens, or credentials
- Local `.env` files or runtime state containing private data

All location-specific or sensitive values must be supplied at runtime
(e.g., via environment variables or local, git-ignored config files).
See `lightning.env.example`.

Example:

```python
lat = float(os.environ["NOAA_LAT"])
lon = float(os.environ["NOAA_LON"])
```
