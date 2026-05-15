# EV Sim — Virtual Charger + Virtual Car (OCPP 1.6J)

A pair of independent Python services for developing and testing a CPMS
(Charge Point Management System).

```
┌────────────┐   HTTP+WS    ┌──────────────────┐    OCPP 1.6J / WS    ┌────────┐
│ Virtual Car│ ───────────► │ Virtual Charger  │ ───────────────────► │  CPMS  │
│  (CCS2 EV) │              │ 120 kW dual-gun  │                      └────────┘
└────────────┘              └──────────────────┘
```

* **`virtual_charger/`** — speaks **OCPP 1.6J** (JSON over WebSocket,
  subprotocol `ocpp1.6`) to your CPMS. Default profile:
  * **120 kW** total station power
  * **2 connectors** of type **CCS2** (DC fast charging)
  * Per-connector ceiling 120 kW (one car alone gets the full 120 kW)
  * Dynamic load-balancing across active guns: when both connectors
    charge simultaneously, the allocator splits the 120 kW
    proportionally to each car's request
  * Behaves like a real station: `BootNotification`, `Heartbeat`,
    `StatusNotification`, `MeterValues`, `Authorize`,
    `StartTransaction`, `StopTransaction`, plus inbound
    `RemoteStartTransaction`, `RemoteStopTransaction`, `Reset`,
    `ChangeConfiguration`, `GetConfiguration`, `UnlockConnector`,
    `TriggerMessage`, `ChangeAvailability`, `SetChargingProfile`,
    `ClearChargingProfile`, `ReserveNow`, `CancelReservation`,
    `DataTransfer`
  * Exposes a local "cable" API on port 9000 for the car to plug into

* **`virtual_car/`** — standalone client app that "plugs in", presents
  an ID tag, requests start, monitors live power flow and SoC, then
  stops on command or when the battery hits target SoC. Realistic
  battery model with a tapered charging curve (CC-CV style).

## OCPP version

**OCPP 1.6J** — confirmed by:
* WebSocket subprotocol header `ocpp1.6`
* `mobilityhouse/ocpp` library used in `ocpp.v16` mode (JSON wire format)
* All actions live in `ocpp.v16.call` / `ocpp.v16.call_result`

## Install

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Python 3.10+ required.

## Run

### 1. Start the virtual charger (120 kW dual-gun CCS2)

```bash
python -m virtual_charger \
  --cpms-url ws://localhost:9220/ocpp \
  --charge-point-id CP-VIRT-001 \
  --car-api-port 9000
```

Defaults: 2 connectors, type **CCS2**, 120 kW per connector, station
total cap 120 kW, voltage 400 V.

To override the station cap (e.g. for a 300 kW unit with 2x150 kW guns):

```bash
python -m virtual_charger --max-power-kw 150 --station-max-kw 300
```

To run a single-gun 60 kW AC station instead:

```bash
python -m virtual_charger \
  --connector-count 1 \
  --connector-type Type2 \
  --max-power-kw 22 \
  --station-max-kw 22 \
  --voltage 230 --phases 3
```

### 2. Start a virtual car (interactive app)

In a second terminal:

```bash
python -m virtual_car \
  --charger-url http://localhost:9000 \
  --connector 1 \
  --id-tag RFID001 \
  --battery-kwh 60 \
  --start-soc 25 \
  --max-ac-kw 0 \
  --max-dc-kw 120
```

The car launches its **EV Companion** dashboard at
`http://127.0.0.1:9100/`. **Nothing happens automatically** — open the
page and click the buttons to drive the session, just like a real EV
app: **Plug In → Authorize → Start Charging → Stop → Unplug**. You can
also change target SoC and toggle auto-stop without leaving the page.

For CCS2 the car needs `--max-dc-kw` set; `--max-ac-kw` is for Type2.

### 3. Plug a second car into the OTHER gun

```bash
python -m virtual_car \
  --charger-url http://localhost:9000 \
  --connector 2 \
  --id-tag RFID002 \
  --battery-kwh 75 --start-soc 30 \
  --max-dc-kw 120 \
  --dashboard-port 9101
```

(Use a different `--dashboard-port` per car so they don't conflict.)
Open both cluster pages, click **Plug In** + **Start** on each. The
station's load balancer splits the 120 kW between them — each gets
≤ 60 kW. As one car tapers near full SoC, more headroom flows to the
other.

## Web dashboards

Both services serve realistic web UIs you can open in a browser while
the simulator runs.

### Charger console — `http://<charger-host>:9000/`

Kiosk-style display modeled on real DC fast charger HMIs:
* Brand header showing station model, OCPP version, CPMS endpoint
* Station-total power meter with a live progress bar
* One card per gun showing:
  - Big colored status pill (Available / Preparing / Charging / Finishing / Faulted)
  - Huge kW readout (idle = grey, charging = glowing green)
  - Energy delivered (kWh), voltage (V), current (A)
  - Active transaction ID and ID tag
  - EV State-of-Charge bar
* Scrolling live event log (state transitions, transaction start/stop)
* Auto-reconnect WebSocket stream — survives charger restart

Routes added: `GET /`, `GET /dashboard`, `GET /v1/station`.

### Car companion app — `http://127.0.0.1:9100/`

Interactive EV companion UI (the car does **nothing** until you press
buttons):

* Big circular SoC ring with gradient stroke
* Range estimate (km), pack energy, capacity
* **Plug In / Authorize / Start / Stop / Unplug** buttons that map
  directly to the cable API actions
* Editable ID Tag field (defaults to `RFID001`)
* Target SoC input and "Auto-stop on target" toggle
* Charging power card with live sparkline of recent kW
* Time-to-target ETA with progress bar
* Status pill: IDLE → PLUGGED → AUTHORIZED → CHARGING → FINISHING
* Toast notifications on every action
* Live updates pushed via WS

The dashboard speaks to the car via these POST endpoints (same ones
the buttons call — useful for scripting / automated testing):

| Endpoint | Body | Effect |
|----------|------|--------|
| `POST /api/plug` | — | Connect cable, → Preparing |
| `POST /api/authorize` | `{"id_tag":"..."}` | Authorize → ready to start |
| `POST /api/start` | — | StartTransaction, begin charging |
| `POST /api/stop` | `{"reason":"..."}` | StopTransaction |
| `POST /api/unplug` | — | Disconnect cable, → Available |
| `POST /api/target` | `{"target_soc": 80}` | Update target SoC live |
| `POST /api/auto-stop` | `{"enabled": false}` | Toggle auto-stop |

To run headless (CLI-only smoke testing) set `--dashboard-host ""`.

```bash
python -m virtual_car --dashboard-port 9100         # default
python -m virtual_car --dashboard-host ""           # disable web UI
```

## Configuration reference

### virtual_charger
| Flag | Env | Default | Notes |
|------|-----|---------|-------|
| `--cpms-url` | `CPMS_URL` | `ws://localhost:9220/ocpp` | Base WS URL |
| `--charge-point-id` | `CP_ID` | `CP-VIRT-001` | Sent in URL path |
| `--vendor` | `CP_VENDOR` | `EVSim` | BootNotification |
| `--model` | `CP_MODEL` | `Virt-DC-120-Dual` | ≤ 20 chars (OCPP limit) |
| `--connector-count` | `CP_CONNECTORS` | `2` | Dual gun |
| `--connector-type` | `CP_CONN_TYPE` | `CCS2` | `CCS2`, `Type2`, or `CHAdeMO` |
| `--max-power-kw` | `CP_MAX_KW` | `120.0` | Per-connector ceiling |
| `--station-max-kw` | `CP_STATION_MAX_KW` | `120.0` | Total station, shared by allocator |
| `--voltage` | `CP_VOLTAGE` | `400.0` | DC link voltage |
| `--meter-interval` | `METER_INTERVAL_S` | `30` | MeterValues cadence |
| `--heartbeat-interval` | `HEARTBEAT_S` | `60` | Used until CPMS overrides |
| `--car-api-port` | `CAR_API_PORT` | `9000` | Cable API + dashboard at `/` |

### virtual_car
| Flag | Env | Default |
|------|-----|---------|
| `--charger-url` | `CHARGER_URL` | `http://localhost:9000` |
| `--id-tag` | `ID_TAG` | `DEMO-USER-1` |
| `--connector` | `CONNECTOR` | `1` |
| `--battery-kwh` | `BATTERY_KWH` | `60` |
| `--start-soc` | `START_SOC` | `25` |
| `--target-soc` | `TARGET_SOC` | `95` |
| `--max-ac-kw` | `MAX_AC_KW` | `11` |
| `--max-dc-kw` | `MAX_DC_KW` | `50` |
| `--dashboard-host` | `DASHBOARD_HOST` | `127.0.0.1` |
| `--dashboard-port` | `DASHBOARD_PORT` | `9100` |

For a 120 kW capable EV on CCS2, override `--max-dc-kw 120`.

## Smoke tests

* `smoke_test.py` — single car, single transaction. Verifies the full
  OCPP 1.6J round trip and SoC progression.
* `smoke_test_dual.py` — two cars on the same station. Verifies the
  120 kW dual-gun load balancer splits power across active connectors.

```bash
python smoke_test.py        # PASS: SoC 20% → ~71% in <10s
python smoke_test_dual.py   # PASS: car1 70.45%, car2 71.36%
```

## What's modeled

* **OCPP 1.6J** message exchange via `mobilityhouse/ocpp`
* **Connector state machine**: Available → Preparing → Charging →
  SuspendedEV/SuspendedEVSE → Finishing → Available; Faulted on errors
* **Energy meter**: integrates instantaneous power into Wh; reports
  Wh, instantaneous power (W), DC-link voltage (V), current (A), and
  EV SoC% on every MeterValues sample
* **Battery model**: CC-CV style — flat power until ~80% SoC, taper
  to ~10% of peak at 100%; AC vs DC ceiling gating
* **Cable API** between car and charger so the car drives realistic
  events (plug-in → Preparing, authorize → OCPP `Authorize`, start →
  `StartTransaction`, etc.)
* **Dual-gun load balancing**: station-level allocator scales per-
  connector demand proportionally when total exceeds station cap

## What's intentionally NOT modeled

* ISO 15118 plug-and-charge — abstracted away; car presents an ID tag
* Smart charging profiles (`SetChargingProfile`) — accepted but only
  the first period's `limit` is honored as a soft cap, treated as kW
  even when unit is `A`
* Firmware update flows
* Reservation handling (`ReserveNow`) — returns `Rejected`
* CPMS reconnect on WS drop (production would need exponential
  backoff + replay queue for un-ack'd MeterValues)


## Backend log viewer

Each service ships a live log viewer plus filtering and export so you
don't have to keep a terminal open and can grab records for offline
analysis.

| Service | URL |
|---------|-----|
| Charger | `http://localhost:9000/logs` |
| Car     | `http://127.0.0.1:9100/logs` |

### Live view

* Live counters for INFO / WARN / ERROR / DEBUG with running totals
* Filter by level (DEBUG / INFO / WARN / ERROR)
* Filter by logger name (e.g. `ocpp`, `virtual_charger.charger`)
* Free-text "Contains" filter on the message body
* Pause / Resume the feed
* Auto-scroll to bottom unless you scroll up

### Time-range filtering

Pick a preset chip or set custom **From** / **To** datetime inputs:

* **Live buffer** — last ~2000 records in memory (default, WS-streamed)
* **Last hour** — records from the past 60 minutes
* **Last 3h** — records from the past 3 hours
* **Today** — from local midnight up to now
* **Yesterday** — full previous calendar day
* **Custom** — any datetime range; combine with level/logger/text filters

Ranges beyond the in-memory buffer fall back to the on-disk daily
archive at `./logs/<service>-YYYY-MM-DD.jsonl`. Disable persistence
with `--log-dir ""` if you don't want any disk writes.

### Export

Three buttons in the second toolbar download the current filtered set
as a file with proper `Content-Disposition: attachment` headers:

* **JSON** — `{count, records[…]}`, indented, UTF-8
* **CSV** — columns `timestamp, iso, level, logger, message`
* **TXT** — one line per record, suitable for `tail`, `grep`, etc.

Programmatic API (same filters as the UI):

```
GET /api/logs?from=2026-05-14T09:00&to=2026-05-14T11:00&level=WARNING&logger=ocpp&q=transaction
GET /api/logs/export?format=csv&from=2026-05-14&to=2026-05-14T23:59
```

The `from` / `to` accept `YYYY-MM-DD`, `YYYY-MM-DDTHH:MM`, or
`YYYY-MM-DDTHH:MM:SS` (local timezone). Both main dashboards have a
**📋 Logs** link in the header.

## Server deployment

See **[DEPLOY.md](DEPLOY.md)** for a complete Docker Compose deployment
with HTTPS via Cloudflare Tunnel — no public IP, port forwarding, or
firewall changes required.

* `Dockerfile` — single image for both services
* `docker-compose.yml` — charger + car + optional Cloudflare Tunnel
* `.env.example` — copy to `.env` and edit
* `deploy/cloudflared/` — tunnel config + setup guide

Quick start:

```bash
cp .env.example .env && $EDITOR .env
docker compose up -d --build charger car
```

## File layout

```
ev-sim/
├── README.md
├── CODE_REVIEW.md
├── requirements.txt
├── smoke_test.py
├── smoke_test_dual.py
├── virtual_charger/
│   ├── __init__.py
│   ├── __main__.py
│   ├── config.py
│   ├── connector.py
│   ├── meter.py
│   ├── car_link.py
│   └── charger.py
└── virtual_car/
    ├── __init__.py
    ├── __main__.py
    ├── battery.py
    ├── charger_client.py
    └── car.py
```
