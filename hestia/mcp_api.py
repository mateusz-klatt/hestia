"""HTTP surface of the remote MCP connector (claude.ai and ChatGPT custom connectors): gating,
OAuth discovery, and the authorization, token and revocation endpoints.

Own-auth paths (``/api/mcp``, ``/api/mcp/*`` and the ``/.well-known`` discovery documents) bypass the
session and device-token middleware: the MCP endpoint takes an OAuth bearer access token, and the
token and revocation endpoints authenticate the client. The consent and administration endpoints
under ``/api/mcp-oauth/`` are ordinary session routes, accepted only from a browser cookie session
(:mod:`hestia.mcp_admin_api`); the JSON-RPC transport is :mod:`hestia.mcp_rpc`.
With ``HESTIA_MCP_ENABLED`` off (or no canonical https ``HESTIA_PUBLIC_ORIGIN``, or app login off)
every one of these paths, and the consent page, answers an empty ``no-store`` 404 before any
credential is read.

Query strings and bodies of these paths are never logged, and a store failure is logged by its
exception class only (no SQL parameters). The authorization, token and revocation endpoints share
the login rate limiter, each with one fixed bucket per client IP taken before any credential is
parsed, so unauthenticated client ids cannot allocate limiter buckets.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import time
from urllib.parse import parse_qsl, unquote_plus

from aiohttp import web
from sqlalchemy.exc import SQLAlchemyError

from . import mcp_oauth
from .budget import consent_context
from .budget.config import BudgetConfigError
from .mcp_oauth import OAuthError
from .proxy import _audit

MCP = mcp_oauth.MCP_PATH
PATH_RESOURCE_METADATA = "/.well-known/oauth-protected-resource" + MCP
PATH_SERVER_METADATA = "/.well-known/oauth-authorization-server" + MCP
_OIDC = "/.well-known/openid-configuration"
_WELL_KNOWN = frozenset({PATH_RESOURCE_METADATA, PATH_SERVER_METADATA, _OIDC, _OIDC + MCP})
_NOT_FOUND = (_OIDC, _OIDC + MCP, MCP + _OIDC, MCP + "/register")
SESSION_PREFIX = "/api/mcp-oauth/"
MAX_FORM = 8192
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache", "Referrer-Policy": "no-referrer"}
# Login-limiter bucket names; the NUL keeps them apart from every username.
_BUCKET_AUTHORIZE = "\0mcp/authorize"
_BUCKET_CLIENT = "\0mcp/client"
_log = logging.getLogger(__name__)


def own_auth_path(path: str) -> bool:
    """Paths that authenticate themselves (bearer token or client credentials, or none)."""
    return path == MCP or path.startswith(MCP + "/") or path in _WELL_KNOWN


def gated_path(path: str) -> bool:
    """Every connector path, the consent page included: an empty 404 while the connector is off."""
    return own_auth_path(path) or path.startswith(SESSION_PREFIX) or path == mcp_oauth.CONSENT_PAGE


def disabled_response() -> web.Response:
    return web.Response(status=404, body=b"", headers={"Content-Length": "0", **_NO_STORE})


async def own_auth(request, handler):
    """Run an own-auth path's handler; the router's 404/405 answers and any raised HTTP error get the
    no-store policy too."""
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        exc.headers.update(_NO_STORE)
        raise
    response.headers.update(_NO_STORE)
    return response


def no_store(response):
    """Apply the connector's cache policy to a response (the consent page)."""
    response.headers.update(_NO_STORE)
    return response


def _json(payload, status=200, headers=None) -> web.Response:
    return web.json_response(payload, status=status, headers={**_NO_STORE, **(headers or {})})


def _record(request, actor, action, *, target=None, detail=None, result=None) -> None:
    from . import web as webmod

    rt = request.app[webmod._RT_KEY]
    if getattr(rt, "audit_engine", None) is not None:
        _audit(rt, actor, action, target=target, detail=detail, result=result)


def _client_actor(client_id) -> str:
    return "mcp-client:" + client_id


# --- discovery -------------------------------------------------------------------------------------

def _advertised_scopes() -> list:
    """The supported scopes, without those for receipts while receipts are disabled."""
    from .mcp_tools import receipts_available

    hidden = () if receipts_available() else (mcp_oauth.SCOPE_RECEIPTS_READ, mcp_oauth.SCOPE_RECEIPTS)
    return [scope for scope in mcp_oauth.SCOPES_SUPPORTED if scope not in hidden]


async def _resource_metadata(_request):  # NOSONAR S7503: aiohttp route handlers must be coroutines
    issuer = mcp_oauth.resource()
    return _json({"resource": issuer, "authorization_servers": [issuer],
                  "scopes_supported": _advertised_scopes(), "bearer_methods_supported": ["header"],
                  "resource_name": "Hestia"})


async def _server_metadata(_request):  # NOSONAR S7503: aiohttp route handlers must be coroutines
    issuer = mcp_oauth.resource()
    methods = list(mcp_oauth.AUTH_METHODS)
    return _json({
        "issuer": issuer, "authorization_endpoint": issuer + "/authorize", "token_endpoint": issuer + "/token",
        "revocation_endpoint": issuer + "/revoke", "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": methods,
        "revocation_endpoint_auth_methods_supported": methods,
        "scopes_supported": _advertised_scopes(),
        "authorization_response_iss_parameter_supported": True,
    })


async def _not_found(_request):  # NOSONAR S7503: aiohttp route handlers must be coroutines
    return _json({"error": "not_found"}, 404)


# --- OAuth endpoints -------------------------------------------------------------------------------

async def _store(function, *args, **kwargs):
    """Run a store call in a worker thread; a database failure becomes a sanitized ``server_error``."""
    try:
        return await asyncio.to_thread(function, *args, **kwargs)
    except SQLAlchemyError as exc:
        _log.error("MCP OAuth store failure: %s", type(exc).__name__)
        raise OAuthError("server_error", 500) from None


def _limited(request, limiter, key) -> "int | None":
    try:
        source = consent_context.login_ip(request)
    except (ValueError, BudgetConfigError):
        raise OAuthError("invalid_request") from None
    return limiter.take(key, source, time.monotonic())


def _rate_limited(retry) -> web.Response:
    return _json({"error": "slow_down"}, 429, {"Retry-After": str(retry)})


async def _read_capped(request) -> bytes:
    """The decoded request body, refused once it exceeds :data:`MAX_FORM` bytes (whatever the
    Content-Length or Content-Encoding says) or when it cannot be decoded."""
    body = bytearray()
    try:
        while chunk := await request.content.read(MAX_FORM + 1 - len(body)):
            body += chunk
            if len(body) > MAX_FORM:
                raise OAuthError("invalid_request")
    except web.RequestPayloadError:  # a body that cannot be decoded (corrupt gzip, broken chunking)
        raise OAuthError("invalid_request") from None
    return bytes(body)


async def _form(request) -> dict:
    ctype = request.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if ctype != "application/x-www-form-urlencoded":
        raise OAuthError("invalid_request")
    body = await _read_capped(request)
    if not body:
        raise OAuthError("invalid_request")
    try:
        pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True)
    except (UnicodeDecodeError, ValueError):
        raise OAuthError("invalid_request") from None
    form = dict(pairs)
    if len(form) != len(pairs):
        raise OAuthError("invalid_request")
    return form


def _basic(request) -> bool:
    return request.headers.get("Authorization", "")[:6].lower() == "basic "


def _credentials(request, form) -> tuple:
    """``(client_id, secret, method)`` from exactly one RFC 6749 §2.3.1 method."""
    headers = request.headers.getall("Authorization", [])
    if len(headers) > 1:
        raise OAuthError("invalid_request")
    if _basic(request):
        if "client_secret" in form:
            raise OAuthError("invalid_request")
        try:
            decoded = base64.b64decode(headers[0][6:], validate=True).decode("utf-8")
        except ValueError:  # binascii.Error, UnicodeDecodeError and non-ASCII header text alike
            raise OAuthError("invalid_client", 401) from None
        raw_id, separator, raw_secret = decoded.partition(":")
        client_id = unquote_plus(raw_id)
        if not separator or not client_id or form.get("client_id", client_id) != client_id:
            raise OAuthError("invalid_client", 401)
        return client_id, unquote_plus(raw_secret), "client_secret_basic"
    if headers or not form.get("client_id") or "client_secret" not in form:
        raise OAuthError("invalid_client", 401)
    return form["client_id"], form["client_secret"], "client_secret_post"


def _oauth_error(request, exc: OAuthError, basic: bool) -> web.Response:
    if exc.audit is not None:
        _record(request, "mcp", exc.audit, target=exc.grant_id, result="revoked")
    headers = {"WWW-Authenticate": 'Basic realm="hestia-mcp"'} if exc.status == 401 and basic else {}
    return _json({"error": exc.code}, exc.status, headers)


def register(app, *, login_limiter) -> None:
    async def authorize(request):
        try:
            retry = _limited(request, login_limiter, _BUCKET_AUTHORIZE)
            if retry is not None:
                return _rate_limited(retry)
            location = await _store(mcp_oauth.authorize, list(request.query.items()))
        except OAuthError as exc:
            return _json({"error": exc.code}, exc.status)
        return web.Response(status=302, headers={"Location": location, **_NO_STORE})

    async def token(request):
        basic = _basic(request)
        try:
            retry = _limited(request, login_limiter, _BUCKET_CLIENT)
            if retry is not None:
                return _rate_limited(retry)
            form = await _form(request)
            client_id, secret, method = _credentials(request, form)
            body = await _store(mcp_oauth.token, form, client_id=client_id, secret=secret, method=method)
        except OAuthError as exc:
            return _oauth_error(request, exc, basic)
        return _json(body)

    async def revoke(request):
        basic = _basic(request)
        try:
            retry = _limited(request, login_limiter, _BUCKET_CLIENT)
            if retry is not None:
                return _rate_limited(retry)
            form = await _form(request)
            client_id, secret, method = _credentials(request, form)
            if "token" not in form:
                raise OAuthError("invalid_request")
            grant_id = await _store(mcp_oauth.revoke_token, form["token"], client_id=client_id, secret=secret,
                                    method=method)
        except OAuthError as exc:
            return _oauth_error(request, exc, basic)
        if grant_id is not None:
            _record(request, _client_actor(client_id), "mcp_grant_revoke", target=grant_id, result="ok")
        return _json({})

    for path in (PATH_RESOURCE_METADATA, MCP + "/.well-known/oauth-protected-resource"):
        app.router.add_get(path, _resource_metadata, allow_head=False)
    for path in (PATH_SERVER_METADATA, MCP + "/.well-known/oauth-authorization-server"):
        app.router.add_get(path, _server_metadata, allow_head=False)
    for path in _NOT_FOUND:
        app.router.add_get(path, _not_found, allow_head=False)
        app.router.add_post(path, _not_found)
    app.router.add_get(MCP + "/authorize", authorize, allow_head=False)
    app.router.add_post(MCP + "/token", token)
    app.router.add_post(MCP + "/revoke", revoke)
