"""Away-alarm occupancy, arming, door/PIR triggers, quiet hours, and entry delay.

H1 persists presence and events and publishes SSE + audit. Push fan-out is an
``AlarmNotifier`` hook; the default is a no-op so H2 can plug in APNs/FCM.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import math
import os
import re
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import AsyncIterator, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from itertools import count
from typing import Callable, Mapping, NamedTuple, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import case, delete, event as orm_event, func, select, text, update
from sqlalchemy.exc import OperationalError

from . import authz, presence_history, store_sql
from .budget.ingress_credential import verify_bound_credential, verify_request_binding
from .db import (
    AlarmEventRow, AlarmHouseholdMember, AlarmMode, AlarmPresence, AlarmSettings, AppMeta, Audit,
    BudgetReceiptDeviceToken, PermissionGrant, PushToken, User, _is_sqlite_contention, db_path, init_db,
)
from .registry import is_inactive

log = logging.getLogger("hestia.alarm")

MODE_AUTO = "auto"
MODE_ARMED = "armed"
MODE_DISARMED = "disarmed"
MODES = frozenset({MODE_AUTO, MODE_ARMED, MODE_DISARMED})
STATE_HOME = "home"
STATE_AWAY = "away"
PERSON_UNKNOWN = "unknown"
KIND_DOOR = "door"
KIND_MOTION = "motion"
EVENT_PENDING = "pending"
EVENT_FIRED = "fired"
EVENT_CANCELLED = "cancelled"
HOUSEHOLD_EMPTY = "empty"
HOUSEHOLD_OCCUPIED = "occupied"
HOUSEHOLD_UNKNOWN = "unknown"
# Why Auto mode cannot arm while the household is unknown (contract 0.96.0).
IDLE_NO_DEVICE = "no_device"
IDLE_SILENT_DEVICES = "silent_devices"
IDLE_LOCATION_UNKNOWN = "location_unknown"
IDLE_MEMBER_NOT_COUNTED = "member_not_counted"  # contract 0.104.0
# Why a household member isn't counted (contract 0.104.0). Only a missing one keeps Auto from arming.
MEMBER_MISSING = "missing"
MEMBER_HELD = "held"
MEMBER_LEFT_OUT = "left_out"
MEMBER_NEVER_COUNTED = "never_counted"
AUDIT_AUTO_IDLE = "alarm_auto_idle"
AUDIT_MEMBER_UNCOUNTED = "alarm_member_uncounted"
AUDIT_MEMBER_LEFT_OUT = "alarm_member_left_out"
AUDIT_MEMBER_RESTORED = "alarm_member_restored"
AUDIT_DEVICE_UNENROLLED = "alarm_device_unenrolled"
# Its result: the phone itself ended its reporting, a manager removed it, or the enrollment ended with its
# credential or its member's eligibility.
UNENROLLED_WITHDRAWN = "withdrawn"
UNENROLLED_REMOVED = "removed"
UNENROLLED_REVOKED = "revoked"
PRESENCE_REPLACED = "alarm_presence_replaced"
# The notices to the alarm managers. Each name is also the target of the delivery row in the journal.
PUSH_AUTO_IDLE = "auto_idle"  # the last device that could report has left
PUSH_MEMBER_MISSING = "member_missing"  # a member started to keep Auto from arming (#525)
PUSH_AUTO_BLOCKED = "auto_blocked"  # everyone counted is away, and a missing member keeps Auto unarmed (#525)
PUSH_AUTO_STALE = "auto_stale"  # a counted phone went quiet, which keeps Auto unarmed (#530)
# Not one of those: it goes to the member whose phone it is, see credential_warnings.
PUSH_CREDENTIAL_ENDING = "credential_ending"  # a phone's credential nears its hard limit (#541)
CREDENTIAL_WARNING_DAYS = (3, 21)  # how long before that limit, the last stage first
# ``app_meta``: whether a device could report presence when the quorum was last noted, and the id of the idle
# notice still to be sent.
_QUORUM_KEY = "alarm_quorum"
_QUORUM_PRESENT = "present"
_QUORUM_EMPTY = "empty"
_NOTICE_KEY = "alarm_idle_notice"
# ``app_meta``: the id of each notice still to be sent.
_NOTICE_KEYS = {
    PUSH_AUTO_IDLE: _NOTICE_KEY,
    PUSH_MEMBER_MISSING: "alarm_notice:member_missing",
    PUSH_AUTO_BLOCKED: "alarm_notice:auto_blocked",
    PUSH_AUTO_STALE: "alarm_notice:auto_stale",
}
# ``app_meta``, for the notice tried last: its id, when it was first tried, and the phones reached.
_PROGRESS_KEYS = {target: f"alarm_notice_progress:{target}" for target in _NOTICE_KEYS}
# The same notice, and the registrations that its last try went to. Apart, because 2.6.0 refuses a fourth field in the
# progress. It leaves this key alone, so the registrations only count for the notice that they are stored with.
_ASKED_KEYS = {target: f"alarm_notice_asked:{target}" for target in _NOTICE_KEYS}
# ``app_meta``: who was last noted as dropped out of the count, each with the id of the notice that tells of it, ""
# if none is due, or null while they don't block.
_UNCOUNTED_KEY = "alarm_uncounted_noted"
# ``app_meta``: when the last notice that a missing member blocks Auto was noted, whether the current block has been
# told, and the id of that notice if it was dropped before it had reached everyone.
_BLOCKED_NOTED_KEY = "alarm_auto_blocked_noted"
# ``app_meta``: the members whose phone went quiet and has not reported since, each with the id of the notice that tells
# of it, and the id of the one that was dropped before it had reached everyone.
_STALE_NOTED_KEY = "alarm_auto_stale_noted"
# ``app_meta``: Auto has had the alarm armed, and since then no counted member was home and nobody changed the mode. A
# member who drops out meanwhile is held instead of missing. It is a memory, not the current state: it outlasts an
# unknown household, in which the alarm isn't armed (see :func:`effective_armed`). Migration 0055 names it too.
_AUTO_WAS_ARMED_KEY = "alarm_auto_was_armed"
# ``app_meta``: members who ended their own reporting while the alarm was unarmed, mapped to when member_missing is
# due (epoch seconds) so a quick re-pair cancels the notice (#555).
MEMBER_MISSING_DELAY_S = 900.0
_MISSING_DELAY_KEY = "alarm_member_missing_delay"
_MISSING_ARMED_NOTICE_KEY = "alarm_member_missing_armed_notice"
_MISSING_ARMED_MEMBERS_KEY = "alarm_member_missing_armed_members"
_STALE_REACHED_KEY = "alarm_auto_stale_reached"
_ARMED_AT_KEY = "alarm_armed_at"
_ARMING_ORDER_KEY = "alarm_arming_order"
_EVENT_TIMING_PREFIX = "alarm_event_timing:"
# Arming writes and observations share a sequence, including when their clock readings tie.
_timeline = uuid.uuid4().hex
_order = count()
_order_lock = threading.Lock()
_CHANGING_QUORUM = "alarm_changing_quorum"
DEFAULT_TZ = "Europe/Warsaw"
DEFAULT_ENTRY_DELAY_S = 30
DEFAULT_STALE_S = 86400
# A live device silent this long (no report since enrollment or its last report) leaves the quorum.
# Managers tune it through ``silent_device_threshold_s`` within these bounds (contract 0.94.0).
DEFAULT_SILENT_DEVICE_S = 7 * 86400
MIN_SILENT_DEVICE_S = 86400
MAX_SILENT_DEVICE_S = 90 * 86400
DEFAULT_QUIET_START = "23:00"
DEFAULT_QUIET_END = "06:00"
DEFAULT_QUIET_START_MIN = 23 * 60
DEFAULT_QUIET_END_MIN = 6 * 60
DEBOUNCE_S = 60.0
TRIGGER_MAX_AGE_S = 5 * 60.0
EVENT_RETENTION_S = 90 * 86400.0
EVALUATION_INTERVAL_S = 60.0
NOTICE_RETRY_INTERVAL_S = 300.0
# While a member stays missing, a new block this soon after the last notice waits before it is told, and is told only if
# it lasts. So a phone whose reports flip between home and away doesn't cause a burst.
BLOCKED_NOTICE_GAP_S = 600.0
# An alarm event must outlast a busy database. Each attempt already waits for the lock (busy_timeout).
WRITE_ATTEMPTS = 60
WRITE_RETRY_S = 1.0
# Presence reports retry for at most three seconds of backoff on the event loop.
_PRESENCE_WRITE_RETRIES = 12
_PRESENCE_WRITE_RETRY_S = 0.25
_WITHDRAW_RETRIES = 4
_monotonic = time.monotonic
PERMISSION_REPORT = "presence.report"
PERMISSION_VIEW = "alarm.view"
PERMISSION_CONTROL = "alarm.control"
SENSOR_KINDS = frozenset({KIND_DOOR, KIND_MOTION})
_HHMM = re.compile(r"\A(?:[01]\d|2[0-3]):[0-5]\d\Z")
PATH_PRESENCE = "/api/alarm/presence"
PATH_STATUS = "/api/alarm/status"
PATH_MODE = "/api/alarm/mode"
PATH_SETTINGS = "/api/alarm/settings"
PATH_EVENTS = "/api/alarm/events"
PATH_ACK = "/api/alarm/events/ack"
PATH_ACK_ALL = "/api/alarm/events/ack-all"
PATH_DEVICES = "/api/alarm/devices"
PATH_DEVICES_UNENROLL = "/api/alarm/devices/unenroll"
PATH_MEMBERS_LEAVE_OUT = "/api/alarm/members/leave-out"
PATH_PRESENCE_HISTORY = "/api/alarm/presence/history"
PATH_PRESENCE_HISTORY_CONSENT = "/api/alarm/presence/history/consent"
DEVICE_TOKEN_ROUTES = frozenset({
    ("POST", PATH_PRESENCE),
})
_COORDINATE_KEYS = frozenset({
    "lat", "lon", "latitude", "longitude", "accuracy", "coords", "geohash",
    "altitude", "ssid", "bssid", "cell_id",
})
_MAX_BUCKETS = 4096
_buckets: dict[tuple, list[float]] = {}
_bucket_lock = threading.Lock()


class AlarmNotifier(Protocol):
    """Fan-out to registered phones with current alarm access."""

    def notify_fired(self, event: Mapping[str, object]) -> None:  # pragma: no cover
        ...

    def notify_auto_idle(self) -> None:  # pragma: no cover
        """Send every notice that :meth:`AlarmEngine.idle_notice` still has."""


class NoOpAlarmNotifier:
    """Default notifier: in-app SSE/journal only until H2 wires push."""

    def notify_fired(self, event: Mapping[str, object]) -> None:
        _ = event
        return None

    def notify_auto_idle(self) -> None:
        return None


_LEGACY_GRANTS = {
    "viewer": store_sql._LEGACY_VIEWER_GRANTS,
    "operator": store_sql._LEGACY_OPERATOR_GRANTS,
    "admin": store_sql._LEGACY_ADMIN_GRANTS,
}


def permitted(session, actor: str, permission_id: str) -> bool:
    """Check a permission using the current alarm policy phase."""
    if authz.require_supported_policy_phase(session) == authz.POLICY_PHASE_LEGACY:
        return permission_id in _LEGACY_GRANTS.get(authz.project_legacy_role(session, actor), ())
    return authz.authorize(session, actor, permission_id)


def manager_permitted(session, actor: str, permission_id: str) -> bool:
    """Check both the alarm permission and account administration."""
    return permitted(session, actor, permission_id) and permitted(session, actor, "system.manage_users")


# The running engines, told of every device that joins or leaves the quorum.
_watching: "list[AlarmEngine]" = []
_quorum_writes_lock = threading.Lock()
_quorum_writes: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, set[asyncio.Future]]" = (
    weakref.WeakKeyDictionary()
)


def track_quorum_write(worker: asyncio.Future) -> asyncio.Future:
    """Track an executor-backed write so HTTP shutdown joins it before dropping quorum watchers."""
    loop = worker.get_loop()
    with _quorum_writes_lock:
        bucket = _quorum_writes.setdefault(loop, set())
        bucket.add(worker)

    def _done(fut: asyncio.Future) -> None:
        with _quorum_writes_lock:
            bucket.discard(fut)
        # Consume any exception so a shielded write whose HTTP handler was cancelled cannot emit
        # an unhandled-exception log (which may include SQLAlchemy parameters); live callers still receive it.
        if not fut.cancelled():
            fut.exception()

    worker.add_done_callback(_done)
    return worker


async def run_quorum_write(operation, /, *args, **kwargs):
    """Run a blocking quorum-affecting write in the default executor and track it for shutdown drain."""
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    worker = track_quorum_write(loop.run_in_executor(None, lambda: ctx.run(operation, *args, **kwargs)))
    return await asyncio.shield(worker)


async def drain_quorum_writes() -> None:
    """Wait for tracked executor-backed writes on the current loop before teardown finishes."""
    loop = asyncio.get_running_loop()
    while True:
        with _quorum_writes_lock:
            pending = tuple(_quorum_writes.get(loop, ()))
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.sleep(0)


@contextmanager
def watching_quorum(engine: "AlarmEngine") -> Iterator[None]:
    """Have ``engine`` note the quorum whenever :func:`quorum_changed` is reported."""
    _watching.append(engine)
    try:
        yield
    finally:
        _watching.remove(engine)


def notice_base(notice: str) -> str:
    """A dropped notice that is stored again keeps its id up to the dot, so that the phones that have it are spared."""
    return notice.partition(".")[0]


def _quorum_clock(clock: "Callable[[], float] | None") -> Callable[[], float]:
    if clock is not None:
        return clock
    return _watching[0]._clock if _watching else time.time


@contextmanager
def changing_quorum(session, *, clock=None) -> Iterator["bool | None"]:
    """Record an explicit change using the same clock reading on both sides of the mutation.

    Yields whether the alarm was armed before it, or before the outer change that covers it. None if that isn't known.
    """
    if _CHANGING_QUORUM in session.info:
        yield session.info[_CHANGING_QUORUM][0]
        return
    connection = session.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    watchers = tuple(_watching)
    clock = _quorum_clock(clock)
    now = clock()
    before = _settled_arming(session, now)
    session.info[_CHANGING_QUORUM] = (before, now)
    try:
        yield before
        armed = _settled_arming(session, now)
        if before is not None and armed is not None:
            _note_armed_at(session, clock, before=before, armed=armed)
        for engine in watchers:
            engine.note_quorum(session, now)
    finally:
        del session.info[_CHANGING_QUORUM]


@contextmanager
def _optional_step(session, failure: str, *, include_exc: bool = True) -> Iterator[None]:
    """Log a failure instead of undoing the caller's change, which may be a revocation."""
    session.flush()  # the caller's own change must succeed on its own
    connection = session.connection().connection.driver_connection
    try:
        with session.begin_nested():
            yield
    except Exception as error:
        if not connection.in_transaction:  # SQLite undid everything (a full disk), so the caller must fail too
            raise
        if include_exc:
            log.exception(failure)
        else:
            log.error("%s: %s", failure, type(error).__name__)


def _never() -> bool:
    return False


async def retry_busy_write(
    write,
    *,
    stopping: Callable[[], bool] = _never,
    warn: bool = True,
    wait=None,
):
    """Retry ``write(attempt)`` while SQLite is busy, matching the alarm's persistence budget (#491)."""
    if wait is None:
        async def wait(attempt: int) -> bool:
            if attempt >= WRITE_ATTEMPTS:
                return False
            if warn:
                log.warning("alarm database busy, trying again")
            await asyncio.sleep(WRITE_RETRY_S)
            return True

    attempt = 1
    while not stopping():
        try:
            return await write(attempt)
        except Exception as exc:
            if not _is_sqlite_contention(exc):
                raise
            if stopping():
                return None
            if not await wait(attempt):
                raise
            attempt += 1
    return None


def _settled_arming(session, now: float) -> bool | None:
    """The arming, or None when it can't be read. Who dropped out of the count is settled with it, so a change
    made by a process without an engine (the account CLI) follows the same rule."""
    with _optional_step(session, "alarm arming check failed"):
        armed, _occ, _mode = AlarmEngine._arming_projection(session, now, settle=True)
        return armed
    return None


def _next_order() -> int:
    with _order_lock:
        return next(_order)


def _note_armed_at(session, clock: Callable[[], float], *, before: bool, armed: bool) -> None:
    if armed and not before:
        with _optional_step(session, "alarm arming time not stored"):
            order = _next_order()
            session.merge(AppMeta(key=_ARMED_AT_KEY, value=str(clock())))
            session.merge(AppMeta(key=_ARMING_ORDER_KEY, value=json.dumps([_timeline, order])))
    elif before and not armed:
        with _optional_step(session, "alarm arming order not cleared"):
            session.execute(delete(AppMeta).where(AppMeta.key == _ARMING_ORDER_KEY))


def _meta_array(value: object, size: int) -> list | None:
    if not isinstance(value, str):
        return None
    try:
        items = json.loads(value)
    except (ValueError, RecursionError):
        return None
    return items if isinstance(items, list) and len(items) == size else None


def _arming_order(epoch: object) -> tuple[str, int] | None:
    items = _meta_array(epoch, 2)
    if items is None:
        return None
    timeline, order = items
    if isinstance(timeline, str) and type(order) is int:
        return timeline, order
    return None


def _armed_at(session, now: float, *, clear_future: bool = False) -> float | None:
    row = session.get(AppMeta, _ARMED_AT_KEY)
    if row is None:
        return None
    try:
        stamp = float(row.value)
    except ValueError:
        return None
    if clear_future and stamp > now:
        session.delete(row)
    return stamp if 0 <= stamp <= now else None


def _is_held(row: "AlarmHouseholdMember", *, was_armed: bool, home: bool) -> bool:
    """Whether a member who isn't counted is held, also while left out. It is decided when they drop out, by the
    memory of an arming in Auto (``was_armed``) or by :func:`_phone_drops_out`, and then kept. A counted member at
    ``home`` ends every hold."""
    return (was_armed if row.held is None else row.held) and not home


def _auto_armed(armed: "bool | None", mode_row: "AlarmMode | None") -> bool:
    """Whether the alarm was armed by Auto (as opposed to disarmed, idle, or manually armed)."""
    return bool(armed) and (mode_row is None or mode_row.mode == MODE_AUTO)


def _member_counted(session, username: str, now: float) -> bool:
    """Whether ``username`` still has a counted presence enrollment in ``session``."""
    settings = session.get(AlarmSettings, 1)
    occ = AlarmEngine._evaluate_occupancy(session, now, settings, lambda _row: None)
    return any(member["username"] == username for member in occ["members"])


def _phone_drops_out(
    session, username: str, *, auto_armed: bool, by_phone: bool, now: float, armed: "bool | None" = None,
) -> None:
    """An enrollment just ended. Call this after removing it and before settling.

    ``by_phone``: the phone ends its own reporting. It works, so its person may be at home: unless Auto is armed
    right now, they are missing and not held, whatever is remembered. If another phone still counts, that is kept for
    when it drops out too, until :func:`_phone_reports` (#544). When the alarm is not armed at all (``armed`` is
    false) and this leaves the member uncounted, ``member_missing`` waits :data:`MEMBER_MISSING_DELAY_S` (#555).

    While Auto is armed, losing the member's last counted phone must not switch it off, whoever ends the enrollment.
    So an earlier withdrawal is forgotten only when this drop actually leaves the member uncounted; if another phone
    still counts (or the alarm was only manually armed), a remembered withdrawal stays in place. Somebody left out
    keeps what a take-back restores."""
    is_armed = auto_armed if armed is None else armed
    if auto_armed:
        if not _member_counted(session, username, now):
            session.execute(update(AlarmHouseholdMember).where(
                AlarmHouseholdMember.username == username, AlarmHouseholdMember.held.is_(False),
                AlarmHouseholdMember.left_out_by.is_(None),
            ).values(held=None))
    elif by_phone:
        session.execute(update(AlarmHouseholdMember).where(AlarmHouseholdMember.username == username)
                        .values(held=False))
        if not is_armed and not _member_counted(session, username, now):
            row = session.get(AppMeta, _MISSING_DELAY_KEY)
            delayed = {} if row is None else json.loads(row.value)
            delayed.setdefault(username, now + MEMBER_MISSING_DELAY_S)
            session.merge(AppMeta(key=_MISSING_DELAY_KEY, value=json.dumps(delayed)))


def _phone_reports(session, username: str) -> None:
    """A phone of this member has reported, so a later drop is decided afresh."""
    session.execute(update(AlarmHouseholdMember).where(AlarmHouseholdMember.username == username)
                    .values(held=None, left_out_by=None, left_out_at=None))


def _uncounted_status(row: "AlarmHouseholdMember | None", *, was_armed: bool, home: bool) -> str:
    if row is None:
        return MEMBER_NEVER_COUNTED
    if row.left_out_by is not None:
        return MEMBER_LEFT_OUT
    return MEMBER_HELD if _is_held(row, was_armed=was_armed, home=home) else MEMBER_MISSING


def _apply_member_rule(session, mode: str, occ: dict, *, settle: bool) -> dict:
    """``occ`` with the members who aren't counted, and unknown instead of empty if Auto must wait for one (#525).

    Once counted, a member who no longer is blocks new arming in Auto, whatever the cause. If Auto has had the
    alarm armed, the member is held instead: losing a phone must not switch the alarm off in an empty home. That
    memory, and every hold, ends when a counted member is home or a person changes the mode (:func:`_end_holds`),
    not when a report merely goes stale. Counting again ends the member's own hold. A member who was missing, or who
    ended a phone's reporting themselves, is missing again if they drop out before any phone of theirs has reported,
    unless the alarm is armed at that moment (:func:`_phone_drops_out`).
    Somebody who isn't eligible is ignored, and is missing once they are eligible again without a counted phone.

    With ``settle`` the answer is also stored, which needs the write lock. Without it nothing is written, and a
    later settling gives the same answer.
    """
    counted = {member["username"] for member in occ["members"]}
    home = any(member["presence"] == STATE_HOME for member in occ["members"])
    memory = session.get(AppMeta, _AUTO_WAS_ARMED_KEY)
    was_armed = memory is not None
    rows = {row.username: row for row in session.scalars(select(AlarmHouseholdMember))}
    eligible = session.scalars(
        select(User.username).where(household_member_clause(authz.require_supported_policy_phase(session)))
        .order_by(User.username)
    )
    uncounted = {
        username: _uncounted_status(rows.get(username), was_armed=was_armed, home=home)
        for username in eligible if username not in counted
    }
    blocks = (mode == MODE_AUTO and occ["household"] == HOUSEHOLD_EMPTY and MEMBER_MISSING in uncounted.values())
    household = HOUSEHOLD_UNKNOWN if blocks else occ["household"]
    if settle:
        for username in counted - rows.keys():
            session.add(AlarmHouseholdMember(username=username))
        for username, row in rows.items():
            if username in counted:
                row.left_out_by = row.left_out_at = None
                if row.held:
                    row.held = None
            elif username in uncounted:
                row.held = _is_held(row, was_armed=was_armed, home=home)
            else:
                row.held, row.left_out_by, row.left_out_at = False, None, None
        if not was_armed:
            if mode == MODE_AUTO and effective_armed(mode, household):
                session.add(AppMeta(key=_AUTO_WAS_ARMED_KEY, value="1"))
        elif home:
            session.delete(memory)
        session.flush()
    return {
        **occ, "household": household, "member_blocks": blocks,
        "uncounted_members": [{"username": username, "status": status} for username, status in uncounted.items()],
    }


def _somebody_missing(occ: dict) -> bool:
    return any(member["status"] == MEMBER_MISSING for member in occ["uncounted_members"])


def _end_holds(session) -> None:
    """A person changes the mode: arming after that is a new arming, which a member who dropped out blocks."""
    session.execute(update(AlarmHouseholdMember).where(AlarmHouseholdMember.held.is_(True)).values(held=False))
    session.execute(delete(AppMeta).where(AppMeta.key == _AUTO_WAS_ARMED_KEY))


def auto_idle_audit():
    """The journal rows about Auto mode losing its last device, and their delivery (contract 0.96.0)."""
    return (Audit.action == AUDIT_AUTO_IDLE) | ((Audit.action == "alarm_push") & (Audit.target == PUSH_AUTO_IDLE))


def member_audit():
    """The journal rows about members who aren't counted, and the delivery of the notices that came with them
    (contract 0.104.0)."""
    return (Audit.action.in_((AUDIT_MEMBER_UNCOUNTED, AUDIT_MEMBER_LEFT_OUT, AUDIT_MEMBER_RESTORED))
            | ((Audit.action == "alarm_push")
               & Audit.target.in_((PUSH_MEMBER_MISSING, PUSH_AUTO_BLOCKED, PUSH_AUTO_STALE))))


def credential_audit():
    """The delivery rows of the warnings that a phone must be paired again (contract 0.107.0)."""
    return (Audit.action == "alarm_push") & (Audit.target == PUSH_CREDENTIAL_ENDING)


def reset_limits() -> None:
    with _bucket_lock:
        _buckets.clear()


def _charge(buckets: dict, max_buckets: int, key: tuple, limit: int, window: float, moment: float) -> "int | None":
    """Charge ``key`` in ``buckets`` (the caller holds its lock). Return Retry-After seconds, or None."""
    for existing, stamps in tuple(buckets.items()):
        if moment - stamps[-1] >= window:
            del buckets[existing]
    stamps = [stamp for stamp in buckets.get(key, ()) if moment - stamp < window]
    if key not in buckets and len(buckets) >= max_buckets and not stamps:
        return max(1, int(math.ceil(window)))
    if len(stamps) >= limit:
        return max(1, int(math.ceil(window - (moment - stamps[0]))))
    buckets[key] = [*stamps, moment]
    return None


def take_quota(key: tuple, limit: int, window: float, moment: float) -> "int | None":
    """Charge one quota bucket. Return Retry-After seconds, or None if allowed."""
    with _bucket_lock:
        return _charge(_buckets, _MAX_BUCKETS, key, limit, window, moment)


class QuotaTable:
    """A separate bounded bucket table, so a noisy public caller cannot fill the alarm's own."""

    def __init__(self, max_buckets: int = _MAX_BUCKETS) -> None:
        self.max_buckets = max_buckets
        self._buckets: dict[tuple, list[float]] = {}
        self._lock = threading.Lock()

    def take(self, key: tuple, limit: int, window: float, moment: float) -> "int | None":
        with self._lock:
            return _charge(self._buckets, self.max_buckets, key, limit, window, moment)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


def forbidden_coordinates(payload) -> bool:
    return isinstance(payload, dict) and any(key in payload for key in _COORDINATE_KEYS)


def configured_zone(name: "str | None" = None) -> ZoneInfo:
    raw = (name if name is not None else os.environ.get("HESTIA_TZ", DEFAULT_TZ)) or DEFAULT_TZ
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TZ)


def parse_hhmm(value: str) -> "int | None":
    if not isinstance(value, str) or not _HHMM.fullmatch(value):
        return None
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def format_hhmm(minutes: int) -> str:
    hours, mins = divmod(int(minutes), 60)
    return f"{hours:02d}:{mins:02d}"


def _quiet_minutes(value) -> "int | None":
    if type(value) is int and 0 <= value <= 1439:
        return value
    return parse_hhmm(value)


def in_quiet_hours(moment: float, start, end, *, zone: "ZoneInfo | None" = None) -> bool:
    """True when local ``moment`` is inside ``start``–``end``, including a window that wraps midnight."""
    start_m = _quiet_minutes(start)
    end_m = _quiet_minutes(end)
    if start_m is None or end_m is None or start_m == end_m:
        return False
    local = datetime.fromtimestamp(moment, timezone.utc).astimezone(zone or configured_zone())
    current = local.hour * 60 + local.minute
    if start_m < end_m:
        return start_m <= current < end_m
    return current >= start_m or current < end_m


def sensors_from_registry(registry) -> list[dict[str, object]]:
    """Default watched sensors: registry nodes typed door or motion. Never hard-codes node ids."""
    nodes = getattr(registry, "nodes", None) or {}
    out: list[dict[str, object]] = []
    seen: set[tuple[int, str]] = set()
    for key, entry in nodes.items():
        kind = entry.get("type") if isinstance(entry, dict) else None
        if kind not in SENSOR_KINDS or is_inactive(registry, key):
            continue
        try:
            node = int(key)
        except (TypeError, ValueError):
            continue
        if not 0 <= node <= 255 or (node, kind) in seen:
            continue
        seen.add((node, kind))
        out.append({"node": node, "kind": kind})
    out.sort(key=lambda row: (int(row["node"]), str(row["kind"])))
    return out


def parse_sensors(raw) -> list[dict[str, object]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, list):
        return []
    out: list[dict[str, object]] = []
    seen: set[tuple[int, str]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        node = item.get("node")
        if kind not in SENSOR_KINDS or type(node) is not int or not 0 <= node <= 255:
            continue
        if (node, kind) in seen:
            continue
        seen.add((node, kind))
        out.append({"node": node, "kind": kind})
    return out


def _person_presence(reports: list[tuple["str | None", "float | None"]], *, now: float, stale_s: int) -> str:
    fresh_away = False
    fresh_home = False
    for state, reported_at in reports:
        if state is None or reported_at is None:
            continue
        if now - reported_at > stale_s:
            continue
        if state == STATE_AWAY:
            fresh_away = True
        elif state == STATE_HOME:
            fresh_home = True
    if fresh_away:
        return STATE_AWAY
    if fresh_home:
        return STATE_HOME
    return PERSON_UNKNOWN


def occupancy_from_reports(
    reports: Iterable[tuple[str, str | None, float | None]], *, now: float, stale_s: int,
) -> dict:
    """Per-person occupancy. A person with no active enrolled device is omitted (not in the quorum).

    An empty quorum (nothing enrolled, or only long-silent devices) is unknown rather than empty:
    with nobody to report a return home, it must never auto-arm.
    """
    by_user: dict[str, list[tuple[str | None, float | None]]] = {}
    for username, state, reported_at in reports:
        by_user.setdefault(username, []).append((state, reported_at))
    members = [
        {"username": username, "presence": _person_presence(user_reports, now=now, stale_s=stale_s)}
        for username, user_reports in sorted(by_user.items())
    ]
    if not members:
        household = HOUSEHOLD_UNKNOWN
    elif any(member["presence"] == PERSON_UNKNOWN for member in members):
        household = HOUSEHOLD_UNKNOWN
    elif all(member["presence"] == STATE_AWAY for member in members):
        household = HOUSEHOLD_EMPTY
    else:
        household = HOUSEHOLD_OCCUPIED
    return {"members": members, "household": household}


def enroll_device(session, username: str, device_id: str, *, clock=None) -> None:
    """Register an hdt1 binding in the occupancy quorum before any report arrives."""
    if not isinstance(device_id, str) or not 1 <= len(device_id) <= 128 or "\x00" in device_id:
        raise ValueError("alarm_device_invalid")
    if session.get(User, username) is None:
        raise ValueError("alarm_user_invalid")
    row = session.get(AlarmPresence, device_id)
    if row is None:
        with changing_quorum(session, clock=clock):
            session.add(AlarmPresence(device_id=device_id, username=username, state=None, reported_at=None))
        return
    if row.username != username:
        raise ValueError("alarm_device_forbidden")


def drop_enrollment(session, device_id: str) -> bool:
    row = session.get(AlarmPresence, device_id)
    if row is not None:
        session.delete(row)
    return row is not None


def _drop_and_journal(session, row: AlarmPresence, now: float, *, by_phone: bool = False) -> None:
    """Drop an enrollment that the phone itself or a lost credential ended. A journal failure doesn't undo that."""
    device_id, username = row.device_id, row.username
    session.delete(row)
    with _optional_step(session, "alarm device removal not journalled"):
        store_sql.append_audit_in_session(
            session, actor=username if by_phone else "system", action=AUDIT_DEVICE_UNENROLLED, target=device_id,
            detail=username, result=UNENROLLED_WITHDRAWN if by_phone else UNENROLLED_REVOKED, ts=now,
        )


def replaced_code_wanted(headers) -> bool:
    """Whether the caller negotiated ``alarm_presence_replaced``; an invalid version reads as unversioned."""
    from .api_contract import CONTRACT_VERSION, PRESENCE_REPLACED_VERSION

    values = headers.getall("X-Hestia-Contract-Version", [])
    match = re.fullmatch(r"0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})", values[0]) if len(values) == 1 else None
    current = tuple(int(part) for part in CONTRACT_VERSION.split("."))
    return match is not None and PRESENCE_REPLACED_VERSION <= (0, int(match[1]), int(match[2])) <= current


def _begin_immediate_or_fail(session) -> None:
    """``BEGIN IMMEDIATE`` that raises ``OperationalError`` at once if another writer holds the lock."""
    timeout = session.scalar(text("PRAGMA busy_timeout"))
    session.execute(text("PRAGMA busy_timeout=0"))
    try:
        session.execute(text("BEGIN IMMEDIATE"))
    finally:
        session.execute(text(f"PRAGMA busy_timeout={timeout}"))  # the pool reuses this connection


def unenroll_device(session, device_id: str, *, clock=None, by_phone: bool = False) -> None:
    """End an enrollment along with its credential or scope, see :func:`_phone_drops_out`."""
    row = session.get(AlarmPresence, device_id)
    if row is not None:
        with changing_quorum(session, clock=clock) as armed:
            now = session.info[_CHANGING_QUORUM][1]
            username = row.username
            _drop_and_journal(session, row, now, by_phone=by_phone)
            with _optional_step(session, "alarm member hold not updated"):
                _phone_drops_out(
                    session, username, auto_armed=_auto_armed(armed, session.get(AlarmMode, 1)),
                    by_phone=by_phone, now=now, armed=bool(armed),
                )


def is_enrolled(session, device_id: str) -> bool:
    return session.get(AlarmPresence, device_id) is not None


def device_token_withdrawn(token) -> bool:
    """The credential behind an enrollment is gone or explicitly revoked (logout, rotation, revoke)."""
    return token is None or token.revoked_at is not None


def device_token_live(token, now: float) -> bool:
    """Whether the hdt1 credential behind an enrollment can still report: present, unrevoked, unexpired."""
    return (not device_token_withdrawn(token)
            and token.expires_at > now and token.hard_expires_at > now)


def device_inactive(row, token, now: float, silent_s: int) -> bool:
    """Whether the enrollment has been silent since its last report or issuance for at least ``silent_s``."""
    last = row.reported_at if row.reported_at is not None else token.created_at
    return now - last >= silent_s


def household_member_clause(phase: str):
    """Match enabled users eligible for the alarm household under the current policy."""
    clause = User.disabled.is_(False)
    if phase != authz.POLICY_PHASE_CUSTOM:
        clause &= User.role.in_(("admin", "operator"))
    if phase != authz.POLICY_PHASE_LEGACY:
        clause &= select(PermissionGrant.id).where(
            PermissionGrant.username == User.username,
            PermissionGrant.permission_id == PERMISSION_REPORT,
            PermissionGrant.target_owner.is_(None),
        ).exists()
    return clause


def _presence_enrollments(phase: str):
    return (
        select(AlarmPresence, BudgetReceiptDeviceToken)
        .join(User, User.username == AlarmPresence.username)
        .join(BudgetReceiptDeviceToken, BudgetReceiptDeviceToken.id == AlarmPresence.device_id)
        .where(household_member_clause(phase), BudgetReceiptDeviceToken.revoked_at.is_(None))
    )


def effective_armed(mode: str, household: str) -> bool:
    if mode == MODE_DISARMED:
        return False
    if mode == MODE_ARMED:
        return True
    return household == HOUSEHOLD_EMPTY


def household_presence(session, now: float) -> str:
    """Whole-household presence from stored phone reports, without writing or applying alarm mode/holds.

    - ``occupied``: at least one counted household member has a fresh ``home`` report.
    - ``empty``: at least one household member is counted, every counted member has a fresh ``away`` report,
      and no eligible uncounted member has an ``AlarmHouseholdMember`` row with ``left_out_by`` unset.
    - ``unknown``: otherwise (no counted members, an eligible non-left-out member who previously enrolled lacks
      a counted phone, or any counted member is unknown).
    """
    settings = session.get(AlarmSettings, 1)
    occ = AlarmEngine._evaluate_occupancy(session, now, settings, lambda _row: None)
    if any(member["presence"] == STATE_HOME for member in occ["members"]):
        return HOUSEHOLD_OCCUPIED
    counted = {member["username"] for member in occ["members"]}
    if not counted or not all(member["presence"] == STATE_AWAY for member in occ["members"]):
        return HOUSEHOLD_UNKNOWN
    phase = authz.require_supported_policy_phase(session)
    missing_member = session.scalar(
        select(User.username)
        .join(AlarmHouseholdMember, AlarmHouseholdMember.username == User.username)
        .where(
            household_member_clause(phase),
            AlarmHouseholdMember.left_out_by.is_(None),
            User.username.not_in(counted),
        )
        .limit(1)
    )
    return HOUSEHOLD_UNKNOWN if missing_member is not None else HOUSEHOLD_EMPTY


def auto_idle_reason(mode: str, occupancy: Mapping[str, object]) -> "str | None":
    """Why Auto mode cannot arm, or ``None``: another mode, or the household is known to be home or away."""
    if mode != MODE_AUTO or occupancy["household"] != HOUSEHOLD_UNKNOWN:
        return None
    return IDLE_MEMBER_NOT_COUNTED if occupancy["member_blocks"] else occupancy["unknown_reason"]


def event_payload(
    row: AlarmEventRow,
    visible_users: "set[str | None] | None" = None,
    *,
    include_fire_at: bool = False,
) -> dict:
    payload = {
        "id": row.id,
        "node": row.node,
        "kind": row.kind,
        "occurred_at": row.occurred_at,
        "state": row.state,
        "acked_by": row.acked_by if visible_users is None or row.acked_by in visible_users else None,
        "acked_at": row.acked_at,
    }
    if include_fire_at:
        payload["fire_at"] = row.fire_at if row.state == EVENT_FIRED else None
    return payload


def credential_ends_at(token) -> float:
    """The earlier of the sliding limit (90 days without use) and the hard limit (180 days) (#555)."""
    return min(token.expires_at, token.hard_expires_at)


def credential_replaced(row: AlarmPresence, token, others) -> bool:
    """Whether a newer credential serves the same phone: the same member and name, and the old one is quiet since.
    Two phones can share a name, but then both report."""
    return any(
        other_row.username == row.username and other.device_name == token.device_name
        and other.created_at > token.created_at
        and (row.reported_at is None or row.reported_at < other.created_at)
        for other_row, other in others
    )


def device_payload(
    row: AlarmPresence, token, platform: "str | None", now: float, silent_s: int, *, replaced: bool = False,
) -> dict:
    ends_at = credential_ends_at(token)
    return {
        "device_id": row.device_id,
        "username": row.username,
        "device_name": token.device_name,
        "platform": platform,
        "state": row.state,
        "last_seen_at": row.reported_at,
        "enrolled_at": token.created_at,
        "silent": device_inactive(row, token, now, silent_s),
        "credential_ends_at": ends_at,
        "credential_ending": not replaced and ends_at - now <= max(CREDENTIAL_WARNING_DAYS) * 86400,
    }


def settings_payload(row: AlarmSettings, sensors: list[dict[str, object]]) -> dict:
    return {
        "entry_delay_s": row.entry_delay_s,
        "quiet_hours": {"start": format_hhmm(row.quiet_start), "end": format_hhmm(row.quiet_end)},
        "presence_stale_s": row.presence_stale_s,
        "enabled_sensors": sensors,
        "silent_device_threshold_s": row.silent_device_threshold_s,
    }


class _Observation(NamedTuple):
    wall_time: float
    monotonic_time: float
    order: int


def _uncounted_audit_id(session, username: str) -> "int | None":
    return session.scalar(
        select(func.max(Audit.id)).where(Audit.action == AUDIT_MEMBER_UNCOUNTED, Audit.target == username)
    )


class AlarmEngine:
    """Occupancy, arming, sensor triggers, debounce, entry delay, SSE, audit, notifier."""

    def __init__(
        self,
        *,
        sessions=None,
        event_bus=None,
        notifier: "AlarmNotifier | None" = None,
        audit: "Callable[..., object] | None" = None,
        registry=None,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], object] = asyncio.sleep,
        zone: "ZoneInfo | None" = None,
    ) -> None:
        self._sessions = sessions
        self.event_bus = event_bus
        self.notifier: AlarmNotifier = notifier or NoOpAlarmNotifier()
        self._record_fired_push = None
        self._audit = audit
        self.registry = registry
        self._clock = clock
        self._sleep = sleeper
        self._zone = zone
        self._pending: dict[str, asyncio.Task] = {}
        self._dispatch_tasks: set[asyncio.Task] = set()
        self._triggers: dict[tuple[int, str], tuple[deque[_Observation], asyncio.Task]] = {}
        self._last_effective: "bool | None" = None
        self._arming_revision = 0
        self._recovered = False
        self._evaluations: list[asyncio.Task] = []
        self._presence_locks: dict[str, tuple[asyncio.Lock, int]] = {}
        self._history_lock = threading.Lock()
        self._stopping = False
        self._start_workers()

    def _start_workers(self) -> None:
        self._trigger_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="hestia-alarm-trigger")
        self._completion_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hestia-alarm-completion")
        with self._history_lock:
            self._history_worker: ThreadPoolExecutor | None = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="hestia-presence-history",
            )
            self._history_queued = False
            self._history_missed = False

    def _run_history_settle(self, worker: ThreadPoolExecutor) -> None:
        with self._history_lock:
            if self._history_worker is worker:
                self._history_queued = False
        presence_history.settle(self._factory, self._clock)

    def _keep_history(self) -> None:
        """The alarm has committed something. It neither waits for the history nor fails with it."""
        with self._history_lock:
            worker = self._history_worker
            if worker is None:
                self._history_missed = True
                return
            if self._history_queued:
                return
            try:
                worker.submit(self._run_history_settle, worker)
            except Exception:
                log.exception("the presence history was not told")
                return
            self._history_queued = True

    def _factory(self):
        if self._sessions is not None:
            return self._sessions
        _, sessions = init_db()
        self._sessions = sessions
        return sessions

    def _zone_info(self) -> ZoneInfo:
        return self._zone if self._zone is not None else configured_zone()

    def _write_audit(self, actor: str, action: str, *, target=None, detail=None, result=None) -> None:
        if self._audit is None:
            return
        self._audit(actor, action, target=target, detail=detail, result=result)

    def _publish(self, event: dict) -> None:
        bus = self.event_bus
        if bus is not None:
            bus.publish(event)

    def load_settings(self, session, *, seed_registry: bool = True) -> tuple[AlarmSettings, list[dict[str, object]]]:
        row = session.get(AlarmSettings, 1)
        if row is None:
            row = AlarmSettings(
                id=1, entry_delay_s=DEFAULT_ENTRY_DELAY_S, quiet_start=DEFAULT_QUIET_START_MIN,
                quiet_end=DEFAULT_QUIET_END_MIN, presence_stale_s=DEFAULT_STALE_S, enabled_sensors=None,
                silent_device_threshold_s=DEFAULT_SILENT_DEVICE_S,
            )
            session.add(row)
            session.flush()
        sensors = parse_sensors(row.enabled_sensors)
        if seed_registry and row.enabled_sensors is None and self.registry is not None:
            sensors = sensors_from_registry(self.registry)
            if sensors and not any(
                is_inactive(self.registry, item["node"], include_pending=True) for item in sensors
            ):
                row.enabled_sensors = json.dumps(sensors)
        return row, sensors

    def load_mode(self, session) -> AlarmMode:
        row = session.get(AlarmMode, 1)
        if row is None:
            row = AlarmMode(id=1, mode=MODE_AUTO, set_by=None, set_at=0.0)
            session.add(row)
            session.flush()
        return row

    def occupancy(
        self, session, *, now: "float | None" = None, settings: "AlarmSettings | None" = None,
    ) -> dict:
        """Evaluate the current quorum and remove ineligible enrollments in the caller's transaction.

        This is the plain count. :func:`_apply_member_rule` adds the members who aren't counted."""
        if settings is None:
            settings, _sensors = self.load_settings(session, seed_registry=False)
        now = self._clock() if now is None else now
        dropped: list[AlarmPresence] = []
        occ = self._evaluate_occupancy(session, now, settings, dropped.append)
        for row in dropped:
            _drop_and_journal(session, row, now)
        return occ

    @staticmethod
    def _evaluate_occupancy(
        session, now: float, settings: "AlarmSettings | None", withdraw: Callable[[AlarmPresence], None],
    ) -> dict:
        """The quorum; ``withdraw`` is called for each ineligible, withdrawn or superseded enrollment
        (:meth:`occupancy` removes it, the read-only projection ignores it)."""
        if settings is None:
            stale_s, silent_s = DEFAULT_STALE_S, DEFAULT_SILENT_DEVICE_S
        else:
            stale_s, silent_s = settings.presence_stale_s, settings.silent_device_threshold_s
        phase = authz.require_supported_policy_phase(session)
        enrollments = []
        for row, eligible, token in session.execute(
            select(AlarmPresence, household_member_clause(phase), BudgetReceiptDeviceToken)
            .join(User, User.username == AlarmPresence.username)
            .outerjoin(BudgetReceiptDeviceToken, BudgetReceiptDeviceToken.id == AlarmPresence.device_id)
        ):
            if not eligible or device_token_withdrawn(token):
                withdraw(row)
            else:
                enrollments.append(
                    (row, token, device_token_live(token, now), device_inactive(row, token, now, silent_s))
                )
        # A live, non-dormant device supersedes its member's expired enrollments.
        live_users = {row.username for row, _token, live, dormant in enrollments if live and not dormant}
        if live_users:
            reason = IDLE_LOCATION_UNKNOWN
        elif any(live for _row, _token, live, _dormant in enrollments):
            reason = IDLE_SILENT_DEVICES
        else:
            reason = IDLE_NO_DEVICE  # none enrolled, or only expired credentials that can never report
        reports = []
        unheard = set()
        for row, token, live, dormant in enrollments:
            if not live and row.username in live_users:
                withdraw(row)
            elif not dormant:
                if not live or device_inactive(row, token, now, stale_s):
                    unheard.add(row.username)
                # An expired device cannot report a return home. Its last home still ages normally.
                state = row.state if live or row.state == STATE_HOME else None
                reports.append((row.username, state, row.reported_at))
        occ = occupancy_from_reports(reports, now=now, stale_s=stale_s)
        # Members whose phone went quiet, only for the notice: their report is stale, their credential has expired, or
        # it was issued ``presence_stale_s`` ago and they have never reported (#546).
        quiet = [member["username"] for member in occ["members"]
                 if member["presence"] == PERSON_UNKNOWN and member["username"] in unheard]
        return {**occ, "unknown_reason": reason, "quiet_members": quiet}

    @staticmethod
    def _arming_projection(session, now: float, *, settle: bool = False):
        settings = session.get(AlarmSettings, 1)
        mode_row = session.get(AlarmMode, 1)
        occ = AlarmEngine._evaluate_occupancy(session, now, settings, lambda _row: None)
        mode = MODE_AUTO if mode_row is None else mode_row.mode
        occ = _apply_member_rule(session, mode, occ, settle=settle)
        return effective_armed(mode, occ["household"]), occ, mode_row

    def household_presence(self) -> str:
        """Read-only whole-household presence for automations, independent of alarm mode, holds, and left-out."""
        if self._sessions is None and not self._recovered and not db_path().is_file():
            return HOUSEHOLD_UNKNOWN
        now = self._clock()
        try:
            with self._factory()() as session:
                session.execute(text("BEGIN"))
                try:
                    return household_presence(session, now)
                finally:
                    session.rollback()
        except Exception:
            log.warning("automation household presence unavailable", exc_info=True)
            return HOUSEHOLD_UNKNOWN

    def _arming(self, session, now: float):
        settings, _sensors = self.load_settings(session, seed_registry=False)
        mode_row = self.load_mode(session)
        occ = _apply_member_rule(
            session, mode_row.mode, self.occupancy(session, now=now, settings=settings), settle=True)
        return effective_armed(mode_row.mode, occ["household"]), occ, settings, mode_row

    def _settle(self, session, now: float):
        """:meth:`_arming` on the state the transaction leaves behind, with :meth:`_note_quorum` and
        :meth:`_note_members`."""
        armed, occ, settings, mode_row = self._arming(session, now)
        auto = mode_row.mode == MODE_AUTO
        self._note_quorum(session, now, occ, auto=auto)
        self._note_members(session, now, occ, auto=auto, armed=armed)
        return armed, occ, settings, mode_row

    def _note_quorum(self, session, now: float, occ: dict, *, auto: bool) -> None:
        """Tell the managers once when Auto goes idle because the last device that could report has left.

        What was noted last is stored, so neither an evaluation nor a restart repeats the notice, and an
        installation that never had a device gets none. The journal row and the notice still to be sent
        commit with that state, and the push goes out only after that. Outside Auto mode the departure is
        noted without a notice. A notice still to be sent is dropped when a device can report again or
        Auto mode ends.
        """
        present = occ["unknown_reason"] == IDLE_LOCATION_UNKNOWN
        if present or not auto:
            session.execute(delete(AppMeta).where(AppMeta.key == _NOTICE_KEY))
        noted = session.get(AppMeta, _QUORUM_KEY)
        if noted is None:
            if present:
                session.add(AppMeta(key=_QUORUM_KEY, value=_QUORUM_PRESENT))
            return
        if present == (noted.value == _QUORUM_PRESENT):
            return
        noted.value = _QUORUM_PRESENT if present else _QUORUM_EMPTY
        if present or not auto:
            return
        store_sql.append_audit_in_session(
            session, actor="system", action=AUDIT_AUTO_IDLE, detail=occ["unknown_reason"], ts=now,
        )
        self._queue_notice(session, PUSH_AUTO_IDLE)

    def _queue_notice(self, session, target: str, again: "str | None" = None) -> str:
        """Store a notice still to be sent, in place of an unsent one of the same kind, and send it after the commit.
        ``again`` is a dropped one whose situation is back: only the phones that don't have it get it."""
        if again is None:
            notice = uuid.uuid4().hex
        else:
            base, _, times = again.partition(".")
            notice = f"{base}.{int(times or 0) + 1}"
        session.merge(AppMeta(key=_NOTICE_KEYS[target], value=notice))

        def committed(session) -> None:
            if not session.in_nested_transaction():  # a savepoint may still be rolled back
                self._tell_auto_idle()

        orm_event.listen(session, "after_commit", committed)
        return notice

    def _note_members(self, session, now: float, occ: dict, *, auto: bool, armed: bool) -> None:
        """Tell the managers once when a member starts to block Auto, when that leaves an empty home unarmed, and
        when a phone that went quiet does (#525, #530). Only eligible members are in ``occ``.

        As in :meth:`_note_quorum`, what was noted is stored with the notices still to be sent, and outside Auto
        mode it is noted without a notice. Nothing here changes the arming, and a failure is logged and left to
        the next evaluation.
        """
        with _optional_step(session, "alarm member notices not noted"):
            can_report = occ["unknown_reason"] == IDLE_LOCATION_UNKNOWN
            blocked, dropped = self._note_blocked(session, now, occ, auto=auto, armed=armed)
            self._note_uncounted(
                session, now, occ, tell=can_report, auto=auto, armed=armed, blocked=blocked, dropped=dropped,
            )
            self._note_quiet_phones(session, occ, tell=can_report, idle=auto and not armed)

    def _note_blocked(
        self, session, now: float, occ: dict, *, auto: bool, armed: bool,
    ) -> "tuple[str | None, str | None]":
        """One notice each time a missing member leaves an empty home unarmed, whether Auto didn't arm or was armed
        until then. The block lasts until the alarm is armed again or a counted member is home. One that starts within
        BLOCKED_NOTICE_GAP_S of the last notice is told by the first evaluation after that time, if it still lasts. A
        clock that steps back to before the last notice ends the wait.

        Return the id of a notice queued now, and of one dropped before it reached anybody. Only that one doesn't
        count as told.
        """
        home = any(member["presence"] == STATE_HOME for member in occ["members"])
        row = session.get(AppMeta, _BLOCKED_NOTED_KEY)
        noted = (None, False, None) if row is None else json.loads(row.value)
        missing = _somebody_missing(occ)
        unsent = session.get(AppMeta, _NOTICE_KEYS[PUSH_AUTO_BLOCKED])
        dropped = None if unsent is None else unsent.value
        somebody_has_it = dropped is not None and self._reached_somebody(session, PUSH_AUTO_BLOCKED, dropped)
        if auto and missing and not home:
            if occ["member_blocks"]:
                return self._tell_block(session, now, *noted), None
            if dropped is None or somebody_has_it:
                return None, None
            # Nobody has it yet, and it isn't known any more whether everyone who is counted is away.
        if unsent is not None:
            session.delete(unsent)
        if row is not None:
            if armed or not missing:
                session.delete(row)
            elif home or dropped is not None:
                noted_at, told, earlier = noted
                row.value = json.dumps([noted_at, told and not home, dropped or earlier])
        return None, None if somebody_has_it else dropped

    def _tell_block(self, session, now: float, noted_at: "float | None", told: bool, dropped: "str | None"):
        """Queue the notice of a block that lasts, unless it has been told or must wait. Return its id."""
        if told and dropped is None:
            return None
        reached = dropped is not None and self._reached_somebody(session, PUSH_AUTO_BLOCKED, dropped)
        if dropped is not None and (told or not reached):  # the same block, or a notice that nobody has
            again = dropped
        elif noted_at is not None and 0 <= now - noted_at < BLOCKED_NOTICE_GAP_S:
            return None
        else:
            again = None
        noted = [noted_at if told and reached else now, True, None]
        session.merge(AppMeta(key=_BLOCKED_NOTED_KEY, value=json.dumps(noted)))
        return self._queue_notice(session, PUSH_AUTO_BLOCKED, again)

    @staticmethod
    def _reached_somebody(session, target: str, notice: str) -> bool:
        row = session.get(AppMeta, _PROGRESS_KEYS[target])
        if row is None:
            return False
        tried, _since, reached = json.loads(row.value)
        return bool(reached) and notice_base(tried) == notice_base(notice)

    def _note_uncounted(
        self, session, now: float, occ: dict, *, tell: bool, auto: bool, armed: bool = False,
        blocked: "str | None", dropped: "str | None",
    ) -> None:
        """Journal each member who drops out of the count, and note each one who starts to block.

        Two other notices win over this one, as they say more about the same event: ``blocked``, queued just now,
        and the idle notice, sent when no device can report (``tell`` is false then). If ``blocked`` is dropped
        unsent, or a device can report again, a member who still blocks gets a notice of their own. A member who
        ended their own reporting while unarmed waits :data:`MEMBER_MISSING_DELAY_S` unless armed meanwhile (#555).
        """
        row = session.get(AppMeta, _UNCOUNTED_KEY)
        before = {} if row is None else json.loads(row.value)
        delay_row = session.get(AppMeta, _MISSING_DELAY_KEY)
        delayed_before = {} if delay_row is None else json.loads(delay_row.value)
        delayed = dict(delayed_before)
        missing_now = {
            member["username"] for member in occ["uncounted_members"] if member["status"] == MEMBER_MISSING
        }
        for username in list(delayed):
            if username not in missing_now:
                del delayed[username]
        noted: dict[str, str | None] = {}
        new = []
        armed_delayed: set[str] = set()
        for member in occ["uncounted_members"]:
            username, status = member["username"], member["status"]
            if status == MEMBER_NEVER_COUNTED:
                continue
            if username not in before:
                store_sql.append_audit_in_session(
                    session, actor="system", action=AUDIT_MEMBER_UNCOUNTED, target=username, ts=now)
            notice = before.get(username)
            noted[username] = None if status != MEMBER_MISSING or notice == dropped else notice
            if status == MEMBER_MISSING and noted[username] is None:
                if username in delayed:
                    if not auto and not armed:
                        del delayed[username]
                    elif armed or blocked is not None or now >= delayed[username]:
                        if armed and not auto:
                            armed_delayed.add(username)
                        del delayed[username]
                    else:
                        if delayed[username] - now > MEMBER_MISSING_DELAY_S:
                            delayed[username] = now + MEMBER_MISSING_DELAY_S
                        continue
                new.append(username)
        unsent = session.get(AppMeta, _NOTICE_KEYS[PUSH_MEMBER_MISSING])
        current_unsent = None if unsent is None else unsent.value
        armed_notice_row = session.get(AppMeta, _MISSING_ARMED_NOTICE_KEY)
        armed_notice_before = None if armed_notice_row is None else armed_notice_row.value
        armed_members_row = session.get(AppMeta, _MISSING_ARMED_MEMBERS_KEY)
        armed_members_before = None if armed_members_row is None else json.loads(armed_members_row.value)
        prior_audit_ids: dict[str, int | None] = {}
        if current_unsent is not None and armed_members_before is not None and (
            armed_members_before[0] == current_unsent or armed_notice_before == armed_members_before[0]
        ):
            prior_audit_ids = dict(armed_members_before[1])
            prior_armed = {
                name for name, saved_id in prior_audit_ids.items()
                if noted.get(name) == current_unsent and _uncounted_audit_id(session, name) in (saved_id, None)
            }
        elif current_unsent is not None and armed_notice_before == current_unsent:
            prior_armed = {name for name, notice in noted.items() if notice == current_unsent}
        else:
            prior_armed = set()
        armed_missing = prior_armed | armed_delayed
        if not auto and not armed_delayed:
            noted.update(dict.fromkeys(new, ""))
        elif blocked is not None:
            noted.update(dict.fromkeys(new, blocked))
        elif new and tell:
            # It also tells of those whose notice is still unsent.
            waiting = [
                name for name, notice in noted.items()
                if current_unsent is not None and notice == current_unsent and (auto or name in armed_missing)
            ]
            current_unsent = self._queue_notice(session, PUSH_MEMBER_MISSING)
            noted.update(dict.fromkeys([*new, *waiting], current_unsent))
            unsent = session.get(AppMeta, _NOTICE_KEYS[PUSH_MEMBER_MISSING])
        keep_unsent = (
            current_unsent is not None
            and (auto or (armed and any(noted.get(name) == current_unsent for name in armed_missing)))
            and current_unsent in noted.values()
        )
        if unsent is not None and not keep_unsent:
            session.delete(unsent)
            current_unsent = None
        armed_after = sorted(
            [name, _uncounted_audit_id(session, name) or prior_audit_ids.get(name)]
            for name in armed_missing
            if current_unsent is not None and noted.get(name) == current_unsent
        )
        armed_notice_after = current_unsent if armed_after else None
        if armed_notice_after != armed_notice_before:
            if armed_notice_after is not None:
                session.merge(AppMeta(key=_MISSING_ARMED_NOTICE_KEY, value=armed_notice_after))
            else:
                session.delete(armed_notice_row)
        armed_members_after = [current_unsent, armed_after] if armed_after else None
        if armed_members_after != armed_members_before:
            if armed_members_after is not None:
                session.merge(AppMeta(key=_MISSING_ARMED_MEMBERS_KEY, value=json.dumps(armed_members_after)))
            else:
                session.delete(armed_members_row)
        if delayed != delayed_before:
            if delayed:
                session.merge(AppMeta(key=_MISSING_DELAY_KEY, value=json.dumps(delayed)))
            else:
                session.delete(delay_row)
        if noted != before:
            session.merge(AppMeta(key=_UNCOUNTED_KEY, value=json.dumps(noted)))

    def _note_quiet_phones(self, session, occ: dict, *, tell: bool, idle: bool) -> None:
        """One notice for each silence of a counted member's phone that keeps Auto from arming while nobody is known
        to be home, also if Auto hadn't armed and nobody is known to be away: the last phone that reported may be the
        one that died, and then no other phone can tell that the home is empty. The silence lasts until the member's
        presence is known again, whatever happens meanwhile. Phones that go quiet one after the other are told one by
        one, and together if one evaluation finds them. Nothing is told if the managers know that a missing member
        blocks Auto.

        A notice dropped unsent is stored again if it becomes true again during the same silence, for the phones that
        don't have it.
        """
        row = session.get(AppMeta, _STALE_NOTED_KEY)
        before = [{}, None] if row is None else json.loads(row.value)
        presence = {member["username"]: member["presence"] for member in occ["members"]}
        known = presence | {member["username"]: PERSON_UNKNOWN for member in occ["uncounted_members"]}
        told = {name: notice for name, notice in before[0].items() if known.get(name) == PERSON_UNKNOWN}
        idle = idle and STATE_HOME not in presence.values()
        quiet = set(occ["quiet_members"])
        dropped = before[1]
        unsent = session.get(AppMeta, _NOTICE_KEYS[PUSH_AUTO_STALE])
        if unsent is not None and not (idle and any(told.get(name) == unsent.value for name in quiet)):
            dropped = unsent.value
            session.delete(unsent)
            session.flush()
            unsent = None
        pending = dropped if unsent is None else unsent.value
        waiting = {name for name, notice in told.items() if notice == pending}
        new = quiet - told.keys()
        due = new if dropped is None else new | (waiting & quiet)
        if due and idle and tell and not self._block_told(session):
            notice = self._queue_notice(session, PUSH_AUTO_STALE, None if new else dropped)
            told.update(dict.fromkeys(sorted(new | waiting), notice))
            dropped = None
        if [told, dropped] != before:
            session.merge(AppMeta(key=_STALE_NOTED_KEY, value=json.dumps([told, dropped])))

    @staticmethod
    def _block_told(session) -> bool:
        """Whether the managers know that a missing member blocks Auto."""
        blocked = session.get(AppMeta, _BLOCKED_NOTED_KEY)
        if blocked is None:
            return False
        _noted_at, told, dropped = json.loads(blocked.value)
        return told and dropped is None

    def _tell_auto_idle(self) -> None:
        try:
            self.notifier.notify_auto_idle()
        except Exception:
            log.exception("alarm idle notice failed")

    def idle_notice(self, target: str = PUSH_AUTO_IDLE) -> "str | None":
        """The id of the notice of this kind still to be sent.

        It is kept until :meth:`idle_notice_sent`. So a crash in between can repeat a notice, rarely, but
        never loses one.
        """
        with self._factory()() as session:
            return session.scalar(select(AppMeta.value).where(AppMeta.key == _NOTICE_KEYS[target]))

    def idle_notice_sent(self, notice: str, target: str = PUSH_AUTO_IDLE) -> None:
        """Forget a notice that has reached somebody, and that no other phone still waits for."""
        with self._factory().begin() as session:
            deleted = session.execute(
                delete(AppMeta).where(AppMeta.key == _NOTICE_KEYS[target], AppMeta.value == notice)
            ).rowcount
            if target == PUSH_MEMBER_MISSING and deleted:
                session.execute(
                    delete(AppMeta).where(AppMeta.key.in_((_MISSING_ARMED_NOTICE_KEY, _MISSING_ARMED_MEMBERS_KEY)))
                )
            if target == PUSH_AUTO_STALE and deleted:
                noted_row = session.get(AppMeta, _STALE_NOTED_KEY)
                live = set(json.loads(noted_row.value)[0].values()) if noted_row is not None else set()
                reached_row = session.get(AppMeta, _STALE_REACHED_KEY)
                prior = set(json.loads(reached_row.value)) if reached_row is not None else set()
                kept = sorted((prior | {notice}) & live)
                if kept:
                    session.merge(AppMeta(key=_STALE_REACHED_KEY, value=json.dumps(kept)))
                elif reached_row is not None:
                    session.delete(reached_row)

    def notice_progress(self, target: str) -> "tuple[str, float | None, list[str], list[str]] | None":
        """What :meth:`store_notice_progress` stored last, perhaps for an older notice."""
        keys = _PROGRESS_KEYS[target], _ASKED_KEYS[target]
        with self._factory()() as session:  # both in one statement, so that they fit together
            rows = session.execute(select(AppMeta.key, AppMeta.value).where(AppMeta.key.in_(keys)))
            stored = {key: value for key, value in rows}
        if keys[0] not in stored:
            return None
        progress = json.loads(stored[keys[0]])
        notice, asked = json.loads(stored.get(keys[1], "[null, []]"))
        return *progress, asked if notice == progress[0] else []

    def store_notice_progress(self, target: str, notice: str, since: float | None, reached: Iterable[str],
                              asked: Iterable[str]) -> None:
        """Remember the phones that have the notice. A retry after a restart spares them, and a notice that is dropped
        counts as told if there is one. ``since`` is None while nobody gets alerts, and ``asked`` are the registrations
        that the last try went to: any other one is new."""
        with self._factory().begin() as session:
            session.merge(AppMeta(key=_PROGRESS_KEYS[target], value=json.dumps([notice, since, sorted(reached)])))
            session.merge(AppMeta(key=_ASKED_KEYS[target], value=json.dumps([notice, sorted(asked)])))

    def credential_warnings(self) -> list:
        """The warnings still to be sent that a phone must be paired again (#541)."""
        from . import credential_warnings

        return credential_warnings.due(self)

    def note_quorum(self, session, now: float) -> None:
        """Note a device that joined or left in someone else's transaction (a revoked credential, a disabled account).

        A failure is logged and left to the next evaluation.
        """
        if not self._recovered:
            return
        with _optional_step(session, "alarm quorum check failed"):
            self._settle(session, now)

        def committed(session) -> None:
            if not session.in_nested_transaction():
                self._keep_history()

        orm_event.listen(session, "after_commit", committed)

    def enroll(self, device_id: str, username: str) -> None:
        with self._factory().begin() as session:
            enroll_device(session, username, device_id, clock=self._clock)

    def unenroll(self, device_id: str) -> None:
        with self._factory().begin() as session:
            unenroll_device(session, device_id, clock=self._clock)

    def list_devices(self) -> dict:
        """Read enrollments, including silent devices, from one snapshot."""
        from .budget.device_token import _issued_mask

        now = self._clock()
        with self._factory().begin() as session:
            session.execute(text("BEGIN"))
            silent_s = session.scalar(select(AlarmSettings.silent_device_threshold_s)) or DEFAULT_SILENT_DEVICE_S
            phase = authz.require_supported_policy_phase(session)
            platform = (
                select(PushToken.platform)
                .where(PushToken.username == AlarmPresence.username,
                       PushToken.device_install_id == AlarmPresence.device_id, PushToken.revoked_at.is_(None))
                .order_by(PushToken.last_seen_at.desc(), PushToken.id.desc())
                .limit(1)
                .scalar_subquery()
            )
            rows = list(session.execute(
                _presence_enrollments(phase).add_columns(platform)
                .order_by(AlarmPresence.username, AlarmPresence.device_id)
            ))
            reporting = [
                (row, token) for row, token, _platform_name in rows
                if device_token_live(token, now) and PERMISSION_REPORT in _issued_mask(token)
            ]
            devices = [
                device_payload(
                    row, token, platform_name, now, silent_s,
                    replaced=credential_replaced(row, token, reporting),
                )
                for row, token, platform_name in rows
            ]
        return {"devices": devices, "silent_device_threshold_s": silent_s}

    def list_own_devices(self, username: str) -> dict:
        """Read one member's own enrolled presence devices: name, counted flag, and end date only (#555)."""
        from .budget.device_token import _issued_mask

        now = self._clock()
        with self._factory().begin() as session:
            session.execute(text("BEGIN"))
            silent_s = session.scalar(select(AlarmSettings.silent_device_threshold_s)) or DEFAULT_SILENT_DEVICE_S
            phase = authz.require_supported_policy_phase(session)
            rows = list(session.execute(
                _presence_enrollments(phase).where(AlarmPresence.username == username)
                .order_by(AlarmPresence.device_id)
            ))
            reporting = [
                (row, token) for row, token in rows
                if device_token_live(token, now) and PERMISSION_REPORT in _issued_mask(token)
            ]
            devices = []
            for row, token in rows:
                ends_at = credential_ends_at(token)
                live = device_token_live(token, now) and PERMISSION_REPORT in _issued_mask(token)
                devices.append({
                    "device_name": token.device_name,
                    "counted": live and not device_inactive(row, token, now, silent_s),
                    "credential_ends_at": ends_at,
                    "credential_ending": (
                        not credential_replaced(row, token, reporting)
                        and ends_at - now <= max(CREDENTIAL_WARNING_DAYS) * 86400
                    ),
                })
        return {"own_only": True, "devices": devices}

    def remove_device(
        self, device_id: str, actor: str, check: "Callable[[object], None] | None" = None,
    ) -> dict:
        """Manager unenroll: drop the device from the quorum and withdraw its presence scope.

        The credential keeps any budget scope; a presence-only credential is revoked. The device can only
        rejoin through a fresh opt-in exchange, never by rotating the narrowed credential.

        ``check`` runs first in the write transaction, so a caller whose access was revoked since
        ingress is refused before anything changes.
        """
        from .budget.device_token import _issued_mask, update_issued_permissions

        with self._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            if check is not None:
                check(session)
            now = self._clock()
            phase = authz.require_supported_policy_phase(session)
            enrollment = session.execute(
                _presence_enrollments(phase).where(AlarmPresence.device_id == device_id)
            ).one_or_none()
            if enrollment is None:
                raise KeyError("alarm_device_missing")
            row, token = enrollment
            # Read without dropping anything, so that this device leaves once, with its own cause.
            armed_before, _occ, mode_row = self._arming_projection(session, now, settle=True)
            username = row.username
            store_sql.append_audit_in_session(
                session, actor=actor, action=AUDIT_DEVICE_UNENROLLED, target=device_id, detail=username,
                result=UNENROLLED_REMOVED, ts=now,
            )
            remaining = _issued_mask(token) - {PERMISSION_REPORT}
            session.delete(row)
            session.flush()
            if token.issued_permissions is not None and remaining:
                update_issued_permissions(session, token, remaining)
            elif token.issued_permissions is not None:
                token.revoked_at = now
            session.flush()
            _phone_drops_out(session, username, auto_armed=_auto_armed(armed_before, mode_row),
                             by_phone=False, now=now)
            armed, _occ, _settings, _mode = self._settle(session, now)
            _note_armed_at(session, self._clock, before=armed_before, armed=armed)
            cancelled = self._cancel_pending_locked(session, armed=armed_before and armed)
        self._finish_arming_change(armed_before, armed, cancelled, actor)
        self._keep_history()
        return {"device_id": device_id, "username": username, "effective_armed": armed}

    def leave_member_out(
        self, username: str, left_out: bool, actor: str, check: "Callable[[object], None] | None" = None,
    ) -> dict:
        """A manager confirms that Auto may arm without a member who dropped out of the count, or takes that back.

        Taken back, a member who was held is held again, unless that hold has ended since. Anyone else is missing
        and blocks at once, also when Auto has armed without them in the meantime.
        Repeating a choice changes nothing. ``check`` runs first in the write transaction, as in ``remove_device``.
        """
        with self._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            if check is not None:
                check(session)
            now = self._clock()
            # Settled, so that a drop nobody noted yet is journalled before the choice about it.
            armed_before, occ, _settings, _mode = self._settle(session, now)
            if any(member["username"] == username for member in occ["members"]):
                raise ValueError("alarm_member_counted")
            status = next((item["status"] for item in occ["uncounted_members"] if item["username"] == username), None)
            if status is None:
                raise KeyError("alarm_member_missing")
            if status == MEMBER_NEVER_COUNTED:
                raise ValueError("alarm_member_never_counted")
            if left_out != (status == MEMBER_LEFT_OUT):
                row = session.get(AlarmHouseholdMember, username)
                row.left_out_by, row.left_out_at = (actor, now) if left_out else (None, None)
                store_sql.append_audit_in_session(
                    session, actor=actor, action=AUDIT_MEMBER_LEFT_OUT if left_out else AUDIT_MEMBER_RESTORED,
                    target=username, ts=now,
                )
            armed, _occ, _settings, _mode = self._settle(session, now)
            _note_armed_at(session, self._clock, before=armed_before, armed=armed)
            cancelled = self._cancel_pending_locked(session, armed=armed_before and armed)
        self._finish_arming_change(armed_before, armed, cancelled, actor)
        return {"username": username, "left_out": left_out, "effective_armed": armed}

    async def withdraw_presence_async(self, device_id: str, username: str) -> dict:
        """:meth:`withdraw_presence`, tried again for a moment while another short write holds the lock."""
        for _ in range(_WITHDRAW_RETRIES):
            try:
                return self.withdraw_presence(device_id, username)
            except OperationalError as error:
                if not _is_sqlite_contention(error):
                    raise
            await asyncio.sleep(_PRESENCE_WRITE_RETRY_S)
        return self.withdraw_presence(device_id, username)

    def withdraw_presence(self, device_id: str, username: str) -> dict:
        """A device gives up its own presence reporting (#483). It keeps its token while any budget scope is left.

        The bound token is checked again under the write lock, so a report or rotation that commits first is
        seen here, and one that commits later finds neither the enrollment nor the scope. A device with no
        reporting left changes nothing for the alarm, which is then not evaluated.

        Any device token may call this, so it never waits for the write lock: that would hold up the alarm timers.
        """
        from .budget.device_token import live_scope, update_issued_permissions

        with self._factory().begin() as session:
            _begin_immediate_or_fail(session)
            verify_bound_credential(session)
            now = self._clock()
            token = session.get(BudgetReceiptDeviceToken, device_id)
            issued, live = live_scope(session, token)
            remaining = live - {PERMISSION_REPORT}
            withdrawn = PERMISSION_REPORT in issued or is_enrolled(session, device_id)
            if withdrawn:
                armed_before, _occ, mode_row = self._arming_projection(session, now, settle=True)  # as in remove_device
                store_sql.append_audit_in_session(
                    session, actor=username, action=AUDIT_DEVICE_UNENROLLED, target=device_id, detail=username,
                    result=UNENROLLED_WITHDRAWN, ts=now,
                )
                # Dropped here, so that the quorum is settled once, below, and not also by its watcher.
                drop_enrollment(session, device_id)
                session.flush()
            update_issued_permissions(session, token, remaining)
            if not remaining:
                token.revoked_at = now
            if withdrawn:
                session.flush()
                _phone_drops_out(session, username, auto_armed=_auto_armed(armed_before, mode_row),
                                 by_phone=True, now=now, armed=bool(armed_before))
                armed, _occ, _settings, _mode = self._settle(session, now)
                _note_armed_at(session, self._clock, before=armed_before, armed=armed)
                cancelled = self._cancel_pending_locked(session, armed=armed_before and armed)
        if withdrawn:
            self._finish_arming_change(armed_before, armed, cancelled, username)
            self._keep_history()
        return {"withdrawn": withdrawn, "token_revoked": not remaining, "issued_permissions": sorted(remaining)}

    def status(self) -> dict:
        """Settle what time has changed, then :meth:`status_projection`. It may wait for the write lock."""
        armed, cancelled = self._record_evaluation()
        self._note_effective(armed, "system")
        self._dispatch_cancellations(cancelled, "system")
        return self.status_projection()

    def _record_evaluation(self) -> tuple[bool, list[dict]]:
        with self._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            now = self._clock()
            self._prune_events(session, now)
            armed, _occ, _settings, _mode = self._settle(session, now)
            return armed, self._cancel_pending_locked(session, armed=armed)

    def status_projection(self, check: "Callable[[object], None] | None" = None) -> dict:
        """The :meth:`status` payload from one read snapshot, without any side effect.

        ``check`` runs first in the same snapshot (the MCP connector re-checks its token and
        ``alarm.view`` there). Nothing is written and nothing is dispatched: events past retention
        are skipped instead of pruned, withdrawn or superseded enrollments are left out of the
        quorum instead of removed, and a pending event while effectively unarmed reads as
        cancelled instead of being cancelled (:meth:`status` does those writes)."""
        now = self._clock()
        with self._factory()() as session:
            session.execute(text("BEGIN"))
            try:
                if check is not None:
                    check(session)
                armed, occ, mode_row = self._arming_projection(session, now)
                mode = MODE_AUTO if mode_row is None else mode_row.mode
                last = self._last_event(session, now)
                event = None if last is None else event_payload(last)
                if event is not None and not armed and event["state"] == EVENT_PENDING:
                    event["state"] = EVENT_CANCELLED
                return {
                    "mode": mode,
                    "mode_set_by": None if mode_row is None else mode_row.set_by,
                    "mode_set_at": 0.0 if mode_row is None else mode_row.set_at,
                    "effective_armed": armed,
                    "household": occ["household"],
                    "members": occ["members"],
                    "last_event": event,
                    "auto_idle_reason": auto_idle_reason(mode, occ),
                    "uncounted_members": occ["uncounted_members"],
                }
            finally:
                session.rollback()

    @staticmethod
    def _last_event(session, now: float) -> "AlarmEventRow | None":
        return session.scalar(
            select(AlarmEventRow).where(AlarmEventRow.occurred_at >= now - EVENT_RETENTION_S)
            .order_by(AlarmEventRow.occurred_at.desc(), AlarmEventRow.id.desc()).limit(1)
        )

    def _journal_users(self, session, actor: "str | None", now: float) -> "set[str | None] | None":
        """A member can see their own name and the names already shared in the status."""
        if actor is None or manager_permitted(session, actor, PERMISSION_VIEW):
            return None
        _armed, occ, mode = self._arming_projection(session, now)
        last = self._last_event(session, now)
        return {actor, None if mode is None else mode.set_by, None if last is None else last.acked_by,
                *(member["username"] for member in occ["members"])}

    def set_mode(self, mode: str, actor: str, check: "Callable[[object], None] | None" = None) -> dict:
        """Set the mode. ``check`` runs first in the write transaction, as in ``remove_device``.

        Only a change ends the holds and the memory of an arming. Choosing Auto while it is on must not switch the
        alarm off in an empty home."""
        if mode not in MODES:
            raise ValueError("alarm_mode_invalid")
        with self._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            if check is not None:
                check(session)
            now = self._clock()
            armed_before, occ, _settings, row = self._arming(session, now)
            previous = row.mode
            # A departure under another mode is not news to the manager who picks Auto now.
            self._note_quorum(session, now, occ, auto=previous == mode == MODE_AUTO)
            if previous != MODE_AUTO:  # the same goes for a member who dropped out under it
                self._note_members(session, now, occ, auto=False, armed=armed_before)
            if mode != previous:
                _end_holds(session)
            row.mode = mode
            row.set_by = actor
            row.set_at = now
            armed, occ, _settings, _mode = self._arming(session, now)
            # Auto may have been chosen with everyone away and a member missing.
            self._note_members(session, now, occ, auto=mode == MODE_AUTO, armed=armed)
            _note_armed_at(session, self._clock, before=armed_before, armed=armed)
            cancelled = self._cancel_pending_locked(session, armed=armed_before and armed)
        action = {MODE_ARMED: "alarm_armed", MODE_DISARMED: "alarm_disarmed", MODE_AUTO: "alarm_auto"}[mode]
        self._write_audit(actor, action, detail=previous, result=mode)
        self._finish_arming_change(armed_before, armed, cancelled, actor)
        return {"mode": mode, "effective_armed": armed, "household": occ["household"]}

    @asynccontextmanager
    async def _presence_slot(self, device_id: str) -> AsyncIterator[None]:
        lock, users = self._presence_locks.get(device_id, (None, 0))
        if lock is None:
            lock = asyncio.Lock()
        self._presence_locks[device_id] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            _, users = self._presence_locks[device_id]
            if users == 1:
                del self._presence_locks[device_id]
            else:
                self._presence_locks[device_id] = (lock, users - 1)

    async def report_presence_async(self, device_id: str, username: str, state: str) -> dict:
        """Keep reports from a device in order while retrying brief SQLite contention."""
        async with self._presence_slot(device_id):
            if self._stopping:
                raise OSError("alarm engine is stopping")
            retries = 0
            while True:
                try:
                    return self.report_presence(device_id, username, state)
                except OperationalError as error:
                    if not _is_sqlite_contention(error) or retries == _PRESENCE_WRITE_RETRIES:
                        raise
                    retries += 1
                    await asyncio.sleep(_PRESENCE_WRITE_RETRY_S)
                    if self._stopping:
                        raise

    def report_presence(self, device_id: str, username: str, state: str) -> dict:
        if state not in {STATE_HOME, STATE_AWAY}:
            raise ValueError("alarm_presence_invalid")
        if not isinstance(device_id, str) or not 1 <= len(device_id) <= 128 or "\x00" in device_id:
            raise ValueError("alarm_device_invalid")
        with self._factory().begin() as session:
            _begin_immediate_or_fail(session)
            now = self._clock()
            if session.get(User, username) is None:
                raise ValueError("alarm_user_invalid")
            row = session.get(AlarmPresence, device_id)
            if row is None:
                # A phone replaced under 0.99.0 is told so (#476); a replaced id never enrolls again.
                token = session.get(BudgetReceiptDeviceToken, device_id)
                raise ValueError(PRESENCE_REPLACED if token is not None and token.presence_replaced_at is not None
                                 else "alarm_device_forbidden")
            if row.username != username:
                raise ValueError("alarm_device_forbidden")
            armed_before, _occ, _settings, _mode = self._arming(session, now)
            # Evaluation drops ineligible or withdrawn enrollments; a long-silent device with a live
            # token stays enrolled, so its report brings it back into the quorum.
            token = session.get(BudgetReceiptDeviceToken, device_id) if is_enrolled(session, device_id) else None
            enrolled = device_token_live(token, now)
            if enrolled:
                verify_request_binding(session, token.owner, PERMISSION_REPORT)
                row.state = state
                row.reported_at = now
                with _optional_step(session, "alarm presence history rollback marker not cleared", include_exc=False):
                    presence_history.clear_rollback_ignore(session, username, device_id)
                _phone_reports(session, username)
            # A silence that this report ends is not noted: the notice would be untrue by the time it is read.
            # The daily evaluation notes one that lasts.
            armed, _occ, _settings, _mode = self._settle(session, now)
            if enrolled:
                _note_armed_at(session, self._clock, before=armed_before, armed=armed)
                cancelled = self._cancel_pending_locked(session, armed=armed_before and armed)
        if not enrolled:
            raise ValueError("alarm_device_forbidden")
        self._finish_arming_change(armed_before, armed, cancelled, username)
        self._keep_history()
        return {"device_id": device_id, "state": state, "reported_at": now, "effective_armed": armed}

    def get_settings(self) -> dict:
        with self._factory().begin() as session:
            row, sensors = self.load_settings(session)
            return settings_payload(row, sensors)

    def uses_sensor(self, node: int) -> bool:
        """Whether the alarm watches this node. The write lock makes a settings change in progress finish first."""
        with self._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            _row, sensors = self.load_settings(session)
            return any(item["node"] == node for item in sensors)

    def put_settings(self, body: dict, actor: str, check: "Callable[[object], None] | None" = None) -> dict:
        with self._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            if check is not None:
                check(session)
            now = self._clock()
            armed_before, _occ, _settings, _mode = self._arming(session, now)
            row, sensors = self.load_settings(session)
            if "entry_delay_s" in body:
                delay = body["entry_delay_s"]
                if type(delay) is not int or isinstance(delay, bool) or not 0 <= delay <= 600:
                    raise ValueError("alarm_settings_invalid")
                row.entry_delay_s = delay
            quiet = body.get("quiet_hours")
            if quiet is not None:
                if not isinstance(quiet, dict):
                    raise ValueError("alarm_settings_invalid")
                start = quiet.get("start")
                end = quiet.get("end")
                start_m = row.quiet_start if start is None else parse_hhmm(start)
                end_m = row.quiet_end if end is None else parse_hhmm(end)
                if start_m is None or end_m is None:
                    raise ValueError("alarm_settings_invalid")
                row.quiet_start, row.quiet_end = start_m, end_m
            if "presence_stale_s" in body:
                stale = body["presence_stale_s"]
                if type(stale) is not int or isinstance(stale, bool) or not 60 <= stale <= 604800:
                    raise ValueError("alarm_settings_invalid")
                row.presence_stale_s = stale
            if "silent_device_threshold_s" in body:
                silent = body["silent_device_threshold_s"]
                if type(silent) is not int or not MIN_SILENT_DEVICE_S <= silent <= MAX_SILENT_DEVICE_S:
                    raise ValueError("alarm_settings_invalid")
                row.silent_device_threshold_s = silent
            if "enabled_sensors" in body:
                parsed = parse_sensors(body["enabled_sensors"])
                if not isinstance(body["enabled_sensors"], list) or len(parsed) != len(body["enabled_sensors"]):
                    raise ValueError("alarm_settings_invalid")
                # The other direction is _control_inactive_set: a sensor in use can't become inactive.
                persisted = () if row.enabled_sensors is None else sensors
                if any(
                    item not in persisted and is_inactive(self.registry, item["node"], include_pending=True)
                    for item in parsed
                ):
                    raise ValueError("alarm_sensor_inactive")
                sensors = parsed
                row.enabled_sensors = json.dumps(sensors)
            payload = settings_payload(row, sensors)
            armed, _occ, _settings, _mode = self._settle(session, now)
            _note_armed_at(session, self._clock, before=armed_before, armed=armed)
            cancelled = self._cancel_pending_locked(session, armed=armed_before and armed)
        self._write_audit(actor, "alarm_settings", result="ok")
        self._finish_arming_change(armed_before, armed, cancelled, actor)
        return payload

    def list_events(
        self,
        *,
        limit: int = 50,
        cursor: "str | None" = None,
        actor: "str | None" = None,
        include_fire_at: bool = False,
    ) -> dict:
        if not 1 <= limit <= 100:
            raise ValueError("alarm_page_invalid")
        parsed_cursor = None
        if cursor:
            stamp, sep, event_id = cursor.partition(":")
            if not sep:
                raise ValueError("alarm_page_invalid")
            try:
                parsed_cursor = (float(stamp), event_id)
            except ValueError as exc:
                raise ValueError("alarm_page_invalid") from exc
        now = self._clock()
        cutoff = now - EVENT_RETENTION_S
        with self._factory()() as session:
            session.execute(text("BEGIN"))
            try:
                has_expired = session.scalar(select(1).where(AlarmEventRow.occurred_at < cutoff).limit(1)) is not None
            finally:
                session.rollback()
        if has_expired:
            with self._factory()() as prune_session:
                try:
                    _begin_immediate_or_fail(prune_session)
                    self._prune_events(prune_session, now)
                    prune_session.commit()
                except OperationalError as err:
                    prune_session.rollback()
                    if not _is_sqlite_contention(err):
                        raise
        with self._factory()() as session:
            session.execute(text("BEGIN"))
            try:
                query = select(AlarmEventRow).where(AlarmEventRow.occurred_at >= cutoff).order_by(
                    AlarmEventRow.occurred_at.desc(), AlarmEventRow.id.desc(),
                )
                if parsed_cursor is not None:
                    occurred, event_id = parsed_cursor
                    query = query.where(
                        (AlarmEventRow.occurred_at < occurred)
                        | ((AlarmEventRow.occurred_at == occurred) & (AlarmEventRow.id < event_id))
                    )
                rows = session.execute(query.limit(limit + 1)).scalars().all()
                page, extra = rows[:limit], rows[limit:]
                next_cursor = None
                if extra and page:
                    last = page[-1]
                    next_cursor = f"{last.occurred_at}:{last.id}"
                visible_users = self._journal_users(session, actor, now)
                events = [event_payload(row, visible_users, include_fire_at=include_fire_at) for row in page]
            finally:
                session.rollback()
        return {"events": events, "next_cursor": next_cursor}

    def ack_event(self, event_id: str, actor: str, check: "Callable[[object], None] | None" = None) -> dict:
        """Acknowledge a fired event, with its audit row in the same transaction; safe in a worker thread.

        ``check`` runs first in that transaction, as in ``remove_device``.
        """
        from .store_sql import append_audit_in_session

        with self._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            if check is not None:
                check(session)
            now = self._clock()
            row = session.get(AlarmEventRow, event_id)
            if row is None or row.occurred_at < now - EVENT_RETENTION_S:
                raise KeyError("alarm_event_missing")
            if row.state != EVENT_FIRED:
                raise ValueError("alarm_event_not_fired")
            if row.acked_at is None:
                row.acked_by = actor
                row.acked_at = now
            append_audit_in_session(session, actor=actor, action="alarm_acked", target=event_id, ts=now)
            visible_users = self._journal_users(session, actor, now) if check is not None else None
            return event_payload(row, visible_users)

    def ack_events_through(self, through: str, actor: str, check: Callable[[object], None]) -> int:
        """Acknowledge retained fires through the given event in history order, with one audit row."""
        with self._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            check(session)
            now = self._clock()
            cutoff = now - EVENT_RETENTION_S
            boundary = session.get(AlarmEventRow, through)
            if boundary is None or boundary.occurred_at < cutoff:
                raise KeyError("alarm_event_missing")
            if boundary.state != EVENT_FIRED:
                raise ValueError("alarm_event_not_fired")
            # An undated fire is eligible only when it is the one the caller chose.
            through_fire = AlarmEventRow.id == through
            if boundary.fire_at is not None:
                through_fire = through_fire | (AlarmEventRow.fire_at <= boundary.fire_at)
            count = session.execute(
                update(AlarmEventRow).where(
                    AlarmEventRow.state == EVENT_FIRED,
                    AlarmEventRow.acked_at.is_(None),
                    AlarmEventRow.occurred_at >= cutoff,
                    (AlarmEventRow.occurred_at < boundary.occurred_at)
                    | ((AlarmEventRow.occurred_at == boundary.occurred_at) & (AlarmEventRow.id <= through)),
                    through_fire,
                ).values(acked_at=now, acked_by=actor)
            ).rowcount
            if count:
                store_sql.append_audit_in_session(
                    session, actor=actor, action="alarm_acked", target=through, detail=str(count), ts=now,
                )
            return count

    @staticmethod
    def _trigger_kind(fields: Mapping[str, object]) -> "str | None":
        if fields.get("door") == "open":
            return KIND_DOOR
        if fields.get("motion") is True:
            return KIND_MOTION
        return None

    def handle_state(self, node: int, fields: Mapping[str, object]) -> "str | None":
        kind = self._trigger_kind(fields)
        return None if kind is None else self.consider_trigger(node, kind)

    def _observe_trigger(self) -> _Observation:
        order = _next_order()
        return _Observation(self._clock(), _monotonic(), order)

    def queue_state(self, node: int, fields: Mapping[str, object]) -> "asyncio.Task | None":
        kind = self._trigger_kind(fields)
        if kind is None or self._stopping:
            return None
        observation = self._observe_trigger()
        key = (node, kind)
        waiting = self._triggers.get(key)
        if waiting is not None:
            observations, task = waiting
            self._expire_observations(node, kind, observations, observation.monotonic_time)
            observations.append(observation)
            return task
        observations = deque([observation])
        task = self._start_dispatch(self._dispatch_triggers(key, observations))
        self._triggers[key] = (observations, task)
        return task

    def _start_dispatch(self, dispatch) -> asyncio.Task:
        task = asyncio.create_task(dispatch)
        self._dispatch_tasks.add(task)
        task.add_done_callback(self._dispatch_tasks.discard)
        return task

    @staticmethod
    def _expire_observations(node, kind, observations, now):
        while observations and observations[0].monotonic_time + TRIGGER_MAX_AGE_S <= now:
            observations.popleft()
            log.error("alarm observation expired for node %s (%s)", node, kind)

    async def _dispatch_triggers(self, key: tuple[int, str], observations: deque[_Observation]) -> None:
        node, kind = key
        batch = deque()
        try:
            while not self._stopping:
                self._expire_observations(node, kind, observations, _monotonic())
                if not observations:
                    return
                batch = observations.copy()
                observations.clear()
                revision = self._arming_revision
                try:
                    try:
                        result = await self._write_in_worker(self._trigger_workers, self._record_triggers,
                                                             node, kind, batch)
                    except OperationalError:
                        observations.extendleft(reversed(batch))
                        batch = deque()
                        if not self._stopping:
                            log.warning("alarm database busy, trying again")
                            await asyncio.sleep(WRITE_RETRY_S)
                        continue
                    if result is None:
                        return
                    batch = deque()
                    recorded, armed, cancelled = result
                    self._dispatch_cancellations(cancelled, "system")
                    for event_id, deadline in recorded:
                        self._dispatch_recorded_trigger(node, kind, event_id, deadline)
                    await self._note_worker_effective(revision, armed)
                except Exception:
                    log.exception("alarm trigger failed")
        finally:
            del self._triggers[key]
            if self._stopping:
                for _ in range(len(batch) + len(observations)):
                    log.error("alarm observation lost at shutdown for node %s (%s)", node, kind)

    async def _write_in_worker(self, executor, write, *args):
        def write_if_running():
            # A queued job may reach its worker after shutdown has started.
            if not self._stopping:
                return write(*args)
            return None

        return await asyncio.get_running_loop().run_in_executor(executor, write_if_running)

    async def _persist_completion(self, event_id: str):
        return await retry_busy_write(
            lambda attempt: self._write_in_worker(
                self._completion_worker, self._record_completion, event_id, EVENT_FIRED, attempt,
            ),
            stopping=lambda: self._stopping,
        )

    def _current_armed(self) -> bool:
        return self.status_projection()["effective_armed"]

    def consider_trigger(self, node: int, kind: str) -> "str | None":
        observations = deque([self._observe_trigger()])
        recorded, armed, cancelled = self._record_triggers(node, kind, observations)
        self._note_effective(armed, "system")
        self._dispatch_cancellations(cancelled, "system")
        if not recorded:
            return None
        [(event_id, deadline)] = recorded
        self._dispatch_recorded_trigger(node, kind, event_id, deadline)
        return event_id

    def _record_triggers(self, node: int, kind: str, observations: deque[_Observation]):
        recorded = []
        with self._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            now = self._clock()
            armed, _occ, _settings, _mode = self._settle(session, now)
            cancelled = self._cancel_pending_locked(session, armed=armed)
            settings, sensors = self.load_settings(session)
            self._expire_observations(node, kind, observations, _monotonic())
            if not armed or not any(item["node"] == node and item["kind"] == kind for item in sensors):
                return recorded, armed, cancelled
            armed_at = _armed_at(session, now, clear_future=True)
            epoch = session.scalar(select(AppMeta.value).where(AppMeta.key == _ARMING_ORDER_KEY))
            order = _arming_order(epoch)
            if order is None:
                epoch = None
            arming_order = order[1] if order is not None and order[0] == _timeline else None
            self._prune_events(session, now)
            timing = case((func.json_valid(AppMeta.value), AppMeta.value))
            live_timeline = func.json_extract(timing, "$[0]") == _timeline
            live_time = func.json_extract(timing, "$[1]")
            same_epoch = AppMeta.key.is_not(None) & func.json_extract(timing, "$[2]").is_(epoch)
            recent_event = select(AlarmEventRow.id).outerjoin(
                AppMeta, AppMeta.key == _EVENT_TIMING_PREFIX + AlarmEventRow.id,
            ).where(
                AlarmEventRow.node == node, AlarmEventRow.kind == kind,
                AlarmEventRow.state.in_((EVENT_PENDING, EVENT_FIRED)),
            ).limit(1)
            for observed_at, observed_mono, observed_order in sorted(observations, key=lambda item: item.order):
                if arming_order is not None and observed_order < arming_order:
                    continue
                if kind == KIND_MOTION and in_quiet_hours(
                    observed_at, settings.quiet_start, settings.quiet_end, zone=self._zone_info(),
                ):
                    continue
                recent = (same_epoch & live_timeline
                          & (live_time > observed_mono - DEBOUNCE_S)
                          & (live_time < observed_mono + DEBOUNCE_S))
                # Use wall time for observations from another process.
                historical = same_epoch & ~live_timeline
                if epoch is None:
                    legacy = AppMeta.key.is_(None)
                    if armed_at is not None:
                        legacy &= AlarmEventRow.occurred_at >= armed_at
                    historical |= legacy
                recent |= (historical
                           & (AlarmEventRow.occurred_at > observed_at - DEBOUNCE_S)
                           & (AlarmEventRow.occurred_at < observed_at + DEBOUNCE_S))
                if session.scalar(recent_event.where(recent)) is not None:
                    continue
                event_id = uuid.uuid4().hex
                fire_at = observed_at + settings.entry_delay_s
                session.add(AlarmEventRow(
                    id=event_id, node=node, kind=kind, occurred_at=observed_at, state=EVENT_PENDING, fire_at=fire_at,
                ))
                session.add(AppMeta(key=_EVENT_TIMING_PREFIX + event_id,
                                    value=json.dumps([_timeline, observed_mono, epoch])))
                recorded.append((event_id, observed_mono + settings.entry_delay_s))
        return recorded, armed, cancelled

    def _dispatch_recorded_trigger(self, node, kind, event_id, deadline) -> None:
        self._write_audit("system", "alarm_pending", target=str(node), detail=kind)
        self._schedule_fire(event_id, deadline)

    def _schedule_fire(self, event_id: str, deadline: float) -> None:
        if self._stopping:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._complete(event_id, EVENT_FIRED)
            return
        task = loop.create_task(self._finish_after_delay(event_id, deadline))
        self._pending[event_id] = task
        task.add_done_callback(lambda _done, eid=event_id: self._pending.pop(eid, None))

    async def _finish_after_delay(self, event_id: str, deadline: float) -> None:
        delay = deadline - _monotonic()
        if delay > 0:
            await self._sleep(delay)
        # A committed completion must be announced even if its timer is cancelled.
        task = self._start_dispatch(self._complete_in_worker(event_id))
        await asyncio.shield(task)

    async def _complete_in_worker(self, event_id: str) -> None:
        try:
            self._announce(await self._persist_completion(event_id))
        except Exception:  # the event stays pending, and the next start completes it
            log.exception("alarm completion failed")

    def _complete(self, event_id: str, state: str) -> None:
        self._announce(self._record_completion(event_id, state))

    def _record_completion(self, event_id: str, state: str, attempt: int = 1) -> "dict | None":
        record_push = self._record_fired_push
        if record_push is None:
            return self._commit_completion(event_id, state, None)
        # Reserve the last two attempts for the smaller transaction, always trying both writes first.
        if attempt <= max(1, WRITE_ATTEMPTS - 2):
            try:
                return self._commit_completion(event_id, state, record_push)
            except Exception as exc:
                if _is_sqlite_contention(exc):
                    raise
        payload = self._commit_completion(event_id, state, None)
        if payload and payload["state"] == EVENT_FIRED:
            log.error("Alarm %s fired without storing its push obligation", event_id)
        return payload

    def _commit_completion(self, event_id, state, record_push):
        with self._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            row = session.get(AlarmEventRow, event_id)
            if row is None or row.state != EVENT_PENDING:
                return None
            now = self._clock()
            armed, _occ, _settings, _mode = self._settle(session, now)
            if state == EVENT_FIRED and (not armed or self._before_arming(session, row, now)):
                state = EVENT_CANCELLED
            row.state = state
            # While pending, fire_at is the timer deadline. A completed fire records when it happened.
            if state == EVENT_FIRED:
                row.fire_at = now
                if record_push is not None:
                    record_push(session, event_id, now)
            return event_payload(row)

    @staticmethod
    def _before_arming(session, row, now: float) -> bool:
        timing = session.get(AppMeta, _EVENT_TIMING_PREFIX + row.id)
        items = _meta_array(timing.value if timing is not None else None, 3)
        if items is not None:
            timeline, observed_mono, observed_epoch = items
            if (isinstance(timeline, str) and type(observed_mono) in (int, float)
                    and -math.inf < observed_mono < math.inf):
                observed_order = _arming_order(observed_epoch)
                if observed_epoch is None or observed_order is not None:
                    epoch = session.scalar(select(AppMeta.value).where(AppMeta.key == _ARMING_ORDER_KEY))
                    order = _arming_order(epoch)
                    return order is not None and observed_order != order
        armed_at = _armed_at(session, now)
        return armed_at is not None and row.occurred_at < armed_at

    def _announce(self, payload: "dict | None") -> None:
        if payload is None:
            return
        fired = payload["state"] == EVENT_FIRED
        action = "alarm_triggered" if fired else "alarm_cancelled"
        self._write_audit("system", action, target=str(payload["node"]), detail=payload["kind"])
        if fired:
            try:
                self._publish({
                    "type": "alarm",
                    "id": payload["id"],
                    "kind": payload["kind"],
                    "node": payload["node"],
                    "ts": payload["occurred_at"],
                    "state": EVENT_FIRED,
                })
            except Exception:
                log.exception("alarm live event publish failed")
            self.notifier.notify_fired(payload)

    def recover(self) -> None:
        if self._sessions is None and not os.access(db_path().parent, os.W_OK):
            return
        due: list[str] = []
        later: list[tuple[str, float]] = []
        with self._factory().begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            now = self._clock()
            monotonic_now = _monotonic()
            self._prune_events(session, now)
            armed, _occ, settings, _mode = self._settle(session, now)
            pending = session.execute(
                select(AlarmEventRow).where(AlarmEventRow.state == EVENT_PENDING)
            ).scalars().all()
            for row in pending:
                if not armed:
                    row.state = EVENT_CANCELLED
                    continue
                fire_at = row.fire_at
                if fire_at is None or fire_at <= now:
                    due.append(row.id)
                else:
                    # The persisted wall-clock deadline supplies the remaining delay after a restart.
                    later.append((row.id, monotonic_now + min(fire_at - now, settings.entry_delay_s)))
        self._last_effective = armed
        self._arming_revision += 1
        self._recovered = True
        if self._stopping:
            self._start_workers()
            self._stopping = False
        self._ensure_evaluations()
        self._tell_auto_idle()  # a notice left unsent
        # Settle overdue events before startup enables other database writers.
        for event_id in due:
            try:
                self._complete(event_id, EVENT_FIRED)
            except Exception as exc:
                if not _is_sqlite_contention(exc):
                    raise
                # Retry a contended completion off the startup path.
                later.append((event_id, monotonic_now))
        for event_id, deadline in later:
            if event_id not in self._pending:
                self._schedule_fire(event_id, deadline)

    def _ensure_evaluations(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if not self._evaluations:
            self._evaluations = [loop.create_task(self._evaluate_every(EVALUATION_INTERVAL_S)),
                                 loop.create_task(self._evaluate_every(NOTICE_RETRY_INTERVAL_S, retell=True))]

    async def _evaluate_every(self, interval: float, *, retell: bool = False) -> None:
        """In a quiet house, the latest anyone notices a device that expired or fell silent."""
        while True:
            await asyncio.sleep(interval)
            await asyncio.shield(self._start_dispatch(self._evaluate(retell)))

    async def _evaluate(self, retell: bool) -> None:
        try:
            revision = self._arming_revision
            try:
                result = await retry_busy_write(
                    lambda _attempt: self._write_in_worker(self._trigger_workers, self._record_evaluation),
                    stopping=lambda: self._stopping,
                    warn=False,
                )
            except OperationalError as error:
                if not _is_sqlite_contention(error):
                    raise
                log.warning("alarm evaluation skipped, database busy")
                return
            if result is None:
                return
            armed, cancelled = result
            self._dispatch_cancellations(cancelled, "system")
            await self._note_worker_effective(revision, armed)
            if retell:
                self._tell_auto_idle()  # a notice that could not be sent
            else:
                self._keep_history()
        except Exception:
            log.exception("alarm evaluation failed")

    async def _note_worker_effective(self, revision: int, armed: bool) -> None:
        loop = asyncio.get_running_loop()
        while revision != self._arming_revision:
            # Another result can arrive while the arming refresh is in flight.
            revision = self._arming_revision
            armed = await loop.run_in_executor(self._trigger_workers, self._current_armed)
        self._note_effective(armed, "system")

    async def shutdown(self) -> None:
        self._stopping = True
        tasks = [*self._pending.values(), *self._evaluations]
        self._evaluations = []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, *self._dispatch_tasks, return_exceptions=True)
        self._pending.clear()
        self._trigger_workers.shutdown()
        self._completion_worker.shutdown()
        with self._history_lock:
            history_worker = self._history_worker
            self._history_worker = None
            self._history_queued = False
        if history_worker is not None:
            # At most one active + one coalesced trailing settle can exist; drain both so orderly
            # shutdown does not lose the last committed presence interval.
            history_worker.shutdown(wait=True)
        with self._history_lock:
            missed = self._history_missed
            self._history_missed = False
        if missed:
            presence_history.settle(self._factory, self._clock)

    def _cancel_pending_locked(self, session, *, armed: bool) -> list[dict]:
        if armed:
            return []
        rows = session.execute(select(AlarmEventRow).where(AlarmEventRow.state == EVENT_PENDING)).scalars().all()
        for row in rows:
            row.state = EVENT_CANCELLED
        return [event_payload(row) for row in rows]

    def _dispatch_cancellations(self, cancelled: list[dict], actor: str) -> None:
        for event in cancelled:
            task = self._pending.pop(event["id"], None)
            if task is not None:
                task.cancel()
            self._write_audit(actor, "alarm_cancelled", target=str(event["node"]), detail=event["kind"])

    def _finish_arming_change(self, before: bool, after: bool, cancelled: list[dict], actor: str) -> None:
        self._note_effective(before, actor)
        self._dispatch_cancellations(cancelled, actor)
        self._note_effective(after, actor)

    def _prune_events(self, session, now: float) -> None:
        expired = AlarmEventRow.occurred_at < now - EVENT_RETENTION_S
        expired_timing = select(_EVENT_TIMING_PREFIX + AlarmEventRow.id).where(expired)
        session.execute(delete(AppMeta).where(AppMeta.key.in_(expired_timing)))
        session.execute(delete(AlarmEventRow).where(expired))

    def _note_effective(self, armed: bool, actor: str) -> None:
        previous = self._last_effective
        self._last_effective = armed
        # A newer observation can agree with the cache and still supersede an older result.
        self._arming_revision += 1
        if previous == armed:
            return
        if previous is not None:
            self._write_audit(actor, "alarm_effective", detail="armed" if armed else "idle")
