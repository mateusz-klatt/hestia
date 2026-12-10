"""The remote MCP endpoint: stateless JSON-RPC 2.0 over POST ``/api/mcp`` (and ``/api/mcp/``).

Responses are ``application/json`` (no SSE, no ``Mcp-Session-Id``); GET and DELETE answer 405. A
present ``Origin`` must be the public origin (DNS-rebinding guard). The bearer access token is
verified first; a missing or rejected token gets 401 with the RFC 9728 ``resource_metadata``
challenge. Methods: ``initialize``, ``ping``, ``tools/list``, ``tools/call`` and notifications
(202). ``tools/call`` is limited per grant (60/min), the rest share a larger budget (600/min).
"""
from __future__ import annotations

import asyncio
import time

from aiohttp import web

from . import api_contract, mcp_oauth, mcp_tools
from .alarm import take_quota
from .mcp_api import _NO_STORE, MCP, PATH_RESOURCE_METADATA, _json

PROTOCOL_VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")
MAX_BODY = 65536
CALL_LIMIT = 60
HANDSHAKE_LIMIT = 600
RATE_WINDOW = 60.0
_INSTRUCTIONS = ("Hestia is a private household server. Tools are read-only: budget reports for the "
                 "signed-in user's ledger and the away-alarm status. Amounts are decimal strings.")
_INVALID_REQUEST, _METHOD_NOT_FOUND, _INVALID_PARAMS, _INTERNAL_ERROR = -32600, -32601, -32602, -32603


def register(app, read_json_body, *, session_secret) -> None:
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

    async def dispatch(request, access, rid, method, params):
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1]
            return rpc(rid, result={
                "protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "hestia", "title": "Hestia", "version": api_contract.CONTRACT_VERSION},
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
            name = params.get("name")
            if name not in mcp_tools.TOOLS:
                return rpc(rid, code=_INVALID_PARAMS, message="Unknown tool")
            result = await mcp_tools.call(access, name, params.get("arguments"), secret=session_secret,
                                          alarm_engine=lambda: alarm_engine(request))
            return rpc(rid, result=result)
        return rpc(rid, code=_METHOD_NOT_FOUND, message="Method not found")

    async def mcp(request):
        if not origin_allowed(request):
            return _json({"error": "origin_forbidden"}, 403)
        headers = request.headers.getall("Authorization", [])
        raw = headers[0] if len(headers) == 1 else ""
        if raw[:7].lower() != "bearer ":
            return unauthorized(bool(headers))
        access = await asyncio.to_thread(mcp_oauth.authenticate_access, raw[7:])
        if access is None:
            return unauthorized(True)
        message, error = await read_json_body(request, MAX_BODY, reject_duplicates=True)
        if error:
            return message
        if isinstance(message, list):
            return rpc(None, code=_INVALID_REQUEST, message="Batch requests are not supported")
        rid = message.get("id") if isinstance(message, dict) else None
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)
                or not (rid is None or isinstance(rid, str) or type(rid) is int)):
            return rpc(None, code=_INVALID_REQUEST, message="Invalid request")
        if "id" not in message:
            return web.Response(status=202, body=b"", headers={"Content-Length": "0", **_NO_STORE})
        params = message.get("params", {})
        if not isinstance(params, dict):
            return rpc(rid, code=_INVALID_PARAMS, message="Invalid params")
        method = message["method"]
        kind, limit = ("call", CALL_LIMIT) if method == "tools/call" else ("handshake", HANDSHAKE_LIMIT)
        wait = take_quota(("mcp", kind, access.grant_id), limit, RATE_WINDOW, time.time())
        if wait is not None:
            return _json({"error": "rate_limited"}, 429, {"Retry-After": str(wait)})
        return await dispatch(request, access, rid, method, params)

    for path in (MCP, MCP + "/"):
        app.router.add_post(path, mcp)
