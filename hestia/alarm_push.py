"""Persist alarm push registrations and deliver fired events and notices off the engine's path."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from hashlib import sha256
from itertools import batched

import aiohttp
from alembic.util import CommandError
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from . import alarm, push_providers, store_sql
from .alarm_api import attach_engine
from .db import AlarmEventRow, AppMeta, PushToken, init_db
from .proxy import _audit

log = logging.getLogger(__name__)

_CONCURRENCY = 8
_TIMEOUT_S = 10
_BACKOFFS = (1, 2)
_DRAIN_S = 3
_DRAIN_RETRY_S = 0.05
_REPLAY_MAX_AGE_S = 3600
_RETRY_S = 60
# A notice that hasn't reached everyone is retried at every reminder of the engine for this long, then once per this
# time.
_NOTICE_RETRY_S = 86400
_OWED_PREFIX = "alarm_push_owed:"
_FAILED = "failed"
_DISCOVER_OWED = object()
_ALL = object()
_monotonic = time.monotonic
_executor: ContextVar[ThreadPoolExecutor | None] = ContextVar("hestia_push_executor", default=None)


def register_token(username, registration, *, now=None, check=None) -> bool:
    """Refresh an install's registration or replace its previous token atomically.

    A token registered to someone else is refused, unless an iPhone's token, environment and install id all
    match: that is the same phone after a sign-out that never arrived, so its next person takes it over (#486).
    A late request from a sign-in that a newer one has followed on the phone is refused too.
    """
    moment = time.time() if now is None else now
    install = registration.device_install_id.lower()
    provider = registration.provider
    token, platform, environment = registration.token, "android", None
    if provider == "apns":
        token, platform, environment = token.lower(), "ios", registration.env
    engine, _ = init_db()
    with store_sql._immediate_transaction(engine) as session:
        if check is not None:
            check(session)
        if registration.registration_id is not None and _followed(session, username, provider, token, install,
                                                                  registration.registration_id):
            return False
        match = session.scalar(select(PushToken).where(
            PushToken.provider == provider, PushToken.token == token, PushToken.revoked_at.is_(None),
        ))
        if match is not None and match.username != username:
            if provider != "apns" or (match.env, match.device_install_id) != (environment, install):
                return False
            match.revoked_at = moment
            # Writes the revocation too, before the new row below needs the token.
            store_sql.append_audit_in_session(session, actor=username, action="alarm_push_takeover",
                                              target=match.username, ts=moment)
        elif match is not None:
            if match.device_install_id != install:
                return False
            if match.registration_id == registration.registration_id:
                match.last_seen_at = moment
                match.env = environment
                return True
            # Another sign-in gets its own row, below, so that the id of this one stays known to _followed.
        _revoke_install(session, username, install, moment, provider=provider)
        session.add(PushToken(username=username, platform=platform, provider=provider, token=token,
                              env=environment, device_install_id=install, last_seen_at=moment,
                              registration_id=registration.registration_id))
    return True


def _followed(session, username, provider, token, install, registration_id) -> bool:
    """Whether a newer sign-in has registered the token on the same phone, even if that one has ended since."""
    later = aliased(PushToken)
    return session.scalar(select(PushToken.id).join(later, and_(
        later.provider == PushToken.provider, later.token == PushToken.token,
        later.device_install_id == PushToken.device_install_id, later.id > PushToken.id,
        or_(later.username != PushToken.username, later.registration_id != PushToken.registration_id),
    )).where(
        PushToken.username == username, PushToken.provider == provider, PushToken.token == token,
        PushToken.device_install_id == install, PushToken.registration_id == registration_id,
    ).limit(1)) is not None


def _revoke_install(session, username, install, now, *, provider=None, registration_id=None) -> None:
    query = update(PushToken).where(PushToken.username == username, PushToken.device_install_id == install,
                                    PushToken.revoked_at.is_(None))
    if provider is not None:
        query = query.where(PushToken.provider == provider)
    if registration_id is not None:
        query = query.where(PushToken.registration_id == registration_id)
    session.execute(query.values(revoked_at=now))


def unregister_install(username, install, registration_id=None, *, check=None) -> None:
    """Revoke the install's registration, or only the one with ``registration_id``: a late call spares a newer one."""
    engine, _ = init_db()
    with store_sql._immediate_transaction(engine) as session:
        if check is not None:
            check(session)
        _revoke_install(session, username, install.lower(), time.time(), registration_id=registration_id)


@dataclass(frozen=True)
class Destination:
    id: int
    provider: str
    env: str | None
    token: str = field(repr=False)
    last_seen_at: float
    registration_id: str | None = field(repr=False)
    username: str = field(repr=False)
    device_install_id: str = field(repr=False)


def _destinations(providers, *where, managers_only=False, wanted=None) -> list[Destination]:
    permits = alarm.manager_permitted if managers_only else alarm.permitted
    criteria = (PushToken.revoked_at.is_(None), *where)
    if providers is not None:
        criteria = (PushToken.provider.in_(providers), *criteria)
    with store_sql.authorization_snapshot() as session:
        if wanted is not None and not wanted(session):
            return []
        rows = session.scalars(select(PushToken).where(*criteria).order_by(PushToken.id))
        allowed = {}
        destinations = []
        for row in rows:
            if row.username not in allowed:
                allowed[row.username] = permits(session, row.username, alarm.PERMISSION_VIEW)
            if allowed[row.username]:
                destinations.append(Destination(row.id, row.provider, row.env, row.token, row.last_seen_at,
                                                row.registration_id, row.username, row.device_install_id))
        return destinations


def _refreshed(destination, *, managers_only, wanted=None) -> Destination | None:
    """What the same person has registered on the same phone by now, or None if they get no alerts there any more.

    An app that has a newer registration id would drop an alert with the old one.
    """
    return next(iter(_destinations((destination.provider,), PushToken.username == destination.username,
                                   PushToken.device_install_id == destination.device_install_id,
                                   managers_only=managers_only, wanted=wanted)), None)


def _revoke_rejected(destinations) -> int:
    _, factory = init_db()
    revoked = 0
    with factory.begin() as session:
        for destination in destinations:
            # A response to an in-flight send cannot revoke a newer registration for the same token.
            result = session.execute(update(PushToken).where(
                PushToken.id == destination.id, PushToken.last_seen_at == destination.last_seen_at,
                PushToken.registration_id.is_not_distinct_from(destination.registration_id),
                PushToken.revoked_at.is_(None),
            ).values(revoked_at=time.time()))
            revoked += result.rowcount
    return revoked


def _registration_key(provider, username, install, registration_id) -> str:
    # Token rotation creates a new database row for the same sign-in.
    return sha256(json.dumps((provider, username, install, registration_id)).encode()).hexdigest()


def _destination_key(destination) -> str:
    return _registration_key(destination.provider, destination.username,
                             destination.device_install_id, destination.registration_id)


def _phone_key(destination) -> str:
    """The same person on the same phone. A notice isn't repeated there because they signed in again."""
    return _registration_key(destination.provider, destination.username, destination.device_install_id, None)


def _row_key(destination) -> str:
    """This very registration: a new sign-in or a new token has another key."""
    return sha256(json.dumps((destination.id, destination.token)).encode()).hexdigest()


@dataclass
class _NoticeTry:
    notice: str
    since: float | None = None  # when the first day of tries began, or None while nobody gets alerts
    noted: bool = False  # the journal has a row about it
    stored: bool = True  # False while the newest progress is only in memory, because a write failed
    asked: set[str] = field(default_factory=set)  # the registrations that the last try went to
    reached: set[str] = field(default_factory=set)
    tried: float | None = None  # the last attempt of this process, on the monotonic clock
    day_ends: float = 0.0  # the first day lasts at least until then on the monotonic clock: the other one can jump
    storing: asyncio.Lock = field(default_factory=asyncio.Lock)

    def due(self, now: float) -> bool:
        return (self.since is None or self.tried is None or now - self.since < _NOTICE_RETRY_S
                or _monotonic() - self.tried >= _NOTICE_RETRY_S)


def _owed_ids(sessions) -> list[str]:
    with sessions() as session:
        keys = session.scalars(select(AppMeta.key).where(AppMeta.key.startswith(_OWED_PREFIX, autoescape=True)))
        return [key.removeprefix(_OWED_PREFIX) for key in keys]


def _parse_owed(value):
    data = json.loads(value)
    if not isinstance(data, list) or len(data) != 2:
        raise ValueError
    fired_at, registrations = data
    if type(fired_at) not in (int, float) or not math.isfinite(fired_at) or fired_at < 0:
        raise ValueError
    if not isinstance(registrations, dict) or not all(
        re.fullmatch("[0-9a-f]{64}", key) and type(flag) is int and flag == 1
        for key, flag in registrations.items()
    ):
        raise ValueError
    return fired_at, set(registrations)


def _drop_reason(event, clock, fired_at=None) -> str | None:
    if event is None or event.state != alarm.EVENT_FIRED:
        return "event missing"
    if event.acked_at is not None:
        return "event acknowledged"
    if fired_at is None:
        fired_at = event.occurred_at if event.fire_at is None else event.fire_at
    if clock() - fired_at >= _REPLAY_MAX_AGE_S:
        return "event expired"
    return None


def _event_wanted(event_id, clock, fired_at, session) -> bool:
    return _drop_reason(session.get(AlarmEventRow, event_id), clock, fired_at) is None


def _idle_notice_wanted(engine, notice, target, session) -> bool:
    if isinstance(engine, alarm.AlarmEngine):
        return session.scalar(select(AppMeta.value).where(AppMeta.key == alarm._NOTICE_KEYS[target])) == notice
    return engine.idle_notice(target, session) == notice


def _prune_seen(seen: dict[str, float], now: float) -> None:
    cutoff = now - _REPLAY_MAX_AGE_S
    for event_id in [key for key, seen_at in seen.items() if seen_at <= cutoff]:
        del seen[event_id]


def _replay_registrations(sessions, event_id, clock, remaining=None):
    """Return ``(owed, fired_at, has_row, reason)`` for a startup replay or retry."""
    with sessions() as session:
        value = session.scalar(select(AppMeta.value).where(AppMeta.key == _OWED_PREFIX + event_id))
        if value is None:
            if not remaining:
                return None, None, False, None
            reason = _drop_reason(session.get(AlarmEventRow, event_id), clock)
            if reason is not None:
                return None, None, False, reason
            return (_ALL if remaining is _ALL else set(remaining)), None, False, None
        try:
            fired_at, registrations = _parse_owed(value)
        except (ValueError, TypeError, OverflowError, RecursionError):
            return None, None, True, "malformed row"
        reason = _drop_reason(session.get(AlarmEventRow, event_id), clock, fired_at)
        if reason is not None:
            return None, None, True, reason
        return registrations, fired_at, True, None


def _write_progress(sessions, event_id, registration) -> None:
    key = AppMeta.key == _OWED_PREFIX + event_id
    if registration is None:
        statement = delete(AppMeta).where(key)
    else:
        value = AppMeta.value
        if isinstance(registration, tuple):
            previous, replacement = registration
            path = f'$[1]."{previous}"'
            # Move only an outstanding key so a retried write cannot restore settled progress.
            key = and_(key, func.json_type(value, path).is_not(None))
            value = func.json_set(value, f'$[1]."{replacement}"', 1)
        else:
            path = f'$[1]."{registration}"'
        statement = update(AppMeta).where(key).values(value=func.json_remove(value, path))
    with sessions() as session, session.get_bind().connect() as connection:
        timeout = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
        # A progress write still running when the drain ends releases its connection promptly.
        connection.exec_driver_sql("PRAGMA busy_timeout=250")
        try:
            connection.execute(statement)
            connection.commit()
        finally:
            connection.rollback()
            connection.exec_driver_sql(f"PRAGMA busy_timeout={timeout}")


def _write_repeated(pending, registration) -> bool:
    """Whether a pending write already has the effect of this row delete or key removal."""
    for write in reversed(pending):
        if write == registration:
            return True
        if isinstance(write, tuple) and write[1] == registration:
            return False  # The move recreates the key, so it must be removed again.
    return False


class PushAlarmNotifier:
    def __init__(self, providers, audit, *, sleep=asyncio.sleep, clock=time.time, sessions=None):
        self.providers = providers
        self.audit = audit
        self._sleep = sleep
        self._clock = clock
        self._sessions = sessions
        self._loop = asyncio.get_running_loop()
        # The queues hold only event ids and pending keys. A burst cannot discard an alert.
        self._events = asyncio.Queue()
        self._replays = asyncio.Queue()
        self._retry = {}
        self._progress = asyncio.Queue()
        self._progress_pending: dict[str, deque[str | tuple[str, str] | None]] = {}
        self._progress_retry: dict[str, None] = {}
        self._pending_moves: dict[str, Counter[str]] = {}
        self._idle = asyncio.Event()
        self._notice_tries: dict[str, _NoticeTry] = {}
        self._notice_errors: set[str] = set()  # the kinds whose last attempt ended in a journalled error
        self._draining = asyncio.Event()
        self._drain_deadline: float | None = None
        self._discover_owed = False
        self._seen: dict[str, float] | None = None
        self._seen_lock = threading.Lock()

    def defer_owed_discovery(self) -> None:
        with self._seen_lock:
            self._seen = {}
        self._discover_owed = True

    def _note_live(self, event_id, seen_at=None) -> None:
        with self._seen_lock:
            seen = self._seen
            if seen is not None:
                now = self._clock()
                seen.setdefault(event_id, now if seen_at is None else seen_at)
                _prune_seen(seen, now)

    def record_fired(self, session, event_id, fired_at) -> None:
        self._note_live(event_id, fired_at)
        rows = session.execute(select(PushToken.provider, PushToken.username,
                                      PushToken.device_install_id, PushToken.registration_id).where(
            PushToken.revoked_at.is_(None), PushToken.provider.in_(self.providers),
        ))
        allowed = {}
        pending = {}
        for provider, username, install, registration_id in rows:
            if username not in allowed:
                allowed[username] = alarm.permitted(session, username, alarm.PERMISSION_VIEW)
            if allowed[username]:
                pending[_registration_key(provider, username, install, registration_id)] = 1
        if pending:
            session.add(AppMeta(key=_OWED_PREFIX + event_id, value=json.dumps((fired_at, pending))))

    def notify_fired(self, event) -> None:
        event_id = event["id"]
        self._note_live(event_id)
        try:
            on_owner_loop = asyncio.get_running_loop() is self._loop
        except RuntimeError:
            on_owner_loop = False
        if on_owner_loop:
            self._enqueue(event_id)
        else:
            self._loop.call_soon_threadsafe(self._enqueue, event_id)

    def _enqueue(self, event_id) -> None:
        self._events.put_nowait((event_id, _ALL))

    def notify_auto_idle(self) -> None:
        self._loop.call_soon_threadsafe(self._idle.set)

    async def _run(self, fn, *args, **kwargs):
        executor = _executor.get()
        if executor is None:
            return await asyncio.to_thread(fn, *args, **kwargs)
        return await self._loop.run_in_executor(executor, partial(fn, *args, **kwargs))

    async def run(self) -> None:
        await self._dispatch(self._events, self.providers)

    async def run_replays(self, providers) -> None:
        # Replays and retries get their own thread pool so slow DB work never stalls live alarms.
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hestia-push-replay")
        token = _executor.set(executor)
        try:
            await self._dispatch(self._replays, providers)
        finally:
            _executor.reset(token)
            executor.shutdown(wait=False, cancel_futures=True)

    async def retry_every_minute(self, sleep=asyncio.sleep) -> None:
        while True:
            await sleep(_RETRY_S)
            self._requeue_progress()
            if self._discover_owed:
                self._discover_owed = False
                self._replays.put_nowait((_DISCOVER_OWED, None))
            for item in self._retry.items():
                self._replays.put_nowait(item)
            self._retry.clear()

    async def _discover(self) -> None:
        try:
            owed = await self._run(_owed_ids, self._sessions)
        except (OSError, SQLAlchemyError, CommandError) as exc:
            with self._seen_lock:
                _prune_seen(self._seen, self._clock())
            self._discover_owed = True
            log.warning("Owed alarm pushes could not be loaded (%s)", type(exc).__name__)
            return
        with self._seen_lock:
            seen = self._seen
            self._seen = None
        for event_id in owed:
            if event_id not in seen:
                self._replays.put_nowait((event_id, None))

    async def _dispatch(self, queue, providers) -> None:
        while True:
            event_id, remaining = await queue.get()
            if event_id is _DISCOVER_OWED:
                try:
                    await self._discover()
                finally:
                    queue.task_done()
                continue
            fallback = [remaining, remaining == set()]
            try:
                await self._deliver_fired(event_id, providers, queue is self._replays, remaining, fallback)
            except Exception as exc:
                pending, keep_empty = fallback
                if pending != set() or keep_empty:
                    self._retry[event_id] = pending
                log.error("Alarm push dispatch failed (%s)", type(exc).__name__)
                self.audit(event_id, dispatch_errors=1)
            finally:
                queue.task_done()

    async def _deliver_fired(self, event_id, providers, replay, remaining, retry_state) -> None:
        owed = _ALL
        fired_at = None
        has_row = True
        if replay:
            owed, fired_at, has_row, reason = await self._run(
                _replay_registrations, self._sessions, event_id, self._clock, remaining,
            )
            if owed is None:
                if reason is not None:
                    log.warning("Dropping owed alarm push (%s)", reason)
                    self.audit(event_id, dropped=1)
                    if has_row:
                        self._queue_delivery_progress(event_id, None)
                return
        deferred = False
        pending = None
        if owed is _ALL:
            destinations = await self._run(_destinations, tuple(providers))
        else:
            entitled = await self._run(_destinations, None)
            entitled_keys = {_destination_key(destination) for destination in entitled}
            if has_row:
                # The outstanding key is still needed by a queued or retained move.
                for key in owed.difference(entitled_keys, self._pending_moves.get(event_id, ())):
                    self._queue_delivery_progress(event_id, key)
            deferred = any(
                destination.provider not in providers and _destination_key(destination) in owed
                for destination in entitled
            )
            pending = remaining if isinstance(remaining, set) else owed
            destinations = [
                destination for destination in entitled
                if destination.provider in providers and _destination_key(destination) in pending
            ]
        # Track every registration not yet reported settled so a dispatch error never re-queues delivered ones.
        unsent = {_destination_key(destination) for destination in destinations}
        retry_state[:] = [unsent, deferred]
        wanted = None
        if self._sessions is not None:
            wanted = partial(_event_wanted, event_id, self._clock, fired_at)
        try:
            if destinations or not replay:
                await self._deliver(
                    event_id, push_providers.ACTIVITY, providers, wanted,
                    destinations=destinations, pending=pending, unsent=unsent, record_progress=has_row,
                )
        finally:
            if not unsent and has_row and not deferred:
                self._queue_delivery_progress(event_id, None)
        if unsent:
            self._retry[event_id] = unsent
        elif deferred:
            self._retry[event_id] = set()

    def _queue_delivery_progress(self, event_id, registration) -> None:
        if isinstance(registration, tuple):
            self._pending_moves.setdefault(event_id, Counter())[registration[0]] += 1
        pending = self._progress_pending.setdefault(event_id, deque())
        # A non-empty backlog means the event is already queued, in flight or retained.
        first = not pending
        # Every move is counted above, so only deletes and removals can be skipped.
        if isinstance(registration, tuple) or not _write_repeated(pending, registration):
            pending.append(registration)
        if first or (registration is None and event_id in self._progress_retry):
            self._progress_retry.pop(event_id, None)
            self._progress.put_nowait(event_id)

    def _requeue_progress(self) -> None:
        for event_id in self._progress_retry:
            self._progress.put_nowait(event_id)
        self._progress_retry.clear()

    async def _wait_progress_retry(self, attempt: int) -> bool:
        deadline = self._drain_deadline
        if deadline is None:
            if attempt >= alarm.WRITE_ATTEMPTS:
                return False
            alarm.log.warning("alarm database busy, trying again")
            try:
                async with asyncio.timeout(alarm.WRITE_RETRY_S):
                    await self._draining.wait()
            except TimeoutError:
                return True
            return self._drain_deadline > _monotonic()
        remaining = deadline - _monotonic()
        if remaining <= 0:
            return False
        alarm.log.warning("alarm database busy, trying again")
        await asyncio.sleep(min(alarm.WRITE_RETRY_S, _DRAIN_RETRY_S, remaining / 2))
        return True

    async def _store_progress(self, executor, event_id, registration) -> bool:
        try:
            await alarm.retry_busy_write(
                lambda _attempt: self._loop.run_in_executor(
                    executor, _write_progress, self._sessions, event_id, registration,
                ),
                wait=self._wait_progress_retry,
            )
        except Exception as exc:
            log.warning("Alarm push progress not stored for %s (%s)", event_id, type(exc).__name__)
            return False
        return True

    async def run_progress(self) -> None:
        # A writer waiting on SQLite cannot take a thread needed to look up live recipients.
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hestia-push-progress")
        try:
            while True:
                event_id = await self._progress.get()
                try:
                    pending = self._progress_pending[event_id]
                    # Keep the head in place while SQLite retries so new writes can only follow it.
                    head = pending[0]
                    # A delete supersedes the whole backlog once it succeeds, so it goes first.
                    registration = None if None in pending else head
                    stored = await self._store_progress(executor, event_id, registration)
                    if (not stored and head is not None and None in pending
                            and (self._drain_deadline is None or self._drain_deadline > _monotonic())):
                        # Try the other one: the head if the delete failed, or a delete queued during the head write.
                        registration = head if registration is None else None
                        stored = await self._store_progress(executor, event_id, registration)
                    if not stored:
                        self._progress_retry[event_id] = None
                    elif registration is None:
                        del self._progress_pending[event_id]
                        self._pending_moves.pop(event_id, None)
                    else:
                        pending.popleft()
                        if isinstance(registration, tuple):
                            sources = self._pending_moves[event_id]
                            source = registration[0]
                            sources[source] -= 1
                            if sources[source] == 0:
                                del sources[source]
                            if not sources:
                                del self._pending_moves[event_id]
                        if pending:
                            self._progress.put_nowait(event_id)
                        else:
                            del self._progress_pending[event_id]
                finally:
                    self._progress.task_done()
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    async def drain(self) -> None:
        self._drain_deadline = _monotonic() + _DRAIN_S
        self._draining.set()
        self._requeue_progress()
        try:
            async with asyncio.timeout(_DRAIN_S):
                await self._events.join()
                await self._replays.join()
                self._requeue_progress()
                await self._progress.join()
        except TimeoutError:
            log.info("Alarm push drain timed out")

    async def run_idle(self, engine, providers) -> None:
        """Send the engine's notices. Apart from :meth:`run`, and with other ``providers``, so that a fired
        alarm never waits for one."""
        while True:
            await self._idle.wait()
            self._idle.clear()
            await self._send_notices(engine, providers)
            await self._guard(alarm.PUSH_CREDENTIAL_ENDING, self._send_warnings(engine, providers))

    async def _send_notices(self, engine, providers) -> None:
        for alert in push_providers.NOTICES:
            await self._send_notice(engine, alert, providers)

    async def _send_notice(self, engine, alert, providers) -> None:
        await self._guard(alert.kind, self._send_stored_notice(engine, alert, providers))

    async def _guard(self, kind, sending, key=None) -> None:
        """Await ``sending``. A failure stops nothing else, and is journalled once until a try succeeds."""
        key = key or kind
        try:
            await sending
        except Exception as exc:
            log.error("Alarm push dispatch failed (%s)", type(exc).__name__)
            if key not in self._notice_errors:
                self._notice_errors.add(key)
                self.audit(kind, dispatch_errors=1)
        else:
            self._notice_errors.discard(key)

    async def _send_stored_notice(self, engine, alert, providers) -> None:
        notice = await asyncio.to_thread(engine.idle_notice, alert.kind)
        if notice is not None:
            await self._try_notice(engine, alert, providers, notice)

    async def _send_warnings(self, engine, providers) -> None:
        warnings = await asyncio.to_thread(engine.credential_warnings)
        # Keep nothing of a phone that is gone, or that needs no warning any more.
        kept = {
            *alarm._NOTICE_KEYS,
            *(warning.device_id for warning in warnings),
            *(f"{warning.device_id}.managers" for warning in warnings),
        }
        self._notice_tries = {key: state for key, state in self._notice_tries.items() if key in kept}
        self._notice_errors &= kept
        for warning in warnings:
            if self._idle.is_set():  # a notice came up meanwhile: a slow warning must not hold it up
                self._idle.clear()
                await self._send_notices(engine, providers)
            await self._guard(alarm.PUSH_CREDENTIAL_ENDING, self._send_warning(warning, providers), warning.device_id)

    async def _send_warning(self, warning, providers) -> None:
        """Tell the member whose phone it is, or else the managers. A silent phone whose silence wasn't told goes
        straight to managers, and an unreached final-stage warning goes to managers too after a day (#555)."""
        own = (PushToken.username == warning.username,)
        has_managers = bool(await self._run(_destinations, tuple(providers), managers_only=True))
        if warning.force_managers and has_managers:
            manager_key = f"{warning.device_id}.managers"
            manager_warning = replace(warning, to_managers=True)
            delivered = await self._try_notice(
                manager_warning, push_providers.MEMBER_CREDENTIAL_ENDING, providers,
                manager_warning.notice, key=manager_key,
            )
            if delivered:
                return
            manager_state = self._notice_tries[manager_key]
            # Mirror member_unreached: fall back to the member's own phones after a day without reaching a manager (#720).
            managers_unreached = (
                not manager_state.reached
                and manager_state.since is not None
                and self._clock() - manager_state.since >= _NOTICE_RETRY_S
            )
            if not managers_unreached:
                return
        own_destinations = await self._run(_destinations, tuple(providers), *own)
        if own_destinations:
            own_keys = frozenset(_phone_key(destination) for destination in own_destinations)
            member_warning = replace(warning, to_managers=False, allowed_reached=own_keys)
            delivered = await self._try_notice(
                member_warning, push_providers.CREDENTIAL_ENDING, providers,
                member_warning.notice, key=warning.device_id, recipients=own,
            )
            if (
                not delivered
                and not self._notice_tries[warning.device_id].reached
                and (warning.member_unreached or warning.managers_started)
                and has_managers
                and not warning.force_managers
            ):
                manager_warning = replace(warning, to_managers=True)
                await self._try_notice(
                    manager_warning, push_providers.MEMBER_CREDENTIAL_ENDING, providers,
                    manager_warning.notice, key=f"{warning.device_id}.managers",
                )
        elif has_managers and not warning.managers_told and not warning.force_managers:
            manager_warning = replace(warning, to_managers=True)
            await self._try_notice(
                manager_warning, push_providers.MEMBER_CREDENTIAL_ENDING, providers,
                manager_warning.notice, key=f"{warning.device_id}.managers",
            )

    async def _try_notice(self, engine, alert, providers, notice, *, key=None, recipients=()) -> bool:
        """Send a notice to each phone that doesn't have it yet. It stays stored until none is left and one has it."""
        key = key or alert.kind
        state = self._notice_tries.get(key)
        already_cached = state is not None and state.notice == notice
        if not already_cached:
            state = await self._load_notice_progress(engine, key, notice)
            self._notice_tries[key] = state
        destinations = None
        if key == alert.kind and not state.reached:
            destinations = await self._run(_destinations, tuple(providers), managers_only=True)
            if not destinations:
                await self._wait_for_a_phone(engine, alert, state)
                return False
            registrations = {_row_key(destination) for destination in destinations}
            if not registrations <= state.asked:  # no try went to one of them: its whole first day starts now (#769)
                state.since = state.tried = None
            state.asked = registrations
        now, moment = self._clock(), _monotonic()
        due = state.due(now)
        if not due and moment >= state.day_ends:
            return False
        if already_cached and key != alert.kind:
            stored = await asyncio.to_thread(engine.notice_progress, key)
            if stored is not None and alarm.notice_base(stored[0]) == alarm.notice_base(notice):
                state.reached.update(stored[2])
        if destinations is None:
            everyone = await self._run(_destinations, tuple(providers), *recipients,
                                       managers_only=alert in push_providers.FOR_MANAGERS)
            destinations = [destination for destination in everyone if _phone_key(destination) not in state.reached]
            target_reached = (key == alert.kind and bool(state.reached)) or len(destinations) < len(everyone)
        else:
            target_reached = False
        before_reached = len(state.reached)
        if state.since is None:
            state.since = now
        if state.tried is None:
            state.day_ends = moment + _NOTICE_RETRY_S - max(now - state.since, 0)
        if due:  # after a jump of the clock, the rest of the first day comes on top and moves no daily try
            state.tried = moment
        retry, state.noted = state.noted, True
        delivered = False
        try:
            delivered = await self._deliver(
                alert.kind, alert, providers, partial(_idle_notice_wanted, engine, notice, key),
                destinations=destinations, reached=state.reached, retry=retry,
                note_reached=partial(self._store_notice_progress, engine, key, state), recipients=recipients,
            ) and (key != alert.kind or bool(state.reached))  # a notice of the engine stays until somebody has it
        finally:
            if not delivered:
                await self._store_notice_progress(engine, key, state)
        if delivered:
            if target_reached or len(state.reached) > before_reached:
                await asyncio.to_thread(engine.idle_notice_sent, notice, key)
            del self._notice_tries[key]
        return delivered

    async def _wait_for_a_phone(self, engine, alert, state) -> None:
        """Nobody has a notice of the engine, and nobody gets alerts now. That is no try: the first day of tries starts
        when somebody registers, also after a restart or a jump of the clock (#769)."""
        if not state.noted:
            self.audit(alert.kind, sent=0, failed=0, revoked=0)
        if state.since is not None or not (state.noted and state.stored):
            state.since, state.tried, state.noted = None, None, True
            await self._store_notice_progress(engine, alert.kind, state)

    async def _load_notice_progress(self, engine, kind, notice) -> _NoticeTry:
        """A dropped notice that is stored again starts anew, but spares the phones that have it."""
        state = _NoticeTry(notice)
        earlier = self._notice_tries.get(kind)
        stored = await asyncio.to_thread(engine.notice_progress, kind)
        if earlier is not None and alarm.notice_base(earlier.notice) == alarm.notice_base(notice):
            state.reached = earlier.reached
        elif stored is not None and alarm.notice_base(stored[0]) == alarm.notice_base(notice):
            state.reached = set(stored[2])
        if stored is not None and stored[0] == notice:
            state.since, state.noted, state.asked = stored[1], True, set(*stored[3:])
        return state

    async def _store_notice_progress(self, engine, kind, state) -> None:
        try:
            async with state.storing:  # the newest set last
                await asyncio.to_thread(engine.store_notice_progress, kind, state.notice, state.since,
                                        tuple(state.reached), tuple(state.asked))
        except Exception as exc:  # this process still knows it
            state.stored = False
            log.warning("Alarm notice progress not stored (%s)", type(exc).__name__)
        else:
            state.stored = True

    async def _send(self, provider, destination, alert, wanted=None, *, pending=None) -> tuple[str, Destination]:
        """The outcome, and the registration as it was at the last attempt."""
        attempt = 0
        while True:
            try:
                current = await self._run(
                    _refreshed, destination, managers_only=alert in push_providers.FOR_MANAGERS, wanted=wanted,
                )
                if current is None or (pending is not None and _destination_key(current) not in pending):
                    return "unwanted", destination
                destination = current
                async with asyncio.timeout(_TIMEOUT_S):
                    response = await provider.send(destination, alert)
            except SQLAlchemyError:  # nothing is sent without knowing who may still get it: try again
                response = push_providers.ProviderResponse(503)
            except Exception as exc:
                log.debug("Alarm %s push failed (%s)", destination.provider, type(exc).__name__)
                return _FAILED, destination
            if response.revoke:
                return "rejected", destination
            if 200 <= response.status < 300:
                return "sent", destination
            if attempt == len(_BACKOFFS) or not (response.status == 429 or 500 <= response.status < 600):
                return _FAILED, destination
            await self._sleep(max(_BACKOFFS[attempt], response.retry_after))
            attempt += 1

    async def _deliver(
        self, event_id, alert, providers, wanted=None, *,
        destinations=None, pending=None, unsent=None, record_progress=False, reached=None, retry=False,
        note_reached=None, recipients=(),
    ) -> bool:
        """Send to eligible registrations while the alert is wanted. False if a send failed.

        ``recipients`` are further conditions on the registrations.

        Phones in ``reached`` are left out, and those that get the alert are added, with a call of ``note_reached``
        each time. A ``retry`` is journalled only if it changed something.
        """
        if destinations is None:
            everyone = await self._run(_destinations, tuple(providers), *recipients,
                                       managers_only=alert in push_providers.FOR_MANAGERS)
            destinations = [destination for destination in everyone if _phone_key(destination) not in (reached or ())]
        sent = failed = 0
        rejected = []

        async def send(destination):
            outcome, current = await self._send(providers[destination.provider], destination, alert, wanted,
                                                pending=pending)
            if reached is not None and outcome == "sent":
                reached.add(_phone_key(destination))
                await note_reached()
            if unsent is not None:
                key = _destination_key(destination)
                current_key = _destination_key(current)
                if outcome != _FAILED or current_key != key:
                    unsent.discard(key)
                    progress = key
                    if outcome == _FAILED:
                        unsent.add(current_key)
                        progress = (key, current_key)
                    if record_progress:
                        self._queue_delivery_progress(event_id, progress)
            return outcome, current

        for batch in batched(destinations, _CONCURRENCY):
            results = await asyncio.gather(*(send(destination) for destination in batch))
            outcomes = [outcome for outcome, _destination in results]
            sent += outcomes.count("sent")
            failed += len(outcomes) - outcomes.count("sent") - outcomes.count("unwanted")
            rejected.extend(destination for outcome, destination in results if outcome == "rejected")
        revoked = await self._run(_revoke_rejected, rejected) if rejected else 0
        if sent or revoked or not retry:
            self.audit(event_id, sent=sent, failed=failed, revoked=revoked)
        return failed == 0


async def push_context(rt, engine):
    """Attach the notifier for the lifetime of the HTTP service in either runtime."""
    apns_config, fcm_config = push_providers.load_config(os.environ)
    if apns_config is None and fcm_config is None:
        attach_engine(rt)
        yield
        return

    def audit(event_id, **counts):
        _audit(rt, "system", "alarm_push", target=event_id, detail=json.dumps(counts), executor=_executor.get())

    def sessions():
        factory = engine._factory()
        return factory()

    async with AsyncExitStack() as stack:
        async def connect() -> dict:
            providers = {}
            if apns_config is not None:
                transport = await stack.enter_async_context(push_providers.apns_transport())
                providers["apns"] = push_providers.APNs(apns_config, transport)
            if fcm_config is not None:
                session = await stack.enter_async_context(aiohttp.ClientSession())
                providers["fcm"] = push_providers.FCM(fcm_config, session)
            return providers

        notifier = PushAlarmNotifier(await connect(), audit, clock=engine._clock, sessions=sessions)
        idle_providers = await connect()
        replay_providers = await connect()
        if apns_config is not None:  # one token for all three: Apple limits how often a key may sign a new one
            idle_providers["apns"]._authorization = notifier.providers["apns"]._authorization
            replay_providers["apns"]._authorization = notifier.providers["apns"]._authorization
        try:
            owed = await asyncio.to_thread(_owed_ids, sessions)
        except (OSError, SQLAlchemyError, CommandError) as exc:
            log.warning("Owed alarm pushes could not be loaded (%s)", type(exc).__name__)
            owed = []
            notifier.defer_owed_discovery()
        previous = engine.notifier, engine._record_fired_push
        engine.notifier, engine._record_fired_push = notifier, notifier.record_fired
        idle = asyncio.create_task(notifier.run_idle(engine, idle_providers))
        timer = asyncio.create_task(notifier.retry_every_minute())
        workers = [idle, timer, asyncio.create_task(notifier.run()), asyncio.create_task(notifier.run_progress()),
                   asyncio.create_task(notifier.run_replays(replay_providers))]
        try:
            attach_engine(rt)
            for event_id in owed:
                notifier._replays.put_nowait((event_id, None))
            yield
        finally:
            engine.notifier, engine._record_fired_push = previous
            idle.cancel()
            timer.cancel()
            try:
                await notifier.drain()
            finally:
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
