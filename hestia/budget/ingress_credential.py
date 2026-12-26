"""Re-check the ingress browser-session credential inside the locked budget transaction (#410).

The web middleware validates a session against the ``users`` row before a budget
handler runs. The handler then authorizes again inside its own SQLite transaction.
A session revoked in between (a ``credential_generation`` bump, or the account
disabled) could otherwise still complete that one request.

For each ``/api/budget/`` request with a validated session, the middleware binds
an :class:`IngressCredential` for the duration of the handler. It is held in a
context variable, so it follows ``asyncio.to_thread`` and ``api._settled_thread``
into the worker thread. The budget authorization points then call
:func:`verify_bound_credential` inside their transaction. With nothing bound
(device tokens, public routes, background jobs) that call does nothing: device
tokens keep their own in-transaction re-check.

Internal exemption: provider-result bookkeeping. Once a consent exchange has been
claimed, the bank call has happened. Its result (the candidate capsule, the
exchange-uncertain fence) and any trusted 429 rate-limit state must persist even if
the session was revoked meanwhile, or the fence and quota state go wrong. Those
writes run inside :func:`exempt`. The browser still gets the ingress 401: the
caller re-checks with :func:`require_bound_credential` before answering, even when
the bookkeeping write itself fails. The fourth exemption cancels the one flow a
revoked ``start`` just created (no provider call), so a fresh session can start again.

Request binding (#413): the credential also carries the exact ledger owner resolved at
ingress and, for a native ``hdt1.`` call, the device token id and the verified credential
HMAC. :func:`verify_request_binding` is the one in-transaction choke point for delegated
reads, writes, and audits: the credential is still current (a rotated device token fails
on its HMAC), the transaction targets exactly the bound owner, and the caller still holds
the permission on that owner. Every mismatch raises before any private data is returned.

Remote MCP connector: a tool call binds a credential with ``mcp_grant_id``, ``mcp_token_hash`` and
the scope-derived ``mcp_ceiling``. The re-check then also requires the access token, its grant, the
client and the user to be live, and the live permissions are intersected with the ceiling.
"""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import time

from sqlalchemy import text

from .. import store_sql
from ..db import User

BUDGET_PREFIX = "/api/budget/"
_now = time.time  # wall clock for session expiry, like ``web._now``


@dataclass(frozen=True)
class IngressCredential:
    """The session credential the middleware accepted for this request.

    ``generation`` is ``None`` in the legacy session phase; then only the user's
    existence and enabled state are re-checked. ``jti`` is the #408 deny-list key.
    ``expires_at`` and ``session_phase`` are the envelope's expiry and the session phase it was accepted
    under (#432): a request that waits for the write lock past either one is refused.
    ``username`` is always the human actor. ``owner`` is the ledger bound at ingress
    (``None``: not bound). A device credential sets ``device_id`` and ``credential_hmac``.
    """

    username: str
    generation: int | None
    jti: str | None = None
    owner: str | None = None
    device_id: str | None = None
    credential_hmac: str | None = None
    mcp_grant_id: str | None = None
    mcp_token_hash: str | None = None
    mcp_ceiling: frozenset | None = None
    mcp_scope: str | None = None
    expires_at: float | None = None
    session_phase: str | None = None


_BOUND: ContextVar[IngressCredential | None] = ContextVar("hestia_budget_ingress_credential", default=None)


def from_session_context(ctx, owner: str | None = None) -> IngressCredential:
    """Build the credential from the middleware's ``ValidatedSessionContext``."""
    v2 = ctx.session_phase == store_sql.SESSION_PHASE_V2
    return IngressCredential(username=ctx.username, generation=ctx.generation if v2 else None,
                             jti=ctx.jti if v2 else None, owner=owner, expires_at=ctx.expiry,
                             session_phase=ctx.session_phase)


def from_device_decision(decision) -> IngressCredential:
    """Build the credential from an accepted ``device_token.decide`` result (#413)."""
    return IngressCredential(username=decision["actor"], generation=None, owner=decision["owner"],
                             device_id=decision["token_id"], credential_hmac=decision["credential_hmac"])


@contextmanager
def bound(credential: IngressCredential):
    """Bind ``credential`` for the enclosed request handler, then restore the previous value."""
    token = _BOUND.set(credential)
    try:
        yield credential
    finally:
        _BOUND.reset(token)


@contextmanager
def exempt():
    """Run provider-result bookkeeping without the re-check; see the module docstring."""
    token = _BOUND.set(None)
    try:
        yield
    finally:
        _BOUND.reset(token)


def bound_credential() -> IngressCredential | None:
    return _BOUND.get()


def verify_ingress_credential(session, credential: IngressCredential) -> None:
    """Refuse with the ingress 401 if the credential is no longer current in ``session``.

    Call it inside the already-locked transaction. Every failure raises the same
    ``BudgetAccessDenied(401)``, so the response never says which check failed.
    """
    if credential.device_id is not None:
        _verify_device(session, credential)
    row = session.get(User, credential.username)
    if (
        (credential.mcp_grant_id is not None and not _mcp_live(session, credential))
        or row is None
        or row.disabled
        or (credential.generation is not None and int(row.credential_generation) != credential.generation)
        or store_sql.is_session_revoked(session, credential.jti)
        or (credential.expires_at is not None and _now() >= credential.expires_at)
        or (credential.session_phase is not None
            and store_sql.auth_session_phase(session) != credential.session_phase)
    ):
        from .views import BudgetAccessDenied
        raise BudgetAccessDenied(401)


def _mcp_live(session, credential: IngressCredential) -> bool:
    from ..mcp_oauth import is_live

    return is_live(session, grant_id=credential.mcp_grant_id, token_hash=credential.mcp_token_hash,
                   username=credential.username, ceiling=credential.mcp_ceiling,
                   required_scope=credential.mcp_scope)


def _verify_device(session, credential: IngressCredential) -> None:
    """The bound device row is unrevoked and still holds the exact HMAC verified at ingress."""
    from ..db import BudgetReceiptDeviceToken as DeviceToken
    from .device_token import DeviceTokenError, _accepted, now

    row = session.get(DeviceToken, credential.device_id)
    stored = None if row is None else row.token_hmac
    if (
        not _accepted(stored, credential.credential_hmac or "")
        or row.owner != credential.owner
        or (row.actor or row.owner) != credential.username
    ):
        raise DeviceTokenError(401, "device_token_invalid")  # unknown, or rotated to a new HMAC
    if row.revoked_at is not None:
        raise DeviceTokenError(401, "device_token_revoked")
    if now() >= min(row.expires_at, row.hard_expires_at):
        raise DeviceTokenError(401, "device_token_expired")


def verify_bound_credential(session) -> None:
    """Re-check the credential bound for this request, if any."""
    credential = _BOUND.get()
    if credential is not None:
        verify_ingress_credential(session, credential)


def verify_request_binding(session, owner: str, permission: str | Iterable[str] | None = None) -> None:
    """The #413 choke point: credential, exact bound owner, and permissions on that owner.

    Call it inside the transaction whose data the response carries. ``permission`` is one id or
    the whole set the response depends on (for example ``budget.view`` plus
    ``budget.receipts.match`` for a projection with linked receipts). If any of them is gone the
    response is refused, never trimmed: a changed target or a missing permission is the fixed
    ``BudgetAccessDenied(403)`` (``budget_forbidden``); the credential failures stay 401. With
    nothing bound it does nothing (internal callers).
    """
    credential = _BOUND.get()
    if credential is None:
        return
    verify_ingress_credential(session, credential)
    from .views import BudgetAccessDenied

    if credential.owner is not None and credential.owner != owner:
        raise BudgetAccessDenied(403)
    required = {permission} if isinstance(permission, str) else set(permission or ())
    if required and not required <= _live_permissions(session, credential, owner):
        raise BudgetAccessDenied(403)


def _live_permissions(session, credential: IngressCredential, owner: str) -> frozenset[str]:
    live = _held_permissions(session, credential, owner)
    return live if credential.mcp_ceiling is None else live & credential.mcp_ceiling


def _held_permissions(session, credential: IngressCredential, owner: str) -> frozenset[str]:
    from .. import authz
    from ..db import BudgetReceiptDeviceToken as DeviceToken
    from .device_token import live_permissions

    if credential.device_id is not None:
        return live_permissions(session, session.get(DeviceToken, credential.device_id))
    actor = credential.username
    if authz.policy_phase(session) == authz.POLICY_PHASE_LEGACY:
        return frozenset(authz.CATALOG) if actor == owner else frozenset()
    if authz.resolve_budget_target(session, actor) != owner:
        return frozenset()
    return authz.effective_permissions(session, actor, owner=owner)


def require_request_binding(sessions, owner: str, permission: str | Iterable[str] | None = None) -> None:
    """:func:`verify_request_binding` in a fresh read snapshot, before a private response is released."""
    with sessions() as session:
        session.execute(text("BEGIN"))
        verify_request_binding(session, owner, permission)


def require_bound_credential(sessions) -> None:
    """Re-check in a fresh read snapshot, before a response that would carry private data."""
    with sessions() as session:
        session.execute(text("BEGIN"))
        verify_bound_credential(session)
