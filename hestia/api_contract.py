"""The hestia public API contract — the SINGLE SOURCE OF TRUTH for the request/response shapes that
external clients consume (today the vanilla-TS web UI; next the native iOS app "Vesta").

Pydantic v2 models here generate ``docs/api/openapi.json`` (OpenAPI 3.1), from which typed clients are
code-generated downstream (Swift for Vesta; TypeScript / optional Zod for the web UI). Regenerate the
checked-in artifact after changing any model::

    python -m hestia.api_contract        # rewrites docs/api/openapi.json

``tests/test_api_contract.py`` fails the build if the checked-in file drifts from the models, and pins
each *request* model to the authoritative runtime validator so the contract cannot misdescribe behaviour.

SCOPE: this is the public WIRE contract only. It does NOT replace the authoritative validators
(``web._validate_control_payload``, ``automations.Rule.from_dict``) — those remain the source of truth
for *behaviour*; the models here describe the *shape* and are kept honest by the binding tests.

This first slice covers the ``POST /api/control`` command (request + response). Read shapes
(discovery / device / live events) and other endpoints land in follow-up slices.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, RootModel, TypeAdapter, ValidationError, WrapValidator, model_validator
from pydantic.json_schema import models_json_schema

from .budget.gmail_store import PARSE_FAILED_REASONS
from .budget.i18n import LANGUAGES, validate_languages
from .budget.loan_references import MAX_MATCH_REFERENCES
from .db import PAYSLIP_COMPONENT_CODES

# The contract's own version, independent of the app release — bumped when the wire shape changes.
# 0.2.0: + GET/POST /api/whole-home — a dedicated admin surface for the per-device opt-out of the
#        house-wide scene sweeps, kept OFF DeviceInfo so the device snapshot stays wire-stable for
#        pinned native clients (additive: new paths/schemas only; DeviceInfo/NameRequest unchanged).
# 0.3.0: /api/whole-home grows per-GANG opt-outs — WholeHomeConfig.excluded_endpoints +
#        WholeHomeRequest.ep (still confined to the whole-home surface; DeviceInfo untouched).
# 0.4.0: response schemas become TOLERANT READERS (additionalProperties:false stripped from every
#        non-request-only schema in the emitted doc) — so a client built from this contract never
#        breaks on a future additive response field. Wire DATA unchanged; requests stay strict.
# 0.5.0: automation grammar grows two additive options — a `motion` state field (PIR triggers) and an
#        optional `endpoint` (1|2) on a state predicate/trigger to target ONE gang of a multi-gang
#        switch. Confined to the Rule/Trigger/StatePredicate/RuleVocab schemas (automations surface);
#        no control/device shape changes, and the iOS client doesn't consume automations.
# 0.6.0: Globals (+ the `globals` SSE patch) grow two additive READ-ONLY fields — `outdoor_temp_ts`
#        (ISO ts of the last outdoor sample) and `outdoor_battery_ok` — for the dashboard freshness /
#        low-battery badge. Additive response/event fields only; tolerant readers (0.4.0) keep pinned
#        clients safe, and no request/control shape changes.
# 0.7.0: Globals (+ SSE patch) grow one more additive READ-ONLY field — `crib_temp_ts` — extending the
#        freshness badge to the baby-monitor temperature (the same "N ago" as outdoor). Still additive /
#        tolerant-reader-safe; no request/control changes. (`outdoor_battery_ok` is now opt-in via
#        HESTIA_RTL433_BATTERY_WARN, so it reads null by default — a behaviour/default change, not a wire change.)
# 0.8.0: SceneRequest grows the additive `blinds_set` op + an optional `value` (0-100 %) — the whole-home
#        blind-position slider (set every blind to a chosen position, not just the up/down extremes). A
#        request-only change; old clients simply never send the new op/field, so it is backward-compatible.
# 0.9.0: SceneRequest.value for `blinds_set` is now a WIRE `cover` position 0-99 (was 0-100 %) — the UI's
#        perceptual blind-scale curve (non-linear, to match how venetian blinds open) moved client-side, so
#        the slider speaks raw wire and the backend just clamps. Request-only; only this web UI sends
#        `blinds_set` (no native client does), so the tightened bound + changed unit is safe.
# 0.10.0: local calendar read/write surface, with optimistic revisions and sync health.
# 0.11.0: portable calendar content preserves unspecified end times.
# 0.12.0: calendar creates require a durable per-draft idempotency key.
# 0.13.0: private owner-scoped stored budget reads and versioned local controls.
# 0.14.0: safe account display metadata, separate from currencies observed in API balances.
# 0.15.0: durable owner refresh jobs, per-connection background opt-in and attention state.
# 0.16.0: browser-bound production bank consent, renewal and durable managed credentials.
# 0.17.0: owner-private budget reports, classifications, rule previews and transfer decisions.
# 0.18.0: owner-private read-only recurring-charge hints under /api/budget/analytics/recurring.
# 0.19.0: owner-private persisted monthly category spending limits (migration 0017).
# 0.20.0: owner-private persisted mortgage reminder schedules and payment marks (migration 0018, evaluation-only).
# 0.21.0: read-only bank consent renewal reminder evaluation (GET /api/budget/consent/renewal-reminders, zero migration).
# 0.22.0: read-only bank consent reconciliation classification (GET /api/budget/consent/reconcile, zero migration).
# 0.23.0: owner-private live active alerts inbox and durable anti-ABA read markers (migration 0019,
#         GET /api/budget/analytics/inbox, POST /api/budget/analytics/inbox-mark).
# 0.24.0: additive live owner-known `ref` on GET /api/budget/analytics/inbox items (zero migration;
#         subject_id remains the durable read-marker key).
# 0.25.0: read-only quarantine inspection (GET /api/budget/analytics/quarantine, zero migration;
#         exact counts + bounded safe ref/date/status/reason details without descriptions or amounts).
# 0.26.0: read-only upcoming commitments forecast (GET /api/budget/analytics/forecast, zero migration).
# 0.27.0: read-only owner-private monthly budget dashboard (GET /api/budget/analytics/monthly-budget, zero migration).
# 0.28.0: additive optional income window on monthly-budget configuration (zero migration).
# 0.29.0: read-only owner-private monthly budget charts (GET /api/budget/analytics/monthly-budget/charts, zero migration).
# 0.30.0: batch rule preview and save (POST /api/budget/analytics/rule-batch-preview and rule-batch-save,
#         zero migration).
# 0.31.0: additive forecast source category_baseline and confidence estimated
#         (HESTIA_BUDGET_FORECAST_CONFIG, zero migration).
# 0.32.0: additive coverage.pending_row_keys / pending_row_keys_truncated and POST
#         transactions-by-keys endpoint (zero migration).
# 0.33.0: a category-baseline conflict skips only that category and lists it on
#         summary.baseline_conflicts (optional, zero migration). Not strictly additive:
#         budget_forecast_config_conflict (0.31–0.32) is withdrawn; a conflict is HTTP 200.
# 0.34.0: additive category parent_id (migration 0020). List rows include parent_id. Create and update
#         accept an optional parent_id: omit it on update to leave the parent, send null to detach.
# 0.35.0: additive one-off label on a budget annotation (migration 0021, down_revision 0020).
#         Charts and category summaries can report that label as its own entry.
# 0.36.0: default-off owner-private paste receipts and informational bank links (migration 0022,
#         down_revision 0021).
# 0.37.0: additive household read API (GET /api/budget/household/*, migration 0023,
#         down_revision 0022). Owner routes stay admin. The one-off label is not on this API.
# 0.38.0: counterparty-account rules store keyed digests and masked display values (zero migration).
#         Optional inactive_reason on a rule when that key is missing or rotated (additive).
# 0.39.0: receipts device tokens and one-time pairing codes (migration 0025, down_revision 0024),
#         plus optional parse-text source_kind.
# 0.40.0: separate Gmail receipt grant, status, sync and revocation (migration 0024).
# Documentation-only follow-up to 0.40.0: clarify the #262 budget browser-session requirement and the
# receipts device-token exception. No schema or wire change.
# 0.41.0: persistent root-category hues and explicit even re-spreading (migration 0026, down_revision 0025).

# 0.42.0: queue Gmail syncs and expose manual-forward review metadata (migration 0027, down_revision 0026).
# 0.44.0: password-based receipt device login, pairing-code cancellation, and owner device alerts (migration 0028, down_revision 0027).
# 0.45.0: ordered per-user budget display languages, category and one-off label translations
#         (migration 0029, down_revision 0028), resolved display fields and admin bulk import.
# 0.46.0: additive 409 device_token_limit_reached response for new password-login device names at the active cap.
# 0.47.0: additive parse_failed_reasons on BudgetReceiptGmailStatus and retry_parse_failed on BudgetReceiptGmailSyncRequest (zero migration).
# 0.48.0: read-only bounded expansion of recurring calendar events into concrete instances.
# 0.49.0: per-card credit_limit ({amount, currency}) control on accounts + additive card_debt on monthly budget (legacy card_exposure kept at 0.47.0 shape for Vesta).
# 0.50.0: additive authorization capabilities, public feature detection, and per-operation catalog requirements.
# 0.51.0: optional/nullable lines and optional raw_shop_name/raw_nip on BudgetReceiptConfirmRequest to keep stored values unchanged.
# 0.52.0: gateway payment evidence — receipt gateway/status/fee/payee_host/evidence fields, payment_evidence on detail, and the evidence list filter.
# 0.54.0: origin-bound QR login, native device exchange/budget reads, delegated receipts, and grant editing.
# 0.55.0: additive match_strength ("nip" | "distinctive" | "generic" | "none") on BudgetReceiptCandidate.
# 0.56.0: Gmail PDF no-text and multiple-document parse diagnostics.
# 0.57.0: ID-first matching ("id" strength), receipt card_last4, and no_bank_data period signal.
# 0.58.0: additive owner-private
#         appointment_slot & appointment_attention items on BudgetAnalyticsInbox.
# 0.59.0: group-linked receipt summaries and owner-private receipt group detail.
# 0.60.0: additive receipt link summary on analytics transactions and linked_transaction summary on receipt lists.
# 0.61.0: additive OCR issuer display name on receipt list, search and detail.
# 0.62.0: additive crib_humidity (display-only %RH) and crib_battery_ok (opt-in 433 low-battery flag) on
#         Globals and GlobalsPatch, negotiated via X-Hestia-Contract-Version (and contract_version query on SSE).
# 0.63.0: owner dismissal of offline import quarantine items and batches, with import_key and unresolved_count.
# 0.64.0: opt-in mortgage payment references and forecast matching audit (migration 0036).
# 0.65.0: optional multi-status filter on receipt lists (zero migration).
# 0.66.0: Gmail worker_crash and discovery_pdf_too_large parse diagnostics.
# 0.67.0: owner-private receipt transaction search and a manual selection on receipt confirmation.
# 0.68.0: late invoice-ID matches and unambiguous card round-up matches on receipts.
# 0.69.0: receipt evidence suggestions and owner-confirmed attachment.
# 0.70.0: opt-in one-to-one receipt FX candidates and accepted FX link evidence.
# 0.71.0: receipt device transaction search and manual linking.
# 0.72.0: opt-in groups of uncategorised transactions with category suggestions.
# 0.73.0: bounded owner-private preview for explicit bulk receipt matching and corrected device-token docs.
# 0.74.0: owner-scoped receipt device evidence suggestions and attachment.
# 0.75.0: opt-in weak similar-amount receipt candidates with signed PLN differences.
# 0.76.0: receipt transaction picker date ordering, signed day deltas and optional linked rows.
# 0.77.0: PLN transaction search and manual linking for foreign-currency receipts.
# 0.78.0: opt-in schedule coverage reasons and masked reference hashes on forecast rows.
# 0.79.0: optional review reason in Gmail-forward receipt details (migration 0039).
# 0.80.0: reporting dates and linked-payment evidence for Month Budget pace.
# 0.81.0: opt-in, read-only receipt group detail for scoped device tokens.
# 0.82.0: opt-in masked account_label on receipt bank-transaction candidates.
# 0.83.0: default-off, owner-only payslip text intake, confirm, list, detail and delete (new paths only).
# 0.84.0: logout revokes the presented per-session ids (jti) and adds an additive 503 logout_unavailable.
# 0.85.0: owner-picked payslip links to a salary credit: link-candidates, link and unlink, plus the
#         linked transaction reference on payslip details (new paths and one optional field).
# 0.86.0: default-off, owner-only payslip PDF intake through the isolated parser sidecar (new path only).
# 0.87.0: delegated full budget reads and receipt matching (#413): negotiated delegated_budget capability,
#         budget_delegated_read feature and device-list actor; delegated status reads omit request_limits,
#         unnegotiated delegated_receipts and device exchange keep their pre-0.87.0 projection; no migration.
# 0.88.0: auto_paid_months on mortgage schedules from linked bank evidence.
# 0.89.0: expected previous-month rent covers mortgage pass-through until actual rent is booked.
# 0.90.0: away-alarm backend — presence, mode, settings, events/ack, SSE type=alarm (migration 0044).
# 0.91.0: alarm push registration and removal (migration 0045).
# 0.92.0: opt-in masked payment_summary on browser receipt group detail when budget.view and
#         budget.receipts.match hold. Device group detail keeps linked_transaction and re-checks
#         the bound device credential. No migration.
# 0.93.0: remote MCP connector consent and administration endpoints under /api/mcp-oauth/ (new paths
#         only, default off behind HESTIA_MCP_ENABLED; migration 0047).
# 0.94.0: manager presence-device list and unenroll (GET /api/alarm/devices, POST
#         /api/alarm/devices/unenroll) and the negotiated silent_device_threshold_s alarm setting
#         (migration 0048).
# 0.95.0: delegated budget.edit (#432): can_edit on the negotiated delegated_budget capability, the
#         budget_native_edit feature, and device exchange may issue budget.edit. Older versions keep
#         budget.edit self-only, and a delegate's browser writes must negotiate it (migration 0049 removes
#         dormant foreign budget.edit grants).
# 0.96.0: auto_idle_reason on the alarm status, presence_kept on the device revoke result, and the
#         alarm_auto_idle audit action with its alarm_push delivery row (negotiated; an older version sees
#         none of them). No migration.
# 0.97.0: optional allow_receipts when registering an MCP connector client (#468): only such a client may
#         be granted the hestia.receipts.write scope (migration 0051).
# 0.98.0: optional linked_transaction in the negotiated payslip list (#372). No migration.
# 0.99.0: one reporting phone per person (#476): a presence opt-in replaces the person's other reporting
#         phone, whose reports then get the negotiated 403 alarm_presence_replaced (migration 0052).
# 0.100.0: several reporting phones per person again (#476 lifted): a presence opt-in no longer replaces
#          anything; a phone replaced under 0.99.0 is still told so (migration 0053).
# 0.101.0: DELETE /api/alarm/presence (#483): a phone gives up only its own presence reporting. No migration.
# 0.102.0: optional registration_id on the alarm push registration (#485), echoed in every alert sent to it and
#          accepted by its DELETE (migration 0054).
# 0.103.0: POST /api/alarm/events/ack-all (#489) acknowledges fired events through a seen fire, and event pages
#          include fire_at. No migration.
# 0.104.0: a member who dropped out of the presence count keeps Auto mode from arming (#525): uncounted_members and
#          the member_not_counted idle reason on the alarm status, POST /api/alarm/members/leave-out, and the
#          alarm_member_left_out and alarm_member_restored audit actions (negotiated; migration 0055). Also the
#          alarm_member_uncounted action, the delivery rows of three new push notices (negotiated), and the cause
#          of each alarm_device_unenrolled row in its result.
# 0.105.0: GET/POST /api/inactive-devices (#539): a device or the air conditioning marked as inactive is left out of
#          /api/discovery, whose shape stays. No migration.
ALARM_SSE_VERSION = (0, 90, 0)
ALARM_PRESENCE_VERSION = (0, 90, 0)
ALARM_PUSH_VERSION = (0, 91, 0)
ALARM_DEVICES_VERSION_LABEL = "0.94.0"
ALARM_DEVICES_VERSION = tuple(int(part) for part in ALARM_DEVICES_VERSION_LABEL.split("."))
_ALARM_SILENT_NOTE = (
    f" From {ALARM_DEVICES_VERSION_LABEL}, silent_device_threshold_s is negotiated with "
    "X-Hestia-Contract-Version."
)
ALARM_IDLE_VERSION_LABEL = "0.96.0"
ALARM_IDLE_VERSION = tuple(int(part) for part in ALARM_IDLE_VERSION_LABEL.split("."))
_ALARM_IDLE_NOTE = (
    f" From {ALARM_IDLE_VERSION_LABEL}, auto_idle_reason is negotiated with X-Hestia-Contract-Version."
)
_AUDIT_IDLE_NOTE = (
    f" The alarm_auto_idle action, and an alarm_push action with the target auto_idle, are sent only when "
    f"X-Hestia-Contract-Version is {ALARM_IDLE_VERSION_LABEL} or later."
)
ALARM_MEMBERS_VERSION_LABEL = "0.104.0"
ALARM_MEMBERS_VERSION = tuple(int(part) for part in ALARM_MEMBERS_VERSION_LABEL.split("."))
_ALARM_MEMBERS_NOTE = (
    f" From {ALARM_MEMBERS_VERSION_LABEL}, uncounted_members and the member_not_counted value of auto_idle_reason "
    "are negotiated the same way; an older version reads location_unknown instead."
)
_AUDIT_MEMBERS_NOTE = (
    " The alarm_member_uncounted, alarm_member_left_out and alarm_member_restored actions, and an alarm_push action "
    "with the target member_missing, auto_blocked or auto_stale, are sent only from "
    f"{ALARM_MEMBERS_VERSION_LABEL}. The result of alarm_device_unenrolled is withdrawn (by the phone itself), removed "
    "(by a manager) or revoked (its credential or its member's access ended); it is null in older rows."
)
ALARM_CREDENTIAL_VERSION_LABEL = "0.107.0"
ALARM_CREDENTIAL_VERSION = tuple(int(part) for part in ALARM_CREDENTIAL_VERSION_LABEL.split("."))
_AUDIT_CREDENTIAL_NOTE = (
    f" An alarm_push action with the target credential_ending is sent only from {ALARM_CREDENTIAL_VERSION_LABEL}."
)
_DEVICE_ENDED_NOTE = " From 0.136.0, ended says whether the token's time is over."
_DEVICE_LIST_NOTE = " Another member's device that has only presence.report is not listed."
_DEVICE_REVOKE_NOTE = (
    " Another member's device that reports presence for the alarm is always cut off from the budget, but it leaves "
    "the presence quorum only if the caller is an alarm manager (alarm.control and account administration). "
    f"From {ALARM_IDLE_VERSION_LABEL}, X-Hestia-Contract-Version adds presence_kept, which tells the two apart."
)
DELEGATED_BUDGET_VERSION = (0, 87, 0)
DELEGATED_EDIT_VERSION = (0, 95, 0)
RECEIPT_CANDIDATE_ACCOUNT_LABEL_VERSION = (0, 82, 0)
RECEIPT_DEVICE_TRANSACTION_SEARCH_VERSION = (0, 71, 0)
RECEIPT_DEVICE_EVIDENCE_VERSION = (0, 74, 0)
RECEIPT_DEVICE_GROUP_DETAIL_VERSION = (0, 81, 0)
GROUP_PAYMENT_SUMMARY_VERSION_LABEL = "0.92.0"
GROUP_PAYMENT_SUMMARY_VERSION = tuple(int(part) for part in GROUP_PAYMENT_SUMMARY_VERSION_LABEL.split("."))
_GROUP_PAYMENT_SUMMARY_NOTE = (
    f" From {GROUP_PAYMENT_SUMMARY_VERSION_LABEL}, payment_summary is the masked booked payment "
    "when budget.view and budget.receipts.match still hold."
)
MCP_CONNECTOR_VERSION_LABEL = "0.93.0"
MCP_RECEIPTS_VERSION_LABEL = "0.97.0"
MCP_RECEIPTS_VERSION = tuple(int(part) for part in MCP_RECEIPTS_VERSION_LABEL.split("."))
_ANALYTICS_EDIT_ACCESS = (
    "Requires budget.view and budget.edit on the ledger. The owner uses the browser cookie and configured HTTPS Origin. "
    "From 0.95.0, so may a delegate, who must send X-Hestia-Contract-Version 0.95.0 or later (otherwise 400 "
    "budget_analytics_contract_version_invalid) from a session that logout can revoke (otherwise 401 "
    "budget_browser_session_upgrade_required); and a modern device token that carries budget.edit needs no cookie or "
    "Origin."
)
_ANALYTICS_EDIT_VERSION_NOTE = " A delegate's browser must send 0.95.0 or later; other callers may omit it."
_DELEGATED_EDIT_NOTES = {
    "devices": " From 0.95.0, a modern device token with budget.edit can also use POST on the analytics edit routes "
               "(every analytics write except inbox-mark and transactions-by-keys).",
    "capabilities": " From 0.95.0, delegated_budget adds can_edit and may list budget.edit.",
    "features": " Request budget_native_edit from 0.95.0 with the same negotiation.",
    "exchange": " Only from 0.95.0 may a token, the owner's own included, carry budget.edit.",
}
DELEGATED_EDIT_VERSION_LABEL = ".".join(str(part) for part in DELEGATED_EDIT_VERSION)
PAYSLIP_LIST_LINK_VERSION_LABEL = "0.98.0"
PRESENCE_REPLACED_VERSION_LABEL = "0.99.0"
PRESENCE_REPLACED_VERSION = tuple(int(part) for part in PRESENCE_REPLACED_VERSION_LABEL.split("."))
PAYSLIP_LIST_LINK_VERSION = tuple(int(part) for part in PAYSLIP_LIST_LINK_VERSION_LABEL.split("."))
SEVERAL_REPORTERS_VERSION_LABEL = "0.100.0"
PRESENCE_WITHDRAW_VERSION_LABEL = "0.101.0"
PRESENCE_WITHDRAW_VERSION = tuple(int(part) for part in PRESENCE_WITHDRAW_VERSION_LABEL.split("."))
PUSH_REGISTRATION_VERSION_LABEL = "0.102.0"
PUSH_REGISTRATION_VERSION = tuple(int(part) for part in PUSH_REGISTRATION_VERSION_LABEL.split("."))
ALARM_ACK_ALL_VERSION_LABEL = "0.103.0"
ALARM_ACK_ALL_VERSION = tuple(int(part) for part in ALARM_ACK_ALL_VERSION_LABEL.split("."))
INACTIVE_DEVICES_VERSION_LABEL = "0.105.0"
# 0.106.0: presence history (#543): GET /api/alarm/presence/history, and PUT and DELETE on its /consent
#          (migration 0056).
PRESENCE_HISTORY_VERSION_LABEL = "0.106.0"
PRESENCE_HISTORY_VERSION = tuple(int(part) for part in PRESENCE_HISTORY_VERSION_LABEL.split("."))
# 0.107.0: credential_ends_at and credential_ending on the presence devices (#541), and the alarm_push delivery row of
#          the warning that a phone must be paired again (negotiated). No migration.
# 0.108.0: optional klima.aliases on GET /api/inactive-devices (#574), negotiated via X-Hestia-Contract-Version
#          when HESTIA_KLIMA_IR_ALIASES is configured. No migration.
INACTIVE_KLIMA_ALIASES_VERSION_LABEL = "0.108.0"
INACTIVE_KLIMA_ALIASES_VERSION = tuple(int(part) for part in INACTIVE_KLIMA_ALIASES_VERSION_LABEL.split("."))
_INACTIVE_ALIASES_NOTE = (
    f" From {INACTIVE_KLIMA_ALIASES_VERSION_LABEL}, X-Hestia-Contract-Version adds klima.aliases "
    "when HESTIA_KLIMA_IR_ALIASES is configured."
)
# 0.109.0: GET /api/budget/analytics/money (#559): balances, card debt and incomes by account. No migration.
MONEY_VERSION_LABEL = "0.109.0"
# 0.110.0: whose account it is (#563): POST /api/budget/account-holder, ``holder`` on the accounts,
#          ``holder`` and ``holders`` on the money overview. No migration.
ACCOUNT_HOLDER_VERSION_LABEL = "0.110.0"
ACCOUNT_HOLDER_VERSION = tuple(int(part) for part in ACCOUNT_HOLDER_VERSION_LABEL.split("."))
# 0.111.0: ``forecast`` on the current month's budget (#561): one month-end forecast for every client, with the
#          amount that can go to savings. Negotiated via X-Hestia-Contract-Version. No migration.
MONTH_FORECAST_VERSION_LABEL = "0.111.0"
MONTH_FORECAST_VERSION = tuple(int(part) for part in MONTH_FORECAST_VERSION_LABEL.split("."))
# 0.112.0: optional allow_automations when registering an MCP connector client (#603): only such a client may be
#          granted the hestia.automations.write scope. No migration.
MCP_AUTOMATIONS_VERSION_LABEL = "0.112.0"
MCP_AUTOMATIONS_VERSION = tuple(int(part) for part in MCP_AUTOMATIONS_VERSION_LABEL.split("."))
# 0.113.0: ``month_result`` and ``savings_transfers`` on the monthly budget of the owner and the household (#560),
#          negotiated via X-Hestia-Contract-Version, and POST /api/budget/analytics/month-settled (migration 0061).
MONTH_RESULT_VERSION_LABEL = "0.113.0"
MONTH_RESULT_VERSION = tuple(int(part) for part in MONTH_RESULT_VERSION_LABEL.split("."))
# 0.114.0: optional ``counterparty`` and ``title`` on the suggested transactions of a receipt (#568), negotiated via
#          X-Hestia-Contract-Version. No migration.
RECEIPT_CANDIDATE_TEXT_VERSION_LABEL = "0.114.0"
RECEIPT_CANDIDATE_TEXT_VERSION = tuple(int(part) for part in RECEIPT_CANDIDATE_TEXT_VERSION_LABEL.split("."))
# 0.115.0: POST /api/auth/device-token also accepts an ended or revoked prior_token. It says which phone is asking, so a
#          phone that was taken out of the alarm can't come back by itself (#606). GET /api/auth/features adds
#          device_token_renewal. Negotiated. No migration.
PHONE_RENEWAL_VERSION_LABEL = "0.115.0"
PHONE_RENEWAL_VERSION = tuple(int(part) for part in PHONE_RENEWAL_VERSION_LABEL.split("."))
# 0.116.0: the month that an income counts towards (#562): ``budget_period`` on the annotation, ``counts_towards`` on
#          the transactions and ``income_suggestions`` on the monthly budget, negotiated via X-Hestia-Contract-Version
#          (migration 0062).
INCOME_MONTH_VERSION_LABEL = "0.116.0"
INCOME_MONTH_VERSION = tuple(int(part) for part in INCOME_MONTH_VERSION_LABEL.split("."))
# 0.117.0: a household member connects their own assistant (#557). With mcp.connect the client endpoints also answer a
#          person who isn't a user administrator, for their own clients only, and a client has an ``owner``.
#          (Migration 0063.)
MCP_MEMBERS_VERSION_LABEL = "0.117.0"
MCP_MEMBERS_VERSION = tuple(int(part) for part in MCP_MEMBERS_VERSION_LABEL.split("."))
# 0.119.0: GET /api/budget/analytics/money-flow (#563): where the money of each account came from and went in a month.
#          No migration.
MONEY_FLOW_VERSION_LABEL = "0.119.0"
# 0.121.0: ``receipt_link_check_failing`` on the owner's bank connections (#620), negotiated via
#          X-Hestia-Contract-Version. No migration.
RECEIPT_LINK_CHECK_VERSION_LABEL = "0.121.0"
RECEIPT_LINK_CHECK_VERSION = tuple(int(part) for part in RECEIPT_LINK_CHECK_VERSION_LABEL.split("."))
# 0.123.0: ``version`` on the automations of GET /api/automations and on a saved one, negotiated via X-Hestia-Contract-Version, and an
#          optional ``expected_version`` when a rule is saved or deleted: 409 if it has changed since (#637).
#          No migration.
AUTOMATION_VERSION_VERSION_LABEL = "0.123.0"
AUTOMATION_VERSION_VERSION = tuple(int(part) for part in AUTOMATION_VERSION_VERSION_LABEL.split("."))
# 0.125.0: GET/POST /api/assistant-devices (#597): the devices that an administrator allows assistants to control.
#          Optional allow_devices when registering an MCP connector client: only such a client may be granted
#          hestia.devices.write. No migration.
ASSISTANT_DEVICES_VERSION_LABEL = "0.125.0"
ASSISTANT_DEVICES_VERSION = tuple(int(part) for part in ASSISTANT_DEVICES_VERSION_LABEL.split("."))
# 0.126.0: retrying a lost renewal answer for an ended device token rotates its unused successor in place (#643), and
#          an ended presence-only phone calling without presence_opt_in drops its enrollment before 403.
#          GET /api/auth/features adds device_token_renewal_retry. Negotiated. (Migration 0064.)
PHONE_RENEWAL_RETRY_VERSION_LABEL = "0.126.0"
PHONE_RENEWAL_RETRY_VERSION = tuple(int(part) for part in PHONE_RENEWAL_RETRY_VERSION_LABEL.split("."))
# 0.127.0: optional ``row_keys`` when listing receipts (#578): only those linked to these bank entries. Needs
#          budget.receipts.match. Negotiated via X-Hestia-Contract-Version. No migration.
RECEIPTS_BY_ROW_KEYS_VERSION_LABEL = "0.127.0"
RECEIPTS_BY_ROW_KEYS_VERSION = tuple(int(part) for part in RECEIPTS_BY_ROW_KEYS_VERSION_LABEL.split("."))
# 0.128.0: members without system.manage_users may read their own phones from GET /api/alarm/devices (#555).
#          GET /api/me/capabilities adds alarm_own_devices. Negotiated. No migration.
ALARM_OWN_DEVICES_VERSION_LABEL = "0.128.0"
ALARM_OWN_DEVICES_VERSION = tuple(int(part) for part in ALARM_OWN_DEVICES_VERSION_LABEL.split("."))
# 0.129.0: rotating a live device token with a native session starts its 180-day hard limit anew (#552).
#          GET /api/auth/features adds device_token_hard_ttl_renewal. Negotiated. No migration.
CREDENTIAL_RENEW_LIMIT_VERSION_LABEL = "0.129.0"
CREDENTIAL_RENEW_LIMIT_VERSION = tuple(int(part) for part in CREDENTIAL_RENEW_LIMIT_VERSION_LABEL.split("."))
# 0.130.0: ``closed`` on the bank accounts (#634): an account that no longer exists at the bank. Negotiated. No migration.
ACCOUNT_CLOSED_VERSION_LABEL = "0.130.0"
ACCOUNT_CLOSED_VERSION = tuple(int(part) for part in ACCOUNT_CLOSED_VERSION_LABEL.split("."))
# 0.131.0: ``date_assumed`` on a receipt detail (including parse-text's draft) when no date could be read and today's
#          date in Warsaw was filled in (#565). Negotiated via X-Hestia-Contract-Version. (Migration 0065.)
RECEIPT_DATE_ASSUMED_VERSION_LABEL = "0.131.0"
RECEIPT_DATE_ASSUMED_VERSION = tuple(int(part) for part in RECEIPT_DATE_ASSUMED_VERSION_LABEL.split("."))
# 0.132.0: ``multi_channel`` on switch-capable targets of GET/POST /api/assistant-devices (#597), negotiated via
#          X-Hestia-Contract-Version. No migration.
ASSISTANT_MULTI_CHANNEL_VERSION_LABEL = "0.132.0"
ASSISTANT_MULTI_CHANNEL_VERSION = tuple(int(part) for part in ASSISTANT_MULTI_CHANNEL_VERSION_LABEL.split("."))
# 0.133.0: POST /api/auth/device-token issues, rotates, and renews self-bound presence.report-only tokens for accounts
#          without a budget target (including when budget or receipt HTTP support is disabled), negotiated via
#          X-Hestia-Contract-Version. GET /api/auth/features adds device_token_presence_only. No migration.
PRESENCE_ONLY_EXCHANGE_VERSION_LABEL = "0.133.0"
PRESENCE_ONLY_EXCHANGE_VERSION = tuple(int(part) for part in PRESENCE_ONLY_EXCHANGE_VERSION_LABEL.split("."))
# 0.134.0: optional ``allow_devices_with_budget`` on POST /api/mcp-oauth/clients (#715): explicit administrator
#          opt-in allowing ``allow_devices`` together with budget and receipt scopes. Requires ``allow_devices``;
#          refused for members and earlier contract versions. No migration.
MCP_COMBINED_CLIENT_VERSION_LABEL = "0.134.0"
MCP_COMBINED_CLIENT_VERSION = tuple(int(part) for part in MCP_COMBINED_CLIENT_VERSION_LABEL.split("."))
# 0.135.0: optional ``expected_settled`` on POST /api/budget/analytics/month-settled (#639): optimistic concurrency
#          check on the settled mark the person saw (null means none). Returns 409 budget_analytics_conflict if the
#          stored mark differs. Negotiated via X-Hestia-Contract-Version. No migration.
MONTH_SETTLED_EXPECTED_VERSION_LABEL = "0.135.0"
MONTH_SETTLED_EXPECTED_VERSION = tuple(int(part) for part in MONTH_SETTLED_EXPECTED_VERSION_LABEL.split("."))
# 0.136.0: ``ended`` on POST /api/budget/receipts/device-token/list (#736): the token's time is over. Negotiated via
#          X-Hestia-Contract-Version. No migration.
DEVICE_ENDED_VERSION_LABEL = "0.136.0"
DEVICE_ENDED_VERSION = tuple(int(part) for part in DEVICE_ENDED_VERSION_LABEL.split("."))
# 0.137.0: whole-household presence automation trigger (``occupied``, ``empty``, ``any`` + ``time_window``) and
#          condition (``occupied``, ``empty``) from stored phone reports (#747); requires ``alarm.view`` to read,
#          write, delete, or view audit rows of such rules. No migration.
HOUSEHOLD_RULES_VERSION_LABEL = "0.137.0"
HOUSEHOLD_RULES_VERSION = tuple(int(part) for part in HOUSEHOLD_RULES_VERSION_LABEL.split("."))
# 0.138.0: ``in_transit`` on GET /api/budget/analytics/money and on forecast.savings of the monthly budget (#758): transfers
#          between own accounts whose second side hasn't been read yet. after_cards, left_now and spare include them for
#          every version. Negotiated via X-Hestia-Contract-Version. No migration.
IN_TRANSIT_VERSION_LABEL = "0.138.0"
IN_TRANSIT_VERSION = tuple(int(part) for part in IN_TRANSIT_VERSION_LABEL.split("."))
# 0.139.0: ``left_out`` on forecast.everyday of the monthly budget (#760): what the pace's days had that the everyday pace
#          doesn't count in full. The pace caps large purchases and refunds for every version. Negotiated via
#          X-Hestia-Contract-Version. No migration.
LEFT_OUT_VERSION_LABEL = "0.139.0"
LEFT_OUT_VERSION = tuple(int(part) for part in LEFT_OUT_VERSION_LABEL.split("."))
# 0.140.0: ``allowance`` on forecast of the monthly budget: what is left of the month's budget after booked and blocked
#          spending and the fixed payments that are still due, and what that allows per day and per week. Negotiated via
#          X-Hestia-Contract-Version. No migration.
ALLOWANCE_VERSION_LABEL = "0.140.0"
ALLOWANCE_VERSION = tuple(int(part) for part in ALLOWANCE_VERSION_LABEL.split("."))
# 0.141.0: dated liquidity on forecast.savings of the monthly budget (#771). Only clients that negotiate this
#          version via X-Hestia-Contract-Version receive the new scenarios and the revised aggregate spare.
LIQUIDITY_VERSION_LABEL = "0.141.0"
LIQUIDITY_VERSION = tuple(int(part) for part in LIQUIDITY_VERSION_LABEL.split("."))
# 0.142.0: ``savings_runway`` on the monthly budget (#772): for how many months the savings accounts pay for the average
#          spending of the last three complete months, if no income came in. Negotiated via X-Hestia-Contract-Version.
#          No migration.
SAVINGS_RUNWAY_VERSION_LABEL = "0.142.0"
SAVINGS_RUNWAY_VERSION = tuple(int(part) for part in SAVINGS_RUNWAY_VERSION_LABEL.split("."))
# 0.143.0: ``channel_mode`` (``"one"``, ``"two"``, ``"unknown"``) on switch-capable targets of GET/POST
#          /api/assistant-devices (#769): lets administrators record an explicit single-channel switch separately from
#          an unverified one. Negotiated via X-Hestia-Contract-Version. No migration.
ASSISTANT_CHANNELS_VERSION_LABEL = "0.143.0"
ASSISTANT_CHANNELS_VERSION = tuple(int(part) for part in ASSISTANT_CHANNELS_VERSION_LABEL.split("."))
CONTRACT_VERSION = ASSISTANT_CHANNELS_VERSION_LABEL
_HOUSEHOLD_RULES_NOTE = (
    f" From {HOUSEHOLD_RULES_VERSION_LABEL}, rules that read whole-household presence "
    "(trigger or condition type household) also require alarm.view.")
_AUDIT_HOUSEHOLD_NOTE = (
    f" From {HOUSEHOLD_RULES_VERSION_LABEL}, audit rows of household-presence automations require alarm.view.")
_DISCOVERY_HOUSEHOLD_VOCAB_NOTE = (
    f" From {HOUSEHOLD_RULES_VERSION_LABEL}, rule_vocab also includes the household trigger and condition types"
    " and their state lists.")
_AUTOMATION_VERSION_DESC = (
    "An opaque digest of the rule, for expected_version. Omitted before "
    f"{AUTOMATION_VERSION_VERSION_LABEL} in X-Hestia-Contract-Version.")
_EXPECTED_VERSION_DESC = (
    f"From {AUTOMATION_VERSION_VERSION_LABEL}: the version that the change is based on. If the rule has changed since, or "
    "a rule to be saved has been deleted, the answer is 409 and nothing is saved. Omitted means that the last save wins.")
_PHONE_RENEWAL_NOTE = f" From {PHONE_RENEWAL_VERSION_LABEL}, prior_token may have ended or been revoked."
_PHONE_RENEWAL_FEATURE_NOTE = f" Request device_token_renewal from {PHONE_RENEWAL_VERSION_LABEL} in the same way."
_PHONE_RENEWAL_RETRY_NOTE = (
    f" From {PHONE_RENEWAL_RETRY_VERSION_LABEL}, retrying a lost renewal answer rotates the unused successor in place.")
_PHONE_RENEWAL_RETRY_FEATURE_NOTE = (
    f" Request device_token_renewal_retry from {PHONE_RENEWAL_RETRY_VERSION_LABEL} in the same way.")
_ALARM_OWN_DEVICES_CAPABILITY_NOTE = (
    f" Request alarm_own_devices from {ALARM_OWN_DEVICES_VERSION_LABEL} in the same way.")
_ALARM_OWN_DEVICES_NOTE = (
    f" From {ALARM_OWN_DEVICES_VERSION_LABEL}, a member with alarm.view or presence.report "
    "receives only their own phones as AlarmOwnDevicesPage.")
_CREDENTIAL_RENEW_LIMIT_NOTE = (
    f" From {CREDENTIAL_RENEW_LIMIT_VERSION_LABEL}, rotating a live prior_token resets its 180-day hard limit from "
    "the renewal time.")
_CREDENTIAL_RENEW_LIMIT_FEATURE_NOTE = (
    f" Request device_token_hard_ttl_renewal from {CREDENTIAL_RENEW_LIMIT_VERSION_LABEL} in the same way.")
_PRESENCE_ONLY_EXCHANGE_NOTE = (
    f" From {PRESENCE_ONLY_EXCHANGE_VERSION_LABEL}, an account with presence.report and no budget target (or when "
    "budget or receipt HTTP support is disabled) receives a self-bound presence.report-only token when presence_opt_in "
    "is true.")
_PRESENCE_ONLY_EXCHANGE_FEATURE_NOTE = (
    f" Request device_token_presence_only from {PRESENCE_ONLY_EXCHANGE_VERSION_LABEL} in the same way.")
_MONTH_FORECAST_NOTE = (
    f" From {MONTH_FORECAST_VERSION_LABEL}, X-Hestia-Contract-Version adds forecast to the current month: what will be "
    "left of the budget when the month ends, and what can go to savings. pace stays as it was for older clients.")
_MONTH_RESULT_NOTE = (
    f" From {MONTH_RESULT_VERSION_LABEL}, X-Hestia-Contract-Version adds month_result, which says how to settle an ended "
    "month with savings, and savings_transfers, which says what moved to and from savings. Neither changes "
    "summary.remaining.")
_MCP_AUTOMATIONS_NOTE = f" Likewise for allow_automations: {MCP_AUTOMATIONS_VERSION_LABEL} or later."
_MCP_DEVICES_NOTE = f" Likewise for allow_devices: {ASSISTANT_DEVICES_VERSION_LABEL} or later."
_MCP_COMBINED_NOTE = f" Likewise for allow_devices_with_budget: {MCP_COMBINED_CLIENT_VERSION_LABEL} or later."
_INCOME_MONTH_NOTE = (
    f" From {INCOME_MONTH_VERSION_LABEL}, X-Hestia-Contract-Version adds income_suggestions: payments that may belong "
    "to the month next to the one they count towards. Hestia never moves them by itself.")
_MCP_MEMBERS_NOTE = f" From {MCP_MEMBERS_VERSION_LABEL} also with mcp.connect, then only for the caller's own clients."
_MCP_MEMBER_CHOICE_NOTE = (
    " Such a client has the preset claude or chatgpt, no redirect_uris, no allow_automations, no allow_devices and no "
    "allow_devices_with_budget, and allow_receipts needs budget.receipts.add.")
_MCP_OWNER_NOTE = f" {MCP_MEMBERS_VERSION_LABEL} or later adds owner to a client."
_MCP_OWNER_ONLY_NOTE = (
    f" From {MCP_MEMBERS_VERSION_LABEL} a client with an owner answers 403 mcp_client_owner_only to anyone else, "
    "administrators included.")
OPENAPI_PATH = Path(__file__).resolve().parent.parent / "docs" / "api" / "openapi.json"

# De-duplicated string literals (SonarPython S1192): the OpenAPI content-type, the paths reused
# across the role map + the doc, and a couple of repeated descriptions/messages.
_APP_JSON = "application/json"
_P_SETTINGS = "/api/settings"
_P_ROOM_ICONS = "/api/rooms/icons"
_P_AUTOMATIONS = "/api/automations"
_P_USERS = "/api/users"
_P_WHOLE_HOME = "/api/whole-home"
_P_INACTIVE = "/api/inactive-devices"
_P_ASSISTANT_DEVICES = "/api/assistant-devices"
_P_CALENDARS = "/api/calendars"
_P_CALENDAR_INSTANCES = _P_CALENDARS + "/instances"
_P_CALENDAR_EVENTS = _P_CALENDARS + "/events"
_P_CALENDAR_DELETE = _P_CALENDAR_EVENTS + "/delete"
_P_ALARM_PRESENCE = "/api/alarm/presence"
_P_ALARM_STATUS = "/api/alarm/status"
_P_ALARM_MODE = "/api/alarm/mode"
_P_ALARM_SETTINGS = "/api/alarm/settings"
_P_ALARM_EVENTS = "/api/alarm/events"
_P_ALARM_ACK = "/api/alarm/events/ack"
_P_ALARM_ACK_ALL = "/api/alarm/events/ack-all"
ALARM_PUSH_PATH = "/api/alarm/push-token"
ALARM_DEVICES_PATH = "/api/alarm/devices"
ALARM_DEVICES_UNENROLL_PATH = "/api/alarm/devices/unenroll"
ALARM_MEMBERS_LEAVE_OUT_PATH = "/api/alarm/members/leave-out"
PRESENCE_HISTORY_PATH = "/api/alarm/presence/history"
PRESENCE_HISTORY_CONSENT_PATH = "/api/alarm/presence/history/consent"
_P_BUDGET = "/api/budget/"
_P_RECEIPT_BULK_PREVIEW = _P_BUDGET + "receipts/bulk-preview"
_P_BUDGET_CONNECTIONS = _P_BUDGET + "connections"
_P_BUDGET_ACCOUNTS = _P_BUDGET + "accounts"
_P_BUDGET_STATUS = _P_BUDGET + "status"
_P_BUDGET_TRANSACTIONS = _P_BUDGET + "transactions"
_P_BUDGET_BALANCES = _P_BUDGET + "balances"
_P_BUDGET_LIMITS = _P_BUDGET + "limits"
_P_BUDGET_SELECTION = _P_BUDGET + "account-selection"
_P_BUDGET_KIND = _P_BUDGET + "account-kind"
_P_BUDGET_CREDIT_LIMIT = _P_BUDGET + "account-credit-limit"
_P_BUDGET_HOLDER = _P_BUDGET + "account-holder"
_P_BUDGET_CONNECTION_STATE = _P_BUDGET + "connection-state"
_P_BUDGET_BACKGROUND = _P_BUDGET + "background-selection"
_P_BUDGET_REFRESH = _P_BUDGET + "refresh"
_P_BUDGET_JOBS = _P_BUDGET + "jobs"
_P_RECEIPT_DEVICE_TX_SEARCH = _P_BUDGET + "receipts/device-token/transaction-search"
_P_RECEIPT_DEVICE_GROUP_DETAIL = _P_BUDGET + "receipts/device-token/group-detail"
_P_MCP_CONSENT = "/api/mcp-oauth/consent"
_P_MCP_CLIENTS = "/api/mcp-oauth/clients"
_P_MCP_GRANTS = "/api/mcp-oauth/grants"
_ADMIN_ROLE_DESC = "Requires the admin role."
_NO_SUCH_USER = "no such user"
_LOGIN_RETRY_HEADERS = {
    "Retry-After": {"description": "Seconds until another password attempt is allowed.",
                    "schema": {"type": "integer", "minimum": 1}},
}

# Strict, exactly like the aiohttp handlers: reject unknown fields, bool-as-int, and int-as-float — so a
# payload the DTO accepts is one ``_validate_control_payload`` accepts (the binding test pins this).
_STRICT = ConfigDict(extra="forbid", strict=True)

# Read/response config: forbid unknown fields IN PYTHON (a new backend key fails the binding tests =
# drift detection), but non-strict (these DESCRIBE output, so an int in a float field is fine).
# NOTE: the strictness is deliberately NOT emitted into the artifact — ``_make_responses_tolerant``
# strips ``additionalProperties: false`` from every response schema so generated clients are tolerant
# readers (the #122 Vesta lesson: a strict decoder turns an additive response field into a crash).
_READ = ConfigDict(extra="forbid")

# A device node id (every control op carries one). Matches ``web._control_node_error``.
NodeId = Annotated[int, Field(ge=0, le=255, description="device node id")]


class ControlSwitch(BaseModel):
    """Turn a relay/light on or off (optionally a single gang of a multi-gang node)."""

    model_config = _STRICT
    op: Literal["switch"]
    node: NodeId
    on: bool
    # Optional: ABSENT for a single-gang node. When present it must be the integer 1 or 2 — a strict int
    # range (NOT Literal[1,2], which would accept 1.0 since 1.0 == 1) so it rejects floats like the
    # handler; the default makes "absent" valid without making an explicit null valid. The default=None
    # is an internal sentinel for "omitted" — strip it from the SCHEMA (``json_schema_extra``) so a
    # generated client never materializes `endpoint: null`, which the server rejects.
    endpoint: Annotated[
        int,
        Field(
            default=None,
            ge=1,
            le=2,
            description="multi-gang channel 1 or 2; omit for single-gang",
            json_schema_extra=lambda s: s.pop("default", None),
        ),
    ] = None


class ControlThermostatPower(BaseModel):
    """Power a thermostat/TRV on or off."""

    model_config = _STRICT
    op: Literal["thermostat_power"]
    node: NodeId
    on: bool


class ControlLevel(BaseModel):
    """Set a dimmer level (0..99)."""

    model_config = _STRICT
    op: Literal["level"]
    node: NodeId
    value: Annotated[int, Field(ge=0, le=99, description="dim level 0..99")]


class ControlCover(BaseModel):
    """Set a blind/cover position (0..99)."""

    model_config = _STRICT
    op: Literal["cover"]
    node: NodeId
    value: Annotated[int, Field(ge=0, le=99, description="cover position 0..99")]


class ControlThermostat(BaseModel):
    """Set a thermostat/TRV target temperature (4..28 °C)."""

    model_config = _STRICT
    op: Literal["thermostat"]
    node: NodeId
    # int OR float in 4..28 (the handler accepts both). Bounds live on EACH arm so they emit standard
    # JSON-Schema minimum/maximum per anyOf branch (an outer Field on the union emits non-standard ge/le).
    celsius: Annotated[int, Field(ge=4, le=28)] | Annotated[float, Field(ge=4, le=28)] = Field(
        description="target °C, 4..28")


# A device control command — a oneOf discriminated on ``op`` (mirrors ``web._CONTROL_OPS``).
ControlRequest = Annotated[
    ControlSwitch | ControlThermostatPower | ControlLevel | ControlCover | ControlThermostat,
    Field(discriminator="op"),
]

_CONTROL_MODELS = (ControlSwitch, ControlThermostatPower, ControlLevel, ControlCover, ControlThermostat)
CONTROL_ADAPTER = TypeAdapter(ControlRequest)


class ControlSuccess(BaseModel):
    """The 200 body when a control command reaches the device: ``ok`` true + the ``sent`` wire frame."""

    model_config = ConfigDict(extra="forbid")
    ok: bool
    sent: str = Field(description="the device command frame that was sent, hex-encoded")


class ControlError(BaseModel):
    """The 400 (malformed) / 503 (device unavailable) body: ``ok`` false + a human error string."""

    model_config = ConfigDict(extra="forbid")
    ok: bool
    error: str


class IrRequest(BaseModel):
    """POST /api/ir — transmit a saved Flipper IR signal (same 200/400/503 envelopes as /api/control)."""

    model_config = ConfigDict(extra="forbid", strict=True)
    file: Annotated[str, Field(min_length=1)]
    button: Annotated[str, Field(min_length=1)]


class SceneRequest(BaseModel):
    """POST /api/scene — fan one house-wide scene out across the per-device control path."""

    model_config = ConfigDict(extra="forbid", strict=True)
    op: Literal["lights_off", "lights_on", "blinds_down", "blinds_up", "blinds_set"]
    # `blinds_set` drives every blind to this wire `cover` position 0-99 (the whole-home slider; the UI
    # applies its perceptual blind-scale curve before sending). Ignored/absent for the on/off scenes;
    # required for `blinds_set` (server-enforced cross-field, not expressible here).
    value: Annotated[int | None, Field(default=None, ge=0, le=99, json_schema_extra=_OMIT)] = None


class SceneResult(BaseModel):
    """200 from /api/scene: how many of the scene's per-device commands the gateway accepted."""

    model_config = ConfigDict(extra="forbid")
    ok: bool
    sent: int
    total: int


class NameRequest(BaseModel):
    """POST /api/name — set a device's registry labels. ``node`` is required; at least one of
    name/room/type must be present (server-enforced cross-field, not expressible here). name/room
    accept null (clear); type is a DeviceType; ep is a multi-gang channel label. Unknown keys → 400."""

    model_config = ConfigDict(extra="forbid", strict=True)
    node: int
    op: Annotated[Literal["name"], Field(default=None, json_schema_extra=_OMIT)] = None
    name: Annotated[str | None, Field(default=None, max_length=256, json_schema_extra=_OMIT)] = None
    room: Annotated[str | None, Field(default=None, max_length=256, json_schema_extra=_OMIT)] = None
    type: Annotated[
        Literal["light", "blind", "thermostat", "door", "motion", "smoke", "water", "plug", "unknown"] | None,
        Field(default=None, json_schema_extra=_OMIT),
    ] = None
    ep: Annotated[int | None, Field(default=None, ge=0, json_schema_extra=_OMIT)] = None


BudgetLanguage = Literal[*LANGUAGES]
_PreferredLanguageList = Annotated[list[BudgetLanguage], Field(max_length=45)]
_PreferredLanguages = Annotated[
    _PreferredLanguageList | None,
    AfterValidator(validate_languages),
    Field(default=None, json_schema_extra=lambda s: s.pop("default", None)),
]


class Settings(BaseModel):
    """GET /api/settings — persisted UI preferences and effective ordered budget display languages."""

    model_config = ConfigDict(extra="forbid")
    locale: str | None
    temp_scale: str | None
    theme: str | None
    preferred_languages: Annotated[list[BudgetLanguage] | None, Field(default=None, json_schema_extra=_OMIT)] = None


class SettingsUpdate(BaseModel):
    """POST /api/settings — a partial update; null restores the locale-derived language default."""

    model_config = ConfigDict(extra="forbid", strict=True)
    locale: Annotated[str | None, Field(default=None, max_length=35, json_schema_extra=_OMIT)] = None
    temp_scale: Annotated[
        Literal["C", "F", "K"] | None, Field(default=None, json_schema_extra=_OMIT)
    ] = None
    theme: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    preferred_languages: _PreferredLanguages = None


class RoomIconRequest(BaseModel):
    """POST /api/rooms/icons — set one shared room emoji. Send icon="" (empty string, NOT null) to clear."""

    model_config = ConfigDict(extra="forbid", strict=True)
    room: Annotated[str, Field(max_length=64)]
    icon: Annotated[str, Field(max_length=16)]


class WholeHomeConfig(BaseModel):
    """GET /api/whole-home — what is opted out of the house-wide "all lights / all blinds" sweeps.
    Registry-only config (deliberately NOT in DeviceInfo, so adding the opt-out never changes the
    device-snapshot wire shape a pinned native client decodes). ``excluded_nodes`` = whole devices;
    ``excluded_endpoints`` = single gangs of a multi-gang switch (node id → sorted gang numbers)."""

    model_config = _READ
    excluded_nodes: list[int]
    excluded_endpoints: dict[str, list[int]]


class WholeHomeRequest(BaseModel):
    """POST /api/whole-home — opt one device in (``exclude``=false) / out (true) of the house-wide
    "all" sweeps. With ``ep`` (gang 1 or 2, like the control op's ``endpoint``) the opt-out targets
    that single gang of a multi-gang switch instead of the whole node."""

    model_config = ConfigDict(extra="forbid", strict=True)
    node: NodeId
    exclude: bool
    ep: Annotated[int | None, Field(default=None, ge=1, le=2, json_schema_extra=_OMIT)] = None


class InactiveRequest(BaseModel):
    """POST /api/inactive-devices — mark a device (a node id) or the air conditioning (``klima``) as inactive, or
    active again."""

    model_config = ConfigDict(extra="forbid", strict=True)
    target: NodeId | Literal["klima"]
    inactive: bool


class AssistantDeviceRequest(BaseModel):
    """POST /api/assistant-devices — allow assistants to control a device (a node id) or the air conditioning
    (``klima``), or mark a switch-capable device node as having multiple channels."""

    model_config = ConfigDict(extra="forbid", strict=True)
    target: NodeId | Literal["klima"]
    allowed: Annotated[
        bool,
        Field(
            default=None,
            json_schema_extra=_OMIT,
            description="Whether assistants may control this target. Required before "
                        f"{ASSISTANT_MULTI_CHANNEL_VERSION_LABEL} unless multi_channel is set.",
        ),
    ] = None
    multi_channel: Annotated[
        bool,
        Field(
            default=None,
            json_schema_extra=_OMIT,
            description=f"From {ASSISTANT_MULTI_CHANNEL_VERSION_LABEL}: mark or unmark a switch-capable device node "
                        "as having multiple channels so whole-device commands are refused. Needs X-Hestia-Contract-Version.",
        ),
    ] = None
    channel_mode: Annotated[
        Literal["one", "two", "unknown"],
        Field(
            default=None,
            json_schema_extra=_OMIT,
            description=f"From {ASSISTANT_CHANNELS_VERSION_LABEL}: explicitly set a switch-capable device node to "
                        "one channel, two channels, or unknown. Cannot be combined with multi_channel. "
                        "Needs X-Hestia-Contract-Version.",
        ),
    ] = None

    @model_validator(mode="after")
    def _require_change(self) -> "AssistantDeviceRequest":
        if self.allowed is None and self.multi_channel is None and self.channel_mode is None:
            raise ValueError("allowed, multi_channel, and/or channel_mode is required")
        if self.multi_channel is not None and self.channel_mode is not None:
            raise ValueError("pass multi_channel or channel_mode, not both")
        if (self.multi_channel is not None or self.channel_mode is not None) and self.target == "klima":
            raise ValueError("klima has no channels")
        return self


_COMMAND_MODELS = (IrRequest, SceneRequest, SceneResult, NameRequest, Settings, SettingsUpdate,
                   RoomIconRequest, WholeHomeConfig, WholeHomeRequest, InactiveRequest,
                   AssistantDeviceRequest)


# ---- automation rules (the Rule.to_dict wire shape) ------------------------
# Output (Rule.to_dict) always emits all 7 keys; trigger/condition dicts carry only known keys (extra
# forbid), but ACTIONS pass author fields through verbatim (extra allow). Conditions discriminate by the
# ABSENCE of `type` (state predicate) vs type="time_window". Mirrors hestia/automations.py.
_RULE_FIELDS = frozenset({"door", "motion", "level", "switch", "setpoint", "thermostat_on",
                          "temperature", "power_w", "energy_kwh", "voltage_v", "crib_temp",
                          "outdoor_temp"})
RuleField = Literal["door", "motion", "level", "switch", "setpoint", "thermostat_on", "temperature",
                    "power_w", "energy_kwh", "voltage_v", "crib_temp", "outdoor_temp"]
CmpOp = Literal["eq", "ne", "lt", "le", "gt", "ge"]
RuleValue = bool | int | float | str  # a predicate target — never null/list/dict
Weekday = Annotated[int, Field(ge=0, le=6)]


class TriggerScene(BaseModel):
    model_config = _READ
    type: Literal["scene"]
    node: int
    scene_id: int


class TriggerState(BaseModel):
    model_config = _READ
    type: Literal["state"]
    field: RuleField
    op: CmpOp
    value: RuleValue
    node: Annotated[int, Field(default=None, json_schema_extra=_OMIT)] = None  # omitted for GLOBAL fields
    # one gang (1|2) of a multi-gang `switch`; omitted otherwise. Mirrors the control op's `endpoint`.
    endpoint: Annotated[int, Field(default=None, ge=1, le=2, json_schema_extra=_OMIT)] = None


class TriggerTime(BaseModel):
    model_config = _READ
    type: Literal["time"]
    at: str
    days: list[Weekday] | None  # always present; null when unset


class TriggerSun(BaseModel):
    model_config = _READ
    type: Literal["sun"]
    event: Literal["sunrise", "sunset"]
    offset_min: int
    days: list[Weekday] | None


class TriggerPresence(BaseModel):
    model_config = _READ
    type: Literal["presence"]
    mac: str
    event: Literal["arrive", "leave"]


class TriggerCron(BaseModel):
    model_config = _READ
    type: Literal["cron"]
    expr: str


class TriggerHousehold(BaseModel):
    """Whole-household presence trigger from stored phone reports (#747)."""

    model_config = _READ
    type: Literal["household"]
    state: Literal["occupied", "empty", "any"]


Trigger = Annotated[
    TriggerScene | TriggerState | TriggerTime | TriggerSun | TriggerPresence | TriggerCron | TriggerHousehold,
    Field(discriminator="type"),
]


class StatePredicate(BaseModel):
    """A condition with NO `type` key (the absence IS the discriminant vs time_window/household)."""

    model_config = _READ
    field: RuleField
    op: CmpOp
    value: RuleValue
    node: Annotated[int, Field(default=None, json_schema_extra=_OMIT)] = None
    # one gang (1|2) of a multi-gang `switch`; omitted otherwise. Mirrors the control op's `endpoint`.
    endpoint: Annotated[int, Field(default=None, ge=1, le=2, json_schema_extra=_OMIT)] = None


class TimeWindowCondition(BaseModel):
    """A time-of-day guard condition. `days` is OMITTED entirely when unset (unlike time/sun triggers)."""

    model_config = _READ
    type: Literal["time_window"]
    start: str
    end: str
    days: Annotated[list[Weekday], Field(default=None, json_schema_extra=_OMIT)] = None


class HouseholdCondition(BaseModel):
    """Whole-household presence guard condition (`occupied` or `empty`; `unknown` evaluates false)."""

    model_config = _READ
    type: Literal["household"]
    state: Literal["occupied", "empty"]


# A condition is a time_window or household (has `type`) OR a bare state predicate (no `type`) — disjoint by
# their required fields, so a smart union resolves them without a shared discriminator.
RuleCondition = TimeWindowCondition | HouseholdCondition | StatePredicate


class RuleAction(BaseModel):
    """One action. Only `op` (+ ir's file/button) is validated at save; all other per-op fields are
    author-supplied and pass through verbatim — so this is open (extra=allow), not a closed per-op union."""

    model_config = ConfigDict(extra="allow")
    op: Literal["raw", "cover", "level", "switch", "lights", "thermostat", "thermostat_power", "ir"]


class Rule(BaseModel):
    """A saved automation rule (automations.Rule.to_dict) — all 7 keys ALWAYS present in the output."""

    model_config = _READ
    id: str
    enabled: bool
    modes: list[str]
    debounce: float
    trigger: Trigger
    conditions: list[RuleCondition]
    actions: list[RuleAction]
    version: Annotated[str, Field(
        default=None, json_schema_extra=_OMIT, description=_AUTOMATION_VERSION_DESC)] = None


class RuleInput(BaseModel):
    """POST /api/automations body. id/trigger/actions required; enabled/modes/debounce/conditions are
    optional (server-defaulted by Rule.from_dict: enabled=true, modes=[proxy,standalone], debounce=0,
    conditions=[]). Authoritative validation is Rule.from_dict — this shape is the codegen guide."""

    model_config = ConfigDict(extra="forbid")
    id: str
    trigger: Trigger
    actions: list[RuleAction]
    enabled: Annotated[bool, Field(default=None, json_schema_extra=_OMIT)] = None
    modes: Annotated[list[str], Field(default=None, json_schema_extra=_OMIT)] = None
    debounce: Annotated[float, Field(default=None, json_schema_extra=_OMIT)] = None
    conditions: Annotated[list[RuleCondition], Field(default=None, json_schema_extra=_OMIT)] = None
    expected_version: Annotated[str, Field(
        default=None, json_schema_extra=_OMIT, description=_EXPECTED_VERSION_DESC)] = None


class AutomationsList(BaseModel):
    """GET /api/automations — every saved rule. `automations` (NOT `rules`) is always present."""

    model_config = ConfigDict(extra="forbid")
    ok: bool
    automations: list[Rule]


class AutomationSaved(BaseModel):
    """200 from POST /api/automations: the saved rule's id (NOT the rule object)."""

    model_config = ConfigDict(extra="forbid")
    ok: bool
    id: str
    version: Annotated[str, Field(
        default=None, json_schema_extra=_OMIT, description=_AUTOMATION_VERSION_DESC)] = None


class AutomationDeleted(BaseModel):
    """200 from POST /api/automations/delete: `deleted` is false (200, not 404) for an absent id."""

    model_config = ConfigDict(extra="forbid")
    ok: bool
    deleted: bool


_AUTOMATION_MODELS = (TriggerScene, TriggerState, TriggerTime, TriggerSun, TriggerPresence, TriggerCron,
                      TriggerHousehold, StatePredicate, TimeWindowCondition, HouseholdCondition, RuleAction,
                      Rule, RuleInput, AutomationsList, AutomationSaved, AutomationDeleted)


# ---- read shapes (responses the web UI + Vesta consume) --------------------
# (read/response config `_READ` is defined near the top, beside `_STRICT`.)

# A multi-gang switch's per-endpoint on/off, keyed by endpoint id (string on the wire). null when N/A.
DeviceEndpoints = dict[str, bool]

# An OPTIONAL registry label: ABSENT until the operator sets it, then a value — NEVER an explicit null
# (so the generated type is `name?: T`, not `name?: T | null`). The default=None is the "omitted"
# sentinel; strip it from the schema so a client never materializes the field as null.
_OMIT = lambda s: s.pop("default", None)  # noqa: E731 — tiny schema post-processor


class Globals(BaseModel):
    """Node-less global fields (``proxy.globals_snapshot``). Every key is ALWAYS present (required),
    null when its poller is off. ``crib_temp_ts`` / ``outdoor_temp_ts`` are the ISO ts of the last
    crib / outdoor sample (the "N ago" freshness badge); ``outdoor_battery_ok`` is the local 433 sensor's
    battery flag (false = low) — null when HESTIA_RTL433_BATTERY_WARN is off (the default)."""

    model_config = _READ
    crib_temp: float | None
    crib_humidity: Annotated[float | None, Field(default=None, json_schema_extra=_OMIT)] = None
    crib_temp_ts: str | None
    crib_battery_ok: Annotated[bool | None, Field(default=None, json_schema_extra=_OMIT)] = None
    outdoor_temp: float | None
    outdoor_humidity: float | None
    outdoor_temp_ts: str | None
    outdoor_battery_ok: bool | None


class Summary(BaseModel):
    """Discovery roster counters (``web._summary``)."""

    model_config = _READ
    total: int
    confirmed: int
    unknown: int


class DeviceInfo(BaseModel):
    """One device, merged from the classifier + the user registry (``proxy._discovery_entry``). The base
    + live-state fields are ALWAYS present (required), null when unseen — so `0`/`false` are never lost.
    The registry labels (``name``/``room``/``endpoint_names``) are OPTIONAL — absent until set, never null.
    ``confidence`` is usually a string but a legacy/hand-edited registry node (a ``type`` without a
    ``confidence``) can surface null, so the contract admits it. NOTE: the whole-home scene opt-out
    (``exclude_from_all``) is deliberately NOT exposed here — it lives only on the dedicated
    ``/api/whole-home`` surface, so adding it never changes this (client-decoded) response shape."""

    model_config = _READ
    power: str | None
    type: str
    confidence: str | None
    battery: int | None
    level: int | None
    switch: bool | None
    door: str | None
    motion: bool | None
    setpoint: float | None
    thermostat_on: bool | None
    thermostat_last_cmd: float | None
    temperature: float | None
    power_w: float | None
    energy_kwh: float | None
    voltage_v: float | None
    endpoints: DeviceEndpoints | None
    last_seen: str | None
    name: Annotated[str, Field(default=None, json_schema_extra=_OMIT)] = None
    room: Annotated[str, Field(default=None, json_schema_extra=_OMIT)] = None
    endpoint_names: Annotated[dict[str, str], Field(default=None, json_schema_extra=_OMIT)] = None


class RuleVocab(BaseModel):
    """The automation-rule grammar the guided form builds from (``automations.rule_vocab``)."""

    model_config = _READ
    trigger_types: list[str]
    state_fields: dict[str, bool]
    cmp_ops: list[str]
    frame_action_ops: list[str]
    modes: list[str]
    sun_events: list[str]
    presence_events: list[str]
    condition_types: list[str]
    household_states: Annotated[
        list[str],
        Field(
            default=None,
            json_schema_extra=_OMIT,
            description=f"Whole-household condition states (occupied, empty). Added in {HOUSEHOLD_RULES_VERSION_LABEL}.",
        ),
    ] = None
    household_trigger_states: Annotated[
        list[str],
        Field(
            default=None,
            json_schema_extra=_OMIT,
            description=f"Whole-household trigger states (occupied, empty, any). Added in {HOUSEHOLD_RULES_VERSION_LABEL}.",
        ),
    ] = None


class KlimaState(BaseModel):
    """The A/C state derived from IR traffic (``state``): power + optional mode/target."""

    model_config = _READ
    power: bool
    mode: str | None
    temp: int | None


class IrButton(BaseModel):
    """A configured one-tap IR button (``HESTIA_IR_BUTTONS``) → transmits a saved Flipper signal."""

    model_config = _READ
    label: str
    file: str
    button: str


class Klima(BaseModel):
    """The A/C control map parsed from the klima.ir signal names — an empty ``{}`` when no klima.ir is
    present, so every field is OPTIONAL (absent, never null). ``modes``/``power_on`` map each mode to its
    sorted temps; ``presets`` carries ``off`` + any non-temp signal."""

    model_config = _READ
    file: Annotated[str, Field(default=None, json_schema_extra=_OMIT)] = None
    modes: Annotated[dict[str, list[int]], Field(default=None, json_schema_extra=_OMIT)] = None
    power_on: Annotated[dict[str, list[int]], Field(default=None, json_schema_extra=_OMIT)] = None
    presets: Annotated[list[str], Field(default=None, json_schema_extra=_OMIT)] = None


class Discovery(BaseModel):
    """``GET /api/discovery`` — the whole dashboard snapshot. Every key is always present; ``klima_state``
    is null until an A/C IR command is seen, ``env_override`` is null unless ``HESTIA_MODE`` pins the mode."""

    model_config = _READ
    devices: dict[str, DeviceInfo]
    summary: Summary
    globals: Globals
    ir_buttons: list[IrButton]
    klima: Klima
    klima_state: KlimaState | None
    rule_vocab: RuleVocab
    mode: str
    target_mode: str
    env_override: str | None


class InactiveKlima(BaseModel):
    """``available`` is false when hestia has no klima.ir. ``file`` is the one that rules name in their actions.
    ``aliases`` lists any additional IR paths from ``HESTIA_KLIMA_IR_ALIASES`` when negotiated and configured."""

    model_config = _READ
    available: bool
    inactive: bool
    file: str
    aliases: Annotated[
        list[str],
        Field(
            default=None,
            json_schema_extra=_OMIT,
            description=(
                "Additional Flipper IR paths configured via HESTIA_KLIMA_IR_ALIASES that also match the air "
                f"conditioning. Omitted before {INACTIVE_KLIMA_ALIASES_VERSION_LABEL} or when unconfigured."
            ),
        ),
    ] = None


class InactiveDevices(BaseModel):
    """GET /api/inactive-devices — what /api/discovery leaves out because an admin marked it as inactive."""

    model_config = _READ
    devices: dict[str, DeviceInfo]
    klima: InactiveKlima


class AssistantTarget(BaseModel):
    """A device (a node id) or the air conditioning (``klima``), and whether assistants may control it."""

    model_config = _READ
    target: int | Literal["klima"]
    allowed: bool
    multi_channel: Annotated[
        bool,
        Field(
            default=False,
            json_schema_extra=_OMIT,
            description="Whether Hestia treats this switch-capable device as having multiple channels. "
                        f"Omitted on non-switch targets and before {ASSISTANT_MULTI_CHANNEL_VERSION_LABEL} in "
                        "X-Hestia-Contract-Version.",
        ),
    ] = False
    channel_mode: Annotated[
        Literal["one", "two", "unknown"],
        Field(
            default="unknown",
            json_schema_extra=_OMIT,
            description="Whether this switch-capable device is known to have one channel, two channels, or is unknown. "
                        f"Omitted on non-switch targets and before {ASSISTANT_CHANNELS_VERSION_LABEL} in "
                        "X-Hestia-Contract-Version.",
        ),
    ] = "unknown"


class AssistantDevices(BaseModel):
    """GET /api/assistant-devices — everything that an administrator may allow assistants to control. A client should
    say that a relay can also open a gate or a lock, because Hestia can't tell."""

    model_config = _READ
    targets: list[AssistantTarget]


_READ_MODELS = (Globals, Summary, DeviceInfo, RuleVocab, KlimaState, IrButton, Klima, Discovery,
                InactiveKlima, InactiveDevices, AssistantTarget, AssistantDevices)


# ---- audit feed -------------------------------------------------------------
class AuditEvent(BaseModel):
    """One audit-log row (store_sql.recent_audit). id/ts are non-null; the five string fields are
    nullable at the DB layer (model defensively as str|null), null when the action has no such field."""

    model_config = _READ
    id: int
    ts: float
    actor: str | None
    action: str | None
    target: str | None
    detail: str | None
    result: str | None


class AuditFeed(BaseModel):
    """GET /api/audit — newest-first rows (capped 200); `events` always present ([] when audit off)."""

    model_config = ConfigDict(extra="forbid")
    events: list[AuditEvent]


# ---- live events (GET /api/events, Server-Sent Events) ----------------------
# Each SSE `data:` frame is one LiveEvent, a discriminated union on `type` (6 variants). `state`/`globals`
# carry a PARTIAL of DeviceInfo / Globals (only the changed keys). `conn` is NOT a server event (it's a
# UI-derived connection indicator). Keepalive `:` comment lines carry no data.
class Scene(BaseModel):
    """A function-button press riding an `activity` event. `kind` distinguishes the two frame types."""

    model_config = _READ
    id: int
    kind: Literal["scene", "central"]


class DeviceStatePatch(BaseModel):
    """A partial of DeviceInfo — exactly the live-state keys a frame can change (State.apply's `changed`
    map, after `scene` is popped). Discovery-side fields (power/type/confidence/battery/last_seen) never
    ride a `state` event — they arrive via a discovery_changed refetch."""

    model_config = _READ
    door: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    motion: Annotated[bool | None, Field(default=None, json_schema_extra=_OMIT)] = None
    level: Annotated[int | None, Field(default=None, json_schema_extra=_OMIT)] = None
    switch: Annotated[bool | None, Field(default=None, json_schema_extra=_OMIT)] = None
    endpoints: Annotated[dict[str, bool] | None, Field(default=None, json_schema_extra=_OMIT)] = None
    setpoint: Annotated[float | None, Field(default=None, json_schema_extra=_OMIT)] = None
    thermostat_on: Annotated[bool | None, Field(default=None, json_schema_extra=_OMIT)] = None
    temperature: Annotated[float | None, Field(default=None, json_schema_extra=_OMIT)] = None
    power_w: Annotated[float | None, Field(default=None, json_schema_extra=_OMIT)] = None
    energy_kwh: Annotated[float | None, Field(default=None, json_schema_extra=_OMIT)] = None
    voltage_v: Annotated[float | None, Field(default=None, json_schema_extra=_OMIT)] = None


class GlobalsPatch(BaseModel):
    """A partial of Globals — the changed global field(s) in a `globals` event (2 keys for the niania /
    Open-Meteo poll: value + its `*_ts`; up to 4 for a 433 reading: temp, humidity, ts, battery)."""

    model_config = _READ
    crib_temp: Annotated[float | None, Field(default=None, json_schema_extra=_OMIT)] = None
    crib_humidity: Annotated[float | None, Field(default=None, json_schema_extra=_OMIT)] = None
    crib_temp_ts: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    crib_battery_ok: Annotated[bool | None, Field(default=None, json_schema_extra=_OMIT)] = None
    outdoor_temp: Annotated[float | None, Field(default=None, json_schema_extra=_OMIT)] = None
    outdoor_humidity: Annotated[float | None, Field(default=None, json_schema_extra=_OMIT)] = None
    outdoor_temp_ts: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    outdoor_battery_ok: Annotated[bool | None, Field(default=None, json_schema_extra=_OMIT)] = None


class DiscoveryChangedEvent(BaseModel):
    """Re-fetch GET /api/discovery (identity/name/classifier change). No payload."""

    model_config = _READ
    type: Literal["discovery_changed"]


class StateEvent(BaseModel):
    model_config = _READ
    type: Literal["state"]
    node: int
    fields: DeviceStatePatch


class ActivityEvent(BaseModel):
    """Heatmap row-flash on every decoded frame with a node; `scene` rides only a function-button frame."""

    model_config = _READ
    type: Literal["activity"]
    node: int
    ts: float
    scene: Annotated[Scene, Field(default=None, json_schema_extra=_OMIT)] = None


class GlobalsEvent(BaseModel):
    model_config = _READ
    type: Literal["globals"]
    fields: GlobalsPatch


class KlimaEvent(BaseModel):
    model_config = _READ
    type: Literal["klima"]
    klima: KlimaState


class AlarmLiveEvent(BaseModel):
    """SSE frame when a pending alarm fires (contract 0.90.0)."""

    model_config = _READ
    type: Literal["alarm"]
    id: str
    kind: Literal["door", "motion"]
    node: int
    ts: float
    state: Literal["fired"]


LiveEvent = Annotated[
    DiscoveryChangedEvent | StateEvent | ActivityEvent | GlobalsEvent | KlimaEvent | AlarmLiveEvent,
    Field(discriminator="type"),
]


class AlarmPresenceRequest(BaseModel):
    """POST /api/alarm/presence. Coordinates are forbidden."""

    model_config = _STRICT
    state: Literal["home", "away"]


class AlarmModeRequest(BaseModel):
    model_config = _STRICT
    mode: Literal["auto", "armed", "disarmed"]


class AlarmSensor(BaseModel):
    model_config = _STRICT
    node: NodeId
    kind: Literal["door", "motion"]


class AlarmQuietHours(BaseModel):
    model_config = _STRICT
    start: Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]
    end: Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]


class AlarmSettingsRequest(BaseModel):
    """PUT /api/alarm/settings — partial; omitted keys are left unchanged."""

    model_config = _STRICT
    entry_delay_s: Annotated[int, Field(default=None, ge=0, le=600, json_schema_extra=_OMIT)] = None
    quiet_hours: Annotated[AlarmQuietHours, Field(default=None, json_schema_extra=_OMIT)] = None
    presence_stale_s: Annotated[int, Field(default=None, ge=60, le=604800, json_schema_extra=_OMIT)] = None
    enabled_sensors: Annotated[list[AlarmSensor], Field(default=None, json_schema_extra=_OMIT)] = None
    silent_device_threshold_s: Annotated[int, Field(
        default=None, ge=86400, le=7776000, json_schema_extra=_OMIT,
        description="Seconds without a report (or since enrollment) after which a device is silent and "
                    f"leaves the presence quorum: 1 to 90 days. Accepted from {ALARM_DEVICES_VERSION_LABEL}; "
                    "an older negotiated version gets 400 alarm_invalid_request.",
    )] = None


class AlarmAckRequest(BaseModel):
    model_config = _STRICT
    id: Annotated[str, Field(min_length=1, max_length=64)]


class AlarmAckAllRequest(BaseModel):
    model_config = _STRICT
    through: Annotated[str, Field(
        min_length=1, max_length=64,
        description="ID of the newest event shown as fired, ordered by occurred_at and then id. Choose it from "
                    "the loaded fired events and the displayed fired alert, including acknowledged fires, before "
                    "asking for confirmation. Pending and cancelled events are not eligible.",
    )]


class AlarmMemberPresence(BaseModel):
    model_config = _READ
    username: str
    presence: Literal["home", "away", "unknown"]


class AlarmEventRecord(BaseModel):
    model_config = _READ
    id: str
    node: int
    kind: Literal["door", "motion"]
    occurred_at: float
    state: Literal["pending", "fired", "cancelled"]
    acked_by: str | None
    acked_at: float | None
    fire_at: Annotated[float | None, Field(
        default=None, json_schema_extra=_OMIT,
        description=f"Fire timestamp in Unix seconds, included on event list responses from {ALARM_ACK_ALL_VERSION_LABEL}. "
                    "For newly fired events this is when the fire was recorded. Null for pending, cancelled, "
                    "or undated fired events.",
    )] = None


class AlarmUncountedMember(BaseModel):
    model_config = _READ
    username: str
    status: Annotated[Literal["missing", "held", "left_out", "never_counted"], Field(
        description="missing: counted before, so Auto mode does not arm until the member is counted again or left "
                    "out. held: dropped out after Auto had armed the alarm, so Auto can stay armed or arm again "
                    "until a counted member is home or somebody changes the mode. left_out: a manager confirmed that Auto may arm "
                    "without the member. never_counted: no phone of theirs has ever counted, which does not keep "
                    "Auto from arming. Treat an unknown value as not counted.",
    )]


class AlarmStatus(BaseModel):
    model_config = _READ
    mode: Literal["auto", "armed", "disarmed"]
    mode_set_by: str | None
    mode_set_at: float
    effective_armed: bool
    household: Literal["empty", "occupied", "unknown"]
    members: list[AlarmMemberPresence]
    last_event: AlarmEventRecord | None
    auto_idle_reason: Annotated[Literal[
        "no_device", "silent_devices", "location_unknown", "member_not_counted",
    ] | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="Why Auto mode cannot arm: no enrolled device can report presence (no_device), every device "
                    "that could has been silent too long (silent_devices), the location of at least one "
                    "member is unknown (location_unknown), or every counted member is away but somebody who was "
                    f"counted before no longer is (member_not_counted, from {ALARM_MEMBERS_VERSION_LABEL}). Null in another mode and while the household is empty "
                    f"or occupied. Treat an unknown value as a generic reason. Omitted before {ALARM_IDLE_VERSION_LABEL}.",
    )] = None
    uncounted_members: Annotated[list[AlarmUncountedMember], Field(
        default=None, json_schema_extra=_OMIT,
        description="Members who may report presence but are not counted in Auto mode, sorted by username. "
                    f"Omitted before {ALARM_MEMBERS_VERSION_LABEL}.",
    )] = None


class AlarmSettings(BaseModel):
    model_config = _READ
    entry_delay_s: int
    quiet_hours: AlarmQuietHours
    presence_stale_s: int
    enabled_sensors: list[AlarmSensor]
    silent_device_threshold_s: Annotated[int, Field(
        default=None, json_schema_extra=_OMIT,
        description="Seconds without a report (or since enrollment) after which a device is silent and "
                    f"leaves the presence quorum (default 604800 = 7 days). Omitted before {ALARM_DEVICES_VERSION_LABEL}.",
    )] = None


class AlarmEventsPage(BaseModel):
    model_config = _READ
    events: list[AlarmEventRecord]
    next_cursor: str | None


class AlarmOk(BaseModel):
    model_config = _READ
    ok: Literal[True]


class AlarmPresenceResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    device_id: str
    state: Literal["home", "away"]
    reported_at: float
    effective_armed: bool


class AlarmModeResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    mode: Literal["auto", "armed", "disarmed"]
    effective_armed: bool
    household: Literal["empty", "occupied", "unknown"]


class AlarmSettingsResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    entry_delay_s: int
    quiet_hours: AlarmQuietHours
    presence_stale_s: int
    enabled_sensors: list[AlarmSensor]
    silent_device_threshold_s: Annotated[int, Field(
        default=None, json_schema_extra=_OMIT,
        description="Seconds without a report (or since enrollment) after which a device is silent and "
                    f"leaves the presence quorum (default 604800 = 7 days). Omitted before {ALARM_DEVICES_VERSION_LABEL}.",
    )] = None


class AlarmAckResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    event: AlarmEventRecord


class AlarmAckAllResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    acknowledged: Annotated[int, Field(ge=0)]


class AlarmPresenceDevice(BaseModel):
    """One enrolled presence device (contract 0.94.0). No coordinates; no credential material."""

    model_config = _READ
    device_id: Annotated[str, Field(description="The hdt1 credential id the device reports with.")]
    username: Annotated[str, Field(description="The household member whose presence the device reports.")]
    device_name: str
    platform: Annotated[Literal["ios", "android"] | None, Field(
        description="From the most recently seen active alarm push registration with the same username and "
                    "a device_install_id equal to device_id; null when there is none.",
    )]
    state: Annotated[Literal["home", "away"] | None, Field(description="Last report; null before the first.")]
    last_seen_at: Annotated[float | None, Field(description="Epoch seconds of the last report; null if never.")]
    enrolled_at: Annotated[float, Field(description="Epoch seconds the credential was issued.")]
    silent: Annotated[bool, Field(
        description="No report for at least silent_device_threshold_s since last_seen_at (or enrolled_at "
                    "when it never reported); a silent device is left out of the quorum until it reports.",
    )]
    credential_ends_at: Annotated[float, Field(
        default=None, json_schema_extra=_OMIT,
        description="Epoch seconds of the earlier of the credential's sliding limit (90 days without use) and hard "
                    "limit (180 days). After it the device can report only with a new credential: sign in again, then "
                    f"unpair it and pair it again. Omitted before {ALARM_CREDENTIAL_VERSION_LABEL}.",
    )] = None
    credential_ending: Annotated[bool, Field(
        default=None, json_schema_extra=_OMIT,
        description="True from 21 days before credential_ends_at, and after it. "
                    f"Omitted before {ALARM_CREDENTIAL_VERSION_LABEL}.",
    )] = None


class AlarmDevicesPage(BaseModel):
    model_config = _READ
    devices: list[AlarmPresenceDevice]
    silent_device_threshold_s: int


class AlarmOwnPresenceDevice(BaseModel):
    """One of the signed-in member's own enrolled presence devices (contract 0.128.0)."""

    model_config = _READ
    device_name: str
    counted: bool
    credential_ends_at: float
    credential_ending: bool


class AlarmOwnDevicesPage(BaseModel):
    model_config = _READ
    own_only: Literal[True]
    devices: list[AlarmOwnPresenceDevice]


class AlarmDeviceUnenrollRequest(BaseModel):
    model_config = _STRICT
    device_id: Annotated[str, Field(min_length=1, max_length=128)]


class AlarmDeviceUnenrollResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    device_id: str
    username: str
    effective_armed: bool


class AlarmMemberLeaveOutRequest(BaseModel):
    model_config = _STRICT
    username: Annotated[str, Field(min_length=1, max_length=128)]
    left_out: Annotated[bool, Field(description="True to let Auto mode arm without the member, false to take it back.")]


class AlarmMemberLeaveOutResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    username: str
    left_out: bool
    effective_armed: bool


class AlarmPresenceWithdrawal(BaseModel):
    model_config = _READ
    ok: Literal[True]
    withdrawn: Annotated[bool, Field(
        description="False when the token had no presence reporting left to give up, as on a repeat.")]
    token_revoked: Annotated[bool, Field(
        description="True when no other permission was left: the server revoked the token.")]
    issued_permissions: Annotated[list[str], Field(
        description="Everything the same token may still do, sorted. Empty when token_revoked is true.")]


class AlarmPresenceSpan(BaseModel):
    model_config = _READ
    state: Annotated[Literal["home", "away"], Field(
        description="By the alarm's rule: away while any of the person's phones says away. Treat an unknown value as a gap.")]
    start: Annotated[float, Field(description="Epoch seconds when hestia heard of it, or the start of the period.")]
    end: Annotated[float, Field(description="Epoch seconds when that ended, or the end of the period.")]


class AlarmPresenceHistoryPerson(BaseModel):
    model_config = _READ
    username: str
    recorded_since: Annotated[float | None, Field(
        description="Epoch seconds when the person accepted; null when no history of them is kept.")]
    spans: Annotated[list[AlarmPresenceSpan], Field(
        description="In order, not overlapping. A gap means that hestia didn't know, not that the person was home.")]


class AlarmPresenceHistory(BaseModel):
    model_config = _READ
    recorded_since: Annotated[float | None, Field(
        description="Epoch seconds when the signed-in person accepted; null when no history of them is kept, "
                    "and then people is empty.")]
    can_accept: Annotated[bool, Field(
        description="Whether the signed-in person belongs to the alarm's household. Only then can they accept, and "
                    "only while they do are they and the others shown to each other.")]
    retention_days: Annotated[int, Field(description="Older history is deleted.")]
    start: Annotated[float, Field(description="Epoch seconds: the start of the period.")]
    end: Annotated[float, Field(description="Epoch seconds: the end of the period, which is now.")]
    people: Annotated[list[AlarmPresenceHistoryPerson], Field(description="Sorted by username.")]


class AlarmPresenceHistoryConsent(BaseModel):
    model_config = _READ
    ok: Literal[True]
    recorded_since: Annotated[float | None, Field(description="Epoch seconds when the person accepted; null after DELETE.")]


_PUSH_UUID = r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$"


class AlarmPushUnregisterRequest(BaseModel):
    model_config = _STRICT
    device_install_id: Annotated[str, Field(pattern=_PUSH_UUID)]
    registration_id: Annotated[str, Field(
        default=None, pattern=_PUSH_UUID, json_schema_extra=_OMIT,
        description="An opaque random id that the app makes for each sign-in. POST stores it exactly as sent, and "
                    "without it clears a stored one. Alerts carry it as registration_id, in the FCM data or beside "
                    "aps. DELETE with it removes only the registration that has exactly this id, and still answers "
                    f"ok if there is none. Accepted from {PUSH_REGISTRATION_VERSION_LABEL}.")] = None


class AlarmApnsRegistration(AlarmPushUnregisterRequest):
    provider: Literal["apns"]
    token: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]
    env: Literal["sandbox", "production"]


class AlarmFcmRegistration(AlarmPushUnregisterRequest):
    provider: Literal["fcm"]
    token: Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[!-~]+$")]


class AlarmPushRegisterRequest(RootModel[Annotated[
    AlarmApnsRegistration | AlarmFcmRegistration, Field(discriminator="provider"),
]]):
    pass


_ALARM_MODELS = (
    AlarmPresenceRequest, AlarmModeRequest, AlarmSensor, AlarmQuietHours,
    AlarmSettingsRequest, AlarmAckRequest, AlarmMemberPresence, AlarmEventRecord, AlarmStatus,
    AlarmSettings, AlarmEventsPage, AlarmOk, AlarmPresenceResult, AlarmModeResult,
    AlarmSettingsResult, AlarmAckResult, AlarmAckAllRequest, AlarmAckAllResult,
    AlarmPushRegisterRequest, AlarmPushUnregisterRequest,
    AlarmPresenceDevice, AlarmDevicesPage, AlarmOwnPresenceDevice, AlarmOwnDevicesPage,
    AlarmDeviceUnenrollRequest, AlarmDeviceUnenrollResult,
    AlarmPresenceWithdrawal, AlarmUncountedMember, AlarmMemberLeaveOutRequest, AlarmMemberLeaveOutResult,
    AlarmPresenceSpan, AlarmPresenceHistoryPerson, AlarmPresenceHistory, AlarmPresenceHistoryConsent,
)

class McpConsentDecisionRequest(BaseModel):
    """POST /api/mcp-oauth/consent/approve and /deny: the opaque pending request id from the page fragment."""

    model_config = _STRICT
    request: Annotated[str, Field(min_length=1, max_length=128)]


class McpConsentScope(BaseModel):
    model_config = _READ
    scope: str
    description: str


class McpConsentRequestView(BaseModel):
    """GET /api/mcp-oauth/consent: what the signed-in user is asked to approve."""

    model_config = _READ
    client_name: str
    scopes: list[McpConsentScope]
    redirect_host: str
    expires_at: float


class McpConsentDecision(BaseModel):
    """Where the browser goes next: the client's callback with a code, or with error=access_denied."""

    model_config = _READ
    redirect_to: str


class McpClientCreateRequest(BaseModel):
    """POST /api/mcp-oauth/clients. ``preset`` adds the assistant's callback; ``redirect_uris`` adds more."""

    model_config = _STRICT
    name: Annotated[str, Field(min_length=1, max_length=80)]
    preset: Literal["claude", "chatgpt", "custom"]
    redirect_uris: Annotated[list[Annotated[str, Field(min_length=1, max_length=2048)]],
                             Field(default=None, max_length=5, json_schema_extra=_OMIT)] = None
    auth_method: Literal["client_secret_basic", "client_secret_post"]
    allow_receipts: Annotated[bool, Field(
        default=None, json_schema_extra=_OMIT,
        description=f"From {MCP_RECEIPTS_VERSION_LABEL}: whether the client may be granted hestia.receipts.write. "
                    "Needs X-Hestia-Contract-Version. Omitted means no.")] = None
    allow_automations: Annotated[bool, Field(
        default=None, json_schema_extra=_OMIT,
        description=f"From {MCP_AUTOMATIONS_VERSION_LABEL}: whether the client may be granted "
                    "hestia.automations.write. Needs X-Hestia-Contract-Version. Omitted means no.")] = None
    allow_devices: Annotated[bool, Field(
        default=None, json_schema_extra=_OMIT,
        description=f"From {ASSISTANT_DEVICES_VERSION_LABEL}: whether the client may be granted hestia.devices.write. "
                    "By default, such a client gets no scope for the budget or receipts, so allow_receipts with it is "
                    "refused unless allow_devices_with_budget is also set. "
                    "Needs X-Hestia-Contract-Version. Omitted means no.")] = None
    allow_devices_with_budget: Annotated[bool, Field(
        default=None, json_schema_extra=_OMIT,
        description=f"From {MCP_COMBINED_CLIENT_VERSION_LABEL}: explicit administrator opt-in allowing a client with "
                    "allow_devices to also receive budget and receipt scopes (and allow_receipts when set). "
                    "Refused without allow_devices and for members. Needs X-Hestia-Contract-Version. "
                    "Omitted means no.")] = None


class McpClient(BaseModel):
    model_config = _READ
    client_id: str
    name: str
    auth_method: Literal["client_secret_basic", "client_secret_post"]
    redirect_uris: list[str]
    scopes: list[str]
    created_by: str
    created_at: float
    revoked_at: float | None
    owner: Annotated[str | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="The only person who can use this client, or null: everybody can. "
                    f"Omitted before {MCP_MEMBERS_VERSION_LABEL}.")] = None


class McpClients(BaseModel):
    model_config = _READ
    clients: list[McpClient]


class McpClientCreated(BaseModel):
    """The new client and its secret. The secret is shown once and only its hash is stored."""

    model_config = _READ
    client: McpClient
    client_secret: str


class McpClientRevokeRequest(BaseModel):
    model_config = _STRICT
    client_id: Annotated[str, Field(min_length=1, max_length=128)]


class McpGrant(BaseModel):
    model_config = _READ
    id: str
    client_id: str
    client_name: str
    username: str
    scopes: list[str]
    created_at: float
    last_used_at: float | None


class McpGrants(BaseModel):
    model_config = _READ
    grants: list[McpGrant]


class McpGrantRevokeRequest(BaseModel):
    model_config = _STRICT
    grant_id: Annotated[str, Field(min_length=1, max_length=128)]


_MCP_MODELS = (
    McpConsentDecisionRequest, McpConsentScope, McpConsentRequestView, McpConsentDecision,
    McpClientCreateRequest, McpClient, McpClients, McpClientCreated, McpClientRevokeRequest,
    McpGrant, McpGrants, McpGrantRevokeRequest,
)

_EVENT_MODELS = (AuditEvent, AuditFeed, Scene, DeviceStatePatch, GlobalsPatch,
                 DiscoveryChangedEvent, StateEvent, ActivityEvent, GlobalsEvent, KlimaEvent,
                 AlarmLiveEvent)


# ---- auth (login / whoami / logout) ----------------------------------------
class LoginRequest(BaseModel):
    """POST /api/login body. ``bearer: true`` opts a native client into a token in the response (which
    it then sends as ``Authorization: Bearer``); the browser omits it and relies on the httponly cookie."""

    model_config = ConfigDict(extra="forbid")
    user: str
    password: str
    bearer: Annotated[bool, Field(default=None, json_schema_extra=_OMIT)] = None


class LoginSuccess(BaseModel):
    """200 from /api/login. ``token`` is present ONLY when the request set ``bearer: true``."""

    model_config = ConfigDict(extra="forbid")
    ok: bool
    user: str
    token: Annotated[str, Field(default=None, json_schema_extra=_OMIT)] = None


class WhoAmI(BaseModel):
    """GET /api/whoami — the caller's identity + RBAC role; both null when auth is off (loopback/dev)."""

    model_config = _READ
    user: str | None
    role: str | None


class OwnBudgetCapabilities(BaseModel):
    model_config = _READ
    permissions: list[str]
    can_view: bool
    can_use_receipts: bool
    can_manage_devices: bool


class DelegatedReceiptCapabilities(BaseModel):
    model_config = _READ
    permissions: list[str]
    can_use: bool


class DelegatedBudgetCapabilities(BaseModel):
    """Budget access delegated to the actor on its sole target ledger; it never names the owner."""

    model_config = _READ
    permissions: list[str]
    can_view: bool
    can_use_receipts: bool
    can_edit: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="Whether the actor may edit the shared budget (budget.edit). Sent only from 0.95.0; older "
                    "versions omit the key and never list budget.edit in permissions.",
    )] = False


class MeCapabilities(BaseModel):
    """Effective permissions for the authenticated actor; delegated responses never name an owner."""

    model_config = _READ
    user: str | None
    actor_tag: Annotated[str, Field(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$")] | None
    installation_permissions: list[str]
    own_budget: OwnBudgetCapabilities | None
    delegated_receipts: DelegatedReceiptCapabilities | None
    household_available: bool
    delegated_budget: Annotated[DelegatedBudgetCapabilities | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="Delegated budget.* grants on the actor's sole target ledger, or null. Sent only when "
                    "X-Hestia-Contract-Version is 0.87.0 or later; older or absent versions omit the key.",
    )] = None
    alarm_own_devices: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="Whether GET /api/alarm/devices answers this session with at least its own enrolled presence "
                    f"devices. Sent only from {ALARM_OWN_DEVICES_VERSION_LABEL}.",
    )] = False


class AuthFeatures(BaseModel):
    model_config = _READ
    auth_contract: Annotated[int, Field(ge=2)]
    features: list[str]
    qr_origin: str | None
    receipt_device_transaction_search: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="Whether the installation has enabled receipt device transaction search. Available from 0.71.0.",
    )] = False
    receipt_device_evidence: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="Whether the installation has enabled receipt device evidence attachment. Available from 0.74.0.",
    )] = False
    receipt_device_group_detail: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="Whether the installation supports receipt device group detail. Available from 0.81.0.",
    )] = False
    budget_delegated_read: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="Whether native device tokens can carry delegated budget reads. Available from 0.87.0.",
    )] = False
    budget_native_edit: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="Whether native device tokens can carry budget.edit and call the analytics write routes "
                    "(except inbox-mark). Available from 0.95.0.",
    )] = False
    device_token_renewal: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="Whether a phone can send an ended or revoked prior_token to get a new device token. Available from "
                    f"{PHONE_RENEWAL_VERSION_LABEL}. Check this before you send that version to the exchange: an older "
                    "server doesn't know the version and answers 400 to presence_opt_in.",
    )] = False
    device_token_renewal_retry: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="Whether retrying a lost renewal answer for an ended prior_token rotates its unused successor in "
                    f"place instead of issuing a second device without presence.report. Available from "
                    f"{PHONE_RENEWAL_RETRY_VERSION_LABEL}.",
    )] = False
    device_token_hard_ttl_renewal: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="Whether rotating a live prior_token with a native session starts its 180-day hard limit anew "
                    f"from the renewal time. Available from {CREDENTIAL_RENEW_LIMIT_VERSION_LABEL}.",
    )] = False
    device_token_presence_only: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="Whether POST /api/auth/device-token can issue, rotate, and renew a self-bound "
                    "presence.report-only device token for an account without a budget target (including when budget "
                    f"or receipt HTTP support is disabled). Available from {PRESENCE_ONLY_EXCHANGE_VERSION_LABEL}.",
    )] = False


class AuthErrorDetail(BaseModel):
    model_config = _READ
    code: str


class AuthError(BaseModel):
    model_config = _READ
    error: AuthErrorDetail


class QrCodeRequest(BaseModel):
    model_config = _STRICT
    origin: str


class QrCodeResult(BaseModel):
    model_config = _READ
    qr_payload: str


class QrRedeemRequest(BaseModel):
    model_config = _STRICT
    origin: str
    code: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{19}$")]


class QrRedeemSuccess(BaseModel):
    model_config = _READ
    ok: Literal[True]
    user: str
    token: str


class AuthDeviceTokenRequest(BaseModel):
    model_config = _STRICT
    device_name: Annotated[str, Field(min_length=1, max_length=64)]
    prior_token: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT, description=(
        "The last device token of this phone. A live one is rotated: token_id stays, and its permissions never grow. "
        f"From {PHONE_RENEWAL_VERSION_LABEL} it may also have ended or been revoked. The answer is then a new token "
        "with a new token_id, and the app replaces the old one with it. The new one has presence.report only if "
        "presence_opt_in is true and the old one still had it when it ended. If the app asked for it and the answer "
        "doesn't have it, this phone is out of the alarm: it was removed, its token was revoked (also by a new "
        "password, a disabled account or a changed role), or an earlier answer to the same request got lost. The app "
        "then tells the person and never asks for presence again by itself. Only the person turns it on again, with an "
        "exchange that has presence_opt_in and no prior_token. If no permission is left, the answer is 403 "
        "budget_forbidden. An unknown token, or one of another person or budget, gives 409 device_token_prior_invalid. "
        f"So does an ended or revoked one before {PHONE_RENEWAL_VERSION_LABEL}. After this 409, leave out prior_token "
        "and presence_opt_in, because the phone may have been removed from the alarm. "
        f"From {PHONE_RENEWAL_RETRY_VERSION_LABEL}, if an ended unrevoked token is sent again and the successor from "
        "its earlier renewal is still live, unused, and enrolled, the server rotates that successor in place instead of "
        "creating a second device without presence.report. Send one request at a time, keep the ended token until the "
        "new one has been accepted once, and send the ended token again after device_token_invalid (in case the first "
        "request was handled after the retry). A lost answer to rotating a live token still cannot be repaired with "
        f"{PHONE_RENEWAL_RETRY_VERSION_LABEL}. Calling with presence_opt_in false on an ended "
        "presence-only token (or when its unused successor still exists) drops the enrollment and revokes it before "
        "answering 403 budget_forbidden; a member who has lost every permission on the budget at all still gets 403 "
        "before this runs, leaving the phone enrolled."))] = None
    presence_opt_in: Annotated[bool, Field(
        description="From 0.90.0, request presence.report and enroll the device when true. "
                    "Omit or send false to exchange without presence. A person may have several reporting "
                    "devices; they are away as soon as one of them reports away.",
        json_schema_extra=_OMIT,
    )] = False


class AuthDeviceTokenResult(BaseModel):
    model_config = _READ
    token: str
    token_id: Annotated[str, Field(
        description="Stays the same if a live prior_token was rotated, or from "
                    f"{PHONE_RENEWAL_RETRY_VERSION_LABEL} if a lost renewal answer rotated the unused successor in "
                    "place. Otherwise it is new, also after a prior_token that had ended or was revoked.")]
    scope: Literal["receipts", "device"]
    actor: str
    owner: str
    owner_key: Annotated[str, Field(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$")]
    issued_permissions: list[str]
    expires_at: str


class OkResult(BaseModel):
    """A bare ``{ok: true}`` acknowledgement (e.g. /api/logout)."""

    model_config = ConfigDict(extra="forbid")
    ok: bool


_AUTH_MODELS = (
    LoginRequest, LoginSuccess, WhoAmI, OwnBudgetCapabilities, DelegatedReceiptCapabilities,
    DelegatedBudgetCapabilities, MeCapabilities, AuthFeatures, AuthErrorDetail, AuthError, QrCodeRequest, QrCodeResult,
    QrRedeemRequest, QrRedeemSuccess, AuthDeviceTokenRequest, AuthDeviceTokenResult, OkResult,
)


# ---- user management + engineering observability ----------------------------
# Admin account administration (/api/users*), the self-service password change (/api/me/password,
# viewer floor — any signed-in user, with the CURRENT password verified), and two admin read-only
# diagnostics (/api/rf433, /api/db/stats). Request DTOs are pinned to the authoritative validators
# (web._username_error / web._password_error / store_sql.ROLE_RANK) by the binding tests.
Role = Literal["viewer", "operator", "admin"]  # the three RBAC roles (store_sql.ROLE_RANK keys)


class AddUserRequest(BaseModel):
    """POST /api/users — admin: create an account. ``username`` non-empty, ≤ 64 chars, no ``|`` or ``/``
    (the session token is ``username|expiry``); ``password`` 8..1024; ``role`` one of the three. A
    duplicate username is a 409 (never an overwrite)."""

    model_config = _STRICT
    username: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^|/]+$")]
    password: Annotated[str, Field(min_length=8, max_length=1024)]
    role: Role


class SetRoleRequest(BaseModel):
    """POST /api/users/role — admin: change ANOTHER user's role. Refuses self (no self-demote) and the
    last enabled admin (server-enforced). ``username`` only has to be non-empty (it names an existing
    account, so the create-time char rules don't re-apply)."""

    model_config = _STRICT
    username: Annotated[str, Field(min_length=1)]
    role: Role


class SetDisabledRequest(BaseModel):
    """POST /api/users/disabled — admin: enable/disable ANOTHER account. Refuses self + the last enabled admin."""

    model_config = _STRICT
    username: Annotated[str, Field(min_length=1)]
    disabled: bool


class ResetPasswordRequest(BaseModel):
    """POST /api/users/reset-password — admin: set ANOTHER user's password (no current-password check).
    Refuses self (an admin rotates their OWN credential via /api/me/password, which verifies the current
    one). NOTE the field is ``new`` (not ``password``)."""

    model_config = _STRICT
    username: Annotated[str, Field(min_length=1)]
    new: Annotated[str, Field(min_length=8, max_length=1024)]


class ChangePasswordRequest(BaseModel):
    """POST /api/me/password — the signed-in user changes their OWN password. ``current`` is verified
    (a stolen cookie alone can't rotate it) before the ``new`` hash is written. ``new`` is 8..1024."""

    model_config = _STRICT
    current: str
    new: Annotated[str, Field(min_length=8, max_length=1024)]


class UserRow(BaseModel):
    """One account in the admin user list (``store_sql.list_users``) — username / role / disabled,
    NEVER the password hash."""

    model_config = _READ
    username: str
    role: Role
    disabled: bool


class UsersList(BaseModel):
    """GET /api/users — every account (admin). ``users`` is always present; there is NO top-level ``ok``."""

    model_config = ConfigDict(extra="forbid")
    users: list[UserRow]


# A decoded-433 field value: rf433._keep_field admits only FINITE str/int/float/bool scalars.
Rf433Value = bool | int | float | str


class Rf433Device(BaseModel):
    """One discovered 433 MHz device (``rf433.Rf433Registry.snapshot``). ``fields`` is the last decoded
    packet's JSON-safe scalars (rtl_433 ``time``/``mic`` noise stripped). All five keys are always present."""

    model_config = _READ
    key: str
    first_seen: float
    last_seen: float
    count: int
    fields: dict[str, Rf433Value]


class Rf433Feed(BaseModel):
    """GET /api/rf433 — every decoded 433 device, newest-seen first (admin observability). ``devices`` is
    ``[]`` until the local-433 feeder is running."""

    model_config = ConfigDict(extra="forbid")
    devices: list[Rf433Device]


class DbStats(BaseModel):
    """GET /api/db/stats — SQLite on-disk size + per-table row counts (admin). ``tables`` maps each
    tracked table name to its current row count."""

    model_config = _READ
    file_bytes: int
    tables: dict[str, int]


class GrantSelection(BaseModel):
    model_config = _STRICT
    permission_id: str
    target_owner: str | None


class GrantCatalogEntry(BaseModel):
    model_config = _READ
    permission_id: str
    domain: str
    storage_scope: Literal["installation", "owner"]
    delegation: Literal["self_only", "delegable"] | None
    requires: list[str]
    device_eligible: bool
    label: str
    protected: bool


class UserGrantsResult(BaseModel):
    model_config = _READ
    phase: str
    username: str
    budget_owner: bool
    budget_owners: list[str]
    catalog: list[GrantCatalogEntry]
    direct: list[GrantSelection]
    effective: list[GrantSelection]


class UpdateUserGrantsRequest(BaseModel):
    model_config = _STRICT
    username: str
    grants: list[GrantSelection]


class UpdateUserGrantsResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    phase: str


_USER_MODELS = (AddUserRequest, SetRoleRequest, SetDisabledRequest, ResetPasswordRequest,
                ChangePasswordRequest, UserRow, UsersList, Rf433Device, Rf433Feed, DbStats,
                GrantSelection, GrantCatalogEntry, UserGrantsResult, UpdateUserGrantsRequest,
                UpdateUserGrantsResult)


class CalendarDate(BaseModel):
    """All-day calendar date; an event's end date is exclusive."""

    model_config = _STRICT
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


class CalendarDateTime(BaseModel):
    """An RFC3339 instant, optionally expressed in an IANA time zone."""

    model_config = _STRICT
    dateTime: str
    timeZone: Annotated[str, Field(default=None, json_schema_extra=_OMIT)] = None


CalendarTime = CalendarDate | CalendarDateTime


class CalendarCancelledInstance(BaseModel):
    model_config = _STRICT
    originalStartTime: CalendarTime
    status: Literal["cancelled"]


class CalendarInstance(BaseModel):
    model_config = _STRICT
    originalStartTime: CalendarTime
    start: CalendarTime
    end: CalendarTime
    endTimeUnspecified: bool = False
    summary: str = ""
    description: str = ""
    location: str = ""
    status: Literal["confirmed", "tentative"] = "confirmed"
    transparency: Literal["opaque", "transparent"] = "opaque"
    visibility: Literal["default", "public", "private", "confidential"] = "default"


class CalendarPayload(BaseModel):
    """Portable core content; recurrence remains an unexpanded RFC5545 series.

    The event codec validates dates, time zones, rule semantics and exceptions.
    Invitations, alarms and provider presentation fields are outside this contract.
    """

    model_config = _STRICT
    start: CalendarTime
    end: CalendarTime
    endTimeUnspecified: bool = Field(default=False, description="The end is unknown; end holds a compatibility placeholder (same instant, or next day for all-day).")
    summary: str = ""
    description: str = ""
    location: str = ""
    recurrence: list[str] = Field(default_factory=list)
    exceptions: list[CalendarCancelledInstance | CalendarInstance] = Field(default_factory=list)
    status: Literal["confirmed", "tentative", "cancelled"] = "confirmed"
    transparency: Literal["opaque", "transparent"] = "opaque"
    visibility: Literal["default", "public", "private", "confidential"] = "default"


class CalendarCreateRequest(BaseModel):
    model_config = _STRICT
    group: str
    payload: CalendarPayload
    idempotency_key: Annotated[str, Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$",
        description="Stable per-draft create key, reused after an uncertain response. Reuse with different content returns 409; retries never restore deleted events.")]


class CalendarUpdateRequest(BaseModel):
    model_config = _STRICT
    group: str
    payload: CalendarPayload
    id: Annotated[str, Field(min_length=1)]
    revision: Annotated[int, Field(ge=1)]


class CalendarDeleteRequest(BaseModel):
    model_config = _STRICT
    group: str
    id: Annotated[str, Field(min_length=1)]
    revision: Annotated[int, Field(ge=1)]


class CalendarEvent(BaseModel):
    model_config = _READ
    id: str
    group_id: str
    uid: str
    payload: CalendarPayload
    revision: int
    deleted: bool
    modified_at: float


class CalendarGroup(BaseModel):
    model_config = _READ
    id: str


class CalendarEndpointStatus(BaseModel):
    model_config = _READ
    id: str
    group_id: str
    enabled: bool
    last_success: float | None
    last_error: str | None


class CalendarPendingOperation(BaseModel):
    model_config = _READ
    endpoint_id: str
    event_id: str
    revision: int
    attempts: int
    next_attempt: float
    last_error: str | None


class CalendarSyncStatus(BaseModel):
    model_config = _READ
    endpoints: list[CalendarEndpointStatus]
    pending: list[CalendarPendingOperation]


class Calendars(BaseModel):
    model_config = _READ
    enabled: bool
    groups: list[CalendarGroup]
    events: list[CalendarEvent]
    status: CalendarSyncStatus


class CalendarExpandedInstance(BaseModel):
    model_config = _READ
    instance_id: str = Field(description="Unique within this response and stable across calls. Series use event_id/original-start, where all-day dates use YYYY-MM-DD and timed slots use their canonical UTC instant; moved exceptions retain the original slot ID. Single events use event_id.")
    event_id: str
    revision: Annotated[int, Field(ge=1)]
    group: str
    summary: str
    location: str
    start: CalendarTime
    end: CalendarTime
    all_day: bool
    status: Literal["confirmed", "tentative"]
    recurrence_id: CalendarTime | None = Field(description="Original series slot; null for a non-recurring event.")


class CalendarInstances(BaseModel):
    model_config = _READ
    enabled: bool
    groups: list[CalendarGroup]
    instances: list[CalendarExpandedInstance] = Field(max_length=2000)
    truncated: bool = Field(description="True when matching instances were omitted at the 2000-instance cap or an event could not be fully expanded within compatibility and work limits.")


class CalendarSaved(BaseModel):
    model_config = _READ
    ok: Literal[True]
    event: CalendarEvent


class CalendarError(BaseModel):
    model_config = _READ
    error: str


_CALENDAR_MODELS = (CalendarCreateRequest, CalendarUpdateRequest, CalendarDeleteRequest,
                    Calendars, CalendarInstances, CalendarSaved, CalendarError)


BudgetId = Annotated[str, Field(min_length=1, max_length=128)]
BudgetVersion = Annotated[int, Field(ge=1)]
BudgetConfirmedKind = Literal["current", "savings", "credit_card", "other"]


class BudgetSelectionRequest(BaseModel):
    """Select one owned, configured account using its current control version."""

    model_config = _STRICT
    account_id: BudgetId
    selected: bool
    expected_version: BudgetVersion


class BudgetKindRequest(BaseModel):
    """Explicitly confirm an owned account's kind without inferring it from currency."""

    model_config = _STRICT
    account_id: BudgetId
    kind: BudgetConfirmedKind
    expected_version: BudgetVersion


def _check_credit_limit_amount(value: str) -> str:
    from .budget.store import parse_credit_limit_amount
    parse_credit_limit_amount(value)
    return value


BudgetCreditLimitAmount = Annotated[
    str,
    Field(min_length=1, max_length=80, pattern=r"^[0-9]+(?:\.[0-9]+)?$"),
    AfterValidator(_check_credit_limit_amount),
]
BudgetCreditLimitCurrency = Annotated[str, Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")]


class BudgetCreditLimitValue(BaseModel):
    """Positive decimal limit (> 0, <= 10,000,000) paired with its 3-letter ISO currency code."""

    model_config = _STRICT
    amount: BudgetCreditLimitAmount
    currency: BudgetCreditLimitCurrency


class BudgetCreditLimitRequest(BaseModel):
    """Set or clear an owner-configured credit limit and currency for card debt calculation."""

    model_config = _STRICT
    account_id: BudgetId
    credit_limit: BudgetCreditLimitValue | None
    expected_version: BudgetVersion


def _check_account_holder(value):
    from .budget.account_holder import parse_holder
    if parse_holder({"kind": value.kind, "name": value.name}) is None:
        raise ValueError("a person needs a printable name without outer or repeated spaces; joint has none")
    return value


class BudgetAccountHolderValue(BaseModel):
    """joint has no name. A person's name is free text that everybody on the ledger reads, not a login."""

    model_config = _STRICT
    kind: Literal["person", "joint"]
    name: Annotated[str, Field(min_length=1, max_length=40)] | None


class BudgetAccountHolderRequest(BaseModel):
    """Set or clear whose account it is. A label only: it changes no access and no amount."""

    model_config = _STRICT
    account_id: BudgetId
    holder: Annotated[BudgetAccountHolderValue, AfterValidator(_check_account_holder)] | None
    expected_version: BudgetVersion


class BudgetConnectionStateRequest(BaseModel):
    """Pause or resume a local connection; no provider session is created or closed."""

    model_config = _STRICT
    connection_id: BudgetId
    paused: bool
    expected_version: BudgetVersion


class BudgetBackgroundSelectionRequest(BaseModel):
    """Opt one owned connection in or out of unattended acquisition; the global flag never implies it."""

    model_config = _STRICT
    connection_id: BudgetId
    enabled: bool
    expected_version: BudgetVersion


BudgetOperation = Literal["transactions", "balances"]


class BudgetRefreshRequest(BaseModel):
    """Queue one owner refresh; omitted account/operation means every selected component."""

    model_config = _STRICT
    connection_id: BudgetId
    expected_version: BudgetVersion
    account_id: BudgetId | None = None
    operation: BudgetOperation | None = None


class BudgetConsentStartRequest(BaseModel):
    """Start one browser-bound consent for an explicitly configured connection."""

    model_config = _STRICT
    connection_id: BudgetId
    expected_version: BudgetVersion
    intent: Literal["connect", "renew"]


class BudgetConsentFlowRequest(BaseModel):
    model_config = _STRICT
    flow_id: Annotated[str, Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")]


class BudgetConsentFlow(BaseModel):
    """Safe local browser-flow state; no provider identifiers or credentials."""

    model_config = _READ
    id: str
    connection_id: str
    intent: Literal["connect", "renew"]
    status: str
    error: str | None
    created_at: float
    expires_at: float
    candidate_consent_id: str | None


class BudgetConsent(BaseModel):
    model_config = _READ
    id: str
    connection_id: str
    provenance: Literal["hestia_created"]
    status: Literal["UNADOPTED", "ACTIVE", "RETIRED"]
    valid_until: float | None
    generation: int
    created_at: float


class BudgetConsentPending(BaseModel):
    model_config = _READ
    pending: list[BudgetConsentFlow]


class BudgetConsents(BaseModel):
    model_config = _READ
    consents: list[BudgetConsent]


class BudgetConsentRenewalReminder(BaseModel):
    """Read-only private consent-renewal status derived from stored provider valid_until and attention."""

    model_config = _READ
    connection_id: str
    bank_name: str
    valid_until: float | None
    seconds_remaining: int | None
    days_remaining: int | None
    status: Literal["attention_required", "expired", "due_soon", "healthy", "unknown_expiry"]
    active_milestone: int | Literal["attention"] | None
    reminder_due: bool
    paused: bool
    attention: str | None
    destination_kind: Literal["owner_inbox", "owner_push", "owner_email"]
    rule_version: int


class BudgetConsentRenewalReminders(BaseModel):
    """Owner-private consent renewal reminders evaluated on demand; no bank requests or delivery."""

    model_config = _READ
    evaluated_at: float
    lead_days: list[int]
    rule_version: int
    reminders: list[BudgetConsentRenewalReminder]


class BudgetConsentReconcileSummary(BaseModel):
    model_config = _READ
    consents_total: int
    flows_total: int
    needs_owner_review: int
    remote_close_eligible: int
    local_retire_eligible: int


class BudgetConsentReconcileConsent(BaseModel):
    """Informational consent classification; consent_id is an opaque non-reversible hash, never a provider session ID."""

    model_config = _READ
    consent_id: str
    connection_id: str
    provenance: Literal["hestia_created", "external_file", "poc_retired"]
    status: Literal["ACTIVE", "UNADOPTED", "RETIRED"]
    valid_until: float | None
    classification: str
    needs_owner_review: bool
    remote_close_eligible: bool
    local_retire_eligible: bool


class BudgetConsentReconcileFlow(BaseModel):
    """Informational consent-flow classification; flow_id and candidate_consent_id are opaque non-reversible hashes."""

    model_config = _READ
    flow_id: str
    connection_id: str
    status: str
    classification: str
    needs_owner_review: bool
    local_retire_eligible: bool
    candidate_consent_id: str | None


class BudgetConsentReconcile(BaseModel):
    """Read-only reconciliation report; *_eligible fields are informational only and trigger no deletion or remote closure."""

    model_config = _READ
    evaluated_at: float
    retention_days: int
    rule_version: int
    summary: BudgetConsentReconcileSummary
    consents: list[BudgetConsentReconcileConsent]
    flows: list[BudgetConsentReconcileFlow]


class BudgetConsentStarted(BaseModel):
    model_config = _READ
    ok: Literal[True]
    flow_id: str
    authorization_url: str
    expires_at: float


class BudgetConsentCompleted(BaseModel):
    model_config = _READ
    ok: Literal[True]
    flow_id: str
    status: str = Field(description="adopted, reconciliation_required or exchange_uncertain; never replay an uncertain exchange.")
    consent: BudgetConsent | None = None
    error: str | None = None


class BudgetConsentCanceled(BaseModel):
    model_config = _READ
    ok: Literal[True]
    flow_id: str
    status: str = Field(description="canceled, or the unchanged terminal flow status when cancellation is no longer applicable.")


class BudgetComponentStatus(BaseModel):
    """Independent API freshness and effective component/shared retry policy."""

    model_config = _READ
    last_attempt: float | None
    last_success: float | None
    last_error: str | None
    failures: int
    next_attempt: float
    state: str = Field(description="Currently blocked, running, error, deferred, never, ready or ok; clients must handle future values.")
    retry_at: float | None
    suspended: bool
    stale: bool
    age_seconds: float | None
    stale_after_seconds: int


class BudgetComponents(BaseModel):
    model_config = _READ
    transactions: BudgetComponentStatus
    balances: BudgetComponentStatus


class BudgetAccountDisplay(BaseModel):
    """Allowlisted display labels and their provenance, never bank account identity."""

    model_config = _READ
    product: str | None
    currency: str | None
    masked_suffix: str | None
    source: str = Field(description="Currently offline_import; clients must handle future values.")
    observed_at: float = Field(description="Time of the last accepted metadata patch; preserved fields can be older.")
    imported_at: float


class BudgetAccountCreditLimit(BaseModel):
    model_config = _READ
    amount: str
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class BudgetAccountHolder(BaseModel):
    model_config = _READ
    kind: str = Field(description="person or joint; clients must handle future values.")
    name: str | None = Field(description="Free text from the owner, null for a joint account.")


class BudgetAccount(BaseModel):
    """Owner-visible control metadata; opaque local IDs never reveal bank identities."""

    model_config = _READ
    id: str
    connection: str
    configured: bool
    selected: bool
    active: bool
    paused: bool
    control_version: int
    kind: str = Field(description="Stored account kind; clients must handle future values.")
    kind_confirmed_at: float | None
    kind_confirmed_by: str | None
    kind_confirmation_origin: str | None
    components: BudgetComponents
    display: BudgetAccountDisplay | None = None
    observed_balance_currencies: list[str] = Field(default_factory=list,
        description="Sorted unique currencies from current stored API balances only; independent of declared display currency.")
    credit_limit: Annotated[BudgetAccountCreditLimit | None, Field(default=None, json_schema_extra=_OMIT)] = None
    holder: Annotated[BudgetAccountHolder | None, Field(default=None, json_schema_extra=_OMIT, description=(
        "The account holder, or null when unassigned. "
        f"Existing routes omit it before {ACCOUNT_HOLDER_VERSION_LABEL}."))] = None
    closed: Annotated[bool, Field(default=False, json_schema_extra=_OMIT, description=(
        "Whether the account no longer exists at the bank. It isn't read any more, so its balances are old and stay as "
        f"they were. Omitted before {ACCOUNT_CLOSED_VERSION_LABEL}."))] = False


BudgetAttention = Literal["authorization", "invalid_session", "expired_session", "session_mismatch", "configuration"]


class BudgetConnection(BaseModel):
    model_config = _READ
    id: str
    enabled: bool
    paused: bool
    background_enabled: bool
    attention: BudgetAttention | None = Field(description="Unattended acquisition stopped until an explicit "
                                                          "owner refresh succeeds; reconnect may be required.")
    control_version: int
    bank_name: str
    country: str
    valid_until: float | None
    renewal_due: bool
    last_attempt: float | None
    last_success: float | None
    last_error: str | None


class BudgetCapabilities(BaseModel):
    """Implemented surfaces; refresh/background_polling follow the default-off executor flags."""

    model_config = _READ
    stored_reads: bool
    account_controls: bool
    refresh: bool
    background_selection: bool
    background_polling: bool
    consent: bool
    analytics: Annotated[bool, Field(default=False, json_schema_extra=_OMIT)] = False
    receipt_transaction_search: Annotated[bool, Field(default=False, json_schema_extra=_OMIT)] = False


class BudgetConnections(BaseModel):
    model_config = _READ
    connections: list[BudgetConnection]
    capabilities: BudgetCapabilities
    receipt_link_check_failing: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT, description=(
            "True while the check of the links between receipts and payments keeps failing after a bank import. Some "
            "links may then be out of date, but the bank data itself is fine. Omitted for a delegate, and before "
            f"{RECEIPT_LINK_CHECK_VERSION_LABEL} in X-Hestia-Contract-Version."))] = False


class BudgetAccounts(BaseModel):
    model_config = _READ
    accounts: list[BudgetAccount]


class BudgetSharedState(BaseModel):
    model_config = _READ
    next_attempt: float
    retry_at: float | None
    suspended: bool


class BudgetAccountStatus(BaseModel):
    model_config = _READ
    id: str
    enabled: bool
    configured: bool
    paused: bool
    control_version: int
    kind: str
    kind_confirmed_at: float | None
    last_attempt: float | None
    last_success: float | None
    last_error: str | None
    components: BudgetComponents


class BudgetConnectionStatus(BaseModel):
    model_config = _READ
    connection: str
    owner: str
    enabled: bool
    paused: bool
    control_version: int
    selection_policy_version: Annotated[int, Field(ge=1)]
    configured_accounts: int
    selected_accounts: int
    transactions: int
    unresolved: int
    uncertain_transactions: int
    offline_imports: int
    offline_transactions: int
    offline_unresolved: int
    last_attempt: float | None
    last_success: float | None
    next_attempt: float
    last_error: str | None
    failures: int
    valid_until: float | None
    request_limits: Annotated[BudgetSharedState, Field(
        default=None, json_schema_extra=_OMIT,
        description="The owner's shared request-limit state. Omitted from a delegated read (0.87.0), whose "
                    "component freshness then ignores it too.",
    )] = None
    renewal_due: bool
    accounts: list[BudgetAccountStatus]


class BudgetStatus(BaseModel):
    model_config = _READ
    status: list[BudgetConnectionStatus]


class BudgetTransaction(BaseModel):
    """Canonical booked observation; amount is an exact unsigned decimal string."""

    model_config = _READ
    entry_reference: str
    amount: str = Field(pattern=r"^[0-9]+(?:\.[0-9]+)?$")
    currency: str
    credit_debit_indicator: Literal["CRDT", "DBIT"]
    status: Literal["BOOK"]
    booking_date: str | None
    value_date: str | None
    transaction_date: str | None
    remittance_information: list[str]
    source: str = Field(description="Currently api or offline_import; clients must handle future values.")
    observed_at: float
    api_observed_at: float | None


class BudgetTransactions(BaseModel):
    """A bounded keyset page; totals cover the whole owned account."""

    model_config = _READ
    account_id: str
    transactions: list[BudgetTransaction]
    account_total: int = Field(description="Whole-account canonical booked count, independent of date filters and pagination.")
    uncertain_total: int
    next_cursor: str | None


class BudgetMoney(BaseModel):
    model_config = _READ
    amount: str = Field(pattern=r"^-?[0-9]+(?:\.[0-9]+)?$")
    currency: str


class BudgetBalance(BaseModel):
    model_config = _READ
    name: str
    balance_type: str
    balance_amount: BudgetMoney
    reference_date: str | None


class BudgetArchivedBalances(BaseModel):
    """Historical import metadata; archived values are not combined with live balances."""

    model_config = _READ
    id: str
    fetched_at: float
    imported_at: float
    balance_count: int


class BudgetBalances(BaseModel):
    model_config = _READ
    account_id: str
    balances: list[BudgetBalance]
    balances_total: int
    balances_truncated: bool
    freshness: BudgetComponentStatus
    archived_imports: list[BudgetArchivedBalances]
    archived_has_more: bool


class BudgetLimitFields(BaseModel):
    model_config = _READ
    connection: str
    suspended: bool
    retry_at: float | None
    next_attempt: float
    backoff_until: float
    lease_until: float | None
    last_attempt: float | None
    last_success: float | None
    last_request_at: float | None
    next_request_at: float


class BudgetSharedLimit(BudgetLimitFields):
    scope: Literal["connection", "application", "provider"]


class BudgetComponentLimit(BudgetLimitFields):
    scope: Literal["component"]
    account: str
    operation: Literal["transactions", "balances"]


BudgetLimit = Annotated[BudgetSharedLimit | BudgetComponentLimit, Field(discriminator="scope")]


class BudgetLimits(BaseModel):
    model_config = _READ
    limits: list[BudgetLimit]


class BudgetAccountChanged(BudgetAccount):
    changed: bool


class BudgetConnectionChanged(BudgetConnection):
    changed: bool


class BudgetAccountSaved(BaseModel):
    model_config = _READ
    ok: Literal[True]
    account: BudgetAccountChanged


class BudgetConnectionSaved(BaseModel):
    model_config = _READ
    ok: Literal[True]
    connection: BudgetConnectionChanged


BudgetJobStatus = Literal["queued", "running", "updated", "partial", "failed", "deferred", "interrupted"]


class BudgetJob(BaseModel):
    """A local intent; debits, cadence and Retry-After stay authoritative, never the job."""

    model_config = _READ
    id: str
    connection_id: str
    account_id: str | None
    operation: BudgetOperation | None
    source: Literal["manual", "poller"]
    status: BudgetJobStatus
    error: str | None
    next_attempt: float | None
    created_at: float
    started_at: float | None
    finished_at: float | None


class BudgetJobChanged(BudgetJob):
    created: bool


class BudgetRefreshAccepted(BaseModel):
    model_config = _READ
    ok: Literal[True]
    job: BudgetJobChanged


class BudgetJobs(BaseModel):
    model_config = _READ
    jobs: list[BudgetJob]


class BudgetError(BaseModel):
    model_config = _READ
    ok: Literal[False]
    error: str


class BudgetConflict(BudgetError):
    error: Literal["budget_version_conflict"]
    current: BudgetAccount | BudgetConnection


# Owner-private analytics requests are strict; read values remain forward compatible.
BudgetAnalyticsVersion = Annotated[int, Field(ge=0)]
BudgetCategoryHue = Annotated[int, Field(ge=0, le=359)]
BudgetAnalyticsFingerprint = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
BudgetAnalyticsReference = Annotated[str, Field(min_length=1, max_length=1024)]
_ROW_KEY_PATTERN = r"^[^/\x00-\x1f\x7f]{1,128}/[^\x00-\x1f\x7f]{1,1024}$"
BudgetAnalyticsRowKey = Annotated[str, Field(min_length=3, max_length=1153, pattern=_ROW_KEY_PATTERN)]
BudgetAnalyticsKind = Literal["auto", "expense", "income", "refund", "excluded"]


class BudgetAnalyticsTransactionsByKeysRequest(BaseModel):
    model_config = _STRICT
    row_keys: Annotated[list[BudgetAnalyticsRowKey], Field(min_length=1, max_length=500)]
    cursor: Annotated[str, Field(min_length=1, max_length=8192)] | None = None
    limit: Annotated[int, Field(ge=1, le=200)] = 50
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = None
    category_id: BudgetId | None = None
    kind: Literal["expense", "income", "refund", "excluded", "unclassified_credit", "transfer"] | None = None
    query: Annotated[str, Field(min_length=1, max_length=256)] | None = None


class BudgetAnalyticsCategoryCreateRequest(BaseModel):
    model_config = _STRICT
    name: Annotated[str, Field(min_length=1, max_length=80)]
    parent_id: BudgetId | None = Field(
        default=None,
        description="Parent category owned by the same user. Null is a top-level category. "
                    "On update, omit this field to leave the parent unchanged and send null to detach.",
    )


class BudgetAnalyticsCategoryUpdateRequest(BudgetAnalyticsCategoryCreateRequest):
    category_id: BudgetId
    archived: bool
    expected_version: BudgetAnalyticsVersion
    # Omitted keeps the current hue. Null selects the largest-gap automatic hue; only roots accept this field.
    color_hue: Annotated[BudgetCategoryHue | None, Field(json_schema_extra=_OMIT)] = None


class BudgetAnalyticsAnnotationRequest(BaseModel):
    model_config = _STRICT
    account_id: BudgetId
    entry_reference: BudgetAnalyticsReference
    mode: Literal["auto", "manual"]
    category_id: BudgetId | None
    kind: BudgetAnalyticsKind
    expected_version: BudgetAnalyticsVersion
    expected_fingerprint: BudgetAnalyticsFingerprint
    # Omitted leaves the stored label unchanged. Null or blank clears it. The default stays out of the
    # schema so generated clients treat the field as optional.
    label: Annotated[str | None, Field(max_length=80, json_schema_extra=_OMIT)] = None
    budget_period: Annotated[str | None, Field(
        pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$", json_schema_extra=_OMIT,
        description="The month (YYYY-MM) that an income counts towards: one of counts_towards.choices. Null returns to "
                    f"the month of its date, omitted changes nothing. Requires {INCOME_MONTH_VERSION_LABEL}.")] = None


class BudgetCategoryTranslationDeleteRequest(BaseModel):
    model_config = _STRICT
    category_id: BudgetId
    lang: BudgetLanguage


class BudgetCategoryTranslationSetRequest(BudgetCategoryTranslationDeleteRequest):
    name: Annotated[str, Field(min_length=1, max_length=80)]


class BudgetLabelTranslationDeleteRequest(BaseModel):
    model_config = _STRICT
    account_id: BudgetId
    entry_reference: BudgetAnalyticsReference
    lang: BudgetLanguage


class BudgetLabelTranslationSetRequest(BudgetLabelTranslationDeleteRequest):
    label: Annotated[str, Field(min_length=1, max_length=80)]


class BudgetCategoryTranslationImportEntry(BaseModel):
    model_config = _STRICT
    kind: Literal["category"]
    category_id: BudgetId
    lang: BudgetLanguage
    name: Annotated[str, Field(min_length=1, max_length=80)]


class BudgetLabelTranslationImportEntry(BaseModel):
    model_config = _STRICT
    kind: Literal["label"]
    account_id: BudgetId
    entry_reference: BudgetAnalyticsReference
    lang: BudgetLanguage
    label: Annotated[str, Field(min_length=1, max_length=80)]


def _preserve_invalid_translation_entry(value, handler):
    try:
        return handler(value)
    except ValidationError:
        return value


BudgetTranslationImportEntry = Annotated[
    BudgetCategoryTranslationImportEntry | BudgetLabelTranslationImportEntry,
    Field(discriminator="kind"),
    WrapValidator(_preserve_invalid_translation_entry),
]


class BudgetTranslationImportRequest(BaseModel):
    model_config = _STRICT
    entries: Annotated[list[BudgetTranslationImportEntry], Field(min_length=1, max_length=500)]


class BudgetCategoryTranslationSaved(BaseModel):
    model_config = _READ
    category_id: str
    lang: BudgetLanguage
    name: str
    changed: bool


class BudgetCategoryTranslationDeleted(BaseModel):
    model_config = _READ
    category_id: str
    lang: BudgetLanguage
    changed: bool


class BudgetLabelTranslationSaved(BaseModel):
    model_config = _READ
    account_id: str
    entry_reference: str
    lang: BudgetLanguage
    label: str
    changed: bool


class BudgetLabelTranslationDeleted(BaseModel):
    model_config = _READ
    account_id: str
    entry_reference: str
    lang: BudgetLanguage
    changed: bool


class BudgetCategoryTranslationSetResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    translation: BudgetCategoryTranslationSaved


class BudgetCategoryTranslationDeleteResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    translation: BudgetCategoryTranslationDeleted


class BudgetLabelTranslationSetResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    translation: BudgetLabelTranslationSaved


class BudgetLabelTranslationDeleteResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    translation: BudgetLabelTranslationDeleted


class BudgetTranslationImportEntryResult(BaseModel):
    model_config = _READ
    index: Annotated[int, Field(ge=0, le=499)]
    ok: bool
    changed: Annotated[bool | None, Field(default=None, json_schema_extra=_OMIT)] = None
    error: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None


class BudgetTranslationImportResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    results: list[BudgetTranslationImportEntryResult]


class BudgetAnalyticsRulePreviewRequest(BaseModel):
    model_config = _STRICT
    rule_id: BudgetId | None
    expected_version: BudgetAnalyticsVersion
    field: Literal["description", "counterparty_name", "counterparty_account", "mcc"]
    operator: Literal["contains", "equals"]
    value: Annotated[str, Field(max_length=256, json_schema_extra=_OMIT)] = ""
    counterparty_account_key: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$", json_schema_extra=_OMIT)] = None
    category_id: BudgetId | None
    kind: BudgetAnalyticsKind
    priority: Annotated[int, Field(ge=0, le=10000)]
    enabled: bool


class BudgetAnalyticsRuleSaveRequest(BaseModel):
    model_config = _STRICT
    preview_id: BudgetId


class BudgetAnalyticsLegRequest(BaseModel):
    model_config = _STRICT
    account_id: BudgetId
    entry_reference: BudgetAnalyticsReference


class BudgetAnalyticsTransferDecisionRequest(BaseModel):
    model_config = _STRICT
    decision_id: BudgetId | None = None
    debit: BudgetAnalyticsLegRequest | None = None
    credit: BudgetAnalyticsLegRequest | None = None
    action: Literal["accept", "reject", "undo"]
    expected_version: BudgetAnalyticsVersion
    source: Literal["account_identity", "heuristic", "manual"] = "manual"
    expected_debit_fingerprint: BudgetAnalyticsFingerprint | None = None
    expected_credit_fingerprint: BudgetAnalyticsFingerprint | None = None


class BudgetAnalyticsCategory(BaseModel):
    model_config = _READ
    id: str
    name: str
    display_name: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    translations: Annotated[dict[BudgetLanguage, str] | None, Field(default=None, json_schema_extra=_OMIT)] = None
    archived: bool
    version: int
    created_at: float
    updated_at: float
    parent_id: str | None
    color_hue: Annotated[BudgetCategoryHue | None, Field(json_schema_extra=_OMIT)] = None


class BudgetAnalyticsCategorySaved(BudgetAnalyticsCategory):
    changed: bool


class BudgetAnalyticsCategories(BaseModel):
    model_config = _READ
    categories: list[BudgetAnalyticsCategory]


class BudgetAnalyticsCategoryResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    category: BudgetAnalyticsCategorySaved


class BudgetAnalyticsCategoryColorSpreadRequest(BaseModel):
    model_config = _STRICT


class BudgetAnalyticsCategoryColorSpreadResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    categories: list[BudgetAnalyticsCategory]


_AnnotationBudgetPeriod = Annotated[str | None, Field(
    default=None, json_schema_extra=_OMIT,
    description=f"The month that somebody chose for this income. Omitted before {INCOME_MONTH_VERSION_LABEL}.")]


class BudgetAnalyticsAnnotationSaved(BaseModel):
    model_config = _READ
    account_id: str
    entry_reference: str
    mode: str
    category_id: str | None
    kind: str
    ledger_fingerprint: str
    version: int
    updated_at: float | None
    label: Annotated[str | None, Field(json_schema_extra=_OMIT)] = None
    display_label: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    budget_period: _AnnotationBudgetPeriod = None
    changed: bool


class BudgetAnalyticsAnnotationResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    annotation: BudgetAnalyticsAnnotationSaved


class BudgetAnalyticsRule(BaseModel):
    model_config = _READ
    id: str
    field: str
    operator: str
    value: str
    counterparty_account_key: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$", json_schema_extra=_OMIT)] = None
    inactive_reason: Annotated[
        Literal["rule_key_unavailable", "rule_key_rotated"] | None,
        Field(
            description="Set when a counterparty-account rule cannot match because its key is missing or was rotated.",
            json_schema_extra=_OMIT,
        ),
    ] = None
    category_id: str | None
    kind: str
    priority: int
    enabled: bool
    version: int
    created_at: float
    updated_at: float


class BudgetAnalyticsRuleSaved(BudgetAnalyticsRule):
    changed: bool


class BudgetAnalyticsRules(BaseModel):
    model_config = _READ
    rules: list[BudgetAnalyticsRule]


class BudgetAnalyticsRuleResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    rule: BudgetAnalyticsRuleSaved


class BudgetAnalyticsPreviewExample(BaseModel):
    model_config = _READ
    account_id: str
    entry_reference: str


class BudgetAnalyticsPreview(BaseModel):
    model_config = _READ
    preview_id: str
    expires_at: float
    affected_count: int
    examples: list[BudgetAnalyticsPreviewExample]


class BudgetAnalyticsPreviewResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    preview: BudgetAnalyticsPreview


class BudgetAnalyticsRuleBatchPreviewRequest(BaseModel):
    """Preview up to 100 rules against one snapshot. Invalid candidates store nothing."""
    model_config = _STRICT
    rules: Annotated[list[BudgetAnalyticsRulePreviewRequest], Field(min_length=1, max_length=100)]


class BudgetAnalyticsRuleBatchSaveRequest(BaseModel):
    """Save the whole batch preview or none of it. A single-rule preview id is rejected."""
    model_config = _STRICT
    preview_id: BudgetId


class BudgetAnalyticsBatchPreview(BaseModel):
    model_config = _READ
    preview_id: str
    expires_at: float
    affected_count: int
    examples: list[BudgetAnalyticsPreviewExample]
    rule_count: int


class BudgetAnalyticsBatchPreviewResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    preview: BudgetAnalyticsBatchPreview


class BudgetAnalyticsRuleBatch(BaseModel):
    model_config = _READ
    rules: list[BudgetAnalyticsRuleSaved]
    changed: bool


class BudgetAnalyticsRuleBatchResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    batch: BudgetAnalyticsRuleBatch


class BudgetAnalyticsAnnotation(BaseModel):
    model_config = _READ
    version: int
    mode: str
    category_id: str | None
    kind: str
    stale: bool
    label: Annotated[str | None, Field(json_schema_extra=_OMIT)] = None
    display_label: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    budget_period: _AnnotationBudgetPeriod = None


class BudgetAnalyticsCountsTowards(BaseModel):
    """The month (YYYY-MM) whose budget an income is part of."""
    model_config = _READ
    period: str
    automatic: Annotated[str, Field(
        description="The month that the date alone gives. period differs if it was changed.")]
    choices: Annotated[list[str], Field(description="The months that annotation.budget_period accepts, in order.")]


class BudgetAnalyticsEffective(BaseModel):
    model_config = _READ
    kind: str
    category_id: str | None
    source: str
    rule_id: str | None


class BudgetAnalyticsMetadata(BaseModel):
    model_config = _READ
    creditor_name: str | None
    debtor_name: str | None
    mcc: str | None


class BudgetAnalyticsTransactionTransfer(BaseModel):
    model_config = _READ
    status: str
    decision_id: str | None
    candidate_count: int
    ambiguous: bool


BudgetReceiptId = Annotated[str, Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]


class BudgetAnalyticsTransactionReceipt(BaseModel):
    model_config = _READ
    receipt_id: BudgetReceiptId
    shop_name: str | None
    total: str | None
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None
    status: Literal["confirmed", "needs_review"]


class BudgetAnalyticsTransaction(BudgetTransaction):
    account_id: str
    fingerprint: str
    transfer_fingerprint: str
    annotation: BudgetAnalyticsAnnotation
    effective: BudgetAnalyticsEffective
    metadata: BudgetAnalyticsMetadata | None
    counterparty_account_key: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$", json_schema_extra=_OMIT)] = None
    counterparty_account: Annotated[str | None, Field(json_schema_extra=_OMIT)] = None
    transfer: BudgetAnalyticsTransactionTransfer
    receipt: Annotated[BudgetAnalyticsTransactionReceipt | None, Field(default=None, json_schema_extra=_OMIT)] = None
    counts_towards: Annotated[BudgetAnalyticsCountsTowards | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="Null for an entry that isn't income of the monthly budget. "
                    f"Omitted before {INCOME_MONTH_VERSION_LABEL}.")] = None


class BudgetAnalyticsPeriod(BaseModel):
    model_config = _READ
    period: str
    start: str
    end: str
    snapshot_digest: str


class BudgetAnalyticsTransactions(BudgetAnalyticsPeriod):
    transactions: list[BudgetAnalyticsTransaction]
    filtered_total: int
    next_cursor: str | None


class BudgetAnalyticsUncategorisedAmount(BaseModel):
    model_config = _READ
    amount: str
    currency: str


class BudgetAnalyticsUncategorisedSuggestion(BaseModel):
    model_config = _READ
    category_id: str
    source: Literal["receipt", "history", "rule"]


class BudgetAnalyticsUncategorisedGroup(BaseModel):
    model_config = _READ
    counterparty_key: Annotated[str, Field(description="Folded analytics counterparty name, or folded description when unnamed.")]
    counterparty_name: Annotated[str, Field(description="Counterparty display name. Empty for description-only groups.")]
    amounts: list[BudgetAnalyticsUncategorisedAmount]
    suggestion: BudgetAnalyticsUncategorisedSuggestion | None


class BudgetAnalyticsUncategorisedGroups(BaseModel):
    model_config = _READ
    groups: list[BudgetAnalyticsUncategorisedGroup]


class BudgetAnalyticsCurrency(BaseModel):
    """Exact decimal strings in one currency; net_spending is expenses minus refunds."""
    model_config = _READ
    currency: str
    gross_debits: str
    gross_credits: str
    expenses: str
    income: str
    refunds: str
    unclassified_credit: str
    excluded_debits: str
    excluded_credits: str
    transfer_debits: str
    transfer_credits: str
    net_spending: str


class BudgetAnalyticsMonth(BaseModel):
    model_config = _READ
    month: str
    currencies: list[BudgetAnalyticsCurrency]


class BudgetAnalyticsCategoryTotal(BaseModel):
    model_config = _READ
    category_id: str | None
    name: str | None
    display_name: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    display_label: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    archived: bool
    currency: str
    expenses: str
    refunds: str
    net_spending: str
    one_off: Annotated[bool, Field(json_schema_extra=_OMIT)] = False
    # Distinct from category_id. A short hash of the account and entry reference, never the label text.
    one_off_key: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$", json_schema_extra=_OMIT)] = None


class BudgetAnalyticsFreshness(BaseModel):
    model_config = _READ
    account_id: str
    transactions: BudgetComponentStatus
    balances: BudgetComponentStatus


class BudgetAnalyticsScope(BaseModel):
    model_config = _READ
    selected_accounts: int
    excluded_accounts: int
    uncertain_count: int
    unresolved_count: int
    import_unresolved_count: int
    freshness: list[BudgetAnalyticsFreshness]


class BudgetAnalyticsTransferSummary(BaseModel):
    model_config = _READ
    suggested: int
    accepted: int
    review: int
    rejected: int
    boundary: int
    scan_limited: bool


class BudgetAnalyticsOverview(BudgetAnalyticsPeriod):
    scope: BudgetAnalyticsScope
    currencies: list[BudgetAnalyticsCurrency]
    months: list[BudgetAnalyticsMonth]
    categories: list[BudgetAnalyticsCategoryTotal]
    transfer_summary: BudgetAnalyticsTransferSummary


class BudgetAnalyticsLeg(BaseModel):
    model_config = _READ
    account_id: str
    entry_reference: str
    fingerprint: str | None
    amount: str | None
    currency: str | None
    date: str | None
    selected: bool


class BudgetAnalyticsTransfer(BaseModel):
    model_config = _READ
    id: str | None
    version: int
    status: str
    source: str
    debit: BudgetAnalyticsLeg
    credit: BudgetAnalyticsLeg
    date_distance: int | None
    ambiguous: bool
    stale: bool
    boundary: bool


class BudgetAnalyticsTransfers(BudgetAnalyticsPeriod):
    transfers: list[BudgetAnalyticsTransfer]
    filtered_total: int
    next_cursor: str | None
    scan_limited: bool


class BudgetAnalyticsDecisionSaved(BaseModel):
    model_config = _READ
    id: str
    debit_account_id: str
    debit_ref: str
    credit_account_id: str
    credit_ref: str
    source: str
    status: str
    debit_fingerprint: str
    credit_fingerprint: str
    rule_version: int
    version: int
    created_at: float
    updated_at: float
    changed: bool


class BudgetAnalyticsDecisionResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    decision: BudgetAnalyticsDecisionSaved


_BudgetAnalyticsDebitEvidenceKey = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class BudgetAnalyticsRecurringOccurrence(BaseModel):
    model_config = _READ
    account_id: str
    entry_reference: str
    date: str


class BudgetAnalyticsRecurringHint(BaseModel):
    model_config = _READ
    label: str
    label_source: Literal["counterparty_name", "description"]
    amount: str
    currency: str
    cadence: Literal["monthly"]
    occurrence_count: int
    distinct_months: int
    first_date: str
    last_date: str
    last_report_date: Annotated[str, Field(
        json_schema_extra=_OMIT,
        description="Month Budget reporting date of the latest observed debit, available from 0.80.0.",
    )] = None
    last_evidence_key: Annotated[_BudgetAnalyticsDebitEvidenceKey, Field(
        json_schema_extra=_OMIT,
        description="Opaque identifier for the latest observed debit, available from 0.80.0.",
    )] = None
    min_gap_days: int
    max_gap_days: int
    account_ids: list[str]
    evidence: list[BudgetAnalyticsRecurringOccurrence]
    evidence_truncated: bool


class BudgetAnalyticsRecurring(BaseModel):
    model_config = _READ
    snapshot_digest: str
    rule_version: int
    total_hints: int
    truncated: bool
    hints: list[BudgetAnalyticsRecurringHint]


class BudgetAnalyticsSpendingLimitSaveRequest(BaseModel):
    model_config = _STRICT
    category_id: Annotated[str, Field(min_length=1, max_length=128)]
    currency: Annotated[str, Field(pattern="^[A-Z]{3}$")]
    monthly_limit: Annotated[str, Field(min_length=1, max_length=80)]
    warning_percent: Annotated[int, Field(ge=1, le=99)]
    enabled: bool
    expected_version: Annotated[int, Field(ge=0)]


class BudgetAnalyticsSpendingLimit(BaseModel):
    model_config = _READ
    id: str
    category_id: str
    currency: str
    monthly_limit: str
    warning_percent: int
    enabled: bool
    version: int
    created_at: float
    updated_at: float


class BudgetAnalyticsSpendingLimitSaved(BudgetAnalyticsSpendingLimit):
    changed: bool


class BudgetAnalyticsSpendingLimitResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    limit: BudgetAnalyticsSpendingLimitSaved


class BudgetAnalyticsSpendingLimitStatus(BaseModel):
    model_config = _READ
    period: str
    category_id: str
    name: str | None
    display_name: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    archived: bool
    currency: str
    monthly_limit: str
    expenses: str
    refunds: str
    net_spending: str
    remaining: str
    over_by: str
    percent_used_floor: int
    warning_percent: int
    status: Literal["within", "approaching", "at_limit", "exceeded"]


class BudgetAnalyticsSpendingLimits(BudgetAnalyticsPeriod):
    """Monthly category spending limits and evaluated statuses; ``snapshot_digest`` versions
    the ledger/classification projection while ``limits_version`` versions the owner's saved limits."""
    limits_version: str
    rule_version: int
    limits: list[BudgetAnalyticsSpendingLimit]
    statuses: list[BudgetAnalyticsSpendingLimitStatus]


_MORTGAGE_DESTINATION = Literal["owner_inbox", "owner_push", "owner_email"]


class BudgetAnalyticsMortgageMatchReference(BaseModel):
    """A SHA-256 reference digest and its last four normalized characters."""
    model_config = _STRICT
    hash: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    last4: Annotated[str, Field(pattern=r"^[A-Z0-9]{4}$")]


_MortgageMatchReferences = Annotated[list[BudgetAnalyticsMortgageMatchReference],
                                     Field(strict=True, max_length=MAX_MATCH_REFERENCES)]
MORTGAGE_MATCH_REFERENCES_ADAPTER = TypeAdapter(_MortgageMatchReferences)


class BudgetAnalyticsMortgageReferenceCandidate(BudgetAnalyticsMortgageMatchReference):
    model_config = _READ
    label: Annotated[str, Field(max_length=256, description="Recurring bank label with references masked.")]


class BudgetAnalyticsMortgageReferenceCandidates(BaseModel):
    model_config = _READ
    candidates: Annotated[list[BudgetAnalyticsMortgageReferenceCandidate], Field(max_length=200)]


class BudgetAnalyticsMortgageSaveRequest(BaseModel):
    """Create (schedule_id=None, expected_version=0) or update one private mortgage schedule.
    Evaluation-only: stores destination_kind without PII targets and triggers no delivery or payments."""
    model_config = _STRICT
    schedule_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    label: Annotated[str, Field(min_length=1, max_length=256)]
    amount: Annotated[str, Field(min_length=1, max_length=80)]
    currency: Annotated[str, Field(pattern="^[A-Z]{3}$")]
    due_day: Annotated[int, Field(ge=1, le=31)]
    start_date: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    end_date: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")] | None = None
    remind_days_before: Annotated[int, Field(ge=0, le=31)]
    destination_kind: _MORTGAGE_DESTINATION
    enabled: bool
    expected_version: Annotated[int, Field(ge=0)]
    match_references: Annotated[_MortgageMatchReferences, Field(
        json_schema_extra=_OMIT, description="Requires 0.64.0. Omit to preserve links or send [] to clear them.",
    )] = None


class BudgetAnalyticsMortgagePaymentSetRequest(BaseModel):
    """Mark or unmark one YYYY-MM installment paid on an owned mortgage schedule."""
    model_config = _STRICT
    schedule_id: Annotated[str, Field(min_length=1, max_length=128)]
    month: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}$")]
    paid: bool
    expected_version: Annotated[int, Field(ge=0)]


class BudgetAnalyticsMonthSettledExpected(BaseModel):
    """The month_result.settled mark as the caller saw it."""
    model_config = _STRICT
    on: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    amount: Annotated[str, Field(min_length=1, max_length=192)]


class BudgetAnalyticsMonthSettledRequest(BaseModel):
    """Mark an ended month as settled with savings, or take the mark back. Hestia moves no money."""
    model_config = _STRICT
    period: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}$")]
    currency: Annotated[str, Field(pattern="^[A-Z]{3}$")]
    amount: Annotated[Annotated[str, Field(min_length=1, max_length=192)] | None, Field(
        description="month_result.amount as the person saw it. If it has changed since, the answer is 409 "
                    "budget_analytics_conflict and nothing is saved. Null takes the mark back.")]
    expected_settled: Annotated[BudgetAnalyticsMonthSettledExpected | None, Field(
        default=None, json_schema_extra=_OMIT,
        description=f"From {MONTH_SETTLED_EXPECTED_VERSION_LABEL}: the month_result.settled mark as the person saw it "
                    "(null means no mark). If the stored mark differs, the answer is 409 budget_analytics_conflict "
                    "and nothing is saved. Omitted skips this check. Needs X-Hestia-Contract-Version.")] = None


class BudgetAnalyticsMortgageSchedule(BaseModel):
    model_config = _READ
    id: str
    label: str
    amount: str
    currency: str
    due_day: int
    start_date: str
    end_date: str | None
    remind_days_before: int
    destination_kind: _MORTGAGE_DESTINATION
    enabled: bool
    version: int
    paid_months: list[str]
    created_at: float
    updated_at: float
    match_references: Annotated[_MortgageMatchReferences, Field(
        json_schema_extra=_OMIT, description="Available from 0.64.0.",
    )] = None
    auto_paid_months: Annotated[list[Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}$")]], Field(
        max_length=1200, json_schema_extra=_OMIT,
        description="Available from 0.88.0. Scheduled YYYY-MM months satisfied by non-stale linked bank evidence.",
    )] = None


class BudgetAnalyticsMortgageScheduleSaved(BudgetAnalyticsMortgageSchedule):
    changed: bool


class BudgetAnalyticsMortgageScheduleResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    schedule: BudgetAnalyticsMortgageScheduleSaved


class BudgetAnalyticsMortgagePaymentSaved(BaseModel):
    model_config = _READ
    schedule_id: str
    month: str
    paid: bool
    version: int
    paid_months: list[str]
    changed: bool


class BudgetAnalyticsMortgagePaymentResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    payment: BudgetAnalyticsMortgagePaymentSaved


class BudgetAnalyticsMortgageReminder(BaseModel):
    model_config = _READ
    schedule_id: str
    label: str
    amount: str
    currency: str
    due_date: str | None
    days_until_due: int | None
    status: Literal["overdue", "due_today", "due_soon", "upcoming", "completed"]
    reminder_active: bool
    destination_kind: _MORTGAGE_DESTINATION
    freshness_stale: bool
    ledger_as_of: str | None
    rule_version: int


class BudgetAnalyticsMortgages(BaseModel):
    """Owner-private mortgage reminder schedules evaluated strictly against server UTC today.
    Evaluation-only: no notification delivery daemon, shared calendar sync or bank payment runs here."""
    model_config = _READ
    evaluation_date: str
    evaluation_timezone: Literal["UTC"]
    ledger_as_of: str | None
    schedules_version: str
    rule_version: int
    schedules: list[BudgetAnalyticsMortgageSchedule]
    reminders: list[BudgetAnalyticsMortgageReminder]
    match_references_supported: Annotated[Literal[True], Field(json_schema_extra=_OMIT)] = None


BudgetAnalyticsInboxKind = Literal[
    "consent_renewal",
    "mortgage_due",
    "spending_limit",
    "device_added",
    "appointment_slot",
    "appointment_attention",
]
BudgetAnalyticsInboxMilestone = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9:_-]+$")]


class BudgetAnalyticsInboxKeyRequest(BaseModel):
    """One opaque owner-inbox alert key (kind, stable local subject_id, milestone)."""
    model_config = _STRICT
    kind: BudgetAnalyticsInboxKind
    subject_id: BudgetAnalyticsFingerprint
    milestone: BudgetAnalyticsInboxMilestone


class BudgetAnalyticsInboxMarkRequest(BaseModel):
    """Atomically mark or unmark 1..100 owner-inbox alert keys under anti-ABA reads_version CAS."""
    model_config = _STRICT
    items: Annotated[list[BudgetAnalyticsInboxKeyRequest], Field(min_length=1, max_length=100)]
    read: bool
    expected_reads_version: BudgetAnalyticsFingerprint


class BudgetAnalyticsInboxConsentParams(BaseModel):
    """Strictly allowlisted live params for a consent_renewal alert (zero bank/provider IDs)."""
    model_config = _READ
    status: Literal["attention_required", "expired", "due_soon"]
    valid_until: float | None
    days_remaining: int | None
    attention: str | None
    paused: bool


class BudgetAnalyticsInboxMortgageParams(BaseModel):
    """Strictly allowlisted live params for a mortgage_due alert (zero labels or amounts)."""
    model_config = _READ
    status: Literal["overdue", "due_today", "due_soon"]
    due_date: str
    days_until_due: int
    currency: str
    freshness_stale: bool


class BudgetAnalyticsInboxSpendingLimitParams(BaseModel):
    """Strictly allowlisted live params for a spending_limit alert (zero category names or amounts)."""
    model_config = _READ
    status: Literal["approaching", "at_limit", "exceeded"]
    period: str
    currency: str
    warning_percent: int
    percent_used_floor: int


class BudgetAnalyticsInboxConsentRef(BaseModel):
    """Owner-known local connection ID for UI lookup (computed live, never stored or logged)."""
    model_config = _READ
    connection_id: str


class BudgetAnalyticsInboxMortgageRef(BaseModel):
    """Owner-known local mortgage schedule ID for UI lookup (computed live, never stored or logged)."""
    model_config = _READ
    schedule_id: str


class BudgetAnalyticsInboxSpendingLimitRef(BaseModel):
    """Owner-known local category ID and currency for UI lookup (computed live, never stored or logged)."""
    model_config = _READ
    category_id: str
    currency: str


class BudgetAnalyticsInboxItemBase(BaseModel):
    model_config = _READ
    subject_id: str
    milestone: str
    read: bool
    read_at: float | None


class BudgetAnalyticsInboxConsentItem(BudgetAnalyticsInboxItemBase):
    kind: Literal["consent_renewal"]
    ref: BudgetAnalyticsInboxConsentRef
    params: BudgetAnalyticsInboxConsentParams


class BudgetAnalyticsInboxMortgageItem(BudgetAnalyticsInboxItemBase):
    kind: Literal["mortgage_due"]
    ref: BudgetAnalyticsInboxMortgageRef
    params: BudgetAnalyticsInboxMortgageParams


class BudgetAnalyticsInboxSpendingLimitItem(BudgetAnalyticsInboxItemBase):
    kind: Literal["spending_limit"]
    ref: BudgetAnalyticsInboxSpendingLimitRef
    params: BudgetAnalyticsInboxSpendingLimitParams


class BudgetAnalyticsInboxDeviceParams(BaseModel):
    model_config = _READ
    status: Literal["added"]
    device_name: Annotated[str, Field(min_length=1, max_length=64)]
    date: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    actor: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None


class BudgetAnalyticsInboxDeviceRef(BaseModel):
    model_config = _READ
    token_id: str


class BudgetAnalyticsInboxDeviceItem(BudgetAnalyticsInboxItemBase):
    kind: Literal["device_added"]
    ref: BudgetAnalyticsInboxDeviceRef
    params: BudgetAnalyticsInboxDeviceParams


class BudgetAnalyticsInboxAppointmentRef(BaseModel):
    model_config = _READ
    watch_id: str


class BudgetAnalyticsInboxAppointmentSlotParams(BaseModel):
    model_config = _READ
    status: Literal["better_slot", "new_slot"]
    date: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    message: Annotated[str, Field(min_length=1, max_length=256)]
    better_than_booked: bool


class BudgetAnalyticsInboxAppointmentSlotItem(BudgetAnalyticsInboxItemBase):
    kind: Literal["appointment_slot"]
    ref: BudgetAnalyticsInboxAppointmentRef
    params: BudgetAnalyticsInboxAppointmentSlotParams


class BudgetAnalyticsInboxAppointmentAttentionParams(BaseModel):
    model_config = _READ
    status: Literal["circuit_open", "authorization"]
    error_code: Literal[
        "network",
        "rate_limit",
        "provider_http",
        "authorization",
        "invalid_response",
        "run_limit",
    ]
    consecutive_failures: Annotated[int, Field(ge=1)]


class BudgetAnalyticsInboxAppointmentAttentionItem(BudgetAnalyticsInboxItemBase):
    kind: Literal["appointment_attention"]
    ref: BudgetAnalyticsInboxAppointmentRef
    params: BudgetAnalyticsInboxAppointmentAttentionParams


BudgetAnalyticsInboxItem = Annotated[
    BudgetAnalyticsInboxConsentItem
    | BudgetAnalyticsInboxMortgageItem
    | BudgetAnalyticsInboxSpendingLimitItem
    | BudgetAnalyticsInboxDeviceItem
    | BudgetAnalyticsInboxAppointmentSlotItem
    | BudgetAnalyticsInboxAppointmentAttentionItem,
    Field(discriminator="kind"),
]


class BudgetAnalyticsInbox(BaseModel):
    """Owner-private live active alerts evaluated in one SQLite read snapshot (pure read-only, zero DB writes).
    Represents currently active alerts only: resolved alerts disappear automatically even if unread.
    Read markers are durable dedupe receipts (no pruning in v1, cap 500 per owner)."""
    model_config = _READ
    evaluation_date: str
    evaluation_timezone: Literal["UTC"]
    evaluated_at: float
    reads_revision: int
    reads_version: str
    reads_count: int
    reads_cap: int
    unread_count: int
    rule_version: int
    items: list[BudgetAnalyticsInboxItem]


class BudgetAnalyticsInboxMarkSaved(BaseModel):
    model_config = _READ
    read: bool
    changed: bool
    changed_count: int
    reads_revision: int
    reads_version: str
    reads_count: int
    reads_cap: int


class BudgetAnalyticsInboxMarkResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    inbox: BudgetAnalyticsInboxMarkSaved


BudgetAnalyticsQuarantineBucket = Literal["uncertain", "unresolved", "import_unresolved"]
BudgetAnalyticsQuarantineReason = Literal[
    "non_booked_status",
    "missing_reference",
    "missing_date",
    "reference_conflict",
    "non_canonical",
    "api_preserved",
    "stale_conflict",
    "same_time_conflict",
]


class BudgetAnalyticsQuarantineSummary(BaseModel):
    model_config = _READ
    uncertain_count: int
    unresolved_count: int
    import_unresolved_count: int
    total_count: int


class BudgetAnalyticsQuarantineAccount(BaseModel):
    model_config = _READ
    account_id: str
    selected: bool
    uncertain_count: int
    unresolved_count: int
    import_unresolved_count: int
    total_count: int


class BudgetAnalyticsQuarantineBatchRequest(BaseModel):
    model_config = _STRICT
    batch_id: Annotated[str, Field(min_length=1, max_length=128)]


class BudgetAnalyticsQuarantineImportKey(BudgetAnalyticsQuarantineBatchRequest):
    ordinal: Annotated[int, Field(ge=0, le=2**53 - 1)]


class BudgetAnalyticsQuarantineDismissal(BaseModel):
    model_config = _READ
    dismissed_count: Annotated[int, Field(ge=0)]


class BudgetAnalyticsQuarantineDismissResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    dismissal: BudgetAnalyticsQuarantineDismissal


class BudgetAnalyticsQuarantineItem(BaseModel):
    """Safe non-prose quarantine entry (ref, date, status and exclusion reason only; no descriptions or amounts)."""
    model_config = _READ
    bucket: BudgetAnalyticsQuarantineBucket
    account_id: str
    selected: bool
    entry_reference: str | None
    date: str | None
    status: str | None
    reason: BudgetAnalyticsQuarantineReason
    source: str
    observed_at: float
    import_key: Annotated[BudgetAnalyticsQuarantineImportKey | None, Field(
        description="Local dismissal key on import_unresolved items only, starting at 0.63.0.",
        json_schema_extra=_OMIT,
    )] = None
    unresolved_count: Annotated[int | None, Field(
        ge=1,
        description="Current total of unresolved items in the import batch, including items outside the list cap. "
                    "Emitted on import_unresolved items only, starting at 0.63.0.",
        json_schema_extra=_OMIT,
    )] = None


class BudgetAnalyticsQuarantine(BaseModel):
    """Read-only owner-scoped quarantine counts and bounded safe entry metadata (zero mutations, zero bank I/O)."""
    model_config = _READ
    rule_version: int
    summary: BudgetAnalyticsQuarantineSummary
    accounts: list[BudgetAnalyticsQuarantineAccount]
    items_cap: int
    truncated: bool
    items: list[BudgetAnalyticsQuarantineItem]


class BudgetAnalyticsForecastBaselineConflict(BaseModel):
    """A configured category omitted because an active hint or an enabled mortgage already represents it.

    No amounts. A category may appear twice when both reasons apply.
    """
    model_config = _READ
    category_id: Annotated[str, Field(min_length=1, max_length=128)]
    reason: Literal["recurring", "mortgage"]


class BudgetAnalyticsForecastSummary(BaseModel):
    model_config = _READ
    selected_accounts: int
    excluded_accounts: int
    stale_accounts: int
    overdue_mortgage_schedule_count: int
    lapsed_recurring_count: int
    deduped_recurring_count: int
    stale_recurring_count: int
    baseline_conflicts: Annotated[
        list[BudgetAnalyticsForecastBaselineConflict], Field(default_factory=list, max_length=64)]


class BudgetAnalyticsForecastCurrencyTotal(BaseModel):
    """Exact decimal commitment totals in one currency."""
    model_config = _READ
    currency: str
    total: str
    scheduled_total: str
    estimated_total: str


BudgetAnalyticsForecastLabel = Annotated[str, Field(max_length=256)]


class BudgetAnalyticsForecastDeduplication(BaseModel):
    model_config = _READ
    schedule_id: str
    schedule_label: BudgetAnalyticsForecastLabel
    recurring_label: BudgetAnalyticsForecastLabel
    amount: str
    currency: str
    matched_due_date: str
    last_observed_date: str
    day_distance: Annotated[int, Field(ge=0, le=30)]
    account_stale: bool
    match_type: Annotated[Literal["linked", "inferred"], Field(json_schema_extra=_OMIT)] = None
    amount_delta: Annotated[str, Field(
        json_schema_extra=_OMIT, description="Signed decimal bank amount minus schedule amount, available from 0.64.0.",
    )] = None
    reason: Annotated[str, Field(
        json_schema_extra=_OMIT, description="Coverage reason with the schedule ID, available from 0.78.0.",
    )] = None
    match_references: Annotated[_MortgageMatchReferences, Field(
        json_schema_extra=_OMIT, description="Masked references for this series, available from 0.78.0.",
    )] = None
    matched_evidence_key: Annotated[_BudgetAnalyticsDebitEvidenceKey, Field(
        json_schema_extra=_OMIT,
        description="Opaque identifier for the linked debit, available from 0.80.0.",
    )] = None


class BudgetAnalyticsForecastItem(BaseModel):
    model_config = _READ
    source: Literal["mortgage", "recurring", "category_baseline"]
    schedule_id: str | None
    label: BudgetAnalyticsForecastLabel
    display_name: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    amount: str
    currency: str
    expected_date: str
    confidence: Literal["scheduled", "high", "medium", "estimated"]
    past_due: bool
    account_stale: bool
    match_references: Annotated[_MortgageMatchReferences, Field(
        json_schema_extra=_OMIT,
        description="Masked references on the first projected row of this recurring series, available from 0.78.0.",
    )] = None


class BudgetAnalyticsForecastMonth(BaseModel):
    model_config = _READ
    month: str
    currencies: list[BudgetAnalyticsForecastCurrencyTotal]
    items: list[BudgetAnalyticsForecastItem]


class BudgetAnalyticsForecast(BaseModel):
    """Read-only estimate of scheduled and recurring commitments by UTC calendar month."""
    model_config = _READ
    evaluation_date: str
    evaluation_timezone: Literal["UTC"]
    horizon_months: Annotated[int, Field(ge=1, le=12)]
    start_month: str
    end_month: str
    ledger_as_of: str | None
    freshness_stale: bool
    stale_account_ids: Annotated[list[str], Field(max_length=200)]
    stale_account_ids_truncated: bool
    snapshot_digest: str
    schedules_version: str
    rule_version: int
    summary: BudgetAnalyticsForecastSummary
    totals: list[BudgetAnalyticsForecastCurrencyTotal]
    deduplications: list[BudgetAnalyticsForecastDeduplication]
    months: Annotated[list[BudgetAnalyticsForecastMonth], Field(min_length=1, max_length=12)]


BudgetAnalyticsMonthlyBudgetMoney = Annotated[str, Field(max_length=192)]


class BudgetAnalyticsMonthlyBudgetIncomeWindow(BaseModel):
    model_config = _READ
    start: str
    end: str
    start_day: Annotated[int, Field(ge=1, le=28)]


class BudgetAnalyticsMonthlyBudgetConfiguration(BaseModel):
    model_config = _READ
    status: Literal["ready", "unconfigured"]
    source: Literal["bootstrap", "saved", "none"]
    income_window: Annotated[
        BudgetAnalyticsMonthlyBudgetIncomeWindow,
        Field(default=None, json_schema_extra=_OMIT),
    ] = None


class BudgetAnalyticsMonthlyBudgetCoverage(BaseModel):
    model_config = _READ
    ledger_as_of: float | None
    stale_selected_accounts: int
    purchase_date_fallback_count: int
    pending_transfer_rows: int
    pending_row_keys: Annotated[list[BudgetAnalyticsRowKey], Field(default_factory=list, max_length=500)]
    pending_row_keys_truncated: bool = Field(default_factory=lambda: False)
    transfer_scan_limited: bool
    provisional: bool
    has_activity: bool


class BudgetAnalyticsMonthlyBudgetSummary(BaseModel):
    model_config = _READ
    start_budget: BudgetAnalyticsMonthlyBudgetMoney
    spent: BudgetAnalyticsMonthlyBudgetMoney
    remaining: BudgetAnalyticsMonthlyBudgetMoney


class BudgetAnalyticsMonthlyBudgetExpectedIncomeItem(BaseModel):
    model_config = _READ
    category_id: str
    amount: BudgetAnalyticsMonthlyBudgetMoney
    expected_date: str | None
    source: Literal["previous_month"]


class BudgetAnalyticsMonthlyBudgetExpectedIncome(BaseModel):
    model_config = _READ
    status: Literal["estimated", "partial", "unavailable", "none", "historical"]
    total: BudgetAnalyticsMonthlyBudgetMoney | None
    items: list[BudgetAnalyticsMonthlyBudgetExpectedIncomeItem]


class BudgetAnalyticsMonthlyBudgetRatio(BaseModel):
    model_config = _READ
    numerator: BudgetAnalyticsMonthlyBudgetMoney
    denominator: Annotated[int, Field(ge=1)]


class BudgetAnalyticsMonthlyBudgetPace(BaseModel):
    model_config = _READ
    basis: Literal["received", "received_plus_expected"]
    budget: BudgetAnalyticsMonthlyBudgetMoney
    status: Literal["historical", "no_budget", "already_reached", "no_positive_pace", "runs_out", "within_budget"]
    daily_rate: BudgetAnalyticsMonthlyBudgetRatio | None
    projected_month_spend: BudgetAnalyticsMonthlyBudgetRatio | None
    exhaustion_day: Annotated[int, Field(ge=1, le=31)] | None


class BudgetAnalyticsMonthlyBudgetCategoryLimit(BaseModel):
    model_config = _READ
    monthly_limit: str
    remaining: BudgetAnalyticsMonthlyBudgetMoney
    over_by: BudgetAnalyticsMonthlyBudgetMoney
    percent_used_floor: BudgetAnalyticsMonthlyBudgetMoney
    warning_percent: Annotated[int, Field(ge=1, le=99)]
    status: Literal["within", "approaching", "at_limit", "exceeded"]


class BudgetAnalyticsMonthlyBudgetCategorySpend(BaseModel):
    model_config = _READ
    category_id: str | None
    name: str | None
    display_name: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    display_label: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    archived: bool
    color_hue: Annotated[BudgetCategoryHue | None, Field(json_schema_extra=_OMIT)] = None
    expenses: BudgetAnalyticsMonthlyBudgetMoney
    refunds: BudgetAnalyticsMonthlyBudgetMoney
    net_spending: BudgetAnalyticsMonthlyBudgetMoney
    limit: BudgetAnalyticsMonthlyBudgetCategoryLimit | None
    one_off: Annotated[bool, Field(json_schema_extra=_OMIT)] = False
    one_off_key: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$", json_schema_extra=_OMIT)] = None


class BudgetAnalyticsMonthlyBudgetPassThrough(BaseModel):
    model_config = _READ
    rent_category_id: str
    mortgage_category_id: str
    rent_received: BudgetAnalyticsMonthlyBudgetMoney
    mortgage_debits: BudgetAnalyticsMonthlyBudgetMoney
    mortgage_refunds: BudgetAnalyticsMonthlyBudgetMoney
    unapplied_mortgage_refunds: BudgetAnalyticsMonthlyBudgetMoney
    matched: BudgetAnalyticsMonthlyBudgetMoney
    unapplied_rent: BudgetAnalyticsMonthlyBudgetMoney
    uncovered_mortgage: BudgetAnalyticsMonthlyBudgetMoney
    mortgage_debit_keys: Annotated[list[_BudgetAnalyticsDebitEvidenceKey], Field(
        max_length=200, json_schema_extra=_OMIT,
        description="Recurring debit evidence included in the month’s mortgage pass-through, available from 0.80.0.",
    )] = None
    expected_rent: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="Previous month's rent used to cover mortgage pass-through before actual rent is booked, "
                    "available from 0.89.0.",
    )] = None


class BudgetAnalyticsMonthlyBudgetCardExposure(BaseModel):
    model_config = _READ
    status: Literal["unavailable"]
    amount: str | None
    as_of_date: str | None


class BudgetAnalyticsMonthlyBudgetCardDebtAccount(BaseModel):
    model_config = _READ
    account_id: str
    debt: BudgetAnalyticsMonthlyBudgetMoney
    limit: BudgetAnalyticsMonthlyBudgetMoney
    available: BudgetAnalyticsMonthlyBudgetMoney
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    as_of: str | None


class BudgetAnalyticsMonthlyBudgetCardDebt(BaseModel):
    model_config = _READ
    status: Literal["available", "partial", "unavailable"]
    amount: BudgetAnalyticsMonthlyBudgetMoney | None
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    as_of_date: str | None
    accounts: Annotated[
        list[BudgetAnalyticsMonthlyBudgetCardDebtAccount] | None,
        Field(default=None, json_schema_extra=_OMIT),
    ] = None


class BudgetAnalyticsMonthForecastUnsettled(BaseModel):
    """Purchases that current accounts have blocked and the bank has not booked yet."""
    model_config = _READ
    amount: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="Fixed payments due by today are left out if they fit into what their account has blocked: they "
                    "are in fixed, and nothing counts twice.")]
    complete: Annotated[bool, Field(
        description="False if an account can't tell. A bank never tells for a credit card.")]


class BudgetAnalyticsMonthForecastPayment(BaseModel):
    """A mortgage or a recurring payment that is still expected this month."""
    model_config = _READ
    source: Literal["mortgage", "recurring"]
    schedule_id: Annotated[str | None, Field(description="The mortgage schedule. Null for a recurring payment.")]
    label: Annotated[str, Field(max_length=256)]
    amount: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(description="What leaves the account.")]
    budget_amount: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="What it takes from the budget. Rent covers mortgages, so this can be less than amount, or 0.")]
    expected_date: str
    overdue: Annotated[bool, Field(
        description="expected_date has passed and no such debit is known. days adds the payment today.")]
    approximate: Annotated[bool, Field(description="The days of this recurring payment vary.")]


class BudgetAnalyticsMonthForecastFixed(BaseModel):
    model_config = _READ
    amount: BudgetAnalyticsMonthlyBudgetMoney
    budget_amount: BudgetAnalyticsMonthlyBudgetMoney
    items: list[BudgetAnalyticsMonthForecastPayment]


class BudgetAnalyticsMonthForecastLeftOutItem(BaseModel):
    """A payment of the pace's days that the pace counts only in part, or not at all."""
    model_config = _READ
    reason: Annotated[Literal["large", "one_off"], Field(
        description="large: above limit, so it counts as limit, or a refund as minus limit. "
                    "one_off: labelled as a one-off by the owner.")]
    date: str
    label: Annotated[str | None, Field(max_length=256, description="The payee as the bank names it.")]
    amount: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="What was booked. Below 0 for a refund.")]
    counted: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="What of it the pace counts: limit or minus limit for large, 0 otherwise.")]


class BudgetAnalyticsMonthForecastLeftOut(BaseModel):
    model_config = _READ
    limit: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="On average, at most two everyday purchases a month of the last 180 days were larger. A purchase "
                    "or a refund counts in the pace up to this amount. Null while the history is shorter than 60 days "
                    "or has too few purchases.")]
    amount: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="The sum of amount minus counted of the items: what the pace's days had beyond spent.")]
    items: Annotated[list[BudgetAnalyticsMonthForecastLeftOutItem], Field(
        description="By date. Fixed payments that are listed in fixed and mortgages aren't items.")]


class BudgetAnalyticsMonthForecastEveryday(BaseModel):
    """Spending that is neither a fixed payment nor labelled as a one-off, minus refunds."""
    model_config = _READ
    start: Annotated[str, Field(description="First day the pace is taken from.")]
    end: Annotated[str, Field(description="Last day the pace is taken from: yesterday.")]
    days: Annotated[int, Field(ge=14, le=30, description="30, or fewer if the history is shorter.")]
    spent: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="Everyday spending in those days, with large purchases and refunds counted up to a limit. Below 0 "
                    "if there were more refunds than purchases.")]
    daily: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="spent divided by days, rounded to 2 decimals. Never below 0.")]
    days_left: Annotated[int, Field(ge=0, le=30, description="Days of the month after today.")]
    expected: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="Everyday spending still to come: the pace for every day of days_left, and what today still lacks "
                    "to it.")]
    left_out: Annotated[BudgetAnalyticsMonthForecastLeftOut, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "What the pace's days had that spent doesn't count in full, so that daily can be checked. "
            f"Omitted before {LEFT_OUT_VERSION_LABEL}."))] = None


class BudgetAnalyticsMonthForecastMonthEnd(BaseModel):
    model_config = _READ
    spent: BudgetAnalyticsMonthlyBudgetMoney
    remaining: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(description="Below 0: so much is missing.")]


class BudgetAnalyticsMonthForecastAllowance(BaseModel):
    """What the month's budget leaves after the fixed payments, spread over the rest of the month."""
    model_config = _READ
    after_fixed: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="budget minus spent, unsettled.amount and fixed.budget_amount: what is left once everything booked, "
                    "blocked and still due as a fixed payment or loan instalment is paid. The same as month_end.remaining "
                    "plus everyday.expected. Below 0: so much is missing.")]
    days: Annotated[int, Field(ge=1, le=31, description="Days of the month from today on, today included: everyday.days_left "
                                                       "plus 1. 1 on the last day.")]
    daily: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="after_fixed divided by days, rounded to 2 decimals. 0 if after_fixed isn't above 0.")]
    weekly: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="after_fixed for 7 of the days, rounded to 2 decimals. All of after_fixed if days is below 7. 0 if "
                    "after_fixed isn't above 0.")]


class BudgetAnalyticsMonthForecastDay(BaseModel):
    """The month's spending by the end of one day. Its fixed payments are the step between before and after."""
    model_config = _READ
    date: str
    before: BudgetAnalyticsMonthlyBudgetMoney
    after: BudgetAnalyticsMonthlyBudgetMoney


class BudgetAnalyticsMonthForecastSpare(BaseModel):
    model_config = _READ
    left_now: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="Current accounts minus card debt and income for a later month, as in left_now of the money "
                    "overview. Null if a balance or a card limit is unknown.")]
    still_to_pay: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="Everyday spending and fixed payments that still have to leave the accounts this month. Mortgages "
                    "count in full, and what is already blocked doesn't count again.")]
    spare: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="left_now minus still_to_pay: what can go to savings. Below 0: so much is missing.")]


class BudgetAnalyticsMonthForecastHolder(BudgetAnalyticsMonthForecastSpare):
    holder: Annotated[BudgetAccountHolder | None, Field(
        description="Null: the accounts without a holder, and payments whose account isn't known.")]


class BudgetAnalyticsMonthForecastSavings(BudgetAnalyticsMonthForecastSpare):
    spare: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(description=(
        f"Before {LIQUIDITY_VERSION_LABEL}, left_now minus still_to_pay. From {LIQUIDITY_VERSION_LABEL}, "
        "max(at_pace, 0) + min(in_budget, 0). A positive amount can go to savings. A negative amount is a "
        "projected shortfall even within budget. Null when left_now is unknown."))]
    status: Annotated[Literal["available", "partial"], Field(
        description="partial: a balance is out of date, or an amount is unknown.")]
    in_transit: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "The part of left_now that is still on the way between own accounts. "
            f"Omitted before {IN_TRANSIT_VERSION_LABEL}."))] = None
    holders: Annotated[list[BudgetAnalyticsMonthForecastHolder], Field(
        description="By holder, each spare is left_now minus still_to_pay. Everyday spending is divided by whose "
                    "accounts it left. Empty while no account has a holder. "
                    f"From {LIQUIDITY_VERSION_LABEL}, empty unless the aggregate spare is positive.")]
    shortfall_is_minor: Annotated[bool, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "Use neutral text for a month-end gap smaller than one day of planned everyday spending when "
            "current funds and every fixed payment are covered. This never changes the amount. "
            f"Omitted before {LIQUIDITY_VERSION_LABEL}."))] = None
    at_pace: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "Month-end balance at the current spending pace without further income, equal to left_now minus "
            f"still_to_pay. Null when left_now is unknown. Omitted before {LIQUIDITY_VERSION_LABEL}."))] = None
    in_budget: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "Lowest of the opening balance and each daily closing balance through month end, counting expected "
            "income, rent cover and fixed payments on their dates and limiting everyday spending to the budget. "
            f"Null when left_now is unknown. Omitted before {LIQUIDITY_VERSION_LABEL}."))] = None
    lowest_on: Annotated[Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")] | None, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "First date the balance reaches in_budget, today for the opening balance. "
            f"Null when left_now is unknown. Omitted before {LIQUIDITY_VERSION_LABEL}."))] = None
    expected_income: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "Expected income applied on its due dates when calculating in_budget, excluding rent cover. "
            f"Omitted before {LIQUIDITY_VERSION_LABEL}."))] = None
    rent_cover: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "Expected rent that covers mortgage payments and has yet to arrive. "
            f"Omitted before {LIQUIDITY_VERSION_LABEL}."))] = None
    everyday_in_budget: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "Everyday spending still expected, capped at the nonnegative amount left after fixed payments. "
            f"Omitted before {LIQUIDITY_VERSION_LABEL}."))] = None


class BudgetAnalyticsMonthForecast(BaseModel):
    """The month-end forecast, the same for every client. month_end.remaining is budget minus spent, unsettled.amount,
    fixed.budget_amount and everyday.expected. Clients show these figures and calculate nothing."""
    model_config = _READ
    status: Annotated[Literal["no_budget", "already_reached", "runs_out", "within_budget"], Field(
        description="already_reached: the booked spending alone uses up the budget. runs_out: the forecast does, on "
                    "runs_out_on.")]
    budget: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="summary.start_budget plus expected_income. Rent never counts, before or after it arrives.")]
    expected_income: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="Income of this month's budget that has not arrived yet.")]
    spent: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(description="The same as summary.spent.")]
    unsettled: BudgetAnalyticsMonthForecastUnsettled
    fixed: BudgetAnalyticsMonthForecastFixed
    everyday: BudgetAnalyticsMonthForecastEveryday
    month_end: BudgetAnalyticsMonthForecastMonthEnd
    runs_out_on: str | None
    days: Annotated[list[BudgetAnalyticsMonthForecastDay], Field(
        min_length=1, max_length=31, description="From today to the last day of the month, for a chart.")]
    savings: Annotated[BudgetAnalyticsMonthForecastSavings | None, Field(
        description="Null if no selected account has this currency.")]
    allowance: Annotated[BudgetAnalyticsMonthForecastAllowance, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "What is left after the fixed payments, per day and per week, so that a person sees it without the forecast's "
            f"details. Omitted before {ALLOWANCE_VERSION_LABEL}."))] = None


class BudgetAnalyticsMonthResultMove(BaseModel):
    """What still has to be moved so that nothing of the ended month is left or missing. Hestia moves no money."""
    model_config = _READ
    direction: Literal["to_savings", "from_savings"]
    amount: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(description="Always above 0.")]
    amount_now: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="The part of amount that has to be moved now, from 0 to amount. Show it with amount. To savings: at "
                    "most forecast.savings.spare, because the current accounts need the rest. From savings: at most what "
                    "forecast.savings.spare is below 0, because the accounts have the rest already. Null if the balances "
                    "aren't known or the response has no forecast.")]


class BudgetAnalyticsMonthSettled(BaseModel):
    """Somebody marked the month as settled with savings. Hestia never sets this mark itself."""
    model_config = _READ
    on: Annotated[str, Field(description="The day of the mark.")]
    amount: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(description="The month's result on that day.")]


class BudgetAnalyticsMonthResult(BaseModel):
    """What was left of an ended month's budget, or what was missing."""
    model_config = _READ
    period: Annotated[str, Field(
        description="The ended month (YYYY-MM): the response's own month, or the one before if that is still running.")]
    amount: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="The same as summary.remaining of that month. Below 0: so much was missing.")]
    move: Annotated[BudgetAnalyticsMonthResultMove | None, Field(
        description="amount without what was already settled. Null if nothing is left to move, and for an older month "
                    "that nobody marked as settled: it may have been dealt with at the time. It is already part of "
                    "forecast.savings.spare, so don't add the two.")]
    status: Annotated[Literal["provisional", "final"], Field(description="provisional: see waiting_for.")]
    waiting_for: Annotated[list[Literal["late_purchases", "unread_accounts", "transfers_to_review"]], Field(
        description="Why the amount can still change. late_purchases: before final_on, banks may still book purchases "
                    "of that month. unread_accounts: an account was not read since final_on. "
                    "transfers_to_review: some payments of that month may be transfers.")]
    final_on: Annotated[str, Field(description="The first day on which no late purchases are expected any more.")]
    settled: BudgetAnalyticsMonthSettled | None


class BudgetAnalyticsSavingsUnknown(BaseModel):
    """Transfers that may have been savings: the other account isn't in Hestia, or its kind isn't confirmed."""
    model_config = _READ
    outgoing: BudgetAnalyticsMonthlyBudgetMoney
    incoming: BudgetAnalyticsMonthlyBudgetMoney


class BudgetAnalyticsSavingsTransfers(BaseModel):
    """What moved between savings and the other accounts in the response's month. It is never part of the spending."""
    model_config = _READ
    status: Annotated[Literal["available", "partial", "unavailable"], Field(
        description="partial: unknown is not 0. unavailable: no savings account of this currency is known, or the "
                    "transfers can't be told apart.")]
    to_savings: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(description="Null if unavailable.")]
    from_savings: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(description="Null if unavailable.")]
    net: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="to_savings minus from_savings. Null if unavailable.")]
    unknown: BudgetAnalyticsSavingsUnknown


class BudgetAnalyticsIncomeSuggestion(BaseModel):
    """An income that may belong to another month: its payer paid twice for one month and not at all for the other.

    To answer, send the annotation request with this annotation and fingerprint, and with suggested_period or period as
    budget_period. Either one ends the suggestion.
    """
    model_config = _READ
    account_id: str
    entry_reference: str
    fingerprint: str
    annotation: BudgetAnalyticsAnnotation
    category_id: str
    amount: BudgetAnalyticsMonthlyBudgetMoney
    posted_on: str
    period: Annotated[str, Field(description="The month (YYYY-MM) that it counts towards now.")]
    suggested_period: Annotated[str, Field(description="The month without a payment, right before or after period.")]


class BudgetAnalyticsSavingsRunway(BaseModel):
    """For how many months the savings pay for the household's spending if no income came in at all. A ratio for
    orientation, never a forecast: no salary, rent or benefit counts, and no money on the current accounts. Clients
    show these figures and calculate nothing."""
    model_config = _READ
    status: Annotated[Literal["available", "partial", "no_balance", "no_history", "no_spending"], Field(description=(
        "The first that applies, in the order no_balance, no_history, no_spending, partial, available. "
        "no_balance: no savings account of the budget's currency has a known balance, so there is no estimate. "
        "no_history: the ledger doesn't reach back before from, so there is no estimate. no_spending: "
        "monthly_spending isn't above 0, so there is no estimate. partial: the estimate is there, but a savings "
        "balance is unknown or out of date, or an account's transactions are out of date, or a payment of the three "
        "months may still turn out to be a transfer between own accounts, so it can be wrong."))]
    savings: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(description=(
        "What is available on the savings accounts of the budget's currency, added up. An account without a known "
        "balance is left out, and status is then partial. Null for no_balance: an unknown balance is never shown "
        "as 0."))]
    balance_date: Annotated[Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")] | None, Field(description=(
        "The day (Europe/Warsaw) of the oldest reading among the balances in savings. Null if there is none."))]
    monthly_spending: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(description=(
        "Average of the three complete calendar months that from and to name: what the budget counts as an expense, "
        "minus refunds. Loan instalments count in full, also those that rent covers. Income, transfers between own "
        "accounts and card repayments don't count. Rounded to 2 decimals. Null if the ledger doesn't reach back "
        "before from."))]
    months: Annotated[Annotated[str, Field(pattern=r"^[0-9]+\.[0-9]$")] | None, Field(description=(
        "savings divided by monthly_spending, rounded down to one decimal, such as 3.0. Null unless status is "
        "available or partial."))]
    from_: Annotated[str, Field(alias="from", pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$", description=(
        "The first of the three months, YYYY-MM."))]
    to: Annotated[str, Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$", description=(
        "The last of the three months, YYYY-MM."))]


class BudgetAnalyticsMonthlyBudget(BaseModel):
    """Read-only owner-private monthly budget dashboard evaluated in Europe/Warsaw from one snapshot."""
    model_config = _READ
    period: str
    start: str
    end: str
    cutoff: str
    current_month: str
    evaluated_at: float
    evaluation_date: str
    evaluation_timezone: Literal["Europe/Warsaw"]
    currency: str
    available_currencies: list[str]
    configuration: BudgetAnalyticsMonthlyBudgetConfiguration
    coverage: BudgetAnalyticsMonthlyBudgetCoverage
    summary: BudgetAnalyticsMonthlyBudgetSummary | None
    expected_income: BudgetAnalyticsMonthlyBudgetExpectedIncome | None
    pace: BudgetAnalyticsMonthlyBudgetPace | None
    category_spend: list[BudgetAnalyticsMonthlyBudgetCategorySpend]
    pass_through: BudgetAnalyticsMonthlyBudgetPassThrough | None
    card_exposure: BudgetAnalyticsMonthlyBudgetCardExposure
    card_debt: Annotated[
        BudgetAnalyticsMonthlyBudgetCardDebt | None,
        Field(default=None, json_schema_extra=_OMIT),
    ] = None
    forecast: Annotated[BudgetAnalyticsMonthForecast | None, Field(default=None, json_schema_extra=_OMIT, description=(
        "The month-end forecast of the current month. Null for a past month, without a configured budget, and until "
        f"there are 14 days of history. Omitted before {MONTH_FORECAST_VERSION_LABEL}."))] = None
    month_result: Annotated[BudgetAnalyticsMonthResult | None, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "The result of the ended month. Null without a configured budget, or if that month had no income in this "
            f"currency. Omitted before {MONTH_RESULT_VERSION_LABEL}."))] = None
    savings_transfers: Annotated[BudgetAnalyticsSavingsTransfers, Field(
        default=None, json_schema_extra=_OMIT, description=f"Omitted before {MONTH_RESULT_VERSION_LABEL}.")] = None
    income_suggestions: Annotated[list[BudgetAnalyticsIncomeSuggestion], Field(
        default=None, json_schema_extra=_OMIT, description=(
            "Only those that concern the response's month, as period or as suggested_period. "
            f"Omitted before {INCOME_MONTH_VERSION_LABEL}."))] = None
    savings_runway: Annotated[BudgetAnalyticsSavingsRunway | None, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "For how many months the savings cover the recent spending. Null for a past month, without a configured "
            "budget, and when no savings account of the budget's currency is known. "
            f"Omitted before {SAVINGS_RUNWAY_VERSION_LABEL}."))] = None


class BudgetAnalyticsMonthSettlement(BaseModel):
    model_config = _READ
    period: str
    currency: str
    settled: BudgetAnalyticsMonthSettled | None
    changed: bool


class BudgetAnalyticsMonthSettledResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    settlement: BudgetAnalyticsMonthSettlement


class BudgetAnalyticsMoneyIncome(BaseModel):
    """What came in, never what is left of it: money cannot be traced inside an account."""
    model_config = _READ
    category_id: str
    name: str
    display_name: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    source: Literal["income", "rent"]
    budget_period: Annotated[str, Field(description="The month (YYYY-MM) whose budget the income belongs to. It can "
                                                    "be the next month. Rent belongs to its calendar month.")]
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    amount: BudgetAnalyticsMonthlyBudgetMoney


class BudgetAnalyticsMoneyAccount(BaseModel):
    model_config = _READ
    account_id: str
    kind: Literal["unknown", "current", "savings", "credit_card", "other"]
    bank_name: str
    product: str | None
    masked_suffix: str | None
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None
    status: Annotated[Literal["available", "stale", "unavailable"], Field(
        description="unavailable: no single usable available balance (ITAV) is stored.")]
    available: BudgetAnalyticsMonthlyBudgetMoney | None
    booked: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="Null for a credit card, because banks report different things there.")]
    held: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="Booked minus available: blocked, but not booked yet. Null if unknown or if more is available.")]
    credit_limit: BudgetAnalyticsMonthlyBudgetMoney | None
    debt: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="Credit card only: the limit minus what is available, blocked purchases included.")]
    holder: Annotated[BudgetAccountHolder | None, Field(default=None, json_schema_extra=_OMIT, description=(
        "The account holder, or null when unassigned. "
        f"Omitted before {ACCOUNT_HOLDER_VERSION_LABEL}."))] = None
    fetched_at: float | None
    incomes: list[BudgetAnalyticsMoneyIncome]
    for_later: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="Current account only: income that came in here and belongs to the budget of a later month. "
                    "Null when transactions are not from the same joint refresh, when a quarantined credit or "
                    "post-reference-date credit could affect it, or when transactions are stale.")]
    left_now: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="available minus for_later. Null when available or for_later is unknown. Same-day separate bank "
                    "balance and transaction requests carry date-only timestamps without a shared provider snapshot "
                    "token. It can include money left over from earlier months, and is too low if the later income "
                    "was already moved to another account.")]


class BudgetAnalyticsMoneyTotal(BaseModel):
    model_config = _READ
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    status: Annotated[Literal["available", "partial"], Field(
        description="partial: an account balance or current-account transaction fetch is stale, or an amount or "
                    "currency is unknown.")]
    current: BudgetAnalyticsMonthlyBudgetMoney
    savings: BudgetAnalyticsMonthlyBudgetMoney
    other: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="Accounts of the kind other, or without a confirmed kind.")]
    card_debt: BudgetAnalyticsMonthlyBudgetMoney
    after_cards: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="current minus card_debt, plus money on the way to a current account. Null if a current account or a card of this currency is unknown.")]
    in_transit: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        default=None, json_schema_extra=_OMIT, description=(
            "Money on the way from another own account to a current account, which no balance contains yet. Part of "
            "after_cards and left_now, but not of current. By holder, it belongs to the account that it is going to. "
            f"Omitted before {IN_TRANSIT_VERSION_LABEL}."))] = None
    for_later: BudgetAnalyticsMonthlyBudgetMoney
    left_now: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="after_cards minus for_later: what is left for the rest of this month and for saving. Null when "
                    "after_cards or a current account's for_later is unknown. Planned and everyday spending until the "
                    "month ends is not subtracted.")]


class BudgetAnalyticsMoneyHolder(BaseModel):
    """The totals of one holder's accounts. A joint account is its own group and is never split."""
    model_config = _READ
    holder: Annotated[BudgetAccountHolder | None, Field(description="Null: the accounts without a holder.")]
    totals: list[BudgetAnalyticsMoneyTotal]


class BudgetAnalyticsMoneyInTransit(BaseModel):
    """A transfer that left one of the accounts and that the bank of the other one hasn't shown yet."""
    model_config = _READ
    from_account_id: str
    to_account_id: str
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    amount: BudgetAnalyticsMonthlyBudgetMoney
    date: Annotated[str, Field(description="The day on which it was booked on the first account.")]
    counted: Annotated[bool, Field(
        description="Whether in_transit of the totals contains it. False if it goes to savings or a card, left more "
                    "than five days ago, or may already be in the balance.")]


class BudgetAnalyticsMoney(BaseModel):
    """Balances and incomes on the selected accounts, from the last fetches. Makes no bank request."""
    model_config = _READ
    evaluated_at: float
    evaluation_date: str
    period: str
    income_window: BudgetAnalyticsMonthlyBudgetIncomeWindow | None
    accounts: list[BudgetAnalyticsMoneyAccount]
    totals: list[BudgetAnalyticsMoneyTotal]
    holders: Annotated[list[BudgetAnalyticsMoneyHolder], Field(
        default=None, json_schema_extra=_OMIT, description=(
            "Joint accounts first, then people, then accounts without a holder. Empty while no account has one. "
            f"Omitted before {ACCOUNT_HOLDER_VERSION_LABEL}."))] = None
    in_transit: Annotated[list[BudgetAnalyticsMoneyInTransit], Field(
        default=None, json_schema_extra=_OMIT, description=(
            "Transfers of the last 14 days between own accounts without their second side, the oldest first. "
            f"Omitted before {IN_TRANSIT_VERSION_LABEL}."))] = None


class BudgetAnalyticsMoneyFlowLine(BaseModel):
    """Payments of one kind, added up."""
    model_config = _READ
    direction: Literal["in", "out"]
    kind: Annotated[Literal["income", "refund", "spending", "own_transfer", "set_aside", "unclassified"], Field(
        description="own_transfer: to or from another account of the owner. A payment that the budget counts keeps its "
                    "own kind, also if the other side is an account of the owner. set_aside: the budget leaves it out, "
                    "and the other side isn't known. unclassified: money that came in and that nobody has sorted yet.")]
    category_id: str | None
    name: str | None
    display_name: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    account_id: Annotated[str | None, Field(
        description="own_transfer only: the account on the other side. Null if it isn't selected, or if nobody can tell "
                    "which one it is.")]
    account_kind: Annotated[Literal["unknown", "current", "savings", "credit_card", "other"] | None, Field(
        description="own_transfer only: the kind of the account on the other side. unknown: the owner hasn't confirmed "
                    "it, or the payment names accounts of different kinds.")]
    amount: BudgetAnalyticsMonthlyBudgetMoney
    count: Annotated[int, Field(ge=1, description="How many payments.")]


class BudgetAnalyticsMoneyFlowAccount(BaseModel):
    """One account in one currency. opening + money_in - money_out + unexplained = closing, if all of them are known."""
    model_config = _READ
    account_id: str
    kind: Literal["unknown", "current", "savings", "credit_card", "other"]
    bank_name: str
    product: str | None
    masked_suffix: str | None
    holder: BudgetAccountHolder | None
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None
    opening: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="The booked balance before the first payment of the month. Null if neither the bank nor the known "
                    "payments tell it, and always null for a credit card.")]
    money_in: BudgetAnalyticsMonthlyBudgetMoney
    money_out: BudgetAnalyticsMonthlyBudgetMoney
    closing: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="The booked balance after the last payment up to cutoff.")]
    check: Annotated[Literal["matches", "differs", "not_possible"], Field(
        description="Whether the payments explain the difference between the bank's own balances at the start and at the "
                    "end. not_possible: the bank told no balance close to one of them, or it is a credit card.")]
    unexplained: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="What the payments don't explain: 0 if check is matches, null if it is not_possible. A payment can "
                    "be missing, or the bank booked it later.")]
    known_from: Annotated[str | None, Field(
        description="The first day with a known payment, if earlier ones of this month can be missing. Else null.")]
    lines: Annotated[list[BudgetAnalyticsMoneyFlowLine], Field(description="Money in first, the largest amount first.")]


class BudgetAnalyticsMoneyFlowChange(BaseModel):
    """By how much the accounts of one holder changed from the start of ``since`` to cutoff."""
    model_config = _READ
    since: str
    current: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="Null if there is no such account, or if nothing is known about it.")]
    savings: BudgetAnalyticsMonthlyBudgetMoney | None
    other: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="Accounts of the kind other, or without a confirmed kind.")]
    card_debt: Annotated[BudgetAnalyticsMonthlyBudgetMoney | None, Field(
        description="From the payments on the credit cards. More debt is a positive amount.")]
    complete: Annotated[bool, Field(description="False if payments since then can be missing.")]


class BudgetAnalyticsMoneyFlowTotal(BaseModel):
    """The current accounts of one holder taken together. A transfer between two of them isn't listed."""
    model_config = _READ
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    money_in: BudgetAnalyticsMonthlyBudgetMoney
    money_out: BudgetAnalyticsMonthlyBudgetMoney
    lines: list[BudgetAnalyticsMoneyFlowLine]
    unexplained: Annotated[BudgetAnalyticsMonthlyBudgetMoney, Field(
        description="The change of the current accounts in the month that the lines don't explain.")]
    month: BudgetAnalyticsMoneyFlowChange
    year: Annotated[BudgetAnalyticsMoneyFlowChange, Field(description="Since 1 January of the month's year.")]


class BudgetAnalyticsMoneyFlowHolder(BaseModel):
    """A joint account is its own group and is never split."""
    model_config = _READ
    holder: Annotated[BudgetAccountHolder | None, Field(description="Null: the accounts without a holder.")]
    totals: list[BudgetAnalyticsMoneyFlowTotal]


class BudgetAnalyticsMoneyFlow(BaseModel):
    """Where the money of each selected account came from and went in a month. Makes no bank request."""
    model_config = _READ
    period: str
    start: str
    end: str
    cutoff: Annotated[str, Field(description="The last day that is included: the end of the month, or today.")]
    evaluated_at: float
    transfer_scan_limited: Annotated[bool, Field(
        description="True if there were too many equal payments to pair them. Then only the owner's decisions and the "
                    "accounts named in the payments say what is a transfer between own accounts.")]
    accounts: Annotated[list[BudgetAnalyticsMoneyFlowAccount], Field(
        description="A closed account is listed only if it has payments in the month, or if a line names it.")]
    holders: Annotated[list[BudgetAnalyticsMoneyFlowHolder], Field(
        description="Joint accounts first, then people, then accounts without a holder.")]


BudgetReceiptMoney = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^-?[0-9]+(?:\.[0-9]+)?$")]
BudgetReceiptCursor = Annotated[str, Field(min_length=1, max_length=8192)]
BudgetReceiptDocumentKind = Literal["receipt", "invoice", "payment_confirmation"]
BudgetReceiptGmailGrantStatus = Literal["disabled", "active", "revoked"]
BudgetReceiptGmailSyncPhase = Literal["idle", "backfill", "incremental", "full_resync"]
BudgetReceiptGmailAttention = Literal["authorization", "configuration", "identity_mismatch", "quota"]
BudgetReceiptGmailParseFailedReason = Literal[*PARSE_FAILED_REASONS]


class BudgetReceiptParseTextRequest(BaseModel):
    model_config = _STRICT
    text: Annotated[str, Field(min_length=1, max_length=32768,
                               description="UTF-8 text is additionally capped at 32 KiB and 500 lines.")]
    source_kind: Annotated[Literal["paste", "local_ocr"], Field(
        description="Defaults to paste, stored as live_text. local_ocr is stored as local_ocr.",
        json_schema_extra=_OMIT,
    )] = "paste"


class BudgetReceiptLineInput(BaseModel):
    model_config = _STRICT
    line_kind: Literal["item", "deposit", "basket_discount", "other"]
    raw_name: Annotated[str, Field(min_length=1, max_length=128)]
    ptu_code: Literal["A", "B", "C", "D", "E", "F", "G"] | None
    quantity: BudgetReceiptMoney
    raw_unit: Annotated[str, Field(max_length=16)] | None
    unit_price_raw: BudgetReceiptMoney | None
    gross_line_total: BudgetReceiptMoney
    discount_amount: BudgetReceiptMoney
    net_line_total: BudgetReceiptMoney


class BudgetReceiptLinkRequest(BaseModel):
    model_config = _STRICT
    account_id: BudgetId
    entry_reference: BudgetAnalyticsReference
    candidate_token: Annotated[str, Field(
        min_length=1, max_length=4096,
        description="HMAC bound to the owner, transaction, three dates and merchant evidence shown at preview.")]


class BudgetReceiptManualLinkRequest(BaseModel):
    model_config = _STRICT
    transaction_id: Annotated[str, Field(
        pattern=r"^[1-9][0-9]{0,18}\.[0-9a-f]{64}$",
        description="Receipt-scoped identifier from transaction-search. Requires contract 0.67.0.")]


_ConfirmReceiptLines = Annotated[list[BudgetReceiptLineInput], Field(max_length=300)]


class BudgetReceiptConfirmRequest(BaseModel):
    model_config = _STRICT
    receipt_id: BudgetReceiptId
    expected_version: BudgetVersion
    raw_shop_name: Annotated[
        Annotated[str, Field(max_length=128)] | None,
        Field(
            default=None,
            description="Omit to keep the stored shop name unchanged; send null to clear.",
            json_schema_extra=_OMIT,
        ),
    ] = None
    raw_nip: Annotated[
        Annotated[str, Field(pattern=r"^(?:|[0-9]{10})$")] | None,
        Field(
            default=None,
            description="Omit to keep the stored NIP unchanged; send null to clear.",
            json_schema_extra=_OMIT,
        ),
    ] = None
    receipt_kind: Literal["purchase", "refund"]
    receipt_date: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                                       json_schema_extra={"format": "date"})]
    receipt_time: Annotated[str, Field(pattern=r"^(?:|(?:[01][0-9]|2[0-3]):[0-5][0-9])$")] | None
    total_amount: BudgetReceiptMoney
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    payment_method: Literal["card", "blik", "cash", "mixed", "unknown"]
    lines: Annotated[
        _ConfirmReceiptLines | None,
        Field(
            default=None,
            description="Omit or send null to keep stored lines unchanged and re-validate totals against them.",
            json_schema_extra=_OMIT,
        ),
    ] = None
    link: BudgetReceiptLinkRequest | BudgetReceiptManualLinkRequest | None


_ReceiptTransactionDay = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                                               json_schema_extra={"format": "date"})]
_ReceiptTransactionAmount = Annotated[str, Field(max_length=80, pattern=r"^[0-9]+(?:\.[0-9]+)?$")]


class BudgetReceiptTransactionSearchRequest(BaseModel):
    model_config = _STRICT
    receipt_id: BudgetReceiptId
    receipt_date: Annotated[_ReceiptTransactionDay | None, Field(
        description="Draft receipt date for the default date range and date-distance ranking. Defaults to the stored receipt date.",
        json_schema_extra=_OMIT)] = None
    total_amount: Annotated[_ReceiptTransactionAmount | None, Field(
        description="Draft receipt total for the percentage filter and amount differences. Defaults to the stored receipt total.",
        json_schema_extra=_OMIT)] = None
    currency: Annotated[Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None, Field(
        description="Draft currency for a receipt with no stored currency. Defaults to PLN for those receipts.",
        json_schema_extra=_OMIT)] = None
    amount_min: Annotated[_ReceiptTransactionAmount | None, Field(
        description="Custom minimum. Any custom amount bound replaces the percentage range. "
                    "From 0.77.0, also applies to PLN amounts in FX searches.", json_schema_extra=_OMIT)] = None
    amount_max: Annotated[_ReceiptTransactionAmount | None, Field(
        description="Custom maximum. Any custom amount bound replaces the percentage range. "
                    "From 0.77.0, also applies to PLN amounts in FX searches.", json_schema_extra=_OMIT)] = None
    date_from: Annotated[_ReceiptTransactionDay | None, Field(
        description="Omit or send null for 30 days before the receipt date, or 90 days before today (UTC) when undated.",
        json_schema_extra=_OMIT)] = None
    date_to: Annotated[_ReceiptTransactionDay | None, Field(
        description="Omit or send null for 60 days after the receipt date, or today (UTC) when undated.",
        json_schema_extra=_OMIT)] = None
    wide: Annotated[bool, Field(
        description="Use ±20% of the total and allow any merchant. Defaults to ±5% and matches distinctive merchant tokens when available.",
        json_schema_extra=_OMIT)] = False
    query: Annotated[Annotated[str, Field(max_length=128)] | None, Field(json_schema_extra=_OMIT)] = None
    account_id: Annotated[BudgetId | None, Field(json_schema_extra=_OMIT)] = None
    limit: Annotated[int, Field(ge=1, le=50, json_schema_extra=_OMIT)] = 25
    cursor: Annotated[BudgetReceiptCursor | None, Field(json_schema_extra=_OMIT)] = None
    include_linked: Annotated[bool, Field(
        description="From 0.76.0, include occupied transactions as informational rows. Defaults to false.",
        json_schema_extra=_OMIT)] = False
    sort: Annotated[Literal["date", "amount"], Field(
        description="From 0.76.0. Defaults to date, then amount; amount sorts by amount, then date. "
                    "Both orders compare absolute differences and break remaining ties by row ID. "
                    "Reuse the same sort and filters with the cursor.",
        json_schema_extra=_OMIT)] = "date"
    fx: Annotated[bool, Field(
        description="From 0.77.0, also search PLN debits for foreign-currency receipts with an NBP quote. "
                    "Defaults to true. Set false to use the amount bounds in the receipt currency.",
        json_schema_extra=_OMIT)] = True


class BudgetReceiptTransactionEvidenceAction(BaseModel):
    model_config = _READ
    target_receipt_id: BudgetReceiptId
    target_expected_version: BudgetVersion


class BudgetReceiptTransactionReceiptLink(BaseModel):
    model_config = _READ
    kind: Literal["receipt"]
    raw_shop_name: Annotated[str | None, Field(description="Digit-redacted shop name.")]
    receipt_date: _ReceiptTransactionDay | None
    evidence: Annotated[BudgetReceiptTransactionEvidenceAction, Field(
        description="Parameters for attach-evidence, present only for an eligible ledger owner "
                    "with budget.receipts.match and budget.receipts.edit.",
        json_schema_extra=_OMIT)] = None


class BudgetReceiptTransactionReservation(BaseModel):
    model_config = _READ
    kind: Literal["group", "transfer"]


class BudgetReceiptTransactionSearchItem(BaseModel):
    model_config = _READ
    id: str
    date: _ReceiptTransactionDay | None
    amount: _ReceiptTransactionAmount
    amount_delta: Annotated[str | None, Field(description="Signed transaction amount minus the receipt total, if known.")]
    includes_fee: Annotated[bool, Field(description="The transaction is closer to the receipt total plus the gateway fee.")]
    currency: str
    account_label: str
    counterparty: str | None
    title: str | None
    date_delta_days: Annotated[int, Field(
        description="From 0.76.0. Booking date minus the receipt reference date in days. "
                    "For an undated receipt, the search end date is the reference.",
        json_schema_extra=_OMIT)] = None
    linked_to: Annotated[BudgetReceiptTransactionReceiptLink | BudgetReceiptTransactionReservation | None, Field(
        description="From 0.76.0. Occupied rows cannot be selected for manual linking. Null for available rows.",
        json_schema_extra=_OMIT)] = None
    pln_estimate: Annotated[str, Field(
        description="From 0.77.0, the receipt total converted to PLN at the receipt-date NBP rate. "
                    "Present on FX search rows.", pattern=r"^[0-9]+(?:\.[0-9]+)?$", json_schema_extra=_OMIT)] = None
    delta_pct: Annotated[str, Field(
        description="From 0.77.0, the signed percentage difference between the debit and the PLN estimate. "
                    "Present on FX search rows.", pattern=r"^-?[0-9]+(?:\.[0-9]+)?$", json_schema_extra=_OMIT)] = None


class BudgetReceiptTransactionSearchResult(BaseModel):
    model_config = _READ
    items: list[BudgetReceiptTransactionSearchItem]
    next_cursor: str | None
    fx_unavailable: Annotated[bool, Field(
        description="From 0.77.0, true when FX search was enabled but no cached PLN estimate was available. "
                    "Only results in the receipt currency are returned.",
        json_schema_extra=_OMIT)] = None


class BudgetReceiptListRequest(BaseModel):
    model_config = _STRICT
    month: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}$")] | None = None
    status: Literal["draft", "confirmed", "needs_review", "imported"] | None = None
    statuses: Annotated[
        list[Literal["draft", "confirmed", "needs_review", "imported"]],
        Field(
            default=None,
            min_length=1,
            description="Filter by any of these statuses (duplicates ignored). Available from 0.65.0. "
                        "Omit status when using this field.",
            json_schema_extra=_OMIT,
        ),
    ] = None
    document_kind: BudgetReceiptDocumentKind | None = None
    linked: bool | None = None
    evidence: Literal["exclude", "only", "include"] = "exclude"
    row_keys: Annotated[
        list[BudgetAnalyticsRowKey],
        Field(
            default=None,
            min_length=1,
            max_length=500,
            description="Only receipts linked to these bank entries, alone or in a group, each given as "
                        "account_id/entry_reference. Needs budget.receipts.match. Available from "
                        f"{RECEIPTS_BY_ROW_KEYS_VERSION_LABEL}.",
            json_schema_extra=_OMIT,
        ),
    ] = None
    limit: Annotated[int, Field(ge=1, le=200)] = 50
    cursor: BudgetReceiptCursor | None = None

    @model_validator(mode="after")
    def _check_status_filters(self) -> "BudgetReceiptListRequest":
        if {"status", "statuses"} <= self.model_fields_set:
            raise ValueError("status and statuses are mutually exclusive")
        return self


class BudgetReceiptSearchRequest(BaseModel):
    model_config = _STRICT
    query: Annotated[str, Field(min_length=1, max_length=128)]
    limit: Annotated[int, Field(ge=1, le=200)] = 50
    cursor: BudgetReceiptCursor | None = None


class BudgetReceiptDeleteRequest(BaseModel):
    model_config = _STRICT
    receipt_id: BudgetReceiptId
    expected_version: BudgetVersion
    dissolve_group: Annotated[
        bool,
        Field(
            default=False,
            description=(
                "When true with expected_group_version and budget.receipts.match, dissolve an active or "
                "needs_review receipt group and restore surviving members/evidence before deleting this receipt."
            ),
            json_schema_extra=_OMIT,
        ),
    ] = False
    expected_group_version: Annotated[
        BudgetVersion | None,
        Field(
            default=None,
            description="Required current group version when dissolve_group is true; must be omitted or null otherwise.",
            json_schema_extra=_OMIT,
        ),
    ] = None

    @model_validator(mode="after")
    def _check_dissolve_group(self) -> "BudgetReceiptDeleteRequest":
        if self.dissolve_group and self.expected_group_version is None:
            raise ValueError("expected_group_version is required when dissolve_group is true")
        if not self.dissolve_group and self.expected_group_version is not None:
            raise ValueError("expected_group_version requires dissolve_group=true")
        return self


class BudgetReceiptLine(BudgetReceiptLineInput):
    model_config = _READ
    line_no: int
    raw_name_key: str


class BudgetReceiptLinkGroupRef(BaseModel):
    model_config = _READ
    group_id: BudgetReceiptId
    group_status: Literal["confirmed", "needs_review"]
    group_version: BudgetVersion
    member_count: Annotated[int, Field(ge=0)]
    fee_amount: BudgetReceiptMoney | None
    evidence_receipt_id: BudgetReceiptId | None


class BudgetReceiptLinkedTransaction(BaseModel):
    model_config = _READ
    account_label: str
    booking_date: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                                       json_schema_extra={"format": "date"})] | None
    amount: str | None
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None


class BudgetReceiptSummary(BaseModel):
    model_config = _READ
    receipt_id: BudgetReceiptId
    shop_id: str | None
    chain_key: str | None
    raw_shop_name: str | None
    display_shop_name: Annotated[str | None, Field(
        description="Canonical OCR issuer name when available. Emitted on list, search and detail from 0.61.0.",
        json_schema_extra=_OMIT,
    )] = None
    raw_nip: str | None
    receipt_kind: Literal["purchase", "refund"]
    receipt_date: str | None
    receipt_time: str | None
    total_amount: str | None
    currency: str | None
    payment_method: str | None
    status: Literal["draft", "confirmed", "needs_review", "imported"]
    source_kind: Literal["live_text", "local_ocr", "cloud_ai", "paste", "photo", "email", "attachment"]
    linked: bool
    linked_account_id: str | None
    linked_entry_ref: str | None
    version: int
    created_at: float
    updated_at: float
    image_available: bool
    image_expires_at: float | None
    raw_text_expires_at: float | None
    math_delta: str | None
    document_kind: BudgetReceiptDocumentKind | None = None
    invoice_number: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    due_date: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                                   json_schema_extra={"format": "date"})] | None = None
    import_expires_at: float | None = None
    forwarded_manually: bool = False
    forwarded_sender_domain: Annotated[str, Field(min_length=1, max_length=253)] | None = None
    gateway: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    gateway_status: Literal["registered", "paid"] | None = None
    fee_amount: str | None = None
    payee_host: Annotated[str, Field(min_length=1, max_length=253)] | None = None
    evidence_for_receipt_id: BudgetReceiptId | None = None
    has_document: bool = True
    card_last4: Annotated[str, Field(pattern=r"^[0-9]{4}$")] | None = None
    link_group: Annotated[BudgetReceiptLinkGroupRef | None, Field(default=None, json_schema_extra=_OMIT)] = None
    linked_transaction: Annotated[
        BudgetReceiptLinkedTransaction | None, Field(default=None, json_schema_extra=_OMIT)
    ] = None


class BudgetReceiptPaymentEvidence(BaseModel):
    model_config = _READ
    receipt_id: BudgetReceiptId
    gateway: str | None
    gateway_status: Literal["registered", "paid"] | None
    total_amount: str | None
    fee_amount: str | None
    receipt_date: str | None


_ReceiptFxSource = Literal["bank_original", "bank_remittance", "receipt_charged"]


class BudgetReceiptFxQuote(BaseModel):
    model_config = _READ
    rate: str = Field(description="NBP table A mid in PLN per one unit of unit_currency.")
    unit_currency: str
    publication_date: str
    table_number: str
    estimated_amount: str = Field(description="Receipt amount converted to the booked currency.")
    difference: str = Field(description="Booked magnitude minus estimate in the booked currency.")


class BudgetReceiptFxStatedRate(BaseModel):
    model_config = _READ
    source: _ReceiptFxSource
    rate: str = Field(description="Stated counter currency per one unit of unit currency, retaining source precision.")
    unit_currency: str
    counter_currency: str


class BudgetReceiptFxFee(BaseModel):
    model_config = _READ
    amount: str
    currency: str


class BudgetReceiptFx(BaseModel):
    model_config = _READ
    source: Literal["bank_original", "bank_remittance", "receipt_charged", "nbp"]
    receipt_amount: str
    receipt_currency: str
    booked_amount: str
    booked_currency: str
    implied_rate: str = Field(description="Booked currency per one unit of receipt currency.")
    quote: BudgetReceiptFxQuote | None
    stated_rate: BudgetReceiptFxStatedRate | None
    explicit_fee: BudgetReceiptFxFee | None = Field(description="Separately stated fee, when available.")
    conflicting: bool = Field(description="Source conflict requires resolution before the candidate can be linked.")


class BudgetReceiptDetail(BudgetReceiptSummary):
    lines: list[BudgetReceiptLine]
    payment_evidence: list[BudgetReceiptPaymentEvidence] = []
    review_reason: Annotated[Literal["encrypted_pdf", "pdf_too_large", "invalid_pdf_mime", "pdf_parse_timeout"], Field(
        default=None, json_schema_extra=_OMIT, description="Attachment issue on a Gmail forward in review, from 0.79.0.",
    )] = None
    rounding_delta: Annotated[str | None, Field(
        default=None, json_schema_extra=_OMIT, description="Confirmed card round-up in receipt currency, from 0.68.0.",
    )] = None
    fx_link: Annotated[BudgetReceiptFx | None, Field(
        default=None, json_schema_extra=_OMIT, description="Explicitly accepted FX link evidence from 0.70.0.",
    )] = None
    date_assumed: Annotated[bool, Field(
        default=False, json_schema_extra=_OMIT,
        description="True when parse-text could not read a date and filled in today's date in Warsaw. Cleared when "
                    f"the receipt is confirmed or another date is saved. Hint only. From "
                    f"{RECEIPT_DATE_ASSUMED_VERSION_LABEL}.",
    )] = False


class BudgetReceiptCandidate(BaseModel):
    model_config = _READ
    account_id: str
    entry_reference: str
    amount: str
    currency: str
    credit_debit_indicator: Literal["DBIT", "CRDT"]
    transaction_date: str | None
    booking_date: str | None
    value_date: str | None
    merchant_token_hit: bool
    match_strength: Literal["id", "nip", "distinctive", "generic", "none", "medium", "strong", "weak", "ambiguous"]
    date_distance: int
    candidate_token: Annotated[str, Field(min_length=1, max_length=4096)]
    match_rule: Annotated[Literal["rounded_up", "similar_amount"] | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="Card round-up from 0.68.0 or weak similar-amount candidate from 0.75.0.",
    )] = None
    rounding_delta: Annotated[str | None, Field(
        default=None, json_schema_extra=_OMIT, description="Bank amount minus receipt total, from 0.68.0.",
    )] = None
    amount_delta: Annotated[str | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="Signed bank debit amount minus receipt total in PLN for similar-amount candidates, from 0.75.0.",
    )] = None
    fx: Annotated[BudgetReceiptFx | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="FX candidate evidence from 0.70.0. Market estimates require explicit review.",
    )] = None
    account_label: Annotated[str | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="Masked last four characters of the account identifier, from 0.82.0. "
                    "Never a full identifier or an account holder name.",
    )] = None
    counterparty: Annotated[str | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="Whom the money went to, or who paid a refund, as the bank names them. Without card and account "
                    f"numbers. Omitted if the bank sent no name. From {RECEIPT_CANDIDATE_TEXT_VERSION_LABEL}.",
    )] = None
    title: Annotated[str | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="The bank's text for the payment, without card and account numbers. Omitted if the bank sent none. "
                    f"From {RECEIPT_CANDIDATE_TEXT_VERSION_LABEL}.",
    )] = None


class BudgetReceiptBulkPreviewRequest(BaseModel):
    """Empty JSON object. The authenticated owner determines the receipt set."""

    model_config = _STRICT


class BudgetReceiptBulkPreviewRow(BaseModel):
    model_config = _READ
    receipt: BudgetReceiptSummary
    candidate: BudgetReceiptCandidate
    counterparty: str | None
    amount_delta: str = Field(description="Booked debit minus receipt total in the receipt currency.")


class BudgetReceiptBulkPreviewResult(BaseModel):
    model_config = _READ
    rows: Annotated[list[BudgetReceiptBulkPreviewRow], Field(max_length=100)]
    truncated: bool = Field(description="The preview omitted receipts or matches because a limit was exceeded.")


class BudgetReceiptParseResult(BaseModel):
    model_config = _READ
    receipt_id: BudgetReceiptId
    draft: BudgetReceiptDetail
    candidates: list[BudgetReceiptCandidate]
    version: int
    no_bank_data: Annotated[bool | None, Field(default=None, json_schema_extra=_OMIT)] = None


class BudgetReceiptGroupTransactionCandidate(BaseModel):
    model_config = _READ
    account_id: str
    entry_reference: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    amount: str
    currency: str
    credit_debit_indicator: Literal["DBIT", "CRDT"]
    transaction_date: str | None
    booking_date: str | None
    value_date: str | None
    merchant_token_hit: bool
    match_strength: Literal["id", "nip", "distinctive", "generic", "none"]
    date_distance: int
    evidence_fingerprint: str
    candidate_token: Annotated[str, Field(min_length=1, max_length=4096)]


class BudgetReceiptGroupCandidate(BaseModel):
    model_config = _READ
    account_id: str
    entry_reference: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    amount: str
    currency: str
    credit_debit_indicator: Literal["DBIT", "CRDT"]
    transaction_date: str | None
    booking_date: str | None
    value_date: str | None
    match_strength: Literal["id", "nip", "distinctive", "generic", "none"]
    date_distance: int
    evidence_fingerprint: str
    candidate_token: Annotated[str, Field(min_length=1, max_length=4096)]
    fee_amount: BudgetReceiptMoney | None
    evidence_receipt_id: BudgetReceiptId | None
    members_sum: BudgetReceiptMoney
    member_receipt_ids: list[BudgetReceiptId]
    member_receipts: list[BudgetReceiptSummary]
    evidence: BudgetReceiptSummary | None = None


class BudgetReceiptGroupCandidatesRequest(BaseModel):
    model_config = _STRICT
    receipt_id: BudgetReceiptId


class BudgetReceiptGroupCandidatesResult(BaseModel):
    model_config = _READ
    anchor_receipt_id: BudgetReceiptId
    transactions: list[BudgetReceiptGroupTransactionCandidate]
    proposals: list[BudgetReceiptGroupCandidate]
    eligible_receipts: list[BudgetReceiptSummary]
    eligible_evidence: list[BudgetReceiptSummary]
    no_bank_data: Annotated[bool | None, Field(default=None, json_schema_extra=_OMIT)] = None


class BudgetReceiptGroupMemberInput(BaseModel):
    model_config = _STRICT
    receipt_id: BudgetReceiptId
    expected_version: BudgetVersion


class BudgetReceiptGroupLinkRequest(BaseModel):
    model_config = _STRICT
    link: BudgetReceiptLinkRequest
    members: Annotated[list[BudgetReceiptGroupMemberInput], Field(min_length=2, max_length=8)]
    evidence_receipt_id: Annotated[BudgetReceiptId | None, Field(default=None, json_schema_extra=_OMIT)] = None
    evidence_expected_version: Annotated[BudgetVersion | None, Field(default=None, json_schema_extra=_OMIT)] = None
    fee_amount: Annotated[BudgetReceiptMoney | None, Field(default=None, json_schema_extra=_OMIT)] = None

    @model_validator(mode="after")
    def _check_group_link(self) -> "BudgetReceiptGroupLinkRequest":
        member_ids = [member.receipt_id for member in self.members]
        if len(set(member_ids)) != len(member_ids):
            raise ValueError("members must contain unique receipt_id values")
        if (self.evidence_receipt_id is None) != (self.evidence_expected_version is None):
            raise ValueError("evidence_receipt_id and evidence_expected_version must be supplied together")
        if self.evidence_receipt_id is not None and self.evidence_receipt_id in set(member_ids):
            raise ValueError("evidence_receipt_id cannot also appear in members")
        if self.fee_amount is not None:
            if self.fee_amount.startswith("-"):
                raise ValueError("fee_amount must be non-negative")
            whole, frac = (self.fee_amount.split(".") + [""])[:2]
            if any(ch != "0" for ch in whole + frac) and self.evidence_receipt_id is None:
                raise ValueError("positive fee_amount requires evidence_receipt_id")
        return self


class BudgetReceiptGroupLinkResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    group: BudgetReceiptLinkGroupRef
    members: list[BudgetReceiptSummary]
    evidence: BudgetReceiptSummary | None
    linked_account_id: str | None
    linked_entry_ref: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None


class BudgetReceiptGroupUnlinkRequest(BaseModel):
    model_config = _STRICT
    group_id: BudgetReceiptId
    expected_version: BudgetVersion


class BudgetReceiptGroupUnlinkResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    unlinked: Literal[True]
    group_id: BudgetReceiptId
    members: list[BudgetReceiptSummary]
    evidence: BudgetReceiptSummary | None


class BudgetReceiptAttachEvidenceRequest(BaseModel):
    model_config = _STRICT
    receipt_id: BudgetReceiptId
    expected_version: BudgetVersion
    target_receipt_id: BudgetReceiptId
    target_expected_version: BudgetVersion


class BudgetReceiptEvidenceTarget(BaseModel):
    model_config = _READ
    receipt_id: BudgetReceiptId
    version: BudgetVersion
    raw_shop_name: str | None
    receipt_date: str


class BudgetReceiptDetailResult(BaseModel):
    model_config = _READ
    receipt: BudgetReceiptDetail
    # Present only when the receipt is needs_review, so it can re-issue a token for its own link.
    candidates: Annotated[
        list[BudgetReceiptCandidate] | None, Field(default=None, json_schema_extra=_OMIT),
    ] = None
    group_candidates: Annotated[
        list[BudgetReceiptGroupCandidate] | None, Field(default=None, json_schema_extra=_OMIT),
    ] = None
    no_bank_data: Annotated[bool | None, Field(default=None, json_schema_extra=_OMIT)] = None
    evidence_target: Annotated[
        BudgetReceiptEvidenceTarget | None, Field(
            default=None, json_schema_extra=_OMIT,
            description="Unique eligible confirmed target. Omitted before contract 0.69.0 or when ineligible. "
                        "Receipt-review device tokens require contract 0.74.0 and the owner's "
                        "budget.receipts.match and budget.receipts.edit grants for evidence suggestions.",
        ),
    ] = None


class BudgetReceiptGroupDetailResult(BaseModel):
    model_config = _READ
    group: BudgetReceiptLinkGroupRef
    members: list[BudgetReceiptSummary]
    evidence: BudgetReceiptSummary | None
    linked_account_id: str | None
    linked_entry_ref: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None
    payment_summary: Annotated[
        BudgetReceiptLinkedTransaction | None,
        Field(
            default=None, json_schema_extra=_OMIT,
            description="Masked booked payment (account label, date, amount and currency). "
                        f"Omitted before {GROUP_PAYMENT_SUMMARY_VERSION_LABEL}. "
                        "Null when the group is incomplete, the booked payment no longer matches, "
                        "or the caller lacks budget.view or budget.receipts.match.",
        ),
    ] = None


class BudgetReceiptDeviceGroupMember(BaseModel):
    model_config = _READ
    receipt_id: BudgetReceiptId
    raw_shop_name: str | None
    display_shop_name: str | None
    receipt_date: str | None
    due_date: str | None
    total_amount: str | None
    currency: str | None
    receipt_kind: Literal["purchase", "refund"]
    document_kind: BudgetReceiptDocumentKind | None


class BudgetReceiptDeviceGroupDetailResult(BaseModel):
    model_config = _READ
    group: BudgetReceiptLinkGroupRef
    members: list[BudgetReceiptDeviceGroupMember]
    evidence: BudgetReceiptDeviceGroupMember | None
    linked_transaction: BudgetReceiptLinkedTransaction | None


class BudgetReceiptConfirmResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    receipt: BudgetReceiptDetail


class BudgetReceiptListResult(BaseModel):
    model_config = _READ
    receipts: list[BudgetReceiptSummary]
    next_cursor: str | None


class BudgetReceiptDeleteResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    deleted: Literal[True]


class BudgetReceiptDeviceBrowserRequest(BaseModel):
    """Empty JSON object for pairing-code issuance and the device list."""

    model_config = _STRICT


class BudgetReceiptDevicePairResult(BaseModel):
    model_config = _READ
    code_id: BudgetReceiptId
    code: Annotated[str, Field(pattern=r"^[0-9A-HJKMNP-TV-Z]{8}$")]
    expires_at: float
    qr_payload: Annotated[str, Field(min_length=1, max_length=64)]


class BudgetReceiptDeviceCancelRequest(BaseModel):
    model_config = _STRICT
    code_id: BudgetReceiptId


class BudgetReceiptDeviceLoginRequest(BaseModel):
    model_config = _STRICT
    username: str
    password: Annotated[str, Field(json_schema_extra={"format": "password", "writeOnly": True})]
    device_name: Annotated[str, Field(min_length=1, max_length=64, description="Printable device name.")]


class BudgetReceiptDeviceRedeemRequest(BaseModel):
    model_config = _STRICT
    code: Annotated[str, Field(min_length=8, max_length=4096, description=(
        "Eight Crockford base32 characters after uppercasing, stripping spaces and dashes, "
        "and mapping O to 0 and I or L to 1. U is rejected."
    ))]
    device_name: Annotated[str, Field(min_length=1, max_length=64)]


class BudgetReceiptDeviceRedeemResult(BaseModel):
    model_config = _READ
    token: Annotated[str, Field(min_length=43, max_length=43)]
    token_id: BudgetReceiptId
    scope: Literal["receipts"]
    expires_at: AwareDatetime


class BudgetReceiptDeviceToken(BaseModel):
    model_config = _READ
    token_id: BudgetReceiptId
    device_name: Annotated[str, Field(min_length=1, max_length=64)]
    created_at: float
    last_used_at: float | None
    expires_at: float
    actor: Annotated[str | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="The account that holds the device. Sent only when X-Hestia-Contract-Version is 0.87.0 or later.",
    )] = None
    ended: Annotated[bool, Field(
        default=None, json_schema_extra=_OMIT,
        description="True once the token no longer works because its time is over. The device may have a newer one in "
                    f"this list. Omitted before {DEVICE_ENDED_VERSION_LABEL}.",
    )] = None


class BudgetReceiptDeviceRevokeRequest(BaseModel):
    model_config = _STRICT
    token_id: BudgetReceiptId


class BudgetReceiptDeviceRevokeResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    presence_kept: Annotated[bool, Field(
        default=None, json_schema_extra=_OMIT,
        description="Sent by device-token/revoke only. True: all budget access is gone, but another member's device "
                    "still counts for the alarm's presence, because the caller is not an alarm manager. False: "
                    f"nothing is left of the credential. Omitted before {ALARM_IDLE_VERSION_LABEL}.",
    )] = None

class BudgetReceiptGmailGrantRequest(BaseModel):
    model_config = _STRICT
    action: Literal["enable", "disable"]
    expected_version: BudgetVersion


class BudgetReceiptGmailRevokeRequest(BaseModel):
    model_config = _STRICT
    expected_version: BudgetVersion


class BudgetReceiptGmailSyncRequest(BaseModel):
    model_config = _STRICT
    force_full_resync: bool = False
    retry_parse_failed: bool = False


class BudgetReceiptGmailGrantResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    grant_status: BudgetReceiptGmailGrantStatus
    grant_generation: int
    version: int


class BudgetReceiptGmailSyncResult(BaseModel):
    model_config = _READ
    ok: Literal[True]
    sync_phase: BudgetReceiptGmailSyncPhase
    version: int


class BudgetReceiptGmailStatus(BaseModel):
    model_config = _READ
    enabled: bool
    configured: bool
    grant_status: BudgetReceiptGmailGrantStatus
    grant_generation: int
    version: int
    sync_phase: BudgetReceiptGmailSyncPhase
    attention: BudgetReceiptGmailAttention | None
    last_sync_at: float | None
    next_sync_at: float
    backoff_until: float
    failures: int
    last_http_status: int | None
    last_error: str | None
    pending_imported_count: int
    batch_processed_count: int
    parse_failed_reasons: dict[BudgetReceiptGmailParseFailedReason, int]
    google_revoke_url: Literal["https://myaccount.google.com/linkedapps"]
    google_revoke_affects_calendar_sync: Literal[True]


_RECEIPT_MODELS = (
    BudgetReceiptParseTextRequest, BudgetReceiptConfirmRequest, BudgetReceiptListRequest,
    BudgetReceiptSearchRequest, BudgetReceiptDeleteRequest, BudgetReceiptGroupCandidatesRequest,
    BudgetReceiptGroupMemberInput, BudgetReceiptGroupLinkRequest, BudgetReceiptGroupUnlinkRequest,
    BudgetReceiptParseResult, BudgetReceiptGroupTransactionCandidate, BudgetReceiptGroupCandidate,
    BudgetReceiptGroupCandidatesResult, BudgetReceiptDetailResult, BudgetReceiptGroupDetailResult,
    BudgetReceiptDeviceGroupMember, BudgetReceiptDeviceGroupDetailResult,
    BudgetReceiptGroupLinkResult, BudgetReceiptGroupUnlinkResult, BudgetReceiptConfirmResult,
    BudgetReceiptAttachEvidenceRequest, BudgetReceiptEvidenceTarget,
    BudgetReceiptBulkPreviewRequest, BudgetReceiptBulkPreviewResult,
    BudgetReceiptListResult, BudgetReceiptDeleteResult,
    BudgetReceiptManualLinkRequest, BudgetReceiptTransactionSearchRequest,
    BudgetReceiptTransactionSearchItem, BudgetReceiptTransactionSearchResult,
    BudgetReceiptTransactionEvidenceAction, BudgetReceiptTransactionReceiptLink,
    BudgetReceiptTransactionReservation,
    BudgetReceiptDeviceBrowserRequest, BudgetReceiptDevicePairResult, BudgetReceiptDeviceCancelRequest,
    BudgetReceiptDeviceLoginRequest, BudgetReceiptDeviceRedeemRequest,
    BudgetReceiptDeviceRedeemResult, BudgetReceiptDeviceToken, BudgetReceiptDeviceRevokeRequest,
    BudgetReceiptDeviceRevokeResult,

    BudgetReceiptGmailGrantRequest, BudgetReceiptGmailRevokeRequest, BudgetReceiptGmailSyncRequest,
    BudgetReceiptGmailGrantResult, BudgetReceiptGmailSyncResult, BudgetReceiptGmailStatus,
)


# Payslips (0.83.0). Values use the exact store formats; the store validators stay authoritative.
PAYSLIP_HEADLINE_FIELDS = ("employer_name", "employer_nip", "pay_period", "payment_date", "gross_amount",
                           "net_amount", "pit_advance", "social_employee", "health")
BudgetPayslipId = Annotated[str, Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]
BudgetPayslipMoney = Annotated[str, Field(pattern=r"^(?:0|[1-9][0-9]{0,6})\.[0-9]{2}$",
                                          description="Exact PLN amount with two decimals.")]
BudgetPayslipPeriod = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}$", description="Pay period month.")]
BudgetPayslipDate = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
BudgetPayslipEmployerName = Annotated[str, Field(
    min_length=1, max_length=128,
    description="One line with a letter. National-ID, IBAN, card or e-mail shapes, runs of five or more digits, "
                "and the owner's own username are refused with 422 budget_payslip_sensitive_field.")]
BudgetPayslipNip = Annotated[str, Field(pattern=r"^[0-9]{10}$", description="Checksum-valid employer NIP.")]
BudgetPayslipComponentCode = Literal[*PAYSLIP_COMPONENT_CODES]


class BudgetPayslipParseTextRequest(BaseModel):
    model_config = _STRICT
    text: Annotated[str, Field(min_length=1, max_length=65536,
                               description="UTF-8 text is additionally capped at 64 KiB and 2000 lines. "
                                           "It is parsed in memory and never stored or echoed.")]


# Matches the sidecar's MAX_PDF_BYTES; the request carries standard padded base64.
PAYSLIP_PDF_MAX_BYTES = 5 * 1024 * 1024
PAYSLIP_PDF_BASE64_CHARS = 4 * -(-PAYSLIP_PDF_MAX_BYTES // 3)
PAYSLIP_PDF_BODY_BYTES = PAYSLIP_PDF_BASE64_CHARS + 1024


class BudgetPayslipParsePdfRequest(BaseModel):
    model_config = _STRICT
    pdf_base64: Annotated[str, Field(
        min_length=4, max_length=PAYSLIP_PDF_BASE64_CHARS,
        description="Standard padded base64 of one PDF, at most 5 MiB decoded and 10 pages. Only the isolated "
                    "parser sidecar reads it; neither the bytes nor the extracted text are stored or echoed.")]


class BudgetPayslipComponentInput(BaseModel):
    model_config = _STRICT
    code: BudgetPayslipComponentCode
    amount: BudgetPayslipMoney


class BudgetPayslipConfirmRequest(BaseModel):
    """Every headline field is required: a value or an explicit null. Nothing is copied from the draft."""

    model_config = _STRICT
    payslip_id: BudgetPayslipId
    expected_version: BudgetVersion
    employer_name: BudgetPayslipEmployerName | None
    employer_nip: BudgetPayslipNip | None
    pay_period: BudgetPayslipPeriod | None
    payment_date: BudgetPayslipDate | None
    gross_amount: BudgetPayslipMoney | None
    net_amount: BudgetPayslipMoney | None
    pit_advance: BudgetPayslipMoney | None
    social_employee: BudgetPayslipMoney | None
    health: BudgetPayslipMoney | None
    components: Annotated[list[BudgetPayslipComponentInput], Field(
        max_length=len(PAYSLIP_COMPONENT_CODES), description="Unique codes; replaces the stored set.")]


class BudgetPayslipListRequest(BaseModel):
    model_config = _STRICT
    limit: Annotated[int, Field(ge=1, le=100)] = 50
    cursor: Annotated[BudgetPayslipId | None, Field(
        description="next_cursor from the previous page.")] = None


class BudgetPayslipDeleteRequest(BaseModel):
    model_config = _STRICT
    payslip_id: BudgetPayslipId
    expected_version: BudgetVersion


class BudgetPayslipComponent(BaseModel):
    model_config = _READ
    code: BudgetPayslipComponentCode
    amount: str


class BudgetPayslipLinkedTransaction(BaseModel):
    model_config = _READ
    account_id: str
    entry_reference: str


class BudgetPayslipListLink(BudgetPayslipLinkedTransaction):
    fingerprint: str = Field(description="The credit's financial fingerprint when it was linked. A credit whose "
                                         "current fingerprint differs has changed since.")


class BudgetPayslipSummary(BaseModel):
    model_config = _READ
    id: BudgetPayslipId
    status: Literal["draft", "confirmed"]
    source_kind: Literal["paste", "pdf"]
    currency: Literal["PLN"]
    employer_name: str | None
    employer_nip: str | None
    pay_period: str | None
    payment_date: str | None
    gross_amount: str | None
    net_amount: str | None
    pit_advance: str | None
    social_employee: str | None
    health: str | None
    linked: bool
    version: int
    draft_expires_at: float | None
    created_at: float
    updated_at: float
    linked_transaction: Annotated[BudgetPayslipListLink | None, Field(
        default=None, json_schema_extra=_OMIT,
        description=f"The owner-linked salary credit, null when unlinked. Sent only when X-Hestia-Contract-Version "
                    f"is {PAYSLIP_LIST_LINK_VERSION_LABEL} or later.")] = None


class BudgetPayslipDetail(BudgetPayslipSummary):
    components: list[BudgetPayslipComponent]
    linked_transaction: BudgetPayslipLinkedTransaction | None = Field(
        default=None, description="The owner-linked salary credit, from 0.85.0; null when unlinked.")


class BudgetPayslipDraft(BudgetPayslipDetail):
    missing: list[str] = Field(description="Fields a confirmed payslip still needs.")
    flags: list[str] = Field(description="Fixed review hints, such as net_mismatch or <field>_invalid.")


class BudgetPayslipParseResult(BaseModel):
    model_config = _READ
    payslip_id: BudgetPayslipId
    version: int
    draft: BudgetPayslipDraft


class BudgetPayslipResult(BaseModel):
    model_config = _READ
    payslip: BudgetPayslipDetail


class BudgetPayslipListResult(BaseModel):
    model_config = _READ
    payslips: list[BudgetPayslipSummary]
    next_cursor: BudgetPayslipId | None


class BudgetPayslipDeleteResult(BaseModel):
    model_config = _READ
    deleted: Literal[True]


BudgetPayslipFingerprint = Annotated[str, Field(
    pattern=r"^[0-9a-f]{64}$", description="Financial fingerprint of the credit as shown in link-candidates.")]


class BudgetPayslipLinkCandidatesRequest(BaseModel):
    model_config = _STRICT
    payslip_id: BudgetPayslipId


class BudgetPayslipLinkRequest(BaseModel):
    """The owner's explicit pick from link-candidates. Nothing is ever linked automatically."""

    model_config = _STRICT
    payslip_id: BudgetPayslipId
    expected_version: BudgetVersion
    account_id: BudgetId
    entry_reference: BudgetAnalyticsReference
    fingerprint: BudgetPayslipFingerprint


class BudgetPayslipUnlinkRequest(BaseModel):
    model_config = _STRICT
    payslip_id: BudgetPayslipId
    expected_version: BudgetVersion


class BudgetPayslipLinkCandidate(BaseModel):
    model_config = _READ
    account_id: str
    entry_reference: str
    booking_date: str = Field(description="Booking date, or the value date when the bank sent none.")
    amount: str
    currency: str
    fingerprint: str
    account_label: Annotated[str | None, Field(
        default=None, json_schema_extra=_OMIT,
        description="Masked last four characters of the account identifier. Never a full identifier or a name.",
    )] = None


class BudgetPayslipLinkCandidatesResult(BaseModel):
    model_config = _READ
    payslip_id: BudgetPayslipId
    version: int
    candidates: list[BudgetPayslipLinkCandidate] = Field(
        description="At most 10 booked credits equal to net pay, closest to the payment date first.")


_PAYSLIP_MODELS = (
    BudgetPayslipParseTextRequest, BudgetPayslipParsePdfRequest, BudgetPayslipComponentInput,
    BudgetPayslipConfirmRequest, BudgetPayslipListRequest, BudgetPayslipDeleteRequest, BudgetPayslipComponent,
    BudgetPayslipSummary, BudgetPayslipDetail, BudgetPayslipDraft, BudgetPayslipParseResult, BudgetPayslipResult,
    BudgetPayslipListResult, BudgetPayslipDeleteResult, BudgetPayslipLinkedTransaction,
    BudgetPayslipLinkCandidatesRequest, BudgetPayslipLinkRequest, BudgetPayslipUnlinkRequest,
    BudgetPayslipLinkCandidate, BudgetPayslipLinkCandidatesResult,
)


class BudgetAnalyticsMonthlyBudgetDailyPoint(BaseModel):
    model_config = _READ
    date: str
    cumulative_spent: BudgetAnalyticsMonthlyBudgetMoney


class BudgetAnalyticsMonthlyBudgetSeriesCategory(BaseModel):
    model_config = _READ
    category_id: str | None
    name: Annotated[str | None, Field(json_schema_extra=_OMIT)] = None
    display_name: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    display_label: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    one_off: Annotated[bool, Field(json_schema_extra=_OMIT)] = False
    one_off_key: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$", json_schema_extra=_OMIT)] = None
    net_spending: BudgetAnalyticsMonthlyBudgetMoney


class BudgetAnalyticsMonthlyBudgetSeriesMonth(BaseModel):
    model_config = _READ
    period: str
    has_activity: bool
    is_current_month: bool
    income_estimate_partial: bool
    provisional: bool
    start_budget: BudgetAnalyticsMonthlyBudgetMoney
    spent: BudgetAnalyticsMonthlyBudgetMoney
    categories: list[BudgetAnalyticsMonthlyBudgetSeriesCategory]


class BudgetAnalyticsMonthlyBudgetCategoryLabel(BaseModel):
    model_config = _READ
    category_id: str
    name: str
    display_name: Annotated[str | None, Field(default=None, json_schema_extra=_OMIT)] = None
    archived: bool


class BudgetAnalyticsMonthlyBudgetSeries(BaseModel):
    model_config = _READ
    daily: Annotated[list[BudgetAnalyticsMonthlyBudgetDailyPoint], Field(min_length=1, max_length=31)]
    months: Annotated[list[BudgetAnalyticsMonthlyBudgetSeriesMonth], Field(min_length=1, max_length=12)]
    category_labels: list[BudgetAnalyticsMonthlyBudgetCategoryLabel]


class BudgetAnalyticsMonthlyBudgetCharts(BaseModel):
    """Read-only owner-private monthly budget dashboard and chart series evaluated from one snapshot."""
    model_config = _READ
    budget: BudgetAnalyticsMonthlyBudget
    series: BudgetAnalyticsMonthlyBudgetSeries | None



_HouseholdGrantId = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", min_length=64, max_length=64)]
_HouseholdAlias = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", min_length=64, max_length=64)]
_HouseholdMoney = Annotated[str, Field(min_length=1, max_length=192)]


class BudgetHouseholdAccess(BaseModel):
    """Discovery. The only household read that does not take X-Budget-Grant."""
    model_config = _READ
    grant_id: _HouseholdGrantId


class BudgetHouseholdAccount(BaseModel):
    model_config = _READ
    account_id: _HouseholdAlias
    ordinal: Annotated[int, Field(ge=1)]


class BudgetHouseholdAccounts(BaseModel):
    model_config = _READ
    grant_id: _HouseholdGrantId
    accounts: list[BudgetHouseholdAccount]


class BudgetHouseholdSeriesDay(BaseModel):
    model_config = _READ
    date: str
    cumulative_spent: _HouseholdMoney


class BudgetHouseholdSeriesCategory(BaseModel):
    model_config = _READ
    category_id: _HouseholdAlias | None
    net_spending: _HouseholdMoney


class BudgetHouseholdSeriesMonth(BaseModel):
    model_config = _READ
    period: str
    has_activity: bool
    is_current_month: bool
    income_estimate_partial: bool
    provisional: bool
    start_budget: _HouseholdMoney
    spent: _HouseholdMoney
    categories: list[BudgetHouseholdSeriesCategory]


class BudgetHouseholdCategoryLabel(BaseModel):
    model_config = _READ
    category_id: _HouseholdAlias
    name: str
    archived: bool
    color_hue: BudgetCategoryHue | None


class BudgetHouseholdSeries(BaseModel):
    model_config = _READ
    daily: list[BudgetHouseholdSeriesDay]
    months: list[BudgetHouseholdSeriesMonth]
    category_labels: list[BudgetHouseholdCategoryLabel]


class BudgetHouseholdMonthlyBudget(BaseModel):
    """Same calculations as the owner dashboard, with grant-scoped aliases and safe labels."""
    model_config = _READ
    grant_id: _HouseholdGrantId
    budget: BudgetAnalyticsMonthlyBudget
    series: BudgetHouseholdSeries


class BudgetHouseholdMoney(BaseModel):
    model_config = _READ
    currency: str
    expenses: _HouseholdMoney
    refunds: _HouseholdMoney
    income: _HouseholdMoney
    net_spending: _HouseholdMoney


class BudgetHouseholdOverviewMonth(BaseModel):
    model_config = _READ
    month: str
    currencies: list[BudgetHouseholdMoney]


class BudgetHouseholdOverviewCategory(BaseModel):
    model_config = _READ
    category_id: _HouseholdAlias | None
    label: str | None
    archived: bool
    color_hue: BudgetCategoryHue | None
    currency: str
    expenses: _HouseholdMoney
    refunds: _HouseholdMoney
    income: _HouseholdMoney
    net_spending: _HouseholdMoney


class BudgetHouseholdOverview(BaseModel):
    model_config = _READ
    grant_id: _HouseholdGrantId
    period: str
    currencies: list[BudgetHouseholdMoney]
    months: list[BudgetHouseholdOverviewMonth]
    categories: list[BudgetHouseholdOverviewCategory]


class BudgetHouseholdTransaction(BaseModel):
    model_config = _READ
    id: _HouseholdAlias
    date: str
    account_id: _HouseholdAlias
    category_id: _HouseholdAlias | None
    kind: Literal["expense", "income", "refund", "excluded", "unclassified_credit", "transfer"]
    currency: str
    amount: _HouseholdMoney
    direction: Literal["DBIT", "CRDT"]


class BudgetHouseholdTransactions(BaseModel):
    model_config = _READ
    grant_id: _HouseholdGrantId
    transactions: list[BudgetHouseholdTransaction]
    filtered_total: int
    next_cursor: str | None


class BudgetHouseholdCategory(BaseModel):
    model_config = _READ
    id: _HouseholdAlias
    label: str
    archived: bool
    color_hue: BudgetCategoryHue | None


class BudgetHouseholdCategories(BaseModel):
    model_config = _READ
    grant_id: _HouseholdGrantId
    categories: list[BudgetHouseholdCategory]


class BudgetHouseholdRule(BaseModel):
    model_config = _READ
    id: _HouseholdAlias
    field: Literal["description", "counterparty_name", "mcc"]
    operator: Literal["contains", "equals"]
    category_id: _HouseholdAlias | None
    kind: Literal["auto", "expense", "income", "refund", "excluded"]
    priority: int
    enabled: bool


class BudgetHouseholdRules(BaseModel):
    model_config = _READ
    grant_id: _HouseholdGrantId
    rules: list[BudgetHouseholdRule]


class BudgetHouseholdTransferLeg(BaseModel):
    model_config = _READ
    account_id: _HouseholdAlias
    date: str
    amount: _HouseholdMoney
    currency: str


class BudgetHouseholdTransfer(BaseModel):
    model_config = _READ
    id: _HouseholdAlias
    status: Literal["suggested", "accepted", "review", "boundary", "rejected", "undone"]
    debit: BudgetHouseholdTransferLeg
    credit: BudgetHouseholdTransferLeg


class BudgetHouseholdTransfers(BaseModel):
    model_config = _READ
    grant_id: _HouseholdGrantId
    transfers: list[BudgetHouseholdTransfer]
    filtered_total: int
    next_cursor: str | None


class BudgetHouseholdSpendingLimit(BaseModel):
    model_config = _READ
    category_id: _HouseholdAlias
    currency: str
    monthly_limit: str
    warning_percent: Annotated[int, Field(ge=1, le=99)]
    status: Literal["within", "approaching", "at_limit", "exceeded"]
    net_spending: _HouseholdMoney


class BudgetHouseholdSpendingLimits(BaseModel):
    model_config = _READ
    grant_id: _HouseholdGrantId
    limits: list[BudgetHouseholdSpendingLimit]


class BudgetHouseholdRecurringHint(BaseModel):
    model_config = _READ
    ordinal: Annotated[int, Field(ge=1)]
    amount: _HouseholdMoney
    currency: str
    cadence: str
    first_date: str
    last_date: str
    occurrence_count: Annotated[int, Field(ge=0)]


class BudgetHouseholdRecurring(BaseModel):
    model_config = _READ
    grant_id: _HouseholdGrantId
    hints: list[BudgetHouseholdRecurringHint]


class BudgetHouseholdMortgageSchedule(BaseModel):
    model_config = _READ
    id: _HouseholdAlias
    ordinal: Annotated[int, Field(ge=1)]
    currency: str
    amount: _HouseholdMoney
    enabled: bool
    due_day: Annotated[int, Field(ge=1, le=31)]
    start_date: str
    end_date: str | None
    paid_months: list[str]


class BudgetHouseholdMortgageReminder(BaseModel):
    model_config = _READ
    schedule_id: _HouseholdAlias
    due_date: str | None
    status: Literal["overdue", "due_today", "due_soon", "upcoming", "completed"]


class BudgetHouseholdMortgages(BaseModel):
    model_config = _READ
    grant_id: _HouseholdGrantId
    evaluation_date: str
    schedules: list[BudgetHouseholdMortgageSchedule]
    reminders: list[BudgetHouseholdMortgageReminder]


class BudgetHouseholdInboxItem(BaseModel):
    model_config = _READ
    id: _HouseholdAlias
    kind: Literal["mortgage_due", "spending_limit"]
    read: bool
    status: str
    schedule_id: _HouseholdAlias | None = None
    due_date: str | None = None
    category_id: _HouseholdAlias | None = None
    currency: str | None = None
    period: str | None = None


class BudgetHouseholdInbox(BaseModel):
    model_config = _READ
    grant_id: _HouseholdGrantId
    evaluation_date: str
    unread_count: Annotated[int, Field(ge=0)]
    items: list[BudgetHouseholdInboxItem]


class BudgetHouseholdQuarantine(BaseModel):
    model_config = _READ
    grant_id: _HouseholdGrantId
    uncertain_count: Annotated[int, Field(ge=0)]
    unresolved_count: Annotated[int, Field(ge=0)]
    import_unresolved_count: Annotated[int, Field(ge=0)]


class BudgetHouseholdPassThrough(BaseModel):
    model_config = _READ
    rent_category_id: _HouseholdAlias
    mortgage_category_id: _HouseholdAlias


class BudgetHouseholdSettings(BaseModel):
    """Bootstrap month config only. An absent owner entry is an empty income list and null pass-through."""
    model_config = _READ
    grant_id: _HouseholdGrantId
    income_category_ids: list[_HouseholdAlias]
    pass_through: BudgetHouseholdPassThrough | None


_HOUSEHOLD_MODELS = (BudgetHouseholdAccess, BudgetHouseholdAccounts, BudgetHouseholdMonthlyBudget,
                     BudgetHouseholdOverview, BudgetHouseholdTransactions, BudgetHouseholdCategories,
                     BudgetHouseholdRules, BudgetHouseholdTransfers, BudgetHouseholdSpendingLimits,
                     BudgetHouseholdRecurring, BudgetHouseholdMortgages, BudgetHouseholdInbox,
                     BudgetHouseholdQuarantine, BudgetHouseholdSettings)

_ANALYTICS_MODELS = (BudgetAnalyticsCategoryCreateRequest, BudgetAnalyticsCategoryUpdateRequest,
                     BudgetAnalyticsCategoryColorSpreadRequest, BudgetAnalyticsCategoryColorSpreadResult,
                     BudgetAnalyticsAnnotationRequest, BudgetAnalyticsTransactionsByKeysRequest,
                     BudgetCategoryTranslationSetRequest, BudgetCategoryTranslationDeleteRequest,
                     BudgetLabelTranslationSetRequest, BudgetLabelTranslationDeleteRequest,
                     BudgetTranslationImportRequest, BudgetCategoryTranslationSetResult,
                     BudgetCategoryTranslationDeleteResult, BudgetLabelTranslationSetResult,
                     BudgetLabelTranslationDeleteResult, BudgetTranslationImportResult,
                     BudgetAnalyticsRulePreviewRequest, BudgetAnalyticsRuleSaveRequest,
                     BudgetAnalyticsTransferDecisionRequest, BudgetAnalyticsSpendingLimitSaveRequest,
                     BudgetAnalyticsMortgageSaveRequest, BudgetAnalyticsMortgagePaymentSetRequest,
                     BudgetAnalyticsInboxMarkRequest, BudgetAnalyticsCategories,
                     BudgetAnalyticsCategoryResult, BudgetAnalyticsAnnotationResult,
                     BudgetAnalyticsRules, BudgetAnalyticsRuleResult, BudgetAnalyticsPreviewResult,
                     BudgetAnalyticsRuleBatchPreviewRequest, BudgetAnalyticsRuleBatchSaveRequest,
                     BudgetAnalyticsBatchPreview, BudgetAnalyticsBatchPreviewResult,
                     BudgetAnalyticsRuleBatch, BudgetAnalyticsRuleBatchResult,
                     BudgetAnalyticsOverview, BudgetAnalyticsTransactions, BudgetAnalyticsTransfers,
                     BudgetAnalyticsUncategorisedAmount, BudgetAnalyticsUncategorisedSuggestion,
                     BudgetAnalyticsUncategorisedGroup, BudgetAnalyticsUncategorisedGroups,
                     BudgetAnalyticsDecisionResult, BudgetAnalyticsRecurring,
                     BudgetAnalyticsSpendingLimits, BudgetAnalyticsSpendingLimitResult,
                     BudgetAnalyticsMortgages, BudgetAnalyticsMortgageScheduleResult, BudgetAnalyticsMortgageReferenceCandidates,
                     BudgetAnalyticsMortgagePaymentResult, BudgetAnalyticsMonthSettledRequest,
                     BudgetAnalyticsMonthSettledResult, BudgetAnalyticsInbox,
                     BudgetAnalyticsInboxMarkResult, BudgetAnalyticsQuarantine, BudgetAnalyticsForecast,
                     BudgetAnalyticsQuarantineBatchRequest, BudgetAnalyticsQuarantineImportKey,
                     BudgetAnalyticsQuarantineDismissResult,
                     BudgetAnalyticsMonthlyBudget, BudgetAnalyticsMonthlyBudgetDailyPoint,
                     BudgetAnalyticsMonthlyBudgetSeriesCategory, BudgetAnalyticsMonthlyBudgetSeriesMonth,
                     BudgetAnalyticsMonthlyBudgetCategoryLabel, BudgetAnalyticsMonthlyBudgetSeries,
                     BudgetAnalyticsMonthlyBudgetCharts, BudgetAnalyticsMoney, BudgetAnalyticsMoneyFlow)


_BUDGET_MODELS = (BudgetSelectionRequest, BudgetKindRequest, BudgetCreditLimitRequest, BudgetAccountHolderRequest,
                  BudgetConnectionStateRequest,
                  BudgetBackgroundSelectionRequest, BudgetRefreshRequest,
                  BudgetConsentStartRequest, BudgetConsentFlowRequest, BudgetConsentPending,
                  BudgetConsents, BudgetConsentRenewalReminders, BudgetConsentReconcile,
                  BudgetConsentStarted, BudgetConsentCompleted, BudgetConsentCanceled,
                  BudgetConnections, BudgetAccounts, BudgetStatus, BudgetTransactions,
                  BudgetBalances, BudgetLimits, BudgetJobs, BudgetAccountSaved, BudgetConnectionSaved,
                  BudgetRefreshAccepted, BudgetError, BudgetConflict)


def _ref(name: str) -> dict:
    return {"$ref": f"#/components/schemas/{name}"}


# The RBAC floor for each contracted operation, as `x-required-role` (mirrors web._ROUTE_MIN_ROLE;
# "public" = no auth). A test pins each value to web._required_role / web._is_public_route — so a
# mislabelled role fails CI rather than misleading a client.
_PATH_ROLES = {
    ("POST", "/api/budget/payslips/parse-text"): "admin",
    ("POST", "/api/budget/payslips/parse-pdf"): "admin",
    ("POST", "/api/budget/payslips/confirm"): "admin",
    ("POST", "/api/budget/payslips/list"): "admin",
    ("GET", "/api/budget/payslips/detail"): "admin",
    ("POST", "/api/budget/payslips/delete"): "admin",
    ("POST", "/api/budget/payslips/link-candidates"): "admin",
    ("POST", "/api/budget/payslips/link"): "admin",
    ("POST", "/api/budget/payslips/unlink"): "admin",
    ("GET", "/api/budget/analytics/overview"): "admin",
    ("GET", "/api/budget/analytics/transactions"): "admin",
    ("GET", "/api/budget/analytics/uncategorised"): "admin",
    ("POST", "/api/budget/analytics/transactions-by-keys"): "admin",
    ("GET", "/api/budget/analytics/categories"): "admin",
    ("GET", "/api/budget/analytics/rules"): "admin",
    ("GET", "/api/budget/analytics/transfers"): "admin",
    ("GET", "/api/budget/analytics/recurring"): "admin",
    ("GET", "/api/budget/analytics/spending-limits"): "admin",
    ("GET", "/api/budget/analytics/mortgages"): "admin",
    ("GET", "/api/budget/analytics/mortgage-reference-candidates"): "admin",
    ("GET", "/api/budget/analytics/inbox"): "admin",
    ("GET", "/api/budget/analytics/quarantine"): "admin",
    ("GET", "/api/budget/analytics/forecast"): "admin",
    ("GET", "/api/budget/analytics/monthly-budget"): "admin",
    ("GET", "/api/budget/analytics/monthly-budget/charts"): "admin",
    ("GET", "/api/budget/analytics/money"): "admin",
    ("GET", "/api/budget/analytics/money-flow"): "admin",
    ("GET", "/api/budget/household/access"): "viewer",
    ("GET", "/api/budget/household/report-accounts"): "viewer",
    ("GET", "/api/budget/household/monthly-budget"): "viewer",
    ("GET", "/api/budget/household/overview"): "viewer",
    ("GET", "/api/budget/household/transactions"): "viewer",
    ("GET", "/api/budget/household/categories"): "viewer",
    ("GET", "/api/budget/household/rules"): "viewer",
    ("GET", "/api/budget/household/transfers"): "viewer",
    ("GET", "/api/budget/household/spending-limits"): "viewer",
    ("GET", "/api/budget/household/recurring"): "viewer",
    ("GET", "/api/budget/household/mortgages"): "viewer",
    ("GET", "/api/budget/household/inbox"): "viewer",
    ("GET", "/api/budget/household/quarantine"): "viewer",
    ("GET", "/api/budget/household/monthly-budget-settings"): "viewer",
    ("POST", "/api/budget/analytics/category-create"): "admin",
    ("POST", "/api/budget/analytics/category-update"): "admin",
    ("POST", "/api/budget/analytics/category-translation-set"): "admin",
    ("POST", "/api/budget/analytics/category-translation-delete"): "admin",
    ("POST", "/api/budget/analytics/label-translation-set"): "admin",
    ("POST", "/api/budget/analytics/label-translation-delete"): "admin",
    ("POST", "/api/budget/analytics/translation-import"): "admin",
    ("POST", "/api/budget/analytics/category-colors-spread"): "admin",
    ("POST", "/api/budget/analytics/annotation"): "admin",
    ("POST", "/api/budget/analytics/rule-preview"): "admin",
    ("POST", "/api/budget/analytics/rule-save"): "admin",
    ("POST", "/api/budget/analytics/rule-batch-preview"): "admin",
    ("POST", "/api/budget/analytics/rule-batch-save"): "admin",
    ("POST", "/api/budget/analytics/transfer-decision"): "admin",
    ("POST", "/api/budget/analytics/spending-limit-save"): "admin",
    ("POST", "/api/budget/analytics/mortgage-save"): "admin",
    ("POST", "/api/budget/analytics/mortgage-payment-set"): "admin",
    ("POST", "/api/budget/analytics/month-settled"): "admin",
    ("POST", "/api/budget/analytics/inbox-mark"): "admin",
    ("POST", "/api/budget/analytics/quarantine-dismiss"): "admin",
    ("POST", "/api/budget/analytics/quarantine-dismiss-batch"): "admin",
    ("POST", "/api/budget/receipts/parse-text"): "admin",
    ("POST", "/api/budget/receipts/confirm"): "admin",
    ("POST", _P_RECEIPT_BULK_PREVIEW): "admin",
    ("POST", "/api/budget/receipts/list"): "admin",
    ("POST", "/api/budget/receipts/search"): "admin",
    ("POST", "/api/budget/receipts/transaction-search"): "admin",
    ("POST", _P_RECEIPT_DEVICE_TX_SEARCH): "admin",
    ("GET", "/api/budget/receipts/detail"): "admin",
    ("GET", "/api/budget/receipts/group/detail"): "admin",
    ("GET", _P_RECEIPT_DEVICE_GROUP_DETAIL): "admin",
    ("POST", "/api/budget/receipts/group/candidates"): "admin",
    ("POST", "/api/budget/receipts/group/link"): "admin",
    ("POST", "/api/budget/receipts/group/unlink"): "admin",
    ("POST", "/api/budget/receipts/attach-evidence"): "admin",
    ("GET", "/api/budget/receipts/image"): "admin",
    ("POST", "/api/budget/receipts/delete"): "admin",
    ("POST", "/api/budget/receipts/device-token/pair-code"): "admin",
    ("POST", "/api/budget/receipts/device-token/pair-code-cancel"): "admin",
    ("POST", "/api/budget/receipts/device-token/login"): "public",
    ("POST", "/api/budget/receipts/device-token/redeem"): "public",
    ("POST", "/api/budget/receipts/device-token/list"): "admin",
    ("POST", "/api/budget/receipts/device-token/revoke"): "admin",

    ("POST", "/api/budget/receipts/gmail-grant"): "admin",
    ("POST", "/api/budget/receipts/gmail-revoke"): "admin",
    ("POST", "/api/budget/receipts/gmail-sync"): "admin",
    ("GET", "/api/budget/receipts/gmail-status"): "admin",

    ("GET", "/api/budget/enable-banking/callback"): "public",
    ("GET", "/api/budget/consent/pending"): "admin",
    ("GET", "/api/budget/consent/status"): "admin",
    ("GET", "/api/budget/consent/renewal-reminders"): "admin",
    ("GET", "/api/budget/consent/reconcile"): "admin",
    ("POST", "/api/budget/consent/start"): "admin",
    ("POST", "/api/budget/consent/complete"): "admin",
    ("POST", "/api/budget/consent/cancel"): "admin",
    ("POST", "/api/control"): "operator",
    ("POST", "/api/ir"): "operator",
    ("POST", "/api/scene"): "operator",
    ("POST", "/api/name"): "admin",
    ("GET", _P_WHOLE_HOME): "admin",
    ("POST", _P_WHOLE_HOME): "admin",
    ("GET", _P_INACTIVE): "admin",
    ("POST", _P_INACTIVE): "admin",
    ("GET", _P_ASSISTANT_DEVICES): "admin",
    ("POST", _P_ASSISTANT_DEVICES): "admin",
    ("GET", _P_SETTINGS): "viewer",
    ("POST", _P_SETTINGS): "viewer",
    ("GET", _P_ROOM_ICONS): "viewer",
    ("POST", _P_ROOM_ICONS): "admin",
    ("POST", "/api/login"): "public",
    ("POST", "/api/logout"): "public",
    ("GET", "/api/auth/features"): "public",
    ("POST", "/api/auth/qr-code"): "viewer",
    ("POST", "/api/auth/qr-redeem"): "public",
    ("POST", "/api/auth/device-token"): "viewer",
    ("GET", "/api/whoami"): "viewer",
    ("GET", "/api/me/capabilities"): "viewer",
    ("GET", "/api/discovery"): "viewer",
    ("GET", _P_AUTOMATIONS): "admin",
    ("POST", _P_AUTOMATIONS): "admin",
    ("POST", "/api/automations/delete"): "admin",
    ("GET", "/api/audit"): "viewer",
    ("GET", "/api/events"): "viewer",
    ("GET", _P_USERS): "admin",
    ("POST", _P_USERS): "admin",
    ("GET", "/api/users/grants"): "admin",
    ("POST", "/api/users/grants"): "admin",
    ("POST", "/api/users/role"): "admin",
    ("POST", "/api/users/disabled"): "admin",
    ("POST", "/api/users/reset-password"): "admin",
    ("POST", "/api/me/password"): "viewer",
    ("GET", "/api/rf433"): "admin",
    ("GET", "/api/db/stats"): "admin",
    ("GET", _P_CALENDARS): "viewer",
    ("GET", _P_CALENDAR_INSTANCES): "viewer",
    ("POST", _P_CALENDAR_EVENTS): "operator",
    ("POST", _P_CALENDAR_DELETE): "operator",
    ("POST", _P_ALARM_PRESENCE): "viewer",
    ("DELETE", _P_ALARM_PRESENCE): "viewer",
    ("GET", _P_ALARM_STATUS): "admin",
    ("PUT", _P_ALARM_MODE): "admin",
    ("GET", _P_ALARM_SETTINGS): "admin",
    ("PUT", _P_ALARM_SETTINGS): "admin",
    ("GET", _P_ALARM_EVENTS): "admin",
    ("POST", _P_ALARM_ACK): "admin",
    ("POST", _P_ALARM_ACK_ALL): "admin",
    ("POST", ALARM_PUSH_PATH): "admin",
    ("DELETE", ALARM_PUSH_PATH): "admin",
    ("GET", ALARM_DEVICES_PATH): "operator",
    ("POST", ALARM_DEVICES_UNENROLL_PATH): "admin",
    ("POST", ALARM_MEMBERS_LEAVE_OUT_PATH): "admin",
    ("GET", PRESENCE_HISTORY_PATH): "admin",
    ("PUT", PRESENCE_HISTORY_CONSENT_PATH): "admin",
    ("DELETE", PRESENCE_HISTORY_CONSENT_PATH): "viewer",
    ("GET", _P_BUDGET_CONNECTIONS): "admin",
    ("GET", _P_BUDGET_ACCOUNTS): "admin",
    ("GET", _P_BUDGET_STATUS): "admin",
    ("GET", _P_BUDGET_TRANSACTIONS): "admin",
    ("GET", _P_BUDGET_BALANCES): "admin",
    ("GET", _P_BUDGET_LIMITS): "admin",
    ("POST", _P_BUDGET_SELECTION): "admin",
    ("POST", _P_BUDGET_KIND): "admin",
    ("POST", _P_BUDGET_CREDIT_LIMIT): "admin",
    ("POST", _P_BUDGET_HOLDER): "admin",
    ("POST", _P_BUDGET_CONNECTION_STATE): "admin",
    ("POST", _P_BUDGET_BACKGROUND): "admin",
    ("POST", _P_BUDGET_REFRESH): "admin",
    ("GET", _P_BUDGET_JOBS): "admin",
    ("GET", _P_MCP_CONSENT): "viewer",
    ("POST", _P_MCP_CONSENT + "/approve"): "viewer",
    ("POST", _P_MCP_CONSENT + "/deny"): "viewer",
    ("GET", _P_MCP_GRANTS): "viewer",
    ("POST", _P_MCP_GRANTS + "/revoke"): "viewer",
    ("GET", _P_MCP_CLIENTS): "admin",
    ("POST", _P_MCP_CLIENTS): "admin",
    ("POST", _P_MCP_CLIENTS + "/revoke"): "admin",
}


def _component_schemas() -> dict:
    """The OpenAPI ``components.schemas`` map for every model, with cross-refs under that path."""
    _, combined = models_json_schema(
        [(model, "validation")
         for model in (*_CONTROL_MODELS, ControlSuccess, ControlError, *_COMMAND_MODELS,
                       *_READ_MODELS, *_AUTH_MODELS, *_AUTOMATION_MODELS, *_EVENT_MODELS,
                       *_ALARM_MODELS, *_USER_MODELS, *_CALENDAR_MODELS, *_BUDGET_MODELS, *_ANALYTICS_MODELS,
                       *_RECEIPT_MODELS, *_PAYSLIP_MODELS, *_HOUSEHOLD_MODELS, *_MCP_MODELS)],
        ref_template="#/components/schemas/{model}",
    )
    schemas = combined.get("$defs", {})
    # The request body is the discriminated union over the per-op models. The explicit `mapping` ties
    # each wire `op` value to its schema (tooling can't infer "switch" → "ControlSwitch" on its own).
    schemas["ControlRequest"] = {
        "oneOf": [_ref(m.__name__) for m in _CONTROL_MODELS],
        "discriminator": {
            "propertyName": "op",
            "mapping": {m.model_fields["op"].annotation.__args__[0]: f"#/components/schemas/{m.__name__}"
                        for m in _CONTROL_MODELS},
        },
        "description": "A device control command — one variant per device op.",
    }
    # One SSE `data:` frame — a discriminated union on `type` over the live-event variants.
    _events = {"discovery_changed": DiscoveryChangedEvent, "state": StateEvent, "activity": ActivityEvent,
               "globals": GlobalsEvent, "klima": KlimaEvent, "alarm": AlarmLiveEvent}
    schemas["LiveEvent"] = {
        "oneOf": [_ref(m.__name__) for m in _events.values()],
        "discriminator": {"propertyName": "type",
                          "mapping": {k: f"#/components/schemas/{m.__name__}" for k, m in _events.items()}},
        "description": "One Server-Sent-Events frame (the JSON after `data:`).",
    }
    return schemas


def build_openapi() -> dict:
    """Assemble the OpenAPI 3.1 document for the current contract slice. Deterministic (no clock/host),
    so the checked-in ``docs/api/openapi.json`` stays byte-stable across regenerations."""
    err = {"content": {_APP_JSON: {"schema": _ref("ControlError")}}}
    auth_err = {"content": {_APP_JSON: {"schema": _ref("AuthError")}}}
    auth_body_errors = {
        "408": {"description": "request body read timed out", **auth_err},
        "411": {"description": "Content-Length is required", **auth_err},
        "413": {"description": "request body exceeds the byte limit", **auth_err},
        "415": {"description": "Content-Type must be application/json", **auth_err},
    }
    contract_version_schema = {"type": "string", "pattern": r"^0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$"}
    globals_contract_desc = (
        "Negotiate crib_humidity and opt-in crib_battery_ok (present only when HESTIA_RTL433_BATTERY_WARN "
        "is enabled) on Globals / GlobalsPatch starting at 0.62.0. Earlier versions or an omitted version "
        "omit those keys entirely."
    )
    globals_contract_header = {
        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
        "description": globals_contract_desc,
        "schema": contract_version_schema,
    }
    discovery_contract_header = {
        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
        "description": globals_contract_desc + _DISCOVERY_HOUSEHOLD_VOCAB_NOTE,
        "schema": contract_version_schema,
    }
    globals_contract_query = {
        "name": "contract_version", "in": "query", "required": False,
        "description": globals_contract_desc,
        "schema": contract_version_schema,
    }
    invalid_contract_err = {"description": "invalid contract version", **err}
    automation_contract_header = {
        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
        "description": f"{AUTOMATION_VERSION_VERSION_LABEL} or later adds version to the answer.",
        "schema": contract_version_schema,
    }
    automation_conflict_err = {
        "description": "automation_version_conflict: the rule isn't the expected_version any more, nothing was saved",
        **err}
    alarm_unavailable = {"description": "alarm database or authorization unavailable", **err}
    doc = {
        "openapi": "3.1.0",
        "info": {
            "title": "hestia API",
            "version": CONTRACT_VERSION,
            "description": "Local cloud-free smart-home control API. Generated from hestia/api_contract.py "
            "— do not edit by hand; run `python -m hestia.api_contract`.\n\n"
            "The authentication middleware returns 503 and keeps the login if a database failure prevents it "
            "from checking credentials or route permissions. "
            "The error is `alarm_unavailable` on alarm routes, `budget_unavailable` on budget routes, "
            "and `auth_unavailable` elsewhere. Routes under `/api/auth/` use AuthError, calendar routes use "
            "CalendarError, and other routes use the usual JSON object with `ok: false` and an `error` string.",
        },
        "paths": {
            "/api/control": {
                "post": {
                    "operationId": "control",
                    "summary": "Issue a device control command",
                    "description": "Requires the operator role.",
                    "requestBody": {
                        "required": True,
                        "content": {_APP_JSON: {"schema": _ref("ControlRequest")}},
                    },
                    "responses": {
                        "200": {
                            "description": "command sent to the device",
                            "content": {_APP_JSON: {"schema": _ref("ControlSuccess")}},
                        },
                        "400": {"description": "malformed command", **err},
                        "503": {"description": "device unavailable / command rejected", **err},
                    },
                }
            },
            "/api/ir": {
                "post": {
                    "operationId": "ir",
                    "summary": "Transmit a saved IR signal via the Flipper",
                    "description": "Requires the operator role.",
                    "requestBody": {
                        "required": True,
                        "content": {_APP_JSON: {"schema": _ref("IrRequest")}},
                    },
                    "responses": {
                        # the IR success body is just {"ok": true} (no `sent` frame, unlike /api/control)
                        "200": {"description": "transmitted",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "malformed", **err},
                        "503": {"description": "IR disabled / queue full / failed", **err},
                    },
                }
            },
            "/api/scene": {
                "post": {
                    "operationId": "scene",
                    "summary": "Run a house-wide scene (all lights/blinds on/off)",
                    "description": "Requires the operator role. 200 reports how many device commands landed.",
                    "requestBody": {
                        "required": True,
                        "content": {_APP_JSON: {"schema": _ref("SceneRequest")}},
                    },
                    "responses": {
                        "200": {"description": "scene dispatched",
                                "content": {_APP_JSON: {"schema": _ref("SceneResult")}}},
                        "400": {"description": "unknown scene", **err},
                    },
                }
            },
            "/api/name": {
                "post": {
                    "operationId": "setName",
                    "summary": "Set a device's registry labels (name / room / type / endpoint)",
                    "description": "Requires the admin role. Save failure maps to 500 (not 503).",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("NameRequest")}}},
                    "responses": {
                        "200": {"description": "labels saved",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "malformed", **err},
                        "500": {"description": "registry save failed", **err},
                    },
                }
            },
            _P_SETTINGS: {
                "get": {
                    "operationId": "getSettings",
                    "summary": "The logged-in user's UI preferences",
                    "description": "Requires the viewer role. All keys present, null when unset.",
                    "responses": {
                        "200": {"description": "the user's settings",
                                "content": {_APP_JSON: {"schema": _ref("Settings")}}},
                    },
                },
                "post": {
                    "operationId": "setSettings",
                    "summary": "Update UI preferences (partial — only the keys sent are persisted)",
                    "description": "Requires the viewer role.",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("SettingsUpdate")}}},
                    "responses": {
                        "200": {"description": "saved",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "malformed", **err},
                    },
                },
            },
            _P_ROOM_ICONS: {
                "get": {
                    "operationId": "getRoomIcons",
                    "summary": "Shared room→emoji map",
                    "description": "Requires the viewer role. A bare object (room name → emoji); {} when none set.",
                    "responses": {
                        "200": {
                            "description": "the room→icon map",
                            "content": {_APP_JSON: {
                                "schema": {"type": "object", "additionalProperties": {"type": "string"}}}},
                        },
                    },
                },
                "post": {
                    "operationId": "setRoomIcon",
                    "summary": "Set one room's emoji (send icon=\"\" to clear)",
                    "description": _ADMIN_ROLE_DESC,
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("RoomIconRequest")}}},
                    "responses": {
                        "200": {"description": "saved",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "malformed", **err},
                    },
                },
            },
            _P_WHOLE_HOME: {
                "get": {
                    "operationId": "getWholeHome",
                    "summary": "Which devices are opted out of the house-wide \"all\" sweeps",
                    "description": f"{_ADMIN_ROLE_DESC} Registry-only config — kept off DeviceInfo so the "
                                   "device snapshot stays wire-stable for pinned native clients.",
                    "responses": {
                        "200": {"description": "the opt-out config",
                                "content": {_APP_JSON: {"schema": _ref("WholeHomeConfig")}}},
                    },
                },
                "post": {
                    "operationId": "setWholeHome",
                    "summary": "Opt one device in/out of the house-wide \"all\" sweeps",
                    "description": _ADMIN_ROLE_DESC,
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("WholeHomeRequest")}}},
                    "responses": {
                        "200": {"description": "saved",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "malformed", **err},
                        "500": {"description": "registry save failed", **err},
                    },
                },
            },
            _P_INACTIVE: {
                "get": {
                    "operationId": "getInactiveDevices",
                    "summary": "The devices that discovery leaves out because they are marked as inactive",
                    "description": f"{_ADMIN_ROLE_DESC} Available from {INACTIVE_DEVICES_VERSION_LABEL}."
                                   f"{_INACTIVE_ALIASES_NOTE}",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
                        "schema": contract_version_schema,
                        "description": f"From {INACTIVE_KLIMA_ALIASES_VERSION_LABEL}, adds klima.aliases when "
                                       "HESTIA_KLIMA_IR_ALIASES is configured. Earlier versions or an omitted "
                                       "header omit the key.",
                    }],
                    "responses": {
                        "200": {"description": "the inactive devices and the air conditioning",
                                "content": {_APP_JSON: {"schema": _ref("InactiveDevices")}}},
                        "400": invalid_contract_err,
                    },
                },
                "post": {
                    "operationId": "setInactiveDevice",
                    "summary": "Mark a device or the air conditioning as inactive, or active again",
                    "description": f"{_ADMIN_ROLE_DESC} It never switches the device itself. Available from "
                                   f"{INACTIVE_DEVICES_VERSION_LABEL}.",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("InactiveRequest")}}},
                    "responses": {
                        "200": {"description": "saved",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "malformed, an unknown device, or alarm_sensor_in_use: the alarm "
                                               "settings still name this sensor", **err},
                        "500": {"description": "registry save failed, or alarm_unavailable: the alarm settings could "
                                               "not be read. Nothing is marked. A device made active is active, and the save is repeated.", **err},
                    },
                },
            },
            _P_ASSISTANT_DEVICES: {
                "get": {
                    "operationId": "getAssistantDevices",
                    "summary": "What an administrator may allow assistants to control, and what is allowed",
                    "description": f"{_ADMIN_ROLE_DESC} Active lights, blinds, thermostats and plugs, and the air "
                                   f"conditioning. Available from {ASSISTANT_DEVICES_VERSION_LABEL}.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
                        "schema": contract_version_schema,
                        "description": f"From {ASSISTANT_MULTI_CHANNEL_VERSION_LABEL}, adds multi_channel on "
                                       f"switch-capable device targets. From {ASSISTANT_CHANNELS_VERSION_LABEL}, adds "
                                       "channel_mode (one, two, or unknown). Earlier versions or an omitted header "
                                       "omit them.",
                    }],
                    "responses": {
                        "200": {"description": "the devices, each with whether it is allowed",
                                "content": {_APP_JSON: {"schema": _ref("AssistantDevices")}}},
                        "400": invalid_contract_err,
                    },
                },
                "post": {
                    "operationId": "setAssistantDevice",
                    "summary": "Allow assistants to control a device or the air conditioning, or mark a 2-channel switch",
                    "description": f"{_ADMIN_ROLE_DESC} Nothing is allowed at first. It never switches the device "
                                   f"itself. Available from {ASSISTANT_DEVICES_VERSION_LABEL}.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
                        "schema": contract_version_schema,
                        "description": f"From {ASSISTANT_MULTI_CHANNEL_VERSION_LABEL}, allows setting or clearing "
                                       f"multi_channel on a switch-capable device target. From "
                                       f"{ASSISTANT_CHANNELS_VERSION_LABEL}, allows setting channel_mode (one, two, "
                                       "or unknown).",
                    }],
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("AssistantDeviceRequest")}}},
                    "responses": {
                        "200": {"description": "saved",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "malformed, assistant_target_not_allowed: not in the list of the GET, "
                                               "multi_channel_not_supported, multi_channel_configured, "
                                               "or alarm_sensor_in_use: the alarm settings name this device", **err},
                        "500": {"description": "registry save failed, or alarm_unavailable: the alarm settings could "
                                               "not be read. Nothing is allowed. A device no longer allowed stays so, "
                                               "and the save is repeated.", **err},
                    },
                },
            },
            "/api/audit": {
                "get": {
                    "operationId": "audit",
                    "summary": "Recent audit-log rows (newest first, capped 200)",
                    "description": "Alarm audit rows require alarm.view and system.manage_users." + _AUDIT_IDLE_NOTE
                    + _AUDIT_MEMBERS_NOTE + _AUDIT_CREDENTIAL_NOTE + _AUDIT_HOUSEHOLD_NOTE,
                    "responses": {
                        "200": {"description": "the audit feed",
                                "content": {_APP_JSON: {"schema": _ref("AuditFeed")}}},
                    },
                }
            },
            "/api/events": {
                "get": {
                    "operationId": "events",
                    "summary": "Live updates (Server-Sent Events)",
                    "description": "In catalog mode, ioc.view permits device updates and alarm.view permits alarm "
                    "events from 0.90.0. In the roles-only phase, viewers can stream device updates and administrators "
                    "can stream alarm events. Each `data:` frame is one LiveEvent. `:`-comment keepalives carry no data. Browser/native clients "
                    "auto-reconnect (the stream closes on a max-lifetime deadline).",
                    "parameters": [globals_contract_header, globals_contract_query],
                    "responses": {
                        "200": {
                            "description": "the event stream (one LiveEvent per data frame)",
                            "content": {"text/event-stream": {"schema": _ref("LiveEvent")}},
                        },
                        "400": invalid_contract_err,
                    },
                }
            },
            _P_ALARM_PRESENCE: {
                "post": {
                    "operationId": "reportAlarmPresence",
                    "summary": "Report this device home or away",
                    "description": "Requires an opted-in device token (hdt1.) with presence.report. "
                    "Coordinates are rejected. Available from 0.90.0.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
                        "schema": {"type": "string"},
                        "description": f"From {PRESENCE_REPLACED_VERSION_LABEL}, a device whose reporting another "
                                       "device of the same person took over under 0.99.0 gets 403 "
                                       "alarm_presence_replaced. Older versions get 401 device_token_revoked or "
                                       f"403 budget_forbidden. From {SEVERAL_REPORTERS_VERSION_LABEL} no device "
                                       "is replaced any more.",
                    }],
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("AlarmPresenceRequest")}}},
                    "responses": {
                        "200": {"description": "recorded",
                                "content": {_APP_JSON: {"schema": _ref("AlarmPresenceResult")}}},
                        "403": {"description": "alarm_presence_replaced when negotiated, or another refusal", **err},
                        "400": {"description": "invalid body or coordinates", **err},
                        "429": {"description": "rate limited", "headers": _LOGIN_RETRY_HEADERS, **err},
                        "503": alarm_unavailable,
                    },
                },
                "delete": {
                    "operationId": "withdrawAlarmPresence",
                    "summary": "Stop this device reporting presence",
                    "description": "Acts on the calling device token (hdt1.) only, and needs no particular permission. "
                    "The device leaves the presence quorum and its token loses presence.report, which only a fresh "
                    "opt-in can bring back. The token itself stays valid while it has another permission; otherwise it is "
                    "revoked. Existing alarm push registrations don't change. Audited as alarm_device_unenrolled. "
                    f"Available from {PRESENCE_WITHDRAW_VERSION_LABEL}.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": True,
                        "schema": {"type": "string"}, "description": f"At least {PRESENCE_WITHDRAW_VERSION_LABEL}.",
                    }],
                    "responses": {
                        "200": {"description": "withdrawn, or nothing was left to withdraw",
                                "content": {_APP_JSON: {"schema": _ref("AlarmPresenceWithdrawal")}}},
                        "400": {"description": "invalid contract version", **err},
                        "401": {"description": "device_token_revoked: the device no longer counts. device_token_expired: "
                                "it can't report any more. device_token_invalid: unknown, or rotated to a new token, "
                                "which must then make this call itself. auth_unauthenticated: a session, not a "
                                "device token", **err},
                        "403": {"description": "a legacy receipt token", **err},
                        "429": {"description": "rate limited", "headers": {"Retry-After": {
                            "description": "Seconds until another withdrawal is allowed.",
                            "schema": {"type": "integer", "minimum": 1}}}, **err},
                        "503": {**alarm_unavailable, "description": "unavailable, or the database was busy: nothing "
                                "changed, so try again"},
                    },
                },
            },
            _P_ALARM_STATUS: {
                "get": {
                    "operationId": "getAlarmStatus",
                    "summary": "Arming mode, occupancy, and last event",
                    "description": "Requires alarm.view. Usernames only; no coordinates. Available from 0.90.0."
                    + _ALARM_IDLE_NOTE + _ALARM_MEMBERS_NOTE,
                    "responses": {
                        "200": {"description": "current alarm status",
                                "content": {_APP_JSON: {"schema": _ref("AlarmStatus")}}},
                        "503": alarm_unavailable,
                    },
                },
            },
            _P_ALARM_MODE: {
                "put": {
                    "operationId": "setAlarmMode",
                    "summary": "Set auto, armed, or disarmed",
                    "description": "Requires alarm.control, which includes alarm.view. A cookie session also needs "
                    "a same-origin Origin header. Available from 0.90.0.",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("AlarmModeRequest")}}},
                    "responses": {
                        "200": {"description": "mode saved",
                                "content": {_APP_JSON: {"schema": _ref("AlarmModeResult")}}},
                        "400": {"description": "invalid mode", **err},
                        "429": {"description": "rate limited", "headers": _LOGIN_RETRY_HEADERS, **err},
                        "503": alarm_unavailable,
                    },
                },
            },
            _P_ALARM_SETTINGS: {
                "get": {
                    "operationId": "getAlarmSettings",
                    "summary": "Entry delay, quiet hours, stale window, and watched sensors",
                    "description": "Requires alarm.view. Available from 0.90.0." + _ALARM_SILENT_NOTE,
                    "responses": {
                        "200": {"description": "alarm settings",
                                "content": {_APP_JSON: {"schema": _ref("AlarmSettings")}}},
                        "503": alarm_unavailable,
                    },
                },
                "put": {
                    "operationId": "setAlarmSettings",
                    "summary": "Update alarm settings (partial)",
                    "description": "Requires alarm.control and system.manage_users. A cookie session needs a "
                    "same-origin Origin header. Available from 0.90.0." + _ALARM_SILENT_NOTE,
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("AlarmSettingsRequest")}}},
                    "responses": {
                        "200": {"description": "saved",
                                "content": {_APP_JSON: {"schema": _ref("AlarmSettingsResult")}}},
                        "400": {"description": "invalid settings, or alarm_sensor_inactive: a sensor to add is marked "
                                               "as inactive", **err},
                        "503": alarm_unavailable,
                    },
                },
            },
            _P_ALARM_EVENTS: {
                "get": {
                    "operationId": "listAlarmEvents",
                    "summary": "Paged alarm events, newest first",
                    "description": "Requires alarm.view. History can omit acknowledgers whose names are outside the "
                    "caller's alarm status. Available from 0.90.0.",
                    "parameters": [
                        {"name": "limit", "in": "query", "required": False,
                         "schema": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}},
                        {"name": "cursor", "in": "query", "required": False,
                         "schema": {"type": "string"}},
                    ],
                    "responses": {
                        "200": {"description": "event page",
                                "content": {_APP_JSON: {"schema": _ref("AlarmEventsPage")}}},
                        "400": {"description": "invalid page", **err},
                        "503": alarm_unavailable,
                    },
                },
            },
            _P_ALARM_ACK: {
                "post": {
                    "operationId": "ackAlarmEvent",
                    "summary": "Acknowledge a fired alarm event",
                    "description": "Requires alarm.control, which includes alarm.view. A cookie session also needs "
                    "a same-origin Origin header. Available from 0.90.0.",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("AlarmAckRequest")}}},
                    "responses": {
                        "200": {"description": "acked",
                                "content": {_APP_JSON: {"schema": _ref("AlarmAckResult")}}},
                        "400": {"description": "invalid request", **err},
                        "404": {"description": "unknown event", **err},
                        "409": {"description": "event is not fired", **err},
                        "503": alarm_unavailable,
                    },
                },
            },
            _P_ALARM_ACK_ALL: {
                "post": {
                    "operationId": "ackAllAlarmEvents",
                    "summary": "Acknowledge fired alarm events through a seen fire",
                    "description": "Requires alarm.control. Before confirmation, capture the newest event shown as "
                    "fired. The request acknowledges retained, unacknowledged fired events up to and including "
                    "that boundary in occurred_at and id order. Other events qualify "
                    "only when their fire_at is known and no later than the boundary's fire_at. A boundary without "
                    "fire_at can acknowledge only itself. Only five requests "
                    f"per minute per person. Available from {ALARM_ACK_ALL_VERSION_LABEL}.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": True,
                        "schema": {"type": "string"}, "description": f"At least {ALARM_ACK_ALL_VERSION_LABEL}.",
                    }],
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("AlarmAckAllRequest")}}},
                    "responses": {
                        "200": {"description": "number of newly acknowledged events, possibly zero",
                                "content": {_APP_JSON: {"schema": _ref("AlarmAckAllResult")}}},
                        "400": {"description": "invalid request or contract version", **err},
                        "401": {"description": "authentication required", **err},
                        "403": {"description": "permission or origin denied", **err},
                        "404": {"description": "unknown or expired boundary event", **err},
                        "409": {"description": "alarm_event_not_fired: the boundary is pending or cancelled", **err},
                        "429": {"description": "rate limited", "headers": {"Retry-After": {
                            "description": "Seconds until another bulk acknowledgement is allowed.",
                            "schema": {"type": "integer", "minimum": 1}}}, **err},
                        "503": alarm_unavailable,
                    },
                },
            },
            ALARM_PUSH_PATH: {
                method: {
                    "operationId": operation,
                    "summary": summary,
                    "description": "Requires a session with alarm.view or a self-bound presence-scoped hdt1 token "
                    "whose binding ID matches device_install_id. A cookie session needs a same-origin Origin header. "
                    "Available from 0.91.0.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": True,
                        "schema": {"type": "string"}, "description": "At least 0.91.0.",
                    }],
                    "requestBody": {"required": True, "content": {_APP_JSON: {"schema": _ref(model)}}},
                    "responses": {
                        "200": {"description": "saved", "content": {_APP_JSON: {"schema": _ref("AlarmOk")}}},
                        "400": {"description": "invalid request or contract version", **err},
                        "401": {"description": "authentication required", **err},
                        "403": {"description": "permission, device binding, or origin denied", **err},
                        **({"409": {"description": "token bound to another installation", **err}} if method == "post" else {}),
                        "429": {"description": "rate limited", "headers": _LOGIN_RETRY_HEADERS, **err},
                        "503": {"description": "push registration or credential check unavailable", **err},
                    },
                }
                for method, operation, summary, model in (
                    ("post", "registerAlarmPushToken", "Register this installation for alarm push",
                     "AlarmPushRegisterRequest"),
                    ("delete", "unregisterAlarmPushToken", "Unregister this installation from alarm push",
                     "AlarmPushUnregisterRequest"),
                )
            },
            ALARM_DEVICES_PATH: {
                "get": {
                    "operationId": "listAlarmPresenceDevices",
                    "summary": "Enrolled presence devices with last report and silent flag",
                    "description": "Requires a session with alarm.control and system.manage_users. "
                    "Includes silent enrollments. "
                    f"Available from {ALARM_DEVICES_VERSION_LABEL}." + _ALARM_OWN_DEVICES_NOTE,
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": True,
                        "schema": {"type": "string"}, "description": f"At least {ALARM_DEVICES_VERSION_LABEL}.",
                    }],
                    "responses": {
                        "200": {"description": "enrolled devices",
                                "headers": {"Cache-Control": {"schema": {"type": "string", "const": "no-store"}}},
                                "content": {_APP_JSON: {"schema": {
                                    "anyOf": [_ref("AlarmDevicesPage"), _ref("AlarmOwnDevicesPage")],
                                }}}},
                        "400": {"description": "invalid contract version", **err},
                        "401": {"description": "authentication required", **err},
                        "403": {"description": "permission denied", **err},
                        "503": alarm_unavailable,
                    },
                },
            },
            ALARM_DEVICES_UNENROLL_PATH: {
                "post": {
                    "operationId": "unenrollAlarmPresenceDevice",
                    "summary": "Remove a device from the presence quorum",
                    "description": "Requires a session with alarm.control and system.manage_users. A cookie session also needs a "
                    "same-origin Origin header. Withdraws presence.report from the device credential (a "
                    "presence-only credential is revoked), so the device rejoins only through a fresh opt-in. "
                    "Audited as alarm_device_unenrolled. The household and effective arming are re-evaluated. "
                    f"Available from {ALARM_DEVICES_VERSION_LABEL}.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": True,
                        "schema": {"type": "string"}, "description": f"At least {ALARM_DEVICES_VERSION_LABEL}.",
                    }],
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("AlarmDeviceUnenrollRequest")}}},
                    "responses": {
                        "200": {"description": "unenrolled",
                                "content": {_APP_JSON: {"schema": _ref("AlarmDeviceUnenrollResult")}}},
                        "400": {"description": "invalid request or contract version", **err},
                        "401": {"description": "authentication required", **err},
                        "403": {"description": "permission or origin denied", **err},
                        "404": {"description": "device not enrolled", **err},
                        "429": {"description": "rate limited", "headers": _LOGIN_RETRY_HEADERS, **err},
                        "503": alarm_unavailable,
                    },
                },
            },
            ALARM_MEMBERS_LEAVE_OUT_PATH: {
                "post": {
                    "operationId": "leaveAlarmMemberOut",
                    "summary": "Let Auto mode arm without a member who is no longer counted, or take that back",
                    "description": "Requires a session with alarm.control and system.manage_users. A cookie session also needs a "
                    "same-origin Origin header. Being counted again clears the confirmation, so a later drop blocks "
                    "Auto again, and so does losing the right to report presence. Leaving a member out can arm the alarm at once. Taking it back restores held if the "
                    "member was held and that hold has not ended since, and missing otherwise, which can disarm the "
                    "alarm at once. Repeating a choice changes nothing. Audited as alarm_member_left_out "
                    f"or alarm_member_restored. Available from {ALARM_MEMBERS_VERSION_LABEL}.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": True,
                        "schema": {"type": "string"}, "description": f"At least {ALARM_MEMBERS_VERSION_LABEL}.",
                    }],
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("AlarmMemberLeaveOutRequest")}}},
                    "responses": {
                        "200": {"description": "saved",
                                "content": {_APP_JSON: {"schema": _ref("AlarmMemberLeaveOutResult")}}},
                        "400": {"description": "invalid request or contract version", **err},
                        "401": {"description": "authentication required", **err},
                        "403": {"description": "permission or origin denied", **err},
                        "404": {"description": "alarm_member_missing: no such household member", **err},
                        "409": {"description": "alarm_member_counted: the member is counted. "
                                "alarm_member_never_counted: the member never was, so there is nothing to confirm", **err},
                        "429": {"description": "rate limited", "headers": _LOGIN_RETRY_HEADERS, **err},
                        "503": alarm_unavailable,
                    },
                },
            },
            PRESENCE_HISTORY_PATH: {
                "get": {
                    "operationId": "getAlarmPresenceHistory",
                    "summary": "When each household member was home or away",
                    "description": "Requires a session with alarm.view, not a device token. Shows the others only to "
                    "somebody whose own history is kept; for anybody else people is empty. A person whose phone is "
                    "counted but who hasn't accepted has a row without spans. Times are when hestia heard of a "
                    f"change. Available from {PRESENCE_HISTORY_VERSION_LABEL}.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": True,
                        "schema": {"type": "string"}, "description": f"At least {PRESENCE_HISTORY_VERSION_LABEL}.",
                    }, {
                        "name": "days", "in": "query", "required": False,
                        "schema": {"type": "integer", "minimum": 1, "maximum": 90, "default": 7},
                        "description": "How many times 24 hours to go back from now.",
                    }],
                    "responses": {
                        "200": {"description": "the history, for at most the last 90 days",
                                "headers": {"Cache-Control": {"schema": {"type": "string", "const": "no-store"}}},
                                "content": {_APP_JSON: {"schema": _ref("AlarmPresenceHistory")}}},
                        "400": {"description": "alarm_history_invalid: days out of range, or an invalid contract version",
                                **err},
                        "401": {"description": "authentication required", **err},
                        "403": {"description": "permission denied", **err},
                        "503": alarm_unavailable,
                    },
                },
            },
            PRESENCE_HISTORY_CONSENT_PATH: {
                "put": {
                    "operationId": "acceptAlarmPresenceHistory",
                    "summary": "Accept that a history of one's own presence is kept",
                    "description": "Requires a session with alarm.view and acts on the signed-in person only: nobody "
                    "can accept for somebody else. A cookie session also needs a same-origin Origin header. "
                    "The history starts now, with what the person's phones say at this moment. Repeating it changes "
                    f"nothing. Available from {PRESENCE_HISTORY_VERSION_LABEL}.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": True,
                        "schema": {"type": "string"}, "description": f"At least {PRESENCE_HISTORY_VERSION_LABEL}.",
                    }],
                    "responses": {
                        "200": {"description": "the history is kept",
                                "content": {_APP_JSON: {"schema": _ref("AlarmPresenceHistoryConsent")}}},
                        "400": {"description": "invalid contract version", **err},
                        "401": {"description": "authentication required", **err},
                        "403": {"description": "permission or origin denied", **err},
                        "429": {"description": "rate limited", "headers": _LOGIN_RETRY_HEADERS, **err},
                        "503": alarm_unavailable,
                    },
                },
                "delete": {
                    "operationId": "withdrawAlarmPresenceHistory",
                    "summary": "Keep no history of one's own presence any more, and delete it",
                    "description": "Any signed-in person, for themselves only, also after losing alarm.view. A cookie "
                    "session also needs a same-origin Origin header. Deletes the whole history of that person at once. Their phones keep "
                    f"counting for the alarm. Available from {PRESENCE_HISTORY_VERSION_LABEL}.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": True,
                        "schema": {"type": "string"}, "description": f"At least {PRESENCE_HISTORY_VERSION_LABEL}.",
                    }],
                    "responses": {
                        "200": {"description": "no history is kept",
                                "content": {_APP_JSON: {"schema": _ref("AlarmPresenceHistoryConsent")}}},
                        "400": {"description": "invalid contract version", **err},
                        "401": {"description": "authentication required", **err},
                        "403": {"description": "permission or origin denied", **err},
                        "429": {"description": "rate limited", "headers": _LOGIN_RETRY_HEADERS, **err},
                        "503": alarm_unavailable,
                    },
                },
            },
            "/api/login": {
                "post": {
                    "operationId": "login",
                    "summary": "Exchange credentials for a session (cookie + optional bearer token)",
                    "description": "Public. Sets the httponly session cookie; with `bearer: true` the 200 "
                    "body also carries a `token` for `Authorization: Bearer` (native clients).",
                    "requestBody": {
                        "required": True,
                        "content": {_APP_JSON: {"schema": _ref("LoginRequest")}},
                    },
                    "responses": {
                        "200": {
                            "description": "authenticated",
                            "content": {_APP_JSON: {"schema": _ref("LoginSuccess")}},
                        },
                        "401": {"description": "invalid credentials", **err},
                        "429": {"description": "Too many attempts. Shares the device login quota by username and IP.",
                                "headers": _LOGIN_RETRY_HEADERS, **err},
                    },
                }
            },
            "/api/logout": {
                "post": {
                    "operationId": "logout",
                    "summary": "Clear the session cookie",
                    "description": "Public. Clears the cookie. From 0.84.0 the server also revokes every "
                    "presented session (the `Authorization: Bearer` token and the cookie) that carries a "
                    "per-session id, so a revoked token gets the usual 401 everywhere; a bearer client sends "
                    "its token here, then discards it. Sessions issued before 0.84.0 carry no id and stay "
                    "valid until they expire. An invalid, expired or already revoked session still gets "
                    "the 200.",
                    "responses": {
                        "200": {
                            "description": "logged out",
                            "content": {_APP_JSON: {"schema": _ref("OkResult")}},
                        },
                        "403": {"description": "From 0.84.0: `origin_required`. A revocable session cookie "
                                "arrived without the core `Origin`; nothing is revoked and the cookie is kept. "
                                "Bearer-only logout needs no `Origin`.",
                                **err},
                        "503": {"description": "From 0.84.0: `logout_unavailable` (the revocation could not be "
                                "recorded) or `auth_origin_unavailable` (the configured public origin is "
                                "invalid). The cookie is kept and the session stays valid; retry the logout.",
                                **err},
                    },
                }
            },
            "/api/whoami": {
                "get": {
                    "operationId": "whoami",
                    "summary": "The caller's identity + RBAC role",
                    "description": "Requires a session (cookie or bearer). user/role are null when auth is off.",
                    "responses": {
                        "200": {
                            "description": "the current session's identity",
                            "content": {_APP_JSON: {"schema": _ref("WhoAmI")}},
                        }
                    },
                }
            },
            "/api/me/capabilities": {
                "get": {
                    "operationId": "meCapabilities",
                    "summary": "Effective installation and own-Budget capabilities",
                    "description": "Authenticated. Cache-Control: no-store. Delegated responses never identify an owner.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
                        "description": "Request delegated_budget from 0.87.0. An omitted, invalid, or unsupported "
                                       "version omits the field." + _DELEGATED_EDIT_NOTES["capabilities"]
                                       + _ALARM_OWN_DEVICES_CAPABILITY_NOTE,
                        "schema": contract_version_schema,
                    }],
                    "responses": {
                        "200": {
                            "description": "the current actor's effective capabilities",
                            "headers": {"Cache-Control": {"schema": {"type": "string", "const": "no-store"}}},
                            "content": {_APP_JSON: {"schema": _ref("MeCapabilities")}},
                        }
                    },
                }
            },
            "/api/auth/features": {
                "get": {
                    "operationId": "authFeatures",
                    "summary": "Public authentication contract and available features",
                    "description": "Public and Cache-Control: no-store. Only actually registered features are listed.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
                        "description": "Request the receipt_device_transaction_search capability from 0.71.0. "
                                       "An omitted, invalid, or unsupported version omits the field. "
                                       "Request receipt_device_evidence from 0.74.0 with the same negotiation. "
                                       "Request receipt_device_group_detail from 0.81.0 with the same negotiation. "
                                       "Request budget_delegated_read from 0.87.0 with the same negotiation."
                                       + _DELEGATED_EDIT_NOTES["features"] + _PHONE_RENEWAL_FEATURE_NOTE
                                       + _PHONE_RENEWAL_RETRY_FEATURE_NOTE + _CREDENTIAL_RENEW_LIMIT_FEATURE_NOTE
                                       + _PRESENCE_ONLY_EXCHANGE_FEATURE_NOTE,
                        "schema": contract_version_schema,
                    }],
                    "responses": {
                        "200": {
                            "description": "the authentication contract and feature strings",
                            "headers": {"Cache-Control": {"schema": {"type": "string", "const": "no-store"}}},
                            "content": {_APP_JSON: {"schema": _ref("AuthFeatures")}},
                        }
                    },
                }
            },
            "/api/auth/qr-code": {
                "post": {
                    "operationId": "issueQrLoginCode",
                    "summary": "Issue an origin-bound, single-use native login QR payload",
                    "description": "Requires a v2 browser cookie, the configured HTTPS public origin, and a matching Origin header.",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("QrCodeRequest")}}},
                    "responses": {
                        **auth_body_errors,
                        "200": {"description": "the QR payload",
                                "content": {_APP_JSON: {"schema": _ref("QrCodeResult")}}},
                        "400": {"description": "invalid JSON (qr_invalid_request), origin mismatch, or an origin "
                                               "over 45 bytes", **auth_err},
                        "401": {"description": "browser session missing or requiring upgrade", **auth_err},
                        "403": {"description": "native bearer is not a browser session", **auth_err},
                        "409": {"description": "browser session differs from the expected actor (budget_actor_changed)",
                                **auth_err},
                        "503": {"description": "HTTPS public origin unavailable or incompatible authorization bridge",
                                **auth_err},
                    },
                },
            },
            "/api/auth/qr-redeem": {
                "post": {
                    "operationId": "redeemQrLoginCode",
                    "summary": "Redeem a single-use QR code for a native session",
                    "description": "Public but HTTPS-origin-bound. Cookie and Authorization credentials are forbidden; no cookie is set.",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("QrRedeemRequest")}}},
                    "responses": {
                        **auth_body_errors,
                        "200": {"description": "native session issued",
                                "content": {_APP_JSON: {"schema": _ref("QrRedeemSuccess")}}},
                        "400": {"description": "invalid JSON (qr_invalid_request), ambiguous credentials, or "
                                               "origin mismatch", **auth_err},
                        "401": {"description": "invalid, expired, consumed, or stale code", **auth_err},
                        "429": {"description": "redemption throttled", **auth_err,
                                "headers": {"Retry-After": {"schema": {"type": "string"}}}},
                        "503": {"description": "HTTPS public origin unavailable or incompatible authorization bridge",
                                **auth_err},
                    },
                },
            },
            "/api/auth/device-token": {
                "post": {
                    "operationId": "exchangeNativeSession",
                    "summary": "Exchange a v2 native session for a narrowed receipt/device token",
                    "description": "Allowed on HTTP LAN. prior_token rotates or migrates a credential without widening its permission ceiling.",
                    "parameters": [{
                        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
                        "description": "From 0.87.0, a delegate's token may also carry the delegated budget.view and "
                                       "budget.receipts.match. An omitted, invalid, or older version issues the "
                                       "pre-0.87.0 permissions, and rotation never widens."
                                       + _DELEGATED_EDIT_NOTES["exchange"] + _PHONE_RENEWAL_NOTE
                                       + _PHONE_RENEWAL_RETRY_NOTE + _CREDENTIAL_RENEW_LIMIT_NOTE
                                       + _PRESENCE_ONLY_EXCHANGE_NOTE,
                        "schema": contract_version_schema,
                    }],
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("AuthDeviceTokenRequest")}}},
                    "responses": {
                        **auth_body_errors,
                        "200": {"description": "device credential issued",
                                "content": {_APP_JSON: {"schema": _ref("AuthDeviceTokenResult")}}},
                        "400": {"description": "invalid device name or request", **auth_err},
                        "401": {"description": "missing, stale, or non-native session (native_session_required)",
                                **auth_err},
                        "403": {"description": "no eligible live receipt/device target", **auth_err},
                        "404": {"description": "Budget or receipt support is disabled", **auth_err},
                        "409": {"description": "active slot limit or rejected prior_token proof", **auth_err},
                        "503": {"description": "incompatible authorization bridge or unavailable device service",
                                **auth_err},
                    },
                },
            },
            "/api/discovery": {
                "get": {
                    "operationId": "discovery",
                    "summary": "The full dashboard snapshot (devices + globals + klima + rule grammar)",
                    "description": "Requires the viewer role. The primary read a client polls/refetches.",
                    "parameters": [discovery_contract_header],
                    "responses": {
                        "200": {
                            "description": "the current snapshot",
                            "content": {_APP_JSON: {"schema": _ref("Discovery")}},
                        },
                        "400": invalid_contract_err,
                    },
                }
            },
            _P_AUTOMATIONS: {
                "get": {
                    "operationId": "listAutomations",
                    "summary": "List every saved automation rule",
                    "description": "Requires the admin role (rules can carry presence-trigger MACs)."
                    + _HOUSEHOLD_RULES_NOTE,
                    "parameters": [automation_contract_header],
                    "responses": {
                        "200": {"description": "the rules",
                                "content": {_APP_JSON: {"schema": _ref("AutomationsList")}}},
                        "400": invalid_contract_err,
                    },
                },
                "post": {
                    "operationId": "saveAutomation",
                    "summary": "Create or replace a rule (the body IS the rule; id is client-supplied)",
                    "description": "Requires the admin role. Authoritative validation is Rule.from_dict."
                    + _HOUSEHOLD_RULES_NOTE,
                    "parameters": [automation_contract_header],
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("RuleInput")}}},
                    "responses": {
                        "200": {"description": "saved",
                                "content": {_APP_JSON: {"schema": _ref("AutomationSaved")}}},
                        "400": {"description": "invalid rule or contract version", **err},
                        "403": {"description": f"auth_forbidden: household rule requires alarm.view (from {HOUSEHOLD_RULES_VERSION_LABEL})",
                                **err},
                        "409": automation_conflict_err,
                        "500": {"description": "save failed", **err},
                    },
                },
            },
            "/api/automations/delete": {
                "post": {
                    "operationId": "deleteAutomation",
                    "summary": "Delete a rule by id (deleted=false, still 200, for an absent id)",
                    "description": _ADMIN_ROLE_DESC + _HOUSEHOLD_RULES_NOTE,
                    "requestBody": {
                        "required": True,
                        "content": {_APP_JSON: {"schema": {
                            "type": "object", "required": ["id"], "additionalProperties": False,
                            "properties": {
                                "id": {"type": "string"},
                                "expected_version": {"type": "string", "description": _EXPECTED_VERSION_DESC},
                            }}}},
                    },
                    "responses": {
                        "200": {"description": "deleted (or no-op)",
                                "content": {_APP_JSON: {"schema": _ref("AutomationDeleted")}}},
                        "400": {"description": "invalid id", **err},
                        "403": {"description": f"auth_forbidden: household rule requires alarm.view (from {HOUSEHOLD_RULES_VERSION_LABEL})",
                                **err},
                        "409": automation_conflict_err,
                        "500": {"description": "save failed", **err},
                    },
                },
            },
            _P_USERS: {
                "get": {
                    "operationId": "listUsers",
                    "summary": "List every account (username / role / disabled — never the password hash)",
                    "description": "Requires the admin role. 409 when the SQLite users backend isn't active.",
                    "responses": {
                        "200": {"description": "the accounts",
                                "content": {_APP_JSON: {"schema": _ref("UsersList")}}},
                        "409": {"description": "user management requires the SQLite backend", **err},
                    },
                },
                "post": {
                    "operationId": "addUser",
                    "summary": "Create a new account",
                    "description": "Requires the admin role. 409 on a duplicate username (never an overwrite).",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("AddUserRequest")}}},
                    "responses": {
                        "200": {"description": "account created",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "invalid username / password / role", **err},
                        "409": {"description": "duplicate username (or SQLite backend inactive)", **err},
                    },
                },
            },
            "/api/users/grants": {
                "get": {
                    "operationId": "getUserGrants",
                    "summary": "Read the permission catalog and one account's direct/effective grants",
                    "description": "Requires account management. Delegated target rules and implication closures are resolved server-side.",
                    "parameters": [{"name": "username", "in": "query", "required": True,
                                    "schema": {"type": "string", "minLength": 1}}],
                    "responses": {
                        "200": {"description": "catalog and grants",
                                "content": {_APP_JSON: {"schema": _ref("UserGrantsResult")}}},
                        "400": {"description": "missing username", **err},
                        "404": {"description": _NO_SUCH_USER, **err},
                        "409": {"description": "user management requires the SQLite backend", **err},
                    },
                },
                "post": {
                    "operationId": "updateUserGrants",
                    "summary": "Replace direct grants and activate the custom catalog on the first edit",
                    "description": "Requires a v2 browser session and Origin. The server preserves unchanged grant IDs and protects administration.",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("UpdateUserGrantsRequest")}}},
                    "responses": {
                        "200": {"description": "grants saved",
                                "content": {_APP_JSON: {"schema": _ref("UpdateUserGrantsResult")}}},
                        "400": {"description": "invalid, duplicate, or out-of-scope grants", **err},
                        "403": {"description": "cannot remove your own administration grant", **err},
                        "404": {"description": _NO_SUCH_USER, **err},
                        "409": {"description": "last administrator, target conflict, or SQLite backend inactive", **err},
                    },
                },
            },
            "/api/users/role": {
                "post": {
                    "operationId": "setUserRole",
                    "summary": "Change another user's role",
                    "description": "Requires the admin role. Refuses self (403) and the last enabled admin (409).",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("SetRoleRequest")}}},
                    "responses": {
                        "200": {"description": "role changed",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "invalid username / role", **err},
                        "403": {"description": "cannot change your own role", **err},
                        "404": {"description": _NO_SUCH_USER, **err},
                        "409": {"description": "would leave no enabled admin (or SQLite backend inactive)", **err},
                    },
                },
            },
            "/api/users/disabled": {
                "post": {
                    "operationId": "setUserDisabled",
                    "summary": "Enable or disable another account",
                    "description": "Requires the admin role. Refuses self (403) and the last enabled admin (409).",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("SetDisabledRequest")}}},
                    "responses": {
                        "200": {"description": "updated",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "invalid username / disabled flag", **err},
                        "403": {"description": "cannot disable your own account", **err},
                        "404": {"description": _NO_SUCH_USER, **err},
                        "409": {"description": "would leave no enabled admin (or SQLite backend inactive)", **err},
                    },
                },
            },
            "/api/users/reset-password": {
                "post": {
                    "operationId": "resetUserPassword",
                    "summary": "Reset another user's password (admin reset — no current-password check)",
                    "description": "Requires the admin role. Refuses self (403); rotate your own via "
                    "/api/me/password.",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("ResetPasswordRequest")}}},
                    "responses": {
                        "200": {"description": "password reset",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "invalid username / password", **err},
                        "403": {"description": "use change-password for your own account", **err},
                        "404": {"description": _NO_SUCH_USER, **err},
                        "409": {"description": "SQLite backend inactive", **err},
                    },
                },
            },
            "/api/me/password": {
                "post": {
                    "operationId": "changeOwnPassword",
                    "summary": "Change your own password (verifies the current one)",
                    "description": "Requires a session (viewer+). 401 when not signed in; 403 when the "
                    "current password is wrong.",
                    "requestBody": {"required": True,
                                    "content": {_APP_JSON: {"schema": _ref("ChangePasswordRequest")}}},
                    "responses": {
                        "200": {"description": "password changed",
                                "content": {_APP_JSON: {"schema": _ref("OkResult")}}},
                        "400": {"description": "invalid / missing fields", **err},
                        "401": {"description": "not signed in", **err},
                        "403": {"description": "current password is incorrect", **err},
                        "409": {"description": "account no longer exists (or SQLite backend inactive)", **err},
                    },
                },
            },
            "/api/rf433": {
                "get": {
                    "operationId": "rf433",
                    "summary": "Discovered 433 MHz devices (newest-seen first)",
                    "description": "Requires the admin role. Engineering observability; empty until the "
                    "local-433 feeder runs.",
                    "responses": {
                        "200": {"description": "the 433 device feed",
                                "content": {_APP_JSON: {"schema": _ref("Rf433Feed")}}},
                    },
                }
            },
            "/api/db/stats": {
                "get": {
                    "operationId": "dbStats",
                    "summary": "SQLite file size + per-table row counts",
                    "description": _ADMIN_ROLE_DESC,
                    "responses": {
                        "200": {"description": "the database stats",
                                "content": {_APP_JSON: {"schema": _ref("DbStats")}}},
                    },
                }
            },
            _P_CALENDARS: {
                "get": {
                    "operationId": "getCalendars",
                    "summary": "Selected local calendar events and synchronization health",
                    "description": "Requires viewer. Account credentials and remote calendar URLs are never returned.",
                    "parameters": [{"name": "group", "in": "query", "schema": {"type": "string"},
                                    "description": "Selected configured group; defaults to the first group."}],
                    "responses": {
                        "200": {"description": "calendar state", "content": {_APP_JSON: {"schema": _ref("Calendars")}}},
                        "400": {"description": "unknown group", "content": {_APP_JSON: {"schema": _ref("CalendarError")}}},
                        "503": {"description": "invalid configuration", "content": {_APP_JSON: {"schema": _ref("CalendarError")}}},
                    },
                },
            },
            _P_CALENDAR_INSTANCES: {
                "get": {
                    "operationId": "getCalendarInstances",
                    "summary": "Concrete calendar occurrences in a half-open date window",
                    "description": (
                        "Requires viewer. Expands S1-S7 allowlisted RRULE shapes and RDATEs, applies moved or "
                        "modified exceptions, and omits EXDATE and every cancelled occurrence. Events outside "
                        "the S1-S7 allowlist (including SECONDLY/MINUTELY/HOURLY rules, multiple RRULEs, >500 "
                        "RDATE/EXDATEs, or >31-day recurring durations) or exceeding 5000 occurrences in the "
                        "padded window return only DTSTART with truncated=true when within budget. Requests "
                        "also enforce shared SQL and expansion budgets (5000 events, 16 MiB stored JSON, "
                        "600000 replay day-check units, and 50000 candidates): events over the SQL or "
                        "pre-parse explicit-date/override budget are omitted without parsing and set "
                        "truncated=true, and exhausting the candidate budget stops expansion with "
                        "truncated=true. The window is [from, to) at local midnights in tz (default UTC), "
                        "from is inclusive, to is exclusive, and its duration cannot exceed 92 days. Instances "
                        "are sorted by start and capped at 2000. Disabled synchronization returns 200 with "
                        "enabled=false and empty groups and instances."
                    ),
                    "parameters": [
                        {"name": "from", "in": "query", "required": True, "schema": {"type": "string", "format": "date"},
                         "description": "Inclusive window start date (YYYY-MM-DD)."},
                        {"name": "to", "in": "query", "required": True, "schema": {"type": "string", "format": "date"},
                         "description": "Exclusive window end date (YYYY-MM-DD), matching exclusive CalendarDate end semantics."},
                        {"name": "tz", "in": "query", "schema": {"type": "string", "default": "UTC"},
                         "description": "IANA time zone used to interpret from/to as local midnights. Defaults to UTC; aliases resolve through the server's canonical timezone helpers. Host keys such as localtime, posixrules, posix/* and right/* are rejected."},
                        {"name": "group", "in": "query", "schema": {"type": "string"},
                         "description": "Selected configured group; defaults to the first group."},
                    ],
                    "responses": {
                        "200": {"description": "expanded calendar instances", "content": {_APP_JSON: {"schema": _ref("CalendarInstances")}}},
                        "400": {"description": "invalid window (invalid_calendar_event) or unknown group (unknown_calendar_group)", "content": {_APP_JSON: {"schema": _ref("CalendarError")}}},
                        "503": {"description": "invalid configuration", "content": {_APP_JSON: {"schema": _ref("CalendarError")}}},
                    },
                },
            },
            _P_CALENDAR_EVENTS: {
                "post": {
                    "operationId": "saveCalendarEvent",
                    "summary": "Create or edit a local calendar event and enqueue synchronization",
                    "description": "Requires operator. Creates require a stable per-draft idempotency_key; retries return the same event's current state, including deletion. Reusing a key with different content returns 409. Existing events require id and current revision, and cannot supply a create key; stale edits return 409.",
                    "requestBody": {"required": True, "content": {_APP_JSON: {"schema": {
                        "oneOf": [_ref("CalendarCreateRequest"), _ref("CalendarUpdateRequest")]}}}},
                    "responses": {
                        "200": {"description": "saved", "content": {_APP_JSON: {"schema": _ref("CalendarSaved")}}},
                        "400": {"description": "invalid event", "content": {_APP_JSON: {"schema": _ref("CalendarError")}}},
                        "409": {"description": "revision or create-key content conflict", "content": {_APP_JSON: {"schema": _ref("CalendarError")}}},
                        "503": {"description": "disabled or invalid configuration", "content": {_APP_JSON: {"schema": _ref("CalendarError")}}},
                    },
                },
            },
            _P_CALENDAR_DELETE: {
                "post": {
                    "operationId": "deleteCalendarEvent",
                    "summary": "Permanently tombstone an event and enqueue deletion of remote copies",
                    "description": "Requires operator. The current revision is mandatory; stale deletes return 409.",
                    "requestBody": {"required": True, "content": {_APP_JSON: {"schema": _ref("CalendarDeleteRequest")}}},
                    "responses": {
                        "200": {"description": "tombstoned", "content": {_APP_JSON: {"schema": _ref("CalendarSaved")}}},
                        "400": {"description": "invalid request", "content": {_APP_JSON: {"schema": _ref("CalendarError")}}},
                        "409": {"description": "revision conflict", "content": {_APP_JSON: {"schema": _ref("CalendarError")}}},
                        "503": {"description": "disabled or invalid configuration", "content": {_APP_JSON: {"schema": _ref("CalendarError")}}},
                    },
                },
            },
        },
        "components": {"schemas": _component_schemas()},
    }
    doc["paths"].update(_budget_paths())
    doc["paths"].update(_mcp_paths(err))
    # Keep the old role extension as a compatibility projection; catalog requirements are authoritative.
    from . import web
    for path, ops in doc["paths"].items():
        for method, op in ops.items():
            upper = method.upper()
            op["x-required-role"] = _PATH_ROLES[(upper, path)]
            op["x-required-permission"] = (
                "public" if web._is_public_route(upper, path) else web._required_permission(upper, path)
            )
    _make_responses_tolerant(doc)
    return doc


MCP_REQUEST_HEADER = "X-Hestia-MCP-Request"
_MCP_DISABLED_404 = (
    "Connector disabled (HESTIA_MCP_ENABLED off): an empty body, like any unknown route. Otherwise the "
    "request, grant or client was not found and the body is the usual {ok: false, error} object; no "
    "body is declared, so read it tolerantly.")


def _mcp_operation(operation_id, summary, description, model, err, *, request=None, extra=None, parameters=None):
    op = {
        "operationId": operation_id, "summary": summary,
        "description": description + " Browser cookie session only; 404 while HESTIA_MCP_ENABLED is off. "
        f"Available from {MCP_CONNECTOR_VERSION_LABEL}.",
        "responses": {
            "200": {"description": "ok", "content": {_APP_JSON: {"schema": _ref(model)}}},
            "400": {"description": "invalid request", **err},
            "401": {"description": "not signed in", **err},
            "403": {"description": "not a browser session, or forbidden; consent also answers "
                                   "mcp_sign_in_again to a legacy-phase session", **err},
            # Two bodies share this status (empty when disabled, JSON when not found): declare none.
            "404": {"description": _MCP_DISABLED_404},
            **(extra or {}),
        },
    }
    if parameters is not None:
        op["parameters"] = parameters
    if request is not None:
        op["requestBody"] = {"required": True, "content": {_APP_JSON: {"schema": _ref(request)}}}
    return op


def _mcp_version_header(description):
    return [{"name": "X-Hestia-Contract-Version", "in": "header", "required": False, "description": description,
             "schema": {"type": "string"}}]


def _mcp_paths(err):
    """Consent and administration endpoints of the remote MCP connector (contract 0.93.0).

    The MCP endpoint itself (``/api/mcp``) and its OAuth 2.1 endpoints follow the MCP and OAuth
    specifications and are not part of this document."""
    decision = ("Decide the pending connector authorization request named by the page fragment."
                + _MCP_OWNER_ONLY_NOTE)
    clients = "Requires system.manage_users." + _MCP_MEMBERS_NOTE
    return {
        _P_MCP_CONSENT: {"get": _mcp_operation(
            "mcpConsentRequest", "Show a pending connector authorization request",
            f"The opaque request id is sent in the {MCP_REQUEST_HEADER} header (exactly once)." + _MCP_OWNER_ONLY_NOTE,
            "McpConsentRequestView", err, parameters=[{
                "name": MCP_REQUEST_HEADER, "in": "header", "required": True,
                "description": "The opaque pending request id from the consent page fragment.",
                "schema": {"type": "string", "minLength": 1},
            }])},
        _P_MCP_CONSENT + "/approve": {"post": _mcp_operation(
            "mcpConsentApprove", "Approve a connector authorization request", decision, "McpConsentDecision", err,
            request="McpConsentDecisionRequest")},
        _P_MCP_CONSENT + "/deny": {"post": _mcp_operation(
            "mcpConsentDeny", "Deny a connector authorization request", decision, "McpConsentDecision", err,
            request="McpConsentDecisionRequest")},
        _P_MCP_GRANTS: {"get": _mcp_operation(
            "mcpGrants", "List active connector grants", "Your own grants; a user administrator sees all.",
            "McpGrants", err)},
        _P_MCP_GRANTS + "/revoke": {"post": _mcp_operation(
            "mcpGrantRevoke", "Revoke a connector grant", "Your own grant; a user administrator any grant.",
            "OkResult", err, request="McpGrantRevokeRequest")},
        _P_MCP_CLIENTS: {
            "get": _mcp_operation("mcpClients", "List connector clients", clients, "McpClients", err,
                                  parameters=_mcp_version_header(_MCP_OWNER_NOTE.strip())),
            "post": _mcp_operation(
                "mcpClientCreate", "Register a connector client",
                clients + _MCP_MEMBER_CHOICE_NOTE + " The secret is returned once.",
                "McpClientCreated", err, request="McpClientCreateRequest", parameters=_mcp_version_header(
                    f"Required for allow_receipts: {MCP_RECEIPTS_VERSION_LABEL} or later. Otherwise that field is "
                    "refused with 400." + _MCP_AUTOMATIONS_NOTE + _MCP_DEVICES_NOTE + _MCP_COMBINED_NOTE
                    + _MCP_OWNER_NOTE),
                extra={"409": {"description": "mcp_client_limit: the member has too many active clients", **err},
                       "429": {"description": "mcp_client_rate: the member registered too many clients in 24 hours",
                               **err}}),
        },
        _P_MCP_CLIENTS + "/revoke": {"post": _mcp_operation(
            "mcpClientRevoke", "Revoke a connector client and its grants", clients,
            "OkResult", err, request="McpClientRevokeRequest")},
    }


def _budget_responses(model):
    response = {"200": {"description": "owner-scoped stored state; no bank request",
                        "content": {_APP_JSON: {"schema": _ref(model)}}}}
    failures = {"400": "invalid request", "401": "session required; middleware may return an empty body",
                "403": "admin owner or browser-origin requirement failed; middleware may return an empty body",
                "404": "unknown, disabled or foreign resource", "409": "SQLite session users required",
                "500": "internal error", "503": "budget configuration unavailable"}
    for code, description in failures.items():
        response[code] = {"description": description, "content": {_APP_JSON: {"schema": _ref("BudgetError")}}}
    return response


def _budget_query(name, *, required=False, schema=None, description=""):
    return {"name": name, "in": "query", "required": required,
            "schema": schema or {"type": "string", "minLength": 1, "maxLength": 128},
            "description": description}


def _budget_paths():
    """Phase 2B.1 is a private stored-data surface, with no consent or refresh routes."""
    account = _budget_query("account_id", required=True, description="Owned opaque local account ID.")
    dates = [_budget_query(name, schema={"type": "string", "format": "date", "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"},
                           description="Inclusive stored booking date, falling back to value date.")
             for name in ("date_from", "date_to")]
    transactions = [account, *dates,
                    _budget_query("limit", schema={"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                                  description="Maximum page size; totals cover the whole account."),
                    _budget_query("cursor", schema={"type": "string", "minLength": 1, "maxLength": 8192},
                                  description="Opaque encrypted keyset cursor bound to owner, account and filters.")]
    reads = (
        (_P_BUDGET_CONNECTIONS, "getBudgetConnections", "Stored connections and implemented capabilities", "BudgetConnections", []),
        (_P_BUDGET_ACCOUNTS, "getBudgetAccounts", "Stored accounts and versioned owner controls", "BudgetAccounts",
         [_budget_query("connection_id", description="Optional owned connection filter.")]),
        (_P_BUDGET_STATUS, "getBudgetStatus", "Stored component freshness and acquisition health", "BudgetStatus", []),
        (_P_BUDGET_TRANSACTIONS, "getBudgetTransactions", "Stored canonical booked transactions", "BudgetTransactions", transactions),
        (_P_BUDGET_BALANCES, "getBudgetBalances", "Live stored balances and separate archived import metadata", "BudgetBalances", [account]),
        (_P_BUDGET_LIMITS, "getBudgetLimits", "Sanitized stored limits without provider or application keys", "BudgetLimits", []),
        (_P_BUDGET_JOBS, "getBudgetJobs", "Recent owner refresh jobs, newest first, at most 20", "BudgetJobs",
         [_budget_query("connection_id", description="Optional owned connection filter.")]),
    )
    paths = {path: {"get": {"operationId": operation, "summary": summary,
                            "description": "Requires an authenticated SQLite admin owner. Reads never contact a bank.",
                            "parameters": parameters, "responses": _budget_responses(model)}}
             for path, operation, summary, model, parameters in reads}
    writes = (
        (_P_BUDGET_SELECTION, "setBudgetAccountSelection", "Select or deselect one owned account", "BudgetSelectionRequest", "BudgetAccountSaved"),
        (_P_BUDGET_KIND, "setBudgetAccountKind", "Explicitly confirm one owned account's kind", "BudgetKindRequest", "BudgetAccountSaved"),
        (_P_BUDGET_CREDIT_LIMIT, "setBudgetAccountCreditLimit", "Set or clear one owned card account's credit limit", "BudgetCreditLimitRequest", "BudgetAccountSaved"),
        (_P_BUDGET_HOLDER, "setBudgetAccountHolder", "Set or clear whose account it is", "BudgetAccountHolderRequest", "BudgetAccountSaved"),
        (_P_BUDGET_CONNECTION_STATE, "setBudgetConnectionState", "Pause or resume one owned connection locally", "BudgetConnectionStateRequest", "BudgetConnectionSaved"),
        (_P_BUDGET_BACKGROUND, "setBudgetBackgroundSelection", "Opt one owned connection in or out of unattended acquisition", "BudgetBackgroundSelectionRequest", "BudgetConnectionSaved"),
    )
    for path, operation, summary, request, model in writes:
        responses = _budget_responses(model)
        responses["200"]["description"] = "local control saved; changed=false is a no-op"
        responses["409"] = {"description": "missing version, stale conflicting change or SQLite session users required",
                            "content": {_APP_JSON: {"schema": {"anyOf": [_ref("BudgetError"), _ref("BudgetConflict")]}}}}
        paths[path] = {"post": {"operationId": operation, "summary": summary,
                                "description": "Requires the exact admin owner and a same-origin browser session; bearer-only mutations are rejected. expected_version is required. Missing versions or stale conflicting changes return 409 with current safe state after owner validation; an already-applied desired state returns 200 with changed=false even after a stale retry. No bank request is made.",
                                "requestBody": {"required": True, "content": {_APP_JSON: {"schema": _ref(request)}}},
                                "responses": responses}}
    paths[_P_BUDGET_REFRESH] = {"post": _refresh_operation()}
    paths.update(_consent_paths())
    paths.update(_analytics_paths())
    paths.update(_receipt_paths())
    paths.update(_gmail_receipt_paths())
    paths.update(_payslip_paths())
    paths.update(_household_paths())
    return paths


def _receipt_error(description):
    return {"description": description, "content": {_APP_JSON: {"schema": _ref("BudgetError")}}}


_RECEIPT_AMBIGUITY = "Cookie plus Authorization returns 400 budget_auth_ambiguous."
_DEVICE_UNAUTHENTICATED = "A missing or invalid credential, device_token_expired, or device_token_revoked."
_BUDGET_BROWSER_AUTH = (
    "Browser budget routes require the hestia_session cookie and configured same-origin Origin. "
    "A login/session Authorization: Bearer from /api/login returns 403 budget_browser_session_required on every "
    "browser budget route, including GETs. Device login rejects any Cookie or Authorization header. A receipts-scoped "
    "device token obtained through browser pairing or password login is accepted on receipts parse-text, confirm, "
    "list, search, delete, detail, image, group/candidates and device-token/transaction-search, plus "
    "device-token/revoke for itself. A modern device token with the budget.view grant can also use GET on "
    "/api/budget/status and on monthly-budget, monthly-budget/charts, transactions, overview and categories "
    "under /api/budget/analytics/. Household access is browser-only."
    " From 0.74.0, attach-evidence also accepts device tokens with the owner's receipt match and edit grants."
    + _DELEGATED_EDIT_NOTES["devices"]
)


def _receipt_paths():
    prefix = "/api/budget/receipts/"
    contract_version = {
        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
        "description": "Request native Gmail receipt values starting at 0.40.0. Earlier versions or an omitted header "
                       "receive legacy receipt statuses and source kinds.",
        "schema": {"type": "string", "pattern": r"^0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$"},
    }
    device_read_limited = {
        **_receipt_error("Device limit of 30 requests per minute shared by receipt detail and transaction search "
                         "from 0.71.0 (device_token_rate_limited). Evidence attachment shares this limit from 0.74.0."),
        "headers": {"Retry-After": {"schema": {"type": "integer", "minimum": 1}}},
    }
    # 409 is per route. 411 and 415 are the shared JSON framing checks. 413 is the body cap,
    # and parse-text also uses 413 when a draft limit is reached.
    writes = (
        ("parse-text", "parseBudgetReceiptText", "BudgetReceiptParseTextRequest", "BudgetReceiptParseResult",
         "Paste Live Text, redact PAN data and create a 48-hour draft; JSON body cap 48 KiB.",
         "Requires budget.receipts.add. Bank candidates are available with budget.receipts.match.",
         "SQLite users backend is required (budget_requires_sqlite_users).",
         "JSON body exceeds 49152 bytes, or a limit of active drafts is reached (budget_receipt_quota_exceeded)."),
        ("confirm", "confirmBudgetReceipt", "BudgetReceiptConfirmRequest", "BudgetReceiptConfirmResult",
         "Validate exact line and total identities, review an optional bank link; JSON body cap 128 KiB.",
         "With budget.receipts.add, a caller can finalize their own draft. Other drafts and saved receipts "
         "require budget.receipts.edit. Changing a bank link requires budget.receipts.match.",
         "Stale expected_version (budget_receipt_conflict), the bank transaction is already linked "
         "(budget_receipt_tx_already_linked), or the candidate token no longer matches the owner, transaction, "
         "dates and merchant evidence shown at preview (budget_receipt_stale_source). Repeating confirmation of "
         "one's own draft without budget.receipts.edit returns already_submitted. A missing SQLite users backend "
         "also returns 409 (budget_requires_sqlite_users).",
         "JSON body exceeds 131072 bytes."),
        ("list", "listBudgetReceipts", "BudgetReceiptListRequest", "BudgetReceiptListResult",
         "Keyset-page receipts on the target ledger using filters in the JSON body.",
         "Requires budget.receipts.view.",
         "SQLite users backend is required (budget_requires_sqlite_users).",
         "JSON body exceeds 16384 bytes."),
        ("search", "searchBudgetReceipts", "BudgetReceiptSearchRequest", "BudgetReceiptListResult",
         "Search receipts on the target ledger with the query in the JSON body.",
         "Requires budget.receipts.view.",
         "SQLite users backend is required (budget_requires_sqlite_users).",
         "JSON body exceeds 16384 bytes."),
        ("delete", "deleteBudgetReceipt", "BudgetReceiptDeleteRequest", "BudgetReceiptDeleteResult",
         "Delete receipt lines before their owned receipt using expected_version CAS.",
         "With budget.receipts.add, a caller can discard their own draft. Other drafts and saved receipts "
         "require budget.receipts.edit. Deleting a linked receipt also requires budget.receipts.match.",
         "Stale expected_version (budget_receipt_conflict). A missing SQLite users backend also returns 409 "
         "(budget_requires_sqlite_users).",
         "JSON body exceeds 16384 bytes."),
        ("group/candidates", "listBudgetReceiptGroupCandidates", "BudgetReceiptGroupCandidatesRequest",
         "BudgetReceiptGroupCandidatesResult",
         "Compute bounded many-to-one bank transaction and peer receipt group candidates for an owned receipt.",
         "Requires budget.receipts.match. Accepts browser sessions or receipts device tokens. Requires contract "
         "version 0.59.0 or later.",
         "SQLite users backend is required (budget_requires_sqlite_users).",
         "JSON body exceeds 16384 bytes."),
        ("group/link", "linkBudgetReceiptGroup", "BudgetReceiptGroupLinkRequest", "BudgetReceiptGroupLinkResult",
         "Atomically link 2 to 8 confirmed same-currency receipts (plus optional standalone gateway evidence) to one bank transaction.",
         "Browser session, budget.receipts.edit and budget.receipts.match required. Requires contract version 0.59.0 or later.",
         "Stale expected_version or evidence_expected_version (budget_receipt_conflict), receipt or transaction "
         "already linked or reserved in a transfer leg (budget_receipt_tx_already_linked), or stale candidate "
         "token / source mismatch (budget_receipt_stale_source). A missing SQLite users backend also returns 409 "
         "(budget_requires_sqlite_users).",
         "JSON body exceeds 16384 bytes."),
        ("group/unlink", "unlinkBudgetReceiptGroup", "BudgetReceiptGroupUnlinkRequest", "BudgetReceiptGroupUnlinkResult",
         "Atomically unlink a receipt group and restore all members and optional gateway evidence to confirmed unlinked status.",
         "Browser session, budget.receipts.edit and budget.receipts.match required. Requires contract version 0.59.0 or later.",
         "Stale expected_version (budget_receipt_conflict). A missing SQLite users backend also returns 409 "
         "(budget_requires_sqlite_users).",
         "JSON body exceeds 16384 bytes."),
        ("attach-evidence", "attachBudgetReceiptEvidence", "BudgetReceiptAttachEvidenceRequest",
         "BudgetReceiptConfirmResult", "Attach an imported receipt as evidence for a confirmed bank-linked receipt.",
         "Ledger owner in a browser session with budget.receipts.edit and budget.receipts.match. "
         "Requires contract version 0.69.0 or later. From 0.74.0, a receipt-review device bearer can attach "
         "evidence on its own ledger with the same owner-scoped grants.",
         "Stale receipt version (budget_receipt_conflict), changed or ambiguous target (budget_receipt_stale_source), "
         "or missing SQLite users backend (budget_requires_sqlite_users).",
         "JSON body exceeds 16384 bytes."),
    )
    paths = {}
    for name, operation, request, response, summary, access, conflict, too_large in writes:
        responses = _budget_responses(response)
        responses["401"] = _receipt_error(_DEVICE_UNAUTHENTICATED)
        responses["409"] = _receipt_error(conflict)
        responses["411"] = _receipt_error("Content-Length is required.")
        responses["413"] = _receipt_error(too_large)
        responses["415"] = _receipt_error("Content-Type must be application/json.")
        if name.startswith("group/"):
            responses["404"] = _receipt_error("Unknown, disabled or foreign resource, or contract version below 0.59.0.")
        elif name == "attach-evidence":
            responses["403"] = _receipt_error("Owner-scoped budget.receipts.edit and budget.receipts.match, "
                                              "and a same-origin browser session or device bearer with contract "
                                              "0.74.0 or later required.")
            responses["404"] = _receipt_error("Receipts disabled or contract version below 0.69.0. "
                                              "Unknown or foreign evidence source for a device bearer.")
            responses["429"] = device_read_limited
        paths[prefix + name] = {"post": {
            "operationId": operation, "summary": summary,
            "description": (
                "Default-off with HESTIA_BUDGET_RECEIPTS_ENABLED. Requires a SQLite users backend and a "
                "browser cookie with exact Origin or a receipts-capable device token. Permissions apply "
                f"to the target ledger and may be delegated. {access} {_RECEIPT_AMBIGUITY} "
                "411 means Content-Length is required and 415 means Content-Type must be application/json."
            ),
            "requestBody": {"required": True, "content": {_APP_JSON: {"schema": _ref(request)}}},
            "responses": responses,
        }}
        if name == "parse-text":
            paths[prefix + name]["post"]["responses"]["429"] = _receipt_error(
                "A receipts device token is limited to 30 parse-text requests per minute (Retry-After). "
                "Browser cookie requests are not limited here.")

        if name.startswith("group/"):
            paths[prefix + name]["post"]["parameters"] = [
                {**contract_version, "required": True, "description": "Receipt groups are available from 0.59.0."}
            ]
        elif name == "attach-evidence":
            paths[prefix + name]["post"]["parameters"] = [{
                **contract_version, "required": True,
                "description": "Evidence attachment is available from 0.69.0. Receipt-review device bearers "
                               "require 0.74.0 or later.",
            }]
        elif name == "confirm":
            paths[prefix + name]["post"]["parameters"] = [{
                **contract_version,
                "description": contract_version["description"] + " Receipt-review device tokens may submit "
                               "link.transaction_id from 0.71.0 with the owner's budget.receipts.match grant.",
            }]
        elif name != "delete":
            paths[prefix + name]["post"]["parameters"] = [contract_version]
    responses = _budget_responses("BudgetReceiptBulkPreviewResult")
    responses.update({
        "404": _receipt_error("Receipts disabled or contract version below 0.73.0."),
        "409": _receipt_error("SQLite users backend is required (budget_requires_sqlite_users)."),
        "411": _receipt_error("Content-Length is required."),
        "413": _receipt_error("JSON body exceeds 1024 bytes."),
        "415": _receipt_error("Content-Type must be application/json."),
    })
    paths[_P_RECEIPT_BULK_PREVIEW] = {"post": {
        "operationId": "previewBudgetReceiptBulkMatches",
        "summary": "Preview up to 100 certain receipt matches from the owner's ledger.",
        "description": "Read-only. Requires a same-origin owner browser session and the receipt grants "
                       "needed to confirm each match. Checks up to 250 recent pending receipts dated from "
                       "400 days before the current UTC date through tomorrow. A sole strong debit is eligible "
                       "only when no other pending receipt can claim it, including receipts outside the preview limits. "
                       "Submit selected candidates individually "
                       "to the existing confirm operation with their preview version and token.",
        "parameters": [{**contract_version, "required": True, "description": "Available from 0.73.0."}],
        "requestBody": {"required": True, "content": {_APP_JSON: {"schema": _ref("BudgetReceiptBulkPreviewRequest")}}},
        "responses": responses,
    }}
    responses = _budget_responses("BudgetReceiptTransactionSearchResult")
    responses.update({
        "400": _receipt_error("Invalid filters or cursor. The effective date span must be between 0 and 400 days."),
        "404": _receipt_error("Unknown, disabled or foreign receipt, or contract version below 0.67.0."),
        "409": _receipt_error("SQLite users backend is required (budget_requires_sqlite_users)."),
        "411": _receipt_error("Content-Length is required."),
        "413": _receipt_error("JSON body exceeds 16384 bytes."),
        "415": _receipt_error("Content-Type must be application/json."),
    })
    search_request = {"required": True, "content": {_APP_JSON: {
        "schema": _ref("BudgetReceiptTransactionSearchRequest"),
    }}}
    paths[prefix + "transaction-search"] = {"post": {
        "operationId": "searchBudgetReceiptTransactions",
        "summary": "Find booked outflows for manual linking to an owned receipt.",
        "description": "Browser owner and budget.receipts.match required. Searches stored transactions only. "
                       "Percentage filters also consider the receipt total plus any positive gateway fee. "
                       "Before 0.76.0, results sort by absolute amount difference, then by distance from the receipt date "
                       "(most recent first without a receipt date). From 0.76.0, the sort defaults to date distance "
                       "and can be changed to amount. Confirm with link.transaction_id to link an available result. "
                       "From 0.77.0, FX searches also include PLN debits from 95% to 115% of the receipt total "
                       "converted at the receipt-date NBP rate, with optional amount overrides for both currencies.",
        "parameters": [{**contract_version, "required": True, "description": "Available from 0.67.0."}],
        "requestBody": search_request,
        "responses": responses,
    }}
    paths[_P_RECEIPT_DEVICE_TX_SEARCH] = {"post": {
        "operationId": "searchBudgetReceiptDeviceTransactions",
        "summary": "Find booked outflows for manual receipt linking with a receipt-review device token.",
        "description": "Send the receipt-review device token as an Authorization bearer. Requires the owner's "
                       "budget.receipts.match grant. Uses the browser picker's account scope, sort and pagination. "
                       "Confirm with link.transaction_id to link a result. From 0.76.0 the same sort and "
                       "include_linked options are available. Evidence offers also require budget.receipts.edit "
                       "and a device token issued to the ledger owner. "
                       "From 0.77.0, the browser picker's FX search and manual linking are also available.",
        "parameters": [{**contract_version, "required": True, "description": "Available from 0.71.0."}],
        "requestBody": search_request,
        "responses": {
            **responses,
            "400": _receipt_error("Invalid filters, cursor or contract version. The effective date span must be "
                                  "between 0 and 400 days. " + _RECEIPT_AMBIGUITY),
            "401": _receipt_error(_DEVICE_UNAUTHENTICATED),
            "403": _receipt_error("Receipt-review device scope or owner-scoped budget.receipts.match grant required."),
            "404": _receipt_error("Unknown, disabled or foreign receipt, or contract version below 0.71.0."),
            "408": _receipt_error("Request body read timed out."),
            "429": device_read_limited,
        },
    }}
    receipt_query = [_budget_query("receipt_id", required=True,
                                   schema={"type": "string",
                                           "pattern": r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$"},
                                   description="Opaque owned receipt UUID.")]
    for name, operation, response, summary in (
        ("detail", "getBudgetReceiptDetail", "BudgetReceiptDetailResult",
         "Read one owned receipt and its structured lines."),
        ("image", "getBudgetReceiptImage", None,
         "Read one owned WebP image; v1a has no stored images and therefore returns 404."),
    ):
        responses = _budget_responses(response) if response else _budget_responses("BudgetError")
        responses["401"] = _receipt_error(_DEVICE_UNAUTHENTICATED)
        description = ("Default-off owner-private read using a browser cookie or receipts device token. "
                       "Unknown and foreign receipt IDs both return 404. " + _RECEIPT_AMBIGUITY)
        if name == "detail":
            responses["429"] = device_read_limited
            description += " Receipt-review device tokens require the owner's budget.receipts.match grant from 0.74.0."
        if response is None:
            responses["200"] = {"description": "Owner-private WebP bytes (available from v1b).",
                                "content": {"image/webp": {"schema": {"type": "string", "format": "binary"}}}}
        responses["409"] = _receipt_error(
            "SQLite users backend is required (budget_requires_sqlite_users). This read does not accept a JSON body.")
        paths[prefix + name] = {"get": {
            "operationId": operation, "summary": summary,
            "description": description,
            "parameters": [*receipt_query, contract_version] if name == "detail" else receipt_query,
            "responses": responses,
        }}
    group_responses = _budget_responses("BudgetReceiptGroupDetailResult")
    group_responses["404"] = _receipt_error("Unknown or foreign group, or contract version below 0.59.0.")
    group_responses["409"] = _receipt_error("SQLite users backend is required (budget_requires_sqlite_users).")
    group_query = _budget_query(
        "group_id", required=True,
        schema={"type": "string", "pattern": r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$"},
        description="Opaque owned receipt group UUID.",
    )
    paths[prefix + "group/detail"] = {"get": {
        "operationId": "getBudgetReceiptGroupDetail",
        "summary": "Read an owned receipt link group, its member receipts and optional gateway evidence.",
        "description": "Browser session and budget.receipts.view required. Transaction account and reference digest "
                       "also require budget.receipts.match. Requires contract version 0.59.0 or later."
                       + _GROUP_PAYMENT_SUMMARY_NOTE,
        "parameters": [
            group_query,
            {**contract_version, "required": True, "description": "Receipt group detail is available from 0.59.0."},
        ],
        "responses": group_responses,
    }}
    device_group_responses = _budget_responses("BudgetReceiptDeviceGroupDetailResult")
    device_group_responses["401"] = _receipt_error(_DEVICE_UNAUTHENTICATED)
    device_group_responses["404"] = _receipt_error(
        "Unknown or foreign group, no visible members, or contract version below 0.81.0."
    )
    device_group_responses["429"] = device_read_limited
    paths[_P_RECEIPT_DEVICE_GROUP_DETAIL] = {"get": {
        "operationId": "getBudgetReceiptDeviceGroupDetail",
        "summary": "Read the visible part of a receipt link group with a modern receipt device bearer.",
        "description": "Requires the receipt_device_group_detail capability and budget.receipts.view in the bound "
                       "budget. The signed-in owner can see a verified linked payment summary with "
                       "budget.receipts.match and budget.view. " + _RECEIPT_AMBIGUITY,
        "parameters": [
            group_query,
            {**contract_version, "required": True, "description": "Device group detail is available from 0.81.0."},
        ],
        "responses": device_group_responses,
    }}
    paths.update(_device_token_paths())
    return paths


def _device_token_paths():
    """Browser pairing management and public device credential exchanges."""
    prefix = "/api/budget/receipts/device-token/"
    framing = {
        "411": _receipt_error("Content-Length is required."),
        "413": _receipt_error("JSON body exceeds 4096 bytes."),
        "415": _receipt_error("Content-Type must be application/json."),
    }
    browser = _budget_responses("BudgetError")
    browser.update(framing)
    pair = dict(browser)
    pair["200"] = {"description": "One-time pairing code. The raw code is not stored.",
                   "content": {_APP_JSON: {"schema": _ref("BudgetReceiptDevicePairResult")}}}
    pair["409"] = _receipt_error(
        "The owner already has 3 active pairing codes (device_pair_limit), or SQLite users are required.")
    listed = dict(browser)
    listed["200"] = {"description": "Unrevoked device tokens for the owner, including expired ones. From 0.87.0, "
                                    "X-Hestia-Contract-Version adds each device's actor." + _DEVICE_LIST_NOTE,
                     "content": {_APP_JSON: {"schema": {"type": "array", "items": _ref("BudgetReceiptDeviceToken")}}}}
    revoke = dict(browser)
    revoke["401"] = _receipt_error(_DEVICE_UNAUTHENTICATED)
    revoke["200"] = {"description": "Idempotent. An unknown id for this owner is still ok." + _DEVICE_REVOKE_NOTE,
                     "content": {_APP_JSON: {"schema": _ref("BudgetReceiptDeviceRevokeResult")}}}
    cancel = dict(browser)
    cancel["200"] = {"description": "Idempotently cancel an unused code belonging to this owner.",
                     "content": {_APP_JSON: {"schema": _ref("BudgetReceiptDeviceRevokeResult")}}}
    redeem_responses = {
        "200": {"description": "One-time receipt device token with a sliding 90-day TTL and a 180-day hard cap.",
                "content": {_APP_JSON: {"schema": _ref("BudgetReceiptDeviceRedeemResult")}}},
        "400": _receipt_error("Generic device_token_rejected for invalid framing, input or pairing state. "
                              + _RECEIPT_AMBIGUITY),
        "403": {"description": "A browser session below the admin role floor is forbidden."},
        "404": _receipt_error("Receipts are disabled."),
        "429": _receipt_error("Rate limited per IP and globally (Retry-After). The error is device_token_rejected."),
        "500": _receipt_error("Internal error."),
        "503": _receipt_error("Budget configuration unavailable."),
    }
    login = {
        **framing,
        "200": redeem_responses["200"],
        "400": _receipt_error("Invalid JSON request or budget_auth_ambiguous if Cookie or Authorization is present."),
        "401": _receipt_error("Generic device_token_rejected for invalid credentials or an ineligible account."),
        "404": _receipt_error("Budget HTTP or receipts are disabled."),
        "409": _receipt_error("The owner has 5 active tokens and this is a new device name "
                              "(device_token_limit_reached). Same-name rotation is still allowed."),
        "408": _receipt_error("Request body read timed out."),
        "429": {**_receipt_error("Too many password attempts (device_token_rate_limited)."),
                "headers": _LOGIN_RETRY_HEADERS},
        "500": redeem_responses["500"],
        "503": redeem_responses["503"],
    }
    note = ("Default-off with HESTIA_BUDGET_RECEIPTS_ENABLED. " + _RECEIPT_AMBIGUITY + " ")
    return {
        prefix + "pair-code": {"post": {
            "operationId": "pairBudgetReceiptDevice",
            "summary": "Issue one 5-minute pairing code for the signed-in admin owner.",
            "description": note + " Browser cookie and exact Origin. At most 3 active codes. " + _BUDGET_BROWSER_AUTH,
            "requestBody": {"required": True, "content": {_APP_JSON: {
                "schema": _ref("BudgetReceiptDeviceBrowserRequest")}}},
            "responses": pair,
        }},
        prefix + "pair-code-cancel": {"post": {
            "operationId": "cancelBudgetReceiptDevicePairCode",
            "summary": "Cancel an unused pairing code by its server-issued ID.",
            "description": note + " Browser owner cookie and exact Origin. A used, expired, or foreign ID is a no-op.",
            "requestBody": {"required": True, "content": {_APP_JSON: {
                "schema": _ref("BudgetReceiptDeviceCancelRequest")}}},
            "responses": cancel,
        }},
        prefix + "login": {"post": {
            "operationId": "loginBudgetReceiptDevice",
            "summary": "Issue a receipts-scoped device token using an enabled budget owner's password.",
            "description": ("Requires budget HTTP and receipts. Send uncompressed application/json (at most 4096 bytes) "
                            "without Cookie or Authorization. Shares the /api/login quota of 10 attempts per minute "
                            "per username and IPv4 address or IPv6 /64. An unrevoked token with the same device name "
                            "is rotated. At five active tokens, a new device name is rejected with 409 "
                            "device_token_limit_reached; same-name rotation remains allowed."),
            "requestBody": {"required": True, "content": {_APP_JSON: {
                "schema": _ref("BudgetReceiptDeviceLoginRequest")}}},
            "responses": login,
        }},
        prefix + "redeem": {"post": {
            "operationId": "redeemBudgetReceiptDevice",
            "summary": "Exchange a pairing code for a receipts-scoped bearer, once.",
            "description": (note + "Send an application/json body of at most 4096 bytes without cookie or "
                            "Authorization. Redemption has per-IP backoff and global throttling. At five active "
                            "tokens, issuance revokes the least recently used token."),
            "requestBody": {"required": True, "content": {_APP_JSON: {
                "schema": _ref("BudgetReceiptDeviceRedeemRequest")}}},
            "responses": redeem_responses,
        }},
        prefix + "list": {"post": {
            "operationId": "listBudgetReceiptDevices",
            "summary": "List the owner's unrevoked receipts device tokens.",
            "description": note + " Browser cookie and exact Origin.",
            "parameters": [{
                "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
                "description": "Request each device's actor from 0.87.0. An omitted, invalid, or unsupported "
                               f"version omits the field.{_DEVICE_ENDED_NOTE}",
                "schema": {"type": "string", "pattern": r"^0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$"},
            }],
            "requestBody": {"required": True, "content": {_APP_JSON: {
                "schema": _ref("BudgetReceiptDeviceBrowserRequest")}}},
            "responses": listed,
        }},
        prefix + "revoke": {"post": {
            "operationId": "revokeBudgetReceiptDevice",
            "summary": "Revoke one receipts device token.",
            "description": note + " The browser owner may revoke any of their tokens. "
                           "A device token may revoke only itself; any other id is 403.",
            "requestBody": {"required": True, "content": {_APP_JSON: {
                "schema": _ref("BudgetReceiptDeviceRevokeRequest")}}},
            "responses": revoke,
        }},
    }

# 0.85.0 additions to the 0.83.0 payslip paths; tests strip them to verify the 0.84.0 snapshot.
_PAYSLIP_CONFIRM_LINKED = " From 0.85.0 a linked payslip must be unlinked first (409 budget_payslip_conflict)."
_PAYSLIP_LINK_CONFLICTS = {
    "link-candidates": " A draft payslip is a conflict (budget_payslip_conflict).",
    "link": " A draft or already linked payslip is a conflict; a credit that is no longer a candidate or whose "
            "fingerprint changed is budget_payslip_stale_link.",
    "unlink": " An unlinked payslip is a conflict (budget_payslip_conflict).",
}


def _payslip_paths():
    prefix = "/api/budget/payslips/"
    access = ("Default-off with HESTIA_BUDGET_PAYSLIPS_ENABLED (404 budget_payslips_disabled). Requires a SQLite "
              "users backend and the active budget owner (budget.payslips.manage, never delegated) in a browser "
              "session; device tokens and household members get 403. Errors never echo input. ")
    writes = (
        ("parse-text", "parseBudgetPayslipText", "BudgetPayslipParseTextRequest", "BudgetPayslipParseResult",
         "Parse pasted payslip text into a 48-hour draft; JSON body cap 96 KiB.",
         "Parser refusals are 422 with a fixed budget_payslip_* code. 413 also means the owner already has "
         "20 active drafts (budget_payslip_quota_exceeded).", 98304),
        ("parse-pdf", "parseBudgetPayslipPdf", "BudgetPayslipParsePdfRequest", "BudgetPayslipParseResult",
         "Render one PDF payslip to text in the isolated parser sidecar and parse it into a 48-hour draft "
         "with source_kind pdf.",
         "Invalid base64 is 400 budget_payslip_invalid_request. 413 budget_payslip_pdf_too_large covers a document "
         "over the parser limits; 422 adds budget_payslip_invalid_pdf, budget_payslip_encrypted_pdf, "
         "budget_payslip_pdf_too_many_pages, budget_payslip_pdf_no_text and the parse-text codes; 503 is "
         "budget_payslip_parser_unavailable or budget_payslip_pdf_parse_timeout.", PAYSLIP_PDF_BODY_BYTES),
        ("confirm", "confirmBudgetPayslip", "BudgetPayslipConfirmRequest", "BudgetPayslipResult",
         "Confirm a payslip with every headline field submitted explicitly.",
         "Only submitted values are stored. 409 budget_payslip_conflict on a stale expected_version; 422 "
         "budget_payslip_sensitive_field when employer_name looks like personal data." + _PAYSLIP_CONFIRM_LINKED,
         16384),
        ("list", "listBudgetPayslips", "BudgetPayslipListRequest", "BudgetPayslipListResult",
         "Keyset-page payslip summaries, newest pay period first.", "", 16384),
        ("delete", "deleteBudgetPayslip", "BudgetPayslipDeleteRequest", "BudgetPayslipDeleteResult",
         "Delete a payslip and its components.", "409 budget_payslip_conflict on a stale expected_version.", 16384),
        ("link-candidates", "listBudgetPayslipLinkCandidates", "BudgetPayslipLinkCandidatesRequest",
         "BudgetPayslipLinkCandidatesResult",
         "List booked credits on the owner's enabled accounts that could carry this confirmed payslip's net pay.",
         "Advisory only; nothing is linked. A credit matches when its amount equals net_amount exactly in the "
         "same currency and its booking or value date is 5 days before to 10 days after payment_date (without "
         "a payment date: the 15th of the pay period to the 12th of the next month). Credits linked to another "
         "payslip, a receipt or a receipt group are excluded. 409 budget_payslip_conflict for a draft.", 16384),
        ("link", "linkBudgetPayslip", "BudgetPayslipLinkRequest", "BudgetPayslipResult",
         "Link a confirmed, unlinked payslip to the credit the owner picked from link-candidates.",
         "409 budget_payslip_conflict on a stale expected_version, a draft or an already linked payslip; 409 "
         "budget_payslip_stale_link when the credit is no longer a candidate or its fingerprint changed.", 16384),
        ("unlink", "unlinkBudgetPayslip", "BudgetPayslipUnlinkRequest", "BudgetPayslipResult",
         "Remove a payslip's link to its credit.",
         "409 budget_payslip_conflict on a stale expected_version or an unlinked payslip.", 16384),
    )
    paths = {}
    for name, operation, request, response, summary, notes, cap in writes:
        responses = _budget_responses(response)
        responses["409"] = _receipt_error("Stale expected_version (budget_payslip_conflict) or SQLite users "
                                          "backend required (budget_requires_sqlite_users)."
                                          + _PAYSLIP_LINK_CONFLICTS.get(name, ""))
        responses["411"] = _receipt_error("Content-Length is required.")
        responses["413"] = _receipt_error(f"JSON body exceeds {cap} bytes, or the draft quota is reached.")
        responses["415"] = _receipt_error("Content-Type must be application/json.")
        responses["422"] = _receipt_error("Parser refusal or sensitive field, with a fixed code.")
        if name == "parse-pdf":
            responses["413"] = _receipt_error(f"JSON body exceeds {cap} bytes, the decoded PDF or its text "
                                              "exceeds the parser limits (budget_payslip_pdf_too_large), or "
                                              "the draft quota is reached.")
            responses["503"] = _receipt_error("Parser sidecar unavailable (budget_payslip_parser_unavailable) or "
                                              "timed out (budget_payslip_pdf_parse_timeout), or budget "
                                              "configuration unavailable.")
        paths[prefix + name] = {"post": {
            "operationId": operation, "summary": summary, "description": access + notes,
            "requestBody": {"required": True, "content": {_APP_JSON: {"schema": _ref(request)}}},
            "responses": responses,
        }}
    paths[prefix + "list"]["post"]["parameters"] = [{
        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
        "description": f"From {PAYSLIP_LIST_LINK_VERSION_LABEL}, each payslip has linked_transaction. An invalid or "
                       "newer version is 400 budget_payslip_invalid_request.",
        "schema": {"type": "string"},
    }]
    detail = _budget_responses("BudgetPayslipResult")
    detail["409"] = _receipt_error("SQLite users backend is required (budget_requires_sqlite_users).")
    paths[prefix + "detail"] = {"get": {
        "operationId": "getBudgetPayslip", "summary": "Read one owned payslip with its components.",
        "description": access + "Unknown and foreign ids both return 404.",
        "parameters": [_budget_query("id", required=True, schema={
            "type": "string", "pattern": r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$"},
            description="Owned payslip UUID.")],
        "responses": detail,
    }}
    return paths


def _gmail_receipt_paths():
    prefix = "/api/budget/receipts/gmail-"
    description = ("Default-off with HESTIA_BUDGET_GMAIL_IMPORT_ENABLED. Requires an authenticated SQLite admin "
                   "and a same-origin browser session.")
    paths = {}
    for name, operation, summary, request_model, response_model, conflict in (
        ("grant", "setBudgetReceiptGmailGrant", "Enable or disable the local Gmail grant",
         "BudgetReceiptGmailGrantRequest", "BudgetReceiptGmailGrantResult",
         "Version conflict, missing authoritative SQLite users backend, or Gmail busy (budget_receipt_gmail_busy)."),
        ("revoke", "revokeBudgetReceiptGmailGrant", "Revoke the local grant and purge unconfirmed imports",
         "BudgetReceiptGmailRevokeRequest", "BudgetReceiptGmailGrantResult",
         "Version conflict, missing authoritative SQLite users backend, or Gmail busy (budget_receipt_gmail_busy)."),
        ("sync", "syncBudgetReceiptGmail", "Schedule one Gmail import for the background poller",
         "BudgetReceiptGmailSyncRequest", "BudgetReceiptGmailSyncResult",
         "Grant is inactive or authoritative SQLite users are unavailable."),
    ):
        responses = _budget_responses(response_model)
        if name == "sync":
            accepted = responses.pop("200")
            accepted["description"] = ("Accepted for the background poller. Kicks share queued or running work. "
                                       "A full-resync request upgrades that work.")
            responses["202"] = accepted
        else:
            responses["200"]["description"] = summary
        responses["409"] = _receipt_error(conflict)
        responses["411"] = _receipt_error("Content-Length is required.")
        responses["413"] = _receipt_error("JSON body exceeds 4096 bytes.")
        responses["415"] = _receipt_error("Content-Type must be application/json.")
        if name in ("grant", "sync"):
            responses["429"] = _receipt_error("Gmail quota, persisted backoff, or the sync cooldown applies.")
        paths[prefix + name] = {"post": {
            "operationId": operation, "summary": summary,
            "description": description + " Send exact Origin and a JSON body of at most 4 KiB.",
            "requestBody": {"required": True, "content": {_APP_JSON: {"schema": _ref(request_model)}}},
            "responses": responses,
        }}
    responses = _budget_responses("BudgetReceiptGmailStatus")
    responses["409"] = _receipt_error("SQLite users backend is required (budget_requires_sqlite_users).")
    paths[prefix + "status"] = {"get": {
        "operationId": "getBudgetReceiptGmailStatus", "summary": "Read safe Gmail import state",
        "description": description + " Use the returned version for grant changes. Manual Google revocation can "
                       "affect Calendar Sync.",
        "parameters": [{
            "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
            "description": "Request Gmail PDF diagnostics starting at 0.56.0. Earlier versions or an omitted header "
                           "receive those counts under other. Starting at 0.66.0, worker_crash and "
                           "discovery_pdf_too_large are reported separately. Earlier versions or an omitted header "
                           "receive those counts under worker_rejected and other, respectively.",
            "schema": {"type": "string", "pattern": r"^0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$"},
        }],
        "responses": responses,
    }}
    return paths


def _household_grant_header():
    return {"name": "X-Budget-Grant", "in": "header", "required": True,
            "schema": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "description": "Exactly one household grant id, as returned by discovery. A missing, duplicate or "
                           "different value is rejected."}


def _household_responses(model):
    responses = _analytics_responses(model)
    responses["200"]["description"] = (
        "Household view. No bank request. The body is sent only after a fresh grant check commits in one "
        "immediate transaction. A successful data read may write one sanitised analytics-audit row naming "
        "the member, owner and view, at most once per 60 seconds. Discovery writes no audit row. A denial "
        "writes nothing.")
    responses["403"]["description"] = ("The member must be an enabled viewer or operator with a grant whose owner "
                                       "is an enabled admin. Data reads also require exactly one matching X-Budget-Grant. "
                                       "Middleware may return an empty body.")
    responses["413"]["description"] = ("Household response exceeded 4 MiB of UTF-8 JSON, or a monthly-budget "
                                       "processing cap was hit. No partial body is returned.")
    return responses


def _household_paths():
    """P3 household reads. Existing owner routes stay admin. Settings reads the P1 bootstrap config only."""
    prefix = "/api/budget/household/"
    period = _budget_query("period", required=True, schema={"type": "string", "pattern": r"^[0-9]{4}(?:-[0-9]{2})?$"},
                           description="Inclusive calendar month or year, 1900 through 9999.")
    currency = _budget_query("currency", schema={"type": "string", "pattern": "^[A-Z]{3}$"})
    month = _budget_query("period", required=True, schema={"type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}$"},
                          description="Inclusive calendar month YYYY-MM.")
    page = [_budget_query("limit", schema={"type": "integer", "minimum": 1, "maximum": 200, "default": 50}),
            _budget_query("cursor", schema={"type": "string", "minLength": 1, "maxLength": 8192},
                          description="Opaque cursor bound to the member, owner, grant, route and safe rows.")]
    month_optional = _budget_query(
        "period", schema={"type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}$"},
        description="Optional calendar month YYYY-MM through the current Europe/Warsaw month. Defaults to that month.")
    month_currency = _budget_query(
        "currency", schema={"type": "string", "pattern": "^[A-Z]{3}$", "default": "PLN"},
        description="Optional uppercase 3-letter ISO currency code. Defaults to PLN.")
    alias = _budget_query("account_id", description="Grant-scoped alias of a selected account.")
    category = _budget_query("category_id", description="Grant-scoped category alias. The owner token uncategorised is rejected.")
    kind = _budget_query("kind", schema={"type": "string", "enum":
        ["expense", "income", "refund", "excluded", "unclassified_credit", "transfer"]})
    status = _budget_query("status", schema={"type": "string", "enum":
        ["suggested", "accepted", "review", "boundary", "rejected", "undone"], "default": "suggested"})
    month_version = {
        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
        "description": f"From {MONTH_RESULT_VERSION_LABEL}, budget adds month_result and savings_transfers, the same as "
                       "for the owner.",
        "schema": {"type": "string", "pattern": r"^0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$"},
    }
    reads = (
        ("access", "getBudgetHouseholdAccess", "Discover the caller's household grant id", "BudgetHouseholdAccess", []),
        ("report-accounts", "getBudgetHouseholdReportAccounts", "Selected accounts as grant-scoped aliases and ordinals",
         "BudgetHouseholdAccounts", []),
        ("monthly-budget", "getBudgetHouseholdMonthlyBudget", "Household monthly budget and series",
         "BudgetHouseholdMonthlyBudget", [month_version, month_optional, month_currency]),
        ("overview", "getBudgetHouseholdOverview", "Household selected-account totals",
         "BudgetHouseholdOverview", [period, currency]),
        ("transactions", "getBudgetHouseholdTransactions", "Household transactions without bank text",
         "BudgetHouseholdTransactions", [period, currency, kind, alias, category, *page]),
        ("categories", "getBudgetHouseholdCategories", "Household category aliases and safe labels",
         "BudgetHouseholdCategories", []),
        ("rules", "getBudgetHouseholdRules", "Household rules without literal operands",
         "BudgetHouseholdRules", []),
        ("transfers", "getBudgetHouseholdTransfers", "Household transfer pairs whose both legs are selected",
         "BudgetHouseholdTransfers", [period, currency, status, *page]),
        ("spending-limits", "getBudgetHouseholdSpendingLimits", "Enabled household spending limits",
         "BudgetHouseholdSpendingLimits", [month, currency]),
        ("recurring", "getBudgetHouseholdRecurring", "Household recurring hints with generic ordinals",
         "BudgetHouseholdRecurring", [currency]),
        ("mortgages", "getBudgetHouseholdMortgages", "Household mortgage schedules without labels",
         "BudgetHouseholdMortgages", []),
        ("inbox", "getBudgetHouseholdInbox", "Household mortgage and spending-limit inbox",
         "BudgetHouseholdInbox", []),
        ("quarantine", "getBudgetHouseholdQuarantine", "Household quarantine counts over selected accounts",
         "BudgetHouseholdQuarantine", []),
        ("monthly-budget-settings", "getBudgetHouseholdMonthlyBudgetSettings",
         "Bootstrap monthly-budget settings with grant-scoped category ids",
         "BudgetHouseholdSettings", []),
    )
    paths = {}
    for name, operation, summary, model, parameters in reads:
        entry = {"operationId": operation, "summary": summary,
                 "description": "Requires an authenticated, enabled viewer or operator, both budget flags, SQLite "
                                "users and a grant whose owner is an enabled admin. The grant header is 64 lowercase "
                                "hex characters. Reads the same owner projection through a separate allowlist. No bank "
                                "request. Data reads may write one sanitised internal analytics-audit row for the "
                                "member, owner and view name, at most once per 60 seconds, in the same immediate "
                                "transaction as the fresh grant check. Household audit rows older than 180 days are "
                                "pruned on that write. GET /access returns only the member's grant id and writes no "
                                "audit row. Failures write nothing. The row is not visible on /api/audit or the SSE "
                                "stream. GET /monthly-budget-settings reads the P1 bootstrap config only.",
                 "parameters": [] if name == "access" else [_household_grant_header(), *parameters],
                 "responses": _household_responses(model)}
        paths[prefix + name] = {"get": entry}
    return paths


def _analytics_paths():
    prefix = "/api/budget/analytics/"
    period = _budget_query("period", required=True, schema={"type": "string", "pattern": r"^[0-9]{4}(?:-[0-9]{2})?$"},
                           description="Inclusive calendar month or year, 1900 through 9999.")
    currency = _budget_query("currency", schema={"type": "string", "pattern": "^[A-Z]{3}$"})
    page = [_budget_query("limit", schema={"type": "integer", "minimum": 1, "maximum": 200, "default": 50}),
            _budget_query("cursor", schema={"type": "string", "minLength": 1, "maxLength": 8192},
                          description="Opaque cursor bound to the current projection. A changed snapshot returns 409.")]
    month = _budget_query("period", required=True, schema={"type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}$"},
                          description="Inclusive calendar month YYYY-MM, 1900 through 9999.")
    horizon = _budget_query("months", schema={"type": "string", "pattern": "^[0-9]{1,2}$", "default": "3"},
                            description="Integer 1..12, starting with the current server UTC calendar month.")
    month_optional = _budget_query(
        "period",
        schema={"type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}$"},
        description="Optional calendar month YYYY-MM, 1900 through the current Europe/Warsaw month; defaults to current month.",
    )
    month_currency = _budget_query(
        "currency",
        schema={"type": "string", "pattern": "^[A-Z]{3}$", "default": "PLN"},
        description="Optional uppercase 3-letter ISO currency code; defaults to PLN.",
    )
    month_history = _budget_query(
        "history",
        schema={"type": "string", "enum": ["6", "12"], "default": "6"},
        description="Optional monthly history window (6 or 12 months); defaults to 6.",
    )
    tx_contract_version = {
        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
        "description": "Negotiate linked receipt summaries on transaction rows starting at 0.60.0. "
                       "Earlier versions or an omitted header omit the receipt key entirely. "
                       f"From {INCOME_MONTH_VERSION_LABEL}, counts_towards says which month's budget an income is "
                       "part of.",
        "schema": {"type": "string", "pattern": r"^0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$"},
    }
    quarantine_contract_version = {
        **tx_contract_version,
        "description": "Negotiate import_key and the batch's unresolved_count on offline import quarantine items "
                       "starting at 0.63.0. Earlier versions or an omitted header omit these fields.",
    }
    mortgage_contract_version = {
        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
        "description": "Opt in to mortgage match references and forecast matching audit fields from 0.64.0.",
        "schema": tx_contract_version["schema"],
    }
    month_pace_contract_version = {
        **tx_contract_version,
        "description": "Opt in to recurring debit evidence in mortgage pass-through from 0.80.0."
                       " From 0.89.0, expected rent from the previous month covers mortgage pass-through"
                       " until actual rent is booked.",
    }
    reads = (
        ("overview", "getBudgetAnalyticsOverview", "BudgetAnalyticsOverview", [period, currency]),
        ("transactions", "getBudgetAnalyticsTransactions", "BudgetAnalyticsTransactions",
         [period, currency, _budget_query("category_id", description="Category ID, or uncategorised for no category."),
          _budget_query("kind"), _budget_query("query", schema={"type": "string", "minLength": 1, "maxLength": 256}),
          *page, tx_contract_version]),
        ("uncategorised", "getBudgetAnalyticsUncategorised", "BudgetAnalyticsUncategorisedGroups", [
            {**month, "required": False, "deprecated": True,
             "description": "Optional YYYY-MM compatibility parameter. The result always covers the trailing 12 months."},
            {**tx_contract_version, "required": True,
             "description": "Requires contract 0.72.0 or later. Earlier versions and an omitted header receive 404."},
        ]),
        ("categories", "getBudgetAnalyticsCategories", "BudgetAnalyticsCategories", []),
        ("rules", "getBudgetAnalyticsRules", "BudgetAnalyticsRules", []),
        ("transfers", "getBudgetAnalyticsTransfers", "BudgetAnalyticsTransfers",
         [period, currency, _budget_query("status", schema={"type": "string", "enum":
             ["suggested", "accepted", "review", "boundary", "rejected", "undone"], "default": "suggested"}), *page]),
        ("recurring", "getBudgetAnalyticsRecurring", "BudgetAnalyticsRecurring", [currency, {
            **tx_contract_version,
            "description": "Opt in to the latest debit's reporting date and evidence key from 0.80.0.",
        }]),
        ("spending-limits", "getBudgetAnalyticsSpendingLimits", "BudgetAnalyticsSpendingLimits", [month, currency]),
        ("mortgages", "getBudgetAnalyticsMortgages", "BudgetAnalyticsMortgages", [{
            **mortgage_contract_version,
            "description": mortgage_contract_version["description"]
                           + " From 0.88.0, schedules include auto_paid_months derived from non-stale linked bank evidence.",
        }]),
        ("mortgage-reference-candidates", "getBudgetAnalyticsMortgageReferenceCandidates",
         "BudgetAnalyticsMortgageReferenceCandidates", [{**mortgage_contract_version, "required": True}]),
        ("inbox", "getBudgetAnalyticsInbox", "BudgetAnalyticsInbox", [{
            "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
            "description": "Negotiate owner-private appointment_slot and appointment_attention inbox items "
                           "starting at 0.58.0. Earlier versions or an omitted header receive only legacy inbox kinds.",
            "schema": {"type": "string", "pattern": r"^0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$"},
        }]),
        ("quarantine", "getBudgetAnalyticsQuarantine", "BudgetAnalyticsQuarantine",
         [_budget_query("account_id", description="Optional owned local account ID filter."), quarantine_contract_version]),
        ("forecast", "getBudgetAnalyticsForecast", "BudgetAnalyticsForecast", [horizon, currency, {
            **mortgage_contract_version,
            "description": mortgage_contract_version["description"]
                           + " Opt in to schedule coverage reasons and per-series masked reference hashes from 0.78.0."
                           + " From 0.80.0, linked audits include evidence keys and up to 30 days for a recorded"
                             " payment in its booked month.",
        }]),
        ("monthly-budget", "getBudgetAnalyticsMonthlyBudget", "BudgetAnalyticsMonthlyBudget",
         [month_optional, month_currency, month_pace_contract_version]),
        ("monthly-budget/charts", "getBudgetAnalyticsMonthlyBudgetCharts", "BudgetAnalyticsMonthlyBudgetCharts",
         [month_optional, month_currency, month_history, month_pace_contract_version]),
        ("money", "getBudgetAnalyticsMoney", "BudgetAnalyticsMoney", []),
        ("money-flow", "getBudgetAnalyticsMoneyFlow", "BudgetAnalyticsMoneyFlow", [month_optional]),
    )
    paths = {prefix + path: {"get": {"operationId": operation, "summary": "Read owner-private local budget analytics",
              "parameters": parameters, "responses": _analytics_responses(model)}}
             for path, operation, model, parameters in reads}
    read_overrides = {
        "uncategorised": ("List uncategorised transactions for the last 12 months", (
            "Owner-private read of uncategorised transactions in the trailing 12 months ending today in Europe/Warsaw. "
            "Transfers and excluded entries are omitted. Groups use the folded counterparty name or description "
            "from rule matching and return exact decimal amounts by row and currency. Suggestions prefer the "
            "majority category for the same key, then categorised transactions linked to confirmed receipts "
            "from the same shop or chain, then the closest existing rule value. Makes no bank requests or stored changes."
        )),
        "mortgage-reference-candidates": ("List masked recurring bank payment references", (
            "Returns up to 200 distinct reference digests and masked labels from the owner's recurring charges. "
            "Requires X-Hestia-Contract-Version 0.64.0 or later. Makes no bank requests or stored changes."
        )),
        "inbox": ("Read owner-private live active alerts inbox (pure read-only)", (
            "Pure read-only single-snapshot evaluation of currently active consent renewal, mortgage due and "
            "spending-limit alerts against durable owner read markers (zero DB writes, zero bank requests). "
            "Resolved alerts disappear automatically even if unread; read markers are not pruned in v1 (cap 500)."
        )),
        "quarantine": ("Read owner-private quarantine counts and safe entry metadata (read-only)", (
            "Pure read-only single-snapshot summary of uncertain, unresolved and offline-import-unresolved observations "
            "excluded from report totals (zero mutations, zero bank requests). Returns exact whole-scope and per-account "
            "counts plus up to 200 safe details ordered newest effective date first (undated last), then observed_at "
            "descending (entry_reference, date, status and exclusion reason only; never amounts, descriptions or "
            "counterparty names). Whole-scope bounded integrity probes fail closed with 500 budget_analytics_data_error "
            "for invalid stored reasons, sources, timestamps or SQL-verifiable payload fields (duplicate JSON keys are "
            "validated on extracted candidate items)."
        )),
        "forecast": ("Read the owner-private upcoming commitments estimate", (
            "Read-only evaluation of unmarked mortgage instalments and active recurring charges from one local "
            "snapshot using the server UTC date. Matches recurring hints to individual scheduled instalments to "
            "suppress duplicate estimates. When HESTIA_BUDGET_FORECAST_CONFIG names categories, each month also "
            "includes a category_baseline estimate (confidence estimated, schedule_id null, label is the category "
            "name): the median or trimmed mean of net spending over prior complete months inside each account's "
            "coverage window, including months with no spend. The current month subtracts net spending already "
            "booked, floored at zero. A configured category already represented by an active recurring hint or an "
            "enabled mortgage schedule is omitted from the baselines and listed in summary.baseline_conflicts "
            "(category id and reason only, no amounts). Every other baseline, mortgage and recurring item is still "
            "computed. An optional currency filter scopes commitments, deduplications and their summary counts. "
            "Snapshot metadata and account freshness cover all selected accounts. The estimate excludes spending "
            "limits and makes no bank requests or stored changes."
        )),
        "monthly-budget": ("Read the owner-private monthly budget dashboard", (
            "Pure read-only single-snapshot monthly budget dashboard evaluated in Europe/Warsaw from one UTC instant. "
            "Computes booked configured start budget, adjusted category spending and limits, rent/mortgage pass-through, "
            "unresolved transfer and repayment candidate provisional flags, previous-month expected income estimates "
            "(including cross-account salary matching), and spending pace. Legacy card_exposure stays unavailable "
            "for 0.47.0 compatibility; additive card_debt computes credit card debt as max(0, credit_limit - ITAV) "
            "in the budget currency from owner-set limits and fresh ITAV balances. "
            "Makes no bank requests and no database writes." + _MONTH_FORECAST_NOTE + _MONTH_RESULT_NOTE
            + _INCOME_MONTH_NOTE
        )),
        "money": ("Read the money on the selected accounts", (
            f"Available from {MONEY_VERSION_LABEL}. Returns each selected account with its available and booked "
            "balance or its card debt, the time of the last fetch, and the configured income and rent that came in for "
            "the current budget month or a later one. Totals are by currency. Amounts come from the last stored "
            "fetches. Makes no bank requests and leaves ledger data untouched (delegated reads record an access audit "
            "entry)."
        )),
        "money-flow": ("Read where the money of each account came from and went in a month", (
            f"Available from {MONEY_FLOW_VERSION_LABEL}. Lists the booked payments of each selected account by budget "
            "category, or as a transfer with another account of the owner, and compares them with the bank's booked "
            "balances at the start and at the end of the month. Then the current accounts of each holder together, and "
            "by how much their money and card debt changed in the month and since 1 January. A payment belongs to the "
            "day on which the bank booked it. The budget uses the day of the purchase, so its spending can differ a "
            "little. A month in the future gives 400. Makes no bank requests and leaves ledger data untouched (delegated "
            "reads record an access audit entry)."
        )),
        "monthly-budget/charts": ("Read the owner-private monthly budget dashboard and chart series", (
            "Pure read-only single-snapshot monthly budget dashboard and chart series evaluated in Europe/Warsaw "
            "from one UTC instant. Returns the MonthlyBudget dashboard alongside cumulative daily spending through "
            "cutoff and 6 or 12 historical monthly category/income buckets computed with each month's configured income "
            "window. Returns series=null when unconfigured. Makes no bank requests and no database writes."
            + _MONTH_FORECAST_NOTE + _MONTH_RESULT_NOTE + _INCOME_MONTH_NOTE
        )),
    }
    for path, (summary, description) in read_overrides.items():
        paths[prefix + path]["get"].update(summary=summary, description=description)
    uncategorised_responses = paths["/api/budget/analytics/uncategorised"]["get"]["responses"]
    uncategorised_responses["404"]["description"] = (
        "Analytics disabled, contract version older than 0.72.0 or missing contract header."
    )
    uncategorised_responses["413"]["description"] = (
        "Analytics processing limit or 4 MiB UTF-8 JSON response cap exceeded. No partial groups."
    )
    forecast_responses = paths[prefix + "forecast"]["get"]["responses"]
    forecast_descriptions = {
        "200": "Owner-private upcoming commitments estimate and freshness from one local snapshot.",
        "400": "Invalid forecast query: months must be an integer 1..12, currency must match ^[A-Z]{3}$, "
               "and unknown or duplicate parameters (including today) are rejected.",
        "409": "SQLite backend required: forecast requires HESTIA_PERSIST=sqlite.",
        "413": "Forecast limit exceeded (>100,000 selected rows, >100 schedules, >1,200 paid marks per schedule, "
               ">200 active currency-filtered hints, >64 category baselines, >4,368 projected items, or >4 MiB UTF-8 "
               "JSON payload); zero partial totals returned.",
        "500": "Stored mortgage schedule, ledger, or metadata integrity check failed (`budget_analytics_data_error`), "
               "including stored-data helper errors mapped to 500 after forecast query validation, or unexpected "
               "internal failure (`budget_internal_error`).",
        "503": "Analytics storage or budget configuration unavailable (`budget_analytics_unavailable` or "
               "`budget_unavailable`). budget_forecast_config_conflict (0.31–0.32) wycofany w 0.33; "
               "konflikt to teraz 200 + summary.baseline_conflicts.",
    }
    for code, description in forecast_descriptions.items():
        forecast_responses[code]["description"] = description
    month_responses = paths[prefix + "monthly-budget"]["get"]["responses"]
    month_descriptions = {
        "200": "Owner-private monthly budget dashboard and ledger coverage from one local snapshot.",
        "400": "Invalid monthly budget query: period must match ^[0-9]{4}-[0-9]{2}$ through the current "
               "Europe/Warsaw month, currency must match ^[A-Z]{3}$, and unknown or duplicate parameters are rejected.",
        "409": "SQLite backend required: monthly-budget requires HESTIA_PERSIST=sqlite.",
        "413": "Monthly budget limit exceeded (>100,000 selected rows, >1,000 category limits, "
               ">192-character aggregate decimal output, or >4 MiB UTF-8 JSON payload); no partial totals returned.",
        "500": "Stored ledger, category, limit, metadata, or timestamp integrity check failed "
               "(`budget_analytics_data_error`), including stored-data helper errors mapped to 500 after query "
               "validation, or unexpected internal failure (`budget_internal_error`).",
        "503": "Analytics storage, Europe/Warsaw time zone, or monthly budget configuration unavailable "
               "(`budget_analytics_unavailable` or `budget_unavailable`).",
    }
    for code, description in month_descriptions.items():
        month_responses[code]["description"] = description
    charts_responses = paths[prefix + "monthly-budget/charts"]["get"]["responses"]
    charts_descriptions = {
        "200": "Owner-private monthly budget dashboard and chart series from one local snapshot.",
        "400": "Invalid monthly budget charts query: period must match ^[0-9]{4}-[0-9]{2}$ through the current "
               "Europe/Warsaw month, currency must match ^[A-Z]{3}$, history must be 6 or 12, and unknown or "
               "duplicate parameters are rejected.",
        "409": "SQLite backend required: monthly-budget/charts requires HESTIA_PERSIST=sqlite.",
        "413": "Monthly budget charts limit exceeded (>100,000 selected rows, >1,000 category limits, "
               ">192-character aggregate decimal output, or >4 MiB UTF-8 JSON payload); no partial totals returned.",
        "500": month_descriptions["500"],
        "503": month_descriptions["503"],
    }
    for code, description in charts_descriptions.items():
        charts_responses[code]["description"] = description
    writes = (
        ("category-create", "createBudgetAnalyticsCategory", "BudgetAnalyticsCategoryCreateRequest", "BudgetAnalyticsCategoryResult"),
        ("category-update", "updateBudgetAnalyticsCategory", "BudgetAnalyticsCategoryUpdateRequest", "BudgetAnalyticsCategoryResult"),
        ("category-translation-set", "setBudgetCategoryTranslation", "BudgetCategoryTranslationSetRequest", "BudgetCategoryTranslationSetResult"),
        ("category-translation-delete", "deleteBudgetCategoryTranslation", "BudgetCategoryTranslationDeleteRequest", "BudgetCategoryTranslationDeleteResult"),
        ("label-translation-set", "setBudgetLabelTranslation", "BudgetLabelTranslationSetRequest", "BudgetLabelTranslationSetResult"),
        ("label-translation-delete", "deleteBudgetLabelTranslation", "BudgetLabelTranslationDeleteRequest", "BudgetLabelTranslationDeleteResult"),
        ("translation-import", "importBudgetTranslations", "BudgetTranslationImportRequest", "BudgetTranslationImportResult"),
        ("category-colors-spread", "spreadBudgetAnalyticsCategoryColors", "BudgetAnalyticsCategoryColorSpreadRequest", "BudgetAnalyticsCategoryColorSpreadResult"),
        ("annotation", "annotateBudgetAnalyticsTransaction", "BudgetAnalyticsAnnotationRequest", "BudgetAnalyticsAnnotationResult"),
        ("rule-preview", "previewBudgetAnalyticsRule", "BudgetAnalyticsRulePreviewRequest", "BudgetAnalyticsPreviewResult"),
        ("rule-save", "saveBudgetAnalyticsRule", "BudgetAnalyticsRuleSaveRequest", "BudgetAnalyticsRuleResult"),
        ("rule-batch-preview", "previewBudgetAnalyticsRules", "BudgetAnalyticsRuleBatchPreviewRequest", "BudgetAnalyticsBatchPreviewResult"),
        ("rule-batch-save", "saveBudgetAnalyticsRules", "BudgetAnalyticsRuleBatchSaveRequest", "BudgetAnalyticsRuleBatchResult"),
        ("transfer-decision", "decideBudgetAnalyticsTransfer", "BudgetAnalyticsTransferDecisionRequest", "BudgetAnalyticsDecisionResult"),
        ("spending-limit-save", "saveBudgetAnalyticsSpendingLimit", "BudgetAnalyticsSpendingLimitSaveRequest", "BudgetAnalyticsSpendingLimitResult"),
        ("mortgage-save", "saveBudgetAnalyticsMortgage", "BudgetAnalyticsMortgageSaveRequest", "BudgetAnalyticsMortgageScheduleResult"),
        ("mortgage-payment-set", "setBudgetAnalyticsMortgagePayment", "BudgetAnalyticsMortgagePaymentSetRequest", "BudgetAnalyticsMortgagePaymentResult"),
        ("month-settled", "settleBudgetAnalyticsMonth", "BudgetAnalyticsMonthSettledRequest", "BudgetAnalyticsMonthSettledResult"),
        ("inbox-mark", "markBudgetAnalyticsInbox", "BudgetAnalyticsInboxMarkRequest", "BudgetAnalyticsInboxMarkResult"),
    )
    for path, operation, request, model in writes:
        paths[prefix + path] = {"post": {"operationId": operation, "summary": "Save an owner-private local classification",
            "description": _ANALYTICS_EDIT_ACCESS
                           + " Version and source fingerprints prevent stale changes. No bank request is made.",
            "parameters": [{
                "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
                "description": "Negotiate the analytics contract." + _ANALYTICS_EDIT_VERSION_NOTE,
                "schema": {"type": "string", "pattern": r"^0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$"},
            }],
            "requestBody": {"required": True, "content": {_APP_JSON: {"schema": _ref(request)}}},
            "responses": _analytics_responses(model)}}
    paths[prefix + "annotation"]["post"]["parameters"][0]["description"] += (
        f" budget_period, the month that an income counts towards, requires {INCOME_MONTH_VERSION_LABEL}.")
    paths[prefix + "month-settled"]["post"]["parameters"][0]["description"] += (
        f" expected_settled, the settled mark that the person saw, requires {MONTH_SETTLED_EXPECTED_VERSION_LABEL}.")
    paths[prefix + "mortgage-save"]["post"]["parameters"] = [{
        **mortgage_contract_version,
        "description": mortgage_contract_version["description"] + _ANALYTICS_EDIT_VERSION_NOTE,
    }]
    batch_overrides = {
        "rule-batch-preview": (
            "Preview up to 100 owner-private rules against one snapshot",
            _ANALYTICS_EDIT_ACCESS + " All-or-nothing: every candidate is validated before a preview row is stored, and one snapshot digest fences the "
            "whole batch (1..100 rules). affected_count is the combined change, not a sum of single-rule previews. "
            "No bank request is made.",
        ),
        "rule-batch-save": (
            "Save a batch rule preview atomically",
            _ANALYTICS_EDIT_ACCESS + " Applies every rule in the batch preview or none: one digest check, per-rule expected_version checks, and the per-owner rule cap (MAX_RULES = 5000) are "
            "evaluated before any rule row changes. Replaying a saved batch returns changed=false. A single-rule "
            "preview id is rejected. No bank request is made.",
        ),
    }
    for path, (summary, description) in batch_overrides.items():
        paths[prefix + path]["post"].update(summary=summary, description=description)
    paths[prefix + "inbox-mark"]["post"]["parameters"] = [{
        "name": "X-Hestia-Contract-Version", "in": "header", "required": False,
        "description": "Negotiate owner-private appointment_slot and appointment_attention inbox mark keys "
                       "starting at 0.58.0.",
        "schema": {"type": "string", "pattern": r"^0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$"},
    }]
    paths[prefix + "inbox-mark"]["post"]["summary"] = "Mark or unmark owner-private inbox alerts (atomic anti-ABA CAS)"
    paths[prefix + "inbox-mark"]["post"]["description"] = (
        "Requires the exact admin owner, browser cookie and configured HTTPS Origin. Atomically marks or unmarks "
        "1..100 deduplicated alert keys under anti-ABA reads_version CAS (409 budget_analytics_conflict if stale; "
        "409 budget_analytics_source_changed if any unmarked key is inactive on read=true; 413 budget_analytics_limit "
        "at the 500-marker cap on create only). No bank request is made."
    )
    paths[prefix + "transactions-by-keys"] = {"post": {
        "operationId": "listBudgetAnalyticsTransactionsByKeys",
        "summary": "Read owner-private transactions matching exact row keys (pure read-only)",
        "description": "Requires the exact admin owner, browser cookie and configured HTTPS Origin. "
                       "Returns the same paginated BudgetAnalyticsTransactions shape as GET transactions for "
                       "1..500 exact <account_id>/<entry_reference> keys in the JSON body (<= 1 MiB) regardless of "
                       "period, preventing oversized GET query strings and key leakage in access logs. "
                       "Makes no bank requests and no database writes.",
        "parameters": [tx_contract_version],
        "requestBody": {"required": True, "content": {_APP_JSON: {"schema": _ref("BudgetAnalyticsTransactionsByKeysRequest")}}},
        "responses": _analytics_responses("BudgetAnalyticsTransactions"),
    }}
    for path, operation, request, target in (
        ("quarantine-dismiss", "dismissBudgetAnalyticsQuarantineItem", "BudgetAnalyticsQuarantineImportKey",
         "one unresolved offline import item"),
        ("quarantine-dismiss-batch", "dismissBudgetAnalyticsQuarantineBatch", "BudgetAnalyticsQuarantineBatchRequest",
         "all unresolved offline import items from one batch"),
    ):
        paths[prefix + path] = {"post": {
            "operationId": operation,
            "summary": "Dismiss " + target,
            "description": _ANALYTICS_EDIT_ACCESS
                           + " Records an audit event when rows are removed. A repeat on the same owned batch returns a "
                           "dismissed_count of zero. The original import report remains available to the operator.",
            "parameters": [{
                **quarantine_contract_version, "required": True,
                "description": "Requires contract 0.63.0 or later. Earlier versions and an omitted header receive 404."
                               " A delegate's browser must send 0.95.0 or later.",
            }],
            "requestBody": {"required": True, "content": {_APP_JSON: {"schema": _ref(request)}}},
            "responses": _analytics_responses("BudgetAnalyticsQuarantineDismissResult"),
        }}
    return paths


def _analytics_responses(model):
    responses = _budget_responses(model)
    responses["409"]["description"] = "Version, financial source, reserved transfer leg, preview or cursor changed; reload and review."
    responses["413"] = {"description": "Explicit analytics processing or owner configuration limit; no partial totals.",
                        "content": {_APP_JSON: {"schema": _ref("BudgetError")}}}
    return responses


def _consent_paths():
    paths = {}
    prefix = "/api/budget/consent/"
    operations = (
        ("pending", "get", "getBudgetConsentPending", None, "BudgetConsentPending"),
        ("status", "get", "getBudgetConsents", None, "BudgetConsents"),
        ("renewal-reminders", "get", "getBudgetConsentRenewalReminders", None, "BudgetConsentRenewalReminders"),
        ("reconcile", "get", "getBudgetConsentReconcile", None, "BudgetConsentReconcile"),
        ("start", "post", "startBudgetConsent", "BudgetConsentStartRequest", "BudgetConsentStarted"),
        ("complete", "post", "completeBudgetConsent", "BudgetConsentFlowRequest", "BudgetConsentCompleted"),
        ("cancel", "post", "cancelBudgetConsent", "BudgetConsentFlowRequest", "BudgetConsentCanceled"),
    )
    for name, method, operation, request, response in operations:
        responses = _budget_responses(response)
        if name == "complete":
            responses["202"] = {"description": "Known candidate awaits verification/adoption, or exchange is uncertain. "
                "Repeating complete never repeats POST /sessions. No acquisition quota is reset.",
                "content": {_APP_JSON: {"schema": _ref(response)}}}
        if name in ("renewal-reminders", "reconcile"):
            responses["413"] = {"description": "Owner consent evaluation cap exceeded; no partial results returned.",
                                "content": {_APP_JSON: {"schema": _ref("BudgetError")}}}
        responses["429"] = {"description": "Durable consent throttle or provider cooldown; no automatic new consent.",
                             "content": {_APP_JSON: {"schema": _ref("BudgetError")}}}
        entry = {"operationId": operation, "summary": "Browser-bound bank consent: " + name,
                 "description": "Default-off. Requires the SQLite admin owner and signed browser cookie; mutations "
                     "also require exact Origin and JSON. Each flow has a Secure HttpOnly SameSite=Lax binding cookie. "
                     "Owner reads and cancel never contact a bank. Start uses GET /aspsps and POST /auth; complete "
                     "claims one POST /sessions before delivery, verifies GET /sessions and adopts under version fences. "
                     "Configured accounts, selections, history, pauses and acquisition debits are preserved.",
                 "responses": responses}
        if request:
            entry["requestBody"] = {"required": True, "content": {_APP_JSON: {"schema": _ref(request)}}}
        paths[prefix + name] = {method: entry}
    paths["/api/budget/enable-banking/callback"] = {"get": {
        "operationId": "stageBudgetConsentCallback", "summary": "Stage a browser-bound one-time bank code",
        "description": "Public exact GET only; state plus the matching per-flow HttpOnly cookie are mandatory. "
            "No provider request, adoption or account selection occurs. The code is kept in a private short-lived file. "
            "The fixed clean completion page restores the Strict Hestia session for an owner-only POST.",
        "parameters": [_budget_query("state", required=True), _budget_query("code"), _budget_query("error"),
                       _budget_query("error_description")],
        "responses": {"303": {"description": "Success and failure both redirect to /budget/connect/complete "
            "without query or fragment. Failure bodies contain only a fixed safe error code; an invalid "
            "or foreign browser never consumes another browser's flow."}}}}
    return paths


def _refresh_operation():
    responses = _budget_responses("BudgetRefreshAccepted")
    accepted = responses.pop("200")
    accepted["description"] = ("job queued, coalesced with the active job for the same target, or the stored "
                               "job for a repeated idempotency key; no bank request is made by this call")
    responses["202"] = accepted
    responses["409"] = {"description": "budget_version_conflict, budget_idempotency_conflict, "
                                       "budget_refresh_in_progress, budget_connection_paused or SQLite users required",
                        "content": {_APP_JSON: {"schema": {"anyOf": [_ref("BudgetError"), _ref("BudgetConflict")]}}}}
    responses["503"]["description"] = "budget_refresh_unavailable (executor disabled or queue full) or configuration unavailable"
    key = {"name": "Idempotency-Key", "in": "header", "required": True,
           "schema": {"type": "string", "pattern": "^[A-Za-z0-9_-]{16,128}$"},
           "description": "Owner-scoped; repeating it with the same target returns the same job."}
    return {"operationId": "requestBudgetRefresh", "summary": "Queue one owner refresh under existing quotas",
            "description": "Requires the exact admin owner and a same-origin browser session; bearer-only requests are "
                           "rejected. One queued/running job per connection: the same canonical target coalesces, a "
                           "different one returns 409. Never bypasses persisted debits, cadence or Retry-After.",
            "parameters": [key],
            "requestBody": {"required": True, "content": {_APP_JSON: {"schema": _ref("BudgetRefreshRequest")}}},
            "responses": responses}


def _schema_refs(node) -> "set[str]":
    """Every ``#/components/schemas/<name>`` referenced anywhere under ``node``."""
    found = set()
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            found.add(ref.rsplit("/", 1)[1])
        for value in node.values():
            found |= _schema_refs(value)
    elif isinstance(node, list):
        for value in node:
            found |= _schema_refs(value)
    return found


def _ref_closure(schemas: dict, roots: "set[str]") -> "set[str]":
    """``roots`` plus every component schema transitively referenced from them."""
    seen, queue = set(), list(roots)
    while queue:
        name = queue.pop()
        if name in seen or name not in schemas:
            continue
        seen.add(name)
        queue.extend(_schema_refs(schemas[name]))
    return seen


def _drop_strictness(node) -> None:
    """Recursively remove ``additionalProperties: false`` (typed maps like string→string are kept)."""
    if isinstance(node, dict):
        if node.get("additionalProperties") is False:
            del node["additionalProperties"]
        for value in node.values():
            _drop_strictness(value)
    elif isinstance(node, list):
        for value in node:
            _drop_strictness(value)


def _make_responses_tolerant(doc: dict) -> None:
    """Make every RESPONSE schema a tolerant reader: strip ``additionalProperties: false`` from each
    component schema except the request-ONLY ones (request DTOs keep it — it documents the server's
    unknown-field 400). Why: a pinned native client (Vesta) code-generates STRICT decoders from
    ``additionalProperties: false``, so adding a field to a response would crash it — exactly the
    #122 incident. Tolerant response schemas make additive changes safe for every future client
    build. Schemas shared by requests and responses (the Rule components) go tolerant too — the
    reader side must win; the server still rejects unknown request fields at runtime. The Python
    models stay ``extra="forbid"`` so the binding/drift tests keep catching undescribed backend
    fields — strictness moves out of the ARTIFACT, not out of the gate."""
    schemas = doc["components"]["schemas"]
    request_roots, response_roots = set(), set()
    for ops in doc["paths"].values():
        for op in ops.values():
            request_roots |= _schema_refs(op.get("requestBody", {}))
            response_roots |= _schema_refs(op.get("responses", {}))
    request_only = _ref_closure(schemas, request_roots) - _ref_closure(schemas, response_roots)
    for name, schema in schemas.items():
        if name not in request_only:
            _drop_strictness(schema)
    for ops in doc["paths"].values():                  # inline (non-$ref) response schemas, if any
        for op in ops.values():
            _drop_strictness(op.get("responses", {}))


def write_openapi(path: Path = OPENAPI_PATH) -> None:
    """Write the OpenAPI document to ``path`` (sorted keys + trailing newline → a stable git diff)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(build_openapi(), indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":  # pragma: no cover
    write_openapi()
    print(f"wrote {OPENAPI_PATH}")
