"""Read-only tool catalog for the remote MCP connector.

A tool is listed and callable only while its OAuth scope is granted AND the grant's user holds
its permission now (same rules as the matching HTTP route). Budget tools reuse the analytics read
path (:func:`hestia.budget.analytics_api._read`) with an MCP-bound ingress credential, so the
#410/#413 in-transaction checks (token, grant, client and user liveness, owner binding, live
permissions intersected with the scope ceiling) hold for every response.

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

from . import authz, mcp_oauth, store_sql
from .alarm import PERMISSION_VIEW as ALARM_VIEW
from .budget import analytics_api, api as budget_api, ingress_credential
from .budget.analytics_core import AnalyticsError
from .budget.views import BudgetAccessDenied

log = logging.getLogger("hestia.mcp_tools")

BUDGET_VIEW = "budget.view"
MAX_STRING = 4096
MAX_RESULT_BYTES = 1024 * 1024
_UNCLIPPED_KEYS = frozenset({"cursor", "next_cursor"})
_MAX_SAFE_INTEGER = 2**53 - 1
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
ERROR_CODES = ("invalid_arguments", "insufficient_scope", "forbidden", "unauthorized", "not_found",
               "too_large", "unavailable", "internal_error")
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
}
_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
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

    def descriptor(self) -> dict:
        schemes = [{"type": "oauth2", "scopes": [self.scope]}]
        return {
            "name": self.name, "title": self.title, "description": self.description,
            "inputSchema": {"type": "object", "properties": self.properties, "required": list(self.required),
                            "additionalProperties": False},
            "annotations": {"title": self.title, **_ANNOTATIONS},
            "securitySchemes": schemes,
            "_meta": {"securitySchemes": schemes},
        }


def _budget_tool(name, title, description, operation, properties, *, required=(), integers=()):
    return Tool(name=name, title=title, description=description, scope=mcp_oauth.SCOPE_BUDGET,
                permission=BUDGET_VIEW, properties=properties, required=required, operation=operation,
                integers=frozenset(integers))


TOOLS = {tool.name: tool for tool in (
    _budget_tool("budget_overview", "Budget overview",
                 "Income, expenses and category totals for a month or a year of the household ledger.",
                 "overview", {"period": _PERIOD, "currency": _CURRENCY}, required=("period",)),
    _budget_tool("budget_month", "Month budget",
                 "The month budget dashboard: planned versus actual spending, pace and remaining amounts.",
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
    Tool(name="alarm_status", title="Away-alarm status",
         description="The away-alarm mode, whether it is effectively armed, household presence and the last event.",
         scope=mcp_oauth.SCOPE_HOME, permission=ALARM_VIEW, properties={}),
)}


def permissions_in(session, username) -> frozenset:
    """Which tool permissions ``username`` holds in ``session``, by the same rules as the HTTP routes."""
    from . import web

    if authz.policy_phase(session) == authz.POLICY_PHASE_LEGACY:
        admin = authz.project_legacy_role(session, username) == web._ADMIN
        return frozenset({BUDGET_VIEW, ALARM_VIEW}) if admin else frozenset()
    return frozenset(pid for pid in (BUDGET_VIEW, ALARM_VIEW) if web._catalog_allows(session, username, pid))


def live_permissions(username) -> frozenset:
    """Which tool permissions ``username`` holds right now."""
    with store_sql.authorization_snapshot() as session:
        return permissions_in(session, username)


def budget_available() -> bool:
    return (analytics_api.enabled() and os.environ.get("HESTIA_BUDGET_HTTP_ENABLED") == "1"
            and os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite")


def visible(access, permissions) -> list:
    return [tool for tool in TOOLS.values()
            if tool.scope in access.scopes and tool.permission in permissions
            and (tool.operation is None or budget_available())]


def _valid(schema, value) -> bool:
    if schema["type"] == "integer":
        return type(value) is int and schema["minimum"] <= value <= schema["maximum"]
    if not isinstance(value, str):
        return False
    if "enum" in schema:
        return value in schema["enum"]
    if "pattern" in schema:
        return re.fullmatch(schema["pattern"].strip("^$"), value, re.ASCII) is not None
    return schema["minLength"] <= len(value) <= schema["maxLength"]


def _integer(value):
    """An integral float (5.0, which JSON Schema counts as an integer) as an int; anything else unchanged.

    A float beyond 2**53 - 1 may already have been rounded, so it stays a float and is refused."""
    if type(value) is float and value.is_integer() and abs(value) <= _MAX_SAFE_INTEGER:
        return int(value)
    return value


def arguments(tool, args) -> "list | None":
    """Validate tool arguments against the declared schema; ``None`` when invalid."""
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


def error_result(code, *, scope=None) -> dict:
    payload = {"error": {"code": code, "message": _MESSAGES[code]}}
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


def _credential(access, owner=None) -> ingress_credential.IngressCredential:
    return ingress_credential.IngressCredential(
        username=access.username, generation=None, owner=owner, mcp_grant_id=access.grant_id,
        mcp_token_hash=access.token_hash, mcp_ceiling=mcp_oauth.scope_ceiling(access.scopes))


def _budget_owner(username) -> str:
    with store_sql.authorization_snapshot() as session:
        if authz.policy_phase(session) == authz.POLICY_PHASE_LEGACY:
            return username
        return authz.resolve_budget_target(session, username) or username


def _read_budget(access, operation, pairs, secret):
    query = analytics_api.query_values(operation, pairs)
    owner = _budget_owner(access.username)
    with ingress_credential.bound(_credential(access, owner)):
        result = analytics_api._read(owner, operation, query, secret, actor=access.username)
    return json.loads(result) if isinstance(result, (bytes, bytearray)) else result


def _alarm_status(access, engine) -> dict:
    """The side-effect-free alarm projection, with the token liveness and ``alarm.view`` checked in
    the same read snapshot that serves it."""
    def check(session):
        authz.require_supported_policy_phase(session)
        ingress_credential.verify_ingress_credential(session, _credential(access))
        if ALARM_VIEW not in permissions_in(session, access.username):
            raise BudgetAccessDenied(403)

    return engine.status_projection(check)


def _failure_code(exc) -> str:
    if isinstance(exc, AnalyticsError):
        status = exc.status
    else:
        status = budget_api._failure(exc, "mcp").status
    return _STATUS_CODES.get(status, "unavailable")


async def call(access, name, args, *, secret, alarm_engine) -> dict:
    """Run one tool for a verified access grant and return the MCP ``CallToolResult``.

    ``alarm_engine`` is a zero-argument callable returning the recovered engine, or ``None``.
    """
    tool = TOOLS[name]
    if tool.scope not in access.scopes:
        return error_result("insufficient_scope", scope=tool.scope)
    pairs = arguments(tool, args)
    if pairs is None:
        return error_result("invalid_arguments")
    try:
        if tool.permission not in await asyncio.to_thread(live_permissions, access.username):
            return error_result("forbidden")
        if tool.operation is None:
            engine = alarm_engine()
            if engine is None:
                return error_result("unavailable")
            payload = await asyncio.to_thread(_alarm_status, access, engine)
        elif not budget_available():
            return error_result("unavailable")
        else:
            payload = await asyncio.to_thread(_read_budget, access, tool.operation, pairs, budget_api._secret(secret))
    except Exception as exc:  # every failure maps onto the closed vocabulary
        return error_result(_failure_code(exc))
    return success_result(payload)
