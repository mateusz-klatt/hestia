"""Transparent proxy: device ↔ hestia ↔ the Keemple cloud.

The gateway is redirected to us (a Pi-hole override of ``gateway.keemple.com`` →
this host). For every device connection we open an upstream socket to the real
cloud (``1.2.3.4:8925``) and relay **raw bytes verbatim** in both directions
— we never reserialize the stream, so we cannot corrupt it. In parallel we *tap*
a copy through a `Deframer`: decode + log every frame and feed device reports
into a shared `State`.

This is also where we *inject*: a newline-JSON control listener
(``127.0.0.1:8926``) forges commands with `hestia.commands` and writes them
straight to the device — letting us drive live devices through the proxy while
the cloud stays in charge. That control surface is the seed of the future Home
Assistant API (newline-delimited JSON, not MQTT) and reuses the same session /
reader / writer the standalone server will need.

All mutable state lives in a `ProxyRuntime` passed explicitly (no module
globals), which keeps the moving parts unit-testable. The control port is
unauthenticated, so it refuses to bind beyond loopback without an explicit
opt-in. Injected command sequence numbers avoid the ``0x7e`` frame delimiter so a
forged frame never embeds a false flag byte.

Run:  python -m hestia.proxy
Env:  HESTIA_CLOUD_HOST (seed / literal pin) / HESTIA_CLOUD_HOSTNAME (opt-in DoH
      resolution) / HESTIA_CLOUD_PORT / HESTIA_LISTEN_HOST /
      HESTIA_LISTEN_PORT / HESTIA_CONTROL_HOST / HESTIA_CONTROL_PORT /
      HESTIA_CONTROL_ALLOW_REMOTE (=1 to allow a non-loopback control bind)
"""
from __future__ import annotations

import asyncio
import datetime
import functools
import json
import logging
import math
import os
import signal
import time
from dataclasses import dataclass, field

from . import commands, resolve
from .automations import AutomationEngine, AutomationStore, Rule, read_present_macs, spec_version
from .classifier import Classifier, DeviceType
from .protocol import FLAG, FRAME_TYPES, Deframer, Frame
from .registry import (ASSISTANT_TYPES, KLIMA_KEY, Registry, _key, assistant_allowed, channel_mode, is_inactive,
                       with_marked_channels)
from .rf433 import Rf433Registry
from .state import State, _bool, _int, tlv_value
from .tuya import TuyaDevice, TuyaError
from . import flipper, sensor433, weather

log = logging.getLogger("hestia.proxy")

CLOUD_HOST = os.environ.get("HESTIA_CLOUD_HOST", "1.2.3.4")   # NOSONAR S1313: placeholder default; real cloud IP via $HESTIA_CLOUD_HOST
CLOUD_HOSTNAME = os.environ.get("HESTIA_CLOUD_HOSTNAME")          # opt-in: DoH-resolve this instead
CLOUD_PORT = int(os.environ.get("HESTIA_CLOUD_PORT", "8925"))
LISTEN_HOST = os.environ.get("HESTIA_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("HESTIA_LISTEN_PORT", "8925"))
CONTROL_HOST = os.environ.get("HESTIA_CONTROL_HOST", "127.0.0.1")
CONTROL_PORT = int(os.environ.get("HESTIA_CONTROL_PORT", "8926"))
REGISTRY_PATH = os.environ.get("HESTIA_REGISTRY", "registry.json")
AUTOMATIONS_PATH = os.environ.get("HESTIA_AUTOMATIONS", "automations.json")
# DHCP lease file for `presence` automation triggers (dnsmasq format). Pi-hole uses
# `/etc/pihole/dhcp.leases`; set HESTIA_LEASES to it. hestia must be able to READ this file.
LEASES_PATH = os.environ.get("HESTIA_LEASES", "/var/lib/misc/dnsmasq.leases")
AUTOSAVE_SECS = float(os.environ.get("HESTIA_AUTOSAVE_SECS", "30"))
def _scheduler_interval(raw: str) -> float:
    """Parse HESTIA_SCHEDULER_SECS, clamped to [1, 59] — under 60 so every minute is
    observed, at least 1 so a misconfigured value can't busy-loop the scheduler. A
    non-numeric or non-finite (NaN/Infinity) value falls back to the 20 s default rather
    than producing a pathological sleep."""
    try:
        value = float(raw)
    except ValueError:
        return 20.0
    if not math.isfinite(value):
        return 20.0
    return min(max(value, 1.0), 59.0)


SCHEDULER_SECS = _scheduler_interval(os.environ.get("HESTIA_SCHEDULER_SECS", "20"))


def _env_seconds(raw: "str | None", default: float, lo: float, hi: float) -> float:
    """Parse a seconds env value: ``None`` / non-numeric / non-finite → ``default``; ``<= 0`` disables
    (returns 0.0); otherwise clamp to ``[lo, hi]``. Shared by the confirm + pacing timing knobs."""
    try:
        value = float(raw) if raw is not None else default
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    if value <= 0:
        return 0.0
    return min(max(value, lo), hi)


def _thermostat_confirm_interval(raw: "str | None") -> float:
    """Parse HESTIA_THERMOSTAT_CONFIRM_SECS — the DEBOUNCE delay before a confirmation poll after a
    thermostat change (the optimistic on/off is shown instantly; this poll then confirms it against the
    device). ``<= 0`` disables confirmation polling entirely (pure optimistic). Otherwise clamp to
    [2, 120]; non-numeric / non-finite → the 40 s default. There is NO blind periodic poll — a thermostat
    is only ever GET-polled in the seconds after the user changed it, to spare battery FLiRS TRVs.

    The 40 s default mirrors the Keemple app, measured live in proxy mode: after a SET/power command the
    app waits ~40 s before its confirming `40 02`/`31 04` GET poll. Polling much sooner just wakes the
    FLiRS TRV for nothing (the optimistic echo already shows the new state)."""
    return _env_seconds(raw, 40.0, 2.0, 120.0)


def _env_int(raw: "str | None", default: int, lo: int, hi: int) -> int:
    """Parse an integer env value: ``None`` / non-numeric → ``default``; otherwise clamp to ``[lo, hi]``."""
    try:
        value = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default
    return min(max(value, lo), hi)


THERMOSTAT_CONFIRM_SECS = _thermostat_confirm_interval(os.environ.get("HESTIA_THERMOSTAT_CONFIRM_SECS"))

# Blind cover confirm + retry (standalone): a blind reports its OWN position after it actually moves, so a
# MISSING report ≈ the command didn't land (measured: ~10-20 % of should-move commands drop under gateway
# burst load). After a cover command, if the blind hasn't reported ~the commanded position within
# COVER_CONFIRM_SECS, re-send it — up to COVER_CONFIRM_RETRIES, then give up (audit). ``<= 0`` disables.
# COVER_CONFIRM_TOL (wire units) absorbs device/rounding granularity in the reported position.
COVER_CONFIRM_SECS = _env_seconds(os.environ.get("HESTIA_COVER_CONFIRM_SECS"), 45.0, 20.0, 120.0)
COVER_CONFIRM_TICK = 2.0
COVER_CONFIRM_TOL = 3
COVER_CONFIRM_RETRIES = 2
# Cover REDUNDANCY (standalone): send each blind cover command this many times (distinct seq each, spaced
# by INJECT_GAP_SECS) so a single dropped frame is covered IMMEDIATELY rather than waiting for the confirm
# retry. Validated live: the gateway/blind treats duplicate "go to position X" idempotently (no re-actuation
# / stutter), so this is safe. ``1`` = no redundancy (single send); clamped to [1, 5].
COVER_REPEAT = _env_int(os.environ.get("HESTIA_COVER_REPEAT"), 3, 1, 5)
# Inter-frame pacing for hestia-originated bursts (the scene fan-out + the automation inject loop) so
# back-to-back frames don't wedge the gateway. ``<= 0`` disables. NOT applied to the proxy relay
# passthrough (which writes cloud→device frames verbatim) — only to hestia's own multi-frame sends.
INJECT_GAP_SECS = _env_seconds(os.environ.get("HESTIA_INJECT_GAP_SECS"), 0.15, 0.0, 2.0)
# How often the confirm loop checks whether the debounce window has elapsed (cheap: no device I/O
# unless a node is due). A fraction of the delay so the poll lands close to CONFIRM_SECS after the
# last change; ≥1 s so a misconfigured tiny delay can't busy-loop.
THERMOSTAT_CONFIRM_TICK = max(1.0, min(2.0, THERMOSTAT_CONFIRM_SECS)) if THERMOSTAT_CONFIRM_SECS > 0 else 2.0


def _coord(raw: "str | None", lo: float, hi: float) -> "float | None":
    """Parse a coordinate env var (decimal degrees) to a float in ``[lo, hi]``, or ``None`` when
    unset / malformed / non-finite / out of range — so an unset or bad ``HESTIA_LAT``/``HESTIA_LON``
    simply disables `sun` automation rules instead of crashing startup."""
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or not lo <= value <= hi:
        return None
    return value


# Deployment location for `sun` (sunrise/sunset) automation triggers; unset → sun rules don't fire.
HESTIA_LAT = _coord(os.environ.get("HESTIA_LAT"), -90.0, 90.0)
HESTIA_LON = _coord(os.environ.get("HESTIA_LON"), -180.0, 180.0)
WEB_HOST = os.environ.get("HESTIA_WEB_HOST", "127.0.0.1")
WEB_PORT = int(os.environ.get("HESTIA_WEB_PORT", "8927"))

# Tuya baby-monitor (Neno) temperature poller — reads the crib temp (DP, ÷scale = °C) over the LAN,
# cloud-free, into State.crib_temp + the `crib_temp` global-field triggers. OFF (zero network) unless
# HESTIA_NIANIA_IP/ID/KEY are all set. The Neno LUI is a Tuya v3.3 device22; its temp is local DP 238.
NIANIA_IP = os.environ.get("HESTIA_NIANIA_IP", "")
NIANIA_ID = os.environ.get("HESTIA_NIANIA_ID", "")
NIANIA_KEY = os.environ.get("HESTIA_NIANIA_KEY", "")


def _int_env(raw: "str | None", default: int) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _pos_float_env(raw: "str | None", default: float) -> float:
    """A finite, strictly-positive float (else the default) — for HESTIA_NIANIA_SCALE."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def _clamp_secs(raw: "str | None", default: float, lo: float, hi: float) -> float:
    """A poll-interval seconds value clamped to ``[lo, hi]``; non-numeric/non-finite → ``default``.
    Shared by the baby-monitor and weather pollers so a misconfigured interval can't busy-loop or stall."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return min(max(value, lo), hi)


def _niania_interval(raw: "str | None") -> float:
    """HESTIA_NIANIA_SECS clamped to [30, 3600]; non-numeric/non-finite → 90 s default."""
    return _clamp_secs(raw, 90.0, 30.0, 3600.0)


def _truthy_env(raw: "str | None") -> bool:
    """True ONLY for an explicit opt-in token (``1/true/yes/on``, case-insensitive). An unset / blank /
    false-ish / unknown value is False — so a feature that performs network egress (the weather poller)
    can never be enabled by accident."""
    return raw is not None and raw.strip().lower() in ("1", "true", "yes", "on")


def _num_env(name: str, default: float, lo: float, hi: float) -> float:
    """A numeric env knob clamped to ``[lo, hi]``: an unset / non-numeric / non-finite / out-of-range
    value falls back to ``default`` (so a typo like ``HESTIA_SSE_KEEPALIVE=0`` can't tight-loop, and a
    negative cap can't crash the Semaphore). The range check rejects NaN/inf (any comparison is False)."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if lo <= value <= hi else default


NIANIA_TEMP_DP = _int_env(os.environ.get("HESTIA_NIANIA_TEMP_DP"), 238)
NIANIA_SCALE = _pos_float_env(os.environ.get("HESTIA_NIANIA_SCALE"), 10.0)
NIANIA_SECS = _niania_interval(os.environ.get("HESTIA_NIANIA_SECS", "90"))

# Outdoor temperature poller (Open-Meteo) — OPT-IN, OFF by default → zero network egress unless
# HESTIA_OUTDOOR_TEMP is an explicit truthy token. When enabled it sends HESTIA_LAT/LON to
# api.open-meteo.com over HTTPS to fill State.outdoor_temp + the `outdoor_temp` global-field triggers.
OUTDOOR_TEMP_ENABLED = _truthy_env(os.environ.get("HESTIA_OUTDOOR_TEMP"))
OUTDOOR_SECS = _clamp_secs(os.environ.get("HESTIA_OUTDOOR_SECS"), 600.0, 60.0, 3600.0)

# Which feeder fills outdoor_temp when the feature is enabled: "open-meteo" (default) = the cloud
# forecast (hestia.weather); "local" = a 433 MHz sensor via rtl_433 (on-LAN, zero egress). Mutually
# exclusive — at most one feeder polls; an unknown/typo value disables outdoor_temp (fail-safe).
OUTDOOR_TEMP_SOURCE = os.environ.get("HESTIA_OUTDOOR_TEMP_SOURCE", "open-meteo").strip().lower()

# Local 433 MHz sensor (rtl_433) feeder — used only when OUTDOOR_TEMP_SOURCE == "local". rtl_433 is an
# external system binary streamed long-lived (a PUSH source, not polled). RTL433_DEVICE must be a DEDICATED
# SDR/rtl_tcp endpoint (NOT one shared with an FM/RDS receiver, and not two readers at once — rtl_tcp serves
# a single client, so a second rtl_433 silently blocks). MODEL/ID/PROTOCOL narrow which sensor.
RTL433_DEVICE = os.environ.get("HESTIA_RTL433_DEVICE", sensor433.DEFAULT_DEVICE)
RTL433_MODEL = os.environ.get("HESTIA_RTL433_MODEL")        # None/"" -> no model filter
RTL433_ID = os.environ.get("HESTIA_RTL433_ID")              # None/"" -> no id filter
RTL433_PROTOCOL = os.environ.get("HESTIA_RTL433_PROTOCOL")  # None/"" -> all default decoders
# Channel (rtl_433's `channel`, a physical DIP switch) to match — STABLE across battery changes, unlike
# `id` which a Prologue-TH-class sensor RANDOMISES on every power-cycle. None/"" -> any channel. Pair with
# HESTIA_RTL433_ID=* to track one sensor across battery swaps while still excluding a neighbour on another channel.
RTL433_CHANNEL = os.environ.get("HESTIA_RTL433_CHANNEL")    # None/"" -> no channel filter
# Second (indoor/crib) 433 MHz sensor route on the SAME rtl_433 stream into State.crib_temp +
# crib_temp_ts. Enabled iff CRIB_MODEL is non-empty; supersedes the Tuya baby-monitor poller if both
# are configured. Must differ in model or channel from the outdoor sensor.
RTL433_CRIB_MODEL = os.environ.get("HESTIA_RTL433_CRIB_MODEL")          # None/"" -> crib route off
RTL433_CRIB_ID = os.environ.get("HESTIA_RTL433_CRIB_ID")                # None/"" -> no id filter
RTL433_CRIB_CHANNEL = os.environ.get("HESTIA_RTL433_CRIB_CHANNEL")      # None/"" -> no channel filter
# Show the sensor's battery flag on the dashboard. OFF by default (opt-in): some sensors (e.g. a Prologue-TH on
# a rechargeable cell, ~1.2 V < the alkaline threshold) report battery_ok=low PERMANENTLY, so a default-on badge
# would be constant false-alarm noise. The freshness "N ago" badge is the reliable dead-sensor signal regardless.
RTL433_BATTERY_WARN = _truthy_env(os.environ.get("HESTIA_RTL433_BATTERY_WARN"))
# Delay before relaunching rtl_433 after it exits (rtl_tcp restart / SDR hiccup) — avoids a tight respawn
# loop when the SDR is unreachable, while staying responsive once it returns.
RTL433_RESTART_SECS = _clamp_secs(os.environ.get("HESTIA_RTL433_RESTART_SECS"), 30.0, 1.0, 600.0)

# Flipper Zero IR transmit (HESTIA_FLIPPER truthy = enabled). Drives the Flipper over USB-serial via its
# RPC protobuf protocol to transmit a saved `.ir` signal (see hestia.flipper). OFF by default → no serial
# access at all, the `ir` control op errors, and `ir` rule actions are skipped. FLIPPER_DEV is the CDC
# serial port. IR_OP_TIMEOUT bounds how long a control-op request waits for its transmit; IR_QUEUE_MAX
# bounds the transmit backlog (a full queue drops fire-and-forget rule actions / errors the control op).
FLIPPER_ENABLED = _truthy_env(os.environ.get("HESTIA_FLIPPER"))
FLIPPER_DEV = os.environ.get("HESTIA_FLIPPER_DEV", flipper.DEFAULT_DEVICE)
IR_OP_TIMEOUT = _clamp_secs(os.environ.get("HESTIA_IR_OP_TIMEOUT"), 20.0, 5.0, 120.0)
IR_QUEUE_MAX = 16

# Klima dashboard panel: hestia parses the SIGNAL NAMES of a local copy of the generated klima `.ir`
# (HESTIA_KLIMA_IR, default <repo>/tools/klima.ir from tools/gen_klima_ir.py) into a mode+temp picker,
# and transmits the chosen signal from the on-Flipper SD file HESTIA_KLIMA_IR_FILE (default
# /ext/infrared/klima.ir — where the generator uploads it; FAT32 is case-insensitive). A missing /
# unreadable file → the panel simply does not appear (IR control is unaffected). NB a future Docker
# image must also ship the .ir (or set HESTIA_KLIMA_IR), else the panel is absent there — graceful.
KLIMA_IR_PATH = os.environ.get("HESTIA_KLIMA_IR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "klima.ir")
KLIMA_IR_FILE = os.environ.get("HESTIA_KLIMA_IR_FILE", "/ext/infrared/klima.ir")


def _parse_ir_aliases(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


KLIMA_IR_ALIASES = _parse_ir_aliases(os.environ.get("HESTIA_KLIMA_IR_ALIASES", ""))
_KLIMA_MAX_BYTES = 1_000_000   # cap the import-time read of HESTIA_KLIMA_IR (a regular .ir file is ~KB)


def _ir_buttons(raw: "str | None") -> list:
    """Parse ``HESTIA_IR_BUTTONS`` — an optional JSON array of ``{"label","file","button"}`` the
    dashboard renders as one-tap IR buttons. Keep only well-formed entries; any parse error / non-list
    → ``[]`` (the dashboard simply shows no IR buttons). Pure (no I/O) so it is import-time safe."""
    try:
        items = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        return []
    if not isinstance(items, list):
        return []
    out = []
    for it in items:
        if (isinstance(it, dict) and isinstance(it.get("label"), str) and it["label"]
                and isinstance(it.get("file"), str) and it["file"]
                and isinstance(it.get("button"), str) and it["button"]):
            out.append({"label": it["label"], "file": it["file"], "button": it["button"]})
    return out


IR_BUTTONS = _ir_buttons(os.environ.get("HESTIA_IR_BUTTONS"))


def _klima_temp(temp: str) -> "int | None":
    """The setpoint encoded by a signal-name suffix, or ``None`` when the suffix is not canonical.

    ASCII decimal + bounded length so ``int()`` is ALWAYS safe: ``str.isdigit()`` is also true for
    superscripts / other-script digits (e.g. "²") that ``int()`` REJECTS, and a giant digit run trips
    ``int()``'s string-conversion limit. The suffix must also round-trip (``"22"``, not ``"022"``):
    clients rebuild the button as ``<mode>_<int>``, so a non-canonical name would be advertised as a
    setpoint whose rebuilt name is absent from the ``.ir`` file."""
    if not (temp.isascii() and temp.isdigit() and len(temp) <= 3):
        return None
    value = int(temp)
    return value if str(value) == temp else None


def _klima_signals(path: str, sd_file: str) -> dict:
    """Parse the signal NAMES of a Flipper ``.ir`` file into a structured klima control map for the
    dashboard: ``{"file", "modes": {mode:[sorted temps]}, "power_on": {mode:[sorted temps]}, "presets":
    [...]}``. ``"<mode>_<temp>"`` (temp canonical ASCII digits, no leading zero) is a SET-MODE signal (adjusts a running unit) →
    ``modes``; an ``"on_"`` prefix marks the POWER-ON-to-mode class (turns an OFF unit on directly into
    that mode+temp) → ``power_on``; any other name (``off``, ``fan``, ``on_fan``) is a preset. A missing/
    unreadable file, or one with no signals, → ``{}`` (the panel just doesn't show). Data-driven (no
    hard-coded mode list) and total — it never raises (undecodable bytes are replaced, I/O errors
    swallowed) — so it is safe to call once at import like ``IR_BUTTONS``."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            blob = fh.read(_KLIMA_MAX_BYTES)             # bound memory: a real .ir is ~KB, never MB
    except OSError:
        return {}
    names = [ln.split(":", 1)[1].strip() for ln in blob.splitlines() if ln.startswith("name:")]
    modes: "dict[str, set]" = {}
    power_on: "dict[str, set]" = {}
    presets: list = []
    for name in names:
        if not name:
            continue
        group, key = (power_on, name[3:]) if name.startswith("on_") else (modes, name)
        mode, sep, temp = key.rpartition("_")
        value = _klima_temp(temp)
        if sep and mode and value is not None:
            group.setdefault(mode, set()).add(value)
        elif name not in presets:
            presets.append(name)
    if not modes and not power_on and not presets:
        return {}
    return {"file": sd_file,
            "modes": {m: sorted(modes[m]) for m in sorted(modes)},
            "power_on": {m: sorted(power_on[m]) for m in sorted(power_on)},
            "presets": presets}


KLIMA = _klima_signals(KLIMA_IR_PATH, KLIMA_IR_FILE)


def parse_klima_command(button: str) -> "dict | None":
    """The optimistic klima (A/C) state implied by a successfully-transmitted IR signal NAME.

    IR is one-way (no device feedback), so the last command IS the state. ``off`` (when it is a real
    preset in the parsed signal map) → power off, no mode/temp — the caller retains the previous ones
    for display context. ``on_<mode>_<temp>`` that exists in the map's ``power_on`` group → power on at
    that mode+temp. Anything else (a set-mode *adjust*, a ``fan`` preset, an unknown / unsupported name)
    → ``None`` = leave klima state untouched. Validating against ``KLIMA`` means an arbitrary
    ``/api/ir`` body can never poison the state with an unsupported mode/temp shape."""
    if button == "off" and "off" in KLIMA.get("presets", ()):
        return {"power": False}
    if button.startswith("on_"):
        mode, sep, temp = button[3:].rpartition("_")
        value = _klima_temp(temp)
        if sep and mode and value is not None:
            if value in KLIMA.get("power_on", {}).get(mode, ()):
                return {"power": True, "mode": mode, "temp": value}
    return None


def _niania_device():
    """A configured Tuya baby-monitor ``TuyaDevice`` (set to query the temp DP), or ``None`` when not
    configured (HESTIA_NIANIA_IP/ID/KEY) or the key is malformed → the poller no-ops, zero network."""
    if not (NIANIA_IP and NIANIA_ID and NIANIA_KEY):
        return None
    try:
        dev = TuyaDevice(NIANIA_IP, NIANIA_ID, NIANIA_KEY, timeout=5.0)
    except TuyaError as exc:
        log.warning("niania: bad config (%s) — crib-temperature polling disabled", exc)
        return None
    dev.dps_to_request = [NIANIA_TEMP_DP]
    return dev

# A function-button press (D->C) makes the cloud push its scene reaction — a batch
# [1e 32] (C->D) — within a fraction of a second. We learn that reaction by
# correlating the two within this window (see ProxySession._observe / §5.7a).
SCENE_CAPTURE_WINDOW = 2.0

# (type, cmd) pairs that are pure plumbing — logged at DEBUG, not INFO.
_NOISE = {(0x66, 0x01), (0x64, 0x03), (0x00, 0x00), (0x1E, 0x0A)}
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def _safe_seq_counter(start: int = 0x00010000):
    """Yield increasing 4-byte command sequence numbers whose big-endian encoding
    never contains FLAG (0x7e).

    The protocol does not byte-stuff, so a 0x7e inside a forged frame would read
    as a false delimiter; the cloud avoids this with small values, and so must
    we. Starts above the cloud's observed range and wraps rather than overflowing.
    """
    value = start
    while True:
        if FLAG not in value.to_bytes(4, "big"):
            yield value
        value = value + 1 if value < 0xFFFFFFFF else start


def _require_safe_control_bind(host: str) -> None:
    """The control port is unauthenticated and can forge arbitrary device
    commands, so refuse to expose it beyond loopback without an explicit opt-in."""
    if host not in _LOOPBACK and os.environ.get("HESTIA_CONTROL_ALLOW_REMOTE") != "1":
        raise RuntimeError(
            f"refusing to bind the unauthenticated control port to {host!r}; "
            "set HESTIA_CONTROL_ALLOW_REMOTE=1 to override (not recommended)"
        )


# --- Event bus: fan-out of `[1e 09]` activity + discovery diffs to SSE clients ---

_CLOSED_SENTINEL = object()                                  # marker pushed on shutdown


class Subscription:
    """One SSE client's view onto the event bus. ``close()`` is **synchronous**
    (def, not async def) because aiohttp SSE cleanup runs it in the event loop
    without awaiting another task."""

    def __init__(self, bus: "EventBus", queue: asyncio.Queue, sem: asyncio.Semaphore):
        self.bus = bus
        self.queue = queue
        self.sem = sem

    def close(self) -> None:
        if self.queue is None:
            return                                            # idempotent
        self.bus._drop(self.queue)
        self.sem.release()
        self.queue = None


# Max concurrent SSE subscribers. A page reload opens a new stream while the old one still holds its
# slot until the server's next keepalive write detects the disconnect (~HESTIA_SSE_KEEPALIVE s), so a
# burst of reloads (rapid F5) could exhaust a small cap → 429. 32 (was 8) absorbs that for a home box;
# env-tunable. NOTE: a WebSocket would NOT change this — it's connection churn, not the SSE transport.
_SSE_MAX_SUBS = int(_num_env("HESTIA_SSE_MAX_SUBS", 32, 1, 4096))   # ≥1 so the Semaphore is always valid


class EventBus:
    """Loop-owned fan-out for activity / discovery events.

    All methods run in the asyncio loop thread. ``publish`` is non-blocking — a slow
    subscriber's full queue silently drops the event rather than back-pressuring
    the proxy/standalone session. ``close()`` forces a ``_CLOSED_SENTINEL`` into
    every subscriber queue, draining one stale event if needed so the sentinel
    reaches even a full-queue subscriber — guarantees clean SSE handler exit on shutdown."""

    def __init__(self, max_subs: int = _SSE_MAX_SUBS):
        self._subs: "set[asyncio.Queue]" = set()
        self._sem = asyncio.Semaphore(max_subs)
        self._closing = False

    async def try_subscribe(self, maxsize: int = 64) -> "Subscription | None":
        """Returns ``None`` if the cap is reached or the bus is closing; else a
        ready subscription. Double-checks ``_closing`` after the acquire to
        avoid handing out a subscription the shutdown sentinel has missed."""
        if self._closing or self._sem.locked():
            return None
        await self._sem.acquire()
        if self._closing:  # NOSONAR S2583: close() flips _closing on another task while we await the semaphore — concurrency re-check, not dead code
            self._sem.release()
            return None
        q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._subs.add(q)
        return Subscription(self, q, self._sem)

    def _drop(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def publish(self, event) -> None:
        if self._closing:
            return                                            # deterministic post-close no-op
        for q in self._subs:                                  # sync loop (no await) → no concurrent unsubscribe can mutate the set mid-iteration
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass                                          # slow consumer; never back-pressure publisher

    def close(self) -> None:
        """Push ``_CLOSED_SENTINEL`` into every subscriber queue so SSE handlers
        wake from ``_wait_event`` and exit cleanly. If a queue is full, drain
        one event to make room — the operator's shutdown intent takes priority
        over a pending activity event."""
        self._closing = True
        for q in self._subs:                                  # sync loop (no await) → set can't change mid-iteration
            while True:
                try:
                    q.put_nowait(_CLOSED_SENTINEL)
                    break
                except asyncio.QueueFull:
                    try:
                        q.get_nowait()                        # drop one stale event
                    except asyncio.QueueEmpty:                # racy emptied → give up
                        break


@dataclass
class ProxyConfig:
    """Where the proxy listens and what it dials upstream."""
    listen_host: str = LISTEN_HOST
    listen_port: int = LISTEN_PORT
    cloud_host: str = CLOUD_HOST
    cloud_port: int = CLOUD_PORT
    control_host: str = CONTROL_HOST
    control_port: int = CONTROL_PORT
    registry_path: str = REGISTRY_PATH
    automations_path: str = AUTOMATIONS_PATH
    web_host: str = WEB_HOST
    web_port: int = WEB_PORT
    # False while ``cloud_host`` is only the seed because startup DoH failed (e.g. the box
    # booted before its WAN came up); a later upstream failure then re-resolves.
    cloud_resolved: bool = True
    cloud_retry_at: float = -math.inf     # monotonic time of the last re-resolve attempt
    cloud_refresh: "asyncio.Future | None" = None   # the one in-flight re-resolve, shared by all sessions


@dataclass
class ProxyRuntime:
    """Shared mutable state for one running proxy (replaces module globals).

    `save_lock` serialises every registry write so two `os.replace` operations
    can never race — without it, the default `ThreadPoolExecutor` runs writes
    concurrently and a stale autosave snapshot can clobber a fresh user edit."""
    state: State = field(default_factory=State)
    sessions: list = field(default_factory=list)
    classifier: Classifier = field(default_factory=Classifier)
    registry: Registry = field(default_factory=lambda: Registry(REGISTRY_PATH))
    save_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    inactive_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    event_bus: EventBus = field(default_factory=EventBus)
    # Which session implementation is running — automations carry a `modes` allow-list so
    # a rule can opt out of one mode (e.g. skip proxy if it duplicates a cloud automation).
    mode: str = "proxy"
    engine: AutomationEngine = field(
        default_factory=lambda: AutomationEngine(AutomationStore(AUTOMATIONS_PATH)))
    # Location for `sun` triggers (decimal degrees, N/E positive); default from HESTIA_LAT/LON env,
    # None when unset/invalid → sun rules are skipped. The engine reads these in `on_time`.
    lat: "float | None" = HESTIA_LAT
    lon: "float | None" = HESTIA_LON
    # Flipper IR transmit backlog. Created in ``main()`` only when ``HESTIA_FLIPPER`` is enabled; ``None``
    # otherwise, so every IR entry point (the ``ir`` control op, ``_ir_worker``, the engine's ``_fire``)
    # degrades to a clean no-op in BOTH proxy and standalone modes when the feature is off. FIFO of
    # ``(ir_file, button, future|None)`` drained by ``_ir_worker``.
    ir_queue: "asyncio.Queue | None" = None
    # SQLite audit-log engine (#56). Set in ``main()`` (the DB always exists post-boot); ``None`` in
    # tests / bare runtimes, where ``_audit`` degrades to a clean no-op. Used off the event loop.
    audit_engine: "object | None" = None
    # Thermostat confirmation poll (standalone): nodes the user just commanded + a single debounced
    # monotonic deadline. A thermostat SET adds the node + (re)sets the deadline (collapse: rapid changes
    # → ONE poll after the last one). The confirm poller drains these; there is no blind periodic poll.
    thermostat_confirm: set = field(default_factory=set)
    thermostat_confirm_at: float = 0.0
    # Blind cover confirm + retry (standalone): node → {value, due (monotonic), tries}. A cover command
    # arms/refreshes the entry; the confirm watcher re-sends if the blind doesn't report ~value in time.
    cover_confirm: dict = field(default_factory=dict)
    # 433 MHz device discovery: in-memory roll-up of every decoded rtl_433 packet (the local-433
    # feeder filters to one sensor; this captures all of them). Display-only; reset on restart.
    rf433: Rf433Registry = field(default_factory=Rf433Registry)
    # Event sightings of nodes neither registered nor on the gateway roster: node → monotonic
    # timestamps. A node is admitted only after NEW_NODE_MIN_SIGHTINGS within NEW_NODE_WINDOW_S.
    pending_nodes: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._seq = _safe_seq_counter()

    def next_seq(self) -> int:
        return next(self._seq)


def summarize(frame: Frame) -> str:
    """One compact line for live logging (Frame.__str__ is multi-line/verbose)."""
    if len(frame.body) < 4:
        return f"[short] {frame.body.hex()}"
    tname = FRAME_TYPES.get(frame.type, f"{frame.type:#04x}")
    tlvs = " ".join(f"{t.tag:#06x}={t.value.hex()}" for t in frame.tlvs())
    bad = "" if frame.checksum_ok else " !cksum"
    return f"[{tname} c{frame.cmd:02x}]{bad} {tlvs}".rstrip()


async def _close(writer: "asyncio.StreamWriter | None") -> None:
    if writer is None:
        return
    try:
        writer.close()
        await writer.wait_closed()
    except OSError:
        pass


def _event_node(frame: Frame) -> "bytes | None":
    return tlv_value(frame, 0x0047) if (frame.type, frame.cmd) == (0x1E, 0x09) else None


# The gateway occasionally emits a checksum-valid `[1e 09]` whose node byte has a flipped bit
# (seen 2026-08-12: node 9 also reported as 73 = 9|0x40 and 137 = 9|0x80). Each such phantom
# shows up once, so a node that is neither registered nor on the roster must be seen a few
# times before it may create a registry entry, state, or fire automations. The window is a day
# so a genuinely new but quiet sensor (a door contact, a rarely-pressed button) still gets in.
NEW_NODE_MIN_SIGHTINGS = 3
NEW_NODE_WINDOW_S = 86400.0


_SCENE_PRESS_PREFIXES = (b"\x2b\x01", b"\x5b\x03")   # scene activation / central scene


def _is_scene_press(frame: Frame) -> bool:
    return (tlv_value(frame, 0x0046) or b"")[:2] in _SCENE_PRESS_PREFIXES


def _admit_event_node(rt, frame: Frame) -> bool:
    """Return False for a `[1e 09]` from a node that hasn't earned a registry entry yet. An empty
    registry (first run, nothing learned) has no baseline to protect, so everything is admitted."""
    node_b = _event_node(frame)
    if not node_b or not rt.registry.nodes:
        return True
    node = node_b[0]
    if str(node) in rt.registry.nodes or node in rt.classifier.roster:
        rt.pending_nodes.pop(node, None)
        return True
    now = time.monotonic()
    seen = [t for t in rt.pending_nodes.get(node, ()) if now - t < NEW_NODE_WINDOW_S] + [now]
    if len(seen) >= NEW_NODE_MIN_SIGHTINGS:
        rt.pending_nodes.pop(node, None)
        log.info("admitting new node %#04x after %d sightings", node, len(seen))
        return True
    rt.pending_nodes[node] = seen
    log.warning("ignoring event from unknown node %#04x (%d/%d sightings) — possible corrupt frame",
                node, len(seen), NEW_NODE_MIN_SIGHTINGS)
    return False


def _log_state_changes(node_b: bytes, changed: dict) -> None:
    for key, value in changed.items():
        log.info("  ~ [%#04x] %s = %s", node_b[0], key, value)


def dispatch_alarm_state(rt, node_b: "bytes | None", changed: dict) -> "asyncio.Task | None":
    """Forward door/PIR fields to the alarm engine, including the first discovery frame."""
    if not changed or not node_b:
        return
    engine = getattr(rt, "alarm_engine", None)
    if engine is None:
        return
    try:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            return engine.queue_state(node_b[0], changed)
        engine.handle_state(node_b[0], changed)
    except Exception:
        log.exception("alarm trigger failed")


def publish_device(rt, event: dict) -> None:
    """Publish a live event of one device, unless the device is inactive: the clients don't have it."""
    if not is_inactive(rt.registry, event["node"]):
        rt.event_bus.publish(event)


def _publish_proxy_events(rt, frame: Frame, node_b: "bytes | None", changed: dict, scene) -> None:
    if _feed_discovery(rt, frame):          # identity changed → full refetch
        rt.event_bus.publish({"type": "discovery_changed"})
    elif changed and node_b:               # live value(s) → cheap cell patch
        publish_device(rt, {"type": "state", "node": node_b[0], "fields": changed})
    dispatch_alarm_state(rt, node_b, changed)
    if node_b:
        event = {"type": "activity", "node": node_b[0], "ts": time.time()}
        if scene:                           # function-button scene rides the flash
            event["scene"] = scene
        publish_device(rt, event)           # heatmap: row flashes (every event)


def _switch_op_from_payload(node: int, data: bytes) -> "dict | None":
    """The control op a command payload actuates — the ``0x0046`` of a ``[1e 07]`` SET, or a ``[1e 32]``
    scene-batch element body — for the fields hestia echoes OPTIMISTICALLY because the device never
    reports them (binary switch / 2-gang only ACK) or reports them unreliably: thermostat POWER's
    ``40 03`` mode report is poll-only, and a live capture showed the ``43 03`` SETPOINT report is
    frequently missing too (so a report-only setpoint left the UI pinned to a stale value). Cover /
    level → None (the device reports those reliably and fast, so we trust the report)."""
    if data[:2] == b"\x25\x01" and len(data) >= 3:                  # binary switch SET: 25 01 <ff/00>
        return {"op": "switch", "node": node, "on": data[2] == 0xFF}
    if data[:2] == b"\x60\x0d" and len(data) >= 7 and data[4:6] == b"\x25\x01":  # 2-gang SET: 60 0d 00 <ep> 25 01 <v>
        return {"op": "switch", "node": node, "endpoint": data[3], "on": data[6] == 0xFF}
    if data[:2] == b"\x40\x01" and len(data) >= 3:                  # thermostat power SET: 40 01 <01/00>
        return {"op": "thermostat_power", "node": node, "on": data[2] != 0x00}
    if data[:2] == b"\x43\x01" and len(data) >= 6:                  # thermostat setpoint SET: 43 01 01 22 <°×10 BE>
        return {"op": "thermostat", "node": node, "celsius": int.from_bytes(data[4:6], "big") / 10}
    return None


def _thermostat_node_from_frame(frame) -> "int | None":
    """The node id if this ``[1e 07]`` frame is a thermostat SET — power (``40 01``) or setpoint
    (``43 01``) — so a debounced confirmation poll can be scheduled. None otherwise. Deliberately
    EXCLUDES the GETs hestia itself sends (``40 02`` mode / ``31 04`` temp), so a confirm poll can never
    re-trigger another confirm poll."""
    if (frame.type, frame.cmd) != (0x1E, 0x07):
        return None
    node_b = tlv_value(frame, 0x0047)
    data = tlv_value(frame, 0x0046)
    if not (node_b and data):
        return None
    if data[:2] in (b"\x40\x01", b"\x43\x01"):
        return node_b[0]
    return None


def _scene_batch_ops(frame) -> list:
    """The switch / 2-gang ops bundled in a ``[1e 32]`` scene batch's ``0x005a`` element block — e.g.
    the Keemple app's "all lights on/off", which is NOT individual ``[1e 07]`` commands but one batch.
    Each element is ``<idx> <01> <cmdlen> <node> <cmd-payload>``, the payload being the same SET form a
    ``[1e 07]`` carries. A truncated trailing element stops the walk."""
    elements = tlv_value(frame, 0x005A)
    ops: list = []
    if not elements:
        return ops
    i = 0
    while i + 4 <= len(elements):
        cmdlen = elements[i + 2]
        payload = elements[i + 4: i + 4 + cmdlen]
        if len(payload) < cmdlen:                                  # truncated trailing element
            break
        op = _switch_op_from_payload(elements[i + 3], payload)     # elements[i+3] = the node
        if op is not None:
            ops.append(op)
        i += 4 + cmdlen
    return ops


def _command_ops_from_frame(frame) -> list:
    """Every switch / 2-gang / thermostat (power + setpoint) state change a cloud→device command frame
    would actuate — so proxy mode learns it from the cloud/app (those relays only ACK ``[1e 08]``, never
    report ``[1e 09]``): a single ``[1e 07]`` SET, or each element of a ``[1e 32]`` scene batch.
    Cover/level → skipped (the device reports those reliably)."""
    if (frame.type, frame.cmd) == (0x1E, 0x07):
        node_b = tlv_value(frame, 0x0047)
        data = tlv_value(frame, 0x0046)
        if node_b and data:
            op = _switch_op_from_payload(node_b[0], data)
            return [op] if op is not None else []
        return []
    if (frame.type, frame.cmd) == (0x1E, 0x32):
        return _scene_batch_ops(frame)
    return []


def _echo_command_frame(rt, raw: bytes) -> None:
    """Echo the switch/2-gang/thermostat state a command frame hestia JUST WROTE to a device produces —
    those relays only ACK (never report ``[1e 09]``), and thermostats report mode/setpoint poll-only or
    unreliably, so without this a hestia-sent change (UI control, a fired automation, a scheduled rule)
    would never reach State / the live UI. Called AFTER a successful write, so a dropped or failed send
    can never fake a state change.

    The Deframer yields ONLY checksum-valid frames, so a ``raw`` control-op frame the device would
    ignore (bad checksum / no flags) yields nothing here and can't fake state. Cover/level/thermostat
    commands echo nothing (they report their own state). A ``[1e 32]`` scene batch echoes each of its
    bundled switch/2-gang elements (see ``_command_ops_from_frame`` / ``_scene_batch_ops``)."""
    for body in Deframer().feed(raw):
        frame = Frame(body)
        for op in _command_ops_from_frame(frame):
            _publish_command_state(rt, op)
        node = _thermostat_node_from_frame(frame)         # thermostat SET → (debounced) confirm poll
        if node is not None:
            _note_thermostat_command(rt, node)


def _arm_pending_scene(session, node_b: "bytes | None", scene, direction: str) -> None:
    if scene and node_b and direction == "D->C":  # press → await its cloud reaction
        session._pending_scene = (node_b[0], scene["id"], time.monotonic())


def _proxy_engine_injects(rt, node_b: "bytes | None", changed: dict, scene, direction: str) -> list:
    # Automations: only device->cloud reports yield changed/scene, so gate on D->C
    # (belt-and-suspenders + skips per-heartbeat iteration).
    if direction == "D->C" and node_b and (changed or scene):
        return rt.engine.on_event(rt, node_b[0], changed, scene)
    return []


class ProxySession:
    """One device↔cloud pairing: raw relay both ways plus a decoding tap."""

    def __init__(self, rt, dev_reader, dev_writer, cloud_host, cloud_port, config=None):
        self.rt = rt
        self.config = config              # lets a failed dial re-resolve a seed-only upstream
        self.dev_reader = dev_reader
        self.dev_writer = dev_writer
        self.cloud_host = cloud_host
        self.cloud_port = cloud_port
        self.peer = dev_writer.get_extra_info("peername")
        # A function-button press (D->C) awaiting its cloud scene reaction (C->D),
        # as (node, scene_id, monotonic_ts). Session-local: the press and its batch
        # both flow through THIS session's _observe, so a press can never be matched
        # to another stream's traffic, and it is discarded with the session.
        self._pending_scene = None

    async def _dial(self):
        try:
            return await asyncio.open_connection(self.cloud_host, self.cloud_port)
        except OSError:
            log.exception("upstream %s:%d unreachable for %s",
                          self.cloud_host, self.cloud_port, self.peer)
            return None

    async def run(self) -> None:
        conn = await self._dial()
        if conn is None and self.config is not None:
            await _refresh_cloud(self.config)
            if self.config.cloud_host != self.cloud_host:  # seed was stale (re-resolved by us or a
                self.cloud_host = self.config.cloud_host   # concurrent session) — retry once
                conn = await self._dial()
        if conn is None:
            await _close(self.dev_writer)
            return
        cloud_reader, cloud_writer = conn

        log.info("+ device %s <-> cloud %s:%d", self.peer, self.cloud_host, self.cloud_port)
        self.rt.sessions.append(self)
        up = asyncio.create_task(self._pump(self.dev_reader, cloud_writer, "D->C"))
        down = asyncio.create_task(self._pump(cloud_reader, self.dev_writer, "C->D"))
        try:
            done, _ = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if exc is not None:
                    log.warning("pump for %s failed: %r", self.peer, exc)
        finally:
            for task in (up, down):
                task.cancel()
            await asyncio.gather(up, down, return_exceptions=True)
            await _close(cloud_writer)
            await _close(self.dev_writer)
            self.rt.sessions.remove(self)   # always present once we reach here
            log.info("- device %s", self.peer)

    async def _pump(self, reader, writer, direction) -> None:
        """Relay raw bytes from reader to writer, tapping a decoded copy."""
        deframer = Deframer()
        while True:
            data = await reader.read(4096)
            if not data:
                break
            writer.write(data)            # verbatim — the stream is never rebuilt
            await writer.drain()
            for body in deframer.feed(data):
                for raw in self._observe(Frame(body), direction):
                    await self.inject_to_device(raw)   # automation actions -> the DEVICE,
                                                       # never `writer` (cloud-bound for D->C)

    def _observe(self, frame: Frame, direction: str) -> "list[bytes]":
        if len(frame.body) < 4:           # a mis-split / corrupt fragment
            log.debug("%s [short] %s", direction, frame.body.hex())
            return []
        level = logging.DEBUG if (frame.type, frame.cmd) in _NOISE else logging.INFO
        log.log(level, "%s %s", direction, summarize(frame))
        if not frame.checksum_ok:         # don't act on a corrupt frame
            return []
        if not _admit_event_node(self.rt, frame):   # a likely bit-flipped phantom node
            if direction == "D->C" and _is_scene_press(frame):
                self._pending_scene = None  # the cloud may react to THIS (forwarded) press — never
            return []                       # learn that batch under an earlier, known button
        changed = self.rt.state.apply(frame)
        node_b = _event_node(frame)
        if node_b:                        # changed is only ever non-empty here
            _log_state_changes(node_b, changed)
        scene = changed.pop("scene", None)   # a button press: an event, not state
        _arm_pending_scene(self, node_b, scene, direction)
        _publish_proxy_events(self.rt, frame, node_b, changed, scene)
        if direction == "C->D":              # cloud/app commanded switch(es) — echo (relays don't report)
            for cmd_op in _command_ops_from_frame(frame):   # a single SET or a whole scene batch (all-lights)
                _publish_command_state(self.rt, cmd_op)
        self._capture_scene_batch(frame, direction)
        return _proxy_engine_injects(self.rt, node_b, changed, scene, direction)

    def _capture_scene_batch(self, frame: Frame, direction: str) -> None:
        """Learn the cloud's reaction to a function-button press so standalone mode
        can replay it (§5.7a). When a batch ``[1e 32]`` (cloud->device) arrives within
        ``SCENE_CAPTURE_WINDOW`` of a press, store its ``0x005a`` element block keyed by
        ``(node, scene_id)``. First eligible batch wins, then the pending press is
        consumed; a ``[1e 32]`` with no ``0x005a`` leaves the press pending, and a stale
        press (outside the window) is inert. Only checksum-valid frames reach here.

        Heuristic limit: one pending slot per session means two presses on *different*
        nodes within the window can cross-attribute the batch. The window is short, a
        human presses one button at a time, re-pressing re-learns, and replay is
        standalone-only — so a mis-learn cannot actuate until the operator verifies it
        via the ``scenes`` control op and the "learned scene" log line."""
        if direction != "C->D" or (frame.type, frame.cmd) != (0x1E, 0x32):
            return
        pend = self._pending_scene
        if not pend:
            return
        if time.monotonic() - pend[2] > SCENE_CAPTURE_WINDOW:
            self._pending_scene = None               # stale press → forget it (explicit lifecycle)
            return
        elements = tlv_value(frame, 0x005A)
        if not elements:                             # not a switch-batch; leave the press pending
            return
        if self.rt.registry.record_scene(pend[0], pend[1], elements.hex()):
            log.info("learned scene %d for node %#04x (%d-byte batch)",
                     pend[1], pend[0], len(elements))
        self._pending_scene = None                   # first eligible batch consumed

    async def inject_to_device(self, raw: bytes) -> None:
        self.dev_writer.write(raw)
        await self.dev_writer.drain()
        log.info("INJECT -> %s %s", self.peer, raw.hex())
        _echo_command_frame(self.rt, raw)            # post-send: a switch/2-gang set never reports — echo it


# --- Control: newline-JSON op -> forged command injected to the device --------

def build_command(rt, op) -> bytes:
    """Translate one control op into a complete device-command frame. A ``cover`` op (every path — control,
    scene, automation — builds through here) also arms a confirm+retry so a dropped blind command re-sends."""
    if not isinstance(op, dict):
        raise ValueError("expected a JSON object")
    handler = _OPS.get(op.get("op"))
    if handler is None:
        raise ValueError(f"unknown op {op.get('op')!r}")
    frame = handler(rt, op)                       # validates node/value (raises before we arm anything)
    if op.get("op") == "cover":
        _note_cover_command(rt, _int(op["node"]), _int(op["value"]))
    return frame


def _switch_command(rt, op) -> bytes:
    endpoint = op.get("endpoint")
    if endpoint is not None:
        return commands.set_endpoint_switch(
            rt.next_seq(), _int(op["node"]), _int(endpoint), _bool(op["on"]))
    return commands.set_switch(rt.next_seq(), _int(op["node"]), _bool(op["on"]))


_OPS = {
    "raw": lambda rt, op: bytes.fromhex(op["hex"]),
    "cover": lambda rt, op: commands.set_cover(rt.next_seq(), _int(op["node"]), _int(op["value"])),
    "level": lambda rt, op: commands.set_level(rt.next_seq(), _int(op["node"]), _int(op["value"])),
    "switch": _switch_command,
    "lights": lambda rt, op: commands.set_lights(rt.next_seq(), [(_int(c), _int(v)) for c, v in op["channels"]]),
    "thermostat": lambda rt, op: commands.set_thermostat(rt.next_seq(), _int(op["node"]), float(op["celsius"])),
    "thermostat_power": lambda rt, op: commands.set_thermostat_power(rt.next_seq(), _int(op["node"]), _bool(op["on"])),
}


def _iso(ts: "float | None") -> "str | None":
    """An epoch (secs) as a UTC ISO-8601 ``...Z`` string — the same shape as a registry ``last_seen`` so
    the web client can diff it against the wall clock. ``None`` passes through (no sample yet)."""
    return None if ts is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _battery_warn_enabled() -> bool:
    raw = os.environ.get("HESTIA_RTL433_BATTERY_WARN")
    return RTL433_BATTERY_WARN if raw is None else _truthy_env(raw)


def globals_snapshot(state: State, *, include_crib_extras: bool = True,
                     battery_warn: "bool | None" = None) -> dict:
    """The node-less GLOBAL fields — surfaced to the dashboard (``/api/discovery``) and the ``state``
    control op. ``crib_temp`` / ``outdoor_temp`` are °C automation fields; ``crib_humidity`` /
    ``outdoor_humidity`` are display-only %RH companions from the local 433 feeder (no rule trigger).
    ``crib_temp_ts`` / ``outdoor_temp_ts`` (ISO ts of the last sample) + ``crib_battery_ok`` /
    ``outdoor_battery_ok`` (433 battery flags) drive the freshness / low-battery badges.
    ``crib_humidity`` and ``crib_battery_ok`` are contract-gated (0.62.0) and omitted when
    ``include_crib_extras`` is ``False``; ``crib_battery_ok`` is also omitted unless
    ``HESTIA_RTL433_BATTERY_WARN`` is enabled. ``None`` when the relevant poller is off / has no
    sample → JSON ``null``; the UI renders "—"."""
    snap = {
        "crib_temp": state.crib_temp,
        "crib_temp_ts": _iso(state.crib_temp_ts),
        "outdoor_temp": state.outdoor_temp,
        "outdoor_humidity": state.outdoor_humidity,
        "outdoor_temp_ts": _iso(state.outdoor_temp_ts),
        "outdoor_battery_ok": state.outdoor_battery_ok,
    }
    if include_crib_extras:
        snap["crib_humidity"] = state.crib_humidity
        warn = _battery_warn_enabled() if battery_warn is None else battery_warn
        if warn:
            snap["crib_battery_ok"] = state.crib_battery_ok
    return snap


def state_snapshot(state: State) -> dict:
    def hexkeys(mapping):
        return {f"{k:#04x}": v for k, v in mapping.items()}
    return {
        "doors": hexkeys(state.doors),
        "motion": hexkeys(state.motion),
        "levels": hexkeys(state.levels),
        "switches": hexkeys(state.switches),
        "thermostat_setpoint": hexkeys(state.thermostat_setpoint),
        "thermostat_on": hexkeys(state.thermostat_on),
        "temperature": hexkeys(state.temperature),
        # multi-gang: node→{ep:on}; stringify both key levels for clean JSON.
        "gang": {f"{n:#04x}": {str(ep): on for ep, on in eps.items()} for n, eps in state.gang.items()},
        # TCP control socket has no contract-version negotiation — omit 0.62+ crib extras.
        "globals": globals_snapshot(state, include_crib_extras=False),
    }


def _feed_discovery(rt, frame) -> bool:
    """Tap one frame into device-type discovery. Only the *affected* nodes get
    mirrored to the registry: every roster node on a `[1e 15]`, the single
    `0x0047` node on a `[1e 09]` event, and nothing for other frames — so a
    heartbeat doesn't churn 22 entries' `last_seen` or dirty the file.

    Returns True iff a node's discovery *identity* (new node / type / power /
    battery) changed — the caller publishes a full `discovery_changed` then, vs a
    cheap `state` delta for a pure live-state change."""
    rt.classifier.ingest_roster(frame)
    rt.classifier.observe(frame)
    if (frame.type, frame.cmd) == (0x1E, 0x15):
        affected = list(rt.classifier.nodes.keys())
    elif (frame.type, frame.cmd) == (0x1E, 0x09):
        node_b = tlv_value(frame, 0x0047)
        affected = [node_b[0]] if node_b else []
    else:
        return False
    report = rt.classifier.report()
    identity_changed = False
    for node in affected:
        info = report[node]   # classifier.observe/ingest_roster already added the node
        observed = rt.registry.observe(node, info["type"], info["confidence"],
                                       info.get("power"), info.get("battery"))
        latched = bool(rt.state.gang.get(node)) and rt.registry.set_multi_channel(node, True)
        if (observed or latched) and not is_inactive(rt.registry, node):
            identity_changed = True   # full scan — every node still mirrored
    return identity_changed


def _safe_int_key(key) -> "int | None":
    """Parse a registry node-key (decimal string) to int; warn + skip if bad."""
    try:
        return int(key)
    except ValueError:
        log.warning("ignoring non-integer registry key %r", key)
        return None


_UNKNOWN = "unknown"


def _discovery_type(cls: dict, reg: dict) -> tuple:
    cls_type, reg_type = cls.get("type"), reg.get("type")
    if reg.get("type_confirmed"):
        return reg_type, reg.get("confidence", "confirmed")
    if cls_type and cls_type != _UNKNOWN:
        return cls_type, cls.get("confidence")
    if reg_type and reg_type != _UNKNOWN:
        return reg_type, reg.get("confidence")
    # Nothing useful → "unknown"; never None — UI shouldn't have to handle null.
    return cls_type or reg_type or _UNKNOWN, cls.get("confidence") or reg.get("confidence") or _UNKNOWN


def _discovery_battery(cls: dict, reg: dict):
    cls_batt = cls.get("battery")
    return cls_batt if cls_batt is not None else reg.get("battery")


def _add_live_state(entry: dict, state: State, node: int) -> None:
    # Live device state (from rt.state, populated by the same `[1e 09]` events
    # that trigger this re-fetch). Always present, null when unseen — so the
    # client has one stable contract and `0`/`False` are never lost. The web
    # UI renders a type-aware "stan" column from these.
    entry["level"] = state.levels.get(node)                  # blind/dimmer 0..99
    entry["switch"] = state.switches.get(node)               # on/off relay
    entry["door"] = state.doors.get(node)                    # "open"/"closed"
    entry["motion"] = state.motion.get(node)                 # PIR: True=motion / False=idle
    entry["setpoint"] = state.thermostat_setpoint.get(node)  # °C target
    entry["thermostat_on"] = state.thermostat_on.get(node)   # bool
    entry["thermostat_last_cmd"] = state.thermostat_last_cmd.get(node)  # wall-clock ts of last SET (or None)
    entry["temperature"] = state.temperature.get(node)       # °C measured
    entry["power_w"] = state.plug_w.get(node)                # plug power, W
    entry["energy_kwh"] = state.plug_kwh.get(node)           # plug cumulative energy, kWh
    entry["voltage_v"] = state.plug_v.get(node)              # plug mains voltage, V
    entry["endpoints"] = state.gang.get(node)                # {ep: on} for a multi-gang switch


def _add_registry_labels(entry: dict, reg: dict) -> None:
    entry["last_seen"] = reg.get("last_seen")             # ISO ts of the last frame from this node (or None)
    if "name" in reg:
        entry["name"] = reg["name"]
    if "room" in reg:
        entry["room"] = reg["room"]
    if "endpoint_names" in reg:                           # per-endpoint labels for a 2-gang switch
        entry["endpoint_names"] = dict(reg["endpoint_names"])   # copy — detach from registry state
    # NOTE: the whole-home opt-out (`exclude_from_all`) is intentionally NOT surfaced in discovery —
    # adding it to DeviceInfo would change the (client-decoded) wire shape and break a strictly-decoding
    # pinned native client. The scene sweep reads the flag straight from the registry instead.


def _discovery_entry(rt, node: int, cls: dict, reg: dict) -> dict:
    dtype, conf = _discovery_type(cls, reg)
    # Battery: live reading wins; else the last-known persisted value (so the
    # column isn't blank right after a restart). 0 % is valid, so test `is not
    # None`, never `or`. A node that ever reports a battery level IS battery-
    # powered — that overrides the roster flag, which mislabels battery FLiRS
    # devices (thermostats) as mains.
    battery = _discovery_battery(cls, reg)
    entry = {
        "power": "battery" if battery is not None else (cls.get("power") or reg.get("power")),
        "type": dtype,
        "confidence": conf,
        "battery": battery,
    }
    _add_live_state(entry, rt.state, node)
    _add_registry_labels(entry, reg)
    return entry


def _merged_discovery(rt, *, inactive: bool = False) -> dict:
    """Merge the classifier's inference with the user registry. Canonical
    decimal-string keys. Precedence per field:
    - registry wins on a *user-confirmed* type / name / room;
    - otherwise the classifier wins when it has a real (non-`unknown`) type;
    - otherwise the registry's stored type (e.g. inferred in a previous session)
      survives — so restarting before classification re-runs doesn't lose data.
    Holds either the active devices or, with ``inactive``, the ones an admin marked as inactive."""
    report = rt.classifier.report()                       # int-keyed
    reg_nodes = rt.registry.nodes                          # str-keyed
    reg_node_ids = {n for n in (_safe_int_key(k) for k in reg_nodes if k != KLIMA_KEY) if n is not None}
    devices = {}
    for node in sorted(set(report) | reg_node_ids):
        if is_inactive(rt.registry, node) is not inactive:
            continue
        cls = report.get(node, {})
        reg = reg_nodes.get(str(node), {})
        devices[str(node)] = _discovery_entry(rt, node, cls, reg)
    return devices


async def _write_and_settle(write_payload, payload) -> "asyncio.CancelledError | None":
    """Run a blocking atomic write (``write_payload(payload)``) off the event loop and
    WAIT for it to settle even across our own cancellation. The executor THREAD can't be
    cancelled, so letting its ``os.replace`` land under the caller's lock is what stops a
    later save from starting a second, racing ``os.replace`` that reorders behind this
    one and clobbers newer state. We wait with ``asyncio.wait`` (NOT ``asyncio.shield``)
    and retrieve the future ourselves — so a cancelled wait never logs a stray
    'exception in shielded future', and the result is never an unretrieved exception.

    On SUCCESS, RETURNS the pending ``CancelledError`` (or ``None``) so the caller can
    bring live state in line with what just landed on disk BEFORE propagating the cancel
    — otherwise disk sits ahead of memory and a *later* write clobbers the durable change.
    On FAILURE, raises: the ``CancelledError`` if a cancel is also pending (so a caller's
    ``except OSError`` can't swallow a shutdown cancel), else the ``OSError``. Shared by
    ``_persist_obj`` and ``_commit_automation`` so both writes are detach-safe identically."""
    loop = asyncio.get_running_loop()
    fut = asyncio.ensure_future(loop.run_in_executor(None, write_payload, payload))
    cancelled = None
    while not fut.done():
        try:
            await asyncio.wait({fut})
        except asyncio.CancelledError as exc:  # NOSONAR S7497: cancel is captured here and re-raised by the caller after the write settles (see docstring)
            cancelled = exc              # remember; keep waiting for the write to settle
    err = fut.exception()                # always retrieve — never an unretrieved-exception leak
    if err is not None:
        raise cancelled or err           # write failed: a pending cancel wins over the OSError
    return cancelled                     # write landed: hand the pending cancel back to the caller


async def _persist_obj(lock, obj) -> None:
    """Single-writer flush of one persistable (a `Registry` or an `AutomationStore` —
    anything with `dirty`/`serialize()`/`write_payload()`). Under `lock` (so no two
    writes can race-overwrite each other), we serialise in the event loop — atomic
    under the GIL, no concurrent-mutation race — then clear `dirty` *before* the await
    so a fresh mutation during the I/O re-arms the next tick rather than being silently
    clobbered when the in-flight write finishes. A transient I/O failure restores
    `dirty` and re-raises; the caller decides whether to log-and-retry (autosave) or
    report failure (a user op).

    The lock-wait re-check skips a redundant write if another caller (the autosave or a
    control op) already flushed our state while we were queued on the lock."""
    async with lock:
        if not obj.dirty:
            return
        payload = obj.serialize()
        obj.dirty = False
        try:
            cancelled = await _write_and_settle(obj.write_payload, payload)
        except (OSError, asyncio.CancelledError):
            obj.dirty = True             # write failed (± cancel) → re-arm for a retry
            raise
        if cancelled is not None:        # write LANDED but we were cancelled: state is saved
            raise cancelled              #   (disk == what we serialised; a concurrent observe()
            #                              during the write left dirty=True on its own) — propagate


async def _persist(rt) -> None:
    """Flush the device registry (see `_persist_obj`)."""
    await _persist_obj(rt.save_lock, rt.registry)


async def _persist_store(rt) -> None:
    """Flush the automations store — shares `save_lock` with the registry so the two
    `os.replace` operations can never interleave."""
    await _persist_obj(rt.save_lock, rt.engine.store)


_UNSET = object()


def _latch_known_multi_channel(rt) -> None:
    """Persist ``multi_channel`` for any node of the registry with cached gang telemetry or per-channel config.

    Telemetry never adds a node: a damaged cache would list a device that doesn't exist. An entry under a key like
    ``"05"`` is skipped, because nothing else finds it either."""
    for key, entry in rt.registry.nodes.items():
        node = None if key == KLIMA_KEY else _safe_int_key(key)
        if node is not None and key == str(node):
            if entry.get("endpoint_names") or entry.get("endpoint_exclude") or rt.state.gang.get(node):
                rt.registry.set_multi_channel(node, True)


def seed_device_state(rt, *, rtl_crib_model=_UNSET) -> None:
    """Best-effort boot seed from the SQLite telemetry cache. Drops cached ``crib_humidity`` when the
    rtl_433 crib route is inactive so a switch back to Tuya never displays stale 433 humidity."""
    from . import store_sql
    snap = store_sql.load_device_state()
    if snap:
        rt.state.load_snapshot(snap)
        crib_model = RTL433_CRIB_MODEL if rtl_crib_model is _UNSET else rtl_crib_model
        if not crib_model and rt.state.crib_humidity is not None:
            rt.state.crib_humidity = None
            rt.state.dirty = True
    _latch_known_multi_channel(rt)


async def _persist_state(rt) -> None:
    """Flush the best-effort live telemetry cache to SQLite, if that backend is active."""
    from . import store_sql
    from .db import _is_sqlite_contention
    if not store_sql._settings_enabled():
        return
    if not rt.state.dirty:
        return
    rt.state.dirty = False
    snapshot = rt.state.to_snapshot()
    loop = asyncio.get_running_loop()
    try:
        ok = await loop.run_in_executor(None, lambda: store_sql.save_device_state(snapshot))
    except Exception as error:
        if _is_sqlite_contention(error):
            log.warning("device-state cache save skipped, database busy")
        else:
            log.exception("device-state cache save failed")
        rt.state.dirty = True
        return
    if not ok:
        rt.state.dirty = True


def _audit(rt, actor, action, *, target=None, detail=None, result=None, executor=None):
    """Schedule a best-effort audit-log append (#56) OFF the event loop, FIRE-AND-FORGET: never
    awaited, so a slow or locked audit DB can't add latency to the action being recorded (a failed
    write is logged in the done-callback). ``actor`` is a username, ``automation:<rule_id>``, or
    ``system``/``anonymous``. No-op (returns None) when ``rt.audit_engine`` is unset. Returns the
    scheduled future (tests await it; callers ignore it)."""
    if rt.audit_engine is None:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None                         # no running loop (best-effort) — also lets the engine call this safely
    from . import store_sql
    fut = loop.run_in_executor(
        executor, lambda: store_sql.append_audit(rt.audit_engine, actor=actor, action=action,
                                                 target=target, detail=detail, result=result, ts=time.time()))
    fut.add_done_callback(functools.partial(_audit_done, action, target))
    return fut


def _audit_done(action, target, fut) -> None:
    """Done-callback for a fire-and-forget audit write. A failure leaves a gap in the household's history, so the log
    says which row is missing (#646)."""
    try:
        exc = fut.exception()
    except asyncio.CancelledError:          # pragma: no cover - a pending audit write cancelled at shutdown
        return
    if exc is not None:
        log.warning("audit write failed: action=%s target=%r", action, target, exc_info=exc)


# Meaningful device state TRANSITIONS to audit as a physical/external change (actor="device"). Telemetry
# (power_w/voltage_v/energy_kwh/temperature) is excluded so a chatty power meter can't flood the log.
_OBSERVED_AUDIT_FIELDS = ("door", "switch", "level", "endpoints", "thermostat_on", "setpoint")


def _audit_observed(rt, node, changed, scene) -> None:
    """Log a physical/external device state change (#56): someone flipped a switch / opened a door, or
    — in proxy mode — the cloud commanded it (hestia relays the cloud frame verbatim and only sees the
    device's resulting report, so the cause shows as ``device``). A change hestia itself caused is also
    recorded by its own user/automation row, so the log shows intent + the observed confirmation."""
    if rt.audit_engine is None:
        return
    for field in _OBSERVED_AUDIT_FIELDS:
        if field in changed:
            _audit(rt, "device", field, target=str(node), detail=str(changed[field])[:64], result="reported")
    if scene:
        _audit(rt, "device", "scene", target=str(node), result="reported")


def _install_term_handler(loop, task) -> bool:
    """Route SIGTERM into the same graceful unwind as SIGINT: cancel the running
    ``main`` task so the persist-on-exit ``finally`` runs and state is flushed.

    ``docker stop`` and ``systemctl stop`` send SIGTERM, whose default disposition
    terminates the process immediately — skipping the shutdown save (only the
    ~30 s autosave caps the loss, so a just-graduated mode or fresh rule edit can be
    lost). Cancelling the main task delivers one ``CancelledError`` where ``_serve``
    waits, exactly the shape the SIGINT path already relies on.
    Best-effort and idempotent for a single TERM: returns ``False`` where a signal
    handler can't be installed (non-main thread, or a platform such as Windows
    without ``add_signal_handler``)."""
    try:
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
        return True
    except (RuntimeError, ValueError):           # NotImplementedError ⊂ RuntimeError
        return False


async def _commit_automation(rt, change, *, guard=None, check=None):
    """Durably create/replace/delete a rule, transactionally. Holding `save_lock` for
    the whole operation, we snapshot the *current* live rules (so concurrent commits can't
    lose each other's writes), apply `change(candidate) -> touched_id` to a copy, persist
    that copy, and only then swap it into the live engine and settle that rule's loop-guard
    state (`AutomationEngine.settle_runtime`). A failed write therefore raises with the
    engine completely untouched — a rule the client is told failed never went live, and no
    other rule's edge/debounce is disturbed. The new rule is invisible to `on_event` until
    after the bytes are on disk, so it cannot actuate during the write window. `change`
    returning ``None`` means "no change" (e.g. deleting an absent id) — decided inside the
    lock so a concurrent double-delete is linearizable, not a KeyError; we then write
    nothing and return ``None``. Returns the touched id, or ``None`` for a no-op.

    ``guard`` is awaited first, under the lock, and what it raises aborts the commit: a caller
    whose permission may end while it waits for the lock checks it there. ``check(session)`` does the same in the
    transaction that saves the rules (SQLite persistence only); what it raises is the cause of an ``OSError``."""
    store = rt.engine.store
    async with rt.save_lock:
        if guard is not None:
            await guard()
        candidate = dict(store.rules)
        touched = change(candidate)
        if touched is None:              # nothing to do (decided under the lock)
            return None
        payload = store.serialize_rules(candidate)
        # Detach-safe write (see `_write_and_settle`): a cancel can't leave the executor
        # thread racing a later os.replace, and a landed-but-cancelled write is reported
        # back so we still swap live state below — keeping disk and memory in agreement so
        # a *later* commit (which snapshots `store.rules`) can't clobber the durable change.
        write = store.write_payload if check is None else functools.partial(store.write_payload, check=check)
        cancelled = await _write_and_settle(write, payload)
        before = store.rules.get(touched)
        store.rules = candidate          # swap live only after the durable write (even on cancel)
        rt.engine.settle_runtime(touched, before)
        store.dirty = False              # live now equals what we just wrote
        if cancelled is not None:        # write landed + live state synced → now propagate the cancel
            raise cancelled
        return touched


async def _flush_household_levels(rt) -> None:
    """Persist dirty household-rule levels under ``rt.save_lock`` (cancel-safe via ``_write_and_settle``)."""
    from .automations import household_timing_hash

    eng = rt.engine
    if not eng._household_levels_dirty:
        return
    async with rt.save_lock:
        if not eng._household_levels_dirty:
            return
        if eng._household_levels_writer is None:
            eng._household_levels_dirty = False
            return
        snapshot = {
            rid: (thash, lvl)
            for rid, (thash, lvl) in eng._household_levels.items()
            if rid in eng.store.rules and eng.store.rules[rid].trigger["type"] == "household"
            and household_timing_hash(eng.store.rules[rid]) == thash
        }
        eng._household_levels = dict(snapshot)
        eng._household_levels_dirty = False
        try:
            cancelled = await _write_and_settle(eng._write_household_levels_checked, snapshot)
        except (OSError, asyncio.CancelledError):
            eng._household_levels_dirty = True
            raise
        if cancelled is not None:
            raise cancelled


async def _flush_household_levels_shutdown(rt) -> None:
    """Best-effort final flush of dirty household-rule levels on scheduler/server stop; never blocks shutdown."""
    try:
        await _flush_household_levels(rt)
    except OSError:
        log.exception("final household levels save failed at shutdown")


async def _autosave(rt, interval: float = AUTOSAVE_SECS) -> None:
    """Periodic flush — saves the registry and the automations store *independently*
    (a failed store flush that restores its `dirty` is retried next tick even when the
    registry is clean, and vice versa), off the event loop, surviving a transient I/O
    error so the loop keeps running."""
    while True:
        await asyncio.sleep(interval)
        for persist, obj in ((_persist, rt.registry), (_persist_store, rt.engine.store),
                             (_persist_state, rt.state)):
            if not obj.dirty:
                continue
            try:
                await persist(rt)
            except OSError:
                log.exception("autosave failed — will retry in %ss", interval)


async def _inject(rt, frames, source: str = "scheduler", pace: bool = True) -> bool:
    """Inject automation frames to the current device session: no device connected → drop + warn (not
    deferred); a per-frame OSError is logged and aborts the rest (the session is broken). Shared by the
    scheduler and the niania poller — ``source`` tags the log lines so an incident is traced to the
    right producer (the scheduler tests pin the default ``"scheduler"`` wording). ``pace`` spaces a
    multi-frame burst so back-to-back frames don't wedge the gateway — left on for command bursts
    (automations), turned OFF for GET-poll reads (the thermostat confirm), which don't need it.
    Returns ``True`` iff ``frames`` is empty or every frame reached ``inject_to_device``."""
    if not frames:
        return True
    session = rt.sessions[-1] if rt.sessions else None
    if session is None:
        log.warning("%s: dropping %d automation frame(s) — no device connected", source, len(frames))
        return False
    for i, raw in enumerate(frames):
        if pace and i > 0 and INJECT_GAP_SECS > 0:
            await asyncio.sleep(INJECT_GAP_SECS)   # pace the burst so back-to-back frames don't wedge the gateway
        try:
            await session.inject_to_device(raw)
        except OSError as exc:
            log.warning("%s inject failed (%d of %d frame(s) not sent): %r",
                        source, len(frames) - i, len(frames), exc)
            return False
    return True


async def _scheduler_loop(rt, now, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        moment = now()
        has_household = rt.engine.uses_household(rt.mode)
        if has_household:
            alarm_eng = getattr(rt, "alarm_engine", None)
            h_state = (
                await asyncio.to_thread(alarm_eng.household_presence)
                if alarm_eng is not None else "unknown"
            )
            rt.engine.set_household_state(h_state)
        else:
            rt.engine.set_household_state("unknown")
        frames = rt.engine.on_time(rt, moment)
        if rt.engine.has_presence_rules():          # skip the lease read entirely when unused
            frames += rt.engine.on_presence(rt, read_present_macs(LEASES_PATH, moment.timestamp()))
        await _inject(rt, frames)
        if has_household and rt.sessions:
            await rt.engine.run_household(rt, moment, _inject)
        if has_household or rt.engine._household_levels_dirty:
            try:
                await _flush_household_levels(rt)
            except OSError:
                pass


async def _scheduler(rt, now=datetime.datetime.now, interval: float = SCHEDULER_SECS) -> None:
    """Wall-clock scheduler for time/sun/presence/household automations. Wakes every `interval` seconds
    (< 60 so each minute is observed at least once; the engine's minute-slot dedup makes the
    extra ticks idempotent), asks the engine which time/sun rules are due — and, when any
    `presence` rule exists, reads the DHCP lease file and asks for presence (arrive/leave) edges;
    when any enabled rule for ``rt.mode`` uses ``household``, reads stored phone presence off-loop
    and commits rising-edge ``True`` levels only after gateway delivery — then injects actions to
    the current device session. `now` is injectable so the loop is unit-testable. Survives an inject
    failure: it logs and waits for the next tick."""
    try:
        await _scheduler_loop(rt, now, interval)
    finally:
        await _flush_household_levels_shutdown(rt)


async def _apply_global(rt, field: str, value, source: str, *, with_timestamp: bool = False,
                        extra_fields: "dict | None" = None,
                        post_fields: "dict | None" = None,
                        dirty: bool = False) -> None:
    """Record a fresh GLOBAL field sample into ``State``, publish a live ``globals`` SSE delta, and
    fire matching ``on_global`` automation triggers via ``_inject``. Shared by ``_poll_global_field``
    (Tuya / Open-Meteo) and ``_sensor433_poller``."""
    log.debug("%s: %s = %r", source, field, value)
    if getattr(rt.state, field) != value or dirty:                       # only a REAL change needs persisting —
        rt.state.dirty = True                                            # else a steady poll re-flushes (+ re-runs
    setattr(rt.state, field, value)                                      # Alembic) the device-state cache every tick
    fields = {field: value}
    if extra_fields:
        fields.update(extra_fields)
    if with_timestamp:                                                   # freshness: stamp the sample time
        now = time.time()
        setattr(rt.state, f"{field}_ts", now)
        fields[f"{field}_ts"] = _iso(now)
    if post_fields:                                                      # preserve legacy wire key order after *_ts
        fields.update(post_fields)
    rt.event_bus.publish({"type": "globals", "fields": fields})          # live dashboard update (every tick)
    await _inject(rt, rt.engine.on_global(rt, field, value), source=source)


async def _poll_global_field(rt, field, read, interval, source, *, with_timestamp=False,
                             apply=None) -> None:
    """Generic poller for a GLOBAL automation field. Every ``interval`` seconds, call the BLOCKING
    ``read()`` OFF the event loop (a worker thread, so the loop stays free); a non-``None`` return sets
    ``State.<field>``, fires ``on_global``, and injects the resulting frames (log-tagged ``source``). A
    ``None`` read keeps the last value (retry next tick). ``with_timestamp`` also stamps ``State.<field>_ts``
    + the live delta with the sample time (for the freshness badge) — NOT marked dirty, so a steady value
    doesn't re-flush every tick (the stamp is refreshed within a poll of any restart anyway). The whole
    tick is wrapped so a daemon loop never dies on an error — ``CancelledError`` is a ``BaseException``, so
    cancellation still propagates and the task ends cleanly. Caller gates configuration (don't start the
    task when the feature is off)."""
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(interval)
        try:
            value = await loop.run_in_executor(None, read)
            if value is None:                        # failed read -> keep the last value
                continue
            if apply is None:
                await _apply_global(rt, field, value, source, with_timestamp=with_timestamp)
            else:
                await apply(rt, value)
        except Exception:                            # a daemon loop must never die on a tick error
            log.exception("%s poller tick failed", source)


def _niania_read(dev):
    """Build a BLOCKING ``read()`` returning the crib temperature (°C, finite) or ``None``. The camera
    allows one connection at a time and returns partial/varying dps, so retry a few times within the
    call; accept only a real FINITE number (reject bool, and NaN/Infinity — json.loads accepts those —
    so a garbage reading can never poison crib_temp / mis-fire a rule)."""
    def read():
        for _ in range(3):                           # flaky camera: retry within the tick
            try:
                dps = dev.status()
            except TuyaError as exc:
                log.debug("niania poll attempt failed: %s", exc)
                continue
            raw = dps.get(str(NIANIA_TEMP_DP))
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
                return raw / NIANIA_SCALE
            log.debug("niania poll: DP %s missing/non-finite in %r", NIANIA_TEMP_DP, dps)
        return None
    return read


async def _apply_niania_temp(rt, value) -> None:
    """Apply a Tuya crib temperature sample, clearing any stale 433 humidity/battery companion so
    humidity from a previous rtl_433 route is never shown beside a newer Tuya temperature."""
    had_humidity = rt.state.crib_humidity is not None
    had_battery = rt.state.crib_battery_ok is not None
    rt.state.crib_humidity = None
    rt.state.crib_battery_ok = None
    await _apply_global(
        rt, "crib_temp", value, "niania",
        with_timestamp=True,
        extra_fields={"crib_humidity": None} if had_humidity else None,
        post_fields={"crib_battery_ok": None} if had_battery else None,
        dirty=had_humidity,
    )


async def _niania_poller(rt, make_device=_niania_device, interval: float = NIANIA_SECS,
                         rtl_crib_model=_UNSET) -> None:
    """Poll the Tuya baby monitor for the crib temperature into ``State.crib_temp`` (the `crib_temp`
    global field). OFF when no device is configured, or superseded by the rtl_433 crib route when
    ``HESTIA_RTL433_CRIB_MODEL`` is set (logs a warning once when both are configured). See
    ``_poll_global_field`` / ``_niania_read``."""
    crib_model = RTL433_CRIB_MODEL if rtl_crib_model is _UNSET else rtl_crib_model
    if crib_model:
        niania_configured = bool(NIANIA_IP and NIANIA_ID and NIANIA_KEY)
        if not niania_configured and make_device is not _niania_device:
            niania_configured = make_device() is not None
        if niania_configured:
            log.warning("niania: both Tuya baby-monitor and HESTIA_RTL433_CRIB_MODEL=%r "
                        "configured — rtl_433 crib route wins; Tuya poller not started", crib_model)
        return
    dev = make_device()
    if dev is None:                                  # not configured -> nothing to poll
        return
    await _poll_global_field(rt, "crib_temp", _niania_read(dev), interval, "niania",
                             with_timestamp=True, apply=_apply_niania_temp)


async def _weather_poller(rt, fetch=weather.fetch_outdoor_temp, lat=HESTIA_LAT, lon=HESTIA_LON,
                          interval: float = OUTDOOR_SECS, enabled: bool = OUTDOOR_TEMP_ENABLED,
                          source: str = OUTDOOR_TEMP_SOURCE) -> None:
    """Poll Open-Meteo for the outdoor temperature into ``State.outdoor_temp`` (the `outdoor_temp` global
    field). OPT-IN: returns immediately (zero network egress) unless explicitly ``enabled``, the source
    selector is ``"open-meteo"`` (mutually exclusive with the local 433 feeder), AND a location is
    configured (``HESTIA_LAT``/``HESTIA_LON``). One fetch per tick (a slow, reliable signal); a failed
    fetch keeps the last value. See ``_poll_global_field`` / ``_sensor433_poller``."""
    if not (enabled and source == "open-meteo" and lat is not None and lon is not None):
        return                                       # off / not selected / no location -> no poll, zero egress
    await _poll_global_field(rt, "outdoor_temp", lambda: fetch(lat, lon), interval, "weather",
                             with_timestamp=True)


def _battery_flag(battery_ok, battery_warn: bool):
    """The opt-in low-battery flag for a 433 reading: ``None`` when the warning is off (``battery_warn``)
    OR the reading carries no battery state, else the bool. Off by default so a sensor that always reports
    "low" (a rechargeable Prologue-TH at ~1.2 V) can't pin a permanent false-alarm badge."""
    if not battery_warn or battery_ok is None:
        return None
    return bool(battery_ok)


async def _sensor433_poller(rt, stream=sensor433.stream_readings, enabled: bool = OUTDOOR_TEMP_ENABLED,
                            source: str = OUTDOOR_TEMP_SOURCE, device: str = RTL433_DEVICE,
                            model=RTL433_MODEL, sensor_id=RTL433_ID, channel=RTL433_CHANNEL,
                            protocol=RTL433_PROTOCOL, battery_warn: bool = RTL433_BATTERY_WARN,
                            backoff: float = RTL433_RESTART_SECS,
                            crib_model=_UNSET, crib_id=_UNSET, crib_channel=_UNSET) -> None:
    """Stream local 433 MHz weather sensors (ONE long-lived ``rtl_433``) into ``State.outdoor_temp``
    (+ display-only ``State.outdoor_humidity``) and/or ``State.crib_temp``. OPT-IN: returns immediately
    (zero work, no rtl_433 spawned) unless ``enabled and source == "local"`` OR ``HESTIA_RTL433_CRIB_MODEL``
    is set. If rtl_433 exits (rtl_tcp restart / SDR hiccup) the stream is relaunched after ``backoff``
    seconds. One bad reading never drops the stream; the daemon loop never dies on an error
    (``CancelledError`` is a ``BaseException``, so shutdown still cancels cleanly and ``stream`` reaps the
    child). See ``sensor433.stream_readings``."""
    resolved_crib_model = RTL433_CRIB_MODEL if crib_model is _UNSET else crib_model
    resolved_crib_id = RTL433_CRIB_ID if crib_id is _UNSET else crib_id
    resolved_crib_channel = RTL433_CRIB_CHANNEL if crib_channel is _UNSET else crib_channel

    outdoor_local = bool(enabled and source == "local")
    crib_local = bool(resolved_crib_model)
    if not (outdoor_local or crib_local):
        return                                       # off / not selected -> no rtl_433

    async def on_outdoor_reading(reading) -> None:
        try:
            battery_ok = _battery_flag(reading.battery_ok, battery_warn)
            humidity_changed = rt.state.outdoor_humidity != reading.humidity
            rt.state.outdoor_humidity = reading.humidity
            rt.state.outdoor_battery_ok = battery_ok                  # runtime-only, opt-in low-battery flag
            await _apply_global(
                rt, "outdoor_temp", reading.temperature_C, "sensor433",
                with_timestamp=True,
                extra_fields={"outdoor_humidity": reading.humidity},
                post_fields={"outdoor_battery_ok": battery_ok},
                dirty=humidity_changed,
            )
        except Exception:                            # one bad reading/rule-eval must NOT drop the SDR stream
            log.exception("sensor433 reading failed")

    last_crib_battery_ok: "bool | None" = None

    async def on_crib_reading(reading) -> None:
        nonlocal last_crib_battery_ok
        try:
            battery_ok = _battery_flag(reading.battery_ok, battery_warn)
            if battery_ok is False and last_crib_battery_ok is not False:
                log.warning("sensor433: crib sensor (%s) battery low", resolved_crib_model)
            if battery_ok is not None:
                last_crib_battery_ok = battery_ok
            humidity_changed = rt.state.crib_humidity != reading.humidity
            rt.state.crib_humidity = reading.humidity
            rt.state.crib_battery_ok = battery_ok                     # runtime-only, opt-in low-battery flag
            await _apply_global(
                rt, "crib_temp", reading.temperature_C, "sensor433",
                with_timestamp=True,
                extra_fields={"crib_humidity": reading.humidity},
                post_fields={"crib_battery_ok": battery_ok} if battery_warn else None,
                dirty=humidity_changed,
            )
        except Exception:                            # one bad reading/rule-eval must NOT drop the SDR stream
            log.exception("sensor433 reading failed")

    def on_packet(obj) -> None:
        rt.rf433.record(obj, time.time())            # 433 discovery: capture EVERY decoded packet (never raises)

    while True:
        try:
            await stream(
                on_outdoor_reading if outdoor_local else None,
                device=device, model=model, sensor_id=sensor_id,
                channel=channel, protocol=protocol,
                crib_model=resolved_crib_model if crib_local else None,
                crib_id=resolved_crib_id if crib_local else None,
                crib_channel=resolved_crib_channel if crib_local else None,
                on_crib_reading=on_crib_reading if crib_local else None,
                on_packet=on_packet,
            )
        except asyncio.CancelledError:
            raise                                    # shutdown -> stream already reaped rtl_433; propagate
        except Exception:                            # spawn/stream blew up -> log, then back off and relaunch
            log.exception("sensor433 stream failed")
        await asyncio.sleep(backoff)                 # rtl_433 exited (rtl_tcp down / hiccup) -> back off + relaunch


def _note_thermostat_command(rt, node: int) -> None:
    """A thermostat was just commanded (power / setpoint) → schedule ONE debounced confirmation poll of
    it. Adds the node + (re)sets a single monotonic deadline, so rapid changes COLLAPSE into one poll
    ``THERMOSTAT_CONFIRM_SECS`` after the LAST change. STANDALONE-only (in proxy the cloud confirms) and a
    no-op when confirmation polling is disabled — so we NEVER blind-poll a battery FLiRS TRV."""
    if rt.mode != "standalone" or THERMOSTAT_CONFIRM_SECS <= 0:
        return
    rt.thermostat_confirm.add(node)
    rt.thermostat_confirm_at = time.monotonic() + THERMOSTAT_CONFIRM_SECS   # collapse → confirm after the LAST set
    # wall-clock of this SET; the UI flags "not responding" if no report (registry last_seen) lands after
    # it. Runtime-only (not snapshotted) — a restart clears it, so nothing is "not responding" until the
    # next command. NOT dirtying state: this field isn't persisted.
    rt.state.thermostat_last_cmd[node] = time.time()


async def _thermostat_poller(rt, confirm_delay: float = THERMOSTAT_CONFIRM_SECS,
                             tick: float = THERMOSTAT_CONFIRM_TICK, clock=time.monotonic) -> None:
    """Confirm-on-command poller — the ONLY thermostat polling hestia does, exactly mirroring Keemple
    (measured on the relay: the cloud does NOT periodically poll; it only confirm-polls after a SET).
    Once the debounce window has elapsed after the user's last change, GET-poll JUST the changed node(s)'
    Mode (40 02) + temp (31 04) once, to confirm the optimistic on/off. There is deliberately NO periodic
    sweep — an idle thermostat is NEVER polled, so battery FLiRS TRVs are spared. STANDALONE-only / a
    no-op when confirmation is disabled. The tick loop is cheap (sleep + a set check; zero device I/O
    until a node is due) and one bad tick never kills it."""
    if rt.mode != "standalone" or confirm_delay <= 0:
        return
    while True:
        await asyncio.sleep(tick)
        try:
            if not rt.thermostat_confirm or clock() < rt.thermostat_confirm_at:
                continue                                 # nothing pending, or still inside the debounce window
            nodes = sorted(rt.thermostat_confirm)        # read+clear synchronously, then await (a change
            rt.thermostat_confirm.clear()                # during the inject re-arms for the next cycle)
            rt.thermostat_confirm_at = 0.0
            frames = []
            for node in nodes:
                frames.append(commands.get_thermostat_mode(rt.next_seq(), node))
                frames.append(commands.get_temperature(rt.next_seq(), node))
            await _inject(rt, frames, source="thermostat-confirm", pace=False)  # GET reads: no pacing needed
        except Exception:                                # an inject hiccup must not drop the loop
            log.exception("thermostat confirm poll failed")


def _cover_reps(rt, op_name) -> int:
    """How many copies of a frame to send: ``COVER_REPEAT`` for a ``cover`` op in STANDALONE mode (idempotent
    redundancy so a dropped frame lands immediately), else 1. Proxy stays single-send — the cloud commands."""
    return COVER_REPEAT if op_name == "cover" and rt.mode == "standalone" else 1


def _note_cover_command(rt, node: int, value: int, clock=time.monotonic) -> None:
    """A blind cover command was just dispatched → arm/refresh a confirm so a DROPPED command is re-sent
    if the blind doesn't report ~``value`` within the window. STANDALONE-only + opt-out (``<= 0``). A no-op
    when the blind is ALREADY at ~``value`` (nothing to confirm). A newer command for the node replaces the
    pending entry (re-arm), so we always confirm the latest intent — never fight a superseding command."""
    if rt.mode != "standalone" or COVER_CONFIRM_SECS <= 0:
        return
    cur = rt.state.levels.get(node)
    if cur is not None and abs(cur - value) <= COVER_CONFIRM_TOL:
        rt.cover_confirm.pop(node, None)             # already there → nothing to confirm
        return
    rt.cover_confirm[node] = {"value": value, "due": clock() + COVER_CONFIRM_SECS, "tries": 0}


async def _cover_confirm_step(rt, node: int, c: dict, now: float,
                              confirm_delay: float, tol: int, retries: int) -> None:
    """Resolve ONE due cover-confirm entry: clear it when the blind has reported ~the commanded value;
    else RE-SEND the cover frame (re-arming the window) until the retry budget is spent, then give up with
    an audit row. The caller has already re-validated that ``c`` is still the live entry for ``node``."""
    actual = rt.state.levels.get(node)
    if actual is not None and abs(actual - c["value"]) <= tol:
        rt.cover_confirm.pop(node, None)                    # confirmed — the blind reported ~value
    elif c["tries"] < retries:
        c["tries"] += 1                                     # counts retry WINDOWS, not frames
        c["due"] = now + confirm_delay                      # re-arm for another window
        reps = _cover_reps(rt, "cover")                     # resend with the same redundancy as a fresh command
        await _inject(rt, [commands.set_cover(rt.next_seq(), node, c["value"]) for _ in range(reps)],
                      source="cover-confirm")
    else:
        rt.cover_confirm.pop(node, None)                    # give up after the retry budget
        _audit(rt, "system", "cover", target=str(node), detail=str(c["value"]), result="confirm-failed")
        log.warning("cover confirm failed: node %d never reported ~%d after %d retries",
                    node, c["value"], retries)


async def _cover_confirm_watcher(rt, confirm_delay: float = COVER_CONFIRM_SECS, tick: float = COVER_CONFIRM_TICK,
                                 tol: int = COVER_CONFIRM_TOL, retries: int = COVER_CONFIRM_RETRIES,
                                 clock=time.monotonic) -> None:
    """Re-send blind cover commands the gateway dropped. A blind reports its OWN position after it moves, so
    once a pending command's window elapses ``_cover_confirm_step`` compares the reported ``State.levels`` to
    the commanded value and confirms / re-sends / gives up. STANDALONE-only / a no-op when disabled. The tick
    loop is cheap (sleep + a dict check, zero device I/O until something is due) and one bad tick never kills
    it. Mirrors ``_thermostat_poller``; injectable ``clock`` for tests."""
    if rt.mode != "standalone" or confirm_delay <= 0:
        return
    while True:
        await asyncio.sleep(tick)
        try:
            now = clock()
            # Snapshot (node, entry) pairs, then re-validate each against the LIVE dict before acting: the
            # `await _inject` inside the step yields the loop, so a concurrent build_command (a control
            # request) can delete or REPLACE an entry meanwhile. The identity check (`is c`) skips a node
            # cleared or superseded by a newer command — never KeyError, never spend a newer command's budget.
            for node, c in [(n, e) for n, e in rt.cover_confirm.items() if now >= e["due"]]:
                if rt.cover_confirm.get(node) is c:
                    await _cover_confirm_step(rt, node, c, now, confirm_delay, tol, retries)
        except Exception:                                            # an inject hiccup must not drop the loop
            log.exception("cover confirm watcher failed")


def _record_klima_state(rt, ir_file: str, button: str) -> None:
    """On a SUCCESSFUL klima IR transmit, update the optimistic klima state + publish a live ``klima``
    delta. No-op for a non-klima file or a button that implies no power state (a set-mode adjust / fan
    preset / unknown name — ``parse_klima_command`` returns None). ``off`` retains the last mode/temp for
    display context. An unchanged re-send publishes nothing — avoids autosave/SSE churn on a repeat press."""
    klima_file = KLIMA.get("file")
    if not klima_file or not _is_klima_ir_file(ir_file, klima_file):
        return
    parsed = parse_klima_command(button)
    if parsed is None:
        return
    prev = rt.state.klima or {}
    new_state = {"power": parsed["power"],
                 "mode": parsed.get("mode", prev.get("mode")),     # `off` keeps the last mode/temp
                 "temp": parsed.get("temp", prev.get("temp"))}
    if new_state == rt.state.klima:
        return
    rt.state.klima = new_state
    rt.state.dirty = True                                          # cached in the device-state snapshot
    if not is_inactive(rt.registry, KLIMA_KEY):
        rt.event_bus.publish({"type": "klima", "klima": new_state})


async def _ir_worker(rt) -> None:
    """The SOLE owner of the Flipper serial port — serialises every IR transmit so two never overlap.
    Drains ``rt.ir_queue`` of ``(ir_file, button, future)`` and transmits each via the BLOCKING
    ``flipper.transmit_ir`` run OFF the loop. A ``future`` (a control-op request) is resolved with the
    result or its ``FlipperError``; a ``None`` future (a fire-and-forget rule action) just logs on error.
    Disabled (no queue) → returns at once, like the other opt-in tasks. A transmit error never kills the
    loop (``CancelledError`` is a ``BaseException`` so cancellation still propagates and the task ends
    cleanly). Because ONE worker owns the port, a cancelled control-op request can never leave a second
    transmit running concurrently — the worker simply moves on once the current transmit returns. A request cancelled
    while it still waited in the queue is not transmitted."""
    queue = rt.ir_queue
    if queue is None:                                 # Flipper IR disabled -> nothing to drain
        return
    loop = asyncio.get_running_loop()
    while True:
        ir_file, button, future = await queue.get()
        if future is not None and future.cancelled():
            continue                                  # its caller gave up and was told that it failed: too late to send
        try:
            await loop.run_in_executor(
                None, lambda i=ir_file, b=button: flipper.transmit_ir(i, b, device=FLIPPER_DEV))
        except Exception as exc:
            if future is not None and not future.done():
                future.set_exception(exc)
            else:
                log.warning("ir transmit failed for %s/%s: %r", ir_file, button, exc)
        else:
            # The transmit landed — record the optimistic klima state even if the control-op request
            # was meanwhile cancelled (the IR still went out). No-op for non-klima signals.
            _record_klima_state(rt, ir_file, button)
            if future is not None and not future.done():
                future.set_result(None)


def _control_state(rt, _op):
    return {"ok": True, "state": state_snapshot(rt.state)}


def _control_discovery(rt, _op):
    return {"ok": True, "devices": _merged_discovery(rt)}


def _control_scenes(rt, _op):
    return {"ok": True,                          # copy each sub-dict — detach from registry state
            "scenes": {n: dict(e["scenes"]) for n, e in rt.registry.nodes.items() if e.get("scenes")}}


def _control_automations(rt, _op):
    return {"ok": True, "automations": rt.engine.store.snapshot()}


# The error when a rule isn't the ``expected_version`` any more. Nothing was saved; the web answers 409.
AUTOMATION_VERSION_CONFLICT = "automation_version_conflict"


class _VersionConflict(Exception):
    """Raised under the lock of ``_commit_automation``, so that nothing is saved."""


def _expected_version(op) -> "str | None":
    if "expected_version" not in op:
        return None
    expected = op["expected_version"]
    if not isinstance(expected, str):            # null too: it looks like a check, but there would be none
        raise ValueError("expected_version must be a string")
    return expected


def _require_version(rule, expected) -> None:
    """``rule`` is None if somebody has deleted it. Without ``expected``, the last save wins, as it always did."""
    if expected is not None and (rule is None or spec_version(rule.to_dict()) != expected):
        raise _VersionConflict


async def _control_automation_set(rt, op, *, authorize_transition=None, check_session=None):
    rule = Rule.from_dict(op.get("rule"))        # ValueError -> execute_control_line's catch
    expected = _expected_version(op)
    needs_presence = False

    def _add(candidate):
        nonlocal needs_presence
        existing = candidate.get(rule.id)
        if authorize_transition is not None:
            needs_presence = authorize_transition(existing, rule)
        _require_version(existing, expected)
        candidate[rule.id] = rule
        return rule.id

    def _check(session):
        if needs_presence and check_session is not None:
            check_session(session)

    try:
        await _commit_automation(
            rt, _add, check=_check if check_session is not None else None,
        )  # persist-before-live; engine untouched on failure
    except _VersionConflict:
        return {"ok": False, "error": AUTOMATION_VERSION_CONFLICT}
    except OSError as exc:
        if isinstance(exc.__cause__, PermissionError):
            raise exc.__cause__ from None
        return {"ok": False, "error": f"automations save failed: {exc!r}"}
    saved = {"ok": True, "id": rule.id}
    if op.get("with_version"):                   # what the next save of the same client is based on
        saved["version"] = spec_version(rule.to_dict())
    return saved


async def _control_automation_delete(rt, op, *, authorize_transition=None, check_session=None):
    rid = op.get("id")
    if not isinstance(rid, str):                  # match Rule.from_dict's strictness
        raise ValueError(f"automation_delete: id must be a string, got {rid!r}")
    expected = _expected_version(op)
    needs_presence = False

    def _remove(candidate):                       # absence decided INSIDE the lock
        nonlocal needs_presence
        if rid not in candidate:                  # → concurrent double-delete is linearizable
            return None                           #   (no write), never a KeyError
        existing = candidate[rid]
        if authorize_transition is not None:
            needs_presence = authorize_transition(existing, None)
        _require_version(existing, expected)
        del candidate[rid]
        return rid

    def _check(session):
        if needs_presence and check_session is not None:
            check_session(session)

    try:
        touched = await _commit_automation(
            rt, _remove, check=_check if check_session is not None else None,
        )
    except _VersionConflict:
        return {"ok": False, "error": AUTOMATION_VERSION_CONFLICT}
    except OSError as exc:
        if isinstance(exc.__cause__, PermissionError):
            raise exc.__cause__ from None
        return {"ok": False, "error": f"automations save failed: {exc!r}"}
    return {"ok": True, "deleted": touched is not None}


async def _control_name(rt, op):
    if "node" not in op:
        raise ValueError("'name' op requires 'node'")
    dtype = op.get("type")
    if dtype is not None and dtype not in {t.value for t in DeviceType}:
        raise ValueError(f"invalid type {dtype!r}")
    ep = op.get("ep")
    if ep is not None and (not isinstance(ep, int) or isinstance(ep, bool) or ep < 0):
        raise ValueError(f"invalid endpoint {ep!r}")
    rt.registry.set_user(op["node"], name=op.get("name"), room=op.get("room"),
                         dtype=dtype, ep=ep)
    try:
        await _persist(rt)                       # share the autosave lock — no
    except OSError as exc:                       # racing os.replace with autosave
        return {"ok": False, "error": f"registry save failed: {exc!r}"}
    rt.event_bus.publish({"type": "discovery_changed"})  # UI re-fetches new state
    return {"ok": True}


def _known_endpoints(rt, node: int, entry: dict) -> set:
    """Every gang we know this node has: the live gang map ∪ the labelled ∪ the already-flagged
    endpoints (the same universe the scene sweep uses — a gang recorded only by a past opt-out
    flag must not slip out of a demote) ∪ those of its marks."""
    eps = {int(k) for k in rt.state.gang.get(node) or {}}
    eps |= {int(k) for k in entry.get("endpoint_names") or {}}
    eps |= {int(k) for k in entry.get("endpoint_exclude") or {}}
    return with_marked_channels(entry, eps)


async def _control_whole_home(rt, op):
    """Set a device's whole-home "all" opt-out (registry-only; NOT surfaced in discovery so the
    DeviceInfo wire shape stays stable for native clients). With ``ep`` the opt-out targets one
    GANG of a multi-gang switch. The web validator pins the shape; this re-checks defensively
    and persists like the name op."""
    node = op.get("node")
    if not isinstance(node, int) or isinstance(node, bool):
        raise ValueError(f"whole_home_set requires an integer 'node', got {node!r}")
    exclude = op.get("exclude")
    if not isinstance(exclude, bool):
        raise ValueError(f"whole_home_set requires a boolean 'exclude', got {exclude!r}")
    ep = op.get("ep")
    if ep is not None and (not isinstance(ep, int) or isinstance(ep, bool) or ep < 1):
        raise ValueError(f"invalid endpoint {ep!r}")
    entry = rt.registry.nodes.get(str(node), {})
    if ep is not None and entry.get("exclude_from_all"):
        # A per-gang write arrives while the whole NODE is opted out (set via the older node-level
        # panel): demote the node flag to per-gang flags so the user's intent is preserved — every
        # OTHER gang stays excluded, also one of a 2-gang switch that never reported, and only the
        # addressed gang follows this request.
        rt.registry.set_user(node, exclude_from_all=False)
        for other in (_known_endpoints(rt, node, entry) | {1, 2}) - {ep}:
            rt.registry.set_user(node, ep=other, exclude_from_all=True)
    rt.registry.set_user(node, ep=ep, exclude_from_all=exclude)
    try:
        await _persist(rt)                       # share the autosave lock (same as the name op)
    except OSError as exc:
        return {"ok": False, "error": f"registry save failed: {exc!r}"}
    return {"ok": True}


DEVICE_INACTIVE = "device_inactive"
ALARM_SENSOR_IN_USE = "alarm_sensor_in_use"
ALARM_UNAVAILABLE = "alarm_unavailable"


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _canonical_ir_path(path: object) -> "str | None":
    """Normalize a Flipper Zero Storage VFS / FatFs path for comparison.

    Truncates at an embedded NUL byte (matching Flipper's C-string loader), collapses separators,
    ``.``/``..`` segments, and leading double slashes, strips FatFs-ignored trailing spaces/dots on
    each path segment, applies ASCII-only case folding (matching FatFs and the UI), and maps
    Flipper's ``/any`` storage alias to ``/ext``."""
    if not isinstance(path, str) or not path:
        return None
    replaced = path.split("\x00", 1)[0].replace("\\", "/")
    absolute = replaced.startswith("/")
    parts: list[str] = []
    for raw_segment in replaced.split("/"):
        if raw_segment in ("", "."):
            continue
        if raw_segment == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            elif not absolute:
                parts.append("..")
            continue
        parts.append(raw_segment.rstrip(" .").translate(_ASCII_LOWER))
    normalized = ("/" + "/".join(parts)) if absolute else ("/".join(parts) or ".")
    if normalized == "/any" or normalized.startswith("/any/"):
        return "/ext" + normalized[4:]
    return normalized


def _is_klima_ir_file(path: object, target: "str | None" = None) -> bool:
    """Whether ``path`` matches the configured Klima IR file or an explicitly configured alias."""
    canon_path = _canonical_ir_path(path)
    if canon_path is None:
        return False
    primary = KLIMA_IR_FILE if target is None else target
    return any(canon_path == _canonical_ir_path(item) for item in (primary, *KLIMA_IR_ALIASES) if item)


def active_part(rt, op) -> "dict | None":
    """What is left of a control op or a rule action without inactive devices: ``op`` itself when none is inactive,
    ``None`` when nothing is left. A malformed op is returned as it is, for whoever builds its command to report. A
    ``raw`` frame is a debugging tool and isn't looked into. Neither is a learned scene of a wall button: the person
    stands at the switch, and in proxy mode the cloud runs it anyway."""
    registry = getattr(rt, "registry", None)
    if op.get("op") == "ir":
        return None if _is_klima_ir_file(op.get("file")) and is_inactive(registry, KLIMA_KEY) else op
    try:
        if op.get("op") != "lights":
            return None if is_inactive(registry, _key(op["node"])) else op
        channels = [channel for channel in op["channels"] if not is_inactive(registry, _key(channel[0]))]
        if len(channels) == len(op["channels"]):
            return op
        return {**op, "channels": channels} if channels else None
    except (IndexError, KeyError, OverflowError, TypeError, ValueError):
        return op


def _refuse_inactive(rt, op) -> None:
    if active_part(rt, op) is not op:
        raise ValueError(DEVICE_INACTIVE)


async def _alarm_objection(rt, target) -> "str | None":
    """Why the alarm forbids marking ``target`` as inactive. When it can't be asked, it does."""
    engine = getattr(rt, "alarm_engine", None)
    if engine is None or target == KLIMA_KEY:
        return None
    try:
        return ALARM_SENSOR_IN_USE if await asyncio.to_thread(engine.uses_sensor, target) else None
    except Exception:
        log.exception("the alarm settings could not be read")
        return ALARM_UNAVAILABLE


def _known_target(rt, target) -> bool:
    if target == KLIMA_KEY:
        return bool(KLIMA) or is_inactive(rt.registry, KLIMA_KEY)
    if not isinstance(target, int) or isinstance(target, bool):
        raise ValueError(f"inactive_set requires a node id or {KLIMA_KEY!r} as 'target', got {target!r}")
    return str(target) in _merged_discovery(rt) or is_inactive(rt.registry, target)


async def _control_inactive_set(rt, op):
    """Mark a device or the air conditioning as inactive, or active again. It never switches the device itself.
    A sensor that the alarm uses is refused: the house would silently lose it."""
    target, inactive = op.get("target"), op.get("inactive")
    if not isinstance(inactive, bool):
        raise ValueError(f"inactive_set requires a boolean 'inactive', got {inactive!r}")
    async with rt.inactive_lock:                 # one at a time, so none sees or undoes the half-done change of another
        if not _known_target(rt, target):
            raise ValueError("unknown device")
        if inactive and not is_inactive(rt.registry, target):
            error = await _mark_inactive(rt, target)
        else:
            if not inactive and is_inactive(rt.registry, target):
                # Stays active when the save fails; the autosave repeats it.
                rt.registry.set_inactive(target, False)
                rt.event_bus.publish({"type": "discovery_changed"})
            error = await _saved(rt)         # also without a change: an earlier save may have failed
    if error == ALARM_SENSOR_IN_USE:
        raise ValueError(error)
    if error is not None:
        return {"ok": False, "error": error}
    return {"ok": True}


def assistant_targets(rt) -> dict:
    """What an admin may allow assistants to control, each with whether it is allowed: active devices of a type in
    :data:`ASSISTANT_TYPES`, by node id, and the air conditioning. Not everything here is harmless: Hestia can't tell
    a gate or a lock behind a relay from a lamp."""
    targets = {int(node): assistant_allowed(rt.registry, node) for node, entry in _merged_discovery(rt).items()
               if entry["type"] in ASSISTANT_TYPES}
    if KLIMA and not is_inactive(rt.registry, KLIMA_KEY):
        targets[KLIMA_KEY] = assistant_allowed(rt.registry, KLIMA_KEY)
    return targets


def _can_be_multi_channel(info: dict, known_eps: set) -> bool:
    return info["type"] in ("light", "plug") and (info["level"] is None or bool(known_eps))


_CHANNEL_MODES = ("one", "two", "unknown")


def assistant_channel_mode_targets(rt) -> "dict[int, str]":
    """Switch-capable active devices (by node id) and their channel mode: ``"one"``, ``"two"``, or ``"unknown"``."""
    modes: dict[int, str] = {}
    for node_s, info in _merged_discovery(rt).items():
        node = int(node_s)
        known = _known_endpoints(rt, node, rt.registry.nodes.get(node_s, {}))
        if _can_be_multi_channel(info, known):
            modes[node] = "two" if known else channel_mode(rt.registry, node)
    return modes


def assistant_multi_channel_targets(rt) -> "dict[int, bool]":
    """Switch-capable active devices (by node id) and whether Hestia currently treats each as multi-channel."""
    return {node: mode == "two" for node, mode in assistant_channel_mode_targets(rt).items()}


def _validate_assistant_op(op) -> tuple:
    target, allowed = op.get("target"), op.get("allowed")
    multi_channel, mode = op.get("multi_channel"), op.get("channel_mode")
    if target != KLIMA_KEY and type(target) is not int:
        raise ValueError(f"assistant_set requires a node id or {KLIMA_KEY!r} as 'target'")
    if allowed is None and multi_channel is None and mode is None:
        raise ValueError("assistant_set requires 'allowed', 'multi_channel', and/or 'channel_mode'")
    if allowed is not None and not isinstance(allowed, bool):
        raise ValueError("assistant_set requires a boolean 'allowed'")
    if multi_channel is not None and mode is not None:
        raise ValueError("assistant_set accepts 'multi_channel' or 'channel_mode', not both")
    if multi_channel is not None and (not isinstance(multi_channel, bool) or target == KLIMA_KEY):
        raise ValueError("assistant_set requires a boolean 'multi_channel' on a device node")
    if mode is not None and (mode not in _CHANNEL_MODES or target == KLIMA_KEY):
        raise ValueError("assistant_set requires channel_mode in ('one', 'two', 'unknown') on a device node")
    return target, allowed, multi_channel, mode


def _desired_channel_mode(multi_channel: "bool | None", mode: "str | None") -> "str | None":
    if mode is not None:
        return mode
    if multi_channel is None:
        return None
    return "two" if multi_channel else "unknown"


def _check_multi_channel_change(rt, target, desired_mode: "str | None") -> None:
    if desired_mode is None:
        return
    if desired_mode in ("one", "two") and target not in assistant_channel_mode_targets(rt):
        raise ValueError("multi_channel_not_supported")
    if desired_mode in ("one", "unknown"):
        entry = rt.registry.nodes.get(str(target), {})
        if (any((entry.get("endpoint_names") or {}).values())
                or any((entry.get("endpoint_exclude") or {}).values())):
            raise ValueError("multi_channel_configured")


def _clear_channel_fields(registry, target) -> dict:
    entry = registry.nodes.get(str(target))
    if entry is None:
        return {}
    fields = ("channels", "endpoint_names", "endpoint_exclude")
    removed = {field: entry.pop(field) for field in fields if field in entry}
    if removed:
        registry.dirty = True
    return removed


def _restore_channel_mode(registry, target, prior_mode: str, prior_both: bool, removed: dict) -> None:
    if prior_mode == "two":
        registry.set_multi_channel(target, True, both=prior_both)
    elif prior_mode == "one":
        registry.set_channel_mode(target, "one")
    else:
        registry.set_channel_mode(target, "unknown")
    if removed:
        registry.nodes.setdefault(str(target), {}).update(removed)
        registry.dirty = True


def _apply_assistant_marks(rt, target, allowed, desired_mode: "str | None") -> tuple:
    prior_allowed = assistant_allowed(rt.registry, target)
    prior_mode = channel_mode(rt.registry, target)
    prior_both = rt.registry.nodes.get(str(target), {}).get("channels") == 2
    removed: dict = {}
    if allowed is not None:
        rt.registry.set_assistant(target, allowed)
    if desired_mode == "two":
        rt.registry.set_channel_mode(target, "two")
    elif desired_mode in ("one", "unknown"):
        removed = _clear_channel_fields(rt.registry, target)
        rt.registry.set_channel_mode(target, desired_mode)
    return prior_allowed, prior_mode, prior_both, removed


async def _control_assistant_set(rt, op):
    """Allow assistants to control a device or the air conditioning, or set a switch's channel count.
    It never switches the device itself. A sensor that the alarm uses is refused. Taking the allowed mark
    away always works, also for a device that is gone."""
    target, allowed, multi_channel, mode = _validate_assistant_op(op)
    desired_mode = _desired_channel_mode(multi_channel, mode)
    async with rt.inactive_lock:                 # the same lock: no device becomes inactive halfway
        if allowed is True:
            if target not in assistant_targets(rt):
                raise ValueError("assistant_target_not_allowed")
            error = await _alarm_objection(rt, target)
            if error == ALARM_SENSOR_IN_USE:
                raise ValueError(error)
            if error is not None:
                return {"ok": False, "error": error}
        _check_multi_channel_change(rt, target, desired_mode)
        prior_allowed, prior_mode, prior_both, removed = _apply_assistant_marks(rt, target, allowed, desired_mode)
        error = await _saved(rt)
        if error is not None:
            if allowed is True and not prior_allowed:
                rt.registry.set_assistant(target, False)     # not allowed unless it is stored
            # Keeping "two" in memory on a failed save is intentionally fail-safe (refuses whole-node
            # commands while dirty=True lets autosave retry); clearing to "one"/"unknown" rolls back.
            if desired_mode in ("one", "unknown"):
                _restore_channel_mode(rt.registry, target, prior_mode, prior_both, removed)
            return {"ok": False, "error": error}
        if desired_mode in ("one", "unknown") and rt.state.gang.pop(target, None) is not None:
            rt.state.dirty = True
            rt.event_bus.publish({"type": "discovery_changed"})
    return {"ok": True}


async def _saved(rt) -> "str | None":
    try:
        await _persist(rt)
    except OSError as exc:
        return f"registry save failed: {exc!r}"
    return None


async def _mark_inactive(rt, target) -> "str | None":
    """Returns why nothing changed, or None once the mark is stored."""
    # Asked while the sensor still counts as active: the first question ever stores the alarm's default sensors, and
    # they leave out inactive ones.
    error = await _alarm_objection(rt, target)
    if error is not None:
        return error
    # Hold save_lock across the pending mark, the second alarm check, and the write so no concurrent _persist can
    # interleave, explicit alarm settings validation rejects the pending mark while fresh default seeding only sees
    # committed inactive flags, and a write that lands under cancellation is never rolled back only in memory.
    async with rt.save_lock:
        rt.registry.set_pending_inactive(target, True)
        try:
            error = await _alarm_objection(rt, target)
            if error is not None:
                return error
            prev_dirty = rt.registry.dirty
            payload = rt.registry.payload_for_inactive(target)
            rt.registry.dirty = False
            try:
                cancelled = await _write_and_settle(rt.registry.write_payload, payload)
            except OSError as exc:
                rt.registry.dirty = rt.registry.dirty or prev_dirty
                return f"registry save failed: {exc!r}"
            except asyncio.CancelledError:
                rt.registry.dirty = rt.registry.dirty or prev_dirty
                raise
            post_dirty = rt.registry.dirty
            rt.registry.set_inactive(target, True)
            rt.registry.dirty = post_dirty
            rt.cover_confirm.pop(target, None)   # a blind that never answered is not sent its command again
            rt.event_bus.publish({"type": "discovery_changed"})
        finally:
            rt.registry.set_pending_inactive(target, False)
        if cancelled is not None:
            raise cancelled
        return None


async def _control_ir(rt, op):
    ir_file, button = op.get("file"), op.get("button")
    if not (isinstance(ir_file, str) and ir_file and not _has_control_chars(ir_file)
            and isinstance(button, str) and button and not _has_control_chars(button)):
        return {"ok": False, "error": "ir requires non-empty 'file' and 'button' without control characters"}
    _refuse_inactive(rt, op)
    if rt.ir_queue is None:
        return {"ok": False, "error": "flipper IR is disabled"}
    future = asyncio.get_running_loop().create_future()
    try:
        rt.ir_queue.put_nowait((ir_file, button, future))    # the worker owns the serial port
    except asyncio.QueueFull:
        return {"ok": False, "error": "ir queue full"}
    try:
        await asyncio.wait_for(future, timeout=IR_OP_TIMEOUT)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "ir transmit timed out"}
    except flipper.FlipperError as exc:
        return {"ok": False, "error": f"ir transmit failed: {exc}"}
    return {"ok": True}


async def _control_graduate(rt, _op):
    async with rt.save_lock:                     # serialise the whole flip → concurrent callers see the committed result
        if rt.registry.mode == "standalone":     # already (durably) graduated → idempotent, no re-write
            return {"ok": True, "mode": "standalone", "restart_required": rt.mode != "standalone"}
        try:
            # SYNCHRONOUS small write (a registry is ~KB; graduation is a one-time click) with the
            # in-memory flip on the very next line and NO await between — so a cancelled control op
            # can never leave disk and memory disagreeing: the persist→publish pair is atomic.
            rt.registry.write_payload(rt.registry.payload_for_mode("standalone"))
        except OSError as exc:                   # write failed → in-memory mode untouched, target_mode stays honest
            return {"ok": False, "error": f"graduate persist failed: {exc!r}"}
        rt.registry.mode = "standalone"          # durable → publish (persist-before-publish; no false success)
        return {"ok": True, "mode": "standalone", "restart_required": rt.mode != "standalone"}


_CONTROL_OP_HANDLERS = {
    "state": _control_state,
    "discovery": _control_discovery,
    "scenes": _control_scenes,
    "automations": _control_automations,
    "automation_set": _control_automation_set,
    "automation_delete": _control_automation_delete,
    "name": _control_name,
    "whole_home_set": _control_whole_home,
    "inactive_set": _control_inactive_set,
    "assistant_set": _control_assistant_set,
    "ir": _control_ir,
    "graduate": _control_graduate,
}


def _publish_command_state(rt, op) -> None:
    """Reflect a just-injected control command into State + the live feed. A
    remote SET is only ACKed (``[1e 08]``), never reported (``[1e 09]``), so we
    echo the commanded value ourselves — otherwise the dashboard never tracks a
    control press (see ``State.apply_command``). Same ``state`` event the genuine
    report path publishes, so the client patch is identical."""
    changed = rt.state.apply_command(op)
    if changed:
        node = _int(op["node"])
        if "endpoints" in changed and str(node) in rt.registry.nodes:   # a command adds no device
            rt.registry.set_multi_channel(node, True)
        publish_device(rt, {"type": "state", "node": node, "fields": changed})


async def _control_device_command(rt, op):
    _refuse_inactive(rt, op)
    session = rt.sessions[-1] if rt.sessions else None
    if session is None:
        return {"ok": False, "error": "no device connected"}
    # A blind cover command is sent COVER_REPEAT× (distinct seq each → the gateway can't dedup them) so a
    # dropped frame lands immediately; every other op is a single frame. build_command arms the confirm.
    frames = [build_command(rt, op) for _ in range(_cover_reps(rt, op.get("op")))]
    try:
        for i, raw in enumerate(frames):
            if i and INJECT_GAP_SECS > 0:
                await asyncio.sleep(INJECT_GAP_SECS)  # space the copies so a transient gap can't drop all of them
            await session.inject_to_device(raw)       # echoes the commanded switch/2-gang state post-send
    except OSError as exc:
        return {"ok": False, "error": f"device write failed: {exc!r}"}
    return {"ok": True, "sent": frames[-1].hex()}


async def process_control_op(rt, op) -> dict:
    """Execute one decoded control op; return a JSON-able response dict."""
    if not isinstance(op, dict):
        raise ValueError("expected a JSON object")
    handler = _CONTROL_OP_HANDLERS.get(op.get("op"), _control_device_command)
    if asyncio.iscoroutinefunction(handler):     # async handlers (mutations / device IO) vs sync read-only snapshots
        return await handler(rt, op)
    return handler(rt, op)


async def execute_control_line(rt, line: bytes) -> "dict | None":
    """Decode + execute one control line; return a response dict, or None for blank."""
    line = line.strip()
    if not line:
        return None
    try:
        op = json.loads(line)
        return await process_control_op(rt, op)
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        return {"ok": False, "error": str(exc)}


async def handle_control(rt, reader, writer) -> None:
    peer = writer.get_extra_info("peername")
    log.info("control + %s", peer)
    try:
        while True:
            line = await reader.readline()
            if not line:
                break
            resp = await execute_control_line(rt, line)
            if resp is None:
                continue
            writer.write((json.dumps(resp) + "\n").encode())
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        await _close(writer)
        log.info("control - %s", peer)


def _proxy_session(rt, reader, writer, config):
    return ProxySession(rt, reader, writer, config.cloud_host, config.cloud_port, config=config)


async def _start(rt, config, session_factory=_proxy_session):
    """Bind the device + control servers; return them (serve or test). They accept connections once serving.

    ``session_factory(rt, reader, writer, config)`` builds the per-connection session
    — a `ProxySession` (proxy mode) or a standalone session — both exposing ``.run()``
    and ``.inject_to_device()``. This is the single seam between the two modes.
    """
    _require_safe_control_bind(config.control_host)

    async def on_device(reader, writer):
        await session_factory(rt, reader, writer, config).run()

    async def on_control(reader, writer):
        await handle_control(rt, reader, writer)

    proxy_srv = await asyncio.start_server(on_device, config.listen_host, config.listen_port, start_serving=False)
    try:
        control_srv = await asyncio.start_server(
            on_control, config.control_host, config.control_port, start_serving=False)
    except BaseException:
        proxy_srv.close()
        await proxy_srv.wait_closed()
        raise
    return proxy_srv, control_srv


async def _stop_alarms(rt) -> None:
    """The alarm's part of the stop when no web server has started. Otherwise ``stop_web`` does it."""
    engine = getattr(rt, "alarm_engine", None)
    if engine is not None:
        await engine.shutdown()


async def _serve(rt, config, session_factory=_proxy_session) -> None:
    from .web import start_web, stop_web

    web_handle = None
    try:
        device_srv, control_srv = await _start(rt, config, session_factory)
        async with device_srv, control_srv:
            web_handle = await start_web(rt, config.web_host, config.web_port)
            try:
                await asyncio.gather(device_srv.start_serving(), control_srv.start_serving())
                await asyncio.Event().wait()             # until the stop signal cancels this task
            finally:
                # Not serve_forever(): once cancelled, it waits for every open connection, and the gateway never
                # hangs up by itself. Docker would kill the process before the last save (#659).
                for srv in (device_srv, control_srv):
                    srv.close()
                    srv.abort_clients()
    finally:
        rt.event_bus.close()                             # ends the open event streams; stop_web would wait 4 s for them
        if web_handle is not None:
            await stop_web(web_handle)
        else:
            await _stop_alarms(rt)


def _resolve_cloud(config) -> "tuple[str, bool]":
    """Return ``(ip, resolved)``: if ``HESTIA_CLOUD_HOSTNAME`` is set, DoH-resolve it,
    falling back to the configured ``cloud_host`` (= ``HESTIA_CLOUD_HOST``) seed with
    ``resolved=False``; otherwise the host verbatim (a literal pin, ``resolved=True``).
    Pure (no mutation) and synchronous (blocking DoH/probe) — the caller runs it in an
    executor with a timeout ceiling and assigns the result, so an orphaned thread after a
    timeout can't race-mutate the config."""
    if not CLOUD_HOSTNAME:
        return config.cloud_host, True
    ip = resolve.doh_resolve(CLOUD_HOSTNAME, port=config.cloud_port)
    if ip is None:
        return resolve.seed_fallback(CLOUD_HOSTNAME, config.cloud_host), False
    return ip, True


CLOUD_RETRY_S = 30.0       # min gap between re-resolves, so a reconnect storm can't spam DoH
CLOUD_RESOLVE_TIMEOUT_S = 15.0


async def _refresh_cloud(config) -> None:
    """After an upstream dial failed: if ``cloud_host`` is only the startup seed, DoH-resolve
    ``HESTIA_CLOUD_HOSTNAME`` again, adopting the answer into ``config``. One lookup runs at a
    time and is shared by every session that fails meanwhile; a new one starts at most once per
    ``CLOUD_RETRY_S``. Callers wait up to ``CLOUD_RESOLVE_TIMEOUT_S``, but a lookup that outlives
    them still publishes its result (callers compare ``config.cloud_host`` to what they dialled)."""
    if config.cloud_resolved or not CLOUD_HOSTNAME:
        return
    fut = config.cloud_refresh
    if fut is None:
        now = time.monotonic()
        if now - config.cloud_retry_at < CLOUD_RETRY_S:
            return
        config.cloud_retry_at = now
        fut = config.cloud_refresh = asyncio.create_task(_run_refresh(config))
    try:
        await asyncio.wait_for(asyncio.shield(fut), timeout=CLOUD_RESOLVE_TIMEOUT_S)
    except asyncio.TimeoutError:
        log.warning("cloud re-resolution of %s still running after %.0fs",
                    CLOUD_HOSTNAME, CLOUD_RESOLVE_TIMEOUT_S)


async def _run_refresh(config) -> None:
    """The shared re-resolve: DoH off-loop, adopt a successful answer, then free the slot."""
    try:
        ip = await asyncio.get_running_loop().run_in_executor(
            None, lambda: resolve.doh_resolve(CLOUD_HOSTNAME, port=config.cloud_port))
    finally:
        config.cloud_refresh = None
    if ip is None:
        return
    previous, config.cloud_host, config.cloud_resolved = config.cloud_host, ip, True
    log.info("cloud re-resolved: %s -> %s (was %s)", CLOUD_HOSTNAME, ip, previous)


def _shadow_sync_db(rt) -> None:
    """Phase-2 (#57): best-effort mirror of the JSON stores into the SQLite shadow DB at boot.
    Opt out with ``HESTIA_DB_SHADOW=0``. JSON stays authoritative; ``shadow_import`` swallows +
    logs any failure, so a DB problem can never stop the house from booting on JSON."""
    if os.environ.get("HESTIA_DB_SHADOW", "1") == "0":
        return
    if os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite":
        return                                  # DB is already the authoritative store — no shadow needed
    try:
        from .auth import load_users
        from .store_sql import shadow_import
        shadow_import(rt.registry, rt.engine.store, load_users())
    except Exception:   # the import / load_users (outside shadow_import's own guard) must never break boot
        log.exception("SQLite shadow setup failed — continuing on JSON")


async def main() -> None:  # pragma: no cover
    from .calendar_sync.runtime import poll_calendars
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = ProxyConfig()
    # Resolve the upstream at startup (off-loop), with a hard ceiling so a slow or
    # hostile DoH/probe can never stall startup — fall back to the seed on timeout.
    # A seed-only result is re-resolved later, when a device dial upstream fails.
    try:
        config.cloud_host, config.cloud_resolved = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(None, _resolve_cloud, config),
            timeout=CLOUD_RESOLVE_TIMEOUT_S)
    except asyncio.TimeoutError:
        config.cloud_resolved = not CLOUD_HOSTNAME     # a literal pin never needs re-resolving
        log.error("cloud resolution timed out; using seed %s", config.cloud_host)
    from .auth import users_path
    from .store_sql import open_audit_engine, open_stores
    registry, store = open_stores(registry_path=config.registry_path,      # HESTIA_PERSIST=sqlite → DB authoritative
                                  automations_path=config.automations_path,
                                  users_path=str(users_path()))
    rt = ProxyRuntime(registry=registry, engine=AutomationEngine(store), mode="proxy")
    seed_device_state(rt)
    _shadow_sync_db(rt)                                # Phase-2 #57: mirror JSON -> SQLite (no-op in sqlite mode)
    rt.audit_engine = open_audit_engine()              # Phase-5 #56: who-did-what audit log
    if FLIPPER_ENABLED:                                # create the IR backlog before anything can fire
        rt.ir_queue = asyncio.Queue(maxsize=IR_QUEUE_MAX)
    autosave = asyncio.create_task(_autosave(rt))
    scheduler = asyncio.create_task(_scheduler(rt))
    niania = asyncio.create_task(_niania_poller(rt))   # no-op unless HESTIA_NIANIA_* (suppressed if rtl crib route set)
    weather_task = asyncio.create_task(_weather_poller(rt))  # no-op unless HESTIA_OUTDOOR_TEMP + source=open-meteo
    sensor433_task = asyncio.create_task(_sensor433_poller(rt))  # no-op unless local outdoor or rtl crib route set
    ir_worker = asyncio.create_task(_ir_worker(rt))    # no-op unless HESTIA_FLIPPER enabled
    thermostat_task = asyncio.create_task(_thermostat_poller(rt))  # no-op in proxy (the cloud polls)
    cover_confirm_task = asyncio.create_task(_cover_confirm_watcher(rt))  # no-op in proxy (cloud retries)
    calendar_task = asyncio.create_task(poll_calendars())  # opt-in via HESTIA_CALENDAR_CONFIG
    loop = asyncio.get_running_loop()
    _install_term_handler(loop, asyncio.current_task())   # SIGTERM -> graceful persist (docker/systemd stop)
    log.info("hestia proxy: device :%d -> cloud %s:%d | control %s:%d | web %s:%d | registry %s",
             config.listen_port, config.cloud_host, config.cloud_port,
             config.control_host, config.control_port,
             config.web_host, config.web_port, config.registry_path)
    try:
        await _serve(rt, config)
    finally:
        autosave.cancel()
        scheduler.cancel()
        niania.cancel()
        weather_task.cancel()
        sensor433_task.cancel()
        ir_worker.cancel()
        thermostat_task.cancel()
        cover_confirm_task.cancel()
        calendar_task.cancel()
        await asyncio.gather(autosave, scheduler, niania, weather_task, sensor433_task, ir_worker,
                             thermostat_task, cover_confirm_task, calendar_task, return_exceptions=True)
        try:
            await _persist(rt)                 # share save_lock — any in-flight
        except OSError:                        # control-op write finishes first
            log.exception("final save failed at shutdown")
        try:
            await _persist_store(rt)           # symmetric: don't lose last-interval rule edits
        except OSError:
            log.exception("final automations save failed at shutdown")
        await _flush_household_levels_shutdown(rt)
        try:
            await _persist_state(rt)           # best-effort last telemetry cache
        except Exception:
            log.exception("final device-state cache save failed at shutdown")


if __name__ == "__main__":  # pragma: no cover
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, asyncio.CancelledError):   # SIGINT / SIGTERM-driven graceful exit
        pass
