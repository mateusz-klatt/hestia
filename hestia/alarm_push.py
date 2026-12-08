"""Persist alarm push registrations and deliver fired events off the engine's path."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from itertools import batched

import aiohttp
from sqlalchemy import select, update

from . import alarm, authz, push_providers, store_sql
from .alarm_api import attach_engine
from .db import PushToken, User, init_db
from .proxy import _audit

log = logging.getLogger(__name__)

_CONCURRENCY = 8
_QUEUE_SIZE = 64
_TIMEOUT_S = 10
_BACKOFFS = (1, 2)


def register_token(username, registration, *, now=None) -> bool:
    """Refresh an install's registration or replace its previous token atomically."""
    moment = time.time() if now is None else now
    install = registration.device_install_id.lower()
    provider = registration.provider
    token, platform, environment = registration.token, "android", None
    if provider == "apns":
        token, platform, environment = token.lower(), "ios", registration.env
    engine, _ = init_db()
    with store_sql._immediate_transaction(engine) as session:
        match = session.scalar(select(PushToken).where(
            PushToken.provider == provider, PushToken.token == token, PushToken.revoked_at.is_(None),
        ))
        if match is not None:
            if (match.username, match.device_install_id) != (username, install):
                return False
            match.last_seen_at = moment
            match.env = environment
            return True
        _revoke_install(session, username, install, moment, provider=provider)
        session.add(PushToken(username=username, platform=platform, provider=provider, token=token,
                              env=environment, device_install_id=install, last_seen_at=moment))
    return True


def _revoke_install(session, username, install, now, *, provider=None) -> None:
    query = update(PushToken).where(PushToken.username == username, PushToken.device_install_id == install,
                                    PushToken.revoked_at.is_(None))
    if provider is not None:
        query = query.where(PushToken.provider == provider)
    session.execute(query.values(revoked_at=now))


def unregister_install(username, install) -> None:
    _, factory = init_db()
    with factory.begin() as session:
        _revoke_install(session, username, install.lower(), time.time())


@dataclass(frozen=True)
class Destination:
    id: int
    provider: str
    env: str | None
    token: str = field(repr=False)
    last_seen_at: float


def _destinations(providers) -> list[Destination]:
    from .web import _catalog_allows

    with store_sql.authorization_snapshot() as session:
        phase = authz.policy_phase(session)
        legacy = phase == authz.POLICY_PHASE_LEGACY
        rows = session.scalars(
            select(PushToken).join(User, User.username == PushToken.username).where(
                PushToken.revoked_at.is_(None), PushToken.provider.in_(providers),
                alarm.household_member_clause(phase),
            ).order_by(PushToken.id)
        )
        allowed = {}
        destinations = []
        for row in rows:
            if row.username not in allowed:
                allowed[row.username] = (authz.project_legacy_role(session, row.username) == "admin" if legacy
                                         else _catalog_allows(session, row.username, alarm.PERMISSION_VIEW))
            if allowed[row.username]:
                destinations.append(Destination(row.id, row.provider, row.env, row.token, row.last_seen_at))
        return destinations


def _revoke_rejected(destinations) -> int:
    _, factory = init_db()
    revoked = 0
    with factory.begin() as session:
        for destination in destinations:
            # A response to an in-flight send cannot revoke a newer registration for the same token.
            result = session.execute(update(PushToken).where(
                PushToken.id == destination.id, PushToken.last_seen_at == destination.last_seen_at,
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

    async def run(self) -> None:
        while True:
            event_id = await self._events.get()
            try:
                await self._deliver(event_id)
            except Exception as exc:
                log.error("Alarm push dispatch failed (%s)", type(exc).__name__)
                self.audit(event_id, dispatch_errors=1)
            finally:
                self._events.task_done()

    async def _send(self, destination) -> str:
        provider = self.providers[destination.provider]
        attempt = 0
        while True:
            try:
                async with asyncio.timeout(_TIMEOUT_S):
                    response = await provider.send(destination)
            except Exception as exc:
                log.debug("Alarm %s push failed (%s)", destination.provider, type(exc).__name__)
                return "failed"
            if response.revoke:
                return "rejected"
            if 200 <= response.status < 300:
                return "sent"
            if attempt == len(_BACKOFFS) or not (response.status == 429 or 500 <= response.status < 600):
                return "failed"
            await self._sleep(max(_BACKOFFS[attempt], response.retry_after))
            attempt += 1

    async def _deliver(self, event_id) -> None:
        destinations = await asyncio.to_thread(_destinations, tuple(self.providers))
        sent = failed = 0
        rejected = []
        for batch in batched(destinations, _CONCURRENCY):
            outcomes = await asyncio.gather(*(self._send(destination) for destination in batch))
            sent += outcomes.count("sent")
            failed += len(outcomes) - outcomes.count("sent")
            rejected.extend(destination for destination, outcome in zip(batch, outcomes, strict=True)
                            if outcome == "rejected")
        revoked = await asyncio.to_thread(_revoke_rejected, rejected) if rejected else 0
        self.audit(event_id, sent=sent, failed=failed, revoked=revoked)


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
        providers = {}
        if apns_config is not None:
            transport = await stack.enter_async_context(push_providers.apns_transport())
            providers["apns"] = push_providers.APNs(apns_config, transport)
        if fcm_config is not None:
            session = await stack.enter_async_context(aiohttp.ClientSession())
            providers["fcm"] = push_providers.FCM(fcm_config, session)
        notifier = PushAlarmNotifier(providers, audit)
        previous = engine.notifier
        engine.notifier = notifier
        worker = asyncio.create_task(notifier.run())
        try:
            attach_engine(rt)
            yield
        finally:
            engine.notifier = previous
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
