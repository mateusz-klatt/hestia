"""Warn before a phone's presence credential reaches its hard limit (#541).

Rotation doesn't extend that limit, so the phone must be unpaired and paired again. What is due follows from the stored
credentials, and the push worker asks for it. No evaluation runs this, so it can't change or break the arming. Only
what has been told is stored.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace

from sqlalchemy import select, text

from . import alarm, authz
from .budget.device_token import _issued_mask
from .db import AlarmPresence, AppMeta

# ``app_meta``, for each enrolled device: the stages told, and the progress of a warning that hasn't reached everyone.
_KEY = "alarm_credential_warnings"
_NOTHING_TOLD = {"told": [], "progress": None}


def _stored(session) -> dict:
    value = session.scalar(select(AppMeta.value).where(AppMeta.key == _KEY))
    return {} if value is None else json.loads(value)


def _replaced(row, token, others) -> bool:
    """Whether a newer credential serves the same phone: the same member and name, and the old one is quiet since.
    Two phones can share a name, but then both report."""
    return any(
        other_row.username == row.username and other.device_name == token.device_name
        and other.created_at > token.created_at
        and (row.reported_at is None or row.reported_at < other.created_at)
        for other_row, other in others
    )


@dataclass(frozen=True)
class CredentialWarning:
    """One stage of one credential. The worker sends it like a notice of the engine, whose methods it has."""

    engine: alarm.AlarmEngine
    device_id: str
    username: str
    days: int
    to_managers: bool = False  # the worker sets it if the member gets no alerts

    @property
    def notice(self) -> str:
        """The managers have an id of their own, so that they don't wait because the member's phone has failed for long.
        Up to the dot it is the same: a phone that has the warning is spared, see :func:`alarm.notice_base`."""
        return f"{self.device_id}:{self.days}" + (".managers" if self.to_managers else "")

    def idle_notice(self, _target: str, session) -> "str | None":
        """Asked for each phone, in the session that is open for it. It reads only the phones of this member, since a
        newer one can end the warning."""
        warnings = _due(self.engine, session, AlarmPresence.username == self.username)
        return self.notice if replace(self, to_managers=False) in warnings else None

    def idle_notice_sent(self, _notice: str, _target: str) -> None:
        self._update(lambda entry: entry.update(told=[*entry["told"], self.days], progress=None))

    def notice_progress(self, _target: str) -> "tuple[str, float, list[str]] | None":
        with self.engine._factory()() as session:
            progress = _stored(session).get(self.device_id, _NOTHING_TOLD)["progress"]
        return None if progress is None else tuple(progress)

    def store_notice_progress(self, _target: str, notice: str, since: float, reached) -> None:
        self._update(lambda entry: entry.update(progress=[notice, since, sorted(reached)]))

    def _update(self, change) -> None:
        """Change this device's entry, and forget the devices that are no longer enrolled."""
        with self.engine._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            stored = _stored(session)
            change(stored.setdefault(self.device_id, dict(_NOTHING_TOLD)))
            enrolled = set(session.scalars(select(AlarmPresence.device_id)))
            kept = {device_id: entry for device_id, entry in stored.items() if device_id in enrolled}
            session.merge(AppMeta(key=_KEY, value=json.dumps(kept)))


def due(engine: alarm.AlarmEngine) -> list[CredentialWarning]:
    """The warnings still to be sent, at most one for each device: a later stage replaces an earlier one."""
    with engine._factory()() as session:
        return _due(engine, session)


def _due(engine: alarm.AlarmEngine, session, *conditions) -> list[CredentialWarning]:
    now = engine._clock()
    phase = authz.require_supported_policy_phase(session)
    enrollments = alarm._presence_enrollments(phase).where(*conditions).order_by(AlarmPresence.device_id)
    reporting = [
        (row, token) for row, token in session.execute(enrollments)
        if alarm.device_token_live(token, now) and alarm.PERMISSION_REPORT in _issued_mask(token)
    ]
    stored = _stored(session)
    warnings = []
    for row, token in reporting:
        left = token.hard_expires_at - now
        days = next((days for days in alarm.CREDENTIAL_WARNING_DAYS if left <= days * 86400), None)
        told = stored.get(row.device_id, _NOTHING_TOLD)["told"]
        if days is not None and days not in told and not _replaced(row, token, reporting):
            warnings.append(CredentialWarning(engine, row.device_id, row.username, days))
    return warnings
