"""The remote MCP endpoint: stateless JSON-RPC 2.0 over POST ``/api/mcp`` (and ``/api/mcp/``).

Responses are ``application/json`` (no SSE, no ``Mcp-Session-Id``); GET and DELETE answer 405. A
present ``Origin`` must be the public origin (DNS-rebinding guard). Every request is charged to its
client source (the trusted-proxy resolved address, 1200/min) before the bearer access token is
looked up. Connector quotas live in bucket tables of their own, so public noise cannot crowd out
the alarm's quotas, and the unauthenticated source buckets (:data:`SOURCE_LIMITS`) have a capacity
separate from the authenticated grant buckets (:data:`GRANT_LIMITS`), so a full source table never
refuses a valid grant its first bucket; a missing or rejected token gets 401 with the RFC 9728 ``resource_metadata``
challenge. An authenticated request is charged to its grant (600/min) before the body is read,
whatever it turns out to be (notification, batch, invalid), and a body over 64 KiB or of undeclared
length also to a separate 10/min; ``tools/call`` is also limited per
grant (60/min). A present ``MCP-Protocol-Version`` must be a supported version (else 400).

Every ``tools/call`` within its quota writes exactly one ``mcp_tool_call`` audit row (see
:func:`register`'s ``audited``), and the refusals over the quota write one per grant and minute; the
handshake methods, notifications and unauthenticated requests write none. ``automation_update`` adds
a row that names the automation. A call runs to its audit row even when the request is cancelled
(shutdown).

A ``Content-Encoding`` other than ``identity`` is refused with 415 by the web middleware
(:func:`encoded_body`), before authentication and before the handler touches the body. The listener
itself never inflates request bodies (``auto_decompress=False`` in :func:`hestia.web.start_web`; no
Hestia route or client sends a compressed request body), so neither the 415 nor draining the unread
body does any decompression work.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import time

from aiohttp import web

from . import api_contract, mcp_automations, mcp_control, mcp_oauth, mcp_tools, store_sql
from .alarm import QuotaTable
from .budget import consent_context
from .budget.config import BudgetConfigError
from .mcp_api import _NO_STORE, MCP, PATH_RESOURCE_METADATA, _json

PROTOCOL_VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")
_ICONS_VERSION = "2025-11-25"  # the first protocol version whose serverInfo has icons
MAX_BODY = 65536
MAX_WRITE_BODY = 768 * 1024  # a grant that can add receipts: the largest receipt its schema allows is about 700 KB
LARGE_LIMIT = 10
CALL_LIMIT = 60
HANDSHAKE_LIMIT = 600
SOURCE_LIMIT = 1200
PROTOCOL_HEADER = "MCP-Protocol-Version"
SOURCE_LIMITS = QuotaTable()
GRANT_LIMITS = QuotaTable()


def reset_limits() -> None:
    SOURCE_LIMITS.reset()
    GRANT_LIMITS.reset()
    mcp_automations.CHANGES.reset()
    mcp_control.COMMANDS.reset()


def encoded_body(request) -> "web.Response | None":
    """415 for a request to the MCP endpoint with any ``Content-Encoding`` but ``identity``."""
    if request.path not in (MCP, MCP + "/"):
        return None
    encodings = request.headers.getall("Content-Encoding", [])
    if any(value.strip().lower() != "identity" for value in encodings):
        return _json({"error": "unsupported_content_encoding"}, 415)
    return None
RATE_WINDOW = 60.0
_INSTRUCTIONS = ("Hestia is a private household server. Its tools read budget reports and receipts of the signed-in "
                 "user's ledger, the away-alarm status, the state of devices and the home automations. These "
                 "tools write: receipt_add saves a receipt as a draft that the user confirms in Hestia, and "
                 "automation_update changes a home automation at once, and device_set and air_conditioning_set "
                 "control real devices, so use these only for what the user asked for. Amounts are decimal strings.")
_INVALID_REQUEST, _METHOD_NOT_FOUND, _INVALID_PARAMS, _INTERNAL_ERROR = -32600, -32601, -32602, -32603
AUDIT_DRAIN = 5.0  # seconds shutdown waits for tool calls that still owe their audit row
_log = logging.getLogger(__name__)


def register(app, read_json_body, *, session_secret) -> None:
    calls = set()  # tool calls in progress: each runs to its audit row, even if its request is cancelled

    async def drain(_app):
        yield
        if calls:
            _done, late = await asyncio.wait(calls, timeout=AUDIT_DRAIN)
            if late:  # their results were never sent
                _log.warning("%d MCP tool call(s) unfinished at shutdown", len(late))

    app.cleanup_ctx.append(drain)  # registered last, so it exits first: no failing cleanup can skip it

    def unauthorized(presented: bool) -> web.Response:
        metadata = mcp_oauth.public_origin() + PATH_RESOURCE_METADATA
        error = 'error="invalid_token", ' if presented else ""
        return _json({"error": "invalid_token" if presented else "unauthorized"}, 401,
                     {"WWW-Authenticate": f'Bearer {error}resource_metadata="{metadata}"'})

    def origin_allowed(request) -> bool:
        from . import web as webmod

        origins = request.headers.getall("Origin", [])
        return not origins or (len(origins) == 1
                               and webmod._canonical_https_origin(origins[0]) == mcp_oauth.public_origin())

    def source_key(request) -> "str | None":
        """The client source behind the trusted proxies (an IPv6 client by its /64); ``None`` if unverifiable."""
        try:
            address = ipaddress.ip_address(consent_context.login_ip(request))
        except (ValueError, BudgetConfigError):
            return None
        if isinstance(address, ipaddress.IPv6Address):
            return str(address.ipv4_mapped or ipaddress.ip_network((address, 64), strict=False))
        return str(address)

    def rate_limited(table, key, limit) -> "web.Response | None":
        wait = table.take(key, limit, RATE_WINDOW, time.time())
        return None if wait is None else _json({"error": "rate_limited"}, 429, {"Retry-After": str(wait)})

    def framing_error(request) -> "web.Response | None":
        versions = request.headers.getall(PROTOCOL_HEADER, [])
        if versions and (len(versions) != 1 or versions[0] not in PROTOCOL_VERSIONS):
            return _json({"jsonrpc": "2.0", "id": None,
                          "error": {"code": _INVALID_REQUEST, "message": "Unsupported MCP-Protocol-Version"}}, 400)
        return None

    def rpc(rid, *, result=None, code=None, message=None) -> web.Response:
        body = ({"jsonrpc": "2.0", "id": rid, "result": result} if code is None
                else {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})
        return _json(body)

    def alarm_engine(request):
        from . import alarm_api

        try:
            return alarm_api._engine(request)
        except web.HTTPServiceUnavailable:
            return None

    async def audited(request, access, rid, tool, outcome, response) -> web.Response:
        """Record one ``mcp_tool_call`` row, then return ``response``.

        The row holds the grant (target), the user (actor), the client and tool (detail) and the
        outcome (``ok`` or the closed error code); never the arguments, the result or the token.

        Decision: the write is awaited BEFORE the response is returned (unlike the fire-and-forget
        :func:`hestia.proxy._audit`), so no budget data leaves the server unaudited. If the row cannot
        be written (or no audit backend is wired) a successful call is refused with a JSON-RPC
        internal error and its result is dropped. A read had no side effects, so nothing is lost;
        ``receipt_add`` has saved its draft with an audit row of its own, and recognizes the
        repeated call instead of saving it again. ``automation_update`` has a row of its own too, and
        answers the repeated call with ``version_conflict``. The tools that control devices write their rows
        before they send, and a repeated call sets the same state again. Either way the client can retry. A refusal
        (any non-``ok`` outcome) discloses no data, so it is returned unchanged. The failure is logged
        by exception class only.
        """
        from . import web as webmod

        engine = getattr(request.app[webmod._RT_KEY], "audit_engine", None)
        try:
            if engine is None:
                raise LookupError("no audit backend")
            await asyncio.to_thread(store_sql.append_audit, engine, actor=access.username,
                                    action=store_sql.AUDIT_TOOL_CALL, target=access.grant_id, detail=f"client={access.client_id} tool={tool}",
                                    result=outcome, ts=time.time())
        except Exception as exc:
            _log.warning("MCP tool-call audit failed (%s)", type(exc).__name__)
            if outcome == "ok":
                return rpc(rid, code=_INTERNAL_ERROR, message="The call could not be audited")
        return response

    async def dispatch(request, access, rid, method, params):
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1]
            server = {"name": "hestia", "title": "Hestia", "version": api_contract.CONTRACT_VERSION}
            if version >= _ICONS_VERSION:
                server["icons"] = mcp_oauth.icons()
            return rpc(rid, result={
                "protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": server,
                "instructions": _INSTRUCTIONS,
            })
        if method == "ping":
            return rpc(rid, result={})
        if method == "tools/list":
            try:
                permissions = await asyncio.to_thread(mcp_tools.live_permissions, access.username)
            except Exception:
                return rpc(rid, code=_INTERNAL_ERROR, message="Tools are unavailable right now")
            tools = mcp_tools.visible(access, permissions)
            return rpc(rid, result={"tools": [tool.descriptor() for tool in tools]})
        if method == "tools/call":
            task = asyncio.ensure_future(tool_call(request, access, rid, params))
            calls.add(task)
            task.add_done_callback(calls.discard)
            return await asyncio.shield(task)
        return rpc(rid, code=_METHOD_NOT_FOUND, message="Method not found")

    async def tool_call(request, access, rid, params):
        from . import web as webmod

        name = params.get("name")
        known = isinstance(name, str) and name in mcp_tools.TOOLS
        limited = rate_limited(GRANT_LIMITS, ("mcp", "call", access.grant_id), CALL_LIMIT)
        if limited is not None:
            if rate_limited(GRANT_LIMITS, ("mcp", "limited", access.grant_id), 1) is not None:
                return limited  # this minute's refusals are already on record
            return await audited(request, access, rid, name if known else "unknown", "rate_limited", limited)
        if not known:
            # an unknown name is client-chosen text: it is not recorded
            return await audited(request, access, rid, "unknown", "invalid_params",
                                 rpc(rid, code=_INVALID_PARAMS, message="Unknown tool"))
        try:
            result = await mcp_tools.call(access, name, params.get("arguments"), secret=session_secret,
                                          alarm_engine=lambda: alarm_engine(request), rt=request.app[webmod._RT_KEY])
            outcome = result["structuredContent"]["error"]["code"] if result["isError"] else "ok"
            response = rpc(rid, result=result)
        except Exception as exc:
            _log.error("MCP tool %s failed (%s)", name, type(exc).__name__)
            outcome = "internal_error"
            response = rpc(rid, result=mcp_tools.error_result(outcome))
        return await audited(request, access, rid, name, outcome, response)

    async def mcp(request):
        if not origin_allowed(request):
            return _json({"error": "origin_forbidden"}, 403)
        source = source_key(request)
        if source is None:
            return _json({"error": "invalid_request"}, 400)
        limited = rate_limited(SOURCE_LIMITS, ("mcp", "source", source), SOURCE_LIMIT)
        if limited is not None:
            return limited
        headers = request.headers.getall("Authorization", [])
        raw = headers[0] if len(headers) == 1 else ""
        if raw[:7].lower() != "bearer ":
            return unauthorized(bool(headers))
        access = await asyncio.to_thread(mcp_oauth.authenticate_access, raw[7:])
        if access is None:
            return unauthorized(True)
        limited = (rate_limited(GRANT_LIMITS, ("mcp", "handshake", access.grant_id), HANDSHAKE_LIMIT)
                   or framing_error(request))
        if limited is not None:
            return limited
        if request.content_length is None or request.content_length > MAX_BODY:
            limited = rate_limited(GRANT_LIMITS, ("mcp", "large", access.grant_id), LARGE_LIMIT)
            if limited is not None:
                return limited
        writes = mcp_oauth.SCOPE_RECEIPTS in access.scopes and mcp_tools.receipts_available()
        message, error = await read_json_body(
            request, MAX_WRITE_BODY if writes else MAX_BODY,
            reject_duplicates=True, offload=asyncio.to_thread)
        if error:
            return message
        if isinstance(message, list):
            return rpc(None, code=_INVALID_REQUEST, message="Batch requests are not supported")
        rid = message.get("id") if isinstance(message, dict) else None
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)
                or not ("id" not in message or isinstance(rid, str) or type(rid) is int)):
            # MCP: a request id is a string or an integer, never null
            return rpc(None, code=_INVALID_REQUEST, message="Invalid request")
        if "id" not in message:
            return web.Response(status=202, body=b"", headers={"Content-Length": "0", **_NO_STORE})
        params = message.get("params", {})
        if not isinstance(params, dict):
            return rpc(rid, code=_INVALID_PARAMS, message="Invalid params")
        return await dispatch(request, access, rid, message["method"], params)

    for path in (MCP, MCP + "/"):
        app.router.add_post(path, mcp)
