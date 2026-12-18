"""When each person was home or away, for those who agreed to it (#543).

The alarm never reads this, and it is written only after the alarm has settled a report: a failure here is logged and
changes nothing for arming. A span says how long one phone's report counted. A person's timeline is put together from
the spans of their phones by the alarm's own rule: away while any phone says away, home while one says home and none
says away, and otherwise nothing, which is a gap and not home. Times are when hestia heard of a change.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
import logging

from sqlalchemy import delete, select, text, update

from . import alarm, authz
from .db import (
    AlarmPresence, AlarmPresenceHistoryConsent, AlarmPresenceSpan, AlarmSettings, BudgetReceiptDeviceToken, User,
)

log = logging.getLogger("hestia.presence_history")

RETENTION_DAYS = 90
RETENTION_S = RETENTION_DAYS * 86400.0

_Session = Callable[[], object]


def record(factory: _Session, device_id: str, username: str, state: str, at: float) -> None:
    """Note a report that the alarm has accepted. Never raises: the alarm doesn't depend on the history."""
    try:
        if _kept(factory, AlarmPresenceHistoryConsent.username == username):
            with _writing(factory) as session:
                _tidy(session, at)
                consent = session.get(AlarmPresenceHistoryConsent, username)
                # Accepting records what the phones say at that moment, so an earlier report has nothing to add.
                if consent is not None and at >= consent.accepted_at:
                    _extend(session, device_id, username, state, at)
    except Exception:
        log.exception("a presence report could not be added to the history")


def settle(factory: _Session, now: float) -> None:
    """End the spans of phones that no longer report for the alarm and delete what is too old. Never raises."""
    try:
        if _kept(factory):
            with _writing(factory) as session:
                _tidy(session, now)
    except Exception:
        log.exception("the presence history could not be settled")


def _kept(factory: _Session, *of) -> bool:
    """Whether anybody's history is kept. Without one the write lock, which the alarm needs too, isn't taken."""
    with factory()() as session:
        return session.scalar(select(AlarmPresenceHistoryConsent.username).where(*of).limit(1)) is not None


@contextmanager
def _writing(factory: _Session) -> Iterator:
    with factory().begin() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        yield session


def _fresh_until(session, device_id: str, state: str, reported_at: float) -> float:
    """How long the alarm counts a report: while it is fresh, and an ``away`` only while the phone can report back."""
    settings = session.get(AlarmSettings, 1)
    until = reported_at + (settings.presence_stale_s if settings is not None else alarm.DEFAULT_STALE_S)
    token = session.get(BudgetReceiptDeviceToken, device_id)
    if state == alarm.STATE_AWAY and token is not None:
        until = min(until, token.expires_at, token.hard_expires_at)
    return until


def _extend(session, device_id: str, username: str, state: str, at: float) -> None:
    until = max(at, _fresh_until(session, device_id, state, at))
    last = session.scalars(
        select(AlarmPresenceSpan).where(AlarmPresenceSpan.device_id == device_id, AlarmPresenceSpan.ended_at >= at)
        .order_by(AlarmPresenceSpan.ended_at.desc(), AlarmPresenceSpan.id.desc()).limit(1)
    ).first()
    if last is not None:
        if last.state == state:
            last.ended_at = until
            return
        last.ended_at = max(at, last.started_at)  # not before its start, should the clock have gone back
    session.add(AlarmPresenceSpan(username=username, device_id=device_id, state=state, started_at=at, ended_at=until))


def _tidy(session, now: float) -> None:
    """End the spans of removed phones and drop everything older than the retention.

    A removed phone leaves a gap. That isn't taking the agreement back, so what was recorded stays."""
    session.execute(
        update(AlarmPresenceSpan)
        .where(AlarmPresenceSpan.ended_at > now, AlarmPresenceSpan.started_at <= now,
               AlarmPresenceSpan.device_id.not_in(select(AlarmPresence.device_id)))
        .values(ended_at=now)
    )
    oldest = now - RETENTION_S
    session.execute(delete(AlarmPresenceSpan).where(AlarmPresenceSpan.ended_at < oldest))
    session.execute(update(AlarmPresenceSpan).where(AlarmPresenceSpan.started_at < oldest).values(started_at=oldest))


def accept(factory: _Session, username: str, now: float, check: "Callable[[object], None]") -> float:
    """Start the history of ``username`` with what their phones say now. Returns since when it is kept.

    ``check`` verifies the session again under the write lock. Accepting twice changes nothing."""
    with _writing(factory) as session:
        check(session)
        consent = session.get(AlarmPresenceHistoryConsent, username)
        if consent is None:
            consent = AlarmPresenceHistoryConsent(username=username, accepted_at=now)
            session.add(consent)
            session.flush()
            for phone in session.scalars(select(AlarmPresence).where(
                    AlarmPresence.username == username, AlarmPresence.state.is_not(None))):
                until = _fresh_until(session, phone.device_id, phone.state, phone.reported_at)
                if until > now:
                    session.add(AlarmPresenceSpan(username=username, device_id=phone.device_id, state=phone.state,
                                                  started_at=now, ended_at=until))
        return consent.accepted_at


def withdraw(factory: _Session, username: str, check: "Callable[[object], None]") -> None:
    """Keep no history of ``username`` any more, and delete what there is (the spans go with the agreement)."""
    with _writing(factory) as session:
        check(session)
        session.execute(delete(AlarmPresenceHistoryConsent).where(AlarmPresenceHistoryConsent.username == username))


def read(factory: _Session, viewer: str, now: float, days: int) -> dict:
    """What ``viewer`` may see: everybody's history if their own is recorded, and nothing about others if it isn't."""
    start = now - days * 86400.0
    with factory()() as session:
        consents = {row.username: row.accepted_at for row in session.scalars(select(AlarmPresenceHistoryConsent))}
        people = []
        if viewer in consents:
            phase = authz.require_supported_policy_phase(session)
            members = session.scalars(select(User.username).where(
                alarm.household_member_clause(phase),
                User.username.in_(select(AlarmPresence.username)) | User.username.in_(consents),
            ).order_by(User.username))
            spans: dict[str, list[tuple[str, float, float]]] = {}
            for row in session.scalars(select(AlarmPresenceSpan).where(
                    AlarmPresenceSpan.ended_at > start, AlarmPresenceSpan.started_at < now)):
                spans.setdefault(row.username, []).append(
                    (row.state, max(row.started_at, start), min(row.ended_at, now)))
            people = [{
                "username": username,
                "recorded_since": consents.get(username),
                "spans": merge(spans.get(username, ())) if username in consents else [],
            } for username in members]
        return {
            "recorded_since": consents.get(viewer),
            "retention_days": RETENTION_DAYS,
            "start": start,
            "end": now,
            "people": people,
        }


def merge(spans: Iterable[tuple[str, float, float]]) -> list[dict]:
    """One person's timeline from the spans of their phones: not overlapping, in order, gaps left out."""
    changes: list[tuple[float, str, int]] = []
    for state, start, end in spans:
        if end > start:
            changes += [(start, state, 1), (end, state, -1)]
    changes.sort(key=lambda change: change[0])
    active = {alarm.STATE_AWAY: 0, alarm.STATE_HOME: 0}
    timeline: list[dict] = []
    for index, (at, state, step) in enumerate(changes):
        active[state] += step
        if index + 1 == len(changes) or changes[index + 1][0] == at:
            continue
        current = next((name for name, count in active.items() if count), None)
        if current is None:
            continue
        end = changes[index + 1][0]
        if timeline and timeline[-1]["state"] == current and timeline[-1]["end"] == at:
            timeline[-1]["end"] = end
        else:
            timeline.append({"state": current, "start": at, "end": end})
    return timeline
