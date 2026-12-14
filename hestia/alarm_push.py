"""Persist alarm push registrations and deliver fired events and idle notices off the engine's path."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from itertools import batched

import aiohttp
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from . import alarm, push_providers, store_sql
from .alarm_api import attach_engine
from .db import PushToken, init_db
from .proxy import _audit

log = logging.getLogger(__name__)

_CONCURRENCY = 8
_QUEUE_SIZE = 64
_TIMEOUT_S = 10
_BACKOFFS = (1, 2)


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


def _destinations(providers, *where, managers_only=False) -> list[Destination]:
    permits = alarm.manager_permitted if managers_only else alarm.permitted
    with store_sql.authorization_snapshot() as session:
        rows = session.scalars(select(PushToken).where(
            PushToken.revoked_at.is_(None), PushToken.provider.in_(providers), *where,
        ).order_by(PushToken.id))
        allowed = {}
        destinations = []
        for row in rows:
            if row.username not in allowed:
                allowed[row.username] = permits(session, row.username, alarm.PERMISSION_VIEW)
            if allowed[row.username]:
                destinations.append(Destination(row.id, row.provider, row.env, row.token, row.last_seen_at,
                                                row.registration_id, row.username, row.device_install_id))
        return destinations


def _refreshed(destination, *, managers_only) -> Destination | None:
    """What the same person has registered on the same phone by now, or None if they get no alerts there any more.

    An app that has a newer registration id would drop an alert with the old one.
    """
    return next(iter(_destinations((destination.provider,), PushToken.username == destination.username,
                                   PushToken.device_install_id == destination.device_install_id,
                                   managers_only=managers_only)), None)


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


class PushAlarmNotifier:
    def __init__(self, providers, audit, *, sleep=asyncio.sleep):
        self.providers = providers
        self.audit = audit
        self._sleep = sleep
        self._loop = asyncio.get_running_loop()
        self._events = asyncio.Queue(maxsize=_QUEUE_SIZE)
        self._idle = asyncio.Event()

    def notify_fired(self, event) -> None:
        event_id = event["id"]
        try:
            on_owner_loop = asyncio.get_running_loop() is self._loop
        except RuntimeError:
            on_owner_loop = False
        if on_owner_loop:
            self._enqueue(event_id)
        else:
            self._loop.call_soon_threadsafe(self._enqueue, event_id)

    def _enqueue(self, event_id) -> None:
        try:
            self._events.put_nowait(event_id)
        except asyncio.QueueFull:
            self.audit(event_id, dropped=1)

    def notify_auto_idle(self) -> None:
        self._loop.call_soon_threadsafe(self._idle.set)

    async def run(self) -> None:
        while True:
            event_id = await self._events.get()
            try:
                await self._deliver(event_id, push_providers.ACTIVITY, self.providers)
            except Exception as exc:
                log.error("Alarm push dispatch failed (%s)", type(exc).__name__)
                self.audit(event_id, dispatch_errors=1)
            finally:
                self._events.task_done()

    async def run_idle(self, engine, providers) -> None:
        """Send the engine's idle notice. Apart from :meth:`run`, and with other ``providers``, so that a fired
        alarm never waits for one."""
        while True:
            await self._idle.wait()
            self._idle.clear()
            try:
                notice = await asyncio.to_thread(engine.idle_notice)
                if notice is not None and await self._deliver(
                    alarm.PUSH_AUTO_IDLE, push_providers.AUTO_IDLE, providers, lambda: engine.idle_notice() == notice,
                ):
                    await asyncio.to_thread(engine.idle_notice_sent, notice)
            except Exception as exc:
                log.error("Alarm push dispatch failed (%s)", type(exc).__name__)
                self.audit(alarm.PUSH_AUTO_IDLE, dispatch_errors=1)

    async def _send(self, provider, destination, alert, wanted=None) -> tuple[str, Destination]:
        """The outcome, and the registration as it was at the last attempt."""
        attempt = 0
        while True:
            try:
                current = await asyncio.to_thread(_refreshed, destination, managers_only=alert == push_providers.AUTO_IDLE)
                if current is None or (wanted is not None and not await asyncio.to_thread(wanted)):
                    return "unwanted", destination
                destination = current
                async with asyncio.timeout(_TIMEOUT_S):
                    response = await provider.send(destination, alert)
            except SQLAlchemyError:  # nothing is sent without knowing who may still get it: try again
                response = push_providers.ProviderResponse(503)
            except Exception as exc:
                log.debug("Alarm %s push failed (%s)", destination.provider, type(exc).__name__)
                return "failed", destination
            if response.revoke:
                return "rejected", destination
            if 200 <= response.status < 300:
                return "sent", destination
            if attempt == len(_BACKOFFS) or not (response.status == 429 or 500 <= response.status < 600):
                return "failed", destination
            await self._sleep(max(_BACKOFFS[attempt], response.retry_after))
            attempt += 1

    async def _deliver(self, event_id, alert, providers, wanted=None) -> bool:
        """Send to eligible registrations while the alert is wanted. False if every attempted send failed."""
        destinations = await asyncio.to_thread(_destinations, tuple(providers),
                                               managers_only=alert == push_providers.AUTO_IDLE)
        sent = failed = 0
        rejected = []
        for batch in batched(destinations, _CONCURRENCY):
            results = await asyncio.gather(*(
                self._send(providers[destination.provider], destination, alert, wanted) for destination in batch
            ))
            outcomes = [outcome for outcome, _destination in results]
            sent += outcomes.count("sent")
            failed += len(outcomes) - outcomes.count("sent") - outcomes.count("unwanted")
            rejected.extend(destination for outcome, destination in results if outcome == "rejected")
        revoked = await asyncio.to_thread(_revoke_rejected, rejected) if rejected else 0
        self.audit(event_id, sent=sent, failed=failed, revoked=revoked)
        return sent > 0 or failed == 0


async def push_context(rt, engine):
    """Attach the notifier for the lifetime of the HTTP service in either runtime."""
    apns_config, fcm_config = push_providers.load_config(os.environ)
    if apns_config is None and fcm_config is None:
        attach_engine(rt)
        yield
        return

    def audit(event_id, **counts):
        _audit(rt, "system", "alarm_push", target=event_id, detail=json.dumps(counts))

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

        notifier = PushAlarmNotifier(await connect(), audit)
        idle_providers = await connect()
        if apns_config is not None:  # one token for both: Apple limits how often a key may sign a new one
            idle_providers["apns"]._authorization = notifier.providers["apns"]._authorization
        previous = engine.notifier
        engine.notifier = notifier
        workers = [asyncio.create_task(run) for run in (notifier.run(), notifier.run_idle(engine, idle_providers))]
        try:
            attach_engine(rt)
            yield
        finally:
            engine.notifier = previous
            for worker in workers:
                worker.cancel()
            await asyncio.wait(workers)
