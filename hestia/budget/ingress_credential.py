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
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from sqlalchemy import text

from .. import store_sql
from ..db import User

BUDGET_PREFIX = "/api/budget/"


@dataclass(frozen=True)
class IngressCredential:
    """The session credential the middleware accepted for this request.

    ``generation`` is ``None`` in the legacy session phase; then only the user's
    existence and enabled state are re-checked. ``jti`` is reserved for #408.
    """

    username: str
    generation: int | None
    jti: str | None = None


_BOUND: ContextVar[IngressCredential | None] = ContextVar("hestia_budget_ingress_credential", default=None)


def from_session_context(ctx) -> IngressCredential:
    """Build the credential from the middleware's ``ValidatedSessionContext``."""
    v2 = ctx.session_phase == store_sql.SESSION_PHASE_V2
    return IngressCredential(username=ctx.username, generation=ctx.generation if v2 else None,
                             jti=ctx.jti if v2 else None)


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
    row = session.get(User, credential.username)
    if (
        row is None
        or row.disabled
        or (credential.generation is not None and int(row.credential_generation) != credential.generation)
        or store_sql.is_session_revoked(session, credential.jti)
    ):
        from .views import BudgetAccessDenied
        raise BudgetAccessDenied(401)


def verify_bound_credential(session) -> None:
    """Re-check the credential bound for this request, if any."""
    credential = _BOUND.get()
    if credential is not None:
        verify_ingress_credential(session, credential)


def require_bound_credential(sessions) -> None:
    """Re-check in a fresh read snapshot, before a response that would carry private data."""
    with sessions() as session:
        session.execute(text("BEGIN"))
        verify_bound_credential(session)
