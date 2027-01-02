"""Bootstrap web UI — operator browses to ``http://hestia:8927`` and confirms
``name`` / ``room`` / ``type`` for every discovered node.

This is *bootstrap* tooling: the operator runs it once to teach hestia what each
Z-Wave node is, then the confirmed metadata lets hestia (and downstream Home
Assistant) talk about devices by their real names instead of node ids. Phase 3
will graduate proxy mode to standalone once enough nodes are confirmed.

Architecture: aiohttp runs in the same asyncio loop as the proxy/server
runtime, so handlers read ``rt`` directly and every write still goes through
``process_control_op`` / ``_persist``'s ``save_lock``.

Per-field UI saves — the row's name / room / type each have an independent
``[Save]`` (or ``[✓]`` for confirm-type) button. Each posts only its own field
so naming a device never accidentally freezes whatever ``type`` is currently
shown. The confirm button is **disabled** when the classifier hasn't yet
inferred a type, so the operator can't accidentally pin a node to ``unknown``.

Security: the listener defaults to ``127.0.0.1`` (loopback). Non-loopback binds
require ``HESTIA_WEB_ALLOW_REMOTE=1`` — same guard as the control port. The web
UI is unauthenticated; do not expose it.

Run: wired automatically by `hestia.proxy.main()` and `hestia.server.main()`.
Env: ``HESTIA_WEB_HOST`` (default ``127.0.0.1``), ``HESTIA_WEB_PORT``
(default ``8927``), ``HESTIA_WEB_ALLOW_REMOTE=1`` to bypass the loopback guard.
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

from aiohttp import ClientConnectionError, web
from alembic.util import CommandError
from sqlalchemy.exc import SQLAlchemyError

from . import (api_contract, auth, auth_qr, authz, mcp_admin_api, mcp_api, mcp_automations, mcp_oauth, mcp_rpc,
               store_sql)
from .budget import api as budget_api
from .budget import consent_api, consent_context, device_token, ingress_credential, payslip_api
from .budget.config import BudgetConfigError
from .budget.i18n import validate_languages
from .budget.views import BudgetAccessDenied, BudgetUsersBackendRequired
from . import alarm, automations as automations_mod, proxy as _proxy
from .alarm import PATH_ACK as _PATH_ALARM_ACK
from .alarm import PATH_ACK_ALL as _PATH_ALARM_ACK_ALL
from .alarm import PATH_EVENTS as _PATH_ALARM_EVENTS
from .alarm import PATH_MODE as _PATH_ALARM_MODE
from .alarm import PATH_PRESENCE as _PATH_ALARM_PRESENCE
from .alarm import PATH_SETTINGS as _PATH_ALARM_SETTINGS
from .alarm import PATH_STATUS as _PATH_ALARM_STATUS
from .classifier import DeviceType
from .db import AppMeta
from .automations import rule_vocab, spec_version
from .proxy import (INJECT_GAP_SECS, IR_BUTTONS, KLIMA, KLIMA_IR_FILE, _CLOSED_SENTINEL, _LOOPBACK, _audit,
                    _battery_warn_enabled, _has_control_chars, _merged_discovery, _num_env, _truthy_env,
                    active_part, globals_snapshot, process_control_op)
from .registry import KLIMA_KEY, is_inactive, with_marked_channels

log = logging.getLogger("hestia.web")

MAX_BODY = 8192                                      # cap POST body size (bytes)
MAX_RULE_BODY = 65536                                # larger cap for an automation rule
BODY_READ_TIMEOUT = 10                               # seconds; a stalled Content-Length read must not pin the handler
MAX_STRING = 256                                     # cap name / room length (chars)
SSE_IDLE_TIMEOUT = _num_env("HESTIA_SSE_KEEPALIVE", 5.0, 1.0, 3600.0)  # idle→keepalive; also how fast a
#       reloaded-away client's slot is reclaimed (write fails). Clamped ≥1s so a typo can't tight-loop.
SSE_MAX_LIFETIME = float(os.environ.get("HESTIA_SSE_LIFETIME", "3600"))
_SSE_KEEPALIVE = b":keepalive\n\n"
_TYPES = {t.value for t in DeviceType}
_clock = time.monotonic                              # module-level rebindable for tests
_LOGIN_LIMITER_KEY = web.AppKey("login_limiter", auth.LoginLimiter)
_NAME_FIELDS = {"op", "node", "name", "room", "type", "ep"}   # allowlist for /api/name (ep = endpoint label)
_BODY_NOT_OBJECT = "body must be a JSON object"   # shared 4xx message (/api/ir, /api/name, /api/control)
_CONTROL_OPS = {"switch", "level", "cover", "thermostat", "thermostat_power"}
_CONTROL_FIELDS = {
    "switch": {"op", "node", "on", "endpoint"},
    "level": {"op", "node", "value"},
    "cover": {"op", "node", "value"},
    "thermostat": {"op", "node", "celsius"},
    "thermostat_power": {"op", "node", "on"},
}
_SCENE_TARGETS = {
    "lights_off": ("light", False),
    "lights_on": ("light", True),
    "blinds_down": ("blind", False),
    "blinds_up": ("blind", True),
}
# `blinds_set` drives every (non-excluded) blind to an explicit wire position 0-99 (the whole-home
# slider), unlike the on/off extremes above; it carries a `value` and is handled outside _SCENE_TARGETS.
_BLINDS_SET = "blinds_set"
_SCENE_NAMES = (*_SCENE_TARGETS, _BLINDS_SET)
_TEMP_SCALES = {"C", "F", "K"}
_EMPTY_SETTINGS = {"locale": None, "temp_scale": None, "theme": None, "preferred_languages": ["en"]}
_RT_KEY = web.AppKey("rt", object)
_UI_DIST_ENV = "HESTIA_UI_DIST"
_DEFAULT_UI_DIST = Path(__file__).resolve().parent.parent / "ui" / "dist"
_PUBLIC_ICONS = {mcp_oauth.ICON_ICO: "favicon.ico", mcp_oauth.ICON_SVG: "favicon.svg"}
_ICON_TYPES = {mcp_oauth.ICON_ICO: mcp_oauth.ICON_ICO_TYPE, mcp_oauth.ICON_SVG: mcp_oauth.ICON_SVG_TYPE}
_PUBLIC_DOCUMENTS = {
    **_PUBLIC_ICONS,
    "/privacy-policy.html": "privacy-policy.html",
    "/terms-of-service.html": "terms-of-service.html",
    mcp_oauth.CONSENT_PAGE: "index.html",   # the MCP connector consent page (the app shell reads #request)
}
_CONTRACT_HEADER = "X-Hestia-Contract-Version"
_CONTRACT_QUERY = "contract_version"
_CONTRACT_VERSION_RE = re.compile(r"0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\Z")
_CRIB_HUMIDITY_VERSION = (0, 62, 0)
_ALARM_SSE_VERSION = api_contract.ALARM_SSE_VERSION
_CURRENT_CONTRACT_VERSION = tuple(int(part) for part in api_contract.CONTRACT_VERSION.split("."))
_CONTRACT_VERSION_ERROR = "contract_version_invalid"
_CRIB_BATTERY_FIELDS = ("crib_battery_ok",)
_CRIB_EXTRA_GLOBAL_FIELDS = ("crib_humidity", *_CRIB_BATTERY_FIELDS)

# App-level login (#43). OPT-IN: gating is enforced ONLY when HESTIA_SESSION_SECRET is set. With no secret
# auth is OFF and routes stay OPEN (loopback/dev and pre-config deployments are unaffected; the reverse
# proxy's own auth, if any, still applies). When a secret IS set, the middleware gates /api/* on a valid
# session cookie; the app shell + /api/login|logout stay public so the login form can load and submit.
# (A secret is required to sign/verify cookies, so login can never half-work without one.)
_SESSION_SECRET = os.environ.get("HESTIA_SESSION_SECRET", "").encode("utf-8")
_AUTH_ENABLED = bool(_SESSION_SECRET)
_COOKIE_SECURE = _truthy_env(os.environ.get("HESTIA_COOKIE_SECURE"))   # set on the HTTPS (Apache) deployment
_SESSION_COOKIE = "hestia_session"
_USER_KEY = "hestia_user"
_ROLE_KEY = "hestia_role"          # the request's resolved RBAC role (set by the auth middleware)
_SESSION_CONTEXT_KEY = "hestia_session_context"
_now = time.time          # WALL clock for session expiry (must survive restarts, unlike _clock); rebindable for tests


@dataclass(frozen=True)
class ValidatedSessionContext:
    """Validated ingress session metadata passed downstream to browser-sensitive guards."""

    username: str
    role: str
    carrier: str
    version: int
    purpose: "str | None"
    generation: int
    expiry: int
    session_phase: str
    policy_phase: str
    raw_token: str
    jti: "str | None" = None


def _require_safe_web_bind(host: str) -> None:
    """Refuse to expose the unauthenticated web UI beyond loopback unless the
    operator explicitly opted in. Mirrors :func:`hestia.proxy._require_safe_control_bind`."""
    if host not in _LOOPBACK and os.environ.get("HESTIA_WEB_ALLOW_REMOTE") != "1":
        raise RuntimeError(
            f"refusing to bind the unauthenticated web UI to {host!r}; "
            "set HESTIA_WEB_ALLOW_REMOTE=1 to override (not recommended)"
        )


def _json(status, payload):
    body = json.dumps(payload).encode("utf-8")
    return web.Response(body=body, status=status, content_type="application/json")


def _empty(status, extra_headers=()):
    headers = {"Content-Length": "0"}
    headers.update(dict(extra_headers))
    return web.Response(status=status, body=b"", headers=headers)


async def _wait_event(queue: asyncio.Queue, timeout: float):
    """Return the next event or None when the remaining write interval expires."""
    try:
        async with asyncio.timeout(timeout):
            return await queue.get()
    except asyncio.TimeoutError:
        return None


def _summary(devices: dict) -> dict:
    """Aggregate counters for the operator: how many nodes total, how many
    user-confirmed, how many still untyped by the classifier."""
    return {
        "total": len(devices),
        "confirmed": sum(1 for d in devices.values() if d.get("confidence") == "confirmed"),
        "unknown": sum(1 for d in devices.values() if d.get("type") == "unknown"),
    }


def _is_public_route(method: str, path: str) -> bool:
    """Exact method+path allowlist reachable WITHOUT a session: the app shell + its assets + the /ui/
    redirect (GET), the public documents and icons (GET/HEAD), and login/logout (POST). Everything else is gated —
    incl. a wrong-method hit on a public path (e.g. GET /api/login → gated, not a public 405). The remote
    MCP connector's own-auth paths (bearer or OAuth client credentials) are public to this middleware."""
    if mcp_api.own_auth_path(path):
        return True
    if method in ("GET", "HEAD") and path in _PUBLIC_DOCUMENTS:
        return True
    if method == "GET":
        return (path in ("/", "/ui/", "/api/auth/features")
                or path in consent_api.PUBLIC_GET or path.startswith("/assets/"))
    return method == "POST" and (path in ("/api/login", "/api/logout", device_token.REDEEM_PATH, auth_qr.REDEEM_PATH)
                                 or _ROUTE_MIN_ROLE.get((method, path)) == _PUBLIC)


# RBAC route policy (#73). The MINIMUM role for each non-public route, kept adjacent to make_app's route
# table; ``test_every_route_is_classified`` asserts every registered route is here (or public), so this
# can't silently drift from the routes. Public routes are short-circuited in the middleware before this.
_VIEWER, _OPERATOR, _ADMIN = "viewer", "operator", "admin"
_PUBLIC = "public"
# Route paths that appear in BOTH the floor map and the route registration — named once so the two
# can't drift (and to satisfy the no-duplicate-literal lint). Single-use paths stay inline literals.
_PATH_SETTINGS = "/api/settings"
_PATH_ROOM_ICONS = "/api/rooms/icons"
_PATH_AUTOMATIONS = "/api/automations"
_PATH_USERS = "/api/users"
_PATH_RECEIPT_GROUP_DETAIL = "/api/budget/receipts/group/detail"
_PATH_RECEIPT_GROUP_LINK = "/api/budget/receipts/group/link"
_PATH_RECEIPT_GROUP_UNLINK = "/api/budget/receipts/group/unlink"
_PATH_RECEIPT_ATTACH_EVIDENCE = device_token.ATTACH_EVIDENCE_PATH
_PATH_RECEIPT_BULK_PREVIEW = "/api/budget/receipts/bulk-preview"
_PATH_USER_GRANTS = "/api/users/grants"
_PATH_WHOLE_HOME = "/api/whole-home"
_PATH_INACTIVE = "/api/inactive-devices"
_PATH_ASSISTANT_DEVICES = "/api/assistant-devices"
_AUTH_API_PREFIX = "/api/auth/"
_BROWSER_SESSION_REQUIRED = "browser_session_required"
_BROWSER_SESSION_UPGRADE_REQUIRED = "browser_session_upgrade_required"
_USERNAME_REQUIRED = "username is required"   # shared 400 message across the admin user verbs
_ROUTE_MIN_ROLE = {
    ("GET", "/api/budget/consent/pending"): _ADMIN,
    ("GET", "/api/budget/consent/status"): _ADMIN,
    ("GET", "/api/budget/consent/renewal-reminders"): _ADMIN,
    ("GET", "/api/budget/consent/reconcile"): _ADMIN,
    ("POST", "/api/budget/consent/start"): _ADMIN,
    ("POST", "/api/budget/consent/complete"): _ADMIN,
    ("POST", "/api/budget/consent/cancel"): _ADMIN,
    ("GET", "/api/budget/analytics/overview"): _ADMIN,
    ("GET", "/api/budget/analytics/transactions"): _ADMIN,
    ("GET", "/api/budget/analytics/uncategorised"): _ADMIN,
    ("POST", "/api/budget/analytics/transactions-by-keys"): _ADMIN,
    ("GET", "/api/budget/analytics/categories"): _ADMIN,
    ("GET", "/api/budget/analytics/rules"): _ADMIN,
    ("GET", "/api/budget/analytics/transfers"): _ADMIN,
    ("GET", "/api/budget/analytics/recurring"): _ADMIN,
    ("GET", "/api/budget/analytics/spending-limits"): _ADMIN,
    ("GET", "/api/budget/analytics/mortgages"): _ADMIN,
    ("GET", "/api/budget/analytics/mortgage-reference-candidates"): _ADMIN,
    ("GET", "/api/budget/analytics/inbox"): _ADMIN,
    ("GET", "/api/budget/analytics/quarantine"): _ADMIN,
    ("GET", "/api/budget/analytics/forecast"): _ADMIN,
    ("GET", "/api/budget/analytics/monthly-budget"): _ADMIN,
    ("GET", "/api/budget/analytics/monthly-budget/charts"): _ADMIN,
    ("GET", "/api/budget/analytics/money"): _ADMIN,
    ("GET", "/api/budget/analytics/money-flow"): _ADMIN,
    ("GET", "/api/budget/household/access"): _VIEWER,
    ("GET", "/api/budget/household/report-accounts"): _VIEWER,
    ("GET", "/api/budget/household/monthly-budget"): _VIEWER,
    ("GET", "/api/budget/household/overview"): _VIEWER,
    ("GET", "/api/budget/household/transactions"): _VIEWER,
    ("GET", "/api/budget/household/categories"): _VIEWER,
    ("GET", "/api/budget/household/rules"): _VIEWER,
    ("GET", "/api/budget/household/transfers"): _VIEWER,
    ("GET", "/api/budget/household/spending-limits"): _VIEWER,
    ("GET", "/api/budget/household/recurring"): _VIEWER,
    ("GET", "/api/budget/household/mortgages"): _VIEWER,
    ("GET", "/api/budget/household/inbox"): _VIEWER,
    ("GET", "/api/budget/household/quarantine"): _VIEWER,
    ("GET", "/api/budget/household/monthly-budget-settings"): _VIEWER,
    ("POST", "/api/budget/analytics/category-create"): _ADMIN,
    ("POST", "/api/budget/analytics/category-update"): _ADMIN,
    ("POST", "/api/budget/analytics/category-translation-set"): _ADMIN,
    ("POST", "/api/budget/analytics/category-translation-delete"): _ADMIN,
    ("POST", "/api/budget/analytics/label-translation-set"): _ADMIN,
    ("POST", "/api/budget/analytics/label-translation-delete"): _ADMIN,
    ("POST", "/api/budget/analytics/translation-import"): _ADMIN,
    ("POST", "/api/budget/analytics/category-colors-spread"): _ADMIN,
    ("POST", "/api/budget/analytics/annotation"): _ADMIN,
    ("POST", "/api/budget/analytics/rule-preview"): _ADMIN,
    ("POST", "/api/budget/analytics/rule-save"): _ADMIN,
    ("POST", "/api/budget/analytics/rule-batch-preview"): _ADMIN,
    ("POST", "/api/budget/analytics/rule-batch-save"): _ADMIN,
    ("POST", "/api/budget/analytics/transfer-decision"): _ADMIN,
    ("POST", "/api/budget/analytics/spending-limit-save"): _ADMIN,
    ("POST", "/api/budget/analytics/mortgage-save"): _ADMIN,
    ("POST", "/api/budget/analytics/mortgage-payment-set"): _ADMIN,
    ("POST", "/api/budget/analytics/month-settled"): _ADMIN,
    ("POST", "/api/budget/analytics/inbox-mark"): _ADMIN,
    ("POST", "/api/budget/analytics/quarantine-dismiss"): _ADMIN,
    ("POST", "/api/budget/analytics/quarantine-dismiss-batch"): _ADMIN,
    ("POST", "/api/budget/receipts/parse-text"): _ADMIN,
    ("POST", "/api/budget/receipts/confirm"): _ADMIN,
    ("POST", _PATH_RECEIPT_BULK_PREVIEW): _ADMIN,
    ("POST", "/api/budget/receipts/list"): _ADMIN,
    ("POST", "/api/budget/receipts/search"): _ADMIN,
    ("POST", "/api/budget/receipts/transaction-search"): _ADMIN,
    ("POST", device_token.TRANSACTION_SEARCH_PATH): _ADMIN,
    ("GET", "/api/budget/receipts/detail"): _ADMIN,
    ("GET", _PATH_RECEIPT_GROUP_DETAIL): _ADMIN,
    ("GET", device_token.GROUP_DETAIL_PATH): _ADMIN,
    ("POST", device_token.GROUP_CANDIDATES_PATH): _ADMIN,
    ("POST", _PATH_RECEIPT_GROUP_LINK): _ADMIN,
    ("POST", _PATH_RECEIPT_GROUP_UNLINK): _ADMIN,
    ("POST", _PATH_RECEIPT_ATTACH_EVIDENCE): _ADMIN,
    ("GET", "/api/budget/receipts/image"): _ADMIN,
    ("POST", "/api/budget/receipts/delete"): _ADMIN,
    ("POST", device_token.PAIR_PATH): _ADMIN,
    ("POST", device_token.PAIR_CANCEL_PATH): _ADMIN,
    ("POST", device_token.LOGIN_PATH): _PUBLIC,
    ("POST", "/api/budget/receipts/device-token/list"): _ADMIN,
    ("POST", "/api/budget/receipts/device-token/revoke"): _ADMIN,

    ("POST", "/api/budget/receipts/gmail-grant"): _ADMIN,
    ("POST", "/api/budget/receipts/gmail-revoke"): _ADMIN,
    ("POST", "/api/budget/receipts/gmail-sync"): _ADMIN,
    ("GET", "/api/budget/receipts/gmail-status"): _ADMIN,
    ("POST", "/api/budget/payslips/parse-text"): _ADMIN,
    ("POST", "/api/budget/payslips/parse-pdf"): _ADMIN,
    ("POST", "/api/budget/payslips/confirm"): _ADMIN,
    ("POST", "/api/budget/payslips/list"): _ADMIN,
    ("GET", "/api/budget/payslips/detail"): _ADMIN,
    ("POST", "/api/budget/payslips/delete"): _ADMIN,
    ("POST", "/api/budget/payslips/link-candidates"): _ADMIN,
    ("POST", "/api/budget/payslips/link"): _ADMIN,
    ("POST", "/api/budget/payslips/unlink"): _ADMIN,
    ("GET", "/api/budget/connections"): _ADMIN,
    ("GET", "/api/budget/accounts"): _ADMIN,
    ("GET", "/api/budget/status"): _ADMIN,
    ("GET", "/api/budget/transactions"): _ADMIN,
    ("GET", "/api/budget/balances"): _ADMIN,
    ("GET", "/api/budget/limits"): _ADMIN,
    ("POST", "/api/budget/account-selection"): _ADMIN,
    ("POST", "/api/budget/account-kind"): _ADMIN,
    ("POST", "/api/budget/account-credit-limit"): _ADMIN,
    ("POST", "/api/budget/account-holder"): _ADMIN,
    ("POST", "/api/budget/connection-state"): _ADMIN,
    ("POST", "/api/budget/background-selection"): _ADMIN,
    ("POST", "/api/budget/refresh"): _ADMIN,
    ("GET", "/api/budget/jobs"): _ADMIN,
    ("GET", "/api/calendars"): _VIEWER,
    ("GET", "/api/calendars/instances"): _VIEWER,
    ("POST", "/api/calendars/events"): _OPERATOR,
    ("POST", "/api/calendars/events/delete"): _OPERATOR,
    ("POST", _PATH_ALARM_PRESENCE): _VIEWER,
    ("DELETE", _PATH_ALARM_PRESENCE): _VIEWER,
    ("GET", _PATH_ALARM_STATUS): _ADMIN,
    ("PUT", _PATH_ALARM_MODE): _ADMIN,
    ("GET", _PATH_ALARM_SETTINGS): _ADMIN,
    ("PUT", _PATH_ALARM_SETTINGS): _ADMIN,
    ("GET", _PATH_ALARM_EVENTS): _ADMIN,
    ("POST", _PATH_ALARM_ACK): _ADMIN,
    ("POST", _PATH_ALARM_ACK_ALL): _ADMIN,
    ("POST", api_contract.ALARM_PUSH_PATH): _ADMIN,
    ("DELETE", api_contract.ALARM_PUSH_PATH): _ADMIN,
    ("GET", api_contract.ALARM_DEVICES_PATH): _OPERATOR,
    ("POST", api_contract.ALARM_DEVICES_UNENROLL_PATH): _ADMIN,
    ("POST", api_contract.ALARM_MEMBERS_LEAVE_OUT_PATH): _ADMIN,
    ("GET", api_contract.PRESENCE_HISTORY_PATH): _ADMIN,
    ("PUT", api_contract.PRESENCE_HISTORY_CONSENT_PATH): _ADMIN,
    ("DELETE", api_contract.PRESENCE_HISTORY_CONSENT_PATH): _VIEWER,
    # reads every signed-in user (incl. a read-only viewer) needs — the room / event-log / temps / own-prefs surface
    ("GET", "/api/discovery"): _VIEWER,
    ("GET", "/api/events"): _VIEWER,
    ("GET", "/api/audit"): _VIEWER,
    ("GET", _PATH_SETTINGS): _VIEWER,
    ("POST", _PATH_SETTINGS): _VIEWER,            # a user's OWN UI prefs (locale / temp scale / theme)
    ("GET", _PATH_ROOM_ICONS): _VIEWER,
    ("GET", "/api/whoami"): _VIEWER,
    ("GET", "/api/me/capabilities"): _VIEWER,
    ("POST", auth_qr.CODE_PATH): _VIEWER,
    ("POST", device_token.EXCHANGE_PATH): _VIEWER,
    ("POST", "/api/me/password"): _VIEWER,         # any signed-in user changes their OWN password (verifies current)
    # room actions: operator and admin (a viewer is read-only — the UI hides these, the server enforces it)
    ("POST", "/api/control"): _OPERATOR,
    ("POST", "/api/ir"): _OPERATOR,
    ("POST", "/api/scene"): _OPERATOR,
    # config / engineering surface: admin only — incl. the reads that would leak it (automation rules carry
    # presence-trigger MAC addresses; db-stats / rf433 are engineering observability the operator hides)
    ("POST", "/api/name"): _ADMIN,
    ("GET", _PATH_WHOLE_HOME): _ADMIN,             # which devices are in "all" — admin config (registry-only)
    ("POST", _PATH_WHOLE_HOME): _ADMIN,
    ("GET", _PATH_INACTIVE): _ADMIN,
    ("POST", _PATH_INACTIVE): _ADMIN,
    ("GET", _PATH_ASSISTANT_DEVICES): _ADMIN,
    ("POST", _PATH_ASSISTANT_DEVICES): _ADMIN,
    ("GET", _PATH_AUTOMATIONS): _ADMIN,
    ("POST", _PATH_AUTOMATIONS): _ADMIN,
    ("POST", "/api/automations/delete"): _ADMIN,
    ("POST", "/api/graduate"): _ADMIN,
    ("POST", _PATH_ROOM_ICONS): _ADMIN,
    ("GET", "/api/db/stats"): _ADMIN,
    ("GET", "/api/rf433"): _ADMIN,
    # user administration: admin only (add/list accounts, change roles, disable, reset another's password)
    ("GET", _PATH_USERS): _ADMIN,
    ("POST", _PATH_USERS): _ADMIN,
    ("GET", _PATH_USER_GRANTS): _ADMIN,
    ("POST", _PATH_USER_GRANTS): _ADMIN,
    ("POST", "/api/users/role"): _ADMIN,
    ("POST", "/api/users/disabled"): _ADMIN,
    ("POST", "/api/users/reset-password"): _ADMIN,
    # remote MCP connector: consent and own grants for any signed-in user; clients for user admins, and in the catalog
    # phases one's own also with mcp.connect
    ("GET", mcp_admin_api.PATH_CONSENT): _VIEWER,
    ("POST", mcp_admin_api.PATH_CONSENT_APPROVE): _VIEWER,
    ("POST", mcp_admin_api.PATH_CONSENT_DENY): _VIEWER,
    ("GET", mcp_admin_api.PATH_GRANTS): _VIEWER,
    ("POST", mcp_admin_api.PATH_GRANT_REVOKE): _VIEWER,
    ("GET", mcp_admin_api.PATH_CLIENTS): _ADMIN,
    ("POST", mcp_admin_api.PATH_CLIENTS): _ADMIN,
    ("POST", mcp_admin_api.PATH_CLIENT_REVOKE): _ADMIN,
}
_AUTHENTICATED = "authenticated"
_OWNER_ONLY = "owner_only"
_LEGACY_RECEIPTS = "legacy_receipts"
_DEVICE_ADMIN = "device_admin"
_ACCOUNT_READS = frozenset({
    ("GET", "/api/budget/" + operation)
    for operation in ("connections", "accounts", "status", "transactions", "balances", "limits")
})
_RECEIPT_DATA_ROUTES = frozenset({
    ("POST", device_token.PARSE_PATH),
    ("POST", device_token.CONFIRM_PATH),
    ("POST", _PATH_RECEIPT_BULK_PREVIEW),
    ("POST", device_token.LIST_RECEIPTS_PATH),
    ("POST", device_token.SEARCH_PATH),
    ("GET", device_token.DETAIL_PATH),
    ("GET", _PATH_RECEIPT_GROUP_DETAIL),
    ("GET", device_token.GROUP_DETAIL_PATH),
    ("POST", device_token.GROUP_CANDIDATES_PATH),
    ("POST", _PATH_RECEIPT_GROUP_LINK),
    ("POST", _PATH_RECEIPT_GROUP_UNLINK),
    ("POST", _PATH_RECEIPT_ATTACH_EVIDENCE),
    ("GET", device_token.IMAGE_PATH),
    ("POST", device_token.DELETE_PATH),
})
_AUTHENTICATED_ROUTES = frozenset({
    ("GET", "/api/whoami"),
    ("GET", "/api/me/capabilities"),
    ("POST", auth_qr.CODE_PATH),
    ("POST", device_token.EXCHANGE_PATH),
    ("DELETE", _PATH_ALARM_PRESENCE),  # a device token only: the handler refuses any session
    # A person can always take back their own agreement and delete their history, whatever they may still see.
    ("DELETE", api_contract.PRESENCE_HISTORY_CONSENT_PATH),
    ("GET", _PATH_SETTINGS),
    ("POST", _PATH_SETTINGS),
    ("POST", "/api/me/password"),
    ("GET", mcp_admin_api.PATH_CONSENT),
    ("POST", mcp_admin_api.PATH_CONSENT_APPROVE),
    ("POST", mcp_admin_api.PATH_CONSENT_DENY),
    ("GET", mcp_admin_api.PATH_GRANTS),
    ("POST", mcp_admin_api.PATH_GRANT_REVOKE),
})
_USER_ADMIN_ROUTES = frozenset({
    (method, path) for (method, path) in _ROUTE_MIN_ROLE
    if path == _PATH_USERS or path.startswith(_PATH_USERS + "/")
})
_OWNER_ONLY_ROUTES = frozenset({
    (method, path) for (method, path) in _ROUTE_MIN_ROLE
    if path.startswith("/api/budget/consent/")
    or (method, path) in {
        ("GET", "/api/budget/jobs"),
        ("GET", "/api/budget/limits"),  # request-limit state is owner-only (#413)
        ("POST", "/api/budget/account-selection"),
        ("POST", "/api/budget/account-kind"),
        ("POST", "/api/budget/account-credit-limit"),
        ("POST", "/api/budget/account-holder"),
        ("POST", "/api/budget/connection-state"),
        ("POST", "/api/budget/background-selection"),
        ("POST", "/api/budget/refresh"),
        ("GET", "/api/budget/analytics/inbox"),
        ("POST", "/api/budget/analytics/inbox-mark"),
        ("POST", "/api/budget/receipts/gmail-grant"),
        ("POST", "/api/budget/receipts/gmail-revoke"),
        ("POST", "/api/budget/receipts/gmail-sync"),
        ("GET", "/api/budget/receipts/gmail-status"),
    }
})


_ALARM_MANAGER_CONTROL = "alarm.control + system.manage_users"
_ALARM_DEVICES_VIEW = "alarm.control + system.manage_users or alarm.view or presence.report"
_EVENT_STREAM = "ioc.view or alarm.view"
_MCP_CLIENTS = "system.manage_users or " + mcp_oauth.PERMISSION_CONNECT
_ANY_OF = {
    _EVENT_STREAM: ("ioc.view", alarm.PERMISSION_VIEW),
    _MCP_CLIENTS: ("system.manage_users", mcp_oauth.PERMISSION_CONNECT),
    _ALARM_DEVICES_VIEW: (_ALARM_MANAGER_CONTROL, alarm.PERMISSION_VIEW, alarm.PERMISSION_REPORT),
}
_FIXED_REQUIREMENTS = {
    ("GET", "/api/audit"): "system.audit.view",
    ("GET", "/api/events"): _EVENT_STREAM,
    **dict.fromkeys(_USER_ADMIN_ROUTES, "system.manage_users"),
    **{route: _MCP_CLIENTS for route in _ROUTE_MIN_ROLE if route[1].startswith(mcp_admin_api.PATH_CLIENTS)},
}


def _operation_requirement(method: str, path: str, floor: str) -> str:
    route = method, path
    if method == "POST" and path in (
        "/api/budget/receipts/transaction-search", device_token.TRANSACTION_SEARCH_PATH,
    ):
        return "budget.receipts.match"
    if route in _AUTHENTICATED_ROUTES:
        return _AUTHENTICATED
    if path.startswith("/api/budget/household/"):
        return "household.view"
    if path.startswith("/api/budget/payslips/"):
        return authz.PAYSLIPS_MANAGE
    if route in _RECEIPT_DATA_ROUTES or route == ("POST", device_token.PAIR_PATH):
        return _LEGACY_RECEIPTS
    if route in {
        ("POST", device_token.PAIR_CANCEL_PATH),
        ("POST", device_token.LIST_PATH), ("POST", device_token.REVOKE_PATH),
    }:
        return _DEVICE_ADMIN
    if route in _OWNER_ONLY_ROUTES:
        return _OWNER_ONLY
    if route in _ACCOUNT_READS:
        return "budget.view"
    if path.startswith("/api/budget/analytics/"):
        return "budget.view" if method == "GET" or path.endswith("/transactions-by-keys") else "budget.edit"
    if route in _FIXED_REQUIREMENTS:
        return _FIXED_REQUIREMENTS[route]
    if path == "/api/calendars":
        return "calendar.view"
    if path == "/api/calendars/instances":
        return "calendar.view"
    if path in ("/api/calendars/events", "/api/calendars/events/delete"):
        return "calendar.edit"
    if path == _PATH_ALARM_PRESENCE:
        return alarm.PERMISSION_REPORT
    if path in (_PATH_ALARM_STATUS, _PATH_ALARM_EVENTS, api_contract.ALARM_PUSH_PATH,
                api_contract.PRESENCE_HISTORY_PATH, api_contract.PRESENCE_HISTORY_CONSENT_PATH) or (
        path == _PATH_ALARM_SETTINGS and method == "GET"
    ):
        return alarm.PERMISSION_VIEW
    if path in (_PATH_ALARM_MODE, _PATH_ALARM_ACK, _PATH_ALARM_ACK_ALL):
        return alarm.PERMISSION_CONTROL
    if path == api_contract.ALARM_DEVICES_PATH:
        return _ALARM_DEVICES_VIEW
    if path in (api_contract.ALARM_DEVICES_UNENROLL_PATH, api_contract.ALARM_MEMBERS_LEAVE_OUT_PATH) or (
        path == _PATH_ALARM_SETTINGS and method == "PUT"
    ):
        return _ALARM_MANAGER_CONTROL
    return {_VIEWER: "ioc.view", _OPERATOR: "ioc.control", _ADMIN: "ioc.configure"}[floor]


_ROUTE_REQUIREMENTS = {
    route: _operation_requirement(*route, floor)
    for route, floor in _ROUTE_MIN_ROLE.items() if floor != _PUBLIC
}
assert set(_ROUTE_REQUIREMENTS) == {
    route for route, floor in _ROUTE_MIN_ROLE.items() if floor != _PUBLIC
}


_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CORE_BROWSER_READ_ROUTES = frozenset({
    ("GET", _PATH_USERS),
    ("GET", _PATH_USER_GRANTS),
    ("GET", mcp_admin_api.PATH_CONSENT),
    ("GET", mcp_admin_api.PATH_GRANTS),
    ("GET", mcp_admin_api.PATH_CLIENTS),
})
# Remote MCP connector mutations: the configured public Origin is required in both session phases.
_MCP_MUTATION_ROUTES = frozenset({
    ("POST", mcp_admin_api.PATH_CONSENT_APPROVE),
    ("POST", mcp_admin_api.PATH_CONSENT_DENY),
    ("POST", mcp_admin_api.PATH_GRANT_REVOKE),
    ("POST", mcp_admin_api.PATH_CLIENTS),
    ("POST", mcp_admin_api.PATH_CLIENT_REVOKE),
})
_CORE_BROWSER_MUTATION_ROUTES = frozenset({
    ("POST", _PATH_USERS),
    ("POST", _PATH_USER_GRANTS),
    ("POST", "/api/users/role"),
    ("POST", "/api/users/disabled"),
    ("POST", "/api/users/reset-password"),
    ("POST", "/api/me/password"),
    ("POST", "/api/name"),
    ("POST", _PATH_WHOLE_HOME),
    ("POST", _PATH_INACTIVE),
    ("POST", _PATH_ASSISTANT_DEVICES),
    ("POST", _PATH_AUTOMATIONS),
    ("POST", "/api/automations/delete"),
    ("POST", "/api/graduate"),
    ("POST", _PATH_ROOM_ICONS),
    ("PUT", _PATH_ALARM_SETTINGS),
}) | _MCP_MUTATION_ROUTES
# These alarm mutations accept native v2 bearer sessions with the required permission.
# Browser cookies follow the rules for browser-only mutations.
_NATIVE_OR_BROWSER_MUTATION_ROUTES = frozenset({
    ("PUT", _PATH_ALARM_MODE),
    ("POST", _PATH_ALARM_ACK),
    ("POST", _PATH_ALARM_ACK_ALL),
    ("POST", api_contract.ALARM_PUSH_PATH),
    ("DELETE", api_contract.ALARM_PUSH_PATH),
    ("POST", api_contract.ALARM_DEVICES_UNENROLL_PATH),
    ("POST", api_contract.ALARM_MEMBERS_LEAVE_OUT_PATH),
    ("PUT", api_contract.PRESENCE_HISTORY_CONSENT_PATH),
    ("DELETE", api_contract.PRESENCE_HISTORY_CONSENT_PATH),
})
_CORE_BROWSER_ROUTES = _CORE_BROWSER_READ_ROUTES | _CORE_BROWSER_MUTATION_ROUTES | {
    ("POST", auth_qr.CODE_PATH),
}


_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _parse_canonical_host(authority: str) -> "tuple[str, str | None] | None":
    if authority.startswith("["):
        inner, has_close, remainder = authority[1:].partition("]")
        if not has_close or "%" in inner:
            return None
        if remainder == "":
            port_str = None
        elif remainder.startswith(":"):
            port_str = remainder[1:]
        else:
            return None
        try:
            return str(ipaddress.IPv6Address(inner)), port_str
        except ValueError:
            return None
    if "[" in authority or "]" in authority:
        return None
    host_raw, has_port, port_part = authority.partition(":")
    if has_port and ":" in port_part:
        return None
    port_str = port_part if has_port else None
    has_terminal_dot = host_raw.endswith(".")
    dns_raw = host_raw[:-1] if has_terminal_dot else host_raw
    if not dns_raw or len(dns_raw) > 253:
        return None
    try:
        host_raw.encode("idna")
    except UnicodeError:
        return None
    labels = dns_raw.split(".")
    if not all(_HOST_LABEL_RE.fullmatch(label) for label in labels):
        return None
    try:
        return str(ipaddress.IPv4Address(host_raw)), port_str
    except ValueError:
        if labels[-1].isdigit():
            return None
        return host_raw.lower(), port_str


def _canonical_origin_tuple(origin: str, *, allow_trailing_slash: bool = False) -> "tuple[str, str, int] | None":
    if (
        not origin
        or not origin.isascii()
        or any(ord(ch) <= 32 or ord(ch) == 127 for ch in origin)
        or "\\" in origin
        or "://" not in origin
    ):
        return None
    raw_scheme, rest = origin.split("://", 1)
    scheme = raw_scheme.lower()
    if scheme not in ("http", "https") or "?" in rest or "#" in rest:
        return None
    authority, has_slash, tail = rest.partition("/")
    if (has_slash and (not allow_trailing_slash or bool(tail))) or not authority or "@" in authority:
        return None
    parsed = _parse_canonical_host(authority)
    if parsed is None:
        return None
    canonical_host, port_str = parsed
    default_port = 80 if scheme == "http" else 443
    if port_str is None:
        return scheme, canonical_host, default_port
    if not port_str or len(port_str) > 5 or not port_str.isdigit():
        return None
    port = int(port_str)
    if not 1 <= port <= 65535:
        return None
    return scheme, canonical_host, port


def _canonical_https_origin(origin: "str | None", *, allow_trailing_slash: bool = False) -> "str | None":
    if not isinstance(origin, str):
        return None
    parsed = _canonical_origin_tuple(origin, allow_trailing_slash=allow_trailing_slash)
    if parsed is None or parsed[0] != "https":
        return None
    scheme, host, port = parsed
    authority = f"[{host}]" if ":" in host else host
    return f"{scheme}://{authority}" + ("" if port == 443 else f":{port}")


def _check_core_origin(request) -> "web.Response | None":
    configured = os.environ.get("HESTIA_PUBLIC_ORIGIN")
    if configured is not None and configured != "":
        expected = _canonical_origin_tuple(configured, allow_trailing_slash=True)
        if expected is None:
            return _json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "auth_origin_unavailable"})
    else:
        hosts = request.headers.getall("Host", [])
        if len(hosts) != 1:
            return _json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "origin_required"})
        expected = _canonical_origin_tuple(f"{request.scheme}://{hosts[0]}")
        if expected is None:
            return _json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "origin_required"})
    origins = request.headers.getall("Origin", [])
    if len(origins) != 1 or _canonical_origin_tuple(origins[0]) != expected:
        return _json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "origin_required"})
    return None


def _incompatible_bridge_response(request=None):
    code = "authorization_bridge_incompatible"
    if request is not None and request.path.startswith(_AUTH_API_PREFIX):
        return _auth_error(HTTPStatus.SERVICE_UNAVAILABLE, code)
    return _json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": code})


def _required_role(method: str, path: str) -> str:
    """The minimum role for a non-public route. Fail-closed: an unclassified route is admin, including
    GET and HEAD, so a new read cannot become viewer-readable until it is explicitly classified.
    ``test_every_registered_route_is_public_or_classified`` keeps the map complete; this fallback is
    the backstop."""
    return _ROUTE_MIN_ROLE.get((method, path), _ADMIN)


def _role_allows(role, floor: str) -> bool:
    """True iff the user's resolved ``role`` clears the route's ``floor``. An unknown / None role fails
    every floor (denied) — fail closed."""
    rank = store_sql.ROLE_RANK.get(role)
    return rank is not None and rank >= store_sql.ROLE_RANK[floor]


def _required_permission(method: str, path: str) -> str:
    return _ROUTE_REQUIREMENTS.get((method, path), "system.manage_users")


def _catalog_allows(session, actor: str, requirement: str) -> bool:
    if requirement == _AUTHENTICATED:
        return True
    if requirement == "household.view":
        return True
    if requirement == _OWNER_ONLY or requirement == _DEVICE_ADMIN:
        return authz.is_active_budget_owner(session, actor)
    if requirement == authz.PAYSLIPS_MANAGE:
        return authz.can_manage_payslips(session, actor)
    if requirement == _LEGACY_RECEIPTS:
        if authz.has_legacy_receipt_profile(session, actor):
            return True
        target = authz.resolve_budget_target(session, actor)
        return target is not None and bool(
            authz.effective_permissions(session, actor, owner=target)
            & {pid for pid in authz.CATALOG if pid.startswith("budget.receipts.")}
        )
    if requirement.startswith("budget."):
        # A delegate reads its sole target ledger; self-only permissions still need target == actor (#413).
        target = authz.resolve_budget_target(session, actor)
        return target is not None and authz.authorize(session, actor, requirement, owner=target)
    if requirement == _ALARM_MANAGER_CONTROL:
        return alarm.manager_permitted(session, actor, alarm.PERMISSION_CONTROL)
    if requirement in _ANY_OF:
        return any(_catalog_allows(session, actor, permission) for permission in _ANY_OF[requirement])
    if requirement in (alarm.PERMISSION_VIEW, alarm.PERMISSION_CONTROL, alarm.PERMISSION_REPORT):
        return alarm.permitted(session, actor, requirement)
    return authz.authorize(session, actor, requirement)


def _catalog_request_allowed(actor: str, method: str, path: str, credential=None, binding=None) -> bool:
    with store_sql.authorization_snapshot() as session:
        allowed = _catalog_allows(session, actor, _required_permission(method, path))
        if not allowed and credential is not None:
            # A budget session revoked since ingress gets the ingress 401, not this denial (#410).
            ingress_credential.verify_ingress_credential(session, credential)
        if allowed and binding is not None:
            # The exact ledger this request may touch, from the same snapshot as the decision (#413).
            binding["owner"] = authz.resolve_budget_target(session, actor) or actor
        return allowed


def _session_credential_current(ctx: ValidatedSessionContext) -> bool:
    envelope = auth.decode_session(ctx.raw_token, now=_now(), secret=_SESSION_SECRET)
    if envelope is None or envelope.username != ctx.username:
        return False
    try:
        state = store_sql.load_auth_state(ctx.username, jti=envelope.jti)
        return state.enabled and not state.revoked and _envelope_matches_state(ctx.carrier, envelope, state)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return False


def _session_context_current(ctx: ValidatedSessionContext) -> bool:
    if not _session_credential_current(ctx):
        return False
    try:
        state = store_sql.load_auth_state(ctx.username)
        return (
            _role_allows(state.role, _required_role("GET", "/api/events"))
            if state.policy_phase == authz.POLICY_PHASE_LEGACY
            else _catalog_request_allowed(ctx.username, "GET", "/api/events")
        )
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return False


_BEARER_PREFIX = "Bearer "
# Opening the database can also fail on its file or its migrations.
_AUTH_DB_ERRORS = (SQLAlchemyError, sqlite3.Error, OSError, CommandError)


def _request_carrier(request) -> "tuple[str, str]":
    """Return ``("bearer", token)`` or ``("cookie", token)`` for session extraction."""
    header = request.headers.get("Authorization", "")
    if header.startswith(_BEARER_PREFIX):
        return "bearer", header[len(_BEARER_PREFIX):]
    return "cookie", request.cookies.get(_SESSION_COOKIE, "")


def _envelope_matches_state(carrier: str, envelope: auth.SessionEnvelope, auth_state: store_sql.AuthState) -> bool:
    if auth_state.session_phase == store_sql.SESSION_PHASE_V2:
        if envelope.generation != auth_state.generation:
            return False
        if envelope.version == 2:
            if carrier == "cookie":
                return envelope.purpose == auth.SESSION_PURPOSE_BROWSER
            return envelope.purpose in {auth.SESSION_PURPOSE_NATIVE, auth.SESSION_PURPOSE_NATIVE_QR}
        return True
    return envelope.version == 1


def _session_policy_error(request, status, code, *, legacy_empty=False):
    if request.path.startswith(_AUTH_API_PREFIX):
        return _auth_error(status, code)
    if legacy_empty:
        return _empty(status)
    return _json(status, {"ok": False, "error": code})


def _unauthenticated_session(request):
    if (request.method, request.path) == ("POST", device_token.EXCHANGE_PATH):
        return _native_session_required()
    return _session_policy_error(request, HTTPStatus.UNAUTHORIZED, _BROWSER_SESSION_REQUIRED, legacy_empty=True)


def _auth_database_unavailable(request, exc):
    log.warning("authentication database unavailable: %s", type(exc).__name__)
    status = HTTPStatus.SERVICE_UNAVAILABLE
    if request.path.startswith("/api/alarm/"):
        return _json(status, {"ok": False, "error": "alarm_unavailable"})
    if request.path.startswith(ingress_credential.BUDGET_PREFIX):
        return budget_api._error(status, "budget_unavailable")
    if request.path == "/api/calendars" or request.path.startswith("/api/calendars/"):
        return _json(status, {"error": "auth_unavailable"})
    return _session_policy_error(request, status, "auth_unavailable")


@web.middleware
async def _auth_middleware(request, handler):
    """Authenticate + authorize requests across legacy and active session/policy bridge phases."""
    if (request.method, request.path) in {
        ("GET", "/api/auth/features"), ("POST", auth_qr.REDEEM_PATH),
    }:
        return await handler(request)
    if mcp_api.gated_path(request.path):
        # Before any credential check: with the connector off nobody learns that the routes exist.
        if not (_AUTH_ENABLED and mcp_oauth.enabled()):
            return mcp_api.disabled_response()
        refused = mcp_rpc.encoded_body(request)  # before any credential check or body read
        if refused is not None:
            return refused
        if mcp_api.own_auth_path(request.path):
            return await mcp_api.own_auth(request, handler)
    if device_token.receipts_route_disabled(
        request.method, request.path, request.headers, auth_enabled=_AUTH_ENABLED,
    ):
        return device_token.disabled_response()
    if request.path.startswith(payslip_api.PREFIX + "/") and not payslip_api.enabled():
        # Before any credential check: with the flag off nobody learns that the routes exist.
        return payslip_api.disabled_response()
    authorization = request.headers.get("Authorization", "")
    if (
        _AUTH_ENABLED and "Authorization" in request.headers
        and (
            (request.method, request.path) != ("POST", device_token.LOGIN_PATH)
            or device_token._modern_bearer(authorization.removeprefix(_BEARER_PREFIX)) is not None
        )
    ):
        target = request.raw_path.partition("?")[0]
        try:
            decision = await alarm.run_quorum_write(
                device_token.decide,
                request.method, target, request.headers, request.cookies, _SESSION_SECRET,
                _now(), clock=_now,
            )
        except _AUTH_DB_ERRORS as exc:
            return _auth_database_unavailable(request, exc)
        if decision["action"] == "response":
            if request.path.startswith(_AUTH_API_PREFIX):
                return _auth_error(decision["status"], decision["code"])
            return device_token.json_error(decision)
        if decision["action"] == "accept":
            request[device_token.REQUEST_KEY] = decision["token_id"]
            request[device_token.ACTOR_REQUEST_KEY] = decision["actor"]
            request[device_token.PROOF_REQUEST_KEY] = decision["credential_hmac"]
            request[device_token.PERMISSIONS_REQUEST_KEY] = decision["permissions"]
            request[device_token.ALARM_PUSH_REQUEST_KEY] = decision["alarm_push"]
            request[_USER_KEY] = decision["owner"]
            request[_ROLE_KEY] = _ADMIN
            if request.path == device_token.REVOKE_PATH:
                return await handler(request)  # self-revoke checks its own proof, and accepts a revoked token
            # Every budget store re-checks this token row, HMAC included, in its own transaction (#413).
            with ingress_credential.bound(ingress_credential.from_device_decision(decision)):
                return await handler(request)
        if (request.path.startswith(ingress_credential.BUDGET_PREFIX)
                and (request.method, target) not in (
                    ("POST", device_token.REDEEM_PATH), ("POST", device_token.LOGIN_PATH),
                    ("GET", consent_api.CALLBACK),
                )
                and authorization.startswith(_BEARER_PREFIX)):
            try:
                live = await asyncio.to_thread(
                    device_token.live_session, authorization[len(_BEARER_PREFIX):], _now(), _SESSION_SECRET,
                )
            except _AUTH_DB_ERRORS as exc:
                return _auth_database_unavailable(request, exc)
            if live:
                return device_token.json_error({"status": 403, "code": "budget_browser_session_required"})
    public = _is_public_route(request.method, request.path)
    # A redeem request carrying a browser session must also clear the owner
    # role floor. The handler returns the generic rejection for any cookie.
    redeem_cookie = public and request.path == device_token.REDEEM_PATH and _SESSION_COOKIE in request.cookies
    if not _AUTH_ENABLED or (public and not redeem_cookie):
        if os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite":
            try:
                await asyncio.to_thread(store_sql.check_supported_policy_phase)
            except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
                return _incompatible_bridge_response(request)
            except _AUTH_DB_ERRORS as exc:
                return _auth_database_unavailable(request, exc)
        return await handler(request)
    carrier, raw_token = _request_carrier(request)
    envelope = auth.decode_session(raw_token, now=_now(), secret=_SESSION_SECRET) if raw_token else None
    if envelope is None:
        if os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite":
            try:
                await asyncio.to_thread(store_sql.check_supported_policy_phase)
            except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
                return _incompatible_bridge_response(request)
            except _AUTH_DB_ERRORS as exc:
                return _auth_database_unavailable(request, exc)
        if redeem_cookie:
            return await handler(request)
        return _unauthenticated_session(request)
    try:
        auth_state = await asyncio.to_thread(store_sql.load_auth_state, envelope.username, jti=envelope.jti)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return _incompatible_bridge_response(request)
    except _AUTH_DB_ERRORS as exc:
        return _auth_database_unavailable(request, exc)
    if (
        not auth_state.enabled
        or auth_state.role is None
        or not _envelope_matches_state(carrier, envelope, auth_state)
        or auth_state.revoked
    ):
        if redeem_cookie:
            return await handler(request)
        return _unauthenticated_session(request)
    request[_USER_KEY] = envelope.username
    request[_ROLE_KEY] = auth_state.role
    request[_SESSION_CONTEXT_KEY] = session_context = ValidatedSessionContext(
        username=envelope.username,
        role=auth_state.role,
        carrier=carrier,
        version=envelope.version,
        purpose=envelope.purpose,
        generation=envelope.generation,
        expiry=envelope.expiry,
        session_phase=auth_state.session_phase,
        policy_phase=auth_state.policy_phase,
        raw_token=raw_token,
        jti=envelope.jti,
    )
    if request.path.startswith("/api/budget/") and not budget_api.expected_actor_matches(
        request, envelope.username,
    ):
        if auth_state.policy_phase == authz.POLICY_PHASE_LEGACY:
            return budget_api._error(HTTPStatus.CONFLICT, "budget_actor_changed")
        return _json(HTTPStatus.CONFLICT, {"error": {"code": "budget_actor_changed"}})
    binding = {"owner": envelope.username}
    if auth_state.policy_phase == authz.POLICY_PHASE_LEGACY:
        allowed = _role_allows(auth_state.role, _required_role(request.method, request.path))
    else:
        budget = request.path.startswith(ingress_credential.BUDGET_PREFIX)
        binding["owner"] = None
        try:
            allowed = await asyncio.to_thread(
                _catalog_request_allowed, envelope.username, request.method, request.path,
                ingress_credential.from_session_context(session_context) if budget else None,
                binding if budget else None,
            )
        except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
            return _incompatible_bridge_response(request)
        except BudgetAccessDenied:
            return budget_api._error(HTTPStatus.UNAUTHORIZED, "budget_not_signed_in")
        except _AUTH_DB_ERRORS as exc:
            return _auth_database_unavailable(request, exc)
    if not allowed:
        if auth_state.policy_phase != authz.POLICY_PHASE_LEGACY and request.path.startswith("/api/budget/"):
            return _json(HTTPStatus.FORBIDDEN, {"error": {"code": "budget_forbidden"}})
        return _session_policy_error(request, HTTPStatus.FORBIDDEN, "auth_forbidden", legacy_empty=True)
    route = request.method, request.path
    grant_write = route == ("POST", _PATH_USER_GRANTS)
    shared_write = route in _NATIVE_OR_BROWSER_MUTATION_ROUTES
    v2_sessions = auth_state.session_phase == store_sql.SESSION_PHASE_V2
    if shared_write and v2_sessions and carrier != "cookie" and envelope.version != 2:
        # A v1 token is the same for a browser and an app, so a cookie replayed as a bearer would skip the rules.
        return _unauthenticated_session(request)
    shared_write = shared_write and carrier == "cookie"
    if grant_write or (v2_sessions and (shared_write or route in _CORE_BROWSER_ROUTES)):
        if carrier != "cookie":
            return _session_policy_error(request, HTTPStatus.FORBIDDEN, _BROWSER_SESSION_REQUIRED)
        if envelope.version != 2 or (grant_write and envelope.purpose != auth.SESSION_PURPOSE_BROWSER):
            return _session_policy_error(request, HTTPStatus.UNAUTHORIZED, _BROWSER_SESSION_UPGRADE_REQUIRED)
        if grant_write or shared_write or route in _CORE_BROWSER_MUTATION_ROUTES:
            origin_err = _check_core_origin(request)
            if origin_err is not None:
                return origin_err
    elif carrier == "cookie" and (
        route in _MCP_MUTATION_ROUTES or route in _NATIVE_OR_BROWSER_MUTATION_ROUTES
        or route == ("PUT", _PATH_ALARM_SETTINGS)
    ):
        origin_err = _check_core_origin(request)
        if origin_err is not None:
            return origin_err
    if request.path.startswith(ingress_credential.BUDGET_PREFIX):
        # Budget stores re-check this credential inside their locked transaction (#410).
        credential = ingress_credential.from_session_context(session_context, binding["owner"])
        with ingress_credential.bound(credential):
            return await handler(request)
    return await handler(request)


@web.middleware
async def _empty_404_405_middleware(request, handler):
    try:
        return await handler(request)
    except web.HTTPMethodNotAllowed as exc:
        allow = exc.headers.get("Allow", "")
        if request.path.startswith(_AUTH_API_PREFIX):
            response = _auth_error(HTTPStatus.METHOD_NOT_ALLOWED, "auth_method_not_allowed")
            response.headers["Allow"] = allow
            return response
        return _empty(HTTPStatus.METHOD_NOT_ALLOWED, [("Allow", allow)])
    except web.HTTPNotFound:
        if request.path.startswith(_AUTH_API_PREFIX):
            return _auth_error(HTTPStatus.NOT_FOUND, "auth_not_found")
        return _empty(HTTPStatus.NOT_FOUND)


def _rt(request):
    return request.app[_RT_KEY]


async def _login(request):
    op, err = await _read_json_body(request)      # CSRF guard: requires Content-Type: application/json
    if err:
        return op
    user = op.get("user") if isinstance(op, dict) else None
    password = op.get("password") if isinstance(op, dict) else None
    native = isinstance(op, dict) and op.get("bearer") is True
    snapshot = None
    if _AUTH_ENABLED and isinstance(user, str) and isinstance(password, str):
        # Same source resolution as the device login, so both share one bucket per client and a
        # malformed forwarded chain cannot collapse callers onto the trusted proxy's address.
        try:
            source = consent_context.login_ip(request)
        except (ValueError, BudgetConfigError):
            return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid request"})
        retry = request.app[_LOGIN_LIMITER_KEY].take(user, source, time.monotonic())
        if retry is not None:
            response = _json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": "login rate limited"})
            response.headers["Retry-After"] = str(retry)
            return response
        try:
            snapshot = await asyncio.to_thread(store_sql.load_login_snapshot, user)
        except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
            return _incompatible_bridge_response()
        users_map = {} if snapshot.password_hash is None else {snapshot.username: snapshot.password_hash}
        authenticated = await asyncio.to_thread(lambda: auth.authenticate(user, password, users_map))
    else:
        authenticated = False
    if not authenticated:
        _audit(_rt(request), user if isinstance(user, str) else "?", "login", result="invalid")
        return _json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "invalid credentials"})
    if snapshot.backend == "sqlite":
        try:
            issued = await asyncio.to_thread(
                lambda: store_sql.finish_sqlite_login(
                    snapshot, native=native, now=_now(), secret=_SESSION_SECRET
                )
            )
        except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
            return _incompatible_bridge_response()
        if issued is None:
            _audit(_rt(request), user, "login", result="invalid")
            return _json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "invalid credentials"})
        token = issued.token
        active_v2 = issued.session_phase == store_sql.SESSION_PHASE_V2
    else:
        token = auth.make_session(user, now=_now(), secret=_SESSION_SECRET)
        active_v2 = False
    body = {"ok": True, "user": user}
    if native:
        body["token"] = token
    resp = _json(HTTPStatus.OK, body)
    if not (active_v2 and native):
        try:
            await consent_api.auth_transition(request, resp)
        except Exception as exc:
            return consent_api._failure(exc, "login_invalidation")
    _audit(_rt(request), user, "login", result="ok")
    if not (active_v2 and native):
        resp.set_cookie(_SESSION_COOKIE, token, max_age=int(auth.SESSION_TTL), httponly=True,
                        samesite="Strict", secure=_COOKIE_SECURE, path="/")
    return resp


def _logout_revocations(request) -> "tuple[list[tuple[str, str, int]], web.Response | None]":
    """``(jti, username, expiry)`` for each presented session (bearer AND cookie) that can be revoked,
    or the origin error that must be returned instead.

    Only HMAC-valid, unexpired envelopes that carry a ``jti`` qualify, so garbage input never writes a
    row; a jti-less legacy or v1 token cannot be revoked individually and keeps the old logout. With
    authentication off the secret is not a real key, so nothing is revoked. A revocable ambient cookie
    needs the core origin: otherwise the origin error is returned and the cookie is kept, so neither a
    same-site sibling can revoke a browser session nor a misrouted logout can report success while
    the session stays valid."""
    if not _AUTH_ENABLED:
        return [], None
    header = request.headers.get("Authorization", "")
    now = _now()
    found = {}
    candidates = [(header[len(_BEARER_PREFIX):], False)] if header.startswith(_BEARER_PREFIX) else []
    candidates.append((request.cookies.get(_SESSION_COOKIE, ""), True))
    for token, ambient in candidates:
        envelope = auth.decode_session(token, now=now, secret=_SESSION_SECRET)
        if envelope is None or envelope.jti is None:
            continue
        if ambient:
            origin_error = _check_core_origin(request)
            if origin_error is not None:
                return [], origin_error
        found[envelope.jti] = (envelope.jti, envelope.username, envelope.expiry)
    return list(found.values()), None


async def _logout(request):
    # Not audited: /api/logout is public (no session lookup in the middleware), so the actor would
    # always be "anonymous" — logout is low-value to attribute. Login (success/failure) is audited.
    # Possession of a validly signed session is the authority to revoke it (#408). The consent fence
    # runs first, so a failure there leaves the session unrevoked and usable. (A revocation failure
    # after it leaves any pending bank consent flow cancelled while the session stays valid; the user
    # restarts that flow. Accepted: fail-closed on the session matters more.) Revocation is the last
    # fallible step and fails closed: on any storage error the cookie is kept and the client is told
    # (503), so it never believes a still-valid session is gone.
    revocations, origin_error = _logout_revocations(request)
    if origin_error is not None:
        return origin_error
    resp = _json(HTTPStatus.OK, {"ok": True})
    try:
        await consent_api.auth_transition(request, resp)
    except Exception as exc:
        return consent_api._failure(exc, "logout_invalidation")
    if revocations:
        try:
            await asyncio.to_thread(store_sql.revoke_sessions, revocations, now=_now())
        except Exception as exc:
            log.warning("logout revocation unavailable: %s", type(exc).__name__)
            return _json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "logout_unavailable"})
    resp.del_cookie(_SESSION_COOKIE, path="/")
    return resp


async def _whoami(request):  # NOSONAR S7503: aiohttp route handlers must be coroutines (the framework awaits them)
    # The role is resolved once by the auth middleware (request[_ROLE_KEY]); both are None when auth is
    # off (loopback/dev), which the TS app reads as "fully open, no role gating".
    return _json(HTTPStatus.OK, {"user": request.get(_USER_KEY), "role": request.get(_ROLE_KEY)})


def _legacy_role_permissions(role):
    return {
        "viewer": store_sql._LEGACY_VIEWER_GRANTS,
        "operator": store_sql._LEGACY_OPERATOR_GRANTS,
        "admin": store_sql._LEGACY_ADMIN_GRANTS,
    }.get(role, frozenset())


# Internal marker: ``_me_capabilities`` emits ``delegated_budget`` only for a negotiated contract (#413).
_DELEGATED_BUDGET_KEY = "delegated_budget"
_DELEGATED_RECEIPTS_CURRENT_KEY = "_delegated_receipts_current"
# Internal marker: the 0.95.0 projection of ``delegated_budget`` (budget.edit delegable, ``can_edit``) (#432).
_DELEGATED_BUDGET_EDIT_KEY = "_delegated_budget_edit"
# Internal marker: whether GET /api/alarm/devices answers this session with at least its own phones (#555).
_ALARM_OWN_DEVICES_KEY = "_alarm_own_devices"


def _delegated_budget_projection(permissions, budget_enabled: bool, receipts_enabled: bool) -> "dict | None":
    if not permissions:
        return None
    return {
        "permissions": sorted(permissions),
        "can_view": budget_enabled and "budget.view" in permissions,
        "can_use_receipts": receipts_enabled and bool(permissions & authz.LEGACY_RECEIPT_PERMISSIONS),
    }


def _capability_payload(actor: str, state: store_sql.AuthState) -> dict:
    if state.backend == "json":
        installation = _legacy_role_permissions(state.role)
        own = {
            "permissions": sorted(store_sql._LEGACY_SELF_BUDGET_GRANTS),
            "can_view": False, "can_use_receipts": False, "can_manage_devices": False,
        } if state.role == _ADMIN else None
        return {
            "user": actor, "actor_tag": budget_api.actor_digest(actor),
            "installation_permissions": sorted(installation), "own_budget": own,
            "delegated_receipts": None, "household_available": False,
        }

    budget_enabled = os.environ.get("HESTIA_BUDGET_HTTP_ENABLED") == "1"
    receipts_enabled = budget_enabled and device_token.receipts_enabled()
    analytics_enabled = budget_enabled and os.environ.get("HESTIA_BUDGET_ANALYTICS_ENABLED") == "1"
    household_enabled = analytics_enabled
    with store_sql.authorization_snapshot() as session:
        authoritative = session.get(AppMeta, "users_authoritative") is not None
        delegated = delegated_current = delegated_budget = delegated_edit = None
        if state.policy_phase == authz.POLICY_PHASE_LEGACY:
            installation = _legacy_role_permissions(state.role)
            legacy_owner = authoritative and state.role == _ADMIN
            alarm_own_devices = state.role in (_ADMIN, _OPERATOR)
            own_permissions = store_sql._LEGACY_SELF_BUDGET_GRANTS if legacy_owner else frozenset()
            own = {
                "permissions": sorted(own_permissions),
                "can_view": legacy_owner and budget_enabled,
                "can_use_receipts": legacy_owner and receipts_enabled,
                "can_manage_devices": legacy_owner and receipts_enabled,
            } if legacy_owner else None
        else:
            installation = authz.effective_permissions(session, actor)
            alarm_own_devices = (
                alarm.manager_permitted(session, actor, alarm.PERMISSION_CONTROL)
                or alarm.permitted(session, actor, alarm.PERMISSION_VIEW)
                or alarm.permitted(session, actor, alarm.PERMISSION_REPORT)
            )
            active_owner = authz.is_active_budget_owner(session, actor)
            own_permissions = (
                authz.effective_permissions(session, actor, owner=actor)
                if active_owner else frozenset()
            )
            own = {
                "permissions": sorted(own_permissions),
                "can_view": budget_enabled and "budget.view" in own_permissions,
                "can_use_receipts": receipts_enabled and bool(own_permissions & authz.LEGACY_RECEIPT_PERMISSIONS),
                "can_manage_devices": receipts_enabled,
            } if active_owner else None
            # Unnegotiated callers keep the pre-0.87.0 projection byte for byte (#413).
            delegated, delegated_current = (
                {"permissions": sorted(permissions), "can_use": receipts_enabled} if permissions else None
                for permissions in (
                    authz.delegated_receipt_permissions(session, actor, legacy=True),
                    authz.delegated_receipt_permissions(session, actor),
                )
            )
            # Negotiated below 0.95.0, budget.edit stays self-only in this projection, byte for byte (#432).
            delegated_budget = _delegated_budget_projection(
                authz.delegated_budget_permissions(session, actor, edit=False), budget_enabled, receipts_enabled,
            )
            edit_permissions = authz.delegated_budget_permissions(session, actor)
            delegated_edit = _delegated_budget_projection(edit_permissions, budget_enabled, receipts_enabled)
            if delegated_edit is not None:
                delegated_edit["can_edit"] = analytics_enabled and "budget.edit" in edit_permissions
        payload = {
            "user": actor,
            "actor_tag": budget_api.actor_digest(actor),
            "installation_permissions": sorted(installation),
            "own_budget": own,
            "delegated_receipts": delegated,
            "household_available": household_enabled and authz.household_available(session, actor),
        }
    if delegated_budget is not None:
        payload[_DELEGATED_BUDGET_KEY] = delegated_budget
    payload[_DELEGATED_BUDGET_EDIT_KEY] = delegated_edit
    payload[_DELEGATED_RECEIPTS_CURRENT_KEY] = delegated_current
    payload[_ALARM_OWN_DEVICES_KEY] = alarm_own_devices
    return payload


async def _me_capabilities(request):
    actor = request.get(_USER_KEY)
    if actor is None:
        installation = sorted(
            pid for pid, spec in authz.CATALOG.items()
            if spec.storage_scope == "installation" and not spec.protected
        )
        payload = {
            "user": None, "actor_tag": None, "installation_permissions": installation, "own_budget": None,
            "delegated_receipts": None, "household_available": False,
        }
    else:
        try:
            state = await asyncio.to_thread(store_sql.load_auth_state, actor)
            if not state.enabled:
                return _empty(HTTPStatus.UNAUTHORIZED)
            payload = await asyncio.to_thread(_capability_payload, actor, state)
        except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
            return _incompatible_bridge_response()
    delegated_budget = payload.pop(_DELEGATED_BUDGET_KEY, None)
    delegated_edit = payload.pop(_DELEGATED_BUDGET_EDIT_KEY, None)
    delegated_current = payload.pop(_DELEGATED_RECEIPTS_CURRENT_KEY, None)
    alarm_own_devices = payload.pop(_ALARM_OWN_DEVICES_KEY, False)
    try:
        version = _contract_version(request)
    except ValueError:
        version = (0, 0, 0)  # like /api/auth/features: an invalid version gets the unversioned payload
    if version >= api_contract.DELEGATED_BUDGET_VERSION:
        edit = version >= api_contract.DELEGATED_EDIT_VERSION
        payload[_DELEGATED_BUDGET_KEY] = delegated_edit if edit else delegated_budget
        payload["delegated_receipts"] = delegated_current
    if version >= api_contract.ALARM_OWN_DEVICES_VERSION:
        payload["alarm_own_devices"] = alarm_own_devices
    response = _json(HTTPStatus.OK, payload)
    response.headers["Cache-Control"] = "no-store"
    return response


def _auth_error(status: int, code: str, *, retry: "int | None" = None):
    response = _json(status, {"error": {"code": code}})
    response.headers.update(budget_api.PRIVATE_HEADERS)
    if retry is not None:
        response.headers["Retry-After"] = str(retry)
    return response


def _native_session_required():
    return _auth_error(HTTPStatus.UNAUTHORIZED, "native_session_required")


def _qr_configured_origin() -> "str | None":
    return _canonical_https_origin(os.environ.get("HESTIA_PUBLIC_ORIGIN"), allow_trailing_slash=True)


def _trusted_forwarded_https(request) -> bool:
    if request.headers.getall("X-Forwarded-Proto", []) != ["https"]:
        return False
    try:
        networks = consent_context._networks(os.environ)
        peer = ipaddress.ip_address(request.remote or "")
    except (ValueError, BudgetConfigError):
        return False
    return any(peer in network for network in networks)


def _qr_public_transport(request, configured: str) -> bool:
    hosts = request.headers.getall("Host", [])
    expected = _canonical_origin_tuple(configured)
    if len(hosts) != 1 or expected is None or _canonical_origin_tuple("https://" + hosts[0]) != expected:
        return False
    if "X-Forwarded-Proto" in request.headers:
        return _trusted_forwarded_https(request)
    return request.secure


def _native_auth_available() -> bool:
    if not _AUTH_ENABLED or os.environ.get("HESTIA_PERSIST", "json").lower() != "sqlite":
        return False
    try:
        with store_sql.authorization_snapshot() as session:
            return (
                store_sql.auth_session_phase(session) == store_sql.SESSION_PHASE_V2
                and session.get(AppMeta, store_sql._USERS_AUTHORITATIVE) is not None
            )
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return False


async def _qr_code(request):
    configured = _qr_configured_origin()
    if configured is None:
        return _auth_error(HTTPStatus.SERVICE_UNAVAILABLE, "auth_origin_unavailable")
    body, error = await _read_json_body(request, reject_duplicates=True)
    if error:
        return _auth_error(body.status, "qr_invalid_request")
    supplied = _canonical_https_origin(body.get("origin")) if isinstance(body, dict) and set(body) == {"origin"} else None
    origins = request.headers.getall("Origin", [])
    if supplied != configured or len(origins) != 1 or _canonical_https_origin(origins[0]) != configured:
        return _auth_error(HTTPStatus.BAD_REQUEST, "qr_origin_mismatch")
    ctx = request.get(_SESSION_CONTEXT_KEY)
    if ctx is None:
        return _auth_error(HTTPStatus.UNAUTHORIZED, _BROWSER_SESSION_REQUIRED)
    if not _session_credential_current(ctx):
        return _auth_error(HTTPStatus.UNAUTHORIZED, _BROWSER_SESSION_UPGRADE_REQUIRED)
    if not budget_api.expected_actor_matches(request, ctx.username):
        return _auth_error(HTTPStatus.CONFLICT, "budget_actor_changed")
    try:
        payload = await asyncio.to_thread(
            auth_qr.issue, ctx.username, configured, ctx.generation, now=_now(), secret=_SESSION_SECRET,
        )
    except auth_qr.QrLoginError as exc:
        return _auth_error(exc.status, exc.code)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return _incompatible_bridge_response(request)
    response = _json(HTTPStatus.OK, {"qr_payload": payload})
    response.headers.update(budget_api.PRIVATE_HEADERS)
    return response


async def _qr_redeem(request):
    if "Cookie" in request.headers or "Authorization" in request.headers:
        return _auth_error(HTTPStatus.BAD_REQUEST, "qr_auth_ambiguous")
    configured = _qr_configured_origin()
    if configured is None:
        return _auth_error(HTTPStatus.SERVICE_UNAVAILABLE, "auth_origin_unavailable")
    retry = auth_qr.redeem_limited(device_token.client_ip(request), time.monotonic())
    if retry is not None:
        return _auth_error(HTTPStatus.TOO_MANY_REQUESTS, "qr_rate_limited", retry=retry)
    body, error = await _read_json_body(request, reject_duplicates=True)
    if error:
        return _auth_error(body.status, "qr_invalid_request")
    if not isinstance(body, dict) or set(body) != {"origin", "code"}:
        return _auth_error(HTTPStatus.UNAUTHORIZED, "qr_code_invalid")
    if body["origin"] != configured or not _qr_public_transport(request, configured):
        return _auth_error(HTTPStatus.BAD_REQUEST, "qr_origin_mismatch")
    code = auth_qr.normalize_code(body["code"])
    if code is None:
        return _auth_error(HTTPStatus.UNAUTHORIZED, "qr_code_invalid")
    retry = auth_qr.redeem_global_limited(time.monotonic())
    if retry is not None:
        return _auth_error(HTTPStatus.TOO_MANY_REQUESTS, "qr_rate_limited", retry=retry)
    try:
        result = await alarm.run_quorum_write(auth_qr.redeem, configured, code, now=_now(), secret=_SESSION_SECRET)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return _incompatible_bridge_response(request)
    if result is None:
        return _auth_error(HTTPStatus.UNAUTHORIZED, "qr_code_invalid")
    response = _json(HTTPStatus.OK, result)
    response.headers.update(budget_api.PRIVATE_HEADERS)
    return response


def _exchange_disabled_error(*, presence_without_budget: bool, budget_http: bool, receipts: bool):
    if presence_without_budget:
        return None
    if not budget_http:
        return _auth_error(HTTPStatus.NOT_FOUND, "budget_disabled")
    if not receipts:
        return _auth_error(HTTPStatus.NOT_FOUND, "budget_receipts_disabled")
    return None


async def _device_exchange(request):
    ctx = request.get(_SESSION_CONTEXT_KEY)
    if (
        ctx is None or ctx.carrier != "bearer" or ctx.version != 2
        or ctx.purpose not in {auth.SESSION_PURPOSE_NATIVE, auth.SESSION_PURPOSE_NATIVE_QR}
        or ctx.session_phase != store_sql.SESSION_PHASE_V2
    ):
        return _native_session_required()
    try:
        version = _contract_version(request)
    except ValueError:
        version = (0, 0, 0)
    presence_without_budget = version >= api_contract.PRESENCE_ONLY_EXCHANGE_VERSION
    budget_http = device_token.budget_http_enabled()
    receipts = device_token.receipts_enabled()
    disabled_error = _exchange_disabled_error(
        presence_without_budget=presence_without_budget, budget_http=budget_http, receipts=receipts,
    )
    if disabled_error is not None:
        return disabled_error
    invalid_request = "budget_invalid_request"
    body, error = await _read_json_body(request, 4096, reject_duplicates=True)
    if error:
        return _auth_error(body.status, invalid_request)
    if not _session_credential_current(ctx):
        return _native_session_required()
    if (
        not isinstance(body, dict) or "device_name" not in body
        or not set(body) <= {"device_name", "prior_token", "presence_opt_in"}
    ):
        return _auth_error(HTTPStatus.BAD_REQUEST, invalid_request)
    prior = body.get("prior_token")
    if prior is not None and (not isinstance(prior, str) or not prior):
        return _auth_error(HTTPStatus.BAD_REQUEST, invalid_request)
    if "presence_opt_in" in body and (
        version < api_contract.ALARM_PRESENCE_VERSION or type(body["presence_opt_in"]) is not bool
    ):
        return _auth_error(HTTPStatus.BAD_REQUEST, invalid_request)
    try:
        result = await alarm.run_quorum_write(
            lambda: device_token.open_store(session_secret=_SESSION_SECRET).exchange(
                ctx.username, body["device_name"], prior, generation=ctx.generation, jti=ctx.jti,
                session_expires_at=ctx.expiry,
                delegated=version >= api_contract.DELEGATED_BUDGET_VERSION,
                edit=version >= api_contract.DELEGATED_EDIT_VERSION,
                presence_opt_in=body.get("presence_opt_in", False),
                renew=version >= api_contract.PHONE_RENEWAL_VERSION,
                retry_renewal=version >= api_contract.PHONE_RENEWAL_RETRY_VERSION,
                extend_hard_ttl=version >= api_contract.CREDENTIAL_RENEW_LIMIT_VERSION,
                presence_without_budget=presence_without_budget,
                budget_enabled=budget_http and receipts,
            ),
        )
    except device_token.DeviceTokenError as exc:
        return _auth_error(exc.status, exc.code)
    except BudgetUsersBackendRequired:
        return _auth_error(HTTPStatus.FORBIDDEN, "budget_forbidden")
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return _incompatible_bridge_response(request)
    response = _json(HTTPStatus.OK, result)
    response.headers.update(budget_api.PRIVATE_HEADERS)
    return response


def _negotiated_auth_feature_flags(version, *, native_auth: bool, native_receipts: bool, exchange_available: bool) -> dict:
    flags = {}
    if version >= api_contract.RECEIPT_DEVICE_TRANSACTION_SEARCH_VERSION:
        receipt_device_matching = (
            _AUTH_ENABLED and os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite"
            and device_token.budget_http_enabled() and device_token.receipts_enabled()
        )
        flags["receipt_device_transaction_search"] = receipt_device_matching
        if version >= api_contract.RECEIPT_DEVICE_EVIDENCE_VERSION:
            flags["receipt_device_evidence"] = receipt_device_matching
    if version >= api_contract.RECEIPT_DEVICE_GROUP_DETAIL_VERSION:
        flags["receipt_device_group_detail"] = native_receipts
    if version >= api_contract.DELEGATED_BUDGET_VERSION:
        flags["budget_delegated_read"] = native_receipts
    if version >= api_contract.DELEGATED_EDIT_VERSION:
        # Native budget.edit writes (#432): device tokens exchanged at 0.95.0 or later may carry budget.edit.
        flags["budget_native_edit"] = (
            native_receipts and os.environ.get("HESTIA_BUDGET_ANALYTICS_ENABLED") == "1"
        )
    if version >= api_contract.PHONE_RENEWAL_VERSION:
        flags["device_token_renewal"] = exchange_available
    if version >= api_contract.PHONE_RENEWAL_RETRY_VERSION:
        flags["device_token_renewal_retry"] = exchange_available
    if version >= api_contract.CREDENTIAL_RENEW_LIMIT_VERSION:
        flags["device_token_hard_ttl_renewal"] = exchange_available
    if version >= api_contract.PRESENCE_ONLY_EXCHANGE_VERSION:
        flags["device_token_presence_only"] = native_auth
    return flags


async def _auth_features(request):
    calendar_instances = any(
        route.method == "GET" and route.resource.canonical == "/api/calendars/instances"
        for route in request.app.router.routes()
    )
    native_auth = _native_auth_available()
    qr_origin = _qr_configured_origin() if native_auth else None
    if qr_origin is not None and len(qr_origin.encode("ascii")) > auth_qr.MAX_ORIGIN_BYTES:
        qr_origin = None
    features = ["capabilities"]
    if qr_origin is not None:
        features.append("qr_login")
    try:
        version = _contract_version(request)
    except ValueError:
        version = (0, 0, 0)
    presence_only_exchange = version >= api_contract.PRESENCE_ONLY_EXCHANGE_VERSION
    native_receipts = native_auth and device_token.budget_http_enabled() and device_token.receipts_enabled()
    exchange_available = native_auth if presence_only_exchange else native_receipts
    if exchange_available:
        features.append("device_exchange")
    if native_receipts:
        features.append("budget_native_read")
    if calendar_instances:
        features.append("calendar_instances")
    payload = {
        "auth_contract": 2, "features": features, "qr_origin": qr_origin,
        **_negotiated_auth_feature_flags(
            version, native_auth=native_auth, native_receipts=native_receipts, exchange_available=exchange_available,
        ),
    }
    response = _json(HTTPStatus.OK, payload)
    response.headers["Cache-Control"] = "no-store"
    return response


async def _audit_feed(request):
    """GET /api/audit — recent audit-log rows (newest first), auth-gated like every /api/* route."""
    rt = _rt(request)
    if rt.audit_engine is None:                  # audit backend not wired (bare runtime) → empty feed
        return _json(HTTPStatus.OK, {"events": []})
    try:
        version = _contract_version(request)
    except ValueError:
        version = (0, 0, 0)
    # An older client would show the rows it doesn't know as raw codes.
    known = []
    if version < api_contract.ALARM_IDLE_VERSION:
        known.append(alarm.auto_idle_audit().is_not(True))
    if version < api_contract.ALARM_MEMBERS_VERSION:
        known.append(alarm.member_audit().is_not(True))
    if version < api_contract.ALARM_CREDENTIAL_VERSION:
        known.append(alarm.credential_audit().is_not(True))
    actor = request.get(_USER_KEY)
    can_alarm = False
    can_presence = not _AUTH_ENABLED
    manager = False
    if actor is not None:
        try:
            state = await asyncio.to_thread(store_sql.load_auth_state, actor)
            if state.policy_phase == authz.POLICY_PHASE_LEGACY:
                manager = can_alarm = can_presence = state.role == _ADMIN
            else:
                manager = await asyncio.to_thread(_catalog_request_allowed, actor, "GET", _PATH_USERS)
                can_presence = await asyncio.to_thread(_presence_view_allowed, actor)
                can_alarm = manager and can_presence
        except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
            return _incompatible_bridge_response()
        except _AUTH_DB_ERRORS as exc:
            return _auth_database_unavailable(request, exc)
    if not can_presence:
        known.append(store_sql.household_audit_excluded())
    events = await asyncio.get_running_loop().run_in_executor(
        None, lambda: store_sql.recent_audit(rt.audit_engine, where=known))
    if actor is not None:
        if not manager:  # who gets or loses a permission is for user administrators only
            events = [mcp_automations.without_values(event) for event in events
                      if event["action"] != "user_grants"
                      and (event["action"], event.get("detail")) != ("mcp_client_revoke", mcp_oauth.REASON_PERMISSION)]
        # connector tool calls: your own, or everybody's for a user administrator
        calls = await asyncio.to_thread(store_sql.recent_tool_calls, rt.audit_engine, actor=None if manager else actor)
        if not can_presence:
            calls = [call for call in calls if not automations_mod.is_household_audit(call)]
        events = sorted(events + calls, key=lambda event: event["id"], reverse=True)[:store_sql.AUDIT_FEED_ROWS]
    if not can_alarm:
        events = [event for event in events if not str(event.get("action", "")).startswith("alarm_")]
    return _json(HTTPStatus.OK, {"events": events})


def _can_view_presence_in_session(session, actor: str) -> bool:
    if authz.policy_phase(session) == authz.POLICY_PHASE_LEGACY:
        return authz.project_legacy_role(session, actor) == _ADMIN
    return alarm.permitted(session, actor, alarm.PERMISSION_VIEW)


def _presence_view_allowed(actor: str) -> bool:
    with store_sql.authorization_snapshot() as session:
        return _can_view_presence_in_session(session, actor)


async def _request_may_view_presence(request) -> bool:
    if not _AUTH_ENABLED:
        return True
    actor = request.get(_USER_KEY)
    if actor is None:
        return False
    if os.environ.get("HESTIA_PERSIST", "json").lower() != "sqlite":
        return request.get(_ROLE_KEY) == _ADMIN
    return await asyncio.to_thread(_presence_view_allowed, actor)


async def _rf433_feed(request):  # NOSONAR S7503: aiohttp route handlers must be coroutines (the framework awaits them)
    """GET /api/rf433 — every 433 MHz device hestia has decoded (discovery), newest-seen first;
    auth-gated like every /api/* route. Display-only; empty until the local-433 feeder is running."""
    return _json(HTTPStatus.OK, {"devices": _rt(request).rf433.snapshot()})


async def _db_stats(_request):
    """GET /api/db/stats — SQLite file size + row counts, auth-gated like every /api/* route."""
    stats = await asyncio.get_running_loop().run_in_executor(None, store_sql.db_stats)
    return _json(HTTPStatus.OK, stats)


async def _settings(request):
    """GET /api/settings — persisted UI settings for the logged-in user, when SQLite owns prefs."""
    user = request.get(_USER_KEY)
    if user is None:
        return _json(HTTPStatus.OK, dict(_EMPTY_SETTINGS))
    settings = await asyncio.get_running_loop().run_in_executor(None, lambda: store_sql.get_user_settings(user))
    return _json(HTTPStatus.OK, settings if settings is not None else dict(_EMPTY_SETTINGS))


def _settings_error(body) -> "str | None":
    if not isinstance(body, dict):
        return _BODY_NOT_OBJECT
    locale = body.get("locale")
    if locale is not None and not (isinstance(locale, str) and len(locale) <= 35):
        return "locale must be a string ≤ 35 chars"
    scale = body.get("temp_scale")
    if scale is not None and not (isinstance(scale, str) and scale in _TEMP_SCALES):
        return "temp_scale must be one of C, F, K"
    theme = body.get("theme")
    if theme is not None and not isinstance(theme, str):
        return "theme must be a string or null"
    if "preferred_languages" in body:
        try:
            validate_languages(body["preferred_languages"])
        except ValueError:
            return "preferred_languages must be an ordered unique list of supported languages or null"
    return None


def _settings_update_fields(body) -> dict:
    # Pass only the fields actually present so the store's single-transaction upsert preserves the
    # rest (no read-merge-write race between two concurrent partial POSTs).
    return {k: body[k] for k in ("locale", "temp_scale", "theme", "preferred_languages") if k in body}


async def _persist_user_settings(request, user: str, body: dict) -> None:
    fields = _settings_update_fields(body)
    wrote = await asyncio.get_running_loop().run_in_executor(
        None, lambda: store_sql.set_user_settings(user, **fields))
    if wrote:
        _audit(_rt(request), user, "settings",
               detail=f"locale={body.get('locale')},scale={body.get('temp_scale')}")


async def _settings_set(request):
    """POST /api/settings — best-effort server sync for local-first UI preferences."""
    body, err = await _read_json_body(request)
    if err:
        return body
    error = _settings_error(body)
    if error is not None:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": error})

    user = request.get(_USER_KEY)
    if user is not None:
        await _persist_user_settings(request, user, body)
    return _json(HTTPStatus.OK, {"ok": True})


_WHOLE_HOME_FIELDS = {"node", "exclude", "ep"}   # allowlist for POST /api/whole-home (ep = one gang)


async def _inactive_devices(request):  # NOSONAR S7503: aiohttp route handlers must be coroutines (the framework awaits them)
    """GET /api/inactive-devices — the devices that /api/discovery leaves out, and the air conditioning. Admin."""
    try:
        version = _contract_version(request)
    except ValueError as exc:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    rt = _rt(request)
    inactive = is_inactive(rt.registry, KLIMA_KEY)
    klima = {"available": bool(KLIMA), "inactive": inactive, "file": KLIMA_IR_FILE}
    if version >= api_contract.INACTIVE_KLIMA_ALIASES_VERSION and _proxy.KLIMA_IR_ALIASES:
        klima["aliases"] = list(_proxy.KLIMA_IR_ALIASES)
    return _json(HTTPStatus.OK, {
        "devices": _merged_discovery(rt, inactive=True),
        "klima": klima,
    })


def _mark_error(body, mark: str) -> "str | None":
    """What is wrong with the body of a request that sets ``mark`` on a target."""
    if not isinstance(body, dict):
        return _BODY_NOT_OBJECT
    unknown = set(body) - {"target", mark}
    if unknown:
        return f"unknown field(s): {sorted(unknown)}"
    target = body.get("target")
    if target != KLIMA_KEY and (type(target) is not int or not 0 <= target <= 255):
        return f"target must be an integer 0..255 or {KLIMA_KEY!r}"
    if not isinstance(body.get(mark), bool):
        return f"{mark} must be a boolean"
    return None


async def _inactive_set(request):
    """POST /api/inactive-devices — mark a device or the air conditioning as inactive, or active again. Admin."""
    body, err = await _read_json_body(request)
    if err:
        return body
    error = _mark_error(body, "inactive")
    if error is not None:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": error})
    return await _dispatch_op(_rt(request), {"op": "inactive_set", **body}, actor=_actor(request))


async def _assistant_devices(request):  # NOSONAR S7503: aiohttp route handlers must be coroutines (the framework awaits them)
    """GET /api/assistant-devices — what an admin may allow assistants to control, and what is allowed. Admin."""
    try:
        contract = _contract_version(request)
    except ValueError as exc:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    rt = _rt(request)
    targets = _proxy.assistant_targets(rt)
    multi = (_proxy.assistant_multi_channel_targets(rt)
             if contract >= api_contract.ASSISTANT_MULTI_CHANNEL_VERSION
             else {})
    modes = (_proxy.assistant_channel_mode_targets(rt)
             if contract >= api_contract.ASSISTANT_CHANNELS_VERSION
             else {})
    return _json(HTTPStatus.OK, {"targets": [
        {"target": target, "allowed": allowed,
         **({"multi_channel": multi[target]} if target in multi else {}),
         **({"channel_mode": modes[target]} if target in modes else {})}
        for target, allowed in targets.items()
    ]})


def _assistant_set_error(body, *, allow_multi_channel: bool = True, allow_channel_mode: bool = True) -> "str | None":
    if not allow_multi_channel:
        return _mark_error(body, "allowed")
    if not isinstance(body, dict):
        return _BODY_NOT_OBJECT
    allowed_keys = {"target", "allowed", "multi_channel"}
    if allow_channel_mode:
        allowed_keys.add("channel_mode")
    unknown = set(body) - allowed_keys
    if unknown:
        return f"unknown field(s): {sorted(unknown)}"
    target = body.get("target")
    if target != KLIMA_KEY and (type(target) is not int or not 0 <= target <= 255):
        return f"target must be an integer 0..255 or {KLIMA_KEY!r}"
    if "allowed" not in body and "multi_channel" not in body and "channel_mode" not in body:
        return "allowed, multi_channel, and/or channel_mode is required"
    if "allowed" in body and not isinstance(body["allowed"], bool):
        return "allowed must be a boolean"
    if "multi_channel" in body and "channel_mode" in body:
        return "pass multi_channel or channel_mode, not both"
    if "multi_channel" in body and (not isinstance(body["multi_channel"], bool) or target == KLIMA_KEY):
        return "multi_channel must be a boolean on a device node"
    if "channel_mode" in body and (body["channel_mode"] not in _proxy._CHANNEL_MODES or target == KLIMA_KEY):
        return "channel_mode must be 'one', 'two', or 'unknown' on a device node"
    return None


async def _assistant_set(request):
    """POST /api/assistant-devices — allow assistants to control a device or the air conditioning, or set channels. Admin."""
    try:
        contract = _contract_version(request)
    except ValueError as exc:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    body, err = await _read_json_body(request)
    if err:
        return body
    error = _assistant_set_error(
        body,
        allow_multi_channel=contract >= api_contract.ASSISTANT_MULTI_CHANNEL_VERSION,
        allow_channel_mode=contract >= api_contract.ASSISTANT_CHANNELS_VERSION,
    )
    if error is not None:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": error})
    return await _dispatch_op(_rt(request), {"op": "assistant_set", **body}, actor=_actor(request))


def _excluded_endpoints(entry: dict) -> "list[int]":
    """The gang numbers this node has opted out (truthy ``endpoint_exclude`` keys), sorted."""
    return sorted(int(k) for k, v in (entry.get("endpoint_exclude") or {}).items() if v)


async def _whole_home(request):  # NOSONAR S7503: aiohttp route handlers must be coroutines (the framework awaits them)
    """GET /api/whole-home — what is opted out of the house-wide "all lights / all blinds" sweeps:
    whole nodes (``excluded_nodes``) and single gangs of multi-gang switches (``excluded_endpoints``,
    node → gang numbers). Registry-only: deliberately kept OFF the DeviceInfo wire shape (so adding
    it never breaks a strictly-decoding pinned native client); the admin panel reads it here. Admin."""
    nodes = _rt(request).registry.nodes
    excluded = sorted(int(n) for n, e in nodes.items() if n.isdigit() and e.get("exclude_from_all"))
    endpoints = {n: eps for n, e in nodes.items() if n.isdigit() and (eps := _excluded_endpoints(e))}
    return _json(HTTPStatus.OK, {"excluded_nodes": excluded, "excluded_endpoints": endpoints})


def _whole_home_error(body) -> "str | None":
    if not isinstance(body, dict):
        return _BODY_NOT_OBJECT
    unknown = set(body) - _WHOLE_HOME_FIELDS
    if unknown:
        return f"unknown field(s): {sorted(unknown)}"
    node = body.get("node")
    if not isinstance(node, int) or isinstance(node, bool) or not 0 <= node <= 255:
        return "node must be an integer 0..255"
    if not isinstance(body.get("exclude"), bool):
        return "exclude must be a boolean"
    ep = body.get("ep")
    if ep is not None and (not isinstance(ep, int) or isinstance(ep, bool) or ep not in (1, 2)):
        return "ep must be the integer 1 or 2"      # one gang of a 2-gang switch (same as /api/control)
    return None


async def _whole_home_set(request):
    """POST /api/whole-home — opt one device (or, with ``ep``, one GANG of a multi-gang switch) in
    (exclude=false) / out (exclude=true) of the house-wide "all" sweeps. Admin. Registry-only, so it
    never changes the DeviceInfo wire shape."""
    body, err = await _read_json_body(request)
    if err:
        return body
    error = _whole_home_error(body)
    if error is not None:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": error})
    op = {"op": "whole_home_set", "node": body["node"], "exclude": body["exclude"]}
    if body.get("ep") is not None:
        op["ep"] = body["ep"]
    return await _dispatch_op(_rt(request), op, actor=_actor(request))


async def _room_icons(_request):
    """GET /api/rooms/icons — shared per-room emoji map from SQLite AppMeta."""
    icons = await asyncio.get_running_loop().run_in_executor(None, store_sql.get_room_icons)
    return _json(HTTPStatus.OK, icons)


def _room_icon_error(body) -> "str | None":
    if not isinstance(body, dict):
        return _BODY_NOT_OBJECT
    room = body.get("room")
    if not isinstance(room, str) or len(room) > 64:
        return "room must be a string ≤ 64 chars"
    icon = body.get("icon")
    if not isinstance(icon, str) or len(icon) > 16:
        return "icon must be a string ≤ 16 chars"
    return None


async def _persist_room_icon(request, user: str, body: dict) -> None:
    wrote = await asyncio.get_running_loop().run_in_executor(
        None, lambda: store_sql.set_room_icon(body["room"], body["icon"]))
    if wrote:
        _audit(_rt(request), user, "room_icon", target=body["room"])


async def _room_icon_set(request):
    """POST /api/rooms/icons — set/clear one shared room emoji, best-effort."""
    body, err = await _read_json_body(request)
    if err:
        return body
    error = _room_icon_error(body)
    if error is not None:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": error})

    user = request.get(_USER_KEY)
    if user is not None:
        await _persist_room_icon(request, user, body)
    return _json(HTTPStatus.OK, {"ok": True})


# ---- user management (#PR-D): own-password change + admin user administration -------------------
# The SERVER is the security boundary. Floors: /api/me/password = any signed-in user (verifies the
# current password); every /api/users* route = admin (the middleware enforces it before these run).
# All require the SQLite users backend (roles/disable live there) → 409 otherwise. Self-targeting is
# blocked on the legacy admin verbs. Grant editing allows ordinary self-edit but protects the caller's
# own system.manage_users grant and the last enabled manager.

_MIN_PASSWORD = 8
_MAX_PASSWORD = 1024


def _username_error(username) -> "str | None":
    """Validate a username for account creation. ``|`` is forbidden because the session token is
    ``username|expiry`` (a ``|`` would corrupt parsing); ``/`` mirrors the JSON-store CLI guard."""
    if not isinstance(username, str) or not username or len(username) > 64 or "|" in username or "/" in username:
        return "invalid username (non-empty, ≤ 64 chars, no '|' or '/')"
    return None


def _password_error(password) -> "str | None":
    if not isinstance(password, str) or len(password) < _MIN_PASSWORD:
        return f"password must be a string of at least {_MIN_PASSWORD} characters"
    if len(password) > _MAX_PASSWORD:
        return f"password must be ≤ {_MAX_PASSWORD} characters"
    return None


async def _users_backend_ready() -> bool:
    """True when SQLite owns the users store (roles + disable + DB writes are meaningful)."""
    return await asyncio.get_running_loop().run_in_executor(None, store_sql.users_db_authoritative)


def _requires_sqlite():
    """A FRESH 409 response (a Response can't be reused across requests) for user-management endpoints
    hit while the JSON backend is active — roles / disable / DB writes only exist under SQLite."""
    return _json(HTTPStatus.CONFLICT,
                 {"ok": False, "error": "user management requires the SQLite backend"})


def _user_outcome(outcome: str):
    """Map a store mutation outcome to an error response, or ``None`` when it succeeded (``"ok"``)."""
    if outcome == "ok":
        return None
    if outcome == "not_found":
        return _json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "no such user"})
    if outcome == "exists":
        return _json(HTTPStatus.CONFLICT, {"ok": False, "error": "a user with that name already exists"})
    if outcome == "last_admin":
        return _json(HTTPStatus.CONFLICT,
                     {"ok": False, "error": "refused: that would leave no enabled admin"})
    if outcome == "legacy_role_changes_disabled":
        return _json(HTTPStatus.CONFLICT, {"ok": False, "error": "legacy_role_changes_disabled"})
    return _json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "unexpected error"})


async def _me_password(request):
    """POST /api/me/password — the signed-in user changes their OWN password. Verifies the CURRENT
    password (so a stolen cookie alone can't change it) before writing the new scrypt hash."""
    body, err = await _read_json_body(request)
    if err:
        return body
    user = request.get(_USER_KEY)
    if user is None:                                   # auth-off / no session → nothing to change
        return _json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "not signed in"})
    current = body.get("current") if isinstance(body, dict) else None
    new = body.get("new") if isinstance(body, dict) else None
    perror = _password_error(new)
    if perror is not None:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": perror})
    if not isinstance(current, str):
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "current password is required"})
    loop = asyncio.get_running_loop()
    if not await _users_backend_ready():
        return _requires_sqlite()
    snapshot = await loop.run_in_executor(None, lambda: store_sql.load_login_snapshot(user))
    users_map = {} if snapshot.password_hash is None else {snapshot.username: snapshot.password_hash}
    verified = await loop.run_in_executor(
        None, lambda: auth.authenticate(user, current, users_map))
    if not verified:
        _audit(_rt(request), user, "password", result="invalid")
        return _json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "current password is incorrect"})
    new_hash = await loop.run_in_executor(None, lambda: auth.hash_password(new))
    wrote = await alarm.run_quorum_write(
        store_sql.set_user_password,
        user,
        new_hash,
        expected_hash=snapshot.password_hash,
        expected_generation=snapshot.generation,
    )
    if not wrote:                                      # account vanished between verify and write
        return _json(HTTPStatus.CONFLICT, {"ok": False, "error": "account no longer exists"})
    _audit(_rt(request), user, "password", result="ok")
    return _json(HTTPStatus.OK, {"ok": True})


async def _users_list(request):
    """GET /api/users — admin: every account's username / role / disabled (NEVER the password hash)."""
    if not await _users_backend_ready():
        return _requires_sqlite()
    users = await asyncio.get_running_loop().run_in_executor(None, store_sql.list_users)
    return _json(HTTPStatus.OK, {"users": users})


_GRANT_ERROR_STATUS = {
    "users_not_authoritative": HTTPStatus.CONFLICT,
    "catalog_not_active": HTTPStatus.CONFLICT,
    "manage_users_required": HTTPStatus.FORBIDDEN,
    "not_found": HTTPStatus.NOT_FOUND,
    "user_disabled": HTTPStatus.CONFLICT,
    "self_manage_users": HTTPStatus.FORBIDDEN,
    "last_admin": HTTPStatus.CONFLICT,
}


def _grant_editor_error(error: store_sql.GrantEditorError):
    status = _GRANT_ERROR_STATUS.get(error.code, HTTPStatus.BAD_REQUEST)
    return _json(status, {"ok": False, "error": error.code})


async def _users_grants_read(request):
    """GET /api/users/grants?username=... — direct grants and their effective closure."""
    usernames = request.query.getall("username", [])
    if set(request.query) != {"username"} or len(usernames) != 1:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_username"})
    try:
        if not await _users_backend_ready():
            return _requires_sqlite()
        payload = await asyncio.to_thread(
            store_sql.get_user_grants,
            usernames[0],
            actor=request.get(_USER_KEY),
        )
    except store_sql.GrantEditorError as exc:
        return _grant_editor_error(exc)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return _incompatible_bridge_response()
    response = _json(HTTPStatus.OK, payload)
    response.headers["Cache-Control"] = "no-store"
    return response


async def _users_grants_write(request):
    """POST /api/users/grants — replace one account's direct grant selection atomically."""
    body, err = await _read_json_body(request, reject_duplicates=True)
    if err:
        return body
    if not isinstance(body, dict) or set(body) != {"username", "grants"}:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_grant_request"})
    username = body["username"]
    try:
        if not await _users_backend_ready():
            return _requires_sqlite()
        result = await alarm.run_quorum_write(
            store_sql.replace_user_grants,
            username,
            body["grants"],
            actor=request.get(_USER_KEY),
        )
    except store_sql.GrantEditorError as exc:
        return _grant_editor_error(exc)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return _incompatible_bridge_response()
    _audit(_rt(request), _actor(request), "user_grants", target=username, detail=f"phase={result['phase']}")
    return _json(HTTPStatus.OK, result)


async def _users_add(request):
    """POST /api/users — admin: create a new account {username, password, role}. 409 on a duplicate."""
    body, err = await _read_json_body(request)
    if err:
        return body
    username = body.get("username") if isinstance(body, dict) else None
    password = body.get("password") if isinstance(body, dict) else None
    role = body.get("role") if isinstance(body, dict) else None
    for problem in (_username_error(username), _password_error(password),
                    None if role in store_sql.ROLE_RANK else "role must be admin, operator or viewer"):
        if problem is not None:
            return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": problem})
    loop = asyncio.get_running_loop()
    if not await _users_backend_ready():
        return _requires_sqlite()
    new_hash = await loop.run_in_executor(None, lambda: auth.hash_password(password))
    outcome = await loop.run_in_executor(None, lambda: store_sql.add_user(username, new_hash, role))
    failed = _user_outcome(outcome)
    if failed is not None:
        return failed
    _audit(_rt(request), _actor(request), "user_add", target=username, detail=f"role={role}")
    return _json(HTTPStatus.OK, {"ok": True})


async def _users_role(request):
    """POST /api/users/role — admin: change another user's role. Refuses self (no self-demote) and the
    last enabled admin (store-guarded)."""
    body, err = await _read_json_body(request)
    if err:
        return body
    username = body.get("username") if isinstance(body, dict) else None
    role = body.get("role") if isinstance(body, dict) else None
    if not isinstance(username, str) or not username:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": _USERNAME_REQUIRED})
    if role not in store_sql.ROLE_RANK:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "role must be admin, operator or viewer"})
    if username == request.get(_USER_KEY):
        return _json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "you cannot change your own role"})
    if not await _users_backend_ready():
        return _requires_sqlite()
    outcome = await alarm.run_quorum_write(store_sql.set_user_role, username, role)
    failed = _user_outcome(outcome)
    if failed is not None:
        return failed
    _audit(_rt(request), _actor(request), "user_role", target=username, detail=f"role={role}")
    return _json(HTTPStatus.OK, {"ok": True})


async def _users_disabled(request):
    """POST /api/users/disabled — admin: enable/disable another account. Refuses self (no self-lockout)
    and the last enabled admin (store-guarded)."""
    body, err = await _read_json_body(request)
    if err:
        return body
    username = body.get("username") if isinstance(body, dict) else None
    disabled = body.get("disabled") if isinstance(body, dict) else None
    if not isinstance(username, str) or not username:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": _USERNAME_REQUIRED})
    if not isinstance(disabled, bool):
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "disabled must be true or false"})
    if username == request.get(_USER_KEY):
        return _json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "you cannot disable your own account"})
    if not await _users_backend_ready():
        return _requires_sqlite()
    outcome = await alarm.run_quorum_write(store_sql.set_user_disabled, username, disabled)
    failed = _user_outcome(outcome)
    if failed is not None:
        return failed
    _audit(_rt(request), _actor(request), "user_disable" if disabled else "user_enable", target=username)
    return _json(HTTPStatus.OK, {"ok": True})


async def _users_reset_password(request):
    """POST /api/users/reset-password — admin: set a new password for ANOTHER user (no current-password
    check). Refuses self: an admin changing their OWN password must use /api/me/password (which verifies
    the current one), so a hijacked admin session can't silently rotate its own credential here."""
    body, err = await _read_json_body(request)
    if err:
        return body
    username = body.get("username") if isinstance(body, dict) else None
    new = body.get("new") if isinstance(body, dict) else None
    if not isinstance(username, str) or not username:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": _USERNAME_REQUIRED})
    perror = _password_error(new)
    if perror is not None:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": perror})
    if username == request.get(_USER_KEY):
        return _json(HTTPStatus.FORBIDDEN,
                     {"ok": False, "error": "use change-password for your own account"})
    loop = asyncio.get_running_loop()
    if not await _users_backend_ready():
        return _requires_sqlite()
    new_hash = await loop.run_in_executor(None, lambda: auth.hash_password(new))
    wrote = await alarm.run_quorum_write(store_sql.set_user_password, username, new_hash)
    if not wrote:
        return _json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "no such user"})
    _audit(_rt(request), _actor(request), "user_password", target=username)
    return _json(HTTPStatus.OK, {"ok": True})


def _clamp_cover(value: int) -> int:
    """Clamp a whole-home blind position to the wire ``cover`` range 0-99. The perceptual %→wire mapping
    lives in the UI (its blind-scale curve), so ``blinds_set`` already carries a wire value — here we only
    guard the bounds before fanning it out as ``cover`` ops."""
    return min(99, max(0, value))


def _scene_device_op(target_type: str, node_id: int, info: dict, active: bool, cover: "int | None" = None) -> dict:
    """One per-device control op for a scene, mirroring the per-device UI buttons: a dimmable light
    (has a level) → ``level`` 0/99; a plain light → ``switch`` off/on; a blind → ``cover`` 0/99. When
    ``cover`` is given (``blinds_set``) it is the blind's explicit wire position instead of the extreme."""
    if target_type == "light" and info.get("level") is None:
        return {"op": "switch", "node": node_id, "on": active}
    op = "level" if target_type == "light" else "cover"
    value = cover                       # explicit blinds_set position, when given
    if value is None:
        value = 99 if active else 0     # else the on/off extreme
    return {"op": op, "node": node_id, "value": value}


def _scene_node_ops(target_type: str, node_id: int, info: dict, active: bool, entry: dict,
                    cover: "int | None" = None) -> "list[dict]":
    """The scene ops for ONE device. A plain switch light whose registry entry opts single GANGS out
    (``endpoint_exclude``) is driven per-gang — one endpoint-addressed switch op per NON-excluded gang
    (the same op the room UI's per-gang buttons post) — so e.g. a 2-gang hall/nightlight node keeps the
    nightlight untouched. Every other device keeps today's single node-level op (one frame). ``cover``
    (blinds_set position) only ever reaches the single-op path — blinds have no per-gang opt-out."""
    excluded = {int(k) for k, v in (entry.get("endpoint_exclude") or {}).items() if v}
    if target_type != "light" or info.get("level") is not None or not excluded:
        return [_scene_device_op(target_type, node_id, info, active, cover)]
    # Any truthy opt-out takes THIS branch unconditionally — the node-level frame (which would drive
    # every gang at once) is never used for such a node. Gangs we can't enumerate (live gang state ∪
    # labels ∪ marks) are therefore deliberately skipped, not swept: fail-safe in the excluded gang's favour.
    eps = {int(k) for k in info.get("endpoints") or {}}
    eps |= {int(k) for k in entry.get("endpoint_names") or {}}
    eps = with_marked_channels(entry, eps)
    return [{"op": "switch", "node": node_id, "on": active, "endpoint": ep}
            for ep in sorted(eps - excluded)]


def _scene_ops(rt, scene: str, value: "int | None" = None) -> list[dict]:
    """Expand a house-wide scene into ordinary per-device control ops. ``blinds_set`` drives every blind
    to the explicit wire ``value`` (0-99); the other scenes drive their device type to an on/off extreme."""
    if scene == _BLINDS_SET:
        target_type, active, cover = "blind", None, _clamp_cover(value or 0)
    else:
        target_type, active = _SCENE_TARGETS[scene]
        cover = None
    # The house-wide sweep skips any device an admin opted out of "all" (e.g. a nightlight), so
    # SceneResult.total reflects only the devices the scene targets. The opt-out is read straight from
    # the registry (NOT from discovery) so the DeviceInfo wire shape stays stable for native clients.
    reg = rt.registry.nodes
    return [op
            for node, info in _merged_discovery(rt).items()
            if info.get("type") == target_type and not reg.get(node, {}).get("exclude_from_all")
            for op in _scene_node_ops(target_type, int(node), info, active, reg.get(node, {}), cover)]


async def _scene(request):
    """POST /api/scene — fan out one house-wide scene through the normal per-device control path."""
    body, err = await _read_json_body(request)
    if err:
        return body
    scene = body.get("op") if isinstance(body, dict) else None
    if scene not in _SCENE_NAMES:
        return _json(HTTPStatus.BAD_REQUEST,
                     {"ok": False, "error": f"op must be one of {', '.join(_SCENE_NAMES)}"})

    value = None
    if scene == _BLINDS_SET:
        value = body.get("value")
        # bool is an int subclass — reject it so `true`/`false` can't masquerade as a position. The value
        # is a wire `cover` position 0-99 (the UI applies the perceptual blind-scale curve before sending).
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 99:
            return _json(HTTPStatus.BAD_REQUEST,
                         {"ok": False, "error": "blinds_set requires an integer value 0-99"})

    rt = _rt(request)
    ops = _scene_ops(rt, scene, value)
    sent = 0
    for i, op in enumerate(ops):
        if i > 0 and INJECT_GAP_SECS > 0:
            await asyncio.sleep(INJECT_GAP_SECS)   # pace the fan-out so a big sweep doesn't wedge the gateway
        if active_part(rt, op) is None:
            continue                               # marked as inactive since the sweep began
        resp = await process_control_op(rt, op)
        if resp.get("ok"):
            sent += 1
    total = len(ops)
    _audit(rt, _actor(request), "scene", target=scene, result=f"{sent}/{total}")
    return _json(HTTPStatus.OK, {"ok": True, "sent": sent, "total": total})


async def _ui_redirect(_request):  # NOSONAR S7503: aiohttp route handlers must be coroutines (the framework awaits them)
    # The app moved from /ui/ to the root; keep the old bookmark working. A RELATIVE target ("../") so the
    # redirect is correct whether hestia is served at a bare root or behind a reverse-proxy subpath (/hestia/).
    raise web.HTTPFound("../")


def _ui_dist_dir() -> Path:
    return Path(os.environ.get(_UI_DIST_ENV, str(_DEFAULT_UI_DIST)))


def _ui_built_file_response(path: Path):
    # 404 unless the UI is built (index.html present) AND the requested file exists — an asset not in
    # the bundle (or any request before `npm run build`) must 404, never hand a missing path to FileResponse.
    if not (_ui_dist_dir() / "index.html").is_file() or not path.is_file():
        raise web.HTTPNotFound
    return web.FileResponse(path)


async def _ui_index(_request):  # NOSONAR S7503: aiohttp route handlers must be coroutines (the framework awaits them)
    return _ui_built_file_response(_ui_dist_dir() / "index.html")


async def _ui_asset(request):  # NOSONAR S7503: aiohttp route handlers must be coroutines (the framework awaits them)
    return _ui_built_file_response(_ui_dist_dir() / "assets" / request.match_info["path"])


def _read_icon(name):
    path = _ui_dist_dir() / name
    return path.read_bytes() if (_ui_dist_dir() / "index.html").is_file() and path.is_file() else None


async def _ui_icon(request):
    # Read whole (a few KB): only a complete icon is cacheable, and a missing one is never cached.
    try:
        body = await asyncio.to_thread(_read_icon, _PUBLIC_ICONS[request.path])
    except OSError:
        body = None
    if body is None:
        return _empty(HTTPStatus.NOT_FOUND, [("Cache-Control", "no-store")])
    response = web.Response(body=body, content_type=_ICON_TYPES[request.path])
    response.headers["Cache-Control"] = "public, max-age=86400"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


async def _ui_document(request):  # NOSONAR S7503: aiohttp route handlers must be coroutines (the framework awaits them)
    # Exact registered routes select fixed filenames; no arbitrary dist file is public.
    consent = request.path == mcp_oauth.CONSENT_PAGE
    try:
        response = _ui_built_file_response(_ui_dist_dir() / _PUBLIC_DOCUMENTS[request.path])
    except web.HTTPNotFound:
        if consent:   # no bundle: the consent page's 404 keeps the connector's no-store policy
            return mcp_api.disabled_response()
        raise
    response.headers["X-Content-Type-Options"] = "nosniff"
    if consent:
        mcp_api.no_store(response)   # the page reads a one-time request id from its fragment
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return response


def _parse_contract_values(values):
    if not values:
        return None
    if len(values) != 1 or not _CONTRACT_VERSION_RE.fullmatch(values[0]):
        raise ValueError(_CONTRACT_VERSION_ERROR)
    version = tuple(int(part) for part in values[0].split("."))
    if version > _CURRENT_CONTRACT_VERSION:
        raise ValueError(_CONTRACT_VERSION_ERROR)
    return version


def _contract_version(request, *, allow_query: bool = False):
    header_version = _parse_contract_values(request.headers.getall(_CONTRACT_HEADER, []))
    query_version = (
        _parse_contract_values(request.query.getall(_CONTRACT_QUERY, []))
        if allow_query else None
    )
    if header_version is not None and query_version is not None and header_version != query_version:
        raise ValueError(_CONTRACT_VERSION_ERROR)
    return header_version or query_version or (0, 0, 0)


def _filter_sse_event(
    event, *, include_crib_extras: bool, include_crib_battery: bool,
    include_alarm: bool = False, allow_alarm: bool = False,
):
    if event.get("type") == "alarm":
        return event if include_alarm and allow_alarm else None
    if event.get("type") != "globals":
        return event
    if include_crib_extras and include_crib_battery:
        return event
    omitted = _CRIB_BATTERY_FIELDS if include_crib_extras else _CRIB_EXTRA_GLOBAL_FIELDS
    fields = {k: v for k, v in event["fields"].items() if k not in omitted}
    if not fields:
        return None
    return {**event, "fields": fields}


def _sse_permissions(request) -> tuple[bool, bool]:
    """Whether the stream can carry IoC updates and alarm events, respectively."""
    actor = request.get(_USER_KEY)
    if actor is None:
        return True, False
    try:
        state = store_sql.load_auth_state(actor)
        if state.policy_phase == authz.POLICY_PHASE_LEGACY:
            return _role_allows(state.role, _VIEWER), _role_allows(state.role, _ADMIN)
        with store_sql.authorization_snapshot() as session:
            return authz.authorize(session, actor, "ioc.view"), alarm.permitted(session, actor, alarm.PERMISSION_VIEW)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return False, False


def _sse_payload(
    event, *, include_crib_extras: bool, include_crib_battery: bool,
    include_alarm: bool = False, allow_alarm: bool = False,
) -> "bytes | None":
    if event is None:
        return _SSE_KEEPALIVE
    filtered = _filter_sse_event(
        event, include_crib_extras=include_crib_extras, include_crib_battery=include_crib_battery,
        include_alarm=include_alarm, allow_alarm=allow_alarm,
    )
    if filtered is None:
        return None
    return f"data: {json.dumps(filtered)}\n\n".encode("utf-8")


async def _discovery(request):  # NOSONAR S7503: aiohttp route handlers must be coroutines (the framework awaits them)
    try:
        version = _contract_version(request)
    except ValueError as exc:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    rt = _rt(request)
    devices = _merged_discovery(rt)
    globs = globals_snapshot(rt.state, include_crib_extras=version >= _CRIB_HUMIDITY_VERSION)
    # Inactive looks like a hestia without a klima.ir, which every client already handles.
    klima, klima_state = ({}, None) if is_inactive(rt.registry, KLIMA_KEY) else (KLIMA, rt.state.klima)
    ir_buttons = [button for button in IR_BUTTONS if active_part(rt, {**button, "op": "ir"}) is not None]
    # mode = the RUNNING server; target_mode = the PERSISTED registry mode (Phase-3 graduation,
    # applied on next restart); env_override = HESTIA_MODE if it is pinning the mode (else null).
    return _json(HTTPStatus.OK,
                 {"devices": devices, "summary": _summary(devices), "globals": globs,
                  "ir_buttons": ir_buttons, "klima": klima, "klima_state": klima_state,
                  "rule_vocab": rule_vocab(include_household=version >= api_contract.HOUSEHOLD_RULES_VERSION),
                  "mode": rt.mode, "target_mode": rt.registry.mode,
                  "env_override": os.environ.get("HESTIA_MODE")})


async def _events(request):
    """Server-Sent Events stream — pushes `activity` (`[1e 09]` frame
    → row flash) and `discovery_changed` (name op / classifier update
    → UI re-fetch). Heatmap UX for onboarding: operator wiggles a
    switch, the row lights up, they know which to name."""
    try:
        version = _contract_version(request, allow_query=True)
    except ValueError as exc:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    include_crib_extras = version >= _CRIB_HUMIDITY_VERSION
    include_crib_battery = include_crib_extras and _battery_warn_enabled()
    include_alarm = version >= _ALARM_SSE_VERSION
    allow_ioc, allow_alarm = await asyncio.to_thread(_sse_permissions, request)
    sub = await _rt(request).event_bus.try_subscribe()
    if sub is None:                            # cap reached or bus closing
        return _empty(HTTPStatus.TOO_MANY_REQUESTS)

    resp = web.StreamResponse(
        status=HTTPStatus.OK,
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
    try:
        await resp.prepare(request)
        last_write = _clock()
        deadline = last_write + SSE_MAX_LIFETIME
        next_authz_check = last_write + SSE_IDLE_TIMEOUT
        session_context = request.get(_SESSION_CONTEXT_KEY)
        while _clock() < deadline:
            # Filtered events can keep the queue busy while the client sees no bytes.
            keepalive_at = last_write + SSE_IDLE_TIMEOUT
            event = await _wait_event(sub.queue, keepalive_at - _clock())
            if event is _CLOSED_SENTINEL:
                break                          # graceful shutdown
            alarm_event = event is not None and event.get("type") == "alarm"
            if session_context is not None and (_clock() >= next_authz_check or (include_alarm and alarm_event)):
                current = await asyncio.to_thread(_session_context_current, session_context)
                if not current:
                    break
                next_authz_check = _clock() + SSE_IDLE_TIMEOUT
                allow_ioc, allow_alarm = await asyncio.to_thread(_sse_permissions, request)
            payload = None
            if allow_ioc or alarm_event or event is None:
                payload = _sse_payload(
                    event, include_crib_extras=include_crib_extras, include_crib_battery=include_crib_battery,
                    include_alarm=include_alarm, allow_alarm=allow_alarm,
                )
            if payload is None and _clock() < keepalive_at:
                continue
            try:
                await resp.write(payload or _SSE_KEEPALIVE)
                last_write = _clock()
            except (ConnectionResetError, ClientConnectionError, asyncio.CancelledError):
                break                          # browser EventSource auto-reconnects
    finally:
        sub.close()
    return resp


def _unique_json_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON fields")
        result[key] = value
    return result


async def _read_json_body(request, max_body=MAX_BODY, *, reject_duplicates=False, offload=None):
    """Read and JSON-parse the request body, enforcing framing limits. On any
    content-type/framing/size/parse error this returns ``(response, True)``;
    on success returns ``(obj, False)``. A zero-length body parses to ``{}``
    (preserving the original ``/api/name`` contract); ``max_body`` caps the byte
    size per endpoint (names are small, rules larger). The declared length is
    read with ``readexactly`` under ``BODY_READ_TIMEOUT``: a stall is 408, and
    a short read or a reset connection is 400 rather than a partial parse. A
    half-closed peer is already gone, so that 400 may never be written; the
    handler still returns it instead of raising or waiting out the timeout.

    Requiring ``Content-Type: application/json`` is the CSRF guard for these
    device-controlling mutations: it is NOT a CORS "simple" content type, so a
    cross-origin browser request must clear a preflight first — which this server
    never grants — blocking a malicious page from POSTing a forged body (e.g. a
    time rule that actuates devices) to the loopback UI or the auth'd reverse proxy.
    First-party fetches already send it; non-browser clients set it trivially.

    ``offload`` is an optional awaitable runner (such as the budget ``_settled_thread``) that
    decodes a large body off the event loop."""
    ctype = request.headers.get("Content-Type", "")
    if ctype.split(";")[0].strip().lower() != "application/json":
        return _json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                     {"ok": False, "error": "Content-Type must be application/json"}), True
    cl_raw = request.headers.get("Content-Length")
    if cl_raw is None:
        return _json(HTTPStatus.LENGTH_REQUIRED,
                     {"ok": False, "error": "Content-Length required"}), True
    cl = int(cl_raw)
    if cl > max_body:
        return _json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                     {"ok": False, "error": f"body must be ≤ {max_body} bytes"}), True
    # Content-Length 0 is an empty payload (EmptyStreamReader.readexactly raises).
    # Keep the historical contract: a zero-length body parses as {}.
    try:
        body = b"" if cl <= 0 else await asyncio.wait_for(
            request.content.readexactly(cl), timeout=BODY_READ_TIMEOUT)
    except (asyncio.IncompleteReadError, ConnectionResetError):
        # IncompleteReadError: payload ended early and the transport can still
        # take a response. ConnectionResetError: the peer dropped the socket
        # (including a TCP half-close), often after aiohttp has already closed
        # the transport. Return 400 either way so the handler does not become
        # a 500 or sit in the read until BODY_READ_TIMEOUT. Do not patch
        # RequestHandler to keep a half-closed socket open.
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "incomplete body"}), True
    except asyncio.TimeoutError:
        return _json(HTTPStatus.REQUEST_TIMEOUT,
                     {"ok": False, "error": "body read timed out"}), True
    def decode():
        return json.loads(body, object_pairs_hook=_unique_json_fields if reject_duplicates else None)

    try:
        if not body:
            return {}, False
        return (decode() if offload is None else await offload(decode)), False
    except (ValueError, RecursionError):
        # RecursionError: a deeply nested document overflows the decoder. That is
        # a bad request, not a 500.
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid JSON"}), True


def _actor(request) -> str:
    """The audit actor for a request: the logged-in user, else ``anonymous`` (auth-off / loopback)."""
    return request.get(_USER_KEY) or "anonymous"


_AUDIT_DETAIL_MAX = 256                       # cap the recorded params so a 64 KiB rule body can't bloat a row


def _audit_fields(op, *, rt=None):
    """(target, detail) for an audit row. For ``automation_set`` the ``rule`` is an ARBITRARY user
    body (Rule.from_dict ignores unknown top-level fields), so it is NEVER dumped raw — record just
    the rule id + a fixed summary (marked when old or new rule uses ``household``). Other ops carry
    only known, bounded device params, dumped as compact JSON (length-capped as a backstop)."""
    name = op.get("op")
    if name in ("automation_set", "automation_delete"):
        # the id is unvalidated user input here (validated inside the op, after this runs) — record it
        # only when it's a string, never serialize an arbitrary object, and use a fixed detail string.
        rule = op.get("rule")
        rid = rule.get("id") if isinstance(rule, dict) else op.get("id")
        rid = rid if isinstance(rid, str) else None
        existing = rt.engine.store.rules.get(rid) if (rt is not None and rid is not None) else None
        uses_household = automations_mod.rule_uses_household(existing) or (
            name == "automation_set" and automations_mod.spec_uses_household(rule)
        )
        prefix = "household " if uses_household else ""
        return rid, prefix + ("rule update" if name == "automation_set" else "rule delete")
    target = op.get("node", op.get("file", op.get("id", op.get("target"))))
    detail = json.dumps({k: v for k, v in op.items() if k != "op"}, sort_keys=True)
    return (str(target) if target is not None else None), detail[:_AUDIT_DETAIL_MAX]


async def _dispatch_op(
    rt, op, *, actor="system", fail_status=HTTPStatus.INTERNAL_SERVER_ERROR, runner=None,
):
    """Run a control op and map the outcome: ValueError/KeyError/TypeError → 400, ``ok`` → 200, else
    → ``fail_status``, or 409 for a rule that has changed since it was read. Records the action to the audit log (#56) with ``actor`` + outcome (fire-and-
    forget — ``_audit`` never blocks the response)."""
    target, detail = _audit_fields(op, rt=rt)
    action = op.get("op", "?")
    try:
        resp = await (process_control_op(rt, op) if runner is None else runner())
    except PermissionError:
        return _json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "auth_forbidden"})
    except (ValueError, KeyError, TypeError) as exc:
        _audit(rt, actor, action, target=target, detail=detail, result=f"error: {exc}")
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    _audit(rt, actor, action, target=target, detail=detail,
           result="ok" if resp.get("ok") else f"error: {resp.get('error')}")
    if resp.get("ok"):
        return _json(HTTPStatus.OK, resp)
    if resp.get("error") == _proxy.AUTOMATION_VERSION_CONFLICT:
        fail_status = HTTPStatus.CONFLICT
    return _json(fail_status, resp)


async def _name(request):
    op, err = await _read_json_body(request)
    if err:
        return op
    error = _validate_name_payload(op)
    if error is not None:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": error})
    op["op"] = "name"                          # normalise after validation
    return await _dispatch_op(_rt(request), op, actor=_actor(request))


async def _control(request):
    op, err = await _read_json_body(request)
    if err:
        return op
    error = _validate_control_payload(op)
    if error is not None:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": error})
    return await _dispatch_op(_rt(request), op, actor=_actor(request), fail_status=HTTPStatus.SERVICE_UNAVAILABLE)


async def _graduate(request):
    """POST /api/graduate — persist standalone mode (Phase-3; applied on the next restart). Takes
    no body, but still requires ``Content-Type: application/json`` — the same CSRF guard the other
    device-affecting mutations use, so a cross-origin form-POST can't trigger graduation."""
    body, err = await _read_json_body(request)         # enforce the JSON content-type; the parsed body is unused
    if err:
        return body
    return await _dispatch_op(_rt(request), {"op": "graduate"}, actor=_actor(request),
                              fail_status=HTTPStatus.SERVICE_UNAVAILABLE)


async def _ir(request):
    """Transmit a saved IR signal via the Flipper. Body: ``{"file","button"}``.
    The op's own ``ok/error`` (disabled / queue full / timed out / failed) is surfaced,
    a non-ok mapping to 503 so the dashboard flags it."""
    op, err = await _read_json_body(request)
    if err:
        return op
    if not isinstance(op, dict):                 # a list/scalar JSON body would crash op.get()
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": _BODY_NOT_OBJECT})
    ir_file, button = op.get("file"), op.get("button")
    if not (isinstance(ir_file, str) and ir_file and not _has_control_chars(ir_file)
            and isinstance(button, str) and button and not _has_control_chars(button)):
        return _json(HTTPStatus.BAD_REQUEST,
                     {"ok": False, "error": "file and button required without control characters"})
    return await _dispatch_op(_rt(request), {"op": "ir", "file": ir_file, "button": button},
                              actor=_actor(request), fail_status=HTTPStatus.SERVICE_UNAVAILABLE)


def _automation_presence_hooks(request, can_presence: bool):
    actor = request.get(_USER_KEY) if _AUTH_ENABLED else None
    sqlite_auth = actor is not None and os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite"

    def authorize_transition(before, after) -> bool:
        touches = automations_mod.rule_uses_household(before) or automations_mod.rule_uses_household(after)
        if touches and not can_presence:
            raise PermissionError("auth_forbidden")
        return touches

    def check_session(session) -> None:
        authz.require_supported_policy_phase(session)
        if not _can_view_presence_in_session(session, actor):
            raise PermissionError("auth_forbidden")

    return authorize_transition, (check_session if sqlite_auth else None)


async def _automations_list(request):
    """List every authored rule. The ``automations`` op is read-only and returns ``ok: True``."""
    try:
        contract = _contract_version(request)
    except ValueError as exc:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    try:
        can_presence = await _request_may_view_presence(request)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return _incompatible_bridge_response(request)
    except _AUTH_DB_ERRORS as exc:
        return _auth_database_unavailable(request, exc)
    resp = await process_control_op(_rt(request), {"op": "automations"})
    if not can_presence:
        resp["automations"] = [
            rule for rule in resp["automations"] if not automations_mod.spec_uses_household(rule)
        ]
    if contract >= api_contract.AUTOMATION_VERSION_VERSION:
        resp["automations"] = [{**rule, "version": spec_version(rule)} for rule in resp["automations"]]
    return _json(HTTPStatus.OK, resp)


async def _automations_set(request):
    """Create/replace a rule. The body IS the rule spec; ``Rule.from_dict`` (inside
    the op) is the authoritative validator — its ValueError maps to 400.
    ``expected_version`` next to the rule's own fields is the version it is based on."""
    try:
        contract = _contract_version(request)
    except ValueError as exc:
        return _json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    body, err = await _read_json_body(request, MAX_RULE_BODY)
    if err:
        return body
    try:
        can_presence = await _request_may_view_presence(request)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return _incompatible_bridge_response(request)
    except _AUTH_DB_ERRORS as exc:
        return _auth_database_unavailable(request, exc)
    rt = _rt(request)
    rid = body.get("id") if isinstance(body, dict) else None
    if not can_presence and (
        automations_mod.spec_uses_household(body)
        or (isinstance(rid, str) and automations_mod.rule_uses_household(rt.engine.store.rules.get(rid)))
    ):
        return _session_policy_error(request, HTTPStatus.FORBIDDEN, "auth_forbidden",
                                     legacy_empty=request.get(_SESSION_CONTEXT_KEY) is not None
                                     and request[_SESSION_CONTEXT_KEY].policy_phase == authz.POLICY_PHASE_LEGACY)
    op = {"op": "automation_set", "rule": body, **_expected_version(body),
          "with_version": contract >= api_contract.AUTOMATION_VERSION_VERSION}
    authorize_transition, check_session = _automation_presence_hooks(request, can_presence)
    return await _dispatch_op(
        rt, op, actor=_actor(request),
        runner=lambda: _proxy._control_automation_set(
            rt, op, authorize_transition=authorize_transition, check_session=check_session,
        ),
    )


def _expected_version(body) -> dict:
    if not isinstance(body, dict) or "expected_version" not in body:
        return {}
    return {"expected_version": body["expected_version"]}


async def _automations_delete(request):
    """Delete a rule by id. Pull ``id`` out only when the body is an object, so a
    non-dict JSON body yields ``id=None`` → the op's ValueError → 400 (never an
    uncaught AttributeError from ``body.get`` on a list/str/number)."""
    body, err = await _read_json_body(request, MAX_RULE_BODY)   # same cap as set → any settable id is deletable
    if err:
        return body
    try:
        can_presence = await _request_may_view_presence(request)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return _incompatible_bridge_response(request)
    except _AUTH_DB_ERRORS as exc:
        return _auth_database_unavailable(request, exc)
    rt = _rt(request)
    rid = body.get("id") if isinstance(body, dict) else None
    if not can_presence and isinstance(rid, str) and automations_mod.rule_uses_household(rt.engine.store.rules.get(rid)):
        return _session_policy_error(request, HTTPStatus.FORBIDDEN, "auth_forbidden",
                                     legacy_empty=request.get(_SESSION_CONTEXT_KEY) is not None
                                     and request[_SESSION_CONTEXT_KEY].policy_phase == authz.POLICY_PHASE_LEGACY)
    op = {"op": "automation_delete", "id": rid, **_expected_version(body)}
    authorize_transition, check_session = _automation_presence_hooks(request, can_presence)
    return await _dispatch_op(
        rt, op, actor=_actor(request),
        runner=lambda: _proxy._control_automation_delete(
            rt, op, authorize_transition=authorize_transition, check_session=check_session,
        ),
    )


def _validate_name_payload(op) -> "str | None":
    if not isinstance(op, dict):
        return _BODY_NOT_OBJECT
    unknown = set(op) - _NAME_FIELDS
    if unknown:
        return f"unknown field(s): {sorted(unknown)}"      # explicit allowlist
    explicit_op = op.get("op")
    if explicit_op is not None and explicit_op != "name":
        return "/api/name only accepts op=name"
    if "node" not in op:
        return "'node' field is required"
    fields_present = [k for k in ("name", "room", "type") if k in op]
    if not fields_present:
        return "at least one of name, room, type is required"
    error = _validate_name_strings(op)
    if error is not None:
        return error
    dtype = op.get("type")
    if dtype is not None and dtype not in _TYPES:
        return f"invalid type {dtype!r}"
    ep = op.get("ep")
    if ep is not None and (not isinstance(ep, int) or isinstance(ep, bool) or ep < 0):
        return "ep must be a non-negative integer"
    return None


def _validate_name_strings(op) -> "str | None":
    for key in ("name", "room"):
        value = op.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > MAX_STRING):
            return f"{key} must be a string ≤ {MAX_STRING} chars"
    return None


def _control_node_error(op) -> "str | None":
    node = op.get("node")
    if not isinstance(node, int) or isinstance(node, bool) or not 0 <= node <= 255:
        return "node must be an integer 0..255"
    return None


def _control_on_error(op) -> "str | None":
    if not isinstance(op.get("on"), bool):
        return "on must be a boolean"
    return None


def _control_switch_error(op) -> "str | None":
    error = _control_on_error(op)
    if error is not None:
        return error
    if "endpoint" not in op:
        return None
    endpoint = op.get("endpoint")
    if not isinstance(endpoint, int) or isinstance(endpoint, bool) or endpoint not in {1, 2}:
        return "endpoint must be an integer 1 or 2"
    return None


def _control_value_error(op) -> "str | None":
    value = op.get("value")
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 99:
        return "value must be an integer 0..99"
    return None


def _control_celsius_error(op) -> "str | None":
    # Reject non-numbers, bool (True == 1), and json's NaN/Infinity (a float that isn't finite)
    # before the range check; round(°C*10) is the wire encoding. The Keemple TRVs accept 4..28 °C
    # (verified live against the app — the UI dropdown and the frost-safe OFF's 4 °C both need 4).
    celsius = op.get("celsius")
    if (not isinstance(celsius, (int, float)) or isinstance(celsius, bool)
            or (isinstance(celsius, float) and not math.isfinite(celsius))
            or not 4 <= celsius <= 28):
        return "celsius must be a number between 4 and 28"
    return None


# Per-op field validator (node is checked separately, for every op).
_CONTROL_FIELD_VALIDATORS = {
    "switch": _control_switch_error,
    "thermostat_power": _control_on_error,
    "level": _control_value_error,
    "cover": _control_value_error,
    "thermostat": _control_celsius_error,
}


def _validate_control_payload(op) -> "str | None":
    """Validate a /api/control body: a strict allowlist of device ops (never `raw`/`lights`),
    no unknown fields, and per-op operand bounds. Returns an error string or None when valid."""
    if not isinstance(op, dict):
        return _BODY_NOT_OBJECT
    name = op.get("op")
    if name not in _CONTROL_OPS:
        return f"unsupported control op {name!r}"
    unknown = set(op) - _CONTROL_FIELDS[name]
    if unknown:
        return f"unknown field(s): {sorted(unknown)}"
    return _control_node_error(op) or _CONTROL_FIELD_VALIDATORS[name](op)


def make_app(rt):
    from .appointments.poller import register as register_appointments
    from .calendar_sync.api import register as register_calendars
    from .budget.api import register as register_budget
    app = web.Application(
        client_max_size=MAX_RULE_BODY + 4096,  # 69632; route caps run before the body is read
        middlewares=[_auth_middleware, _empty_404_405_middleware],   # auth OUTERMOST: gate before routing
    )
    app[_RT_KEY] = rt
    app[_LOGIN_LIMITER_KEY] = auth.LoginLimiter()
    register_calendars(app, _read_json_body)
    register_budget(app, _read_json_body, auth_enabled=lambda: _AUTH_ENABLED,
                    session_secret=lambda: _SESSION_SECRET, secure_cookie=lambda: _COOKIE_SECURE,
                    login_limiter=app[_LOGIN_LIMITER_KEY])
    register_appointments(app, session_secret=lambda: _SESSION_SECRET)
    from .alarm_api import attach_engine, quorum_context, register as register_alarm
    from .alarm_push import push_context
    from .alarm_push_api import register as register_alarm_push
    alarm_engine = attach_engine(rt, recover=False)
    # Recover the alarm before budget startup launches background SQLite writers.
    # On teardown, push_context (index 0) exits last after quorum_context (index 1) drains
    # executor-backed quorum writes and shuts down alarm_engine while push hooks are still installed.
    app.cleanup_ctx.insert(0, lambda _app: push_context(rt, alarm_engine))
    app.cleanup_ctx.insert(1, lambda _app: quorum_context(alarm_engine))
    register_alarm(app, _read_json_body)
    register_alarm_push(app)
    mcp_api.register(app, login_limiter=app[_LOGIN_LIMITER_KEY])
    mcp_admin_api.register(app, _read_json_body)
    mcp_rpc.register(app, _read_json_body, session_secret=lambda: _SESSION_SECRET)
    app.router.add_get("/", _ui_index, allow_head=False)                          # the TS app (Vite build)
    app.router.add_get("/assets/{path:[A-Za-z0-9._-]+}", _ui_asset, allow_head=False)
    app.router.add_get("/ui/", _ui_redirect, allow_head=False)                    # retired alias -> /
    for path in _PUBLIC_DOCUMENTS:
        app.router.add_get(path, _ui_icon if path in _PUBLIC_ICONS else _ui_document)  # GET + HEAD for URL validators
    app.router.add_post("/api/login", _login)
    app.router.add_post("/api/logout", _logout)
    app.router.add_get("/api/auth/features", _auth_features, allow_head=False)
    app.router.add_post(auth_qr.CODE_PATH, _qr_code)
    app.router.add_post(auth_qr.REDEEM_PATH, _qr_redeem)
    app.router.add_post(device_token.EXCHANGE_PATH, _device_exchange)
    app.router.add_get("/api/whoami", _whoami, allow_head=False)
    app.router.add_get("/api/me/capabilities", _me_capabilities, allow_head=False)
    app.router.add_get("/api/discovery", _discovery, allow_head=False)
    app.router.add_get("/api/events", _events, allow_head=False)
    app.router.add_get(_PATH_AUTOMATIONS, _automations_list, allow_head=False)
    app.router.add_get("/api/audit", _audit_feed, allow_head=False)
    app.router.add_get("/api/rf433", _rf433_feed, allow_head=False)
    app.router.add_get("/api/db/stats", _db_stats, allow_head=False)
    app.router.add_get(_PATH_SETTINGS, _settings, allow_head=False)
    app.router.add_post(_PATH_SETTINGS, _settings_set)
    app.router.add_get(_PATH_ROOM_ICONS, _room_icons, allow_head=False)
    app.router.add_post(_PATH_ROOM_ICONS, _room_icon_set)
    app.router.add_get(_PATH_WHOLE_HOME, _whole_home, allow_head=False)
    app.router.add_post(_PATH_WHOLE_HOME, _whole_home_set)
    app.router.add_get(_PATH_INACTIVE, _inactive_devices, allow_head=False)
    app.router.add_post(_PATH_INACTIVE, _inactive_set)
    app.router.add_get(_PATH_ASSISTANT_DEVICES, _assistant_devices, allow_head=False)
    app.router.add_post(_PATH_ASSISTANT_DEVICES, _assistant_set)
    app.router.add_post("/api/name", _name)
    app.router.add_post("/api/ir", _ir)
    app.router.add_post("/api/control", _control)
    app.router.add_post("/api/scene", _scene)
    app.router.add_post(_PATH_AUTOMATIONS, _automations_set)
    app.router.add_post("/api/automations/delete", _automations_delete)
    app.router.add_post("/api/graduate", _graduate)
    app.router.add_post("/api/me/password", _me_password)
    app.router.add_get(_PATH_USERS, _users_list, allow_head=False)
    app.router.add_post(_PATH_USERS, _users_add)
    app.router.add_get(_PATH_USER_GRANTS, _users_grants_read, allow_head=False)
    app.router.add_post(_PATH_USER_GRANTS, _users_grants_write)
    app.router.add_post("/api/users/role", _users_role)
    app.router.add_post("/api/users/disabled", _users_disabled)
    app.router.add_post("/api/users/reset-password", _users_reset_password)
    return app


@dataclass(frozen=True)
class _WebHandle:
    runner: web.AppRunner
    address: tuple[str, int]


async def start_web(rt, host: str = None, port: int = None):
    """Bind and start aiohttp in the current asyncio loop; return a small handle.

    ``host`` defaults to ``$HESTIA_WEB_HOST`` (``127.0.0.1``); ``port`` defaults
    to ``$HESTIA_WEB_PORT`` (``8927``). A non-loopback ``host`` requires
    ``HESTIA_WEB_ALLOW_REMOTE=1``."""
    if host is None:
        host = os.environ.get("HESTIA_WEB_HOST", "127.0.0.1")
    if port is None:
        port = int(os.environ.get("HESTIA_WEB_PORT", "8927"))
    _require_safe_web_bind(host)
    if os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite":
        store_sql.check_supported_policy_phase()
    # No route or client sends a compressed request body: never inflate one (the MCP endpoint's 415
    # and the drain of an unread body then cost no decompression work).
    runner = web.AppRunner(make_app(rt), shutdown_timeout=2.0, access_log=None, auto_decompress=False)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    bound = runner.addresses[0]
    address = (bound[0], bound[1])
    log.info("web UI listening on http://%s:%d", *address)
    return _WebHandle(runner=runner, address=address)


async def stop_web(handle: _WebHandle) -> None:
    rt = handle.runner.app[_RT_KEY]
    engine = getattr(rt, "alarm_engine", None)
    try:
        # Drain in-flight HTTP handlers before stopping the alarm history worker so quorum commits
        # (e.g. credential revocations) finish queueing their final reconciliation.
        await handle.runner.cleanup()
    finally:
        if engine is not None:
            await engine.shutdown()
