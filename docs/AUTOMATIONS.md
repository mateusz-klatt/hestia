# hestia automations (M1 — engine core)

A local, cloud-free rules engine: hestia reacts to device events on its own, so the
home keeps working when the Keemple cloud is gone. Implemented in
[`hestia/automations.py`](../hestia/automations.py) and wired into both the proxy and
the standalone server. Stdlib-only; rules persist to a flat `automations.json`.

Triggers cover **event-driven** (scene presses + device-state predicates) and
**time-of-day / day-of-week schedules**. Rules are authored either over the control port
as JSON or in the **web dashboard editor** (M3 — see *Web UI* below). Sunrise/sunset +
cron are a later milestone.

## Rule shape

```jsonc
{
  "id": "hall-motion-light",            // unique, non-empty string (the store key)
  "enabled": true,                      // optional, default true
  "modes": ["proxy", "standalone"],     // optional, default both; non-empty subset
  "debounce": 2.0,                      // optional seconds, default 0 (no debounce)
  "trigger": { ... },                   // required (see below)
  "conditions": [ ... ],                // optional, ANDed (default none)
  "actions": [ ... ]                    // required, non-empty, run in order
}
```

`Rule.from_dict` validates every field up front and raises `ValueError` (naming the
offending field) — so a malformed rule is rejected at author time, not silently at
runtime.

### Triggers

- **Scene** — a function-button press (`PROTOCOL.md` §5.7a):
  ```json
  { "type": "scene", "node": 5, "scene_id": 1 }
  ```
  Fires every time node 5 emits scene id 1 (rapid repeats are bounded by `debounce`).

- **State** — a device field crossing a threshold:
  ```json
  { "type": "state", "node": 7, "field": "temperature", "op": "lt", "value": 18 }
  ```
  **Edge-triggered**: fires only on the predicate's `false → true` transition, never
  again while it stays true; it re-arms once the predicate goes false. `field` must be a
  scalar state field (see below); `endpoints` and `scene` are not addressable here.

- **Time** — a wall-clock schedule:
  ```json
  { "type": "time", "at": "07:30", "days": [0, 1, 2, 3, 4] }
  ```
  Fires at the given `HH:MM` (24h, stored canonical/zero-padded). `days` is optional — a
  non-empty list of weekday numbers (`0`=Monday … `6`=Sunday, matching Python's
  `date.weekday()`); omit it to fire every day. See **Schedules** below.

- **Sun** — sunrise/sunset (± an offset) for the deployment's location:
  ```json
  { "type": "sun", "event": "sunset", "offset_min": -15, "days": [0, 1, 2, 3, 4] }
  ```
  Fires at sunrise or sunset shifted by `offset_min` signed minutes (e.g. `sunset`/`-15`
  = 15 min *before* sunset; default `0`; range ±1440). `event` is `"sunrise"` or
  `"sunset"`; `days` works exactly as for `time`. The location comes from **`HESTIA_LAT`**
  / **`HESTIA_LON`** (decimal degrees, north/east positive) — if either is unset/invalid,
  sun rules simply never fire (no error). Sun times are computed locally with a pure
  stdlib NOAA solar calculation (no network, no `astral`), accurate to a few minutes; on
  days when the sun never crosses the horizon (polar day/night) the rule doesn't fire.
  Set the server's timezone to the location's locale (the fire instant is matched in UTC,
  so DST is handled automatically). See **Schedules** below.

- **Cron** — a standard 5-field cron expression, for schedules `time` can't express:
  ```json
  { "type": "cron", "expr": "*/15 9-17 * * 1-5" }
  ```
  Fields are `minute hour day-of-month month day-of-week` (e.g. above = every 15 min, 09:00–17:59,
  Mon–Fri). Each field is a comma-list of `*` · `n` · `a-b` · `*/s` · `a-b/s` · `n/s`. **Numeric
  only** (no `JAN`/`MON` names, no `@daily`/seconds/`L`/`W`/`#` — these raise a clear error).
  **Day-of-week** is `0–7` with **both `0` and `7` = Sunday** (cron convention; `1`=Monday…`6`=Saturday).
  **`n/s`** (a step without a range, e.g. `5/15` = 5,20,35,50) is accepted as an extension — strict
  Vixie cron rejects it. **day-of-month / day-of-week** combine the classic way: when **neither** field
  starts with `*`, a day matches if **dom OR dow** matches; if either starts with `*` (incl. `*/2`),
  it's **dom AND dow** (a `*…` field always counts as "every"). Cron uses its own day fields (no separate
  `days` key). Fires over the same scheduler as `time`/`sun` — **wall-clock minute granularity** (a
  non-existent DST spring-forward minute never fires; a repeated fall-back minute fires once). See
  **Schedules** below.

- **Presence** — a phone (by MAC) arriving on / leaving the LAN, read from the DHCP lease file:
  ```json
  { "type": "presence", "mac": "aa:bb:cc:dd:ee:ff", "event": "arrive" }
  ```
  `event` is `"arrive"` (the MAC's lease appears → `absent → present` edge) or `"leave"`
  (`present → absent`). **Edge-triggered** per rule: the first poll only establishes the
  baseline (no fire at startup); thereafter only the matching transition fires. Reads the
  lease file at **`HESTIA_LEASES`** every scheduler tick (only while a presence rule exists);
  a lease counts as present until its expiry. **Caveats:** *arrival* is prompt (a phone does
  DHCP on joining Wi-Fi), but *departure* lags by the DHCP lease time (the lease lingers until
  it expires) — use a short lease for responsiveness; and modern phones use **random/private
  Wi-Fi MACs** — turn that off for the home SSID, or pin a router static lease, so the MAC is
  stable. Deployment: hestia must be able to **read** the lease file — see *Deployment* below.
  The web form doesn't offer this trigger for a new rule; a saved one can still be edited there. Use **Household** below,
  which doesn't depend on Wi-Fi.

- **Household** — whole-household presence derived from enrolled phone reports (`alarm_presence`, not Wi-Fi / DHCP):
  ```json
  { "type": "household", "state": "occupied" }
  { "type": "household", "state": "empty" }
  { "type": "household", "state": "any" }
  ```
  Reacts to whether the household as a whole is home (`"occupied"` — at least one counted household member has a fresh
  `home` report) or away (`"empty"` — at least one household member is counted, every counted member has a fresh `away`
  report, and no eligible uncounted member has an `AlarmHouseholdMember` row with `left_out_by` unset; accounts that
  never enrolled a phone or were left out by a manager do not block `"empty"`), independent of alarm mode (`auto`,
  `armed`, `disarmed`) and `held`. `"any"`
  requires at least one `time_window` condition on the rule (`Rule.from_dict` rejects `"any"` without one) and lets an
  end-of-day catch-up rule fire when its window opens even while phone presence is `"unknown"`.

  **Level + `time_window` state machine:** a `household`-triggered rule evaluates one combined boolean **level** on
  each scheduler tick while a gateway session is connected:
  - outside any of its `time_window` conditions, the level is **`false`** (even while presence is `"unknown"`);
  - inside all of its `time_window` conditions: **`true`** when `state == "any"`, unchanged while presence is
    `"unknown"` (nothing fires), and `(presence == state)` otherwise.
  - A new or re-authored rule records its first known level as its **baseline** without firing; thereafter it fires
    **only** on the `false → true` rising edge (checking any remaining `state` or `household` conditions and `debounce`
    at that crossing), and stores `true` only after the gateway accepts every command frame (retrying on the next tick
    without consuming `debounce` if no gateway is connected or sending fails).
  - Under SQLite persistence (`HESTIA_PERSIST=sqlite`), each rule's `[timing_hash, level]` boolean is kept in
    `app_meta` (`automation_household_levels` — no usernames, no timestamps, no history) so a restart neither misses a
    change that happened during downtime nor repeats an action whose level was already `true`.
  - **Three-rule lamp pattern (daytime presence + night off without double-off collisions):**
    ```json
    [
      {
        "id": "hall-lamp-day-on",
        "trigger": { "type": "household", "state": "occupied" },
        "conditions": [{ "type": "time_window", "start": "08:00", "end": "20:00" }],
        "actions": [{ "op": "switch", "node": 14, "on": true }]
      },
      {
        "id": "hall-lamp-day-away",
        "trigger": { "type": "household", "state": "empty" },
        "conditions": [{ "type": "time_window", "start": "08:00", "end": "20:00" }],
        "actions": [{ "op": "switch", "node": 14, "on": false }]
      },
      {
        "id": "hall-lamp-night-off",
        "trigger": { "type": "household", "state": "any" },
        "conditions": [{ "type": "time_window", "start": "20:00", "end": "08:00" }],
        "actions": [{ "op": "switch", "node": 14, "on": false }]
      }
    ]
    ```
  - **Known limit:** a `"occupied"` or `"empty"` rule waits while household presence is `"unknown"` (for example, an
    eligible member has no counted phone or all phones are stale when everyone is away) and fires once reports resolve
    the state; `"any"` + `time_window` fires regardless of `"unknown"`.
  - **Permissions & privacy:** household state stays inside `AutomationEngine` (never on `State`, `globals`,
    `/api/discovery`, SSE, or MCP outputs). Creating, editing, switching, deleting, or reading a rule that uses
    `household` (in its old or new version) — as well as seeing its audit rows in `/api/audit` — requires `alarm.view`
    (and `hestia.home.read` on MCP connections).
  - **Rollback to pre-0.137.0 (`v2.5.0`):** older builds skip unknown `household` rule types on load with a warning, and
    the next rule save on `v2.5.0` drops skipped rules from storage. Before rolling the image back: export/back up the
    current rules, replace or remove `household` rules to restore the prior schedule/rules, and then roll back the
    container image. `v2.5.0` leaves `automation_household_levels` untouched in `app_meta`; if you roll back and later
    upgrade again with the same rules, those stored levels count as if Hestia had been offline across the interval, so
    check the controlled device once by hand.

- **Global state field** — a *node-less* sensor crossing a threshold:
  ```json
  { "type": "state", "field": "crib_temp", "op": "gt", "value": 24 }
  { "type": "state", "field": "outdoor_temp", "op": "lt", "value": 0 }
  ```
  Identical edge semantics to a per-node `state` trigger, but the field is **global** (no
  `node`): it belongs to the deployment, not a Z-Wave node. The global fields are
  **`crib_temp`** — the Neno baby-monitor crib temperature, read cloud-free over the LAN by
  the baby-monitor poller (*Deployment — Neno baby-monitor* below; `docs/TUYA.md`) — and **`outdoor_temp`** —
  the outdoor temperature from Open-Meteo (*Deployment — outdoor temperature* below). A global
  field is driven by its feeder, not by Z-Wave device events; `node` is omitted (supplying one is
  ignored). **`crib_temp`** can come from the `rtl_433` crib route (superseding Tuya if both are set)
  or the Tuya baby-monitor poller (*Deployment — Neno baby-monitor* / *Source — `local`* below).

### Conditions

A list of conditions, all of which must hold (AND) at the instant the trigger fires.
Two kinds, freely mixed:

- **State predicate** — `{node, field, op, value}` evaluated against **live** state
  (`node` omitted for a global field):

  ```json
  [ { "node": 10, "field": "switch", "op": "eq", "value": false } ]
  ```

- **Time window** — `{type:"time_window", start, end, days?}` — a time-of-day guard so a
  rule fires only during certain hours. `start`/`end` are `"HH:MM"` (local wall clock);
  the window is the half-open interval `[start, end)` (so `end` is exclusive). `start > end`
  **wraps midnight** (active when `now >= start` **or** `now < end`); `start == end` is
  rejected. Optional `days` (a list of `0..6`, Mon=0) restricts it to those weekdays — for a
  wrapped window the post-midnight tail belongs to the weekday the window **started** on
  (`Mon 22:00–06:00` covers Tue 00:00–05:59).

  ```json
  [ { "type": "time_window", "start": "06:00", "end": "22:00", "days": [0, 1, 2, 3, 4] } ]
  ```

  Because it is a condition, it applies uniformly to **every** trigger type — including
  edge triggers (a flaky PIR can't switch a light on at night; a no-motion→OFF rule won't
  fire mid-bath).

- **Household presence** — `{type:"household", state:"occupied"|"empty"}` — requires the whole
  household (from enrolled phone reports) to be `"occupied"` or `"empty"` when the trigger fires
  (`"any"` is not valid in a condition, and `"unknown"` evaluates to false).

  ```json
  [ { "type": "household", "state": "occupied" } ]
  ```

A condition becoming true does **not** retro-fire the rule — only a trigger edge fires;
conditions are an instantaneous gate sampled at that moment.

### Comparison operators

`eq`, `ne` work on any value (`door eq "open"`, `switch eq false`). The ordered ops
`lt`, `le`, `gt`, `ge` require both operands to be real numbers (bool is **not** a
number) — otherwise the predicate is simply false (it never raises). An unseen value
(node hasn't reported the field yet) is `None`: it compares false for the ordered ops,
and for `eq`/`ne` it compares as `None` — so `ne` of an unseen field is true (the field
is genuinely "not that value"). Rule `value`s must be finite scalars (NaN/Infinity are
rejected at author time).

### Scalar state fields

`door`, `level`, `switch`, `setpoint`, `thermostat_on`, `temperature`, `power_w`,
`energy_kwh`, `voltage_v` — the same names the web dashboard / `/api/discovery` use; these
are **per-node** (a predicate needs `node`). Plus the **global** (node-less) fields
**`crib_temp`** (°C from the baby-monitor poller) and **`outdoor_temp`** (°C from the Open-Meteo
poller), usable both as a trigger and a condition — omit `node` for them.

### Actions

An ordered list of control ops — the exact vocabulary the control port already speaks
(`hestia/proxy.py` `_OPS` / `build_command`):

```json
[
  { "op": "switch", "node": 14, "on": true },
  { "op": "level", "node": 9, "value": 60 },
  { "op": "cover", "node": 3, "value": 0 },
  { "op": "thermostat", "node": 7, "celsius": 21.5 },
  { "op": "thermostat_power", "node": 7, "on": true },
  { "op": "lights", "channels": [[1, 99], [2, 0]] },
  { "op": "raw", "hex": "7e..." }
]
```

The op **name** is validated when the rule is stored; per-op argument validity is checked
when the action fires. A single bad action is logged and skipped — it can never tear down
the event loop or block the rule's other actions.

## Loop guards

Our injected command makes the device report new state, which could re-trigger a rule.
Two guards bound this:

1. **Edge-triggered** state predicates (above) plus `State.apply`'s value-gating (a field
   only appears in the change set when it actually changed) prevent a rule from
   re-firing on its own effect.
2. **Per-rule `debounce`** caps re-fire frequency for both trigger kinds. Note a
   debounced state crossing still **consumes** the edge: the engine records the
   predicate as true even when it suppresses the action, so after the window expires the
   predicate must recover (go false) and cross again to re-arm — it won't fire just
   because the window closed.

Cross-rule cycles (rule A flips X → rule B triggered by X flips Y → …) are the
operator's responsibility; debounce keeps any runaway slow.

Saving a rule again doesn't make it repeat what it has just done. If only its actions or its
debounce change, it keeps its edge/debounce state and waits for the next real edge. Any other
change (switching it on or off, its modes, trigger or conditions) resets that state, so a
re-authored rule starts clean. A scheduled rule that already ran in the current minute doesn't run
a second time in it, whatever was changed. Deleting a rule drops all of its state.

## Schedules

A background scheduler (one per running proxy/standalone process) wakes every
`HESTIA_SCHEDULER_SECS` seconds (default 20, kept under 60 so every minute is observed)
and fires any due `time`, `sun` and `cron` rule, injecting its actions to the current device session.
Properties to know:

- **Minute granularity, once per minute.** A rule fires once for its matching minute; the
  several sub-minute ticks within that minute are de-duplicated. If the rule's conditions
  are not met at a tick, the minute is *not* consumed — later ticks retry until the
  conditions hold (or the minute passes).
- **No retroactive fire.** A rule whose minute already passed when the process started
  does not fire late — it waits for the next matching minute. Conversely, because the
  fired-this-minute record is in memory, **restarting within a rule's matching minute
  re-fires it that minute**.
- **No device → dropped, not deferred.** If no gateway is connected when a schedule
  fires, its actions are logged and dropped (the minute is still marked fired); they are
  not queued for when a device reconnects.
- **Local wall-clock.** Times are local (`datetime.now()`); a DST transition shifts or
  skips a local time exactly as the wall clock does.

Conditions and `debounce` apply to time rules exactly as to event rules.

## Command reliability — blinds (confirm + retry + pacing)

The Keemple gateway occasionally **drops a command** under burst load — sending all blinds up/down
(a scene or a `door-blinds` rule fires one frame per blind, back-to-back) can leave one blind behind.
Measured on the live log: ~10–20 % of should-move blind commands produced no position report, evenly
across blinds (so it's the gateway under load, not one bad device). Two mitigations, **standalone only**
(in proxy the cloud owns retries):

- **Redundancy (immediate).** Every `cover` command is sent `HESTIA_COVER_REPEAT` times (each with a fresh
  sequence number — the gateway can't dedup them — spaced by `HESTIA_INJECT_GAP_SECS`). A single dropped
  frame is covered by a sibling copy, so the blind moves **on the first attempt** instead of waiting for the
  retry. Validated live: the gateway/blind treats a duplicate "go to position X" idempotently — no
  re-actuation or stutter — so the redundant copies are harmless.
- **Confirm + retry (backstop).** A blind reports its own position after it actually moves, so a *missing*
  report ≈ a dropped command. After every `cover` command (control, scene, or automation — they all build
  through one point) hestia arms a confirm: if the blind hasn't reported ~the commanded position within
  `HESTIA_COVER_CONFIRM_SECS`, it **re-sends** (also `HESTIA_COVER_REPEAT`×), up to `2` times, then gives up
  with an audit row (`actor=system, action=cover, result=confirm-failed`). A newer command for the same
  blind supersedes the pending one; a command to a blind already at the target is a no-op.
- **Pacing.** A small gap (`HESTIA_INJECT_GAP_SECS`) is inserted between the command frames of a
  hestia-originated burst — the scene fan-out, the scheduler's automation inject, the redundant copies, and
  the standalone event-automation tail (a door/PIR rule's commands, sent *after* the device's event ACK,
  which is never delayed). It does **not** pace the proxy's cloud→device passthrough.

All three are **standalone only** (in proxy the cloud owns delivery/retries).

| env | meaning | default |
|---|---|---|
| `HESTIA_COVER_REPEAT` | how many times to send each blind cover command (immediate redundancy); clamped to `[1, 5]`; `1` = single send (off) | `3` |
| `HESTIA_COVER_CONFIRM_SECS` | window to wait for a blind's confirming position report before re-sending; clamped to `[20, 120]`; `0` disables confirm+retry | `45` |
| `HESTIA_INJECT_GAP_SECS` | inter-frame / inter-copy gap for a hestia burst, clamped to `[0, 2]`; `0` disables pacing | `0.15` |

> **Scope.** Confirm + retry covers `cover` commands dispatched through the normal command path —
> per-device control, the `/api/scene` sweep, and automation `cover` actions (incl. the `door-blinds`
> rules). A *replayed learned Keemple scene batch* (a captured `[1e 32]` multi-device scene button) is sent
> verbatim and is **not** individually confirmed; use a `cover` automation action if you want a blind move
> retried.

## Modes

Each rule's `modes` list says which session it runs in. The proxy runs with
`mode="proxy"`, the standalone server with `mode="standalone"`. A rule that duplicates a
cloud automation can opt out of `proxy` to avoid double-action while the cloud is still
in charge.

## Control-port ops

Over the loopback control port (`:8926`, newline-JSON):

| Op | Request | Response |
|----|---------|----------|
| List | `{"op":"automations"}` | `{"ok":true,"automations":[<rule>,...]}` |
| Create/replace | `{"op":"automation_set","rule":{<rule>}}` | `{"ok":true,"id":"<id>"}` or `{"ok":false,"error":...}` |
| Delete | `{"op":"automation_delete","id":"<id>"}` | `{"ok":true,"deleted":<bool>}` |

`automation_set`/`automation_delete` persist `automations.json` immediately (sharing the
registry's `save_lock`); the periodic autosave and the clean-shutdown save flush it too.

## Web UI (M3)

The web dashboard (`hestia/web.py`, default `http://127.0.0.1:8927/`) has an
**automations** section below the device table: a live list of rules (id · enabled
toggle · trigger summary · condition/action counts · Edit/Delete) plus a JSON editor.

| Endpoint | Method | Body | Maps to |
|----------|--------|------|---------|
| `/api/automations` | `GET` | — | `automations` (list) |
| `/api/automations` | `POST` | the rule object, optionally with `expected_version` | `automation_set` |
| `/api/automations/delete` | `POST` | `{"id":"<id>"}`, optionally with `expected_version` | `automation_delete` |

From contract 0.123.0 (`X-Hestia-Contract-Version`) each rule in the list has a `version`, and so has the
answer to a save. A client that sends it back as `expected_version` doesn't undo a change that somebody else made in the meantime: the answer is `409`
(`automation_version_conflict`) and nothing is saved. It is also `409` if the rule to be saved was deleted. Without
`expected_version` the last save wins.

The editor is a JSON textarea (with a *New rule template* button), not a per-field form:
the rule schema spans three trigger types, ANDed conditions, and seven action ops, so the
authoritative validator is `Rule.from_dict` server-side — a rejected rule returns `400`
with its exact message, surfaced inline. `POST /api/automations` doubles as the
enable/disable toggle (it re-saves the whole rule with `enabled` flipped). Requests route
through the same thread→loop bridge as `/api/name` (`_LoopClosed`→503, `_BridgeTimeout`→504,
a persist `OSError`→500). Every mutating POST requires `Content-Type: application/json` (→ `415`
otherwise): a non-CORS-simple content type forces a cross-origin preflight that this server never
grants, blocking CSRF writes (e.g. a forged time rule that actuates devices) from a malicious page
in the operator's browser. The web UI stays **loopback-only** unless `HESTIA_WEB_ALLOW_REMOTE=1`;
it is unauthenticated, so do not expose it directly (front it with a TLS+auth reverse proxy).

## AI assistants (MCP)

An assistant connected through the [remote MCP connector](MCP.md) can list, read and edit existing
rules if its client was registered for that. It cannot create, delete or run one. See
[Changing automations](MCP.md#changing-automations).

## Persistence

`automations.json` (`HESTIA_AUTOMATIONS` to relocate): `{"schema":1,"rules":[...]}`,
written atomically (temp + fsync + `os.replace`). Load degrades gracefully — a missing
file is empty; an unreadable / non-object file, or a non-list `rules`, starts empty with
a warning; an individual invalid rule is skipped; a duplicate id keeps the later
definition; a foreign `schema` is a warning, not a failure — so one bad entry can never
lock the operator out of every working rule.

## Deployment — presence lease file

`presence` triggers read the DHCP lease file at **`HESTIA_LEASES`** (default
`/var/lib/misc/dnsmasq.leases`). On a Pi-hole host set it to `/etc/pihole/dhcp.leases`. The
hestia process must be able to **read** that file — Pi-hole's is `pihole:pihole 0640`, so add the
hestia user to the `pihole` group and restart:
```bash
sudo usermod -aG pihole "$(id -un)"      # then restart hestia.service to pick up the new group
```
If the file is missing or unreadable, presence is simply treated as *unknown* (no rule fires, no
error) — so a misconfigured path can never crash or mis-actuate. The lease read happens only when
at least one `presence` rule exists.

## Deployment — Neno baby-monitor (crib temperature)

The global **`crib_temp`** field is fed by a background poller that reads the Neno baby monitor's
crib-temperature DP **locally** (Tuya v3.3 over the LAN, cloud-free — see `docs/TUYA.md`). It is
**off by default** and does **zero network** unless all three of these are set:

| Env var | Meaning | Default |
|---|---|---|
| `HESTIA_NIANIA_IP` | device LAN IP | — (required) |
| `HESTIA_NIANIA_ID` | Tuya device id (`gwId`) | — (required) |
| `HESTIA_NIANIA_KEY` | **local key** — a per-device secret (see `docs/TUYA.md`) | — (required) |
| `HESTIA_NIANIA_TEMP_DP` | temperature data-point | `238` |
| `HESTIA_NIANIA_SCALE` | divisor: °C = `rawDP / scale` | `10.0` |
| `HESTIA_NIANIA_SECS` | poll interval, clamped to `[30, 3600]` | `90` |

> **The local key is a secret** — set it via the environment (e.g. the systemd unit's
> `Environment=`/`EnvironmentFile=`), never commit it. The poll runs off the event loop (the Tuya
> client uses blocking sockets); the camera allows one connection at a time, so a failed poll simply
> keeps the last value and retries next tick — it never clears `crib_temp` or stalls the loop.
>
> **Source precedence:** if both `HESTIA_NIANIA_*` and `HESTIA_RTL433_CRIB_MODEL` are configured, the
> `rtl_433` crib route wins — hestia logs a warning once and does **not** start the Tuya poller.

## Deployment — outdoor temperature

The global **`outdoor_temp`** field is fed by a background poller that fetches the current outdoor
temperature from **Open-Meteo** (a free public weather API, no key) for the deployment's location. It
is **opt-in and OFF by default** — it makes **no** network call unless explicitly enabled:

| Env var | Meaning | Default |
|---|---|---|
| `HESTIA_OUTDOOR_TEMP` | enable flag — true only for `1`/`true`/`yes`/`on` (case-insensitive) | off |
| `HESTIA_OUTDOOR_TEMP_SOURCE` | which feeder: `open-meteo` (cloud) or `local` (433 sensor) | `open-meteo` |
| `HESTIA_LAT` / `HESTIA_LON` | location (decimal degrees) — **reused** from the `sun` trigger config | — (required for `open-meteo`) |
| `HESTIA_OUTDOOR_SECS` | poll interval, clamped to `[60, 3600]` | `600` |

> **Egress / privacy:** enabling the `open-meteo` source performs an outbound HTTPS GET to
> `api.open-meteo.com` carrying the configured latitude/longitude (nothing else, no API key). It ships
> **disabled**; turning it on (`HESTIA_OUTDOOR_TEMP=1`, with `HESTIA_LAT`/`LON` set) is your explicit
> opt-in. An unset/blank/false flag — or no coordinates — means the poller never starts (zero egress).
> Like the baby-monitor poller it runs off the event loop and keeps the last value on a failed fetch.

### Source — `local` (433 MHz weather sensors via `rtl_433`)

Set `HESTIA_OUTDOOR_TEMP_SOURCE=local` (with `HESTIA_OUTDOOR_TEMP=1`) to feed `outdoor_temp` from a
local 433 MHz weather sensor decoded by the external **`rtl_433`** binary instead of the cloud —
**on-LAN, zero egress**. The two `outdoor_temp` sources are **mutually exclusive** (exactly one feeder
runs); an unknown/typo source disables `outdoor_temp` entirely (fail-safe). `rtl_433` is invoked as a
subprocess (no shell), so it is a runtime *system* dependency, not a Python package — the zero-deps rule
holds.

This is a **PUSH** feeder: hestia spawns **one long-lived** `rtl_433 -d <dev> -F json` and applies each
matching reading the instant `rtl_433` streams it (no polling interval, no reception window). Alongside
`outdoor_temp` it also fills a display-only **`outdoor_humidity`** (%RH) global when the packet carries it.
The same single 433.92 MHz `rtl_433` process can also route a **second 433 MHz sensor** (with a
different `channel` or `model` from the outdoor sensor) via `HESTIA_RTL433_CRIB_MODEL` / `CRIB_CHANNEL` /
`CRIB_ID` into **`crib_temp`** (+ `crib_temp_ts`). Set the crib filter values once the second 433 MHz
sensor appears on `/api/rf433`. If `rtl_433` exits (e.g. `rtl_tcp` restart), any nonzero exit is logged
with bounded stderr diagnostics and the stream is relaunched after `HESTIA_RTL433_RESTART_SECS`.

| Env var | Meaning | Default |
|---|---|---|
| `HESTIA_RTL433_DEVICE` | rtl_433 `-d` source — e.g. `rtl_tcp:127.0.0.1:1234` or `0` for a direct dongle | `rtl_tcp:127.0.0.1:1234` |
| `HESTIA_RTL433_MODEL` | outdoor route: only accept readings whose `model` matches (recommended) | — (any) |
| `HESTIA_RTL433_ID` | outdoor route: only accept readings whose sensor `id` matches; **`*` = any id** (for a sensor whose id randomises on each battery change) | — (any) |
| `HESTIA_RTL433_CHANNEL` | outdoor route: only accept readings on this `channel` (a physical DIP switch, **stable** across battery changes); pair with `HESTIA_RTL433_ID=*` to track one sensor across battery swaps yet still exclude a neighbour on another channel | — (any) |
| `HESTIA_RTL433_CRIB_MODEL` | crib route: enable the second 433 MHz target into `crib_temp` (+ display-only `crib_humidity` + `crib_temp_ts`) for packets matching this `model`. Supersedes `HESTIA_NIANIA_*` if both are configured | — (off) |
| `HESTIA_RTL433_CRIB_ID` | crib route: only accept readings whose sensor `id` matches (`*` = any id) | — (any) |
| `HESTIA_RTL433_CRIB_CHANNEL` | crib route: only accept readings on this `channel` (rejects packets without `channel`) | — (any) |
| `HESTIA_RTL433_BATTERY_WARN` | opt-in low-battery signal (`outdoor_battery_ok` / `crib_battery_ok` badge on the dashboard; low-battery transition warning logged for the crib route). Off by default because some sensors (e.g. a rechargeable `Prologue-TH`) report low *permanently* | off |
| `HESTIA_RTL433_PROTOCOL` | restrict decoding to **one** rtl_433 protocol number (`-R`). With two sensors of different protocols, leave `PROTOCOL` **unset** (or both sensors must share that single protocol) | — (all) |
| `HESTIA_RTL433_RESTART_SECS` | delay before relaunching `rtl_433` after it exits, clamped to `[1, 600]` | `30` |

> Filters (`MODEL` / `ID` / `CHANNEL`, and `CRIB_MODEL` / `CRIB_ID` / `CRIB_CHANNEL`) are **exact,
> case-sensitive** string matches (`id` / `channel` are `str()`-ed first, so int `1` matches `"1"`), each
> skipped when unset/empty. When a `CHANNEL` filter is set, a packet that **omits** `channel` is rejected
> (it is a different device). The crib sensor must be a **second 433 MHz sensor** with a different
> `model` or `channel` from the outdoor sensor; each decoded packet is routed to **at most one** target
> (outdoor or crib): if a packet matches both active filters, hestia treats it as a config error, logs it
> once, and skips updating either target.
>
> **Crib precedence, humidity & battery:** if both `HESTIA_NIANIA_*` and `HESTIA_RTL433_CRIB_MODEL` are
> configured, the `rtl_433` crib route wins — hestia logs a warning once and does **not** start the
> Tuya poller. Crib humidity is populated into the display-only `crib_humidity` global (no rule trigger,
> contract-gated at 0.62.0; Tuya keeps it `null`). Low battery for crib populates `crib_battery_ok`
> (contract-gated at 0.62.0) and is logged once per transition into low when `HESTIA_RTL433_BATTERY_WARN`
> is enabled. Known limitation:
> a global-field trigger edge (`crib_temp` / `outdoor_temp`) that fires while no gateway is connected
> is dropped and consumed (identical to the Tuya poller), so it will re-arm only once the reading
> crosses back below the threshold and then rises again.

> **Hardware requirement:** `local` needs a **433-tuned antenna near the sensors** and a **dedicated**
> SDR/`rtl_tcp` endpoint. Do **not** point `HESTIA_RTL433_DEVICE` at an `rtl_tcp` shared with another
> consumer — neither an FM/RDS receiver (a 433 retune **monopolises** the dongle) nor a second `rtl_433`
> (`rtl_tcp` serves a **single client**, so the second reader silently gets nothing). hestia consumes the
> long-lived stream, takes each matching finite `temperature_C` (+ `humidity` for outdoor, and `battery_ok`
> if present), and **terminates and reaps** its `rtl_433` child on shutdown so a leaked process can never
> block the SDR.

> **Freshness badge (dashboard):** each sample stamps the time it landed (`outdoor_temp_ts`, and
> `crib_temp_ts` for the crib temperature), surfaced under the reading as a muted "**N ago**" badge
> that turns **red** once the reading is stale (no sample for >15 min). A silent sensor therefore shows
> visibly stale instead of freezing a believable-but-old number — this is the canonical dead-sensor signal,
> independent of battery chemistry. The optional low-battery flag (`outdoor_battery_ok`, see
> `HESTIA_RTL433_BATTERY_WARN`) adds a red "🪫 low" to the badge; it stays `null` (no badge) while that
> opt-in is off (the default).

> **Two-sensor 433 MHz example (outdoor + crib on 433.92 MHz):**
>
> ```
> HESTIA_OUTDOOR_TEMP=1
> HESTIA_OUTDOOR_TEMP_SOURCE=local
> HESTIA_RTL433_DEVICE=rtl_tcp:127.0.0.1:1234
> HESTIA_RTL433_MODEL=Prologue-TH
> HESTIA_RTL433_ID=*            # any id — survives the random renumber on each battery swap
> HESTIA_RTL433_CHANNEL=1       # the physical DIP switch — stable, and excludes a neighbour on another channel
> HESTIA_RTL433_CRIB_MODEL=Nexus-TH   # second 433 MHz sensor (set once seen on /api/rf433)
> HESTIA_RTL433_CRIB_ID=*
> HESTIA_RTL433_CRIB_CHANNEL=2        # distinct channel/model from outdoor
> # HESTIA_RTL433_PROTOCOL            # leave unset when outdoor and crib use different protocols
> # HESTIA_RTL433_BATTERY_WARN        # leave off if outdoor uses a rechargeable cell (always reports low)
> ```
>
> Why `ID=*` + `CHANNEL` matters (per rtl_433's `Prologue-TH` decoder): the `id` is *"a random id
> generated when the sensor starts"* (the **same** battery often yields the same id, a **new/replaced**
> one a different id), and `channel` is a separate sensor-set field — so `id` is the volatile part and
> `channel` the stable one.
>
> The `battery_ok` flag is genuine (`0` = low, `1` = ok), but two quirks make the badge opt-in: the decoder
> notes *"the first reading always says low"* (so even a fresh alkaline shows a transient low on power-up),
> and a **rechargeable** cell reads `battery_ok=0` **persistently** (its ~1.2 V sits below the sensor's
> threshold). So the low-battery flag is only meaningful with an alkaline cell, settled after the first
> reading — and the freshness badge above is the chemistry-independent "sensor went silent" signal.
