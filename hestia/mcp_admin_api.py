"""Consent and administration endpoints of the remote MCP connector (browser session only).

``/api/mcp-oauth/consent`` shows and decides a pending authorization request for the signed-in user;
``/api/mcp-oauth/clients`` registers and revokes connector clients (``system.manage_users``: all of
them; ``mcp.connect``: only one's own);
``/api/mcp-oauth/grants`` lists and revokes grants (own grants; a user administrator: all). The
session middleware authenticates and classifies these routes; every handler also refuses anything
but a browser cookie session (no bearer sessions, no device tokens).
"""
from __future__ import annotations

import asyncio

from pydantic import ValidationError

from . import api_contract, mcp_oauth, store_sql
from .budget import device_token
from .mcp_api import SESSION_PREFIX, _json, _record
from .mcp_oauth import OAuthError

PATH_CONSENT = SESSION_PREFIX + "consent"
PATH_CONSENT_APPROVE = PATH_CONSENT + "/approve"
PATH_CONSENT_DENY = PATH_CONSENT + "/deny"
PATH_CLIENTS = SESSION_PREFIX + "clients"
PATH_CLIENT_REVOKE = PATH_CLIENTS + "/revoke"
PATH_GRANTS = SESSION_PREFIX + "grants"
PATH_GRANT_REVOKE = PATH_GRANTS + "/revoke"
REQUEST_HEADER = api_contract.MCP_REQUEST_HEADER
MAX_SESSION_BODY = 4096


def _fail(status, code):
    return _json({"ok": False, "error": code}, status)


def register(app, read_json_body) -> None:
    def browser_user(request) -> "str | None":
        context = request.get("hestia_session_context")
        if context is None or context.carrier != "cookie" or request.get(device_token.REQUEST_KEY) is not None:
            return None
        return context.username

    def browser(request) -> "mcp_oauth.BrowserSession":
        return mcp_oauth.browser_session(request["hestia_session_context"])

    async def session_body(request, model):
        user = browser_user(request)
        if user is None:
            return None, None, _fail(403, "browser_session_required")
        if model is None:
            return user, None, None
        body, error = await read_json_body(request, MAX_SESSION_BODY, reject_duplicates=True)
        if error:
            return None, None, body
        try:
            return user, model.model_validate(body), None
        except ValidationError:
            return None, None, _fail(400, "mcp_invalid_request")

    def legacy_session(request) -> bool:
        """Consent needs a v2 session: a legacy cookie survives a password reset (no generation)."""
        return request["hestia_session_context"].session_phase != store_sql.SESSION_PHASE_V2

    async def consent(request):
        user, _, refused = await session_body(request, None)
        if refused is not None:
            return refused
        if legacy_session(request):
            return _fail(403, "mcp_sign_in_again")
        values = request.headers.getall(REQUEST_HEADER, [])
        if len(values) != 1:
            return _fail(400, "mcp_invalid_request")
        try:
            return _json(await asyncio.to_thread(lambda: mcp_oauth.consent_view(values[0], username=user)))
        except OAuthError as exc:
            return _fail(exc.status, exc.code)

    def decision(approve):
        async def handle(request):
            user, parsed, refused = await session_body(request, api_contract.McpConsentDecisionRequest)
            if refused is not None:
                return refused
            if legacy_session(request):
                return _fail(403, "mcp_sign_in_again")
            try:
                redirect_to, grant_id, client_id = await asyncio.to_thread(
                    lambda: mcp_oauth.decide(parsed.request, username=user, approve=approve, browser=browser(request)))
            except OAuthError as exc:
                return _fail(exc.status, exc.code)
            if approve:
                _record(request, user, "mcp_grant_approve", target=grant_id, detail=client_id, result="ok")
            else:
                _record(request, user, "mcp_grant_deny", target=client_id, result="ok")
            return _json({"redirect_to": redirect_to})
        return handle

    def contract_version(request) -> tuple:
        from . import web as webmod

        try:
            return webmod._contract_version(request)
        except ValueError:
            return (0, 0, 0)

    def negotiated(request, client) -> dict:
        """The client without what the caller's contract doesn't know yet."""
        if contract_version(request) < api_contract.MCP_MEMBERS_VERSION:
            del client["owner"]
        return client

    async def clients(request):
        _, _, refused = await session_body(request, None)
        if refused is not None:
            return refused
        try:
            listed = await asyncio.to_thread(lambda: mcp_oauth.list_clients(browser=browser(request)))
        except OAuthError as exc:
            return _fail(exc.status, exc.code)
        return _json({"clients": [negotiated(request, client) for client in listed]})

    async def client_create(request):
        user, parsed, refused = await session_body(request, api_contract.McpClientCreateRequest)
        if refused is not None:
            return refused
        version = contract_version(request)
        if any(name in parsed.model_fields_set and version < since for name, since in (
                ("allow_receipts", api_contract.MCP_RECEIPTS_VERSION),
                ("allow_automations", api_contract.MCP_AUTOMATIONS_VERSION),
                ("allow_devices", api_contract.ASSISTANT_DEVICES_VERSION),
                ("allow_devices_with_budget", api_contract.MCP_COMBINED_CLIENT_VERSION))):
            # Before a field existed the strict DTO refused it; an older client keeps that answer.
            return _fail(400, "mcp_invalid_request")
        try:
            client, secret = await asyncio.to_thread(
                lambda: mcp_oauth.create_client(name=parsed.name, preset=parsed.preset,
                                                redirect_uris=parsed.redirect_uris or [],
                                                auth_method=parsed.auth_method, actor=user,
                                                allow_receipts=parsed.allow_receipts or False,
                                                allow_automations=parsed.allow_automations or False,
                                                allow_devices=parsed.allow_devices or False,
                                                allow_devices_with_budget=parsed.allow_devices_with_budget or False,
                                                browser=browser(request)))
        except OAuthError as exc:
            return _fail(exc.status, exc.code)
        _record(request, user, "mcp_client_create", target=client["client_id"], result="ok")
        return _json({"client": negotiated(request, client), "client_secret": secret})

    async def client_revoke(request):
        user, parsed, refused = await session_body(request, api_contract.McpClientRevokeRequest)
        if refused is not None:
            return refused
        try:
            revoked = await asyncio.to_thread(lambda: mcp_oauth.revoke_client(parsed.client_id,
                                                                              browser=browser(request)))
        except OAuthError as exc:
            return _fail(exc.status, exc.code)
        if not revoked:
            return _fail(404, "mcp_client_not_found")
        _record(request, user, "mcp_client_revoke", target=parsed.client_id, result="ok")
        return _json({"ok": True})

    async def grants(request):
        _, _, refused = await session_body(request, None)
        if refused is not None:
            return refused
        try:
            listed = await asyncio.to_thread(lambda: mcp_oauth.list_grants(browser=browser(request)))
        except OAuthError as exc:
            return _fail(exc.status, exc.code)
        return _json({"grants": listed})

    async def grant_revoke(request):
        user, parsed, refused = await session_body(request, api_contract.McpGrantRevokeRequest)
        if refused is not None:
            return refused
        try:
            revoked = await asyncio.to_thread(lambda: mcp_oauth.revoke_grant(parsed.grant_id,
                                                                             browser=browser(request)))
        except OAuthError as exc:
            return _fail(exc.status, exc.code)
        if not revoked:
            return _fail(404, "mcp_grant_not_found")
        _record(request, user, "mcp_grant_revoke", target=parsed.grant_id, result="ok")
        return _json({"ok": True})

    app.router.add_get(PATH_CONSENT, consent, allow_head=False)
    app.router.add_post(PATH_CONSENT_APPROVE, decision(True))
    app.router.add_post(PATH_CONSENT_DENY, decision(False))
    app.router.add_get(PATH_CLIENTS, clients, allow_head=False)
    app.router.add_post(PATH_CLIENTS, client_create)
    app.router.add_post(PATH_CLIENT_REVOKE, client_revoke)
    app.router.add_get(PATH_GRANTS, grants, allow_head=False)
    app.router.add_post(PATH_GRANT_REVOKE, grant_revoke)
