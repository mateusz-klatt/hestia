"""When each person was home or away, for those who agreed to it (#543).

The alarm never reads this, and it is written only after the alarm has settled a report: a failure here is logged and
changes nothing for arming. A span says how long one phone's report counted. A person's timeline is put together from
the spans of their phones by the alarm's own rule: away while any phone says away, home while one says home and none
says away, and otherwise nothing, which is a gap and not home. Times are when hestia heard of a change.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
import json
import logging

from sqlalchemy import delete, func, select, text

from . import alarm, authz
from .db import AlarmPresence, AlarmPresenceHistoryConsent, AlarmPresenceSpan, AlarmSettings, AppMeta, User

log = logging.getLogger("hestia.presence_history")

RETENTION_DAYS = 90
RETENTION_S = RETENTION_DAYS * 86400.0
_TRIM_S = 3600.0  # a stay longer than the retention is cut once an hour, not at every look
_MAX_SPANS_PER_DEVICE = 10_000  # bound table size per device under flapping geofences
_CAP_PRUNE_BATCH = 250  # max excess spans evicted per write transaction to keep lock holds short
_ROLLBACK_IGNORED_KEY = "alarm_presence_history_rollback_ignored"

_Session = Callable[[], object]


def _open_spans_stmt(now: float):
    return select(AlarmPresenceSpan).where(AlarmPresenceSpan.ended_at > now)


def _expired_spans_stmt(oldest: float):
    return select(AlarmPresenceSpan).where(AlarmPresenceSpan.ended_at < oldest)


def _trim_spans_stmt(oldest: float):
    return select(AlarmPresenceSpan).where(AlarmPresenceSpan.started_at < oldest - _TRIM_S)


def _over_cap_devices_stmt(keep: int):
    return (
        select(AlarmPresenceSpan.device_id)
        .group_by(AlarmPresenceSpan.device_id)
        .having(func.count() > keep)
    )


def _excess_cutoff_stmt(device_id: str, username: str, keep: int):
    return (
        select(AlarmPresenceSpan.ended_at, AlarmPresenceSpan.id)
        .where(AlarmPresenceSpan.device_id == device_id, AlarmPresenceSpan.username == username)
        .order_by(AlarmPresenceSpan.ended_at.desc(), AlarmPresenceSpan.id.desc())
        .offset(keep)
        .limit(1)
    )


def _oldest_excess_stmt(device_id: str, username: str, cutoff_ended_at: float, cutoff_id: int, limit: int):
    return (
        select(AlarmPresenceSpan)
        .where(
            AlarmPresenceSpan.device_id == device_id,
            AlarmPresenceSpan.username == username,
            AlarmPresenceSpan.ended_at <= cutoff_ended_at,
            (AlarmPresenceSpan.ended_at < cutoff_ended_at) | (AlarmPresenceSpan.id <= cutoff_id),
        )
        .order_by(AlarmPresenceSpan.ended_at, AlarmPresenceSpan.id)
        .limit(limit)
    )


def _prune_device_excess(session, device_id: str, username: str, *, keep: int) -> bool:
    """Delete up to ``_CAP_PRUNE_BATCH`` oldest spans beyond ``keep``. Returns True if more excess remains."""
    cutoff = session.execute(_excess_cutoff_stmt(device_id, username, keep)).first()
    if cutoff is None:
        return False
    rows = session.scalars(_oldest_excess_stmt(device_id, username, cutoff[0], cutoff[1], _CAP_PRUNE_BATCH + 1)).all()
    for old in rows[:_CAP_PRUNE_BATCH]:
        session.delete(old)
    return len(rows) > _CAP_PRUNE_BATCH


def _compact_excess(factory: _Session, targets: Iterable[tuple[str, str]]) -> None:
    """Compact any remaining over-cap devices in separate bounded write transactions."""
    for device_id, username in sorted(set(targets)):
        more = True
        while more:
            with _writing(factory) as session:
                more = _prune_device_excess(session, device_id, username, keep=_MAX_SPANS_PER_DEVICE)


def settle(factory: _Session, clock: "Callable[[], float]") -> None:
    """Bring the history in line with what the alarm has committed. Never raises: the alarm doesn't depend on it.

    It works from the alarm's own rows and not from a single report, so after a failure or a stop the next time makes up
    for the last report of each phone. The write lock, which the alarm needs too, is taken only when there is something
    to change, and the clock is read under it, so that a change which waited doesn't look like the past."""
    try:
        with factory()() as session, session.no_autoflush:
            reconcile_needed = False
            extra_cap: set[tuple[str, str]] = set()
            if session.scalar(select(AlarmPresenceHistoryConsent.username).limit(1)) is not None:
                extra_cap = _find_over_cap_targets(session)
                _reconcile(session, clock())
                reconcile_needed = bool(session.new or session.deleted
                                        or any(map(session.is_modified, session.dirty)))
            session.rollback()
        overflow: set[tuple[str, str]] = set(extra_cap)
        if reconcile_needed:
            with _writing(factory) as session:
                overflow |= set(_reconcile(session, clock()) or ())
        if overflow:
            _compact_excess(factory, overflow)
    except Exception as error:
        # Not the whole error: it can name the person and the times, which a withdrawal couldn't delete from a log.
        log.error("the presence history could not be written: %s", type(error).__name__)


@contextmanager
def _reading(factory: _Session) -> Iterator:
    """One SQLite WAL read snapshot across all queries in a read, without taking the write lock."""
    with factory()() as session:
        session.execute(text("BEGIN DEFERRED"))
        try:
            yield session
        finally:
            session.rollback()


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


def _close_removed_and_expired(session, phones: set[tuple[str, str]], now: float) -> None:
    """Close spans for removed/future-reported phones and drop or trim spans past retention."""
    # A removed phone, or one whose last report lies past a clock rollback, leaves a gap from ``now``.
    # That isn't taking the agreement back, so what was recorded before ``now`` stays.
    for span in session.scalars(_open_spans_stmt(now)).all():
        if (span.device_id, span.username) in phones:
            continue
        if span.started_at >= now:
            session.delete(span)
        else:
            span.ended_at = now
    oldest = now - RETENTION_S
    for span in session.scalars(_expired_spans_stmt(oldest)).all():
        session.delete(span)
    for span in session.scalars(_trim_spans_stmt(oldest)).all():
        if span.ended_at >= oldest:
            span.started_at = oldest


def _find_over_cap_targets(session) -> set[tuple[str, str]]:
    """Discover retained (device_id, username) pairs on devices above ``_MAX_SPANS_PER_DEVICE`` outside the lock."""
    targets: set[tuple[str, str]] = set()
    for device_id in session.scalars(_over_cap_devices_stmt(_MAX_SPANS_PER_DEVICE)).all():
        for username in session.scalars(
                select(AlarmPresenceSpan.username)
                .where(AlarmPresenceSpan.device_id == device_id)
                .distinct()).all():
            targets.add((device_id, username))
    return targets


def _prune_targets(session, targets: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    """Evict one bounded batch from each candidate (device_id, username); return those still over cap."""
    overflow: set[tuple[str, str]] = set()
    for device_id, username in sorted(set(targets)):
        if _prune_device_excess(session, device_id, username, keep=_MAX_SPANS_PER_DEVICE):
            overflow.add((device_id, username))
    return overflow


def _load_rollback_ignored(session) -> tuple[AppMeta | None, dict[str, dict[str, float]]]:
    row = session.get(AppMeta, _ROLLBACK_IGNORED_KEY)
    return row, ({} if row is None else json.loads(row.value))


def _save_rollback_ignored(
    session, row: AppMeta | None, previous: dict[str, dict[str, float]], current: dict[str, dict[str, float]],
) -> None:
    if current == previous:
        return
    if not current:
        session.delete(row)
        return
    encoded = json.dumps(current, sort_keys=True)
    if row is None:
        session.add(AppMeta(key=_ROLLBACK_IGNORED_KEY, value=encoded))
    else:
        row.value = encoded


def clear_rollback_ignore(session, username: str, device_id: str) -> None:
    """Clear any rollback invalidation for ``device_id`` when a fresh presence report commits."""
    row, ignored = _load_rollback_ignored(session)
    owner_devices = ignored.get(username)
    if owner_devices is None or device_id not in owner_devices:
        return
    updated = {
        owner: devices
        for owner, devices in (
            (owner, {dev: ts for dev, ts in devs.items() if owner != username or dev != device_id})
            for owner, devs in ignored.items()
        )
        if devices
    }
    _save_rollback_ignored(session, row, ignored, updated)


def _sync_consents(session, kept: dict[str, AlarmPresenceHistoryConsent], now: float) -> None:
    for consent in session.scalars(select(AlarmPresenceHistoryConsent)):
        if consent.username not in kept:
            consent.kept_since = None
        elif consent.kept_since is None or consent.kept_since > now:  # seen again, or the clock went back
            consent.kept_since = now


def _reconcile(session, now: float) -> set[tuple[str, str]]:
    kept = _kept(session)
    _sync_consents(session, kept, now)
    settings = session.get(AlarmSettings, 1)
    counted_s = (
        min(alarm.DEFAULT_STALE_S, alarm.DEFAULT_SILENT_DEVICE_S)
        if settings is None
        else min(settings.presence_stale_s, settings.silent_device_threshold_s)
    )
    ignored_row, ignored = _load_rollback_ignored(session)
    active_ignored: dict[str, dict[str, float]] = {}
    phones: set[tuple[str, str]] = set()
    touched: set[tuple[str, str]] = set()
    for phone, token in session.execute(
            alarm._presence_enrollments(authz.require_supported_policy_phase(session))).all():
        if phone.username not in kept or phone.state is None:
            continue
        owner_ignored = ignored.get(phone.username, {})
        if phone.reported_at > now or owner_ignored.get(phone.device_id) == phone.reported_at:
            active_ignored.setdefault(phone.username, {})[phone.device_id] = phone.reported_at
            continue
        key = (phone.device_id, phone.username)
        phones.add(key)
        until = phone.reported_at + counted_s
        if phone.state == alarm.STATE_AWAY:  # counts only while the phone can report back
            until = min(until, token.expires_at, token.hard_expires_at)
        if _follow(session, phone, max(phone.reported_at, kept[phone.username].kept_since), until, now):
            touched.add(key)
    _save_rollback_ignored(session, ignored_row, ignored, active_ignored)
    _close_removed_and_expired(session, phones, now)
    return _prune_targets(session, touched)


def _follow(session, phone, at: float, until: float, now: float) -> bool:
    """Have the spans of ``phone`` say what its last report says, from ``at`` and for as long as the alarm counts it.

    What lies before ``now`` stays as it was recorded, also when the settings change. Returns whether a new span
    was added."""
    added = False

    def add(start: float) -> None:
        nonlocal added
        if until > max(start, now):
            session.add(AlarmPresenceSpan(
                username=phone.username, device_id=phone.device_id, state=phone.state,
                started_at=start, ended_at=until))
            added = True

    last = None
    for span in session.scalars(
            select(AlarmPresenceSpan).where(
                AlarmPresenceSpan.device_id == phone.device_id, AlarmPresenceSpan.username == phone.username,
                AlarmPresenceSpan.ended_at >= at)
            .order_by(AlarmPresenceSpan.ended_at, AlarmPresenceSpan.id)).all():
        if span.started_at > now:
            session.delete(span)  # from before the clock went back
        else:
            last = span
    if last is None:
        add(at)
    elif last.state != phone.state:
        if at <= last.started_at:
            session.delete(last)
        else:
            last.ended_at = at
        add(at)
    elif last.ended_at < now:
        add(now)  # it counts again, because the settings changed
    else:
        last.ended_at = max(until, now)
    return added


def accept(
    factory: _Session, username: str, clock: "Callable[[], float]", check: "Callable[[object], None]",
) -> float:
    """Start the history of ``username`` with what their phones say now. Returns since when it is kept.

    ``check`` verifies the session again under the write lock. Accepting twice changes nothing. Raises
    ``PermissionError`` for somebody outside the household, whom the others could not see."""
    overflow: set[tuple[str, str]] = set()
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
            overflow = _reconcile(session, now)
        accepted_at = consent.accepted_at
    if overflow:
        try:
            _compact_excess(factory, overflow)
        except Exception as error:
            # Consent is already committed; the next background settle will finish compacting.
            log.error("the presence history could not be compacted: %s", type(error).__name__)
    return accepted_at


def withdraw(factory: _Session, username: str, check: "Callable[[object], None]") -> None:
    """Keep no history of ``username`` any more, and delete what there is (the spans go with the agreement)."""
    with _writing(factory) as session:
        check(session)
        session.execute(delete(AlarmPresenceHistoryConsent).where(AlarmPresenceHistoryConsent.username == username))
        row, ignored = _load_rollback_ignored(session)
        if username in ignored:
            _save_rollback_ignored(
                session, row, ignored, {owner: devices for owner, devices in ignored.items() if owner != username}
            )


def read(factory: _Session, viewer: str, now: float, days: int) -> dict:
    """What ``viewer`` may see: everybody's history if theirs is kept for the others, and otherwise nothing."""
    start = now - days * 86400.0
    with _reading(factory) as session:
        consent = session.get(AlarmPresenceHistoryConsent, viewer)
        members, kept = _members(session), _kept(session)
        people = []
        if viewer in kept:
            other_start = max(start, kept[viewer].accepted_at)
            spans: dict[str, list[tuple[str, float, float]]] = {username: [] for username in kept}
            for row in session.scalars(select(AlarmPresenceSpan).where(
                    AlarmPresenceSpan.username.in_(kept), AlarmPresenceSpan.ended_at > start,
                    AlarmPresenceSpan.started_at < now)):
                cutoff = start if row.username == viewer else other_start
                if row.ended_at > cutoff:
                    spans[row.username].append((row.state, max(row.started_at, cutoff), min(row.ended_at, now)))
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
