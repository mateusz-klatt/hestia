# hestia

Local, cloud-free control for **Keemple** smart-home devices (roller-shutter /
blind controllers, switches, dimmers, thermostats, smart plugs, and sensors built
on Hi-Flying Wi-Fi and WCH Ethernet serial-bridge modules).

These devices phone home to a vendor cloud over a **cleartext, custom
`0x7e`-framed binary protocol**. hestia reimplements that protocol locally, so the
devices talk to *it* instead of the cloud — no dependency on the vendor cloud, no
third-party CDN, no public IP. Run it as a transparent **proxy** (relay to the
cloud while decoding everything) or as a **standalone** server that *replaces* the
cloud entirely.

![hestia — the room-grouped home dashboard: live device state, thermostat / A·C, scenes, and per-room control, fully local](docs/screenshots/rooms.png)

> **Runs completely off-grid.** In standalone mode hestia replaces the vendor cloud
> entirely, and a local **RTL-SDR (`rtl_433`)** feeder brings 433 MHz **temperature
> & humidity** sensors in on-device — no gateway, no internet.

| Rooms | Room control | Engineer view (standalone) | Activity / audit log |
| --- | --- | --- | --- |
| ![Rooms](docs/screenshots/rooms.png) | ![Room control](docs/screenshots/room.png) | ![Advanced view](docs/screenshots/advanced.png) | ![Audit log](docs/screenshots/activity.png) |

<sub>(Screenshots are sanitised: masked metering values and demo account names.)</sub>

hestia began as a **zero-dependency, pure-stdlib** server on bare metal. Now that it
ships in a container, that rule is deliberately relaxed for **vetted,
generic-infrastructure** libraries, including
[`cryptography`](https://pypi.org/project/cryptography/) (the AES-128 primitive for
the optional Tuya client) and [`pyserial`](https://pypi.org/project/pyserial/)
(USB-CDC transport for the optional Flipper Zero IR client). The Keemple
protocol / command / state codec — the clean-room asset — stays **pure-stdlib,
first-party** code; the libraries supply only generic primitives (a block cipher, a
serial port), never protocol logic.

The **TypeScript + Vite** dashboard lives in [`ui/`](ui/) (built to `ui/dist`) and is
served at the root `/`; the legacy stdlib inline dashboard has been removed. The web
layer runs on **aiohttp**, with optional **SQLite** persistence (SQLAlchemy + Alembic)
for device state, per-user settings, and accounts.

## Clean-room methodology

hestia was built clean-room, in two separate roles:

1. **Observation → specification.** One group worked only from **passive,
   on-the-wire observation** of the gateway's own cleartext LAN traffic, correlated
   with labelled user actions and the app's activity log, and wrote it up as
   [`docs/PROTOCOL.md`](docs/PROTOCOL.md). No firmware, no decompilation, no binary
   analysis.
2. **Specification → implementation.** A second group implemented the codec,
   servers, and tooling **solely from `docs/PROTOCOL.md`** — not from the raw
   traffic. Implementation comments and tests therefore cite sections of
   `PROTOCOL.md`, not captures.

The optional pcap helpers (`tools/decode_stream.py`, `tools/pcap_frames.py`,
`tools/pcap_audit.py`) let you re-derive the same observations from your **own**
local captures; they are validation aids, not the source of the spec.

## Run

The Docker build includes the dashboard and Python dependencies. Run it with
Docker Compose on a host that supports host networking so Hestia sees real
device source IPs.

```sh
docker compose up -d --build
```

To run from a checkout, use Python 3.14 and install the runtime dependencies.
Build the dashboard with the supported Node.js versions under [Tests](#tests).

```sh
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
(cd ui && npm ci && npm run build)
python -m hestia
```

`HESTIA_MODE` takes precedence over the persisted mode. A fresh installation
defaults to proxy mode. The dashboard is available at `http://127.0.0.1:8927/`
on the Hestia host. Optional integrations need separate configuration. See
[the deployment runbook](docs/DEPLOY.md) for receipt devices and Gmail import.

To make the devices reach hestia instead of the cloud, redirect the gateway's
cloud hostname to this host (e.g. a local DNS override) and/or an iptables
PREROUTING redirect on `:8925`. An extra LAN-IP alias on this host lets an Ethernet
unit that dials a fixed local gateway connect with zero device-side change. See
[`docs/PROTOCOL.md`](docs/PROTOCOL.md) for the wire protocol and the connection
sequence.

## What it does

- **Decodes & forges** the full protocol: framing + TLV codec, every actuator
  command (blinds, dimmers, switches, thermostats, scene/function buttons) and
  every sensor/state report (doors, motion, smoke/flood, smart-plug power
  metering), the login/handshake, and the device roster.
- **Live web dashboard** (TypeScript SPA over SSE): a room-grouped home view,
  thermostat / A·C / blind / scene control, per-node state, smart-plug power
  metering, battery %, inline naming, and a guided local rules editor. Multi-user
  **auth + role-based access** (admin / operator / viewer), a full **audit / activity
  log**, and **45 UI locales** (with RTL).
- **Automations engine** — a local, cloud-free rules engine: event / time / cron /
  sun / presence / global-field triggers → conditioned, debounced actions. See
  [`docs/AUTOMATIONS.md`](docs/AUTOMATIONS.md).
- **Local sensor inputs via RTL-SDR** — an `rtl_433` feeder (baked into the Docker
  image) streams 433 MHz **temperature & humidity** sensors in locally; no gateway,
  no cloud.
- **Bidirectional calendars** — opt-in server-side synchronization of explicitly selected
  Apple/iCloud (including writable shared calendars), Google and local SQLite calendars.
  See [`docs/CALENDAR_SYNC.md`](docs/CALENDAR_SYNC.md) for account setup and the CLI.
- **Optional integrations** (all opt-in, off by default): a Tuya v3.3 LAN
  client for a temperature device ([`docs/TUYA.md`](docs/TUYA.md)), an
  outdoor-temperature poller (Open-Meteo), and IR control via a serial-attached
  transmitter.
- **Optional Budget** with owner-scoped bank history, account controls, monthly
  reports, forecasts and receipt review. Browser consent, background refresh and
  Gmail import each require explicit setup. See [Budget](docs/BUDGET.md).
- **Optional remote MCP connector** (off by default): budget, away-alarm and home automation
  tools for Claude custom connectors and ChatGPT apps over OAuth 2.1. They only read, unless
  a client is registered to add receipt drafts or to change automations. See
  [`docs/MCP.md`](docs/MCP.md).

## HTTP API

This checkout uses API contract **0.71.0**. Contract versions describe the wire
format independently of app releases. The generated
[OpenAPI 3.1 document](docs/api/openapi.json) lists operations, schemas and
permissions. Authenticated clients can read their permissions via
`GET /api/me/capabilities`.

Vesta can request `GET /api/auth/features` with
`X-Hestia-Contract-Version: 0.71.0` and check
`receipt_device_transaction_search` before offering the device transaction
picker. The browser and device pickers have separate endpoints. See
[Budget API authentication and scopes](docs/BUDGET.md#budget-api-authentication-and-scopes).

To refresh the generated contract and dashboard types after a contract source
change, use the Python setup above and run these commands from the repository
root.

```sh
python -m hestia.api_contract
(cd ui && npm run gen:types)
python -m unittest discover -s tests -p test_api_contract.py
```

## Tests

Use the Python 3.14 environment from [Run](#run). Install the runtime and
receipt-parser dependencies before running the backend suite.

```sh
python -m pip install -r requirements.txt -r requirements-receipt-parser.txt
python -m unittest discover -s tests
```

100 % line + branch coverage (stdlib `unittest`; `.coveragerc` `fail_under=100`).

The dashboard tools require Node.js 22.22.2 or later in the 22.x line, Node.js
24.15 or later in the 24.x line, or Node.js 26 or later. CI and the container
build use Node.js 22. Run the UI checks from `ui/`:

```sh
npm ci
npm run typecheck
npm run lint
npm test
npm run build
```

## Privacy and terms

The English documents for the private Hestia instance operated by Mateusz Klatt
are published at:

- [Privacy Policy](https://hestia.klatt.ie/privacy-policy.html)
- [Terms of Use](https://hestia.klatt.ie/terms-of-service.html)

Their version-controlled sources are
[`ui/public/privacy-policy.html`](ui/public/privacy-policy.html) and
[`ui/public/terms-of-service.html`](ui/public/terms-of-service.html). Vite copies
them into the UI build; rebuild and recreate the container to publish an update.
These two documents support public `GET` and `HEAD` requests without signing in.
Application data and actions continue to use the existing authentication and
role checks.

The documents describe the operation of that deployment. Operators of other
self-hosted instances should adapt the operator details and data practices to
their own deployment.

The optional Budget API defaults off and requires authenticated, authoritative
SQLite users. The owner can select accounts for the budget and manage optional
bank consent and background refresh from the dashboard. See [Budget](docs/BUDGET.md)
for configuration, durability and privacy boundaries. Use synthetic data and a
separate database for development tests.

## License

Copyright (C) 2026 Mateusz Klatt

This project is licensed under the [Apache License, Version 2.0](LICENSE).
See [NOTICE](NOTICE) for attribution. Third-party dependencies retain their own
licenses.

Revisions through `81e30dd286acd4bfac35cb559d0c5cd2650210cb` were released under
AGPL-3.0. This change applies to subsequent revisions and does not revoke earlier
license grants.
