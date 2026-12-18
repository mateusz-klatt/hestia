# Medical Appointment Slot Monitor

> **Status:** Slice 1 (client, parser, slot diff; #299) and slice 2 (persistence, poller, owner inbox alerts; #304) are implemented. The monitor is **off by default** (`HESTIA_APPOINTMENTS_ENABLED`). **Nothing has been checked against the real portal:** the request and response formats are assumptions tested only with synthetic fixtures. Do not enable it before the gates in §12 are met.

## 1. Goals and non-goals

### Goals

- Detect newly opened doctor-appointment slots on Polish private medical portals. **Centrum Medyczne CMP** is the only supported provider; **LUX MED** is documented for a possible later slice.
- Compare slots with the owner's watch criteria: specialty and/or doctor IDs, location IDs, date/time window, and an optional *"better than my currently booked appointment"* rule.
- Alert **only the configured owner**, who then books manually in the portal.
- Poll from the server only, at a low rate, and keep as little data as possible (GDPR Art. 9).

### Non-goals

- **No booking, reservation, cancellation, or account changes.** Hestia only notifies.
- **No sharing.** Watches and alerts never reach household members, delegates, `/api/events`, or `/api/audit`.
- **No medical records or patient data.** Hestia does not request or store diagnoses, visit notes, results, prescriptions, PESEL numbers, patient IDs, or patient names.
- **No LUX MED implementation.** The config loader rejects any provider other than `"cmp"`.

---

## 2. Module boundary

The feature lives in `hestia/appointments/`:

| Module | Responsibility |
| --- | --- |
| `config.py` | Feature flag, strict JSON config loader, secret-file reader, and typed settings for watches, booked slots, credentials, and poll policy. |
| `cmp_client.py` | Read-only `POST /GetScheduler` client with an injectable `Transport`, request cap, spacing, `Retry-After`, backoff, and fixed error codes. |
| `parser.py` | Pure response parser. Normalizes times to `Europe/Warsaw` and skips malformed or unavailable entries. |
| `slots.py` | Pure slot matching, "better than booked" rule, deduplication, sorting, and slot digests. |
| `store.py` | SQLite state, comparison with stored hashes, backoff state, alert limits, and purges. |
| `poller.py` | Background poller and the always-on purge task. |
| `notify.py` | Alert creation, and alert text built when the inbox is read. |

Outside the package:

- `hestia/web.py` calls `register()` in `make_app()`, which adds one `app.cleanup_ctx` hook.
- `hestia/migrations/versions/0034_appointments_watch.py` and `hestia/db.py` define the tables.
- `hestia/budget/owner_inbox.py`, `analytics_views.py`, and `analytics_api.py` serve the alerts. `hestia/api_contract.py` defines their format since contract `0.58.0`.

There are no appointment HTTP routes and no appointment UI.

```mermaid
flowchart LR
    CFG["config.py<br/>flag, config, 0400 secrets"] --> POLL["poller.py"]
    POLL --> CLIENT["cmp_client.py"]
    CLIENT -->|"POST /GetScheduler"| CMP["CMP portal"]
    CMP -->|"JSON (memory only)"| PARSER["parser.py"]
    PARSER --> STORE["store.py + slots.py<br/>compare with stored hashes"]
    STORE --> DB[("SQLite<br/>hashes and dates")]
    STORE --> NOTIFY["notify.py"]
    NOTIFY --> DB
    DB --> INBOX["Owner inbox<br/>contract 0.58.0+"]
    INBOX --> OWNER["Owner books manually"]
```

---

## 3. Providers

### 3.1 Centrum Medyczne CMP

- **Base URL:** `https://ic-api.cmp.med.pl/api/v1` by default. HTTPS only; redirects are disabled.
- **Endpoint:** `POST /GetScheduler`, an availability query. No reservation or booking route is called.
- Runs inside the existing Hestia container, with no browser or emulator.

#### Assumptions that still need a live check

No live call was made while writing either slice. Every item below **must be verified against the real portal, with the owner's consent, before the monitor is enabled**:

| Area | Assumption in the code | To verify during live recon |
| --- | --- | --- |
| Authentication | Supports `auth_mode: "none"` (no header) or `auth_mode: "bearer"` (`Authorization: Bearer <token>` loaded from a `0400` file). | Whether `/GetScheduler` permits anonymous queries, requires a static/long-lived bearer token, or requires a login/refresh flow and session cookie; token lifetime and refresh endpoint. |
| Request payload | JSON body with `dateFrom` (`YYYY-MM-DD`), `dateTo` (`YYYY-MM-DD`), and optional `specialtyId`, `doctorIds` (list), `locationIds` (list), `serviceId`. | Exact field names and casing (`camelCase` vs `PascalCase`), scalar vs array types (`clinicId` vs `locationIds`), max allowed date span per request, and pagination behavior. |
| Response envelope | JSON object containing `days` array of `{ "date": "YYYY-MM-DD", "slots": [...] }` (plus optional top-level `specialtyId`). | Exact wrapper key (`days`, `schedules`, `data`, `items`, or root array) and whether empty dates are omitted or returned with `slots: []`. |
| Slot fields | `slotId`, `startTime` (ISO datetime or `HH:MM` paired with day `date`), optional `endTime`, `doctorId`, `locationId`, `specialtyId`, optional `doctorName`, `locationName`, `available` (bool, default `true`), `telemedicine` (bool, default `false`). | Exact field names, whether doctor/clinic IDs are integers or strings, whether unavailable slots appear in the list, and whether any slot-type flags (e.g. NFZ vs private/commercial) must be filtered. |
| Timezone semantics | Naive timestamps are wall-clock `Europe/Warsaw`; offset-aware timestamps (`Z` or `+01:00`/`+02:00`) are converted to `Europe/Warsaw`. Both nonexistent DST spring-forward times and ambiguous fall-back DST fold times (without an explicit offset) are rejected per entry with a safe parse warning; out-of-range offsets (`OverflowError`) are also skipped per entry without crashing the poller. | Whether CMP emits naive Warsaw wall-clock strings, UTC `Z` timestamps, or explicit offsets across CET/CEST transitions. |
| Error & rate-limit contract | `401`/`403` = auth failure (no retry); `429` and `5xx` = retryable with `Retry-After` (delta-seconds or HTTP-date) and exponential backoff; other non-200 = non-retryable. | Whether CMP signals expired auth or rate limits via HTTP status codes or soft HTTP `200` error envelopes, and what headers (`Retry-After`, WAF challenge pages) appear under load. |

A mismatch can go unnoticed. If the `days` wrapper is right but the slot fields are wrong, the parser skips every entry and the poller still records the watch as `ok` with no slots. During the live check, compare the parsed slots with what the portal shows.

### 3.2 LUX MED (documented only)

LUX MED's patient portal uses **Imperva (Incapsula)** bot detection, a dynamic **`pact`** request-integrity header, **XSRF** tokens, and mandatory **MFA**. Bypassing these is fragile and risks account lockout or Terms of Service issues.

| Option | Approach | Pros | Cons / risks |
| --- | --- | --- | --- |
| **A (recommended fallback)** | Official Android app driven through `adb` and UIAutomator/Accessibility, on a spare phone over USB or an x86_64 KVM emulator. | Uses the real app; the owner completes MFA. | Breaks on app layout changes; Play Integrity may reject emulators; needs a private bridge to Hestia. |
| **B** | Owner-authenticated browser profile with passive DOM inspection. | Reuses a normal browser session. | Imperva challenges, session expiry, poor unattended stability. |
| **C** | Provider notifications or wait-list emails read by a mail rule, if offered. | No polling; least maintenance. | Depends on the provider; usually slower. |

If this is taken up later: keep it read-only, send only minimal signed slot data over private networking, store no screenshots, poll every 20–30 minutes in the daytime only, and pause on MFA, session expiry, or an unexpected screen. Do not start before CMP works end to end.

---

## 4. Data flow

1. **Startup.** Unless the flag is exactly `"1"`, no config or secret file is opened and no poller starts. With the flag on, the poller starts only if the config and secrets load and `owner` is an existing Hestia user. Otherwise Hestia logs a fixed reason and runs without the poller.
2. **Cycle.** The first cycle runs at startup if the time is inside active hours. Each cycle has one request budget. It skips watches in cooldown and starts from a saved position, so a small budget does not starve later watches.
3. **Query and parse.** The response is parsed strictly in memory. Raw responses are never logged or written to disk.
4. **Compare and store.** Matching slots become keyed hashes, which are compared with the stored hashes in one transaction. Stored hashes that are no longer present are deleted.
5. **Alert.** New matching slots become owner inbox alerts, within the limits in §9.

Each enabled start and each purge on disable changes a generation number in `app_meta`. A worker holding an old number stops and cannot write data back after a purge.

---

## 5. Criteria configuration

`HESTIA_APPOINTMENTS_CONFIG` holds the absolute path of a JSON file: up to 16 KiB, mode `0400` or `0600`, a regular file owned by the Hestia runtime UID, no symlink. Unknown keys, duplicate keys, and `NaN`/`Infinity` are rejected. Changes take effect after a restart.

### Example synthetic configuration

```json
{
  "owner": "example-owner",
  "auth_mode": "bearer",
  "auth_token_env": "HESTIA_APPOINTMENTS_CMP_TOKEN_FILE",
  "hmac_key_env": "HESTIA_APPOINTMENTS_HMAC_KEY_FILE",
  "poll_policy": {
    "min_interval_seconds": 600,
    "max_interval_seconds": 900,
    "max_requests_per_run": 6,
    "max_retries": 3,
    "base_backoff_seconds": 2,
    "max_backoff_seconds": 60,
    "min_request_spacing_seconds": 1,
    "active_start": "06:00",
    "active_end": "23:00"
  },
  "watches": [
    {
      "watch_id": "cmp-checkup-1",
      "provider": "cmp",
      "label": "Checkup A",
      "specialty_id": "spec-01",
      "doctor_ids": ["doc-101", "doc-102"],
      "location_ids": ["loc-01"],
      "date_from": "2026-12-01",
      "date_to": "2026-12-31",
      "time_from": "08:00",
      "time_to": "17:00",
      "booked_slot": {
        "start": "2026-12-20T14:00:00+01:00",
        "doctor_id": "doc-101",
        "location_id": "loc-01",
        "min_improvement_minutes": 60,
        "require_same_doctor": false,
        "require_same_location": false
      },
      "only_better_than_booked": true
    }
  ]
}
```

### Field rules

- `owner`: required Hestia username (max 128 chars).
- `cmp_base_url`: optional HTTPS URL without credentials, query, or fragment.
- `auth_mode`: `"none"` (default) or `"bearer"`.
- `auth_token_env`: required only with `"bearer"`. Names the env variable that holds the absolute path of the token file.
- `hmac_key_env`: **required for the poller to start.** Names the env variable that holds the absolute path of the HMAC key file: at least 32 random bytes, different from `HESTIA_SESSION_SECRET` and the token.
- `poll_policy`: optional; see §6 and §9 for fields and defaults.
- `watches`: 1 to 20 entries with unique `watch_id`s (`[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`):
  - `provider`: `"cmp"`.
  - `specialty_id` and/or `doctor_ids`: at least one is required.
  - `location_ids`: optional; empty means any location.
  - `date_from`, `date_to`: required `YYYY-MM-DD`, at most 180 days apart. A watch whose `date_to` has passed is still polled, so remove it.
  - `time_from`, `time_to`: optional inclusive `HH:MM` limits in `Europe/Warsaw`.
  - `service_id`: optional provider service ID.
  - `label`, `specialty_label`, `clinic_label`: optional text (max 64 chars each) shown in slot alerts. `label` is used when `specialty_label` is missing. **Leave them out or use neutral tags** such as `"Checkup A"`; never enter doctor names, clinic names, specialties, or conditions.
  - `booked_slot`: optional. `start` needs an explicit UTC offset. Optional `doctor_id`, `location_id`, `min_improvement_minutes` (`0..10080`), `require_same_doctor`, `require_same_location`.
  - `only_better_than_booked`: default `false`; `true` requires `booked_slot`. When `true`, only slots that beat `booked_slot` raise an alert.

### "Better than currently booked" rule

A slot is better when it meets the same-doctor and same-location requirements, if set, and starts earlier than `booked_slot` by at least `min_improvement_minutes`. With `0`, any earlier start counts. Times are compared in UTC.

---

## 6. Cadence and rate limits

| `poll_policy` field | Default | Meaning |
| --- | --- | --- |
| `min_interval_seconds`, `max_interval_seconds` | 600, 900 | Random delay between cycles (minimum allowed: 300). |
| `active_start`, `active_end` | `06:00`, `23:00` | Polling hours in `Europe/Warsaw`; the end is exclusive. |
| `max_requests_per_run` | 6 | Requests per cycle, retries included (max 20). Remaining watches wait for the next cycle. |
| `min_request_spacing_seconds` | 1 | Gap between requests. Requests never run in parallel. |
| `max_retries` | 3 | Retries after `429`, `5xx`, or a network error (max 5). |
| `base_backoff_seconds`, `max_backoff_seconds` | 2, 60 | Exponential retry delay with jitter. |
| `failure_backoff_base_seconds`, `failure_backoff_max_seconds` | 900, 21600 | Cooldown after a failed watch; doubles with each failure. |
| `circuit_breaker_threshold` | 5 | Failures in a row before the owner is alerted. |

- **`Retry-After`** is honored. If it is longer than `max_backoff_seconds`, the watch goes into a stored cooldown of at least that length.
- **`401`/`403`** is not retried. The owner is alerted once and the watch waits `failure_backoff_max_seconds` before trying again.
- **Circuit open** means an alert and a longer cooldown. The watch keeps trying at that slower rate; a success resets it.
- Other non-`200` responses fail without a retry in that cycle.
- The first cycle after quiet hours starts at `active_start` with no random delay.

---

## 7. Secrets

- **Location:** `./data/secrets/` on the host (`0700`), seen as `/data/secrets/` in the container. Set the optional `HESTIA_APPOINTMENTS_SECRETS_DIR` to reject config, token, and key paths outside one directory.
- **Files,** all owned by `1000:1000`:
  - `appointments.json`: config, `0600` or `0400`.
  - `appointments-hmac.key`: HMAC key, exactly `0400`.
  - `appointments-cmp.token`: bearer token, exactly `0400`; only with `auth_mode: "bearer"`.
- Symlinks, special files, other owners, other modes, and oversized files are rejected.
- Errors and logs use fixed codes and never include tokens, paths, config values, or payloads. Never commit these files or paste them into chat or logs.

---

## 8. Data model and retention

Migration `0034` creates four tables:

| Table | Key | Other columns |
| --- | --- | --- |
| `appointments_watch_state` | `owner`, `watch_id` | `provider`, `last_status`, `last_error_code`, `consecutive_failures`, `last_run_at`, `next_poll_at`, `cooldown_until`, `attention_notified_at`, `notify_window_start_at`, `notify_window_count`, `updated_at` |
| `appointments_active_slots` | `owner`, `watch_id`, `slot_hash` | `slot_date`, `better_than_booked`, `pending_notify`, `first_seen_at`, `last_seen_at`, `expires_at`, `notified_at` |
| `appointments_inbox_alerts` | `owner`, `watch_id`, `slot_hash` | `slot_date`, `alert_kind` (`new_slot` or `better_slot`), `created_at`, `expires_at` |
| `appointments_poller_state` | `owner` | `next_watch_index`, `updated_at` |

- `last_status` is `ok`, `backoff`, `auth_attention`, or `circuit_open`. The schema also allows `error`, which the code does not use.
- `slot_hash` is an HMAC-SHA256 over the watch ID, provider, UTC start, doctor ID, location ID, and specialty ID. Only the slot's date is stored in clear, never its time, portal IDs, or names.
- The migration also allows the two appointment kinds in `budget_owner_inbox_reads`. The generation number and disable time are stored in `app_meta`.
- Changing the HMAC key replaces all hashes at the next successful poll, so open slots alert once more.

### Retention rules

- **No slot history.** A slot missing from the next successful poll is deleted at once, with its alert and read marker.
- **Expiry.** Slots are deleted once their date has passed or they have not been seen for `slot_ttl_seconds` (default 7 days). Alerts expire after `alert_ttl_seconds` (default and maximum 24 hours).
- **Removed watches** are deleted with all their data at the next poll cycle.
- **Flag off: everything is deleted at the next server start,** with no 7-day wait. This covers all four tables, appointment read markers, and any appointment entries in the inbox audit.
- **When it runs.** The purge task runs at server start and every 24 hours, whether the flag is on or off. With the flag on, it only removes expired data; each poll cycle does the same.
- **Manual purge.** `AppointmentsStore.purge_owner()` exists, but no route, command, or UI calls it. To delete the data, turn the flag off and restart.
- **Backups** keep whatever the database held when they were made: hashes, dates, watch IDs, and poll status.

---

## 9. Notifications

The only channel is the owner inbox, `GET /api/budget/analytics/inbox`. Push and email are not implemented for appointments.

**The web UI does not show these alerts yet.** The server returns them only to clients that send `X-Hestia-Contract-Version` `0.58.0` or later. The web inbox sends no version, and native device tokens cannot read the owner inbox. The route also needs `HESTIA_BUDGET_ANALYTICS_ENABLED=1`.

- **`appointment_slot`:** status (`new_slot` or `better_slot`), date, and a message built at read time from the config labels, or generic text if there are none. The message is in English and gives the date but **not the time**, because the time is not stored.
- **`appointment_attention`:** status (`authorization` or `circuit_open`), error code, and failure count. Raised once per episode and cleared when the watch recovers.
- **Deduplication:** a slot alerts once while it stays available. If it disappears and returns, it alerts again. On the first poll, every matching slot is new.
- **Limit:** `notify_max_per_window` (default 5) slot alerts per watch in `notify_window_seconds` (default 3600). The rest wait for a later poll.
- **Isolation:** the household inbox, `/api/events`, and `/api/audit` never carry these alerts, and marking one read writes no audit entry.

Any future push or email must use generic text only, with no specialty, doctor, clinic, or health wording.

---

## 10. Privacy (GDPR Art. 9)

Which specialties, doctors, or clinics a person is looking for can reveal **data concerning health** under **GDPR Article 9(1)**. Therefore:

1. **Owner only.** Data belongs to the one configured `owner`, with no household or delegated access.
2. **Config file.** It holds portal IDs and possibly the exact booked appointment time, so it is Art. 9-relevant. Keep names and medical terms out of it, including the label fields, and keep it at `0600` or `0400`.
3. **Database.** Only hashes, dates, watch IDs, and health data are stored (§8). Use neutral watch IDs.
4. **Logs.** Only counts and fixed codes are logged.
5. **Outbound traffic.** Only the configured portal is contacted. It receives the search criteria, and the token if one is set.
6. **Privacy policy.** `ui/public/privacy-policy.html` does not mention the monitor yet. **It must be updated before the monitor is enabled in production** (and `ui/public/terms-of-service.html` reviewed). It must cover:
   - the optional, owner-only monitor, which is off by default;
   - the scheduling criteria kept in the config file;
   - the portal that is queried;
   - what SQLite stores, how long, and that it is deleted at the next start after the monitor is turned off;
   - the GDPR Art. 9 notice.

---

## 11. Deploy target

The CMP monitor runs inside the existing Hestia container and needs no extra service. A LUX MED phone harness would need a separate host with a USB phone or x86_64 KVM.

---

## 12. Rollout

Slices 1 and 2 are merged and off. These gates remain, in order:

1. **Owner decision** to continue ([#505](https://github.com/mateusz-klatt/hestia/issues/505)).
2. **Live check** of every assumption in §3.1, with the owner's consent and outside CI. Fix the client, parser, and fixtures where they differ.
3. **Visible alerts.** Give the owner a client that shows them (§9).
4. **Privacy policy** updated (§10).
5. **Secrets** created on the host:
   ```sh
   install -d -m 0700 ./data/secrets
   umask 077
   python3 -c 'import os,sys; sys.stdout.buffer.write(os.urandom(32))' > ./data/secrets/appointments-hmac.key
   chmod 0400 ./data/secrets/appointments-hmac.key
   # Create appointments.json (0600) and, for auth_mode=bearer, appointments-cmp.token (0400).
   stat -c '%u:%g %a %s' ./data/secrets/appointments*   # expect 1000:1000, 600 (config), 400 (key, token)
   ```
6. **Enable.** Pass `HESTIA_APPOINTMENTS_ENABLED=1`, `HESTIA_APPOINTMENTS_CONFIG=/data/secrets/appointments.json`, and the variables named by `hmac_key_env` and `auth_token_env` through the service's `environment` section in `docker-compose.override.yml`; the stock Compose file does not forward `.env`. Recreate the container and look for `Appointments poller enabled watches=N` in the log. A `poller disabled reason=...` line means it did not start.

**Rollback:** remove the flag or set it to `0`, then recreate the container. Polling stops and all appointment data in the live database is deleted at startup. Delete the config, key, and token files if they are no longer needed.

---

## 13. Open questions for the owner

1. **Continue or leave it off?** See #505.
2. **CMP access:** does `GetScheduler` need a login, and do the formats match §3.1? This needs the live check.
3. **Notification channel:** is the inbox enough once a client shows it, or is push or email needed too? Should the alert include the slot time, which would mean storing it?
4. **LUX MED hardware:** if it goes ahead, a spare Android phone over USB or a KVM emulator?
5. **Privacy policy wording:** name Centrum Medyczne CMP, or say "owner-configured medical portals"?

Settled in code: polling runs 06:00–23:00 by default, and "better" means earlier by a set margin with optional same-doctor and same-location rules, without preference tiers.
