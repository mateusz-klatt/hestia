"""Warn before a phone's presence credential reaches its end (#541, #555).

A credential keeps its 180-day hard limit unless a phone rotates it while live under contract 0.129.0 or later (#552),
and inactivity ends a credential after 90 days. What is due follows from the stored credentials,
and the push worker asks for it. No evaluation runs this, so it can't change or break the arming. Only what has been
told is stored.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import select, text

from . import alarm, authz
from .budget.device_token import _issued_mask
from .db import AlarmPresence, AlarmSettings, AppMeta, BudgetReceiptDeviceToken

# ``app_meta``, for each enrolled device: the stages told, and the progress of a warning that hasn't reached everyone.
_KEY = "alarm_credential_warnings"
_NOTHING_TOLD = {"told": [], "progress": None}
_MEMBER_UNREACHED_S = 86400


def _stored(session) -> dict:
    value = session.scalar(select(AppMeta.value).where(AppMeta.key == _KEY))
    return {} if value is None else json.loads(value)


_replaced = alarm.credential_replaced


def _stale_reached_phones(session, device_id: str, username: str) -> set[str]:
    """Manager phones already reached by a dropped ``auto_stale`` notice for ``device_id``'s current silence."""
    raw = session.scalar(select(AppMeta.value).where(AppMeta.key == alarm._STALE_NOTED_KEY))
    if raw is None:
        return set()
    told, dropped = json.loads(raw)
    notice = told.get(username)
    if not notice or notice != dropped:
        return set()
    progress_raw = session.scalar(select(AppMeta.value).where(AppMeta.key == alarm._PROGRESS_KEYS[alarm.PUSH_AUTO_STALE]))
    if progress_raw is None:
        return set()
    progress_notice, progress_since, reached = json.loads(progress_raw)
    if alarm.notice_base(progress_notice) != alarm.notice_base(notice):
        return set()
    row = session.get(AlarmPresence, device_id)
    token = session.get(BudgetReceiptDeviceToken, device_id)
    silent_s = session.scalar(select(AlarmSettings.silent_device_threshold_s)) or alarm.DEFAULT_SILENT_DEVICE_S
    if row is None or token is None or not alarm.device_inactive(row, token, progress_since, silent_s):
        return set()
    return set(reached)


def _managers_told_silent(session, username: str) -> bool:
    """Whether the managers actually received an ``auto_stale`` notice for ``username``'s quiet phone (#555)."""
    raw = session.scalar(select(AppMeta.value).where(AppMeta.key == alarm._STALE_NOTED_KEY))
    if raw is None:
        return False
    told, dropped = json.loads(raw)
    notice = told.get(username)
    if not notice or notice == dropped:
        return False
    base = alarm.notice_base(notice)
    reached_raw = session.scalar(select(AppMeta.value).where(AppMeta.key == alarm._STALE_REACHED_KEY))
    if reached_raw is not None and any(alarm.notice_base(seen) == base for seen in json.loads(reached_raw)):
        return True
    progress_raw = session.scalar(select(AppMeta.value).where(AppMeta.key == alarm._PROGRESS_KEYS[alarm.PUSH_AUTO_STALE]))
    if progress_raw is None:
        return False
    progress_notice, _since, reached = json.loads(progress_raw)
    return alarm.notice_base(progress_notice) == base and bool(reached)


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
    managers_told: bool = False  # managers already got this stage, so only the member is retried (#555)
    managers_started: bool = False  # manager delivery began while silent and has not finished yet (#736)
    allowed_reached: frozenset[str] = frozenset()  # own phone keys eligible for cross-recipient dedup (#736)

    def _progress_field(self) -> str:
        return "managers_progress" if self.to_managers else "progress"

    def _told_field(self) -> str:
        return "managers_told" if self.to_managers else "told"

    @property
    def notice(self) -> str:
        """The managers have an id of their own, so that they don't wait because the member's phone has failed for long.
        Up to the dot it is the same: a phone that has the warning is spared, see :func:`alarm.notice_base`."""
        return f"{self.device_id}:{self.days}" + (".managers" if self.to_managers else "")

    def idle_notice(self, _target: str, session) -> "str | None":
        """Asked for each phone, in the session that is open for it. It reads only the phones of this member, since a
        newer one can end the warning."""
        warnings, _pruned = _due(self.engine, session, AlarmPresence.username == self.username)
        if not any(w.device_id == self.device_id and w.days == self.days for w in warnings):
            return None
        if self.to_managers and self.days in _stored(session).get(self.device_id, _NOTHING_TOLD).get("managers_told", ()):
            return None
        return self.notice

    def idle_notice_sent(self, _notice: str, _target: str) -> None:
        told_field = self._told_field()
        progress_field = self._progress_field()

        def mark(entry, _session):
            existing = entry.get(told_field, [])
            if self.days not in existing:
                entry[told_field] = [*existing, self.days]
            if progress_field == "progress":
                entry["progress"] = None
                entry.pop("reached", None)
            else:
                entry.pop(progress_field, None)

        self._update(mark)

    def notice_progress(self, _target: str) -> "tuple[str, float, list[str]] | None":
        base = alarm.notice_base(self.notice)
        with self.engine._factory()() as session:
            entry = _stored(session).get(self.device_id, _NOTHING_TOLD)
            progress = entry.get(self._progress_field())
            extra = _stale_reached_phones(session, self.device_id, self.username) if self.force_managers else set()
        shared = entry.get("reached")
        if shared is not None and shared[0] == base:
            phones = set(shared[1])
            extra = extra | (phones if self.to_managers else phones & self.allowed_reached)
        if progress is not None and alarm.notice_base(progress[0]) == base:
            return progress[0], progress[1], sorted(set(progress[2]) | extra)
        return (f"{base}.shared", 0.0, sorted(extra)) if extra else None

    def store_notice_progress(self, _target: str, notice: str, since: float, reached) -> None:
        progress_field = self._progress_field()
        base = alarm.notice_base(notice)

        def store(entry, session):
            prior_progress = entry.get(progress_field)
            prior_own = (
                set(prior_progress[2])
                if prior_progress is not None and alarm.notice_base(prior_progress[0]) == base
                else set()
            )
            prior_shared = entry.get("reached")
            earlier = set(prior_shared[1]) if prior_shared is not None and prior_shared[0] == base else set()
            spared = _stale_reached_phones(session, self.device_id, self.username) if self.force_managers else set()
            phones = sorted((set(reached) - spared) | prior_own)
            entry[progress_field] = [notice, since, phones]
            if phones or earlier:
                entry["reached"] = [base, sorted(set(phones) | earlier)]

        self._update(store)

    def _update(self, change) -> None:
        """Change this device's entry, and forget the devices that are no longer enrolled."""
        with self.engine._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            stored = _stored(session)
            change(stored.setdefault(self.device_id, dict(_NOTHING_TOLD)), session)
            enrolled = set(session.scalars(select(AlarmPresence.device_id)))
            kept = {device_id: entry for device_id, entry in stored.items() if device_id in enrolled}
            session.merge(AppMeta(key=_KEY, value=json.dumps(kept)))


def _progress_due(device_id: str, progress, due_stages: list[int]) -> bool:
    return progress is None or any(
        alarm.notice_base(progress[0]) == f"{device_id}:{stage}" for stage in due_stages
    )


def due(engine: alarm.AlarmEngine) -> list[CredentialWarning]:
    """The warnings still to be sent, at most one for each device: a later stage replaces an earlier one."""
    with engine._factory()() as session:
        warnings, pruned = _due(engine, session)
    if pruned:
        with engine._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            stored = _stored(session)
            enrolled = set(session.scalars(select(AlarmPresence.device_id)))
            for device_id, (active_told, active_managers_told, due_stages) in pruned.items():
                if device_id in stored:
                    entry = stored[device_id]
                    entry["told"] = active_told
                    if active_managers_told:
                        entry["managers_told"] = active_managers_told
                    else:
                        entry.pop("managers_told", None)
                    if not _progress_due(device_id, entry["progress"], due_stages):
                        entry["progress"] = None
                    if not _progress_due(device_id, entry.get("managers_progress"), due_stages):
                        entry.pop("managers_progress", None)
                    if not _progress_due(device_id, entry.get("reached"), due_stages):
                        entry.pop("reached", None)
            kept = {device_id: entry for device_id, entry in stored.items() if device_id in enrolled}
            session.merge(AppMeta(key=_KEY, value=json.dumps(kept)))
    return warnings


def _due(
    engine: alarm.AlarmEngine, session, *conditions,
) -> tuple[list[CredentialWarning], dict[str, tuple[list[int], list[int], list[int]]]]:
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
    pruned: dict[str, tuple[list[int], list[int], list[int]]] = {}
    last_stage = min(alarm.CREDENTIAL_WARNING_DAYS)
    for row, token in reporting:
        left = alarm.credential_ends_at(token) - now
        entry = stored.get(row.device_id, _NOTHING_TOLD)
        due_stages = [stage for stage in alarm.CREDENTIAL_WARNING_DAYS if left <= stage * 86400]
        active_told = [stage for stage in entry["told"] if left <= stage * 86400]
        raw_managers_told = entry.get("managers_told", [])
        active_managers_told = [stage for stage in raw_managers_told if left <= stage * 86400]
        if (
            active_told != entry["told"]
            or active_managers_told != raw_managers_told
            or not _progress_due(row.device_id, entry["progress"], due_stages)
            or not _progress_due(row.device_id, entry.get("managers_progress"), due_stages)
            or not _progress_due(row.device_id, entry.get("reached"), due_stages)
        ):
            pruned[row.device_id] = (active_told, active_managers_told, due_stages)
        days = next((days for days in alarm.CREDENTIAL_WARNING_DAYS if left <= days * 86400), None)
        if days is None or days in active_told or _replaced(row, token, reporting):
            continue
        silent = alarm.device_inactive(row, token, now, silent_s)
        managers_told = days in active_managers_told
        if silent:
            if managers_told or _managers_told_silent(session, row.username):
                continue
            warnings.append(CredentialWarning(
                engine, row.device_id, row.username, days, to_managers=True, force_managers=True,
            ))
            continue
        progress = entry["progress"]
        base = f"{row.device_id}:{days}"
        member_progress = progress is not None and alarm.notice_base(progress[0]) == base
        managers_progress = entry.get("managers_progress")
        managers_started = (
            not managers_told
            and not (member_progress and bool(progress[2]))
            and managers_progress is not None
            and bool(managers_progress[2])
            and alarm.notice_base(managers_progress[0]) == base
        )
        member_unreached = (
            days == last_stage
            and not managers_told
            and member_progress
            and not progress[2]
            and now - progress[1] >= _MEMBER_UNREACHED_S
        )
        warnings.append(CredentialWarning(
            engine, row.device_id, row.username, days,
            member_unreached=member_unreached, managers_told=managers_told,
            managers_started=managers_started,
        ))
    return warnings, pruned
