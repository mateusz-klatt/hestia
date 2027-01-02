# Deploy runbook

Standing procedure for shipping a migration, plus the deploy 31 incident that set it.

## Incident note, 2026-11-23, deploy 31

Migration `0020` failed with `FOREIGN KEY constraint failed`. Rollback to deploy 30 took about 1.5 min. The backup was clean.

Root cause: `batch_alter_table` on SQLite combined with `PRAGMA foreign_keys=ON` inside the migration transaction, plus a shadow verify that used a bare engine without the production pragmas.

The runner fix: `hestia.db.init_db` and `hestia.db.downgrade_db` share one dedicated connection: foreign keys off (the pragma must read back `0`), a real `BEGIN IMMEDIATE`, Alembic, then `PRAGMA foreign_key_check` before commit. A violation rolls the migration back. `0020` also drops a leftover `_alembic_tmp_*` table before its batch rebuild. Other connections still open with the production pragmas, including `PRAGMA foreign_keys=ON`.

## Standing shadow-verify procedure

Run this for every migration, against a copy, before the deploy. Leave the production backup itself untouched.

1. Copy the production backup on the host. Mode `0600`. No network: do not send the file off the machine, and run the verify process with network disabled.

   ```sh
   umask 077
   cp /path/to/hestia-backup.db /tmp/hestia-shadow.db
   chmod 0600 /tmp/hestia-shadow.db
   ```

2. Record `COUNT(*)` for every application table on that copy (skip `sqlite_%`).

3. Run `hestia.db.init_db` on the copy. That applies the real pragmas (`journal_mode=WAL`, `synchronous=FULL`, `foreign_keys=ON`, `busy_timeout=5000`). Do not open a bare engine.

4. Check `PRAGMA integrity_check` returns `ok`, and `PRAGMA foreign_key_check` is empty.

5. Check `sqlite_master` has no table named `_alembic_tmp_%`:

   ```sql
   SELECT name FROM sqlite_master
    WHERE type = 'table' AND name LIKE '!_alembic!_tmp!_%' ESCAPE '!';
   ```

6. Compare row counts against the copy (the counts from step 2). Tables the migration does not add or drop must match.

7. Run `downgrade_db` to the previous revision using the explicit copy path. Repeat the integrity, foreign-key, and leftover-table checks from steps 4–5, and check surviving rows against the counts from step 2. Tables or columns intentionally removed by the downgrade lose their data.

   Before downgrading across `0027` to `0026` or earlier, check the shadow copy
   for manually forwarded receipts (`forwarded_manually != 0` or
   `forwarded_sender_domain IS NOT NULL`) and Gmail provenance rows with
   `trust_path = 'owner_forward'`. Migration `0027` refuses the downgrade if
   either is present. Record removals on the shadow copy when preparing the
   downgrade and account for them in the surviving row counts.

8. Run `init_db` again. `downgrade_db` drops the cached engine for that path, so this call upgrades back to head in the same process. Repeat the checks from steps 4–6.

9. Delete the copy.

```python
from hestia.db import downgrade_db, init_db

init_db("/tmp/hestia-shadow.db")
# integrity_check, foreign_key_check, no _alembic_tmp_%, row counts against the copy
downgrade_db("/tmp/hestia-shadow.db", "0021")  # previous revision when head is 0022
# integrity_check, foreign_key_check, no _alembic_tmp_%, surviving rows
init_db("/tmp/hestia-shadow.db")
```

`init_db(path=None)` uses `HESTIA_DB` (or its configured default). Downgrades require an explicit path: `downgrade_db(None, "0019")`, an empty path, or a whitespace-only path raises `ValueError` before resolving a target or touching the engine cache. `downgrade_db(path, None)` and empty or invalid revisions also raise `ValueError`; omitting the required revision argument raises `TypeError`. Always pass both the copy path and target revision.

**Production rollback runbook:** roll back the schema only with `hestia.db.downgrade_db(path, revision)`, never with the bare `alembic downgrade` CLI. The runner applies the FK-off transaction and the post-migration `PRAGMA foreign_key_check`. A bare CLI connection keeps the production pragmas, so a batch rebuild can fail with `FOREIGN KEY constraint failed` or leave the database half-migrated.

After rolling back from authz PR 2+ to PR 1, ask users to reload open Budget tabs; a stale PR 2 tab may show another user's ledger on view switch until reload.

## Batch migrations on referenced tables

SQLite `batch_alter_table` rebuilds a table by copying it and dropping the original. Child foreign keys reject that `DROP` while `PRAGMA foreign_keys=ON`, and SQLite ignores a change to that pragma inside a transaction. A batch migration on a table that other tables reference has to go through this path (`init_db` / `downgrade_db`), not a bare engine.

## Verified batch migrations and future risks

`tests/test_migration_downgrade.py` runs a populated database from head through every revision down to `0001`, then upgrades again. Each step checks integrity, foreign keys, leftover batch tables, and the expected surviving rows. The `0003` and `0002` downgrades rebuild `users` while `user_settings` still references it; the runner's FK-off transaction preserves both. Budget rows survive until the downgrade that intentionally drops their tables. Upgrading restores schema, not deleted budget data, roles, disabled flags, labels, or category parent links; `0002` backfills surviving users to `admin` and `0003` defaults them to enabled.

Within `0019`–`0022`, only `0020` (categories) and `0021` (annotations) use `batch_alter_table`. Both already drop leftover batch tables before upgrade and downgrade; the same regression test covers all four guards with populated referencing rows. `0019` and `0022` create/drop tables and indexes without batch rebuilds.

Future migrations that batch-alter `budget_receipts`, which lines reference, need the same guards and populated round-trip checks.

## Damaged device data

Hestia starts even if a saved device entry is damaged. It leaves out what it can't read and logs a warning. The next save replaces the stored data, so the original is kept for a repair:

- **SQLite:** at the start, the text of each damaged entry is copied to `app_meta`, under the key `damaged_node:<device>:<checksum>` that the warning names. To bring an entry back, stop Hestia, correct the text and write it to `entry_json` in the table `nodes`.
- **JSON file:** the first save copies the whole file to `registry.json.damaged-…` in the same folder, with a new name each time. If that fails, the save fails too, and the damaged file stays.

The one-time import of `registry.json` into SQLite stops the start if the file is damaged. Repair the file, or move it away to start without any devices.

If Hestia can't read which channel of a switch is excluded from the house-wide scenes, it excludes the whole switch until an administrator changes that on the page.

## Alarm push notifications

Configure the providers independently in the `hestia` service environment. Mount their private key files
read-only and make them readable by the container's UID 1000. Keep the host files out of the checkout.

| Environment variable | Purpose |
| --- | --- |
| `HESTIA_APNS_KEY_ID` | Apple Push Notification service signing key identifier. |
| `HESTIA_APNS_TEAM_ID` | Apple developer team identifier. |
| `HESTIA_APNS_KEY_PATH` | Container path to the APNs `.p8` P-256 private key. |
| `HESTIA_APNS_TOPIC` | Optional APNs topic. Defaults to `ie.klatt.vesta`. |
| `HESTIA_FCM_SERVICE_ACCOUNT_PATH` | Container path to the Firebase service-account JSON file. Its `project_id` selects the FCM project. |

Omit a provider's variables to disable it. Startup requires all three APNs signing variables when any
APNs variable is set. For FCM, grant the service account permission to send FCM HTTP v1 messages in its project.

The API registers installations at `/api/alarm/push-token` with `X-Hestia-Contract-Version: 0.91.0`.
Sessions with `alarm.view` can register using the installation UUID. A presence-scoped device credential uses its
bound device ID as the installation UUID. Alerts go only to accounts that hold `alarm.view` at the time of sending.
The presence-device list takes a device's platform from the active registration with the same username
whose installation UUID equals the device ID. It shows `null` when there is none. A `DELETE` with `device_install_id`
removes the caller's registrations for that installation. From contract 0.102.0 an app may add a random
`registration_id` for each sign-in: every alert carries it, and a `DELETE` with it removes only that registration.
A token that is registered to another user gets `409 alarm_push_token_conflict`. The exception is an iPhone whose
APNs token, environment and installation UUID all match: the next person to sign in on it takes the registration
over, and the journal records `alarm_push_takeover` with the previous user. A late request with the
`registration_id` of a sign-in that a newer one has followed on the phone gets the same `409`. Fired alarms go to installations whose users
currently have alarm read permission. APNs and FCM use the same generic text, “Alarm: activity at home”.
FCM messages are data-only and high priority: the Android app shows the alert itself, and
tells an alarm from a notice by `kind` (`fired`, `auto_idle`, `member_missing`, `auto_blocked`, `auto_stale` or `credential_ending`).
Vesta for Android 2.1.0 and older show all of them as alarm activity. For an offline phone, FCM keeps messages for up to a day: the latest of each kind, and every `member_missing` and `credential_ending`. Those two have no collapse key, because FCM keeps at most four keys per phone.
Registered installations whose users also hold `system.manage_users` are told once, with
“Alarm: Auto mode cannot arm. There is no active presence device.”,
when Auto mode loses the last device that could report presence. A device removed or revoked through the running
service is noticed at once; one that expired, fell silent or was revoked by a command-line tool is noticed at the
next alarm evaluation, within about a minute. The journal records the notice and the delivery counts.
A notice that could not be sent to every one of those phones is tried again about every five minutes, only for the
phones it hasn't reached, until it is no longer true. After a day without success it is tried once a day, and at each
start. The journal records the first attempt and each later one that reaches or removes a phone. A crash while a
notice is being sent, or a provider's answer that gets lost, can repeat it.
As long as nobody has the notice, it waits, also while no phone of those users is registered. A phone that registers
then gets it within about five minutes, and the day of frequent tries starts anew, also after a restart.

A notice that is no longer true is dropped. It counts as told if it has reached at least one phone. If the same
silence, or the same blocked departure, matters again later, only the phones that missed the notice get it. A phone
that missed a notice about a departure that has ended is not told of it afterwards.

Auto mode waits for a household member who was counted once and no longer is, whether the phone was withdrawn,
removed, signed out or silent for too long. It does not arm until the member is counted again or an alarm manager
leaves them out on the alarm screen; being counted again ends that confirmation, and taking it back can disarm the
alarm. If Auto had armed the alarm before the member dropped out, it can stay armed, or arm again after a gap in
reports, until a counted member is home or somebody changes the mode. Choosing Auto while it is on changes nothing;
switching to disarmed and back to Auto starts afresh. A phone that ends its own reporting (turned off in the app,
signed out, or given a new credential without presence) while the alarm is not armed makes its member block Auto, since
they may be at home. This is remembered until one of their phones reports again, also while another phone of theirs
still counts: if that one then falls silent, they block Auto as well, even if Auto armed in the meantime, and
`auto_blocked` is sent. The same goes for a member who blocked Auto or was left out, and signs in again without
reporting. But if their other phone is withdrawn, removed or signed out while the alarm is armed, the alarm stays armed.
Disabling an account or taking away its presence permission stops the waiting; with the right
back, Auto waits again until the member is counted or left out. A member who never had a reporting phone is
listed but does not keep Auto from arming. The upgrade to contract 0.104.0 (migration 0055) treats every existing
account with any trace of a reporting phone as counted once, so Auto may stop arming until that member is counted
or left out. An account that can't report presence at the upgrade, such as a disabled one, doesn't block until it
can. Accounts have no creation time of their own: audit entries from before the account was added are ignored only
if the audit log still shows when that was. Otherwise a new account that reuses an old name can start as missing; a
manager can then leave the person out.

The same managers get three more notices, also without names, sent and retried like the one above:
- `member_missing`, when a member starts to keep Auto mode from arming. If a member ends their own reporting while Auto
  mode is unarmed and no other phone counts for them, this notice waits 15 minutes so a quick re-pair cancels it;
  switching to `disarmed` cancels the wait and sends nothing. If the alarm is armed by hand during that wait, the notice
  is sent at once and stays queued until delivered, disarmed, or the member becomes counted or left out again.
  An ordinary unsent `member_missing` notice from Auto mode is dropped when the alarm is armed by hand or disarmed.
- `auto_blocked`, when everyone counted is away and a missing member keeps Auto mode from being armed. That includes
  an armed alarm that goes idle because an account was enabled again, a role or permission was given back, or leaving
  a member out was taken back. One each time, until the alarm is armed again or a counted member is home. If a counted
  member returns and leaves again within ten minutes of the notice, the next one waits until those ten minutes are over,
  and is sent only if the alarm is still kept unarmed then. It replaces `member_missing` when both have the same cause.
  If a counted member's last report gets too old before anybody has got the notice, `auto_stale` or `auto_idle` takes
  its place: it isn't known any more then whether everyone is away.
- `auto_stale`, when a counted member's phone went quiet and so keeps Auto mode from being armed: it has sent nothing for
  longer than `presence_stale_s`, or its sign-in has expired. A new sign-in that never reports counts as quiet once it
  is `presence_stale_s` old. It is sent while nobody counted is known to be home, also when the last phone that reported
  goes quiet at home and Auto mode had not armed the alarm: nobody can tell then whether the home is empty. So it can
  also reach a person who is at home with a phone that is off. One for each silence, until that phone reports again;
  phones that go quiet one after the other are told one by one. It is not sent while `auto_blocked` has already told
  of the same unarmed home. The alarm stays idle, so arm it by hand if nobody is home.

A phone's credential ends 180 days after pairing (or 90 days after its last use, whichever comes first). `credential_ending` warns of that
21 days before and again 3 days before, in every mode. The person signs in again in the app, then unpairs the phone
and pairs it again. The order matters: after a budget owner revoked one of their phones, a phone that was unpaired with
the old sign-in can't report again until they sign in. Pairing again without unpairing only rotates the credential. From contract 0.129.0 that starts the 180 days anew, unless
the person signed in before a budget owner revoked one of their phones; then they sign in again first. With an older app
it keeps the 180-day limit and moves only the 90 days of inactivity, up to that limit. Both warnings use the same text, which asks for that
at once and names no period. The warning goes to the phones of the member
whose phone it is. If none of them gets alerts, it goes to the alarm managers, without a name. If the phone is silent
and managers were not reached by an undropped `auto_stale` for that member, it goes straight to the managers (falling
back to the member if no manager gets alerts); an undropped `auto_stale` holds back silent warnings for all of that
member's phones, whereas a dropped one does not, so a manager reached before the drop can receive both. On the final
stage (3 days), if the member's phones cannot be reached for 24 hours, the warning is
sent to the managers too while keeping the member retries alive (with separate progress and told records for member and
managers). With nobody to tell, it waits. If it goes to the managers after all, or back to the member, the tries start
anew. Each is sent once per stage for a credential, and retried like the other notices. There is none if the member has
since paired a phone of the same name and the old one has not reported since. The alarm screen shows the earlier end
date for each phone, and from contract 0.128.0 members with `alarm.view` or `presence.report` can read their own phones.
An app that knows contract 0.115.0 can pair again by itself after that date (#606), as long as the member is signed in
on the phone and may use a budget. A sign-in lasts 30 days; after that,
or if a budget owner has revoked one of their phones since they signed in, they sign in again first. The phone then
counts for the alarm again, unless it had been taken out of it or its credential was revoked. If the answer of the
server got lost, an app that knows contract 0.126.0 can ask again by itself. With an older one, the member turns the
reporting on again in the app (#643).

If no device can report at all, only “There is no active presence device” is sent. The journal records each member who
drops out (`alarm_member_uncounted`), and why each presence device left: `withdrawn` by the phone (also by a
sign-out), `removed` by a manager, or `revoked` with its credential or its member's access.

Only an alarm manager withdraws another member's presence. When a budget owner without those rights revokes a
member's device, the device loses all budget access for good but keeps reporting presence; an alarm manager can
remove it under the presence devices.

In catalog mode, `alarm.view` opens the alarm status, history and live updates. `alarm.control` includes
`alarm.view` and lets a member change the mode and acknowledge events. Changing settings and managing
presence devices also requires `system.manage_users`. The user grant editor can grant the alarm permissions
on their own. Before upgrading, review the accounts with an effective `alarm.view` grant and without
`system.manage_users`, since their existing grant will now open the alarm.

## Household presence automations (contract `0.137.0`, #747)

No database migration is required: rule levels (`[timing_hash, level]`) are stored in `app_meta` under
`automation_household_levels` and pruned atomically whenever automation rules are written.

**Rollback to `v2.5.0`:** `v2.5.0` rejects unknown `household` triggers and conditions when loading rules and skips
those rules, so a subsequent rule save on `v2.5.0` would drop them from storage. Follow this order before rolling back
the container image:

1. Export or back up the saved automation rules.
2. Replace or delete every rule that uses a `household` trigger or condition (restoring any prior `time`/`cron`
   schedule rules).
3. Roll back the container image to `v2.5.0`.

`v2.5.0` ignores `automation_household_levels` in `app_meta`. If you roll back to `v2.5.0` and later upgrade again with
the same rules, the retained `automation_household_levels` entries count as if Hestia had been down in between, so
compare the controlled device (for example, a lamp) once by hand after upgrading again.

## Persistent Budget rule and receipt-device HMAC key

Before deploying counterparty-account rules or pairing receipt devices, configure the dedicated key on the operator host as the user that runs Hestia. The existing `HESTIA_BUDGET_RULE_KEY_FILE` also roots the separate receipt device-token and pairing-code keys. Rotating `HESTIA_SESSION_SECRET` leaves stored rule matching, device tokens, and pending pairing codes valid.

The container runs as UID/GID `1000:1000` (`Dockerfile` `USER 1000:1000`) and `docker-compose.yml` already mounts the host `./data` directory at `/data` read-write, so the key lives inside that existing mount and needs no new volume. On the host, from the compose directory, as the deploy user (no sudo needed when that user is UID 1000; otherwise `chown 1000:1000` afterwards):

```sh
install -d -m 0700 ./data/secrets
umask 077
python3 -c 'import os,sys; sys.stdout.buffer.write(os.urandom(32))' > ./data/secrets/budget-rule.key
chmod 0400 ./data/secrets/budget-rule.key
stat -c '%u:%g %a %s' ./data/secrets/budget-rule.key   # expect 1000:1000 400 32
```

Set `HESTIA_BUDGET_RULE_KEY_FILE=/data/secrets/budget-rule.key` in the `hestia`
service's container environment and recreate the container. With the stock
Compose file, use the `environment` section of a local
`docker-compose.override.yml` to pass settings into the container. Keep the key
out of chat, logs and commits. Back it up with the encrypted database backups.

**Missing or unsafe key**. Hestia loads the file on demand, so startup can proceed. A missing, short (< 32 bytes), symlinked, group/world-readable or wrongly owned file makes counterparty-account rules unavailable. Creating or previewing one returns `400 budget_analytics_rule_key_unavailable`. The rules list marks affected rules with `inactive_reason` `rule_key_unavailable` (Rules UI: „Nieaktywna: brak klucza”). Other rule types and analytics reads such as overview, transactions, month budget, and forecast work during a key outage. Counterparty-account rules start working once the key is available.

Receipt pairing and redemption require a safe file with exactly 32 bytes and return `503 budget_unavailable` while it is unavailable. Device bearer requests fail closed with `401 device_token_invalid`. Browser owners can list and revoke devices during a key outage.

**Rotation:** keep the key stable. Stored values carry a key id (`cpacct:v2:<kid>:…`), so after a rotation old account rules stop matching (fail-closed, never mismatch) until they are recreated, and previews created under the old key are rejected. The rules list marks those rules with `inactive_reason` `rule_key_rotated` (Rules UI: „Nieaktywna: zmieniony klucz – utwórz regułę ponownie”). Procedure: (1) list the owner's counterparty-account rules in the Rules UI and note their category/priority; (2) replace the file (same steps as above) and recreate the container; (3) recreate each rule via "Utwórz regułę z konta odbiorcy" on a matching transaction; (4) disable the old (now inactive) rules. Rotate only on suspected key exposure.

Rotating the persistent key also invalidates every previously issued receipt device token and pending pairing code. Pair each device again after replacing the file.

### Mortgage match references (migration `0043`, #373)

Mortgage schedules link to bank debits through masked loan or account references. Since #373 each stored reference is an owner-keyed HMAC under the same `HESTIA_BUDGET_RULE_KEY_FILE` key, not a plain SHA-256 digest. Migration `0043` only adds the nullable `budget_mortgage_schedules.match_references_key_id` column (16 lowercase hex characters, enforced by a check constraint). The upgrade is an in-place `ALTER TABLE … ADD COLUMN` with a named column `CHECK`. The downgrade is `ALTER TABLE … DROP COLUMN`, which needs SQLite ≥ 3.35. Neither rebuilds the table or touches the referencing `budget_mortgage_payments`. The standard shadow-verify procedure above still applies, as for any migration. `NULL` marks references stored before #373.

Alembic has no key, so it rewrites no data. Conversion happens in the app:

- **Startup conversion:** with `HESTIA_BUDGET_ANALYTICS_ENABLED=1` and `HESTIA_PERSIST=sqlite`, each start runs one background pass. It stores every legacy row keyed under the current key id in one write transaction, without changing schedule versions or audits. The pass is idempotent. It skips everything when the key is missing, and it leaves rows with corrupt or empty legacy JSON untouched. A failure logs `Mortgage match reference conversion failed` and does not stop startup.
- **Reads before conversion:** reads key legacy rows in memory, so linking works before the pass finishes.
- **Missing key:** `mortgages` omits `match_references_supported` and the references, the forecast offers no reference links, and `mortgage-reference-candidates` and a `mortgage-save` with references return `400 budget_analytics_rule_key_unavailable`. Clearing references still works.
- **After a key rotation:** rows keyed under the old key id stay stored but match nothing and read as empty. The owner relinks them through the schedule editor.
- **Downgrade:** a downgrade below `0043` drops the key ids. A later re-upgrade then treats the keyed values as legacy and keys them twice, so those links also need relinking.

## Receipt device pairing behind Apache and Cloudflare

Set `HESTIA_BUDGET_TRUSTED_PROXY_CIDRS=127.0.0.1/32,::1/128` so Hestia trusts the loopback Apache proxy's forwarded client address. Pairing backoff and its per-client limit use an IPv4 address or an IPv6 /64 prefix. Only well-formed redemption attempts consume the shared limit of 300 per minute.

Enable Apache's `mod_remoteip` and configure `CF-Connecting-IP` as the client-address header. Restrict trusted senders to Cloudflare's published IPv4 and IPv6 ranges, maintained in `/etc/apache2/cloudflare-proxies.lst`, one CIDR per line. Populate and maintain that file from the official range lists. [Cloudflare instructions](https://developers.cloudflare.com/support/troubleshooting/restoring-visitor-ips/restoring-original-visitor-ips/), [Cloudflare IP ranges](https://www.cloudflare.com/ips/)

In the Hestia virtual host, use the following directives with `mod_headers` and `mod_proxy` enabled.

```apache
RemoteIPHeader CF-Connecting-IP
RemoteIPTrustedProxyList /etc/apache2/cloudflare-proxies.lst
RequestHeader unset X-Forwarded-For
ProxyAddHeaders On
```

`mod_remoteip` restores the client address before proxying. The `RequestHeader` directive strips incoming `X-Forwarded-For`, and `ProxyAddHeaders` builds the forwarded header from Apache's restored address. Use the normal request-header phase for this removal so it follows address restoration. Without the trusted loopback setting and client-address restoration, pairing traffic collapses into one per-IP bucket. [Apache remote-IP documentation](https://httpd.apache.org/docs/2.4/mod/mod_remoteip.html), [Apache proxy headers](https://httpd.apache.org/docs/2.4/mod/mod_proxy.html#proxyaddheaders)

## QR login behind Apache and Cloudflare

QR redemption requires HTTPS, a request `Host` matching the configured `HESTIA_PUBLIC_ORIGIN`, and a JSON `origin` equal to that canonical origin. The proxy must preserve the public Host.

When Apache forwards traffic over HTTP, configure it to replace the incoming `X-Forwarded-Proto` with a single `https` value for client requests whose original scheme was HTTPS. Include the proxy's immediate peer address in `HESTIA_BUDGET_TRUSTED_PROXY_CIDRS` as shown above. If requests reach Hestia directly over TLS, omit the forwarded scheme. QR issuance uses a browser session and verifies the Origin header.

## Payslips

Default off. `HESTIA_BUDGET_PAYSLIPS_ENABLED=1` needs an authoritative SQLite users backend, authentication and
`HESTIA_BUDGET_HTTP_ENABLED=1`, and `HESTIA_BUDGET_PUBLIC_ORIGIN` set to the HTTPS origin. Only the budget owner sees payslips, and only in the browser. Reading PDFs also needs
the `receipt-parser` service described below; pasted text doesn't. A payslip linked to its salary credit appears in
that transaction's details, which need `HESTIA_BUDGET_ANALYTICS_ENABLED=1`.

## Gmail receipt import

Default off. Gmail import requires an authoritative SQLite users backend,
authentication, and `HESTIA_BUDGET_HTTP_ENABLED=1`,
`HESTIA_BUDGET_RECEIPTS_ENABLED=1` and `HESTIA_BUDGET_GMAIL_IMPORT_ENABLED=1`.
The isolated `receipt-parser` service handles plain text and HTML and extracts
text from invoice PDFs. It runs under the optional Compose profile
`receipt-parser`, with no network, a read-only root filesystem and bounded
resources. If the parser is unavailable, Gmail operations that require it fail
before contacting Gmail. A crash while processing an individual PDF is
reported as `worker_crash` in Gmail status from contract 0.66.0.

The Hestia service reads the three files below. Use regular files owned by
container UID 1000 with mode `0400` or `0600`. Symlinks are rejected.

- **Dedupe key** `HESTIA_BUDGET_RECEIPTS_HMAC_SECRET_FILE`: 32 random bytes, created like the rule key above, e.g. `./data/secrets/receipts-gmail-hmac.key` → `/data/secrets/receipts-gmail-hmac.key`. Keep it stable; rotating it makes previously imported messages look new.
- **Gmail refresh token** authorized for `gmail.readonly`. Write it into a
  `0400` file under `./data/secrets/`. Set `refresh_token_env` in the config to
  the environment variable name that holds the file's container path.
- **Config** `HESTIA_BUDGET_RECEIPTS_GMAIL_CONFIG`: path to the JSON config, up to 16 KiB.

`sender_allowlist` and `spouse_forward_senders` must both appear. In the default
sender policy they can both be empty. With strict sender authentication, at
least one of `sender_allowlist`, `spouse_forward_senders`, `payment_senders`
or `document_senders` must contain an entry. Environment variable names must
match `[A-Z_][A-Z0-9_]{0,127}` and be set inside the Hestia container.

| JSON key | Type | Meaning | Default or allowed values |
| --- | --- | --- | --- |
| `owner` | String | Hestia account that owns the Gmail import, such as `example-owner`. | Required. Nonblank UTF-8, up to 128 characters. |
| `owner_mailbox` | String | Gmail mailbox the OAuth profile must match, such as `owner@example.test`. | Required. Bare ASCII mailbox address, compared case-insensitively. |
| `client_id_env` | String | Name of the environment variable holding the OAuth client ID, such as `EXAMPLE_GMAIL_CLIENT_ID`. | Required. Environment variable name. |
| `client_secret_env` | String | Name of the environment variable holding the OAuth client secret, such as `EXAMPLE_GMAIL_CLIENT_SECRET`. | Required. Environment variable name. |
| `refresh_token_env` | String | Name of the environment variable holding the absolute container path to the refresh-token file, such as `EXAMPLE_GMAIL_REFRESH_TOKEN_FILE`. | Required. Environment variable name. |
| `sender_allowlist` | Array of strings | Supplier rules for direct imports. Forwarded invoices require exact mailbox entries. | Required. Bare ASCII addresses or domain rules such as `billing@supplier.example.test` and `@supplier.example.test`. Domain rules include subdomains and exclude public webmail domains. |
| `payment_senders` | Array of objects | Authenticated direct senders of payment confirmations. Each entry supplies a `sender` rule and a display `merchant`. Set `gateway` to `true` to extract the payee from the message when available. | Defaults to `[]` with at most 200 entries. Use the same sender syntax as `sender_allowlist`, for example `@shop.example.test`. Public webmail domains, duplicate rules, and overlap with `sender_allowlist` are rejected. Each `merchant` must contain 1–64 printable characters, including at least one non-whitespace character. `gateway` is a boolean and defaults to `false`. |
| `document_senders` | Array of objects | Trusted senders of PDF invoices and receipts, for example `[{"sender": "@vendor.example.test", "merchant": "Example Vendor"}]`. | Defaults to `[]`, at most 200 entries. Uses payment sender validation for `sender` and `merchant`; duplicate document rules are rejected, but overlap with payment or issuer senders is allowed. |
| `spouse_forward_senders` | Array of strings | Mailboxes allowed to send spouse forwards. | Required. Exact bare ASCII addresses such as `forwarder@example.test`. |
| `known_merchant_domains` | Array of strings | Legacy domain setting. The original sender guides parsing for owner review. | Defaults to `[]`. ASCII domains with an optional leading `@`, such as `supplier.example.test`. Public webmail domains are excluded. |
| `require_known_forwarded_merchant` | Boolean | Legacy setting. Forwarded receipts require owner review under either value. | Defaults to `true`. |
| `require_sender_authentication` | Boolean | Select strict mode. Hestia checks the configured sender rules and Gmail authentication results. The default policy also discovers purchase documents corroborated by a bank transaction. | Defaults to `false`. |
| `label_name` | String or `null` | Exact Gmail label used to scope imports, such as `Example Invoices`. | Defaults to `null` for no label filter. A string must be nonblank UTF-8, up to 225 characters. |
| `backfill_days` | Integer | Number of days to look back during backfill. | Defaults to `365`. Range 1–365. |
| `backfill_max_messages` | Integer | Number of messages the backfill processes before pausing to resume later. | Defaults to `500`. Range 1–500. |
| `sync_interval_seconds` | Integer | Interval in seconds between scheduled syncs. | Defaults to `3600`. Range 3,600–9,007,199,254,740,992 (`2^53`). |

Enable in this order.

1. Create the files above and pass their container paths and the referenced OAuth
   variables into the `hestia` service environment. Compose reads the local
   `.env` for interpolation. Map any needed values explicitly in the service's
   `environment` section.
2. `docker compose --profile receipt-parser up -d --build receipt-parser`
3. Wait until `docker compose --profile receipt-parser ps receipt-parser`
   reports `healthy`.
4. Pass `HESTIA_BUDGET_GMAIL_IMPORT_ENABLED=1` into the `hestia` service and
   recreate its container.
5. In an owner browser session, verify that
   `GET /api/budget/receipts/gmail-status` reports `configured: true`. To grant
   access, send `POST /api/budget/receipts/gmail-grant` in that session with
   the configured Budget `Origin`, JSON `action: "enable"` and
   `expected_version` set to the status response's `version`. The background
   worker verifies the mailbox profile before importing. [OpenAPI 0.71.0](api/openapi.json)

For an existing Gmail import deployment, use steps 2 and 3 to update the parser
and verify its health. The default sender policy continues processing past
200 unconfirmed imports. Strict sender authentication pauses at that threshold.
Both modes retain resumable scan limits. [Gmail sync quotas](BUDGET_RECEIPTS.md#134-quota-resumable-sync-hmac-dedupe-and-sandboxed-worker)

To disable Gmail import, remove its flag from the `hestia` container
environment and recreate the container. The Gmail routes return 404 and polling
stops. Then run `docker compose --profile receipt-parser stop receipt-parser`.
Disabling the feature preserves the current schema. If rolling back the
application also requires a database downgrade, use the target schema revision
for that application version. For a downgrade past `0027`, apply the manual-forward
and provenance precondition in the [shadow verification procedure](#standing-shadow-verify-procedure).
