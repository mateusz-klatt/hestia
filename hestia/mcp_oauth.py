"""OAuth 2.1 authorization server state for the remote MCP connector (store and service).

Clients are pre-registered (no dynamic registration): by an administrator for everybody, or by a
member with ``mcp.connect`` for that member alone (``McpOAuthClient.owner``). A browser user
approves one pending authorization request; that creates a grant (client, user, scopes) and a
single-use code. Access tokens (``hmcp1.``, 900 s) and rotating refresh tokens (``hmcr1.``,
90 days, only with ``offline_access``) are opaque random strings; only SHA-256 digests are
stored, as for the client secret (32 random bytes, so a fast hash is enough).

Every MCP call re-checks token, grant, client and user liveness in the same SQLite snapshot
that serves the data (:func:`verify_live`, through :mod:`hestia.budget.ingress_credential`),
and the permissions a tool needs are the user's live permissions intersected with the
scope ceiling (:data:`SCOPE_PERMISSIONS`). Revoking a client revokes its grants with every
token, and so does invalidating a user's account credentials (password change or reset, or
disable, through ``store_sql._invalidate_account_credentials``). A member who loses
``mcp.connect`` loses their own clients for good (:func:`revoke_lost_clients`). Logging out
(including logout-all) ends browser sessions only; it does not revoke connector grants.

All functions are synchronous: the HTTP layer runs them with ``asyncio.to_thread``.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

from sqlalchemy import and_, delete, exists, func, not_, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from .alarm import _begin_immediate_or_fail
from .db import (AppMeta, McpOAuthClient, McpOAuthCode, McpOAuthGrant, McpOAuthRequest, McpOAuthToken,
                 McpReceiptSubmission, User, _is_sqlite_contention, init_db)

FLAG = "HESTIA_MCP_ENABLED"
MCP_PATH = "/api/mcp"
CONSENT_PAGE = "/oauth/authorize"
ICON_ICO, ICON_SVG = "/favicon.ico", "/favicon.svg"
ICON_ICO_TYPE, ICON_SVG_TYPE = "image/x-icon", "image/svg+xml"
ACCESS_TTL = 900
REFRESH_TTL = 90 * 86400
CODE_TTL = 120
REQUEST_TTL = 300
MAX_PENDING_PER_CLIENT = 20
_LAST_USED_RESOLUTION = 60.0

SCOPE_BUDGET = "hestia.budget.read"
SCOPE_HOME = "hestia.home.read"
SCOPE_RECEIPTS_READ = "hestia.receipts.read"
SCOPE_RECEIPTS = "hestia.receipts.write"
SCOPE_DEVICES_READ = "hestia.devices.read"
SCOPE_DEVICES_WRITE = "hestia.devices.write"
SCOPE_AUTOMATIONS_READ = "hestia.automations.read"
SCOPE_AUTOMATIONS_WRITE = "hestia.automations.write"
SCOPE_OFFLINE = "offline_access"
SCOPE_PERMISSIONS = {
    SCOPE_BUDGET: frozenset({"budget.view"}),
    SCOPE_HOME: frozenset({"alarm.view"}),
    SCOPE_RECEIPTS_READ: frozenset({"budget.receipts.view"}),
    SCOPE_RECEIPTS: frozenset({"budget.receipts.add"}),
    SCOPE_DEVICES_READ: frozenset({"ioc.view"}),
    SCOPE_DEVICES_WRITE: frozenset({"ioc.control"}),
    SCOPE_AUTOMATIONS_READ: frozenset({"ioc.configure"}),
    SCOPE_AUTOMATIONS_WRITE: frozenset({"ioc.configure"}),
    SCOPE_OFFLINE: frozenset(),
}
SCOPE_DESCRIPTIONS = {
    SCOPE_BUDGET: "Read your budget: overview, month budget, transactions, recurring payments and forecast.",
    SCOPE_HOME: "Read the away-alarm status: mode, armed state, household presence and the last event.",
    SCOPE_RECEIPTS_READ: "Read your receipts and invoices, including shop, date and amount, and search them by item. "
                         "Documents imported from Gmail are not included.",
    SCOPE_RECEIPTS: "Write to Hestia: add receipts and invoices to your budget as drafts. You confirm each one "
                    "in Hestia. The photo or PDF goes to the assistant's provider, never to Hestia, so cover "
                    "card numbers first.",
    SCOPE_DEVICES_READ: "Read the state of your home's devices, such as lights, blinds, doors, heating and plugs, with their "
                        "names and rooms and when each one last reported. This can show whether somebody is at home.",
    SCOPE_DEVICES_WRITE: "Write to Hestia: control the devices that an administrator has chosen for assistants, such as "
                         "lights, blinds, heating and plugs. Commands take effect at once.",
    SCOPE_AUTOMATIONS_READ: "Read your home automations: what starts them, their conditions and what they do. "
                            "Includes the names of your devices and rooms.",
    SCOPE_AUTOMATIONS_WRITE: "Write to Hestia: change your home automations, which control blinds, heating, lights and "
                             "switches, or turn an automation on or off. Changes apply at once. Automations can't be "
                             "added or deleted.",
    SCOPE_OFFLINE: "Stay connected without asking again (refresh tokens, revocable at any time).",
}
SCOPES_SUPPORTED = tuple(SCOPE_PERMISSIONS)
# Read scopes that didn't exist when the first clients were registered. Any client may ask for them: the user sees each
# one on the consent page, and an existing connection keeps the scopes its user approved.
ADDED_READ_SCOPES = frozenset({SCOPE_RECEIPTS_READ, SCOPE_DEVICES_READ, SCOPE_AUTOMATIONS_READ})
# What a client that controls devices may never have unless an administrator explicitly opts in to a combined client
# (stored under COMBINED_CLIENT_PREFIX in app_meta): these contain texts written by strangers, such as the title of a
# bank transfer or a receipt, and an assistant could follow an instruction in one.
NOT_WITH_DEVICES = frozenset({SCOPE_BUDGET, SCOPE_RECEIPTS_READ, SCOPE_RECEIPTS})
COMBINED_CLIENT_PREFIX = "mcp_client_combined:"
DEVICE_CLIENT_PREFIX = "mcp_client_devices:"
AUTH_METHODS = ("client_secret_basic", "client_secret_post")
PRESETS = {
    "claude": ("https://claude.ai/api/mcp/auth_callback",),
    "chatgpt": ("https://chatgpt.com/connector_platform_oauth_redirect",),
    "custom": (),
}
MAX_REDIRECT_URIS = 5
PERMISSION_CONNECT = "mcp.connect"
# What a member may register. The callback of these presets is fixed, so a member can't have codes sent elsewhere.
MEMBER_PRESETS = frozenset({"claude", "chatgpt"})
MAX_MEMBER_CLIENTS = 5
MAX_MEMBER_REGISTRATIONS = 10
MEMBER_REGISTRATION_WINDOW = 86400
REVOKED_RETENTION = 30 * 86400
_ACCESS_PREFIX = "hmcp1."
_REFRESH_PREFIX = "hmcr1."
_CODE_PREFIX = "hmcc1."
_REQUEST_PREFIX = "hmcq1."
_SECRET_PREFIX = "hmcs1."
_CLIENT_PREFIX = "hmcpc_"
_MAX_TOKEN_TEXT = 256
_MAX_STATE = 4096  # URL-encoded, so every URL that carries it fits the common 8 KiB limits
_MAX_URI = 2048
_MAX_NAME = 80
_CHALLENGE = re.compile(r"[A-Za-z0-9._~-]{43,128}\Z", re.ASCII)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_DUMMY_HASH = hashlib.sha256(b"hestia/mcp/no-such-client").hexdigest()
# Authorization response parameters: a registered callback may not carry them in its own query.
RESPONSE_KEYS = frozenset({"code", "state", "iss", "error", "error_description", "error_uri"})
REASON_USER = "user_revoked"
REASON_ADMIN = "admin_revoked"
REASON_CLIENT = "client_revoked"
REASON_CLIENT_REQUEST = "client_revocation"
REASON_CODE_REUSE = "code_reuse"
REASON_REFRESH_REUSE = "refresh_reuse"
REASON_CREDENTIALS = "account_credentials"
REASON_PERMISSION = "permission_removed"

_clock = time.time


class OAuthError(Exception):
    """A protocol refusal with its RFC error code and HTTP status.

    ``commit`` keeps the transaction's writes (a reuse that revoked the grant); ``audit`` names the
    event the HTTP layer records, with ``grant_id``.
    """

    def __init__(self, code, status=400, *, commit=False, audit=None, grant_id=None):
        super().__init__(code)
        self.code, self.status, self.commit, self.audit, self.grant_id = code, status, commit, audit, grant_id


@dataclass(frozen=True)
class AccessGrant:
    """A verified access token: the human actor, the grant, the token digest and the granted scopes."""

    username: str
    grant_id: str
    client_id: str
    token_hash: str
    scopes: frozenset


@dataclass(frozen=True)
class BrowserSession:
    """The browser session the middleware accepted for a consent or administration request.

    Re-checked inside the write transaction (:func:`_require_browser`), so a password reset, disable
    or logout that commits while the request body is still being read cannot be outlived by a grant
    or a client change. ``generation`` and ``jti`` are ``None`` in the legacy session phase.
    """

    username: str
    generation: "int | None" = None
    jti: "str | None" = None


def browser_session(context) -> BrowserSession:
    """Build the credential from the middleware's ``ValidatedSessionContext``."""
    from . import store_sql

    v2 = context.session_phase == store_sql.SESSION_PHASE_V2
    return BrowserSession(username=context.username, generation=context.generation if v2 else None,
                          jti=context.jti if v2 else None)


def user_admin(session, username) -> bool:
    """In ``session``: the user may administer users (legacy phase: the projected ``admin`` role)."""
    from . import authz

    if authz.policy_phase(session) == authz.POLICY_PHASE_LEGACY:
        return authz.project_legacy_role(session, username) == "admin"
    return authz.authorize(session, username, "system.manage_users")


def may_connect(session, username) -> bool:
    """In ``session``: the user is enabled and may connect their own assistants (``mcp.connect``).

    Never in the legacy phase, where the role decides and grants do not count."""
    from . import authz

    return (authz.policy_phase(session) != authz.POLICY_PHASE_LEGACY
            and authz.authorize(session, username, PERMISSION_CONNECT))


def _require_browser(session, browser, *, v2=False) -> None:
    """Inside the transaction: ``browser`` is still current.

    With ``v2`` a legacy-phase session (no generation, no revocation id: nothing a password reset
    could invalidate) is refused with ``mcp_sign_in_again``. ``None`` (internal callers) checks
    nothing; the HTTP layer always passes the session."""
    if browser is None:
        return
    if v2 and browser.generation is None:
        raise OAuthError("mcp_sign_in_again", 403)
    from . import store_sql

    row = session.get(User, browser.username)
    if (row is None or row.disabled
            or (browser.generation is not None and int(row.credential_generation) != browser.generation)
            or store_sql.is_session_revoked(session, browser.jti)):
        raise OAuthError("mcp_session_invalid", 401)


def _client_scope(session, browser) -> "str | None":
    """Inside the transaction: whose clients ``browser`` manages.

    ``None`` means everybody's: a user administrator, or an internal caller without a browser. A
    member with ``mcp.connect`` manages only their own, and anyone else is refused."""
    _require_browser(session, browser)
    if browser is None or user_admin(session, browser.username):
        return None
    if not may_connect(session, browser.username):
        raise OAuthError("mcp_forbidden", 403)
    return browser.username


def public_origin():
    from . import web

    return web._canonical_https_origin(os.environ.get("HESTIA_PUBLIC_ORIGIN"), allow_trailing_slash=True)


def enabled() -> bool:
    """The connector is on only with the exact flag and a canonical https public origin."""
    return os.environ.get(FLAG) == "1" and public_origin() is not None


def resource() -> str:
    """The RFC 8707 resource and the issuer: ``<origin>/api/mcp``, byte-exact, no trailing slash."""
    return public_origin() + MCP_PATH


def icons() -> list:
    """The server's icons for ``serverInfo``, from the same origin."""
    origin = public_origin()
    return [{"src": origin + ICON_SVG, "mimeType": ICON_SVG_TYPE, "sizes": ["any"]},
            {"src": origin + ICON_ICO, "mimeType": ICON_ICO_TYPE, "sizes": ["16x16", "32x32", "48x48", "96x96"]}]


def scope_ceiling(scopes) -> frozenset:
    """The permission ceiling a scope set allows."""
    return frozenset().union(*(SCOPE_PERMISSIONS.get(scope, frozenset()) for scope in scopes))


def digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


def _sessions_engine():
    engine, _ = init_db()
    return engine


@contextmanager
def _write():
    """One ``BEGIN IMMEDIATE`` transaction; an :class:`OAuthError` with ``commit`` keeps its writes."""
    with Session(_sessions_engine()) as session:
        session.execute(text("BEGIN IMMEDIATE"))
        try:
            yield session
        except OAuthError as exc:
            if exc.commit:
                session.commit()
            raise
        session.commit()


@contextmanager
def _read():
    with Session(_sessions_engine()) as session:
        session.execute(text("BEGIN"))
        try:
            yield session
        finally:
            session.rollback()


def _with_query(uri: str, params: dict) -> str:
    """Append non-empty parameters after the registered query, whose bytes are kept as they are."""
    parts = urlsplit(uri)
    added = urlencode([(key, value) for key, value in params.items() if value is not None])
    query = "&".join(part for part in (parts.query, added) if part)
    return urlunsplit(parts._replace(query=query))


def _scopes(value) -> list:
    """The distinct scopes of a scope string, in the order given (RFC 6749 §3.3: a set of values)."""
    return list(dict.fromkeys(value.split())) if isinstance(value, str) else []


def valid_redirect_uri(uri) -> bool:
    """An absolute https URI with a host and no fragment or userinfo, at most 2048 characters, whose
    query does not already carry an authorization response parameter (:data:`RESPONSE_KEYS`)."""
    if not isinstance(uri, str) or not uri or len(uri) > _MAX_URI or _CONTROL.search(uri) or " " in uri:
        return False
    try:
        parts = urlsplit(uri)
        _ = parts.port
    except ValueError:
        return False
    reserved = any(key in RESPONSE_KEYS for key, _ in parse_qsl(parts.query, keep_blank_values=True))
    return (parts.scheme == "https" and bool(parts.hostname) and "@" not in parts.netloc
            and not parts.fragment and "#" not in uri and not reserved)


def _combined_key(client_id: str) -> str:
    return COMBINED_CLIENT_PREFIX + client_id


def _devices_key(client_id: str) -> str:
    return DEVICE_CLIENT_PREFIX + client_id


def _is_combined(session, client_id: str) -> bool:
    return session.get(AppMeta, _combined_key(client_id)) is not None


def _has_device_grant(session, client_id: str) -> bool:
    return any(
        SCOPE_DEVICES_WRITE in _scopes(scopes)
        for scopes in session.scalars(select(McpOAuthGrant.scopes).where(McpOAuthGrant.client_id == client_id))
    )


def _is_device_isolated(session, client, own) -> bool:
    return (
        SCOPE_DEVICES_WRITE in own
        or session.get(AppMeta, _devices_key(client.client_id)) is not None
        or _has_device_grant(session, client.client_id)
    )


def _client_scopes(session, client) -> list:
    """What a client may ask for: the scopes it was registered with, and the read scopes added since."""
    own = ADDED_READ_SCOPES.union(_scopes(client.scopes))
    if not _is_combined(session, client.client_id) and _is_device_isolated(session, client, own):
        own -= NOT_WITH_DEVICES
    return [scope for scope in SCOPES_SUPPORTED if scope in own]


def _effective_scopes(session, scopes_text: str, client) -> list:
    allowed = frozenset(_client_scopes(session, client))
    return [scope for scope in _scopes(scopes_text) if scope in allowed]


def _client_view(session, row: McpOAuthClient) -> dict:
    return {
        "client_id": row.client_id, "name": row.name, "auth_method": row.auth_method,
        "redirect_uris": json.loads(row.redirect_uris), "scopes": _client_scopes(session, row),
        "created_by": row.created_by, "created_at": row.created_at, "revoked_at": row.revoked_at,
        "owner": row.owner,
    }


def _check_member_client(session, client, *, preset, redirect_uris, opt_in) -> None:
    """Inside the transaction that adds ``client``: its owner may register it.

    Of the scopes in ``opt_in`` a member may choose only the one for receipts, and only with the
    permission to add them. Revoked clients count for the daily limit, which would otherwise be no
    limit at all."""
    from . import authz

    chosen = {scope for scope, allowed in opt_in.items() if allowed}
    if preset not in MEMBER_PRESETS or redirect_uris or chosen - {SCOPE_RECEIPTS}:
        raise OAuthError("mcp_client_invalid")
    if chosen:
        target = authz.resolve_budget_target(session, client.owner)
        if target is None or not authz.authorize(session, client.owner, "budget.receipts.add", owner=target):
            raise OAuthError("mcp_forbidden", 403)
    own = select(func.count()).select_from(McpOAuthClient).where(McpOAuthClient.owner == client.owner)
    recent = McpOAuthClient.created_at > client.created_at - MEMBER_REGISTRATION_WINDOW
    if session.scalar(own.where(recent)) >= MAX_MEMBER_REGISTRATIONS:
        raise OAuthError("mcp_client_rate", 429)
    if session.scalar(own.where(McpOAuthClient.revoked_at.is_(None))) >= MAX_MEMBER_CLIENTS:
        raise OAuthError("mcp_client_limit", 409)


def create_client(*, name, preset, redirect_uris, auth_method, actor, allow_receipts=False, allow_automations=False,
                  allow_devices=False, allow_devices_with_budget=False, browser=None) -> tuple:
    """Register a client and return ``(client view, secret)``; the secret is never stored or shown again.

    Only a client registered with ``allow_receipts`` may be granted the scope that adds receipts, and only one
    registered with ``allow_automations`` the scope that changes automations. One registered with
    ``allow_devices`` may be granted the scope that controls devices, and gets none in :data:`NOT_WITH_DEVICES`
    unless an administrator also sets ``allow_devices_with_budget``. What a member registers belongs to
    that member; what an administrator registers is for everybody."""
    if _CONTROL.search(name) or not name.strip():
        raise OAuthError("mcp_client_invalid")
    uris = list(dict.fromkeys([*PRESETS[preset], *redirect_uris]))
    if not uris or len(uris) > MAX_REDIRECT_URIS or not all(valid_redirect_uri(uri) for uri in uris):
        raise OAuthError("mcp_client_invalid")
    if allow_devices_with_budget and not allow_devices:
        raise OAuthError("mcp_client_invalid")
    if allow_devices and allow_receipts and not allow_devices_with_budget:
        raise OAuthError("mcp_client_invalid")
    secret = _SECRET_PREFIX + secrets.token_urlsafe(32)
    opt_in = {SCOPE_RECEIPTS: allow_receipts, SCOPE_AUTOMATIONS_WRITE: allow_automations,
              SCOPE_DEVICES_WRITE: allow_devices}
    excluded = NOT_WITH_DEVICES if allow_devices and not allow_devices_with_budget else frozenset()
    now = _clock()
    row = McpOAuthClient(
        client_id=_CLIENT_PREFIX + secrets.token_urlsafe(16), name=name.strip()[:_MAX_NAME],
        secret_hash=digest(secret), auth_method=auth_method, redirect_uris=json.dumps(uris),
        scopes=" ".join(scope for scope in SCOPES_SUPPORTED if opt_in.get(scope, True) and scope not in excluded),
        created_by=actor, created_at=now, revoked_at=None,
    )
    with _write() as session:
        row.owner = _client_scope(session, browser)
        if row.owner is not None:
            _check_member_client(session, row, preset=preset, redirect_uris=redirect_uris, opt_in=opt_in)
        _prune(session, now)
        session.add(row)
        if allow_devices:
            session.add(AppMeta(key=_devices_key(row.client_id), value="1"))
        if allow_devices_with_budget:
            session.add(AppMeta(key=_combined_key(row.client_id), value="1"))
        session.flush()
        view = _client_view(session, row)
    return view, secret


def list_clients(*, browser=None) -> list:
    """The clients, newest first. With ``browser``, a member sees only their own."""
    query = select(McpOAuthClient).order_by(McpOAuthClient.created_at.desc())
    with _read() as session:
        owner = _client_scope(session, browser)
        if owner is not None:
            query = query.where(McpOAuthClient.owner == owner)
        return [_client_view(session, row) for row in session.scalars(query)]


def _revoke_grants(session, condition, reason, now) -> list:
    ids = list(session.scalars(select(McpOAuthGrant.id).where(condition, McpOAuthGrant.revoked_at.is_(None))))
    if ids:
        session.execute(update(McpOAuthGrant).where(McpOAuthGrant.id.in_(ids))
                        .values(revoked_at=now, revoked_reason=reason))
        session.execute(update(McpOAuthToken).where(McpOAuthToken.grant_id.in_(ids),
                                                    McpOAuthToken.revoked_at.is_(None)).values(revoked_at=now))
    return ids


def revoke_client(client_id, *, browser=None) -> bool:
    """Revoke a client and all its grants. ``False`` when unknown or already revoked, and for a
    member also when it is not their own."""
    now = _clock()
    with _write() as session:
        owner = _client_scope(session, browser)
        row = session.get(McpOAuthClient, client_id)
        if row is None or row.revoked_at is not None or (owner is not None and row.owner != owner):
            return False
        row.revoked_at = now
        session.execute(delete(AppMeta).where(AppMeta.key == _combined_key(client_id)))
        _revoke_grants(session, McpOAuthGrant.client_id == client_id, REASON_CLIENT, now)
        _prune(session, now)
        return True


def revoke_user_grants(session, username) -> None:
    """Revoke every grant of ``username`` inside the caller's credential-invalidation transaction."""
    _revoke_grants(session, McpOAuthGrant.username == username, REASON_CREDENTIALS, _clock())


def revoke_lost_clients(session, username, *, actor) -> None:
    """Inside the transaction in which ``actor`` changed the permissions of ``username``: without
    ``mcp.connect`` their own clients end with every grant and token, and each leaves an audit row.
    Giving the permission back revives nothing, because the clients stay revoked."""
    from . import store_sql

    if may_connect(session, username):
        return
    now = _clock()
    for row in session.scalars(select(McpOAuthClient).where(McpOAuthClient.owner == username,
                                                            McpOAuthClient.revoked_at.is_(None))).all():
        row.revoked_at = now
        _revoke_grants(session, McpOAuthGrant.client_id == row.client_id, REASON_PERMISSION, now)
        store_sql.append_audit_in_session(session, actor=actor, action="mcp_client_revoke", target=row.client_id,
                                          detail=REASON_PERMISSION, result="ok", ts=now)


def list_grants(username=None, *, browser=None) -> list:
    """Active grants, newest first: one user's, or everyone's when ``username`` is ``None``.

    With ``browser`` the session and the user-administrator decision are taken in the same read
    snapshot: an administrator sees every grant, anyone else only their own."""
    query = (select(McpOAuthGrant, McpOAuthClient.name).join(McpOAuthClient)
             .where(McpOAuthGrant.revoked_at.is_(None)).order_by(McpOAuthGrant.created_at.desc()).limit(500))
    with _read() as session:
        if browser is not None:
            _require_browser(session, browser)
            username = None if user_admin(session, browser.username) else browser.username
        if username is not None:
            query = query.where(McpOAuthGrant.username == username)
        return [{"id": grant.id, "client_id": grant.client_id, "client_name": name, "username": grant.username,
                 "scopes": _scopes(grant.scopes), "created_at": grant.created_at,
                 "last_used_at": grant.last_used_at} for grant, name in session.execute(query)]


def revoke_grant(grant_id, *, actor=None, admin=False, browser=None) -> bool:
    """Revoke one active grant the actor owns (an administrator: any). ``False`` when not found.

    With ``browser`` the actor is its user, and the session and the user-administrator decision are
    re-checked inside the write transaction."""
    now = _clock()
    with _write() as session:
        if browser is not None:
            _require_browser(session, browser)
            actor, admin = browser.username, user_admin(session, browser.username)
        row = session.get(McpOAuthGrant, grant_id)
        if row is None or row.revoked_at is not None or not (admin or row.username == actor):
            return False
        _revoke_grants(session, McpOAuthGrant.id == grant_id, REASON_USER if row.username == actor else REASON_ADMIN,
                       now)
        _prune(session, now)
        return True


def _prune(session, now) -> None:
    """Delete expired rows and aged revocations while keeping live families and referenced parents.

    Rotation gives the successor a fresh lifetime, so a predecessor can expire first; keeping its
    digest makes a late replay still a detected reuse (RFC 9700 §4.14.2), not an unknown token.
    Revoked grants and revoked member clients stay for ``REVOKED_RETENTION`` (and member clients
    across ``MEMBER_REGISTRATION_WINDOW``) and are deleted only once no child rows remain.
    """
    session.execute(delete(McpOAuthRequest).where(McpOAuthRequest.expires_at < now))
    session.execute(delete(McpOAuthCode).where(McpOAuthCode.expires_at < now))
    live_families = select(McpOAuthToken.family_id).where(
        McpOAuthToken.kind == "refresh", McpOAuthToken.revoked_at.is_(None), McpOAuthToken.expires_at >= now,
    )
    session.execute(delete(McpOAuthToken).where(
        McpOAuthToken.expires_at < now,
        not_(and_(McpOAuthToken.kind == "refresh", McpOAuthToken.family_id.in_(live_families)))))
    stale_before = now - REVOKED_RETENTION
    stale_grants = select(McpOAuthGrant.id).where(
        McpOAuthGrant.revoked_at.is_not(None), McpOAuthGrant.revoked_at <= stale_before,
    )
    session.execute(delete(McpOAuthToken).where(
        McpOAuthToken.grant_id.in_(stale_grants), McpOAuthToken.revoked_at.is_not(None),
    ))
    deletable_grants = (
        McpOAuthGrant.revoked_at.is_not(None), McpOAuthGrant.revoked_at <= stale_before,
        ~exists().where(McpOAuthCode.grant_id == McpOAuthGrant.id),
        ~exists().where(McpOAuthToken.grant_id == McpOAuthGrant.id),
    )
    # Persist device isolation before dropping aged revoked grants so legacy clients never lose it.
    device_clients = {
        client_id
        for client_id, scopes in session.execute(
            select(McpOAuthGrant.client_id, McpOAuthGrant.scopes).where(*deletable_grants)
        )
        if SCOPE_DEVICES_WRITE in _scopes(scopes)
    }
    for client_id in device_clients:
        session.merge(AppMeta(key=_devices_key(client_id), value="1"))
    session.execute(delete(McpOAuthGrant).where(*deletable_grants))
    session.execute(delete(McpOAuthClient).where(
        McpOAuthClient.owner.is_not(None),
        McpOAuthClient.revoked_at.is_not(None),
        McpOAuthClient.revoked_at <= stale_before,
        McpOAuthClient.created_at <= now - MEMBER_REGISTRATION_WINDOW,
        ~exists().where(McpOAuthRequest.client_id == McpOAuthClient.client_id),
        ~exists().where(McpOAuthGrant.client_id == McpOAuthClient.client_id),
        ~exists().where(McpReceiptSubmission.client_id == McpOAuthClient.client_id),
    ))


def _client_works(session, row) -> bool:
    """The client is not revoked and, if it belongs to a member, that member is enabled and may connect.

    Every path that accepts a client asks here: authorization request, consent, token and
    revocation endpoint, and each MCP call."""
    return row.revoked_at is None and (row.owner is None or may_connect(session, row.owner))


def _live_client(session, client_id):
    row = session.get(McpOAuthClient, client_id) if isinstance(client_id, str) and client_id else None
    return row if row is not None and _client_works(session, row) else None


def _state_fits(state) -> bool:
    return len(quote_plus(state or "")) <= _MAX_STATE


def _allowed_scopes(session, requested, client) -> list:
    """The requested scopes this client may have. Assistants request every scope the discovery
    document lists, so one registered without the write scope gets its own set, never an error
    (RFC 6749 §3.3: the token response says which)."""
    allowed = _client_scopes(session, client)
    return [scope for scope in requested if scope in allowed]


def _authorize_error(session, params, client) -> "str | None":
    if params.get("response_type") != "code":
        return "unsupported_response_type"
    requested = _scopes(params.get("scope"))
    if not set(requested) <= set(SCOPES_SUPPORTED) or not _allowed_scopes(session, requested, client):
        return "invalid_scope"
    challenge = params.get("code_challenge", "")
    if (params.get("code_challenge_method") != "S256" or not _CHALLENGE.match(challenge)
            or not _state_fits(params.get("state"))):
        return "invalid_request"
    if params.get("resource") != resource():
        return "invalid_target"
    return None


def authorize(pairs) -> str:
    """Validate an authorization request and return the 302 target.

    An untrusted client or callback (or a repeated parameter) raises ``invalid_request`` without a
    redirect. Other refusals redirect to the registered callback with ``error``, ``state`` and ``iss``.
    Success stores a pending request and returns the consent page with the opaque id in the fragment.
    """
    params = dict(pairs)
    if len(params) != len(pairs):
        raise OAuthError("invalid_request")
    now = _clock()
    with _write() as session:
        client = _live_client(session, params.get("client_id"))
        redirect_uri = params.get("redirect_uri")
        if client is None or redirect_uri not in json.loads(client.redirect_uris):
            raise OAuthError("invalid_request")
        state = params.get("state")
        error = _authorize_error(session, params, client)
        if error is not None:
            # An oversized state is dropped: echoing it could make the redirect itself undeliverable.
            return _with_query(redirect_uri, {"error": error, "state": state if _state_fits(state) else None,
                                              "iss": resource()})
        _prune(session, now)
        pending = session.scalar(select(func.count()).select_from(McpOAuthRequest).where(
            McpOAuthRequest.client_id == client.client_id, McpOAuthRequest.decided_at.is_(None)))
        if pending >= MAX_PENDING_PER_CLIENT:
            raise OAuthError("temporarily_unavailable", 429)
        raw = _REQUEST_PREFIX + secrets.token_urlsafe(32)
        session.add(McpOAuthRequest(
            id_hash=digest(raw), client_id=client.client_id, redirect_uri=redirect_uri, state=state,
            scopes=" ".join(_allowed_scopes(session, _scopes(params["scope"]), client)), code_challenge=params["code_challenge"],
            resource=params["resource"], created_at=now, expires_at=now + REQUEST_TTL, decided_at=None,
        ))
    return public_origin() + CONSENT_PAGE + "#" + urlencode({"request": raw})


def _pending(session, raw, now, username):
    """The pending request and its client, for ``username`` to see or decide.

    Only its owner may do either with a member's client. Anyone else, administrators included,
    learns nothing about the owner or the client."""
    known = isinstance(raw, str) and raw.startswith(_REQUEST_PREFIX)
    row = session.get(McpOAuthRequest, digest(raw)) if known else None
    client = None if row is None else _live_client(session, row.client_id)
    if client is None or row.decided_at is not None or row.expires_at <= now or row.resource != resource():
        raise OAuthError("mcp_request_not_found", 404)
    if client.owner is not None and client.owner != username:
        raise OAuthError("mcp_client_owner_only", 403)
    return row, client


def consent_view(raw, *, username=None) -> dict:
    """What the consent page shows ``username`` for a pending request."""
    with _read() as session:
        row, client = _pending(session, raw, _clock(), username)
        effective = _effective_scopes(session, row.scopes, client)
        if not effective:
            raise OAuthError("invalid_scope")
        return {
            "client_name": client.name,
            "scopes": [{"scope": scope, "description": SCOPE_DESCRIPTIONS[scope]} for scope in effective],
            "redirect_host": urlsplit(row.redirect_uri).hostname,
            "expires_at": row.expires_at,
        }


def _user_live(session, username) -> bool:
    row = session.get(User, username)
    return row is not None and not row.disabled


def decide(raw, *, username, approve, browser=None) -> tuple:
    """Record the user's decision. Returns ``(redirect_to, grant_id or None, client_id)``.

    ``browser`` (the deciding session, for ``username``) is re-checked in the same transaction."""
    now = _clock()
    with _write() as session:
        _require_browser(session, browser, v2=True)
        row, client = _pending(session, raw, now, username)
        if not _user_live(session, username):
            raise OAuthError("mcp_user_disabled", 403)
        row.decided_at = now
        params = {"state": row.state, "iss": resource()}
        if not approve:
            return _with_query(row.redirect_uri, {"error": "access_denied", **params}), None, client.client_id
        effective = _effective_scopes(session, row.scopes, client)
        if not effective:
            raise OAuthError("invalid_scope")
        grant = McpOAuthGrant(id=secrets.token_urlsafe(16), client_id=client.client_id, username=username,
                              scopes=" ".join(effective), resource=row.resource, created_at=now, last_used_at=None,
                              revoked_at=None, revoked_reason=None)
        code = _CODE_PREFIX + secrets.token_urlsafe(32)
        session.add(grant)
        session.flush()
        session.add(McpOAuthCode(code_hash=digest(code), grant_id=grant.id, redirect_uri=row.redirect_uri,
                                 code_challenge=row.code_challenge, expires_at=now + CODE_TTL, consumed_at=None))
        return _with_query(row.redirect_uri, {"code": code, **params}), grant.id, client.client_id


def _authenticate_client(session, client_id, secret, method):
    row = session.get(McpOAuthClient, client_id) if client_id else None
    matches = hmac.compare_digest(digest(secret), _DUMMY_HASH if row is None else row.secret_hash)
    if row is None or not matches or row.auth_method != method or not _client_works(session, row):
        raise OAuthError("invalid_client", 401)
    return row


def _issue(session, grant, family_id, now, access_scopes=None, refresh_scopes=None) -> tuple:
    """An access token for ``access_scopes`` (default: the grant's) and, with ``offline_access`` on the
    grant, a refresh token that always carries ``refresh_scopes`` (default: the grant's full scope, RFC 6749 §6)."""
    grant_scopes = grant.scopes if refresh_scopes is None else refresh_scopes
    scopes = grant_scopes if access_scopes is None else access_scopes
    access = _ACCESS_PREFIX + secrets.token_urlsafe(32)
    session.add(McpOAuthToken(token_hash=digest(access), grant_id=grant.id, kind="access", family_id=family_id,
                              scopes=scopes, created_at=now, expires_at=now + ACCESS_TTL, used_at=None,
                              replaced_by=None, revoked_at=None))
    body = {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL, "scope": scopes}
    refresh_hash = None
    if SCOPE_OFFLINE in _scopes(grant_scopes):
        refresh = _REFRESH_PREFIX + secrets.token_urlsafe(32)
        refresh_hash = digest(refresh)
        session.add(McpOAuthToken(token_hash=refresh_hash, grant_id=grant.id, kind="refresh", family_id=family_id,
                                  scopes=grant_scopes, created_at=now, expires_at=now + REFRESH_TTL, used_at=None,
                                  replaced_by=None, revoked_at=None))
        body["refresh_token"] = refresh
    return body, refresh_hash


def _verifier_matches(verifier, challenge) -> bool:
    if not isinstance(verifier, str) or not _CHALLENGE.match(verifier):
        return False
    computed = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(computed, challenge)


def _exchange_code(session, client, form, now) -> dict:
    code = session.get(McpOAuthCode, digest(form.get("code", "")))
    grant = None if code is None else session.get(McpOAuthGrant, code.grant_id)
    # A grant bound to another resource is refused before replay detection may revoke it (RFC 8707 §2.2).
    if grant is None or grant.client_id != client.client_id or grant.resource != resource():
        raise OAuthError("invalid_grant")
    if code.consumed_at is not None:
        revoked = _revoke_grants(session, McpOAuthGrant.id == grant.id, REASON_CODE_REUSE, now)
        raise OAuthError("invalid_grant", commit=bool(revoked), audit="mcp_code_reuse" if revoked else None,
                         grant_id=grant.id)
    if (code.expires_at <= now or grant.revoked_at is not None or form.get("redirect_uri") != code.redirect_uri
            or not _verifier_matches(form.get("code_verifier"), code.code_challenge)
            or not _user_live(session, grant.username)):
        raise OAuthError("invalid_grant")
    effective = _effective_scopes(session, grant.scopes, client)
    if not effective:
        raise OAuthError("invalid_grant")
    code.consumed_at = now
    effective_text = " ".join(effective)
    body, _ = _issue(session, grant, secrets.token_urlsafe(16), now, effective_text, effective_text)
    return body


def _exchange_refresh(session, client, form, now) -> dict:
    row = session.get(McpOAuthToken, digest(form.get("refresh_token", "")))
    grant = None if row is None or row.kind != "refresh" else session.get(McpOAuthGrant, row.grant_id)
    if grant is None or grant.client_id != client.client_id or grant.resource != resource():
        raise OAuthError("invalid_grant")
    if row.used_at is not None:
        revoked = _revoke_grants(session, McpOAuthGrant.id == grant.id, REASON_REFRESH_REUSE, now)
        raise OAuthError("invalid_grant", commit=bool(revoked), audit="mcp_refresh_reuse" if revoked else None,
                         grant_id=grant.id)
    effective = [scope for scope in _effective_scopes(session, grant.scopes, client) if scope in _scopes(row.scopes)]
    if (row.revoked_at is not None or row.expires_at <= now or grant.revoked_at is not None
            or SCOPE_OFFLINE not in effective
            or not _user_live(session, grant.username)):
        raise OAuthError("invalid_grant")
    access_scopes = None
    if form.get("scope", "") != "":  # an empty value counts as omitted (RFC 6749 §6)
        requested = _scopes(form["scope"])
        if not requested or not set(requested) <= set(effective):
            raise OAuthError("invalid_scope")
        access_scopes = " ".join(requested)
    row.used_at = now
    body, replacement = _issue(session, grant, row.family_id, now, access_scopes, " ".join(effective))
    row.replaced_by = replacement
    return body


def token(form, *, client_id, secret, method) -> dict:
    """The token endpoint after form parsing and credential extraction."""
    now = _clock()
    with _write() as session:
        client = _authenticate_client(session, client_id, secret, method)
        grant_type = form.get("grant_type")
        if grant_type not in ("authorization_code", "refresh_token"):
            raise OAuthError("unsupported_grant_type")
        if form.get("resource") != resource():
            raise OAuthError("invalid_target")
        _prune(session, now)
        if grant_type == "authorization_code":
            return _exchange_code(session, client, form, now)
        return _exchange_refresh(session, client, form, now)


def revoke_token(raw, *, client_id, secret, method) -> "str | None":
    """RFC 7009: revoke the grant behind an access or refresh token of this client. Returns its id.

    An expired token is already invalid: like an unknown one it is answered without touching the
    grant, whether or not its row has been pruned yet (§2.2), so it cannot end a live refresh family.
    """
    now = _clock()
    with _write() as session:
        client = _authenticate_client(session, client_id, secret, method)
        row = session.get(McpOAuthToken, digest(raw))
        grant = None if row is None or row.expires_at <= now else session.get(McpOAuthGrant, row.grant_id)
        if grant is None or grant.client_id != client.client_id:
            return None
        return grant.id if _revoke_grants(session, McpOAuthGrant.id == grant.id, REASON_CLIENT_REQUEST,
                                          now) else None


def _live_token(session, token_hash, now):
    """``(token, grant, client)`` of a live access token bound to the current resource, else ``None``."""
    row = session.get(McpOAuthToken, token_hash)
    if row is None or row.kind != "access" or row.revoked_at is not None or row.expires_at <= now:
        return None
    grant = session.get(McpOAuthGrant, row.grant_id)
    client = _live_client(session, grant.client_id)
    if (grant.revoked_at is not None or grant.resource != resource()
            or client is None or not _user_live(session, grant.username)):
        return None
    return row, grant, client


def _effective_access_scopes(session, row, grant, client) -> frozenset:
    return (
        frozenset(_scopes(row.scopes))
        & frozenset(_scopes(grant.scopes))
        & frozenset(_client_scopes(session, client))
    )


def authenticate_access(raw) -> "AccessGrant | None":
    """Verify a presented bearer access token; ``None`` when unknown, expired or revoked anywhere."""
    if not isinstance(raw, str) or not raw.startswith(_ACCESS_PREFIX) or len(raw) > _MAX_TOKEN_TEXT:
        return None
    now = _clock()
    token_hash = digest(raw)
    with _read() as session:
        live = _live_token(session, token_hash, now)
        if live is None:
            return None
        row, grant, client = live
        scopes = _effective_access_scopes(session, row, grant, client)
        if not scopes:
            return None
        access = AccessGrant(username=grant.username, grant_id=grant.id, client_id=grant.client_id,
                             token_hash=token_hash, scopes=scopes)
        stale = grant.last_used_at is None or now - grant.last_used_at >= _LAST_USED_RESOLUTION
    if stale:
        _note_use(access.grant_id, now)
    return access


def _note_use(grant_id, now) -> None:
    """Save when a connection was last used. While another writer holds the database, that is left to a later request."""
    with Session(_sessions_engine()) as session:
        try:
            _begin_immediate_or_fail(session)
        except OperationalError as error:
            if not _is_sqlite_contention(error):
                raise
            return
        session.execute(update(McpOAuthGrant).where(McpOAuthGrant.id == grant_id).values(last_used_at=now))
        session.commit()


def is_live(session, *, grant_id, token_hash, username, ceiling=None, required_scope=None) -> bool:
    """In the caller's transaction: token, grant, client, user, effective scope ceiling and required scope
    are all still live."""
    live = _live_token(session, token_hash, _clock())
    if live is None or live[1].id != grant_id or live[1].username != username:
        return False
    scopes = _effective_access_scopes(session, *live)
    if not scopes or (required_scope is not None and required_scope not in scopes):
        return False
    return ceiling is None or ceiling <= scope_ceiling(scopes)
