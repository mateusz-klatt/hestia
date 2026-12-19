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

from sqlalchemy import delete, func, select, text

from . import alarm, authz
from .db import AlarmPresence, AlarmPresenceHistoryConsent, AlarmPresenceSpan, AlarmSettings, User

log = logging.getLogger("hestia.presence_history")

RETENTION_DAYS = 90
RETENTION_S = RETENTION_DAYS * 86400.0
_TRIM_S = 3600.0  # a stay longer than the retention is cut once an hour, not at every look
_MAX_SPANS_PER_DEVICE = 10_000  # bound table size per device under flapping geofences

_Session = Callable[[], object]


def settle(factory: _Session, clock: "Callable[[], float]") -> None:
    """Bring the history in line with what the alarm has committed. Never raises: the alarm doesn't depend on it.

    It works from the alarm's own rows and not from a single report, so after a failure or a stop the next time makes up
    for the last report of each phone. The write lock, which the alarm needs too, is taken only when there is something
    to change, and the clock is read under it, so that a change which waited doesn't look like the past."""
    try:
        with factory()() as session, session.no_autoflush:
            changed = False
            if session.scalar(select(AlarmPresenceHistoryConsent.username).limit(1)) is not None:
                _reconcile(session, clock())
                changed = bool(session.new or session.deleted or any(map(session.is_modified, session.dirty)))
            session.rollback()
        if changed:
            with _writing(factory) as session:
                _reconcile(session, clock())
    except Exception as error:
        # Not the whole error: it can name the person and the times, which a withdrawal couldn't delete from a log.
        log.error("the presence history could not be written: %s", type(error).__name__)


@contextmanager
def _writing(factory: _Session) -> Iterator:
    with factory().begin() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        yield session


def _members(session) -> set[str]:
    return set(session.scalars(select(User.username).where(
        alarm.household_member_clause(authz.require_supported_policy_phase(session)))))


def _kept(session) -> dict[str, AlarmPresenceHistoryConsent]:
    """Whose history is kept: those who agreed and whom the others can see, as they see the others."""
    members = _members(session)
    return {
        row.username: row for row in session.scalars(select(AlarmPresenceHistoryConsent))
        if row.username in members and alarm.permitted(session, row.username, alarm.PERMISSION_VIEW)
    }


def _reconcile(session, now: float) -> None:
    kept = _kept(session)
    for consent in session.scalars(select(AlarmPresenceHistoryConsent)):
        if consent.username not in kept:
            consent.kept_since = None
        elif consent.kept_since is None or consent.kept_since > now:  # seen again, or the clock went back
            consent.kept_since = now
    settings = session.get(AlarmSettings, 1)
    if settings is None:
        counted_s = min(alarm.DEFAULT_STALE_S, alarm.DEFAULT_SILENT_DEVICE_S)
    else:
        counted_s = min(settings.presence_stale_s, settings.silent_device_threshold_s)
    phones = set()
    for phone, token in session.execute(
            alarm._presence_enrollments(authz.require_supported_policy_phase(session))).all():
        if phone.username not in kept:
            continue
        phones.add((phone.device_id, phone.username))
        if phone.state is not None:
            until = phone.reported_at + counted_s
            if phone.state == alarm.STATE_AWAY:  # counts only while the phone can report back
                until = min(until, token.expires_at, token.hard_expires_at)
            _follow(session, phone, max(phone.reported_at, kept[phone.username].kept_since), until, now)
    # A removed phone leaves a gap. That isn't taking the agreement back, so what was recorded stays.
    for span in session.scalars(select(AlarmPresenceSpan).where(AlarmPresenceSpan.ended_at > now)).all():
        if (span.device_id, span.username) in phones:
            continue
        if span.started_at > now:
            session.delete(span)
        else:
            span.ended_at = now
    oldest = now - RETENTION_S
    for span in session.scalars(
            select(AlarmPresenceSpan).where(AlarmPresenceSpan.ended_at < oldest)).all():
        session.delete(span)
    for span in session.scalars(
            select(AlarmPresenceSpan).where(AlarmPresenceSpan.started_at < oldest - _TRIM_S)).all():
        if span.ended_at >= oldest:
            span.started_at = oldest


def _follow(session, phone, at: float, until: float, now: float) -> None:
    """Have the spans of ``phone`` say what its last report says, from ``at`` and for as long as the alarm counts it.

    What lies before ``now`` stays as it was recorded, also when the settings change."""
    def add(start: float) -> None:
        if until > max(start, now):
            existing = session.scalar(
                select(func.count()).select_from(AlarmPresenceSpan).where(
                    AlarmPresenceSpan.device_id == phone.device_id,
                    AlarmPresenceSpan.username == phone.username,
                )
            )
            excess = existing + 1 - _MAX_SPANS_PER_DEVICE
            if excess > 0:
                for old in session.scalars(
                    select(AlarmPresenceSpan).where(
                        AlarmPresenceSpan.device_id == phone.device_id,
                        AlarmPresenceSpan.username == phone.username,
                    ).order_by(AlarmPresenceSpan.ended_at, AlarmPresenceSpan.id).limit(excess)
                ).all():
                    session.delete(old)
            session.add(AlarmPresenceSpan(
                username=phone.username, device_id=phone.device_id, state=phone.state,
                started_at=start, ended_at=until))

    last = None
    for span in session.scalars(
            select(AlarmPresenceSpan).where(
                AlarmPresenceSpan.device_id == phone.device_id, AlarmPresenceSpan.username == phone.username,
                AlarmPresenceSpan.ended_at >= at)
            .order_by(AlarmPresenceSpan.ended_at, AlarmPresenceSpan.id)).all():
        if span.started_at > max(now, at):
            session.delete(span)  # from before the clock went back
        else:
            last = span
    if last is None:
        add(at)
    elif last.state != phone.state:
        last.ended_at = max(at, last.started_at)
        add(at)
    elif last.ended_at < now:
        add(now)  # it counts again, because the settings changed
    else:
        last.ended_at = max(until, now)


def accept(
    factory: _Session, username: str, clock: "Callable[[], float]", check: "Callable[[object], None]",
) -> float:
    """Start the history of ``username`` with what their phones say now. Returns since when it is kept.

    ``check`` verifies the session again under the write lock. Accepting twice changes nothing. Raises
    ``PermissionError`` for somebody outside the household, whom the others could not see."""
    with _writing(factory) as session:
        check(session)
        consent = session.get(AlarmPresenceHistoryConsent, username)
        if consent is None:
            if username not in _members(session):
                raise PermissionError(username)
            now = clock()
            consent = AlarmPresenceHistoryConsent(username=username, accepted_at=now, kept_since=now)
            session.add(consent)
            session.flush()
            _reconcile(session, now)
        return consent.accepted_at


def withdraw(factory: _Session, username: str, check: "Callable[[object], None]") -> None:
    """Keep no history of ``username`` any more, and delete what there is (the spans go with the agreement)."""
    with _writing(factory) as session:
        check(session)
        session.execute(delete(AlarmPresenceHistoryConsent).where(AlarmPresenceHistoryConsent.username == username))


def read(factory: _Session, viewer: str, now: float, days: int) -> dict:
    """What ``viewer`` may see: everybody's history if theirs is kept for the others, and otherwise nothing."""
    start = now - days * 86400.0
    with factory()() as session:
        consent = session.get(AlarmPresenceHistoryConsent, viewer)
        members, kept = _members(session), _kept(session)
        people = []
        if viewer in kept:
            visible_start = max(start, kept[viewer].accepted_at)
            spans: dict[str, list[tuple[str, float, float]]] = {username: [] for username in kept}
            for row in session.scalars(select(AlarmPresenceSpan).where(
                    AlarmPresenceSpan.username.in_(kept), AlarmPresenceSpan.ended_at > visible_start,
                    AlarmPresenceSpan.started_at < now)):
                spans[row.username].append((row.state, max(row.started_at, visible_start), min(row.ended_at, now)))
            agreed = set(session.scalars(select(AlarmPresenceHistoryConsent.username)))
            with_phone = set(session.scalars(select(AlarmPresence.username))) & members
            people = [{
                "username": username,
                "recorded_since": kept[username].accepted_at if username in kept else None,
                "spans": merge(spans.get(username, ())),
            } for username in sorted(set(kept) | (with_phone - agreed))]
        return {
            "recorded_since": None if consent is None else consent.accepted_at,
            "can_accept": viewer in members,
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
