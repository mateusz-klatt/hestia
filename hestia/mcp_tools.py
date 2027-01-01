"""Tool catalog for the remote MCP connector: read-only, except ``receipt_add``, ``automation_update`` and the two
in :mod:`hestia.mcp_control`.

A tool is listed and callable only while its OAuth scope is granted AND the grant's user holds
its permission now (same rules as the matching HTTP route). Budget tools reuse the analytics read
path (:func:`hestia.budget.analytics_api._read`) with an MCP-bound ingress credential, so the
#410/#413 in-transaction checks (token, grant, client and user liveness, owner binding, live
permissions intersected with the scope ceiling) hold for every response.

``receipt_add`` only saves a draft (:meth:`BudgetReceiptStore.add_draft`), with the same checks inside
its write transaction. The tools for devices and home automations run in :mod:`hestia.mcp_devices` and
:mod:`hestia.mcp_automations`, with checks of their own.

Results are sanitised (control characters stripped, long strings clipped) and size-capped. Errors
use a closed vocabulary (:data:`ERROR_CODES`).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
import os
import re

from pydantic import ValidationError

from . import api_contract, authz, mcp_automations, mcp_control, mcp_devices, mcp_oauth, store_sql
from .alarm import PERMISSION_VIEW as ALARM_VIEW
from .budget import (analytics_api, api as budget_api, cashflow as cashflow_mod, ingress_credential, receipt_api,
                     receipt_mcp, sync_status)
from .budget.analytics_core import AnalyticsError, compare_money, negate_money, sum_money
from .budget.delegated_audit import record_delegated_read
from .budget.receipt_parser import (DRAFT_PLACEHOLDER_ID, LINE_KINDS, MAX_LINE_NAME_LEN, MAX_RECEIPT_LINES,
                                    MAX_SHOP_NAME_LEN, PAYMENT_METHODS, PTU_CODES, RECEIPT_KINDS, ReceiptError,
                                    SubmissionRefusedError, valid_nip)
from .budget.views import BudgetAccessDenied

log = logging.getLogger("hestia.mcp_tools")

BUDGET_VIEW = "budget.view"
RECEIPTS_VIEW = "budget.receipts.view"
RECEIPTS_ADD = "budget.receipts.add"
MAX_STRING = 4096
MAX_RESULT_BYTES = 1024 * 1024
_UNCLIPPED_KEYS = frozenset({"cursor", "next_cursor"})
_MAX_SAFE_INTEGER = 2**53 - 1
# Lone surrogates too: neither SQLite nor UTF-8 can hold one.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")
ERROR_CODES = ("invalid_arguments", "insufficient_scope", "forbidden", "unauthorized", "not_found",
               "too_large", "unavailable", "internal_error", "invalid_nip", "invalid_amount", "possible_duplicate",
               "idempotency_key_reused", "idempotency_key_required", "too_many_drafts", "too_many_receipts",
               *mcp_automations.MESSAGES, *mcp_control.MESSAGES)
_STATUS_CODES = {400: "invalid_arguments", 401: "unauthorized", 403: "forbidden", 404: "not_found",
                 413: "too_large", 500: "internal_error"}
_MESSAGES = {
    "invalid_arguments": "The arguments are invalid for this tool.",
    "insufficient_scope": "This connection was not granted the scope this tool needs.",
    "forbidden": "Your account does not currently have permission for this tool.",
    "unauthorized": "The connection is no longer authorized. Reconnect the connector.",
    "not_found": "Nothing was found for these arguments.",
    "too_large": "The result is too large. Narrow the period or lower the limit.",
    "unavailable": "This data is unavailable right now.",
    "internal_error": "The tool failed unexpectedly.",
    "invalid_nip": "The NIP fails its checksum. Read it again, or leave it out.",
    "invalid_amount": ("An amount is invalid: the total must be above zero, and each line's net total must be its "
                       "gross total minus its discount. Read the receipt again."),
    "possible_duplicate": ("This exact receipt was already submitted here in the last 7 days. Nothing was saved. If you "
                           "were retrying, stop. Otherwise ask the user, and only if it is a second identical "
                           "purchase, repeat the call with allow_duplicate set to true and a new idempotency_key."),
    "idempotency_key_required": ("allow_duplicate needs an idempotency_key. Nothing was saved. Repeat the call with a "
                                 "new key."),
    "idempotency_key_reused": ("This idempotency_key was already used for a different receipt. Nothing was saved. Use "
                               "a new key for a new receipt."),
    "too_many_drafts": "Too many receipt drafts are waiting. Ask the user to confirm or delete some in Hestia first.",
    "too_many_receipts": "Too many receipts were submitted here in the last 7 days. Try again later.",
    **mcp_automations.MESSAGES,
    **mcp_control.MESSAGES,
}
_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
# Additive. Not marked idempotent, because repeats are recognized for 7 days only.
_WRITE_ANNOTATIONS = {**_ANNOTATIONS, "readOnlyHint": False, "idempotentHint": False}
_PERIOD = {"type": "string", "pattern": r"^[0-9]{4}(-[0-9]{2})?$",
           "description": "A month (YYYY-MM) or a whole year (YYYY)."}
_MONTH = {"type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}$",
          "description": "The month (YYYY-MM). Defaults to the current month."}
_CURRENCY = {"type": "string", "pattern": r"^[A-Z]{3}$",
             "description": "Only this ISO 4217 currency (for example EUR)."}


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    scope: str
    permission: str
    properties: dict
    required: tuple = ()
    operation: str | None = None
    integers: frozenset = field(default_factory=frozenset)
    writes: bool = False
    parser: object = None
    annotations: dict | None = None
    run: object = None  # async (access, tool, args, rt) -> result: does every check itself, the scope too

    def descriptor(self) -> dict:
        schemes = [{"type": "oauth2", "scopes": [self.scope]}]
        return {
            "name": self.name, "title": self.title, "description": self.description,
            "inputSchema": {"type": "object", "properties": self.properties, "required": list(self.required),
                            "additionalProperties": False},
            "annotations": {"title": self.title,
                            **(self.annotations or (_WRITE_ANNOTATIONS if self.writes else _ANNOTATIONS))},
            "securitySchemes": schemes,
            "_meta": {"securitySchemes": schemes},
        }


def _budget_tool(name, title, description, operation, properties, *, required=(), integers=(), parser=None):
    return Tool(name=name, title=title, description=description, scope=mcp_oauth.SCOPE_BUDGET,
                permission=BUDGET_VIEW, properties=properties, required=required, operation=operation,
                integers=frozenset(integers), parser=parser)


def _cashflow_arguments(args) -> dict | None:
    try:
        return cashflow_mod.parse_cashflow_arguments(args)
    except cashflow_mod.CashflowInputError:
        return None


_AMOUNT = {"type": "string", "pattern": r"^-?[0-9]+(\.[0-9]+)?$"}
_RECEIPT_LINE = {
    "type": "object", "additionalProperties": False, "required": ["raw_name", "net_line_total"],
    "properties": {
        "raw_name": {"type": "string", "minLength": 1, "maxLength": MAX_LINE_NAME_LEN,
                     "description": "The item name as printed."},
        "net_line_total": {**_AMOUNT, "description": "What this line adds to the total, after its discount."},
        "line_kind": {"type": "string", "enum": sorted(LINE_KINDS),
                      "description": "Default item. deposit: a packaging deposit. basket_discount: a discount on "
                                     "the whole receipt, as a negative amount."},
        "quantity": {**_AMOUNT, "description": "Default 1."},
        "raw_unit": {"type": "string", "maxLength": 16, "description": "For example szt or kg."},
        "unit_price_raw": {**_AMOUNT, "description": "The price of one unit."},
        "gross_line_total": {**_AMOUNT, "description": "The line total before its discount. Required with one."},
        "discount_amount": {**_AMOUNT, "description": "This line's discount as a positive amount. Default 0."},
        "ptu_code": {"type": "string", "enum": sorted(PTU_CODES), "description": "The Polish VAT letter."},
    },
}
_RECEIPT = {
    "raw_shop_name": {"type": "string", "maxLength": MAX_SHOP_NAME_LEN, "description": "The seller's name as printed."},
    "raw_nip": {"type": "string", "pattern": r"^[0-9]{10}$",
                "description": "The seller's (not the buyer's) Polish tax number, digits only."},
    "receipt_kind": {"type": "string", "enum": sorted(RECEIPT_KINDS), "description": "Default purchase."},
    "receipt_date": {"type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                     "description": "The date of sale (YYYY-MM-DD)."},
    "receipt_time": {"type": "string", "pattern": r"^([01][0-9]|2[0-3]):[0-5][0-9]$", "description": "HH:MM."},
    "total_amount": {**_AMOUNT, "description": "The total to pay, above zero (also for a refund), for example 12.50."},
    "currency": {"type": "string", "pattern": r"^[A-Z]{3}$", "description": "The ISO 4217 currency, for example PLN."},
    "payment_method": {"type": "string", "enum": sorted(PAYMENT_METHODS), "description": "Default unknown."},
    "lines": {"type": "array", "maxItems": MAX_RECEIPT_LINES, "items": _RECEIPT_LINE,
              "description": "Every line of the receipt, in order."},
    "allow_duplicate": {"type": "boolean", "description": "Save even though this exact receipt was submitted in the last "
                                                          "7 days. Only when the user confirmed it. Requires an "
                                                          "idempotency_key."},
    "idempotency_key": {"type": "string", "pattern": r"^[A-Za-z0-9._:-]{1,128}$",
                        "description": "A new random id for each receipt. Send the same one again only to retry that "
                                       "same call: the first result is returned and nothing is saved twice."},
}
_IDEMPOTENCY_KEY = re.compile(_RECEIPT["idempotency_key"]["pattern"].strip("^$"), re.ASCII)
_LINE_DEFAULTS = {"line_kind": "item", "quantity": "1", "raw_unit": None, "unit_price_raw": None,
                  "discount_amount": "0", "ptu_code": None}
_RECEIPT_DEFAULTS = {"receipt_kind": "purchase", "receipt_time": None, "payment_method": "unknown", "lines": []}
_SYNC_STATUS = "bank_sync_status"
_CASHFLOW_SCENARIO = {
    "type": "object", "additionalProperties": False,
    "required": ["label", "direction", "date", "amount"],
    "properties": {
        "label": {"type": "string", "minLength": 1, "maxLength": cashflow_mod.MAX_SCENARIO_LABEL,
                  "description": "Short label for the planned or verified cashflow item."},
        "direction": {"type": "string", "enum": ["inflow", "outflow"],
                      "description": "Whether the scenario adds to or subtracts from available cash."},
        "date": {"type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                 "description": "Expected calendar date (YYYY-MM-DD) within the projection horizon."},
        "amount": {"type": "string", "pattern": r"^[0-9]+(\.[0-9]+)?$",
                   "description": "Positive decimal amount in the projection currency (for example 250.00)."},
        "status": {"type": "string", "enum": ["planned", "verified"],
                   "description": "Default planned. Use verified only for user-confirmed items not yet booked."},
    },
}

TOOLS = {tool.name: tool for tool in (
    _budget_tool("budget_overview", "Budget overview",
                 "Income, expenses and category totals for a month or a year of the household ledger.",
                 "overview", {"period": _PERIOD, "currency": _CURRENCY}, required=("period",)),
    _budget_tool("budget_month", "Month budget",
                 "The month budget: planned versus actual spending and what remains. For the current month, forecast "
                 "shows how the month will end. savings.left_now is available now, at_pace assumes no more income, "
                 "and in_budget is the lowest expected balance on lowest_on with dated income and capped spending. "
                 "Positive spare can go to savings. Negative spare is the projected shortfall. month_result is what an "
                 "ended month left over or was missing: the past month you ask for, otherwise the month before. Its "
                 "move is the suggested transfer, and amount_now is the part that has to be moved now. savings.spare "
                 "already counts that money, so don't add the two. savings_transfers is what went to and from savings. "
                 "savings_runway.months says for how many months the savings accounts pay for the average spending of "
                 "the last three complete months if no income came in at all; it is a ratio, not a forecast. "
                 "income_suggestions lists incomes that may belong to the next or previous month; only a person "
                 "decides this in Hestia, and this tool changes nothing. Hestia never moves money.",
                 "monthly-budget", {"period": _MONTH, "currency": _CURRENCY}),
    _budget_tool("budget_transactions", "Budget transactions",
                 "Categorised bank transactions for a period, newest first, with an optional text search "
                 "and filters. Use next_cursor from the result to fetch the next page.",
                 "transactions", {
                     "period": _PERIOD, "currency": _CURRENCY,
                     "query": {"type": "string", "minLength": 1, "maxLength": 256,
                               "description": "Case-insensitive text to search for."},
                     "category_id": {"type": "string", "minLength": 1, "maxLength": 128,
                                     "description": "A category id, or uncategorised."},
                     "kind": {"type": "string", "enum": ["expense", "income", "refund", "excluded",
                                                         "unclassified_credit", "transfer"]},
                     "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Page size."},
                     "cursor": {"type": "string", "minLength": 1, "maxLength": 8192},
                 }, required=("period",), integers=("limit",)),
    _budget_tool("budget_recurring", "Recurring payments",
                 "Detected recurring payments and income (subscriptions, bills, salaries) with their cadence.",
                 "recurring", {"currency": _CURRENCY}),
    _budget_tool("budget_forecast", "Budget forecast",
                 "Expected commitments for the next months: recurring payments, instalments and mortgages.",
                 "forecast", {"months": {"type": "integer", "minimum": 1, "maximum": 12,
                                         "description": "Horizon in months (default 3)."},
                              "currency": _CURRENCY}, integers=("months",)),
    _budget_tool("budget_accounts", "Money on accounts",
                 "What is available on each bank account now, what is owed on credit cards, the totals, and the income "
                 "that came in on each account. holder says whose account it is, if the owner has set it: a person or "
                 "joint. holders has the totals for each of them. Balances are as of fetched_at (Unix seconds), because the bank is read "
                 "at most twice a day. Purchases the bank has not settled yet already lower the available amount, but "
                 "are not among the transactions. in_transit lists transfers that left one account and haven't reached "
                 "the other one yet. Those with counted are part of after_cards and left_now, not of current.",
                 analytics_api._MONEY_OP, {}),
    _budget_tool("budget_cashflow_projection", "Daily cashflow projection",
                 "Projected daily available cash balance in one currency over 1..90 days (default 30), combining "
                 "open current-account available balances (savings kept separate; pending holds never deducted twice), "
                 "scheduled and recurring commitments, expected inflows (excluding internal transfers and income "
                 "already booked into available), freshness/completeness flags, shortfall dates, and optional "
                 "non-guaranteed planned or verified scenarios.",
                 analytics_api._CASHFLOW_PROJECTION_OP, {
                     "currency": _CURRENCY,
                     "horizon_days": {"type": "integer", "minimum": cashflow_mod.MIN_HORIZON_DAYS,
                                      "maximum": cashflow_mod.MAX_HORIZON_DAYS,
                                      "description": "Projection horizon in calendar days (default 30, max 90)."},
                     "include_credit_card_debt": {
                         "type": "boolean",
                         "description": "Default false. When true, start from current available minus credit-card debt.",
                     },
                     "include_category_baselines": {
                         "type": "boolean",
                         "description": "Default false. When true, include variable category baseline estimates.",
                     },
                     "scenarios": {
                         "type": "array", "maxItems": cashflow_mod.MAX_SCENARIOS, "items": _CASHFLOW_SCENARIO,
                         "description": "Optional planned or verified hypothetical items in the projection currency.",
                     },
                 }, parser=_cashflow_arguments),
    _budget_tool("budget_loans", "Loans and mortgages",
                 "Configured loan and mortgage schedules, reminder statuses, upcoming instalments, matched bank "
                 "instalments, linked loan insurance series, and unlinked recurring loan or insurance debits. "
                 "Remaining loan principal balances are unavailable via PSD2 (principal_balance_available is false).",
                 analytics_api._LOANS_OP, {
                     "months": {"type": "integer", "minimum": 1, "maximum": 12,
                                "description": "Upcoming instalment horizon in months (default 3)."},
                     "currency": _CURRENCY,
                 }, integers=("months",)),
    Tool(name=_SYNC_STATUS, title="Bank sync status",
         description=("When each bank connection and account was last read, what is stale, which days the stored "
                      "transactions cover, and which bank consents must be renewed. The state deferred is no problem: "
                      "the next read isn't due yet. Only the owner of the ledger sees errors; for anyone else their "
                      "counts are null. Whether a total is complete: budget_accounts."),
         scope=mcp_oauth.SCOPE_BUDGET, permission=BUDGET_VIEW, properties={}, operation=_SYNC_STATUS),
    Tool(name="list_receipts", title="List receipts",
         description=("Receipts and invoices, newest first: shop, date, total, status, and whether a bank transaction "
                      "is linked. line_count is the number of lines, and difference is their sum minus the total. If "
                      "date_assumed is true, the date couldn't be read: receipt_date is only the day it was added, "
                      "until the user confirms the receipt. Filter them, or search with query. Documents imported from Gmail are not included."),
         scope=mcp_oauth.SCOPE_RECEIPTS_READ, permission=RECEIPTS_VIEW, properties=receipt_mcp.LIST_PROPERTIES,
         operation="receipts/list", integers=("limit",)),
    Tool(name="get_receipt_status", title="Receipt status",
         description=("One receipt or invoice: what list_receipts says about it, and the sum of its lines. A draft the "
                      "user doesn't confirm in Hestia is deleted after 14 days."),
         scope=mcp_oauth.SCOPE_RECEIPTS_READ, permission=RECEIPTS_VIEW, properties=receipt_mcp.STATUS_PROPERTIES,
         required=("receipt_id",), operation="receipts/status"),
    Tool(name="alarm_status", title="Away-alarm status",
         description=("The away-alarm mode, whether it is effectively armed, household presence, the members Auto mode "
                      "does not count and the last event."),
         scope=mcp_oauth.SCOPE_HOME, permission=ALARM_VIEW, properties={}),
    Tool(name="receipt_add", title="Add a receipt",
         description=("Save a receipt or invoice you have read, as a draft the user then confirms in Hestia. Copy "
                      "every value exactly as printed and never guess: leave out what you cannot read. Before you "
                      "send it, check that the line totals add up to the receipt total, and read it again if they "
                      "do not. If the result reports a difference or a warning, show it to the user."),
         scope=mcp_oauth.SCOPE_RECEIPTS, permission=RECEIPTS_ADD, properties=_RECEIPT,
         required=("receipt_date", "total_amount", "currency"), writes=True),
    *mcp_devices.tools(Tool),
    *mcp_control.tools(Tool),
    *mcp_automations.tools(Tool),
)}


_TOOL_PERMISSIONS = frozenset(
    {BUDGET_VIEW, ALARM_VIEW, RECEIPTS_VIEW, RECEIPTS_ADD, mcp_devices.VIEW, mcp_control.CONTROL, mcp_automations.CONFIGURE})


def permissions_in(session, username) -> frozenset:
    """Which tool permissions ``username`` holds in ``session``, by the same rules as the HTTP routes."""
    from . import web

    if authz.policy_phase(session) == authz.POLICY_PHASE_LEGACY:
        admin = authz.project_legacy_role(session, username) == web._ADMIN
        return _TOOL_PERMISSIONS if admin else frozenset()
    return frozenset(pid for pid in _TOOL_PERMISSIONS if web._catalog_allows(session, username, pid))


def live_permissions(username) -> frozenset:
    """Which tool permissions ``username`` holds right now."""
    with store_sql.authorization_snapshot() as session:
        return permissions_in(session, username)


def budget_http_available() -> bool:
    return (os.environ.get("HESTIA_BUDGET_HTTP_ENABLED") == "1"
            and os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite")


def budget_available() -> bool:
    return analytics_api.enabled() and budget_http_available()


def receipts_available() -> bool:
    return receipt_api.enabled() and budget_http_available()


def _available(tool) -> bool:
    if tool.writes or tool.permission == RECEIPTS_VIEW:
        return receipts_available()
    if tool.operation == _SYNC_STATUS:
        return budget_http_available()
    return tool.operation is None or budget_available()


def visible(access, permissions) -> list:
    return [tool for tool in TOOLS.values()
            if tool.scope in access.scopes and tool.permission in permissions and _available(tool)]


def _valid(schema, value) -> bool:
    if schema["type"] == "integer":
        return type(value) is int and schema["minimum"] <= value <= schema["maximum"]
    if not isinstance(value, str):
        return False
    if "enum" in schema:
        return value in schema["enum"]
    if "pattern" in schema:
        return re.fullmatch(schema["pattern"].strip("^$"), value, re.ASCII) is not None
    return schema["minLength"] <= len(value) <= schema["maxLength"] and _CONTROL.search(value) is None


def _integer(value):
    """An integral float (5.0, which JSON Schema counts as an integer) as an int; anything else unchanged.

    A float beyond 2**53 - 1 may already have been rounded, so it stays a float and is refused."""
    if type(value) is float and value.is_integer() and abs(value) <= _MAX_SAFE_INTEGER:
        return int(value)
    return value


def arguments(tool, args) -> "list | dict | None":
    """Validate tool arguments against the declared schema; ``None`` when invalid."""
    if tool.parser is not None:
        return tool.parser(args)
    if args is None:
        args = {}
    if isinstance(args, dict):
        args = {key: _integer(value) if key in tool.integers else value for key, value in args.items()}
    if (not isinstance(args, dict) or not set(args) <= set(tool.properties) or not set(tool.required) <= set(args)
            or not all(_valid(tool.properties[key], value) for key, value in args.items())):
        return None
    return [(key, str(value) if key in tool.integers else value) for key, value in args.items()]


def sanitize(value, key=None):
    """Strip control characters (keeping tab and newline) and clip long strings, recursively."""
    if isinstance(value, str):
        cleaned = _CONTROL.sub("", value)
        return cleaned if key in _UNCLIPPED_KEYS else cleaned[:MAX_STRING]
    if isinstance(value, dict):
        return {str(name): sanitize(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    return value


def _www_authenticate(scope) -> str:
    metadata = mcp_oauth.public_origin() + "/.well-known/oauth-protected-resource" + mcp_oauth.MCP_PATH
    return f'Bearer error="insufficient_scope", resource_metadata="{metadata}", scope="{scope}"'


def error_result(code, *, scope=None, field=None) -> dict:
    payload = {"error": {"code": code, "message": _MESSAGES[code], **({} if field is None else {"field": field})}}
    result = {"content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload,
              "isError": True}
    if scope is not None:
        result["_meta"] = {"mcp/www_authenticate": [_www_authenticate(scope)]}
    return result


def success_result(payload) -> dict:
    clean = sanitize(payload)
    text = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > MAX_RESULT_BYTES:
        return error_result("too_large")
    return {"content": [{"type": "text", "text": text}], "structuredContent": clean, "isError": False}


def _credential(access, scope, owner=None) -> ingress_credential.IngressCredential:
    return ingress_credential.IngressCredential(
        username=access.username, generation=None, owner=owner, mcp_grant_id=access.grant_id,
        mcp_token_hash=access.token_hash, mcp_ceiling=mcp_oauth.scope_ceiling(access.scopes), mcp_scope=scope)


def _budget_owner(username) -> str:
    with store_sql.authorization_snapshot() as session:
        if authz.policy_phase(session) == authz.POLICY_PHASE_LEGACY:
            return username
        return authz.resolve_budget_target(session, username) or username


# The web asks for the same. Without the expected rent, a mortgage that it covers would count in full until it comes in.
_MONTH_PARTS = {
    "include_expected_rent_pass_through": True,
    "include_forecast": True,
    "include_month_result": True,
    "include_income_suggestions": True,
    "include_in_transit": True,
    "include_left_out": True,
    "include_allowance": True,
    "include_liquidity": True,
    "include_savings_runway": True,
}


def _read_budget(access, scope, operation, pairs, secret):
    owner = _budget_owner(access.username)
    if operation == _SYNC_STATUS:
        with ingress_credential.bound(_credential(access, scope, owner)):
            return sync_status.read_bank_sync_status(budget_api._store(secret), owner, actor=access.username)
    query = pairs if isinstance(pairs, dict) else analytics_api.query_values(operation, pairs)
    month = operation == "monthly-budget"
    if month:
        query = {**query, **_MONTH_PARTS}
    with ingress_credential.bound(_credential(access, scope, owner)):
        result = analytics_api._read(owner, operation, query, secret, actor=access.username)
    result = json.loads(result) if isinstance(result, (bytes, bytearray)) else result
    if month:
        del result["pace"]  # Only for older clients: it can say the opposite of forecast (#561).
    return result


def _read_receipts(access, scope, operation, pairs, secret) -> dict:
    read = {"receipts/list": receipt_mcp.list_receipts, "receipts/status": receipt_mcp.receipt_status}[operation]
    owner = _budget_owner(access.username)
    with ingress_credential.bound(_credential(access, scope, owner)):
        store = receipt_api._store(secret, actor=access.username, store_type=receipt_mcp.AssistantReceiptStore)
        result = read(store, owner, pairs)
        if access.username != owner:
            record_delegated_read(store.sessions, owner=owner, actor=access.username, operation=operation,
                                  now=store._now(), permission=RECEIPTS_VIEW)
        return result


def _alarm_status(access, scope, engine) -> dict:
    """The side-effect-free alarm projection, with the token liveness and ``alarm.view`` checked in
    the same read snapshot that serves it."""
    def check(session):
        authz.require_supported_policy_phase(session)
        ingress_credential.verify_ingress_credential(session, _credential(access, scope))
        if ALARM_VIEW not in permissions_in(session, access.username):
            raise BudgetAccessDenied(403)

    return engine.status_projection(check)


def _given(values):
    """``values`` without its nulls, which assistants send for "not on the receipt"."""
    return {key: value for key, value in values.items() if value is not None}


def receipt_arguments(args) -> "tuple[dict, dict] | None":
    """The receipt and the call options from tool arguments, by the receipt form's own field rules
    (:class:`api_contract.BudgetReceiptConfirmRequest`); ``None`` when invalid."""
    args = _given(args) if isinstance(args, dict) else {}
    lines, key = args.get("lines", []), args.pop("idempotency_key", None)
    options = {"allow_duplicate": args.pop("allow_duplicate", False), "idempotency_key": key}
    if (not set(args) <= set(_RECEIPT) or type(options["allow_duplicate"]) is not bool
            or not (key is None or (isinstance(key, str) and _IDEMPOTENCY_KEY.fullmatch(key)))
            or not isinstance(lines, list) or not all(isinstance(line, dict) for line in lines)):
        return None
    lines = [_given(line) for line in lines]
    lines = [{**_LINE_DEFAULTS, "gross_line_total": line.get("net_line_total"), **line} for line in lines]
    try:
        model = api_contract.BudgetReceiptConfirmRequest.model_validate(
            {**_RECEIPT_DEFAULTS, **args, "lines": lines, "receipt_id": DRAFT_PLACEHOLDER_ID, "expected_version": 1,
             "link": None})
    except ValidationError:
        return None
    return model.model_dump(exclude_unset=True), options


def _add_receipt(access, scope, values, options, secret) -> dict:
    owner = _budget_owner(access.username)
    with ingress_credential.bound(_credential(access, scope, owner)):
        saved = receipt_api._store(secret, actor=access.username).add_draft(
            owner, values, client_id=access.client_id, **options)
    receipt, warnings = saved["values"], []
    lines_total = sum_money([line["net_line_total"] for line in receipt["lines"]])
    difference = sum_money([lines_total, negate_money(receipt["total_amount"])])
    if not receipt["lines"]:
        warnings.append("No lines were given, so nothing could be checked against the total. Add them if you can.")
    elif compare_money(difference, "0") != 0:
        warnings.append("The lines do not add up to the total. Show the user the difference; the receipt cannot be "
                        "confirmed in Hestia until it is corrected there.")
    if not saved["created"]:
        warnings.append("This call was already made with the same idempotency_key; nothing new was saved.")
    return {"receipt_id": saved["receipt_id"], "created": saved["created"], "is_draft": saved["draft"],
            "total_amount": receipt["total_amount"], "currency": receipt["currency"],
            "line_count": len(receipt["lines"]), "lines_total": lines_total, "difference": difference,
            "warnings": warnings,
            "next_step": ("The user reviews and confirms the draft under Receipts in Hestia." if saved["draft"] else
                          "Nothing: this receipt is no longer a draft. It was confirmed or deleted, or it expired.")}


def _receipt_failure_code(exc) -> str:
    if isinstance(exc, SubmissionRefusedError):
        return exc.reason
    return {"budget_receipt_total_mismatch": "invalid_amount", "budget_receipt_quota_exceeded": "too_many_drafts",
            "budget_receipt_not_found": "not_found",
            "budget_receipt_unavailable": "unavailable"}.get(exc.code, "invalid_arguments")


async def _receipt_call(access, scope, args, secret) -> dict:
    parsed = receipt_arguments(args)
    if parsed is None:
        return error_result("invalid_arguments")
    values, options = parsed
    if options["allow_duplicate"] and options["idempotency_key"] is None:
        return error_result("idempotency_key_required")
    if values.get("raw_nip") and not valid_nip(values["raw_nip"]):
        return error_result("invalid_nip")
    return success_result(await asyncio.to_thread(_add_receipt, access, scope, values, options,
                                                  budget_api._secret(secret)))


def _failure_code(exc) -> str:
    if isinstance(exc, ReceiptError):
        return _receipt_failure_code(exc)
    if isinstance(exc, AnalyticsError):
        status = exc.status
    else:
        status = budget_api._failure(exc, "mcp").status
    return _STATUS_CODES.get(status, "unavailable")


async def call(access, name, args, *, secret, alarm_engine, rt) -> dict:
    """Run one tool for a verified access grant and return the MCP ``CallToolResult``.

    ``alarm_engine`` is a zero-argument callable returning the recovered engine, or ``None``. ``rt`` is the runtime.
    """
    tool = TOOLS[name]
    if tool.run is not None:
        return await tool.run(access, tool, args, rt)
    if tool.scope not in access.scopes:
        return error_result("insufficient_scope", scope=tool.scope)
    pairs = None if tool.writes else arguments(tool, args)
    if pairs is None and not tool.writes:
        return error_result("invalid_arguments")
    try:
        if tool.permission not in await asyncio.to_thread(live_permissions, access.username):
            return error_result("forbidden")
        if not _available(tool):
            return error_result("unavailable")
        if tool.writes:
            return await _receipt_call(access, tool.scope, args, secret)
        if tool.operation is None:
            engine = alarm_engine()
            if engine is None:
                return error_result("unavailable")
            payload = await asyncio.to_thread(_alarm_status, access, tool.scope, engine)
        elif tool.permission == RECEIPTS_VIEW:
            payload = await asyncio.to_thread(_read_receipts, access, tool.scope, tool.operation, pairs,
                                              budget_api._secret(secret))
        else:
            payload = await asyncio.to_thread(_read_budget, access, tool.scope, tool.operation, pairs,
                                              budget_api._secret(secret))
    except Exception as exc:  # every failure maps onto the closed vocabulary
        return error_result(_failure_code(exc))
    return success_result(payload)
