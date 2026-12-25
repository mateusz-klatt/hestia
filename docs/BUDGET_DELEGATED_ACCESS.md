# ADR: Delegated Full Budget Access for a Household Member (#413)

- **Status:** Proposed (2026-12-06, post-freeze series)
- **Issue:** `#413` — Delegated full budget access for a household member (web + native)
- **Supersedes / amends:** Extends `docs/AUTHZ_DESIGN.md` (Parts A, B, and C), which deferred delegated full-ledger reads and bank-transaction receipt matching in v1.

## Context and Problem

A provisioned budget owner (`owner`, `users.budget_owner = 1`) wants to grant a designated household account (`member`, typically legacy role `operator`, `users.budget_owner = 0`) full day-to-day access to `owner`'s budget: full ledger and analytics reads plus matching receipts to bank transactions across both the Hestia web UI (`https://hestia.example`) and the native clients (Vesta iOS and Vesta Android).

Today (`CONTRACT_VERSION = "0.83.0"`), `member` can hold `budget.receipts.{add,view,edit}` and `household.view` on `owner`, but four boundaries keep full budget access self-only:

1. `budget.view`, `budget.edit`, and `budget.receipts.match` declare `delegation="self_only"` in `hestia/authz.py::_CATALOG_SPECS`, so `authz.effective_permissions(session, "member", owner="owner")` filters them out (`hestia/authz.py` lines 348–354).
2. `hestia/web.py::_catalog_allows` evaluates every `budget.*` route requirement against `owner=actor`, and `BudgetHTTPStore._read` (`hestia/budget/views.py`) / `BudgetStore._authorize_operation` (`hestia/budget/store.py`) require `owner` to be the caller's own `budget_owner=True` account.
3. `DeviceTokenStore.exchange` (`hestia/budget/device_token.py`, serving `POST /api/auth/device-token`) intersects live grants with `authz.DEVICE_ELIGIBLE_PERMISSIONS`; because `budget.view` and `budget.receipts.match` are `self_only`, `member`'s `hdt1.` token receives only `receipts` scope (`household.view` has `device_eligible=False`).
4. `GET /api/me/capabilities` (`hestia/web.py::_capability_payload`) exposes only `own_budget`, `delegated_receipts`, and `household_available`, and Vesta's `NativeBudgetGate` additionally requires `token.owner == token.actor`.

---

## 1. Delegable Permissions and Capability Boundary

### Decision (Recommended)

Change `delegation` from `"self_only"` to `"delegable"` on **`budget.view`** and **`budget.receipts.match`** in `hestia/authz.py::_CATALOG_SPECS`. Keep **`budget.edit`** as `delegation="self_only"` (`device_eligible=False`). Keep **`budget.payslips.manage`** (`hestia/authz.py::PAYSLIPS_MANAGE`, checked via `authz.can_manage_payslips` -> `authz.is_active_budget_owner`) outside `CATALOG` and non-grantable. Every existing `_OWNER_ONLY_ROUTES`, `_DEVICE_ADMIN`, and `system.manage_users` route stays closed to delegates, and PR 1 adds `GET /api/budget/limits` to `_OWNER_ONLY_ROUTES`.

Both `budget.view` (`requires=()`) and `budget.receipts.match` (`requires=("budget.receipts.view",)`) already set `storage_scope="owner"` and `device_eligible=True`, and `budget.receipts.view` is already `delegable`, so `authz.validate_catalog` passes without changing implication edges. In the admin UI, `ui/src/grant_editor.ts::renderGrantEditor` (`canTarget`) already enables checkboxes dynamically where `spec.delegation === "delegable"`.

Remove five latent self-only guards inside receipt matching and receipt-link projection so an authorized delegate with `budget.receipts.match` (+ `budget.receipts.edit` / `budget.view` where applicable) can complete all matching workflows on `owner`'s ledger:

- `hestia/budget/receipt_transaction_search.py::ReceiptTransactionSearch.search_transactions`: drop `require_same_target=True` on the initial `_owner(...)` resolution so a browser delegate (`actor="member"`, resolved `target="owner"`) is not rejected before querying `owner`'s enabled accounts.
- `hestia/budget/receipt_store.py::BudgetReceiptStore._can_attach_evidence`: remove `self._session_actor == owner`, relying on `self._match_allowed` and `"budget.receipts.edit" in self._permissions`.
- `hestia/budget/receipt_store.py::BudgetReceiptStore.device_group_detail`: remove `actor == owner` when populating `linked_transaction` for tokens holding `{"budget.view", "budget.receipts.match"}`.
- `hestia/budget/receipt_bulk.py::ReceiptBulkPreview.bulk_preview`: remove `self._session_actor != owner`, relying on `self._device_id is None` and `_PREVIEW_PERMISSIONS <= self._permissions`.
- `hestia/budget/analytics_views.py::_can_view_receipt_links`: it authorizes the ledger **owner** for `budget.receipts.match` and, for device calls, requires `token.actor == owner`. Rewrite it to authorize the **actor** for `budget.receipts.match` on the target ledger and to drop the `token.actor == owner` check. Otherwise a view-only delegate browsing `GET /api/budget/analytics/transactions` (contract >= 0.60 sets `include_receipts=True`) would see linked receipt merchants without holding `budget.receipts.match`, and a native delegate who does hold it would be refused.

### Exact Delegate Capabilities (`member` granted `budget.view` + `budget.receipts.{add,view,edit,match}` on `owner`)

| Surface | Delegate (`member`) CAN do | Delegate (`member`) CANNOT do |
|---|---|---|
| Stored ledger & accounts (`hestia/budget/api.py`) | `GET /api/budget/{connections,accounts,status,transactions,balances}` on `owner`'s ledger (browser); `GET /api/budget/status` (native `hdt1.` token). In `connections`, `api._read` masks `account_controls`, `background_selection`, `consent`, and `refresh` to `false` when `actor != owner`. | `GET /api/budget/jobs`; `GET /api/budget/limits` (it exposes `BudgetRequestLimit` state: reclassify it from `budget.view` to `_OWNER_ONLY` in PR 1); raw `kind_confirmed_by` usernames on `GET /api/budget/accounts` (redact them when `actor != owner`); `POST /api/budget/{account-selection,account-kind,account-credit-limit,account-holder,connection-state,background-selection,refresh}` (`_OWNER_ONLY`). |
| Analytics & bookkeeping (`hestia/budget/analytics_api.py`) | Browser `GET /api/budget/analytics/{overview,transactions,uncategorised,categories,rules,transfers,recurring,spending-limits,mortgages,mortgage-reference-candidates,quarantine,forecast,monthly-budget,monthly-budget/charts}` and `POST .../transactions-by-keys` (resolved in `member`'s `preferred_languages` via `DisplayResolver(session, owner, actor)` in `hestia/budget/i18n.py`); native `GET .../analytics/{monthly-budget,monthly-budget/charts,transactions,overview,categories}`. | `GET /api/budget/analytics/inbox` and `POST .../inbox-mark` (`_OWNER_ONLY`); all 19 mutating `POST /api/budget/analytics/*` routes under `budget.edit` (categories, translations, annotations, rules, transfer decisions, spending limits, mortgage schedules/payments, quarantine dismissal). |
| Receipts & matching (`hestia/budget/receipt_api.py`) | Browser (and, where `device_token.ALLOWED` lists them, native) `parse-text`, `confirm` (auto and manual bank link), `list`, `search`, `detail` (with bank candidates, from contract `0.114.0` also with the bank's name and title for each), `image`, `delete`, `attach-evidence`, browser `group/{detail,candidates,link,unlink}`; native only what the device allowlists admit (`group/candidates` in `device_token.ALLOWED`, `device-token/group-detail` in `NATIVE_RECEIPT_READ_ALLOWED`; not group link/unlink), `(device-token/)transaction-search`, and browser `bulk-preview`, subject to contributor draft quotas (`MAX_ACTOR_DRAFTS = 3`, `OWNER_DRAFT_RESERVE = 5` in `hestia/budget/receipt_store.py`). | `GET /api/budget/receipts/gmail-status` and `POST .../gmail-{grant,revoke,sync}` (`_OWNER_ONLY`). |
| Payslips, consent, devices & users | Exchange own `v2` native session at `POST /api/auth/device-token`; self-revoke own active `token_id` at `POST /api/budget/receipts/device-token/revoke` with bearer proof. | Any `/api/budget/payslips/*` route (`PAYSLIPS_MANAGE`); any `/api/budget/consent/*` route (`_OWNER_ONLY`); browser device `pair-code-cancel`, `list`, or revoking `owner`'s tokens (`_DEVICE_ADMIN`); browser `pair-code`, which is routed as `_LEGACY_RECEIPTS` (`hestia/web.py` lines 428–434) and is really gated by `issue_code` → `_require_legacy_receipts` on the **cookie user** (`hestia/budget/device_token.py` lines 548–551). PR 1 must NOT remap the owner in `receipt_api.browser_device` through `resolve_budget_target`, or `member` could mint pairing codes on `owner`'s ledger; legacy `/device-token/{login,redeem}`; `/api/users*` (`system.manage_users`) and `owner`'s sessions. |

### Rejected Alternatives

- **Make `budget.edit` `delegable` in this series:** Rejected for v1. `budget.edit` gates 19 browser write routes (`hestia/budget/analytics_api.py::WRITES`) covering rules, transfer decisions, mortgage schedules, limits, categories, translations, and quarantine dismissal; `BudgetAnalyticsStore._analytics_audit` (`hestia/budget/analytics_store.py`) does not attribute `actor`, `BudgetRulePreview` is not scoped by `actor`, and Vesta cannot use `budget.edit` (`device_eligible=False`). Keeping `budget.edit` `self_only` isolates v1 to ledger reads plus receipt matching.
- **Create a composite `budget.delegate_full` permission or overload `household.view`:** Rejected. `hestia/authz.py` models orthogonal atomic permissions (bundles are UI-only presets), and `household.view` enforces aliased/redacted projections bound to `X-Budget-Grant` (`hestia/budget/household.py`).

---

## 2. Target-Ledger Selection for Budget Read Routes

### Decision (Recommended): Implicit Sole-Target Resolution via `resolve_budget_target`

Resolve the target ledger server-side using `authz.resolve_budget_target(session, actor)` (`hestia/authz.py` lines 431–456) on browser requests and the verified `DeviceToken.owner` on native `hdt1.` requests:

1. **Middleware (`hestia/web.py::_catalog_allows`):** For `requirement.startswith("budget.")`, compute `target = authz.resolve_budget_target(session, actor)` and require `target is not None and authz.authorize(session, actor, requirement, owner=target)`. `_OWNER_ONLY`, `_DEVICE_ADMIN`, and `PAYSLIPS_MANAGE` continue checking `is_active_budget_owner` / `can_manage_payslips` prior to that branch, and `self_only` `budget.edit` still evaluates `False` when `target != actor`.
2. **Native identity wiring (critical).** On an accepted `hdt1.` request, `hestia/web.py` (lines 737–744) sets `request[_USER_KEY]` to the token's **owner** and skips `_catalog_allows`, so `_principal()` returns the ledger owner, not the human. `X-Hestia-Expected-Actor` is not applied on that path. Every delegated-access decision on native calls (masking, audit, cursor binding, `DisplayResolver` viewer) MUST take `device_id = request[hestia_device_token]` and `actor = request[hestia_device_actor]`, never `_principal()`. Browser calls use the cookie user as `actor` and `resolve_budget_target` for the ledger. Tests must prove a native delegate call is audited and masked as `member`.
3. **Handlers and stores (`hestia/budget/api.py`, `hestia/budget/analytics_api.py`, `hestia/budget/views.py`):** Separate `actor` (authenticated caller, validated against `X-Hestia-Expected-Actor` via `api.expected_actor_matches`) from `owner` (target ledger). Extend `BudgetHTTPStore._read(self, principal, permission="budget.view", *, actor=None, device_id=None)`:
   - When `device_id is not None`: re-verify the `BudgetReceiptDeviceToken` row in-transaction (unrevoked, unexpired, active `owner` and `actor`, `permission` in `_issued_mask(token) & effective_permissions(session, actor, owner=token.owner) & DEVICE_ELIGIBLE_PERMISSIONS`, narrowing or revoking on drift — matching `BudgetReceiptStore._owner`).
   - When `device_id is None` (browser): use `owner = actor` in `legacy` phase, else `owner = authz.resolve_budget_target(session, actor)` (`BudgetAccessDenied(403)` if `None`), verify `self._owner(session, owner)`, and enforce `authz.authorize(session, actor, permission, owner=owner)`.
4. **Cursor binding:** Include `"actor": actor` in the AEAD cursor context of `BudgetHTTPStore._cursor` (`hestia/budget/views.py`) and `BudgetAnalyticsViews` (`hestia/budget/analytics_views.py`), matching `BudgetReceiptStore._encode_cursor` (`hestia/budget/receipt_store.py` line 2391), so cursors cannot cross actors.
5. **Ambiguity and `household.view` coexistence:**
   - Write-time guards in `store_sql._validate_grant_targets` (`hestia/store_sql.py` lines 1078–1082), `store_sql._validate_custom_roster`, and `store_sql.provision_budget_owner` already forbid granting foreign owner permissions to a `budget_owner=True` account (`owner_target_invalid`) or targeting multiple owners (`multiple_targets`).
   - If out-of-band SQLite edits ever produce both an active own ledger (`is_active_budget_owner(session, actor)`) and an effective foreign grant, `resolve_budget_target` collects `len(targets) > 1` and returns `None`, failing closed with `403 budget_forbidden`.
   - Holding `household.view` and `budget.view` + `budget.receipts.*` on the **same** `owner` produces `targets == {"owner"}` (`len == 1`), so existing `member` grants upgrade cleanly without ambiguity.

### Rejected Alternatives

- **Explicit `owner` query parameter or `X-Hestia-Budget-Owner` header:** Rejected. Requires mutating strict `_QUERY_FIELDS` allowlists in `hestia/budget/api.py` and `hestia/budget/analytics_api.py` and every Vesta/web call site, forces capability discovery to reveal `owner`'s username (violating `MeCapabilities`'s no-owner-username rule), and adds an IDOR/enumeration surface for a multi-ledger case prohibited by the single-target invariant.
- **Session-level ledger selection (`POST /api/me/active-ledger`):** Rejected. Breaks stateless `v2` session cookies/bearers (`hestia/auth.py::decode_session`), introduces multi-tab browser races, and duplicates `(owner, actor)` binding already carried by `hdt1.` device tokens.

---

## 3. Device Exchange, Token Scope, and Revocation

### Decision (Recommended)

Reuse `POST /api/auth/device-token` (`hestia/web.py::_device_exchange` -> `DeviceTokenStore.exchange` in `hestia/budget/device_token.py` lines 686–773) with its existing `hdt1.` wire format and `AuthDeviceTokenResult` contract:

- **Issuance on a delegated ledger:** Once `budget.view` and `budget.receipts.match` are `delegable`, `exchange(actor="member", ...)` resolves `owner = "owner"`, computes `issued = live & DEVICE_ELIGIBLE_PERMISSIONS` (including `"budget.view"` and `"budget.receipts.match"`), stores `DeviceToken(owner="owner", actor="member", issued_permissions=...)`, and returns `"scope": "device"`, `"actor": "member"`, `"owner": "owner"`, and `"owner_key": owner_key(secret, "owner")`. Active token limits (`MAX_ACTIVE_TOKENS = 5`) remain partitioned per `(owner, actor)` (`device_token.py` lines 748–754), isolated from `owner`'s self slots. Fresh issuance records `NEW_DEVICE_LOGIN` in `BudgetAnalyticsAudit` (`owner="owner"`, `actor="member"`), raising one new-device alert in `owner`'s private inbox (`hestia/budget/owner_inbox.py`).
- **Non-widening rotation vs. scope upgrade:** Preserve `issued &= _issued_mask(previous)` when `prior_token` is supplied (`device_token.py` lines 730–731; pinned by `tests/test_auth_device_exchange.py`). When `member`'s existing Vesta installation holds a narrower `receipts`-only token and capabilities advertise newly granted `budget.view` or `budget.receipts.match`, Vesta calls `POST /api/auth/device-token` **without** `prior_token` using its live `v2` native session, then best-effort self-revokes the superseded `token_id`.
- **Grant removal, narrowing, and generation fences:**
  1. *Immediate on grant save:* `store_sql.replace_user_grants` -> `_revoke_changed_grant_devices` (`hestia/store_sql.py` line 1162) runs under `BEGIN IMMEDIATE`: removing `budget.view` while keeping `budget.receipts.add` rewrites `row.issued_permissions` in place (immediately blocking `NATIVE_READ_ALLOWED` with `403 budget_forbidden`); removing all device-eligible grants sets `row.revoked_at`.
  2. *Live re-check on every request:* `DeviceTokenStore._inspect_token` (`device_token.py` lines 820–833), `BudgetReceiptStore._owner`, and `BudgetHTTPStore._read` re-intersect `_issued_mask(row)` with `authz.effective_permissions(session, actor, owner=row.owner)` and verify both `owner` and `actor` remain enabled.
  3. *Session generation & account lifecycle:* Resetting `member`'s password or disabling `member` increments `member.credential_generation` (invalidating `member`'s `v2` sessions on `/api/auth/device-token` with `401 native_session_required`) and revokes `DeviceToken` rows where `actor == "member"` (`store_sql._revoke_receipt_devices`), leaving `owner`'s tokens untouched; disabling `owner` revokes all tokens with `owner == "owner"`.
  4. *Owner revoke of one device:* stamps `owner_revoked_at`. The member's sessions from before that moment can still rotate a live token on this ledger, but a fresh `exchange` answers `401 native_session_required` until the member signs in again. A device that revokes its own token stamps nothing.

### Rejected Alternatives

- **Allow `prior_token` rotation to widen `issued_permissions`:** Rejected. Silent rotation intentionally suppresses `NEW_DEVICE_LOGIN` alerts and preserves `token_id`; widening a compromised or restricted device ceiling without fresh issuance weakens the monotonic narrowing invariant tested in `tests/test_auth_device_exchange.py`.
- **Mint a separate `budget-read` bearer distinct from the receipts token:** Rejected. `docs/AUTHZ_DESIGN.md` Part C item 11 unified native reads and receipts on one `hdt1.` bearer (`scope: "device"`), avoiding double key storage and dual rotation in Vesta.

---

## 4. Capabilities and Wire Contract

### Decision (Recommended)

Bump `CONTRACT_VERSION` in `hestia/api_contract.py` from `"0.83.0"` to **`"0.84.0"`** (`DELEGATED_BUDGET_VERSION = (0, 84, 0)`, or the next sequential `0.x.0` minor at merge time) and expose delegated budget permissions additively behind `X-Hestia-Contract-Version`:

1. **`GET /api/me/capabilities` (`MeCapabilities` in `hestia/api_contract.py`, `hestia/web.py::_capability_payload` and `_me_capabilities`):**
   - Add `DelegatedBudgetCapabilities` (`model_config = _READ`) with `permissions: list[str]`, `can_view: bool`, and `can_use_receipts: bool` (no `can_manage_devices`, and **no** `owner` username).
   - Add `delegated_budget: Annotated[DelegatedBudgetCapabilities | None, Field(default=None, json_schema_extra=_OMIT)] = None` on `MeCapabilities`, backed by `authz.delegated_budget_permissions(session, actor)` (all effective `budget.*` grants on `target` when `resolve_budget_target(session, actor)` returns `target != actor`).
   - Add optional `X-Hestia-Contract-Version` header negotiation to `GET /api/me/capabilities`, following `_auth_features` exactly (`hestia/web.py` lines 1203–1206): an absent or unparseable header yields the unversioned payload (no 400), and the key is inserted into the runtime dict only after the version check. Do not build the response with `model_dump()` of a model that has `delegated_budget=None`, because that emits the key and breaks strict decoders (`MeCapabilities` is `extra="forbid"`). Emit `"delegated_budget"` **only** when `version >= DELEGATED_BUDGET_VERSION`:
     ```json
     {
       "user": "member",
       "actor_tag": "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg",
       "installation_permissions": ["calendar.edit", "calendar.view", "ioc.control", "ioc.view", "system.audit.view"],
       "own_budget": null,
       "delegated_receipts": {
         "permissions": ["budget.receipts.add", "budget.receipts.edit", "budget.receipts.match", "budget.receipts.view"],
         "can_use": true
       },
       "delegated_budget": {
         "permissions": ["budget.receipts.add", "budget.receipts.edit", "budget.receipts.match", "budget.receipts.view", "budget.view"],
         "can_view": true,
         "can_use_receipts": true
       },
       "household_available": true
     }
     ```
     (`delegated_budget` is `null` at `>= 0.84.0` for `owner`, unauthenticated callers, or users without delegated `budget.*` grants, and **omitted** below `0.84.0`.)
2. **`GET /api/auth/features` (`AuthFeatures` in `hestia/api_contract.py`, `hestia/web.py::_auth_features`):**
   - Add `budget_delegated_read: Annotated[bool, Field(default=False, json_schema_extra=_OMIT)] = False`, emitted when `version >= DELEGATED_BUDGET_VERSION` (true when `native_receipts` is active, matching the `0.71.0`/`0.74.0`/`0.81.0` pattern).
3. **Optional `actor` on owner device list (`POST /api/budget/receipts/device-token/list`):**
   - Add `actor: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None` on `BudgetReceiptDeviceToken` (`hestia/api_contract.py`; `DeviceTokenStore.list_tokens` gains the field) when `X-Hestia-Contract-Version >= 0.84.0` so `owner` can tell `member`'s devices apart from `owner`'s own in the browser device admin panel.
4. **Old-client behaviour:**
   - Unversioned or pre-`0.84.0` clients (including pinned Vesta 0.9.0 / 2.0 decoders) receive byte-identical `MeCapabilities` and `AuthFeatures` payloads (`_make_responses_tolerant` also strips `additionalProperties: false` from emitted OpenAPI response schemas). `delegated_receipts` stays populated for `member`, and old Vesta's `NativeBudgetGate` (`token.owner == actor`) safely ignores `"budget.view"` on `member`'s token until Vesta updates.

### Rejected Alternatives

- **Populate `own_budget` for a delegate (`own_budget.can_view = true`):** Rejected. `own_budget` signals self-ownership in `ui/src/budget/budget.tsx` and Vesta; reusing it would expose owner-only UI affordances that fail with `403` and obscure whether the caller owns the ledger.
- **Include `"owner": "owner"` in `delegated_budget`:** Rejected. Violates `MeCapabilities`'s privacy invariant (`hestia/api_contract.py` line 859); native clients bind credentials via opaque `owner_key` HMACs.
- **Return `delegated_budget` unconditionally without header negotiation:** Rejected. `AGENTS.md` requires gating additive wire fields on `X-Hestia-Contract-Version` to preserve historical contract snapshots in `tests/test_api_contract.py`.

---

## 5. Audit: Recording `actor` vs `owner` on Reads and Matches

### Decision (Recommended)

Record all delegated budget activity privately in `BudgetAnalyticsAudit` (`hestia/db.py::BudgetAnalyticsAudit`, scoped to `owner="owner"`, never exposed on shared `GET /api/audit`):

1. **Delegated ledger and analytics reads (`hestia/budget/api.py::_read`, `hestia/budget/analytics_api.py::_read`):**
   - Following `BudgetHouseholdViews`'s throttled audit design (`hestia/budget/household_views.py` lines 161–196), when `actor != owner` and authorization succeeds, invoke a shared helper `record_delegated_budget_read(sessions, *, owner, actor, operation, device_id=None, now)`:
     - Writes `BudgetAnalyticsAudit(owner=owner, subject_type="budget_delegated_read", subject_id=actor, action=operation, before_json="null", after_json=json.dumps({"actor": actor, "via": "device" if device_id else "browser", **({"token_id": device_id} if device_id else {})}), changed_at=now)`.
     - Deduplicates within a **60-second window** per `(owner, actor, operation, via)` using `ix_budget_analytics_audit_subject_action_at` and prunes `budget_delegated_read` rows older than **180 days** on insert.
     - Runs in a short post-read transaction only on cache-window misses so `BudgetAnalyticsViews` read snapshots stay read-only 59s out of 60s; logs no query filters, account IDs, amounts, or merchants.
2. **Receipt intake, edits, transaction search, and bank-link matches (`hestia/budget/receipt_reconcile.py`, `hestia/budget/receipt_store.py`, `hestia/budget/receipt_transaction_search.py`):**
   - Currently, `BudgetReceiptStore._owner` (`receipt_store.py` line 1238) sets `self._actor = f"device:{device_id}"` on native calls (omitting the human username) and `None` when `actor == target`, while `ReceiptTransactionSearch.search_transactions` (`receipt_transaction_search.py` line 353) audits only device calls.
   - Update `audit_payload` and `group_audit_payload` (`receipt_reconcile.py`) on `create`, `confirm` (including manual bank links), `delete`, `attach_evidence`, `group_link`, and `group_unlink` to record `"actor": self._session_actor` whenever a user session/token drives the write (preserving `"actor": "gmail_import"` for background imports in `hestia/budget/gmail_card_import.py`) plus `"token_id": self._device_id` when `self._device_id is not None`.
   - In `ReceiptTransactionSearch.search_transactions`, pass `actor=self._session_actor` to `write_device_audit` on device calls and emit a throttled (`60s`) `subject_type="receipt_match_read"`, `subject_id=actor`, `action="transaction_search"` row when `actor != owner` on browser calls.
   - The details of a receipt, a newly read receipt and the bulk preview show the bank's texts of suggested payments, too. When they do, write the same throttled `receipt_match_read` row with `action="detail"`, `action="parse_text"` or `action="bulk_preview"`, for a delegate and for every device, the owner's own included. An answer without a suggestion, or for a client that doesn't get the texts, writes nothing.

### Rejected Alternatives

- **Unthrottled audit insert on every `GET`:** Rejected. Opening the web Budget tab or refreshing Vesta issues 6–10 concurrent `GET`s, creating unnecessary `BEGIN IMMEDIATE` write contention and table growth.
- **Write budget/match events to `audit_log` (`GET /api/audit`):** Rejected. `system.audit.view` is granted to installation `viewer`/`operator` accounts; budget activity must stay owner-private (`docs/AUTHZ_DESIGN.md`).

---

## 6. Privacy Guards and Concrete Negative Tests

### Defense-in-Depth Invariants

Every owner-only surface retains **both** ingress gating (`hestia/web.py::_auth_middleware` / `_catalog_allows` / `device_token.decide`) **and** in-transaction store/handler guards (`payslip_api._run` -> `authz.can_manage_payslips`; `consent_api._browser` + `is_active_budget_owner`; `BudgetStore._owner` + `BudgetStore._actor` requiring `actor == owner` on web mutations; `DeviceTokenStore._require_owner` on `pair-code`, `pair-code-cancel`, `list`, and non-self `revoke`; `store_sql._grant_editor_state` requiring `system.manage_users`).

### Concrete Negative Test Matrix (synthetic fixtures: `owner` and `member`)

1. **Payslips (`tests/test_budget_payslips_api.py`, `tests/test_authz_routes.py`):**
   - `member` holding all delegable permissions (`budget.view`, `budget.receipts.{add,view,edit,match}`, `household.view` on `owner`) receives `403 budget_forbidden` on `POST /api/budget/payslips/{parse-text,confirm,list,delete}` and `GET /api/budget/payslips/detail?id=...` via browser cookie; `parse_payslip_text` is never invoked.
   - `member` and `owner` `hdt1.` device tokens (`scope: "device"`) receive `403 budget_forbidden` on every `/api/budget/payslips/*` route.
   - `POST /api/users/grants` with `permission_id="budget.payslips.manage"` returns `400 unknown_permission`, and a raw SQLite row in `permission_grants` is ignored by `authz.effective_permissions` and `authz.can_manage_payslips`.
2. **Bank consent & SCA (`tests/test_budget_consent_api.py`, `tests/test_authz_routes.py`):**
   - `member` browser cookie and `hdt1.` bearer receive `403 budget_forbidden` across all 7 `/api/budget/consent/{pending,status,renewal-reminders,reconcile,start,complete,cancel}` routes.
   - `member` browser cookie hitting `GET /api/budget/enable-banking/callback` with `owner`'s pending `state` fails cookie-fingerprint binding without consuming or adopting `owner`'s consent session.
3. **Bank connections, jobs, inbox & Gmail (`tests/test_budget_api.py`, `tests/test_authz_routes.py`):**
   - `member` receives `403 budget_forbidden` on `GET /api/budget/jobs`, `POST /api/budget/{account-selection,account-kind,account-credit-limit,account-holder,connection-state,background-selection,refresh}`, `GET /api/budget/analytics/inbox`, `POST /api/budget/analytics/inbox-mark`, and `/api/budget/receipts/gmail-{status,grant,revoke,sync}`.
   - `GET /api/budget/connections` as `member` returns `account_controls: false`, `background_selection: false`, `consent: false`, and `refresh: false`, and exposes no raw IBANs or consent secrets.
4. **Bookkeeping writes (`tests/test_authz.py`, `tests/test_budget_analytics_api.py`):**
   - `POST /api/users/grants` assigning `("budget.edit", "owner")` to `member` fails with `400 self_only_delegation`; a raw DB row is ignored by `effective_permissions`; all 19 mutating `POST /api/budget/analytics/*` routes return `403 budget_forbidden`.
5. **Owner sessions, devices & user admin (`tests/test_auth_device_exchange.py`, `tests/test_budget_device_tokens.py`, `tests/test_web.py`):**
   - `member` browser cookie receives `403 budget_forbidden` on `POST /api/budget/receipts/device-token/{pair-code,pair-code-cancel,list}` and when passing `owner`'s `token_id` to `/device-token/revoke`.
   - `member` `hdt1.` token receives `403 budget_forbidden` revoking `owner`'s `token_id` and `409 device_token_prior_invalid` passing `owner`'s bearer as `prior_token` on `POST /api/auth/device-token` (leaving `owner`'s token unrevoked).
   - Legacy `POST /api/budget/receipts/device-token/login` with `member`'s credentials fails with `401 device_token_rejected`.
   - Resetting `member`'s password or disabling `member` revokes only `actor == "member"` device tokens and `member`'s sessions; `owner`'s sessions and self-tokens survive.
   - `member` without `system.manage_users` receives `403 auth_forbidden` on `GET/POST /api/users*`, and `GET /api/me/capabilities` for `member` contains neither `"owner"` nor `own_budget != null`.
6. **Native identity, receipt links & limits (`tests/test_budget_api.py`, `tests/test_budget_analytics_api.py`):**
   - A native `member` call to `GET /api/budget/analytics/transactions` writes a `budget_delegated_read` row with `actor="member"`, `via="device"`, and binds its cursor to `member`.
   - A view-only `member` (no `budget.receipts.match`) gets no receipt-link projection on analytics transactions, in browser or native.
   - `member` gets `403` on `GET /api/budget/limits`; `GET /api/budget/analytics/inbox` stays `_OWNER_ONLY` (never fold inbox into `budget.view`); browser `pair-code` as `member` never issues a code on `owner`'s ledger.
7. **Ambiguity, cursor binding & revocation (`tests/test_authz.py`, `tests/test_budget_views.py`):**
   - Forced dual-target DB state (`member.budget_owner = True` plus foreign grant on `owner`) makes `resolve_budget_target` return `None` (`403 budget_forbidden` on reads and device exchange).
   - Pagination cursors minted for `owner` on `/api/budget/transactions` and `/api/budget/analytics/transactions` fail decryption/context check (`400`) when replayed by `member`.
   - Removing `budget.view` from `member` immediately blocks browser reads and narrows `member`'s `hdt1.` token so `NATIVE_READ_ALLOWED` returns `403 budget_forbidden` without revoking remaining `budget.receipts.add` access.

---

## 7. Rollout Plan, Migrations, Deploy Order, and Rollback

### Database Migrations

**None required (zero Alembic revisions).** `permission_grants`, `budget_receipt_device_tokens` (`owner`, `actor`, `issued_permissions`), `budget_receipts` (`submitted_by`), and `budget_analytics_audit` already have the exact columns, FKs, and indexes introduced by migration `0030_authorization_bridge` (`actor`, `issued_permissions`, `submitted_by`) and earlier revisions. The Alembic head stays at the current revision.

### PR Sequence and Deploy Order

1. **PR 1 — Hestia server & OpenAPI `0.84.0` (`hestia`):**
   - Flip `budget.view` and `budget.receipts.match` to `delegable` in `hestia/authz.py`; add `delegated_budget_permissions`.
   - Wire sole-target resolution, in-transaction `DeviceToken` re-checks, `(owner, actor)` cursor binding, `DisplayResolver(..., viewer=actor)`, and `connections` capability masking in `hestia/web.py`, `hestia/budget/api.py`, `hestia/budget/analytics_api.py`, `hestia/budget/views.py`, and `hestia/budget/store.py`.
   - Lift the 5 self-only guards in `receipt_store.py`, `receipt_transaction_search.py`, `receipt_bulk.py`, and `analytics_views.py`; reclassify `GET /api/budget/limits` to `_OWNER_ONLY`; wire native `actor`/`device_id` from the request keys, not `_principal()`; add human `actor` match audit and throttled `budget_delegated_read` audit.
   - Bump `CONTRACT_VERSION` to `"0.84.0"` in `hestia/api_contract.py`, regenerate `docs/api/openapi.json` and `ui/src/api/openapi.ts`, and land full positive/negative test coverage (`100%` line and branch gate).
2. **PR 2 — Hestia web UI (`hestia`):**
   - Send `X-Hestia-Contract-Version: 0.84.0` on `/api/me/capabilities` in `ui/src/main.ts` and `ui/src/budget/api.ts`; mount Budget when `own_budget?.can_view || delegated_budget?.can_view`.
   - Default to the full Budget view when both `delegated_budget.can_view` and `household_available` are true (with a switcher to the Household projection if retained).
   - Extend `budget.edit` UI gating in `ui/src/budget/budget.tsx` (currently applied only to schedule links, quarantine, and uncategorised rule creation at lines 856–866) across annotations, categories, rules, transfers, limits, and mortgages; hide owner-only panels (consent, connection controls, refresh, inbox, Gmail, device admin, payslips); wire `delegated_budget.permissions` into the Receipts tab.
   - *Deploy PR 1 + PR 2 to Hestia, then grant `budget.view` and `budget.receipts.match` to `member` via `ui/src/grant_editor.ts`.*
3. **PR 3a & PR 3b (in parity) — Vesta iOS (`vesta`) and Vesta Android (`vesta-android`):**
   - Sync `0.84.0` OpenAPI models; send `X-Hestia-Contract-Version: 0.84.0` on `/api/me/capabilities` and `/api/auth/features`.
   - Update `NativeBudgetGate` on both platforms to allow the native Budget surface when `(own_budget?.can_view || delegated_budget?.can_view)` and `"budget.view" in token.issued_permissions` (removing `token.owner == actor` while retaining `(origin, actor, owner_key)` keychain/keystore binding).
   - Enable native receipt candidate matching, transaction search, evidence attachment, and group detail when `"budget.receipts.match" in token.issued_permissions`.
   - Trigger a fresh `POST /api/auth/device-token` (without `prior_token`) plus best-effort self-revoke of the old `token_id` when live capabilities advertise device-eligible permissions missing from a cached token.

### Rollback Story

- **Vesta rollback / staggered client adoption:** Server changes are strictly additive and version-gated; older Vesta builds continue working with `delegated_receipts` before PR 3 ships, and updated Vesta builds degrade gracefully to `delegated_receipts` if `delegated_budget` is absent.
- **Hestia server rollback (to `0.83.0`):** Because zero Alembic migrations run, the `0.83.0` container boots directly against the live SQLite file. On `0.83.0`, `authz.effective_permissions` ignores `("member", "budget.view", "owner")` and `("member", "budget.receipts.match", "owner")` rows because those specs are `self_only` in `0.83.0` (preserving the stored grant rows unless edited while rolled back), and `DeviceTokenStore._inspect_token` automatically narrows `member`'s `hdt1.` token back to `budget.receipts.{add,view,edit}` without breaking receipt submission. `budget_delegated_read` rows in `budget_analytics_audit` are ignored by `0.83.0` inbox/audit queries.

---

## 8. Open Questions for the Owner

| # | Question | Recommended default |
|---|---|---|
| 1 | The owner asked for *full* access. Should `budget.edit` (categories, rules, annotations, transfer decisions, spending limits, mortgages, quarantine dismissal) also become `delegable`? | **Not in v1. Confirm with the owner before PR 1.** If the owner confirms that "full" includes editing, add a v1.1 PR that first adds `actor` attribution to `BudgetAnalyticsStore` writes and previews, then flips `budget.edit`. Full ledger read + receipt matching covers web and Vesta (`budget.edit` is not device-eligible). Revisit later (or split a narrower `budget.classify` permission) once `BudgetAnalyticsStore` attributes `actor` on writes and previews. |
| 2 | Should `member` be allowed to trigger manual bank sync (`POST /api/budget/refresh`) on an existing connection? | **No — keep `refresh` owner-only.** Background polling keeps balances/transactions current without exposing shared ASPSP rate-limit budgets (`BudgetRequestLimit`) to delegates. |
| 3 | When `member` holds both `budget.view` and `household.view`, how should the web UI behave? | **Open the full Budget view by default** with an optional toggle to the Household summary while `household_available` is true; uncheck `household.view` on `member` after UAT if the aliased view is no longer needed. |
| 4 | Should `owner`'s browser device table (`POST /api/budget/receipts/device-token/list`) show `actor` alongside `device_name`? | **Yes (negotiated at `0.84.0`).** `DeviceTokenStore.list_tokens` already lists all active tokens on `owner`'s ledger; showing `actor` (`owner` vs `member`) avoids guesswork when revoking a phone. |
| 5 | Should widening an existing `receipts`-only Vesta token to include `budget.view` raise the one-time new-device inbox alert for `owner`? | **Yes.** Keep `prior_token` rotation strictly non-widening and perform a fresh `POST /api/auth/device-token` exchange on capability expansion so `owner` receives one audit/inbox notice when a device gains full-ledger read scope. |

---

## Amendment v1.1: Delegated `budget.edit` (#432, contract 0.95.0)

The owner answered open question 1 with "include editing". This section supersedes the statements above that keep `budget.edit` self-only.

- **Grant:** `budget.edit` is `delegable` and device-eligible. It implies `budget.view` through the catalog closure, so revoking only the `budget.view` row of an editor changes nothing; revoke `budget.edit` too.
- **Negotiation:** Below 0.95.0, capabilities, features and device exchange keep their previous projection and no token, the owner's own included, carries `budget.edit`. From 0.95.0, `delegated_budget.can_edit` and the `budget_native_edit` feature appear. Rotation never widens: a token issued without `budget.edit`, or one from before stored scopes, needs a fresh exchange.
- **Routes:** The 19 `budget.edit` analytics writes open to a delegate and to a native token. `inbox-mark` and every other owner-only, device-admin, payslip, consent and user-admin route stay closed. A browser write still needs the session cookie and exact `Origin`; only a verified device on one of the 19 routes skips them.
- **Delegated browser writes:** A delegate's cookie write must send `X-Hestia-Contract-Version` 0.95.0 or later (otherwise 400 `budget_analytics_contract_version_invalid`) from a session that carries a session id, so logout can revoke it (otherwise 401 `budget_browser_session_upgrade_required`). An exchange from a session without a session id never issues `budget.edit`. The owner's browser writes are unchanged.
- **Re-check under the write lock:** Each write binds its caller (`BudgetAnalyticsStore.bind_writer`). After `BEGIN IMMEDIATE` it checks the credential again (session expiry, logout, generation, session phase; or device revocation, expiry and current HMAC), the policy phase, the exact bound owner, and `budget.view` plus `budget.edit`. Anything withdrawn after ingress changes nothing.
- **Attribution:** A delegated or native write adds one owner-private `budget_delegated_write` audit row in the same transaction, naming the actor, the operation, the device if any, and the changed subjects (for a translation, its key and language, never its text). The owner's own browser writes are unchanged.
- **Previews:** A rule preview made by a delegate can be saved only by that delegate, and the owner's only by the owner; any other caller gets 404.
- **Dormant grants:** Migration 0049 deletes foreign `budget.edit` rows, which had no effect before 0.95.0 and would otherwise gain it on upgrade. Grant `budget.edit` to the member after the upgrade.
- **Rollback:** Downgrade the database to the older server's Alembic head first; the downgrade of 0049 restores no grant. An older server ignores the delegated `budget.edit` grant rows and refuses `budget.edit` from tokens, because the permission is neither delegable nor device-eligible there.
