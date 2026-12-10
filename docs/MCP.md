# Remote MCP connector

Hestia can act as a remote [Model Context Protocol](https://modelcontextprotocol.io) server for
claude.ai custom connectors and ChatGPT apps. The assistant gets **read-only** tools: budget reports
for the signed-in user's ledger and the away-alarm status. No tool writes anything.

The connector is off by default. This guide uses `https://hestia.example` as the public origin.

Sources: `hestia/mcp_oauth.py` (authorization server), `hestia/mcp_api.py` (gating, discovery,
OAuth endpoints), `hestia/mcp_admin_api.py` (consent and administration), `hestia/mcp_rpc.py`
(JSON-RPC transport), `hestia/mcp_tools.py` (tools), `ui/src/mcp-admin.ts` and
`ui/src/mcp-consent.ts` (UI). Migration `0047_mcp_oauth` adds the tables.

## Architecture

- **OAuth 2.1 authorization code flow with PKCE.** Only `response_type=code` and
  `code_challenge_method=S256` are accepted.
- **Pre-registered confidential clients.** An administrator registers each client. There is no
  dynamic client registration: `/api/mcp/register` and the OpenID configuration paths return 404.
  Clients authenticate at the token and revocation endpoints with `client_secret_basic` or
  `client_secret_post`, whichever was registered (exactly one method per request).
- **RFC 8707 resource.** The resource and the issuer are both `<HESTIA_PUBLIC_ORIGIN>/api/mcp`,
  byte-exact, without a trailing slash. The authorization and token requests must send exactly this
  `resource`. Grants are bound to it.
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
  `2025-06-18` and `2025-11-25`. Any other `MCP-Protocol-Version` header gets 400.
- **No request decompression.** The listener runs with `auto_decompress=False`. A request to
  `/api/mcp` with any `Content-Encoding` other than `identity` gets `415 unsupported_content_encoding`
  before authentication.
- **Origin check.** If a request to `/api/mcp` carries an `Origin` header, it must equal the public
  origin. Otherwise the answer is `403 origin_forbidden`.
- Every connector response carries `Cache-Control: no-store` and `Referrer-Policy: no-referrer`.

## Enabling

The connector is active only when all of these hold:

1. `HESTIA_MCP_ENABLED=1` (exactly `1`).
2. `HESTIA_PUBLIC_ORIGIN` is a canonical `https` origin, for example `https://hestia.example`. A
   trailing slash is tolerated. The resource becomes `https://hestia.example/api/mcp`.
3. App login is on (`HESTIA_SESSION_SECRET` is set).

Budget tools additionally need `HESTIA_BUDGET_ANALYTICS_ENABLED=1`, `HESTIA_BUDGET_HTTP_ENABLED=1`
and `HESTIA_PERSIST=sqlite`. Otherwise they are hidden from `tools/list`.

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
sees **AI connectors** below the Users panel. It shows the MCP server URL, the registered clients,
a form to create one, and all active connections.

| Preset | Redirect URI | Token endpoint authentication |
|---|---|---|
| Claude | `https://claude.ai/api/mcp/auth_callback` | `client_secret_post` |
| ChatGPT | `https://chatgpt.com/connector_platform_oauth_redirect` | `client_secret_basic` |
| Custom | one URI you enter | chosen in the form |

A redirect URI must be absolute `https` with a host, at most 2048 characters, with no fragment, no
userinfo, and no `code`, `state`, `iss` or `error*` query parameters. A client has at most 5 redirect
URIs. Names are at most 80 characters.

After **Create client**, the panel shows the client ID (`hmcpc_…`) and the client secret
(`hmcs1.…`) **once**. Hestia stores only a SHA-256 digest of the secret. Copy it straight into the
assistant's form, and do not paste it into chats, tickets, logs or screenshots. The secret view is
cleared on **Done** or when the page is left. A lost secret cannot be recovered: revoke the client
and create a new one.

Every client may request all supported scopes.

## Connecting

### claude.ai

1. Settings → Connectors → **Add custom connector**.
2. Name: `Hestia`. URL: `https://hestia.example/api/mcp`.
3. Under the advanced settings, enter the client ID and secret of the Claude client.
4. The Hestia consent page opens. Sign in if asked, check **Signed in as**, then **Approve**.

### ChatGPT

1. Enable developer mode, then create a new app under Settings → Apps.
2. MCP server URL: `https://hestia.example/api/mcp`. Authentication: OAuth, with the client ID and
   secret of the ChatGPT client.
3. If ChatGPT shows a callback URL other than the preset, register a **Custom** client with exactly
   that URI and `client_secret_basic`.
4. Approve on the Hestia consent page as above.

## Consent

The consent page shows the client name, the requested scopes, the host you return to, and
**Signed in as `<user>`** with a **Not you? Sign out** button. The grant is created for the signed-in
user, so check the name before approving. **Deny** returns `access_denied` to the assistant. A
pending request expires after 5 minutes ("This request is unknown or has expired").

Consent requires a current (v2) browser session. A legacy session has no credential generation, so
a password reset could not invalidate it. Such a session gets `mcp_sign_in_again` and the page
offers **Sign in again**: sign out, sign in, and the page reloads the same request. Consent and
grant revocation are also refused outside a browser cookie session (no bearer sessions or device
tokens), and the mutations require the configured public `Origin`.

## Scopes and permissions

| Scope | Permission ceiling | Tools |
|---|---|---|
| `hestia.budget.read` | `budget.view` | `budget_*` |
| `hestia.home.read` | `alarm.view` | `alarm_status` |
| `offline_access` | none | (enables refresh tokens) |

A tool is listed and callable only when the token carries its scope **and** the user holds the
permission **now**, by the same rules as the matching HTTP route. Permissions are re-read on each
`tools/list` and `tools/call`, so removing a permission takes effect at once without revoking the
grant. Budget tools read the user's sole budget target (their own ledger, or the one delegated to
them). Each call re-checks token, grant, client and user liveness in the same database snapshot
that serves the data.

## Tools

All tools are annotated `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`.

| Tool | Arguments | Returns |
|---|---|---|
| `budget_overview` | `period` (required, `YYYY` or `YYYY-MM`), `currency` | Income, expenses and category totals |
| `budget_month` | `period` (`YYYY-MM`, default current month), `currency` | Planned versus actual, pace, remaining |
| `budget_transactions` | `period` (required), `currency`, `query`, `category_id`, `kind`, `limit` (1–100), `cursor` | Categorised transactions, newest first; page with `next_cursor` |
| `budget_recurring` | `currency` | Recurring payments and income with cadence |
| `budget_forecast` | `months` (1–12, default 3), `currency` | Expected commitments: recurring, instalments, mortgages |
| `alarm_status` | none | Mode, effective armed state, household presence, last event |

`currency` is an ISO 4217 code. Unknown arguments are rejected. Amounts are decimal strings.
Results have control characters stripped and strings clipped to 4096 characters. A result over
1 MiB returns `too_large`. Errors use a closed vocabulary: `invalid_arguments`,
`insufficient_scope`, `forbidden`, `unauthorized`, `not_found`, `too_large`, `unavailable`,
`internal_error`.

## Tokens

| Item | Lifetime | Notes |
|---|---|---|
| Pending authorization request | 300 s | At most 20 undecided per client, then `429 temporarily_unavailable` |
| Authorization code (`hmcc1.`) | 120 s | Single use, bound to redirect URI and PKCE challenge |
| Access token (`hmcp1.`) | 900 s | Bearer in the `Authorization` header only |
| Refresh token (`hmcr1.`) | 90 days | Only when `offline_access` was granted |

Tokens are opaque. Only their SHA-256 digests are stored. Each refresh rotates: the old refresh
token is spent, and the new one gets a fresh 90-day lifetime. A refresh request may narrow the
access token's scope, but the new refresh token keeps the full grant scope.

Replay detection: presenting a used authorization code (`code_reuse`) or a spent refresh token
(`refresh_reuse`) revokes the whole grant with all its tokens. Spent refresh tokens are kept while
their family still has a live one, so a late replay is still detected.

## Revocation

Revoking a grant revokes all its tokens immediately. The next MCP call gets 401.

- **By the user:** account menu → **Connected AI apps** → **Revoke** (reason `user_revoked`).
- **By an administrator:** AI connectors → active connections → **Revoke** on any user's grant
  (`admin_revoked`).
- **By the client:** RFC 7009 at `/api/mcp/revoke` with an access or refresh token revokes the grant
  behind it (`client_revocation`). Expired or unknown tokens are answered `200 {}` without effect.
- **On account changes:** a password change or reset, or disabling the user, revokes all of that
  user's grants (`account_credentials`). A disabled user's tokens are also refused at once.
- **On client revoke:** AI connectors → **Revoke** on a client ("disconnect everyone using it")
  revokes the client and all its grants (`client_revoked`). A revoked client cannot be re-enabled.

## Rate limits

| What | Limit | Key |
|---|---|---|
| `POST /api/mcp`, before the token check | 1200 / min | Client source (IPv4 address or IPv6 /64) |
| `POST /api/mcp`, authenticated (any message) | 600 / min | Grant |
| `tools/call` | 60 / min | Grant |
| `/api/mcp/authorize` | 10 / 60 s | Client IP (login limiter, own bucket) |
| `/api/mcp/token` and `/api/mcp/revoke` | 10 / 60 s shared | Client IP (login limiter, own bucket) |

The client source is resolved through `HESTIA_BUDGET_TRUSTED_PROXY_CIDRS`, as for receipt pairing
(see [DEPLOY.md](DEPLOY.md#receipt-device-pairing-behind-apache-and-cloudflare)). An unverifiable
forwarded chain gets 400. Limited MCP calls get `429 rate_limited`, and limited OAuth calls get
`429 slow_down`, both with `Retry-After`. Body caps: 64 KiB for JSON-RPC, 8 KiB for token and
revocation forms, 4 KiB for consent and administration requests.

## Logging and privacy

- Query strings and bodies of connector paths are never logged. A database failure is logged by its
  exception class only and answered `server_error`.
- Secrets, codes and tokens are stored only as SHA-256 digests. The consent request id travels in the
  URL fragment and is removed from the address bar on load. The consent page sets
  `X-Frame-Options: DENY` and `frame-ancestors 'none'`.
- The audit log records `mcp_client_create`, `mcp_client_revoke`, `mcp_grant_approve`,
  `mcp_grant_deny`, `mcp_grant_revoke` (user, admin or `mcp-client:<id>`), `mcp_code_reuse` and
  `mcp_refresh_reuse`.
- A grant's `last_used_at` is updated at most once a minute.
- Tool results contain household financial data. They go to the assistant provider, which handles
  them under its own terms.

## Troubleshooting

- **Cloudflare blocks the assistant.** Server-side clients send non-browser user agents. Browser
  Integrity Check or WAF challenges produce Cloudflare error pages (for example 1010) instead of
  Hestia's JSON. Test through the public origin:

  ```sh
  curl -sS -A 'python-httpx/0.28' https://hestia.example/.well-known/oauth-protected-resource/api/mcp   # expect 200 JSON
  curl -sS -X POST -A 'node' https://hestia.example/api/mcp -H 'Content-Type: application/json' -d '{}'  # expect 401 from Hestia
  ```

  If either is blocked, add a Cloudflare rule that skips Browser Integrity Check and challenges for
  `/api/mcp*`, `/.well-known/oauth-*` and `/oauth/authorize`.
- **`invalid_target`.** The `resource` sent by the assistant is not exactly
  `<HESTIA_PUBLIC_ORIGIN>/api/mcp`. Use that exact URL (no trailing slash, same host and port) as the
  connector URL. If `HESTIA_PUBLIC_ORIGIN` changes, every existing grant stops working (it is bound
  to the old resource): reconnect each assistant.
- **`origin_forbidden` (403).** A browser-originated request carried an `Origin` other than the
  public origin.
- **`invalid_client` (401).** Wrong secret, revoked client, or the wrong authentication method (the
  Claude preset needs `client_secret_post`, ChatGPT `client_secret_basic`).
- **New tools do not appear in ChatGPT.** Press **Refresh tools** in the app settings after a deploy.
- **claude.ai refuses a second connector.** claude.ai allows one connector per URL per organization.
  Edit or remove the existing one instead.
- **415 `unsupported_content_encoding`.** The client or a proxy compressed the request body. Send
  bodies uncompressed.
- **"Sign in again" on the consent page.** A legacy session; see [Consent](#consent).
- **Budget tools missing.** Check the budget flags in [Enabling](#enabling), that the grant has
  `hestia.budget.read`, and that the user currently holds `budget.view`.

## Rollback

- **Fast:** unset `HESTIA_MCP_ENABLED` and restart. Every connector path returns 404 and no token
  works. Grants and unexpired tokens stay stored and work again if the flag returns; revoke them
  first if that is not wanted.
- **Targeted:** revoke the client in AI connectors (revokes all its grants), or revoke single grants.
- **Code:** revert the connector change. Migration `0047` only adds tables, so no downgrade is
  needed.
