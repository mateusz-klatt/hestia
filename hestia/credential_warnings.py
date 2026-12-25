"""Warn before a phone's presence credential reaches its end (#541, #555).

Rotation doesn't extend the 180-day hard limit, and inactivity ends a credential after 90 days. What is due follows
from the stored credentials, and the push worker asks for it. No evaluation runs this, so it can't change or break the
arming. Only what has been told is stored.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import select, text

from . import alarm, authz
from .budget.device_token import _issued_mask
from .db import AlarmPresence, AlarmSettings, AppMeta

# ``app_meta``, for each enrolled device: the stages told, and the progress of a warning that hasn't reached everyone.
_KEY = "alarm_credential_warnings"
_NOTHING_TOLD = {"told": [], "progress": None}
_MEMBER_UNREACHED_S = 86400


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


def _managers_told_silent(session, username: str) -> bool:
    """Whether the managers already received an ``auto_stale`` notice for ``username``'s quiet phone (#555)."""
    raw = session.scalar(select(AppMeta.value).where(AppMeta.key == alarm._STALE_NOTED_KEY))
    if raw is None:
        return False
    told, dropped = json.loads(raw)
    notice = told.get(username)
    if not notice or notice == dropped:
        return False
    unsent = session.scalar(select(AppMeta.value).where(AppMeta.key == alarm._NOTICE_KEYS[alarm.PUSH_AUTO_STALE]))
    return unsent != notice


@dataclass(frozen=True)
class CredentialWarning:
    """One stage of one credential. The worker sends it like a notice of the engine, whose methods it has."""

    engine: alarm.AlarmEngine
    device_id: str
    username: str
    days: int
    to_managers: bool = False  # the worker sets it if the member gets no alerts
    force_managers: bool = False  # silent phone whose silence was never told to managers (#555)
    member_unreached: bool = False  # final stage unreached on the member's phones for a day (#555)

    @property
    def notice(self) -> str:
        """The managers have an id of their own, so that they don't wait because the member's phone has failed for long.
        Up to the dot it is the same: a phone that has the warning is spared, see :func:`alarm.notice_base`."""
        return f"{self.device_id}:{self.days}" + (".managers" if self.to_managers else "")

    def idle_notice(self, _target: str, session) -> "str | None":
        """Asked for each phone, in the session that is open for it. It reads only the phones of this member, since a
        newer one can end the warning."""
        warnings, _pruned = _due(self.engine, session, AlarmPresence.username == self.username)
        return self.notice if any(w.device_id == self.device_id and w.days == self.days for w in warnings) else None

    def idle_notice_sent(self, _notice: str, _target: str) -> None:
        def mark(entry):
            if self.days not in entry["told"]:
                entry["told"] = [*entry["told"], self.days]
            entry["progress"] = None

        self._update(mark)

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
        warnings, pruned = _due(engine, session)
    if pruned:
        with engine._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            stored = _stored(session)
            enrolled = set(session.scalars(select(AlarmPresence.device_id)))
            for device_id, active_told in pruned.items():
                if device_id in stored:
                    entry = stored[device_id]
                    entry["told"] = active_told
                    progress = entry["progress"]
                    if progress is not None and not any(
                        alarm.notice_base(progress[0]) == f"{device_id}:{stage}" for stage in active_told
                    ):
                        entry["progress"] = None
            kept = {device_id: entry for device_id, entry in stored.items() if device_id in enrolled}
            session.merge(AppMeta(key=_KEY, value=json.dumps(kept)))
    return warnings


def _due(engine: alarm.AlarmEngine, session, *conditions) -> tuple[list[CredentialWarning], dict[str, list[int]]]:
    now = engine._clock()
    phase = authz.require_supported_policy_phase(session)
    silent_s = session.scalar(select(AlarmSettings.silent_device_threshold_s)) or alarm.DEFAULT_SILENT_DEVICE_S
    enrollments = alarm._presence_enrollments(phase).where(*conditions).order_by(AlarmPresence.device_id)
    reporting = [
        (row, token) for row, token in session.execute(enrollments)
        if alarm.device_token_live(token, now) and alarm.PERMISSION_REPORT in _issued_mask(token)
    ]
    stored = _stored(session)
    warnings = []
    pruned: dict[str, list[int]] = {}
    last_stage = min(alarm.CREDENTIAL_WARNING_DAYS)
    for row, token in reporting:
        left = alarm.credential_ends_at(token) - now
        entry = stored.get(row.device_id, _NOTHING_TOLD)
        active_told = [stage for stage in entry["told"] if left <= stage * 86400]
        if active_told != entry["told"]:
            pruned[row.device_id] = active_told
        days = next((days for days in alarm.CREDENTIAL_WARNING_DAYS if left <= days * 86400), None)
        if days is None or days in active_told or _replaced(row, token, reporting):
            continue
        silent = alarm.device_inactive(row, token, now, silent_s)
        if silent:
            if _managers_told_silent(session, row.username):
                continue
            warnings.append(CredentialWarning(
                engine, row.device_id, row.username, days, to_managers=True, force_managers=True,
            ))
            continue
        progress = entry["progress"]
        member_unreached = (
            days == last_stage
            and progress is not None
            and not progress[2]
            and alarm.notice_base(progress[0]) == f"{row.device_id}:{days}"
            and (progress[0].endswith(".managers") or now - progress[1] >= _MEMBER_UNREACHED_S)
        )
        warnings.append(CredentialWarning(
            engine, row.device_id, row.username, days, member_unreached=member_unreached,
        ))
    return warnings, pruned
