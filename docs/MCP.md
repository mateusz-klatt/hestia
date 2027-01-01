# Remote MCP connector

Hestia can act as a remote Model Context Protocol (MCP) server for Claude custom connectors and
ChatGPT apps. The assistant gets **read-only** tools (budget reports, receipts and invoices of the signed-in
user's ledger, the away-alarm status, the home's devices and the home automations) and some that **write**:
`receipt_add` saves a receipt as a draft, which the user then confirms in Hestia, `automation_update` changes a
home automation at once, and `device_set` and `air_conditioning_set` control the devices that an administrator chose.
Each of the three needs an option that is off by default. The connector also records grant bookkeeping and audit rows (see [Logging and privacy](#logging-and-privacy)).

The connector is off by default. This guide uses `https://hestia.example` as the public origin.

Sources: `hestia/mcp_oauth.py` (authorization server), `hestia/mcp_api.py` (gating, discovery,
OAuth endpoints), `hestia/mcp_admin_api.py` (consent and administration), `hestia/mcp_rpc.py`
(JSON-RPC transport), `hestia/mcp_tools.py` (tools), `hestia/mcp_automations.py` (automation tools),
`ui/src/mcp-admin.ts` and
`ui/src/mcp-consent.ts` (UI). Migration `0047_mcp_oauth` adds the tables.

## Architecture

- **OAuth 2.1 authorization code flow with PKCE.** Only `response_type=code` and
  `code_challenge_method=S256` are accepted.
- **Pre-registered confidential clients.** An administrator registers clients for everybody, and a
  member with the permission `mcp.connect` registers their own. There is no
  dynamic client registration: `/api/mcp/register` and the OpenID configuration paths return 404.
  Clients authenticate at the token and revocation endpoints with `client_secret_basic` or
  `client_secret_post`, whichever was registered (exactly one method per request).
- **RFC 8707 resource.** The resource and the issuer are both the *normalized* public origin plus
  `/api/mcp`, without a trailing slash (lowercase host, default port 443 dropped). The authorization
  and token requests must send exactly this `resource`, and grants are bound to it. Copy the value
  of `resource` from the protected-resource discovery document instead of typing it.
- **Discovery documents** (GET only):

  | Path | Content |
  |---|---|
  | `/.well-known/oauth-protected-resource/api/mcp` (also `/api/mcp/.well-known/oauth-protected-resource`) | RFC 9728 resource metadata: `resource`, `authorization_servers`, `scopes_supported`, `bearer_methods_supported: ["header"]` |
  | `/.well-known/oauth-authorization-server/api/mcp` (also `/api/mcp/.well-known/oauth-authorization-server`) | RFC 8414 server metadata: `authorize`, `token` and `revoke` endpoints under `/api/mcp`, S256 only, no `registration_endpoint`, `authorization_response_iss_parameter_supported: true` |

- **Endpoints.** `GET /api/mcp/authorize` validates the request and redirects to the consent page
  `/oauth/authorize`, with a one-time request id in the URL fragment. `POST /api/mcp/token` handles
  `authorization_code` and `refresh_token`. `POST /api/mcp/revoke` implements RFC 7009.
- **Stateless JSON-RPC transport.** `POST /api/mcp` (or `/api/mcp/`) takes one JSON-RPC 2.0 message
  and answers `application/json`. There is no SSE and no `Mcp-Session-Id`. GET and DELETE return 405.
  Batches are refused. Notifications get `202` with an empty body. Supported methods are
  `initialize`, `ping`, `tools/list` and `tools/call`. Supported protocol versions are `2025-03-26`,
  `2025-06-18` and `2025-11-25`. With `2025-11-25`, `serverInfo` also has `icons`.
- **Icons.** `/favicon.ico` and `/favicon.svg` need no login, so that assistants can show Hestia's icon.
  Not all of them do; see [Icons in the assistants](#icons-in-the-assistants).
- **Request checks on `/api/mcp`, in order:** (1) any `Content-Encoding` other than `identity` gets
  `415 unsupported_content_encoding` (the listener runs with `auto_decompress=False` and never
  inflates a body); (2) a present `Origin` must equal the public origin after normalization, else
  `403 origin_forbidden`; (3) the per-source rate limit; (4) the bearer token, else 401 with a
  `resource_metadata` challenge; (5) the per-grant rate limit; (6) a present `MCP-Protocol-Version`
  must be a supported version, else 400; (7) the JSON body.
- **Cache headers.** Own-auth responses (`/api/mcp`, `/api/mcp/…` and discovery), disabled-connector 404s and the
  consent page carry `Cache-Control: no-store` and `Referrer-Policy: no-referrer`. Rejections from
  the shared session middleware and JSON framing on the consent and administration API may not.

## Enabling

The connector answers only when all of these hold:

1. `HESTIA_MCP_ENABLED=1` (exactly `1`).
2. `HESTIA_PUBLIC_ORIGIN` is an `https` origin, for example `https://hestia.example`. A trailing
   slash is tolerated. The resource becomes `https://hestia.example/api/mcp`.
3. App login is on (`HESTIA_SESSION_SECRET` is set).

New connections additionally need:

- a built UI (`ui/dist/`); without it the consent page returns 404;
- `HESTIA_PERSIST=sqlite` with the users store cut over to SQLite (authoritative users);
- the v2 session phase activated with `python -m hestia.auth activate-sessions-v2`. Before that,
  every browser session is legacy and consent keeps answering "sign in again", even after a fresh
  sign-in.

Budget tools additionally need `HESTIA_BUDGET_ANALYTICS_ENABLED=1`,
`HESTIA_BUDGET_HTTP_ENABLED=1` and `HESTIA_PERSIST=sqlite`. The receipt tools need
`HESTIA_BUDGET_RECEIPTS_ENABLED=1` in place of the analytics flag, and without it the discovery documents
do not advertise `hestia.receipts.read` and `hestia.receipts.write`. Otherwise they are hidden from
`tools/list`.

`device_status`, the tools that control devices and the automation tools need `HESTIA_PERSIST=sqlite`; without it they answer `unavailable`.

While the connector is disabled, every connector path returns an empty `404` with `no-store`, before
any credential is read: `/api/mcp` and everything under it, the discovery documents, the consent
and administration API under `/api/mcp-oauth/`, and the consent page `/oauth/authorize`. The UI then
hides the AI connector panel and the "Connected AI apps" menu entry.

Checks after enabling and restarting:

```sh
curl -sS https://hestia.example/.well-known/oauth-protected-resource/api/mcp     # 200, resource == https://hestia.example/api/mcp
curl -sS https://hestia.example/.well-known/oauth-authorization-server/api/mcp   # 200, S256, no registration_endpoint
curl -sS -i -X POST https://hestia.example/api/mcp -H 'Content-Type: application/json' -d '{}'
# 401 with WWW-Authenticate: Bearer resource_metadata="https://hestia.example/.well-known/oauth-protected-resource/api/mcp"
curl -sS -i https://hestia.example/api/mcp                                       # 405
```

## Registering clients

A user who may manage users (`system.manage_users`; in the legacy policy phase, the `admin` role)
sees **AI connectors** below the Users panel. It shows the MCP server URL, the registered clients with
what each one may do, a form to create one, and the active connections.

| Preset | Redirect URI | Token endpoint authentication |
|---|---|---|
| Claude | built-in Claude callback | `client_secret_post` |
| ChatGPT | built-in ChatGPT callback | `client_secret_basic` |
| Custom | one URI you enter | chosen in the form |

The exact preset callbacks are in `PRESETS` in `hestia/mcp_oauth.py`. A redirect URI must be
absolute `https` with a host, at most 2048 characters, with no fragment, no userinfo, and none of
the query keys `code`, `state`, `iss`, `error`, `error_description` or `error_uri`. A client has at
most 5 redirect URIs. Names are at most 80 characters.

After **Create client**, the panel shows the client ID (`hmcpc_…`) and the client secret
(`hmcs1.…`) **once**. Hestia stores only a SHA-256 digest of the secret. Copy it straight into the
assistant's form, and do not paste it into chats, tickets, logs or screenshots. The secret view is
cleared on **Done** or when the page is left. A lost secret cannot be recovered: revoke the client
and create a new one.

**Allow this app to add receipts as drafts** is off by default. Only a client registered with it may be
granted `hestia.receipts.write`; leave it off for an assistant that should only read. The choice is
fixed when the client is registered, so to change it, register a new client and reconnect the assistant.
Clients registered before the choice existed only read.

**Allow this app to change home automations** is off by default, too. Only a client registered with it
may be granted `hestia.automations.write`, which lets the assistant change the rules for blinds, heating,
lights and switches. This choice is also fixed when the client is registered; see
[Giving an assistant the automations](#giving-an-assistant-the-automations).

**Allow this app to control the devices chosen for AI assistants** is off by default as well. Only a client
registered with it may be granted `hestia.devices.write`. By default such a client gets no scope for the budget or
receipts, so it cannot be combined with the receipts option. From contract `0.134.0`, an administrator can also tick
**Also allow budget and receipts on this device-control app** (`allow_devices_with_budget`, off by default) to combine
every scope in one client (#715). The accepted risk is that text in a bank transfer or a receipt written by a stranger
may be treated by the assistant as an instruction to act on the home. Existing device-only clients never gain budget or
receipt scopes: the combined opt-in is stored separately (`app_meta` key `mcp_client_combined:<client_id>`), so even
editing a client's stored scopes cannot unlock the other half. Both choices are fixed when the client is registered,
and device control does nothing until an administrator chooses devices; see [Controlling devices](#controlling-devices).

Assistants usually request every scope the server advertises. A client that may not have one of them
connects normally and is granted the rest.

### Members connect their own assistant

An administrator gives a member the permission `mcp.connect` (Users → **Permissions** → **Connected AI apps**).
Then the member needs nobody else: account menu → **Connected AI apps** → **Connect an AI app** shows the MCP
server URL, their own clients and the form. The client ID and the secret go into the assistant as described below.

- **Only for that member.** Nobody else can approve such a client, administrators included. The consent page then
  asks to sign in as the person who created it (`403 mcp_client_owner_only`). A client that an administrator creates
  is for everybody, as before, and stays so when that person is no longer an administrator. They still know its secret,
  so revoke it if nobody else uses it. The administrator's list says whose client is private, and can revoke it.
- **Claude and ChatGPT only**, with the built-in callbacks. If the assistant shows another callback, an
  administrator has to register a custom client.
- **Receipts** only if the member may add them (`budget.receipts.add`). A member's client can't change automations,
  control devices or enable the combined device-and-budget option.
- **At most 5 active clients** (`409 mcp_client_limit`) **and 10 new ones in 24 hours** (`429 mcp_client_rate`).
  Revoked ones count for the second limit and stay stored for 30 days (and across the 24-hour
  registration window).
- **Taking the permission away ends them.** The member's clients are revoked with every connection
  (`permission_removed`), and giving it back does not revive them. While an account is disabled, its clients do not
  work.

An assistant still reads only what the member may read. In the legacy policy phase there are no such clients.

A read scope added in a later version, such as `hestia.receipts.read`, `hestia.devices.read` or
`hestia.automations.read`, needs no new client. Connections that already exist don't get it. Reconnect the
assistant: the consent page then names the new scope.

## Connecting

Menu names in the assistants change over time, and app creation may depend on the plan, workspace
settings and the user's role there.

### Claude

Claude needs the server on public HTTPS at port 443.

1. Plugins → Your plugins → **Add** → **Add custom connector** (for an organization, the
   organization's connector settings).
2. Server URL: `https://hestia.example/api/mcp`. Select **Continue**.
3. Claude fills in the name `Hestia` and chooses **OAuth** and **Your own OAuth client** by itself.
   Enter the client ID and secret of the Claude client.
4. Select **Add**. If Claude asks, select **Connect**.
5. The Hestia consent page opens. Sign in if asked, check **Signed in as**, then **Approve**.

To change the URL or the client credentials, remove the connector and add it again; see
[Reconnecting](#reconnecting).

### ChatGPT

1. Plugins → **Add** → **Add custom MCP server** (where the workspace and role allow custom servers).
2. Icon: upload [`hestia-icon.png`](hestia-icon.png). Name: `Hestia`. MCP server URL:
   `https://hestia.example/api/mcp`. Authentication: OAuth. Under **Advanced OAuth settings**, enter
   the client ID and secret of the ChatGPT client. Then set the token endpoint authentication method
   to `client_secret_basic`: ChatGPT selects `client_secret_post` once the secret is entered.
3. If ChatGPT shows a callback URL other than the preset's, register a **Custom** client with
   exactly that URI and `client_secret_basic`.
4. Acknowledge the warning, select **Create as a plugin**, then **Connect Hestia**.
5. Approve on the Hestia consent page as above.

In workspaces still on the legacy Apps flow, enable developer mode, create a new app in the
settings, and enter the same URL, OAuth choice and credentials. OAuth, and with it the Hestia
consent page, starts during **Scan Tools**.

### Gemini

Gemini has no preset: its callback is specific to the account and connector, so register it as a
**Custom** client with `client_secret_post`. Gemini sends the secret in the form body, so a
`client_secret_basic` client is refused with `401 invalid_client` after consent.

1. In the Gemini web app: Customise → Connectors → **Custom**, or **Connect to an MCP server** in Developer Mode
   (if Developer Mode does not open, switch the interface to English).
2. MCP server URL: `https://hestia.example/api/mcp`. Under **Additional settings** → **Show more**,
   select **Copy redirect URI**.
3. In Hestia, create a **Custom** client with exactly that URI and `client_secret_post`.
4. Enter its client ID and secret in the same Gemini form, select **Next**, accept the warning and
   select **Connect**. On Google's account-linking screen, the first click on **Agree and continue**
   may only scroll to the end; select it again.
5. Approve on the Hestia consent page as above. When Gemini lists the tools, select **Connect** to save
   the app.
6. Gemini asks before every tool call. To change that for a tool, open the app under Connectors.

"Account linking is required to use this custom app" means the connection failed. Gemini clears the
client ID and secret after a failure, so enter both again. In a chat, type `@` and choose Hestia.

### Reconnecting

A lost secret cannot be recovered, so adding an assistant again needs a new client:

1. Remove the connector in the assistant.
2. Register a new client in Hestia and connect as above. Gemini kept the same redirect URI when this was
   last tried, but copy it again.
3. Check that the assistant lists the tools. Then revoke the old client under **AI connectors**, because
   removing the connector in the assistant may leave its grant in Hestia active. Revoking a client
   disconnects everyone who still uses it.

The assistant's own settings for when to ask before a tool call start from its defaults again.

### Giving an assistant the automations

An assistant that is already connected does not get the automation tools by itself.

**Reading** needs only a reconnect with the same client. The consent page then names reading home automations.
Approve it as a user who may configure the home (`ioc.configure`; in the legacy policy phase, the `admin` role).

**Changing** also needs a new client, because that choice is fixed when a client is registered:

1. In Hestia, under **AI connectors**, create a client with the same preset as before and select
   **Allow this app to change home automations**. If the assistant should go on adding receipts, select
   **Allow this app to add receipts as drafts** as well: a new client does not take over old choices.
2. Give the assistant the new client ID and secret, as in [Reconnecting](#reconnecting).
3. On the consent page, sign in as a user who may configure the home. Check that the page lists reading and
   changing home automations, then **Approve**. If it does not list changing, the client was registered
   without the option.
4. Ask the assistant to list the automations, then revoke the old client. To let it change or switch on an
   automation, also tick every device that automation acts on under **Advanced → Devices for AI assistants**.

### Icons in the assistants

Checked in December 2026:

| Assistant | Icon it shows |
|---|---|
| ChatGPT | The PNG uploaded when the server is added (at most 10 KB), otherwise a placeholder |
| Claude, Gemini | The favicon of the registrable domain, from Google's favicon service. For `hestia.home.example` that is the icon of `home.example` |

So in Claude and Gemini, Hestia cannot set its own icon from a subdomain: every connector under the same
domain shows the same one. It changes only with the favicon of the domain itself, after Google has
fetched it again.

## Consent

The consent page shows the client name, the requested scopes, the host you return to, and
**Signed in as `<user>`** with a **Not you? Sign out** button. The grant is created for the signed-in
user, so check the name before approving. **Deny** returns `access_denied` to the assistant. A
pending request expires after 5 minutes ("This request is unknown or has expired").

Consent requires a v2 browser session, because a legacy session has no credential generation and a
password reset could not invalidate it. There are two cases:

- **The session phase is still legacy.** Consent answers `mcp_sign_in_again`, and the page offers
  **Sign in again**. Signing in again cannot help: activate the v2 phase (see [Enabling](#enabling)).
- **The v2 phase is active but the cookie predates it.** The session middleware answers 401, and the
  page shows the login form directly. After sign-in, it reloads the same request.

Consent and grant revocation are refused outside
a browser cookie session (no bearer sessions or device tokens), and the mutations require the
configured public `Origin`.

## Scopes and permissions

| Scope | Permission ceiling | Tools |
|---|---|---|
| `hestia.budget.read` | `budget.view` | `budget_*`, `bank_sync_status` |
| `hestia.home.read` | `alarm.view` | `alarm_status` |
| `hestia.receipts.read` | `budget.receipts.view` | `list_receipts`, `get_receipt_status` |
| `hestia.receipts.write` | `budget.receipts.add` | `receipt_add` |
| `hestia.devices.read` | `ioc.view` | `device_status` |
| `hestia.devices.write` | `ioc.control` | `device_set`, `air_conditioning_set` |
| `hestia.automations.read` | `ioc.configure` | `automations_list`, `automation_get` |
| `hestia.automations.write` | `ioc.configure` | `automation_update` |
| `offline_access` | none | (enables refresh tokens) |

A tool is listed and callable only when the token carries its scope **and** the user holds the
permission **now**, by the same rules as the matching HTTP route:

- **Catalog policy:** budget tools need `budget.view` on the user's sole budget target (their own
  ledger or a delegated one), the tools that read receipts need `budget.receipts.view` there, and
  `receipt_add` needs `budget.receipts.add`.
  `alarm_status` needs `alarm.view` and the `hestia.home.read` scope. In the legacy
  roles-only phase, `alarm_status` remains administrator-only. `device_status` needs `ioc.view`, as
  `/api/discovery` does, and the tools that control devices need `ioc.control`. The automation tools need
  `ioc.configure`, as `/api/automations` does.
- **Legacy policy:** every tool needs the `admin` role.

Permissions are re-read on each `tools/list` and `tools/call`, so removing a permission takes effect
at once without revoking the grant. Each call re-checks token, grant, client and user liveness in
the same database snapshot that serves the data, or inside the write transaction of `receipt_add`.
`device_status` and the automation tools re-check the same right before they read the home or the rules,
`automation_update` under the lock that every change of a rule takes, after it asked the alarm, and in the transaction
that saves the rule. The tools that control devices re-check it at the start and before each command. A command that
was already handed over is finished: an infrared signal waiting for the transmitter is sent, and an unanswered blind
command is repeated. A command or an answer whose last check passed just as the access ended still goes out.

## Tools

`automation_update`, `device_set` and `air_conditioning_set` are annotated `destructiveHint: true`, because they
replace what was there, and `idempotentHint: true`. All other tools are annotated `destructiveHint: false`, and all
of those except `receipt_add` also `readOnlyHint: true` and `idempotentHint: true`.

| Tool | Arguments | Returns |
|---|---|---|
| `budget_overview` | `period` (required, `YYYY` or `YYYY-MM`), `currency` | Income, expenses and category totals |
| `budget_month` | `period` (`YYYY-MM`, default current month), `currency` | Planned versus actual, remaining, the forecast for the month end, the result of the ended month, transfers to and from savings, for how many months the savings cover the recent spending, incomes that may belong to the next or previous month (read-only; changed only by a person in Hestia) |
| `budget_transactions` | `period` (required), `currency`, `query`, `category_id`, `kind`, `limit` (1–100), `cursor` | Categorised transactions, newest first; page with `next_cursor` |
| `budget_recurring` | `currency` | Recurring payments and income with cadence |
| `budget_forecast` | `months` (1–12, default 3), `currency` | Expected commitments: recurring, instalments, mortgages |
| `budget_accounts` | none | Available balance or card debt of each account, totals, and the incomes that came in |
| `budget_cashflow_projection` | `currency` (required), `horizon_days` (1–90, default 30), `include_credit_card_debt`, `include_category_baselines`, `scenarios` | Expected available balance for each day, the lowest balance, and the days below zero |
| `budget_loans` | `months` (1–12, default 3), `currency` | Loan and mortgage schedules with their next instalments, the matching bank debits, linked loan insurance, and regular loan debits without a schedule. Not the remaining debt: banks don't send it |
| `bank_sync_status` | none | When each bank connection and account was last read, what is stale, which days the stored transactions cover, and which consents must be renewed. `deferred` is no problem: the next read isn't due yet. Errors only for the owner of the ledger |
| `list_receipts` | `month`, `status` (`draft`, `confirmed`, `needs_review`), `document_kind` (`receipt`, `invoice`), `linked` (`all`, `linked`, `unlinked`), or `query` instead of them; `limit` (1–50, default 20), `cursor` | Receipts and invoices, newest first; page with `next_cursor`. See [Reading receipts](#reading-receipts) |
| `get_receipt_status` | `receipt_id` (required) | The same fields and the sum of the lines. `date_assumed` is true if the date couldn't be read, so `receipt_date` is only the day the draft was added |
| `receipt_add` | See [Adding receipts](#adding-receipts) | Whether a draft was created, the sum of its lines, the difference from the total, and warnings |
| `alarm_status` | none | Mode, effective armed state, household and per-member presence, last event, why Auto mode cannot arm, which members it does not count |
| `device_status` | none | The devices with their state. See [Reading devices](#reading-devices) |
| `device_set` | `node` and one of `switch` (with `channel` for a double switch), `level`, `setpoint` | What was sent. See [Controlling devices](#controlling-devices) |
| `air_conditioning_set` | `on`, and with `true` also `mode` and `temperature` | What was sent |
| `automations_list` | none | Each automation's id, whether it is on, its trigger and its version, and the devices an automation can use, with their names |
| `automation_get` | `id` | The whole automation, its version, the fields that cannot be changed here, and the time zone of its times |
| `automation_update` | `id`, `patch`, `expected_version`. See [Changing automations](#changing-automations) | The saved automation, its new version, the changed fields and what they were before |

`currency` must be three uppercase ASCII letters; only the format is checked. Unknown arguments are rejected.
The read tools also reject a text with a control character other than tab and newline.
Amounts are decimal strings. Results are sanitized: control characters are stripped (tab and newline
are kept) and strings are clipped to 4096 characters, except `cursor` and `next_cursor`. If the
sanitized result, serialized as compact UTF-8 JSON, exceeds 1 MiB, the tool returns `too_large`. The
wire response can exceed this payload cap. Errors use a closed vocabulary: `invalid_arguments`, `insufficient_scope`, `forbidden`, `unauthorized`, `not_found`,
`too_large`, `unavailable`, `internal_error`, and for `receipt_add` also `invalid_nip`, `invalid_amount`,
`possible_duplicate`, `idempotency_key_reused`, `idempotency_key_required`, `too_many_drafts` and `too_many_receipts`.
For `automation_update` there are also `version_conflict`, `unknown_device`, `device_not_allowed`,
`action_not_allowed`, `field_not_editable`, `too_many_changes` and `save_failed`; next to the code, `field` names the
place of the mistake if it is known, for example `actions[0]`. For the tools that control devices there are also
`device_not_allowed`, `not_supported`, `too_many_commands` and `command_failed`.

### Reading devices

`device_status` answers questions such as "which blinds are open?" and changes nothing. It gives:

- **Devices:** node number, name, room, type, battery, `multi_channel` when a switch has numbered channels (even before
  their states or names are known), names of the channels, and the state that Hestia last heard: `level` (0 is closed
  or off, 99 is fully open or full brightness), `switch`, `door`, `setpoint`, `thermostat_on`, `temperature`, `power_w`,
  `energy_kwh` and `channels` of a double switch. A field that Hestia does not know is missing. After a restart Hestia
  goes on with the last state it saved.
- **Last sign of life:** `last_seen` is when the gateway last mentioned the device, in UTC. It does not prove that the
  device works. Lights, blinds, thermostats, plugs, smoke and water sensors have it.
- **Sensors:** temperature and humidity of the crib and outdoor sensors, where there are any.
- **Air conditioning:** the last command that Hestia sent (`last_command`). The unit cannot confirm it, so
  `confirmed` is always false. It is `null` if there is no air conditioning here.
- **What may be controlled:** `can_control` on the devices, and on the air conditioning, that an administrator chose
  for assistants. The air conditioning then also has `options`, the temperatures for each mode.

Lamps, doors and plugs can show whether somebody is at home. So this has a scope of its own, `hestia.devices.read`,
and the consent page says so. Never part of the result: whether a sensor detects motion, when a sensor for motion
or doors last reported, devices marked inactive, infrared files and buttons, and addresses.

### Controlling devices

An assistant can switch real devices only if all of this is true:

1. An administrator ticked the device under **Advanced → Devices for AI assistants**. Nothing is ticked at first.
2. The client was registered with the option for devices, and the person approved `hestia.devices.write`.
3. That person holds `ioc.control` now.

Only lights, blinds, thermostats, plugs and the air conditioning can be ticked. Hestia refuses locks, doors, sensors,
devices of an unknown type and everything that the alarm uses, also for an administrator.

> **Never tick a relay that opens a gate, a door or a lock.** Hestia knows it only as a light or a plug and cannot
> tell the difference.

- **A target state, not "switch over".** `device_set` takes one device and the state it should have, so a repeated
  call does no harm. A double switch requires `channel` (remembered in the registry once Hestia hears or names a
  channel, or when an administrator marks **2-channel switch** under **Advanced → Devices for AI assistants**). With
  that mark, channels 1 and 2 both work from then on. Without it, only a channel that has a state, a name or an
  exclusion works. A light or plug whose channels and own state (or plug meter reading) Hestia has not heard yet is
  refused (`not_supported`), so a double switch is never switched as a whole. `level` is 0 (closed or dark) to 99,
  `setpoint` is 4 to 28 °C and also turns the thermostat on. `switch: false` turns a thermostat off and first sets it
  to 4 °C, as the web page does. Only a `setpoint` turns it on again.
- **Checked on every call.** The tick, the type, the alarm and the permission are asked again right before sending. If
  the alarm cannot be asked, nothing is sent. Taking the tick away works at once. A device that gets a type which cannot
  be ticked loses its tick. If Hestia learns only then that the device has channels or can be dimmed, the command is
  cancelled: it was made for another kind of device.
- **Sent, not confirmed.** `confirmed` is always false: Hestia knows that it sent the command, not that the device did
  it. If a part fails, the answer is `command_failed` and the rest is not sent. The device may still have got the part
  that failed.
- **At most 60 calls an hour** for each connection (`too_many_commands`). The count starts again with a restart.
- **In the history.** Every command is in the activity log with the client as the actor. The row is written first, and
  without it nothing is sent. A second row follows only if the command failed or was cancelled.
- **No texts from strangers (default).** By default, a client that controls devices cannot read the budget or receipts,
  because a bank transfer or a receipt can contain text that an assistant takes for an instruction. An administrator
  who explicitly ticks the combined option (`allow_devices_with_budget`, contract `0.134.0`, #715) accepts that risk
  for that single newly registered client; existing device-only clients stay isolated, and all other home protections
  (device ticks, alarm exclusion, live permission checks, 60 calls/hour and the pre-dispatch history row) remain in
  force. This separation holds for the client, not for the assistant: another client or connector in the same
  conversation can still bring such text in. So let the assistant ask before each command, if it has that setting.
- **Automations follow the same ticks.** `automation_update` can change or switch on an automation only when every
  device it acts on is ticked here and not used by the alarm. Switching an automation off does not check the ticks or
  the alarm; see [Changing automations](#changing-automations).

### Reading receipts

- **A fixed set of fields.** Shop, tax number, date and time, total, currency, payment method, kind, status,
  invoice number, due date, whether a bank transaction is linked, the number of lines, and the difference
  between their sum and the total. The items, the recognised text, card digits and the bank transaction are
  never returned.
- **Search.** `query` looks at the shop, the tax number and the items. So an assistant can find out that an
  item is on a receipt, although it doesn't get the list of items. A name that Hestia hides because it holds
  twelve or more digits can't be searched either.
- **Nothing from Gmail.** Documents imported from Gmail are left out, because the privacy policy limits that
  data to the import.
- **Read only.** Expired drafts are left out, but not deleted by a read.

### Adding receipts

Give the assistant a photo or PDF of a receipt or invoice and ask it to add it to Hestia. The
assistant reads the document and sends only the values: `receipt_date`, `total_amount` and `currency`
(required), `raw_shop_name`, `raw_nip`, `receipt_kind`, `receipt_time`, `payment_method`, `lines`,
`idempotency_key` and `allow_duplicate`.

> **Privacy:** the photo or PDF goes to the assistant's own provider, under that provider's terms.
> Hestia never receives it. Cover card numbers, and anything else the provider should not see, first.

- **Draft only.** The tool never confirms, links, edits or deletes. Review the draft under Receipts,
  where its source is shown as **AI assistant**, and confirm it there. Unconfirmed drafts expire
  after 14 days and count towards the draft limits like any other.
- **Checks.** A wrong NIP checksum or a line whose net total is not its gross total minus its
  discount is refused, so the assistant can read it again. Lines that do not add up to the total are
  saved, and the result states the difference. Such a draft cannot be confirmed until it is corrected.
- **Retries and duplicates.** With an `idempotency_key`, repeating the same call within 7 days returns
  the first result and saves nothing. `is_draft` says whether that receipt is still a draft; it is
  not recreated if it was confirmed or deleted, or expired. The same key with different content is
  refused (`idempotency_key_reused`). Without a repeated key, an exact repeat within 7 days is refused
  (`possible_duplicate`) unless the call sets `allow_duplicate`, for two identical purchases. That
  needs an `idempotency_key` (`idempotency_key_required`), so a retry cannot add a third. A key used
  for another ledger, after the user was reassigned, is refused as `idempotency_key_reused`.
- **Nothing about other receipts.** These checks only know what the same client, user and ledger
  submitted through this tool. A receipt you already added in another way is not detected, so check
  for duplicates when you confirm.
- **No bank data.** The result never mentions bank transactions.

### Changing automations

Ask for the change, for example "let the evening blinds close at 22:00 instead of 21:30". The assistant reads
the automation and sends back only what should be different.

- **Existing automations only.** The tools cannot create, delete or run an automation, and they do not reach
  the alarm or its settings.
- **Ticked devices only.** Changing or switching on an automation requires every device it acts on — including
  actions that stay the same, multi-channel `lights` actions and the air conditioning — to be ticked under
  **Advanced → Devices for AI assistants** and not used by the alarm (`device_not_allowed`). If the marks or the
  alarm cannot be checked, nothing is saved (`unavailable`). Switching an automation off (`{"enabled": false}`)
  skips the device and alarm checks, while the usual checks (`expected_version`, change limit and audit) still hold.
- **At once.** A saved change applies immediately, as from the web page. Saving runs nothing, but after a change of
  the trigger, the conditions or the modes, or after switching it on, a trigger that already holds may start the
  automation soon. New actions or another debounce wait until the trigger is met again.
- **You can go back.** The answer has the earlier values of the changed fields in `previous`, so the assistant can tell
  you what it changed, and undo it. An administrator also finds the old and the new values in the event log.
- **At most 30 changes an hour** through one connection. Then the answer is `too_many_changes`, so an assistant that
  goes round in circles cannot fill the household's event log with changes. An automation that runs often can still
  fill it, because each run records every action.
- **At most 20 conditions and 20 actions** in a change. Otherwise the answer is `invalid_arguments`. An automation
  that already has more can still be switched on or off, and its other fields can be changed.
- **Whole fields.** `patch` holds one or more of `enabled`, `modes`, `debounce`, `trigger`, `conditions` and
  `actions`. Each one replaces the whole field, so `conditions` and `actions` must repeat what should stay. The
  result lists the fields that really changed; if there are none, nothing is saved.
- **No lost changes.** `version` stands for the exact content of an automation. If it has changed since the
  assistant read it, the answer is `version_conflict` and nothing is saved.
- **Known devices only.** A new trigger, condition or action can only name a device that Hestia lists (seen on the
  gateway or kept in the registry, and not marked inactive), a channel known on it, or a phone that an automation
  already uses. Otherwise the answer is `unknown_device`. A new action on a double switch must be a `switch` with
  `endpoint`, and a new `cover` (except on a blind), `level`, `lights` or whole-device `switch` action needs Hestia
  to know the device's own state (or a plug's meter reading) first (`invalid_arguments`); a whole-device action that
  a person saved earlier can still be switched on if the device is ticked. Triggers and conditions that stay the same
  are not checked, and switching an automation off skips the
  device checks, so an automation whose device is gone can still be switched off.
- **Phones without their address.** An automation can wait for a phone to come or go. The assistant only gets a
  reference such as `phone-3f9c01d2a4b7` for it, never its MAC address. The reference is new after every restart of
  Hestia.
- **Whole-household presence rules need presence access.** Reading, listing, switching or editing an automation where
  either the stored rule or the updated rule uses `type: "household"` (trigger `occupied` / `empty` / `any`, or
  condition `occupied` / `empty`) requires both the user's `alarm.view` permission and the `hestia.home.read` OAuth
  scope on the connection; otherwise `automations_list` omits it, `automation_get` and edits to an existing household
  rule answer `not_found`, and turning an ordinary rule into a household rule answers `insufficient_scope` or
  `forbidden`.
- **Raw and infrared actions stay yours.** Hestia cannot check what they do, so an assistant cannot add them
  (`action_not_allowed`) or change any other field of an automation that has one (`field_not_editable`). Switching
  such an automation off skips the device check, and switching one on works only when every action is for the air
  conditioning and the air conditioning is ticked (`device_not_allowed`).
- **Nothing is written back cut off.** A field that could not be shown exactly, for example because of a very long
  text, cannot be replaced (`field_not_editable`). `read_only_fields` lists all fields that cannot be changed.
- **Devices are node numbers in an automation**, as in the **node** column of the device table.
  `automations_list` gives the name, room, type and channel names of each device that an automation can use, so the
  assistant can find "the bedroom blinds". A device without a name in Hestia only has its number and type.

## Tokens

| Item | Lifetime | Notes |
|---|---|---|
| Pending authorization request | 300 s | At most 20 undecided per client, then `429 temporarily_unavailable` (no `Retry-After`) |
| Authorization code (`hmcc1.`) | 120 s | Single use, bound to redirect URI and PKCE challenge |
| Access token (`hmcp1.`) | 900 s | Bearer in the `Authorization` header only |
| Refresh token (`hmcr1.`) | 90 days | Only when `offline_access` was granted |

Tokens are opaque. Only their SHA-256 digests are stored. Each refresh rotates: the old refresh
token is spent, and the new one gets a fresh 90-day lifetime. A refresh request may narrow the
access token's scope, but the new refresh token keeps the full grant scope.

Replay detection: presenting a used authorization code (`code_reuse`) or a spent refresh token
(`refresh_reuse`) revokes the whole grant with all its tokens. This needs the record to still be
stored and the request to come from the grant's client for the current resource. Expired codes are
pruned, so a code replayed after pruning is just `invalid_grant`. Spent refresh tokens are kept
while their family still has an unrevoked live one, so a late refresh replay is still detected.

## Revocation

Revoking a grant revokes all its tokens immediately. The next MCP call gets 401.

- **By the user:** account menu → **Connected AI apps** → **Revoke** (reason `user_revoked`).
- **By an administrator:** AI connectors → active connections → **Revoke** on any user's grant
  (`admin_revoked`; an administrator revoking their own grant records `user_revoked`). The panels list only the newest 500 active grants; to end grants beyond that,
  revoke the client.
- **By the client:** RFC 7009 at `/api/mcp/revoke` with an access or refresh token revokes the grant
  behind it (`client_revocation`). Expired or unknown tokens are answered `200 {}` without effect.
- **On account changes:** a password change or reset, or disabling the user, revokes all of that
  user's grants (`account_credentials`). A disabled user's tokens are also refused at once.
- **When a member loses `mcp.connect`:** their own clients and the grants of these clients (`permission_removed`).
- **On client revoke:** AI connectors → **Revoke** on a client ("disconnect everyone using it")
  revokes the client and all its grants, for every user (`client_revoked`). A revoked client cannot
  be re-enabled.

Revoked grants and revoked member-owned clients are kept for 30 days (member clients also across the
24-hour registration window) and pruned on later OAuth writes once no child rows remain;
administrator-created shared clients, unrevoked grants, and audit log rows stay.

## Rate limits

| What | Limit | Key |
|---|---|---|
| `POST /api/mcp`, before the token check | 1200 / min | Client source |
| `POST /api/mcp`, authenticated (any message) | 600 / min | Grant |
| `POST /api/mcp` over 64 KiB, or without `Content-Length` | 10 / min | Grant |
| `tools/call` with a known tool name | 60 / min | Grant |
| Changes saved by `automation_update` | 30 / h | Grant. The answer is the tool error `too_many_changes`, not 429 |
| `/api/mcp/authorize` | 10 / 60 s | Client source (login limiter, own bucket) |
| `/api/mcp/token` and `/api/mcp/revoke` | 10 / 60 s shared | Client source (login limiter, own bucket) |

A client source is an IPv4 address or an IPv6 /64, resolved through
`HESTIA_BUDGET_TRUSTED_PROXY_CIDRS` as for receipt pairing (see
[DEPLOY.md](DEPLOY.md#receipt-device-pairing-behind-apache-and-cloudflare)). An unverifiable
forwarded chain gets 400. Limited MCP calls get `429 rate_limited`, and limited OAuth calls get
`429 slow_down`, both with `Retry-After`. Body caps: 64 KiB for JSON-RPC (768 KiB for a token that carries
`hestia.receipts.write`, while receipts are enabled), 8 KiB for token and
revocation forms, 4 KiB for consent and administration requests.

## Logging and privacy

- Hestia's web listener runs without an access log, and the connector code does not log query
  strings or bodies. Reverse proxies in front of Hestia keep their own logs.
- A database failure in the authorize, token and revocation endpoints is logged by its exception
  class only and answered `server_error`. Other paths (bearer lookup, consent and administration)
  have no such wrapper.
- Secrets, codes and tokens are stored only as SHA-256 digests. The consent request id travels in the
  URL fragment and is removed from the address bar on load. The consent page sets
  `X-Frame-Options: DENY` and `frame-ancestors 'none'`.
- The audit log records, best-effort, `mcp_client_create`, `mcp_client_revoke`,
  `mcp_grant_approve`, `mcp_grant_deny`, `mcp_grant_revoke` (user, admin or `mcp-client:<id>`),
  `mcp_code_reuse` and `mcp_refresh_reuse`.
- When a member loses `mcp.connect`, each of their clients gets an `mcp_client_revoke` row with the administrator as
  the actor and the detail `permission_removed`, saved together with the change. `/api/audit` returns it to user
  administrators only, like every change of permissions.
- Every tool call within the rate limit is recorded as `mcp_tool_call` with the user, the grant, the client, the
  tool and the outcome, never with arguments or results.
- Every `automation_update` call gets a second row with the client (`mcp-client:<id>`) as the actor. It names the
  automation, if the call got that far, the fields and the outcome. A saved change is recorded as `automation_set`, as
  from the web page, with the old and the new values of the changed fields (each cut after 600 characters, and a phone
  only as the end of its address). `/api/audit` returns those values to user administrators only. Any other attempt is
  recorded as `mcp_tool_call`, without values.
- An authenticated MCP request updates the grant's `last_used_at`, throttled to about once a minute
  (best-effort: parallel requests can both write, and it is skipped while another writer holds the database).
- When a delegate's assistant reads the budget or receipts, the owner-private delegated-read audit records it,
  labelled as a browser read. It writes at most one row per owner, actor, operation and channel per
  minute, so the rows do not reconstruct individual calls.
- A receipt saved by `receipt_add` also gets a receipt audit row with the user and the client id,
  without its contents. Retry protection keeps hashes of the submission for 7 days, up to 500 per
  client, user and ledger.
- Tool results contain household financial data, and `alarm_status` includes each member's
  presence. The automations show what the home does and when, with the names of devices and rooms, and whether a
  phone's coming or going starts something, but not the address of the phone. Results go to the assistant provider,
  which handles them under its own terms.

## Troubleshooting

- **Cloudflare blocks the assistant.** Server-side clients send non-browser user agents. Browser
  Integrity Check or WAF challenges produce Cloudflare error pages (for example 1010) instead of
  Hestia's JSON. Test through the public origin:

  ```sh
  curl -sS -A 'python-httpx/0.28' https://hestia.example/.well-known/oauth-protected-resource/api/mcp   # expect 200 JSON
  curl -sS -X POST -A 'node' https://hestia.example/api/mcp -H 'Content-Type: application/json' -d '{}'  # expect 401 from Hestia
  ```

  If either is blocked, add a Cloudflare rule that skips Browser Integrity Check and challenges for
  `/api/mcp`, `/api/mcp/…`, `/.well-known/oauth-*` and `/oauth/authorize`.
- **`invalid_target`.** The `resource` sent by the assistant differs from the normalized
  `<HESTIA_PUBLIC_ORIGIN>/api/mcp`. Use the `resource` value from the discovery document as the
  connector URL. Grants are bound to the normalized resource: changing only the spelling of
  `HESTIA_PUBLIC_ORIGIN` (case, a trailing slash, an explicit `:443`) keeps them valid. Reconnect
  the assistants only when the discovered `resource` actually changes.
- **`origin_forbidden` (403).** A request carried an `Origin` other than the public origin.
- **`invalid_client` (401).** Wrong secret, revoked client, or the wrong authentication method (the
  Claude preset and Gemini need `client_secret_post`, the ChatGPT preset `client_secret_basic`).
- **"Sign in again" keeps coming back.** The session phase is still legacy; see [Consent](#consent).
- **New tools do not appear in ChatGPT.** Use the app's refresh-tools action after a deploy, where
  the workspace role allows it.
- **Claude refuses to add the connector.** If it reports that a connector with this URL already
  exists in the organization, remove the existing one first, or use it.
- **415 `unsupported_content_encoding`.** The client or a proxy compressed the request body. Send
  bodies uncompressed.
- **Budget tools missing.** Check `HESTIA_BUDGET_ANALYTICS_ENABLED=1`, `HESTIA_BUDGET_HTTP_ENABLED=1` and
  `HESTIA_PERSIST=sqlite`, that the grant has
  `hestia.budget.read`, and that the user currently holds `budget.view`.
- **`list_receipts` missing.** Check `HESTIA_BUDGET_RECEIPTS_ENABLED=1` and that the user holds
  `budget.receipts.view`. A connection approved before this scope existed doesn't have
  `hestia.receipts.read`: reconnect the assistant.
- **`receipt_add` missing.** Check `HESTIA_BUDGET_RECEIPTS_ENABLED=1`, that the grant has
  `hestia.receipts.write` (only a client registered with the receipt option can get it, see
  [Registering clients](#registering-clients)), and that the user holds `budget.receipts.add`.
- **`device_status` missing.** Check that the user holds `ioc.view`. A connection approved before
  `hestia.devices.read` existed doesn't have it: reconnect the assistant.
- **`device_set` missing, or `device_not_allowed`.** `device_set` needs `ioc.control` and `hestia.devices.write`, which
  only a client registered with the option for devices can get. `device_not_allowed` (from `device_set`,
  `air_conditioning_set` or `automation_update`) means that a target device is not ticked under
  **Advanced → Devices for AI assistants**, is inactive, or is used by the alarm.
- **Automation tools missing.** Check that the user holds `ioc.configure`. A connection approved before
  `hestia.automations.read` existed doesn't have it: reconnect the assistant. `automation_update` also needs
  `hestia.automations.write`, which only a client registered with the automation option can get, see
  [Giving an assistant the automations](#giving-an-assistant-the-automations). If the tools are there but answer
  `unavailable`, check `HESTIA_PERSIST=sqlite`.

## Rollback

- **Fast:** unset `HESTIA_MCP_ENABLED` and restart. Every connector path returns 404 and no token
  works. Grants and unexpired tokens stay stored and work again if the flag returns; revoke them
  first if that is not wanted.
- **Targeted:** revoke the client in AI connectors (revokes all its grants), or revoke single grants.
- **Code:** reverting the connector code while keeping a build that knows migration `0047` is safe,
  because `0047` only adds tables. An image older than `0047` cannot start on that database: startup
  runs `alembic upgrade head` and cannot resolve the newer revision. For such a rollback, restore or
  downgrade the schema first, following [the deploy runbook](DEPLOY.md).
- **Below migration `0051`:** the downgrade drops the retry records, so a call repeated across it can
  save a receipt twice. It also deletes pending authorization requests for `hestia.receipts.write` and
  removes that scope from registered clients, grants and issued tokens, which keep their read scopes.
  To add receipts after upgrading, register the client again and reconnect the assistant.
- **Below migration `0063`:** the downgrade first revokes every client that belongs to a member, with its grants and
  tokens, because without the column everybody could use it. The members register new ones after the upgrade.
- **Below the automation tools:** no migration is involved. An older build ignores the two scopes, and they work
  again after the upgrade. A consent page that was open during the rollback has to be started again from the
  assistant.
