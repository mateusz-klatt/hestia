"""Throttled, owner-private audit of delegated budget reads (#413).

A delegate's ledger, analytics, and receipt-match reads write one ``BudgetAnalyticsAudit`` row per
owner, actor, operation, and channel each minute. The row names the human actor and, for a native
call, the device token id. It never holds query filters, account ids, amounts, or merchants. The
owner's private audit keeps these rows; the shared ``/api/audit`` feed never reads them.
"""
from __future__ import annotations

import json

from sqlalchemy import delete, select, text

from ..db import BudgetAnalyticsAudit as Audit
from .ingress_credential import verify_request_binding

DELEGATED_READ = "budget_delegated_read"
MATCH_READ = "receipt_match_read"
INTERVAL = 60
RETENTION = 180 * 86400


def _details(actor, device_id):
    if device_id is None:
        return {"actor": actor, "via": "browser"}
    return {"actor": actor, "via": "device", "token_id": device_id}


def _recent(session, subject_type, owner, actor, operation, via, now):
    rows = session.scalars(select(Audit.after_json).where(
        Audit.subject_id == actor, Audit.action == operation, Audit.changed_at >= now - INTERVAL,
        Audit.owner == owner, Audit.subject_type == subject_type,
    ))
    return any(json.loads(row).get("via") == via for row in rows)


def record_delegated_read(sessions, *, owner, actor, operation, now, device_id=None,
                          subject_type=DELEGATED_READ, permission="budget.view"):
    """Write one throttled audit row; return whether a row was written.

    A read-only snapshot answers the common case (a row from the last minute exists) without
    taking the writer lock. Only a miss opens ``BEGIN IMMEDIATE``, checks again, prunes rows of
    this type older than 180 days, and inserts. Both paths re-check the request binding (the
    credential and ``permission`` on exactly ``owner``) first, so a grant or credential revoked
    during the read releases nothing, even on a throttle hit.
    """
    details = _details(actor, device_id)
    via = details["via"]
    with sessions() as session:
        session.execute(text("BEGIN"))
        verify_request_binding(session, owner, permission)
        recent = _recent(session, subject_type, owner, actor, operation, via, now)
    if recent:
        return False
    with sessions.begin() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        verify_request_binding(session, owner, permission)
        recent = _recent(session, subject_type, owner, actor, operation, via, now)
        if not recent:
            session.execute(delete(Audit).where(
                Audit.subject_type == subject_type, Audit.changed_at < now - RETENTION,
            ))
            session.add(Audit(
                owner=owner, subject_type=subject_type, subject_id=actor, action=operation,
                before_json="null", after_json=json.dumps(details, sort_keys=True), changed_at=now,
            ))
    return not recent
