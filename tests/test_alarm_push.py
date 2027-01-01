"""Alarm push registration persistence and the asynchronous fired-event hook."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager, nullcontext
from functools import partial
from itertools import product
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from cryptography.hazmat.primitives.asymmetric import ec, rsa
import httpx
from sqlalchemy import delete, event as db_event, select
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from hestia import alarm, alarm_push as push, api_contract, authz, db, proxy, push_providers, store_sql, web
from hestia.budget import api as budget_api
from tests.app_startup import quiet_startup
from tests.test_alarm import _live_token, until

INSTALL = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb"
NOW = 1_700_000_000.0
DAY = 86400


def registration(token, *, install=INSTALL, provider="fcm", **values):
    return api_contract.AlarmPushRegisterRequest.model_validate({
        "device_install_id": install, "provider": provider, "token": token, **values,
    }).root


class IdleNotices:
    """The part of the engine that the idle worker needs."""

    def __init__(self):
        self.notice = None
        self.others = {}  # the notices of the other kinds
        self.repeats = False  # whether the quorum empties again during every send, which is another notice
        self.sent = []
        self.progress = {}

    def notice_progress(self, target):
        return self.progress.get(target)

    def store_notice_progress(self, target, notice, since, reached, asked):
        self.progress[target] = (notice, since, sorted(reached), sorted(asked))

    def credential_warnings(self):
        return []

    def idle_notice(self, target, _session=None):
        return self.notice if target == alarm.PUSH_AUTO_IDLE else self.others.get(target)

    def idle_notice_sent(self, notice, target):
        self.sent.append(notice)
        if target != alarm.PUSH_AUTO_IDLE:
            del self.others[target]
        else:
            self.notice = f"notice-{len(self.sent)}" if self.repeats else None


class Minutes:
    """Advance the clock and let the retry timer run through one iteration."""

    def __init__(self):
        self.now = NOW
        self.waiting = asyncio.Queue()

    async def sleep(self, seconds):
        resume = asyncio.Event()
        self.waiting.put_nowait((seconds, resume))
        await resume.wait()

    async def advance(self, seconds=60):
        delay, resume = await self.waiting.get()
        if delay != 60:
            raise AssertionError(delay)
        self.now += seconds
        resume.set()
        self.waiting.put_nowait(await self.waiting.get())


class FCMSession:
    """Stands in for the aiohttp sessions of FCM. The first request of all never gets an answer."""

    def __init__(self):
        self.opened = self.closed = 0
        self.posts = []

    @asynccontextmanager
    async def open(self):
        self.opened += 1
        yield self
        self.closed += 1

    @asynccontextmanager
    async def post(self, url, **_request):
        self.posts.append(url)
        if len(self.posts) == 1:
            await asyncio.Event().wait()
        body = {"access_token": "synthetic-access", "expires_in": 3600}
        yield SimpleNamespace(status=200, headers={}, json=mock.AsyncMock(return_value=body))


REJECTED = "rejected"


class Household:
    """The real engine with the real worker for its notices, and a provider that fails for one phone."""

    def __init__(self, sessions, failure):
        self.sessions = sessions
        self.now = NOW
        self.replies = {"first": 200, "second": failure}
        self.got = []
        self.hold = None  # the kind whose delivery to the first phone waits for ``release``
        self.held, self.release = asyncio.Event(), asyncio.Event()
        self.worker = None

    async def _send(self, destination, alert):
        reply = self.replies[destination.token]
        if reply == 200:
            self.got.append((destination.token, alert.kind))
            if alert.kind == self.hold:
                self.held.set()
                await self.release.wait()
        if reply == REJECTED:
            return push_providers.ProviderResponse(404, revoke=True)
        return push_providers.ProviderResponse(reply)

    async def start(self):
        self.notifier = push.PushAlarmNotifier({"fcm": SimpleNamespace(send=self._send)}, mock.Mock(),
                                               clock=lambda: self.now)
        self.engine = alarm.AlarmEngine(notifier=self.notifier, clock=lambda: self.now)
        self.passes = 0
        send_notice = self.notifier._send_notice

        async def counted(engine, alert, providers):
            await send_notice(engine, alert, providers)
            self.passes += alert is push_providers.NOTICES[-1]

        self.notifier._send_notice = counted
        self.worker = asyncio.create_task(self.notifier.run_idle(self.engine, self.notifier.providers))

    async def stop(self):
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)
        await self.engine.shutdown()

    async def restart(self):
        await self.stop()
        await self.start()
        self.engine.status()

    async def settle(self):
        for _ in range(2):  # a pass that was under way may have missed the last change
            passes = self.passes
            self.notifier.notify_auto_idle()
            await until(lambda passes=passes: self.passes > passes)

    async def report(self, state, *, after=0):
        self.now += after
        self.engine.report_presence("manager-phone", "manager", state)
        await self.settle()


class AlarmPushTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.enterContext(mock.patch.dict(os.environ, {"HESTIA_DB": str(Path(directory.name) / "test.db")}))
        _, self.sessions = db.init_db()
        with self.sessions.begin() as session:
            session.add_all(db.User(username=username, password_hash="synthetic", role=role) for username, role in (
                ("manager", "admin"), ("other-manager", "admin"), ("member", "viewer"), ("operator", "operator"),
            ))

    def _active(self):
        with self.sessions() as session:
            return list(session.scalars(select(db.PushToken).where(db.PushToken.revoked_at.is_(None))
                                        .order_by(db.PushToken.id)))

    def _forget(self):
        with self.sessions.begin() as session:
            session.execute(delete(db.PushToken))

    def test_registration_rotation_conflict_and_race_with_rejection(self):
        apple = registration("A" * 64, provider="apns", env="sandbox", install=INSTALL.upper())
        check = mock.Mock()
        self.assertTrue(push.register_token("manager", apple, now=1.0, check=check))
        check.assert_called_once()
        self.assertFalse(push.register_token("manager", apple.model_copy(update={"device_install_id": OTHER}), now=2.0))
        [original] = push._destinations(("apns",))
        self.assertEqual(original.token, "a" * 64)
        self.assertTrue(push.register_token("manager", apple.model_copy(update={"env": "production"}), now=3.0))
        self.assertEqual(push._revoke_rejected([original]), 0)
        [current] = push._destinations(("apns",))
        self.assertEqual((current.id, current.env, current.last_seen_at), (original.id, "production", 3.0))
        self.assertTrue(push.register_token("manager", registration("b" * 64, provider="apns", env="sandbox")))
        self.assertTrue(push.register_token("manager", registration("test-token-first")))
        self.assertTrue(push.register_token("manager", registration("test-token-second")))
        self.assertEqual([row.token for row in self._active()], ["b" * 64, "test-token-second"])
        push.unregister_install("other-manager", INSTALL)
        self.assertEqual(len(self._active()), 2)
        check.reset_mock()
        push.unregister_install("manager", INSTALL.upper(), check=check)
        check.assert_called_once()
        push.unregister_install("manager", INSTALL)
        self.assertEqual(self._active(), [])
        self.assertTrue(push.register_token("other-manager", apple))

    def test_each_registration_keeps_its_latest_id(self):
        def ids():
            return [destination.registration_id for destination in push._destinations(("apns", "fcm"))]

        first, second = INSTALL, OTHER.upper()
        self.assertTrue(push.register_token("manager", registration("token", registration_id=first), now=1.0))
        self.assertEqual(ids(), [first])
        [sent] = push._destinations(("fcm",))
        self.assertNotIn(first, repr(sent))
        # The same token registered again, as after a quick sign-out and sign-in.
        self.assertTrue(push.register_token("manager", registration("token", registration_id=second), now=2.0))
        self.assertEqual(ids(), [second])  # exactly as sent
        push.unregister_install("manager", INSTALL, first)
        push.unregister_install("manager", INSTALL, second.lower())
        push.unregister_install("other-manager", INSTALL, second)
        self.assertEqual(ids(), [second])
        # An older app sends none, which must not leave a stale one behind.
        self.assertTrue(push.register_token("manager", registration("token"), now=3.0))
        self.assertEqual(ids(), [None])
        push.unregister_install("manager", INSTALL, second)
        self.assertEqual(ids(), [None])
        push.register_token("manager", registration("token", registration_id=second))
        push.register_token("manager", registration("b" * 64, provider="apns", env="sandbox", registration_id=first))
        push.unregister_install("manager", INSTALL, second)
        self.assertEqual(ids(), [first])
        push.unregister_install("manager", INSTALL)
        self.assertEqual(ids(), [])

    def _takeovers(self):
        with self.sessions() as session:
            return [(row.actor, row.target, row.detail, row.result) for row in session.scalars(
                select(db.Audit).where(db.Audit.action == "alarm_push_takeover").order_by(db.Audit.id))]

    def test_the_next_person_on_an_iphone_takes_its_registration_over(self):
        apple = registration("a" * 64, provider="apns", env="sandbox", registration_id=INSTALL)
        push.register_token("manager", apple, now=1.0)
        push.register_token("manager", registration("manager-android", install=OTHER), now=1.0)
        push.register_token("manager", registration("c" * 64, provider="apns", env="sandbox", install=OTHER), now=1.0)
        # The next person was signed in on this phone before, with an older token.
        push.register_token("other-manager", registration("b" * 64, provider="apns", env="sandbox"), now=1.0)
        before = [(row.id, row.username, row.token) for row in self._active()]
        for name, other in (("environment", {"env": "production"}), ("install", {"device_install_id": OTHER})):
            with self.subTest(differs=name):
                self.assertFalse(push.register_token("other-manager", apple.model_copy(update=other), now=2.0))
        self.assertFalse(push.register_token("other-manager", registration("manager-android", install=OTHER), now=2.0))
        self.assertEqual([(row.id, row.username, row.token) for row in self._active()], before)
        self.assertEqual(self._takeovers(), [])

        sending = push._destinations(("apns",))
        taken = apple.model_copy(update={"registration_id": OTHER, "device_install_id": INSTALL.upper()})
        self.assertTrue(push.register_token("other-manager", taken, now=3.0))
        # The previous person gets nothing more here, and keeps their other phones.
        self.assertEqual([(row.username, row.token) for row in self._active()],
                         [("manager", "manager-android"), ("manager", "c" * 64), ("other-manager", "a" * 64)])
        kept, current = push._destinations(("apns",))
        self.assertEqual((current.token, current.registration_id), ("a" * 64, OTHER))
        # A late registration, sign-out or provider rejection of the old sign-in leaves the new one alone.
        self.assertFalse(push.register_token("manager", apple, now=4.0))
        push.unregister_install("manager", INSTALL)
        push.unregister_install("manager", INSTALL, INSTALL)
        self.assertEqual(push._revoke_rejected([old for old in sending if old.token == current.token]), 0)
        self.assertEqual(push._destinations(("apns",)), [kept, current])
        self.assertEqual(self._takeovers(), [("other-manager", "manager", None, None)])
        # A new sign-in of the previous person has a new id, and takes the phone over again.
        again = apple.model_copy(update={"registration_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc"})
        self.assertTrue(push.register_token("manager", again, now=5.0))
        self.assertEqual(self._takeovers()[1:], [("manager", "other-manager", None, None)])

    def test_a_sign_in_that_someone_followed_cannot_register_again(self):
        for provider, values in (("apns", {"env": "sandbox"}), ("fcm", {})):
            with self.subTest(provider):
                first, second, third = (
                    registration("a" * 64, provider=provider, registration_id=value, **values)
                    for value in (INSTALL, OTHER, "cccccccc-cccc-4ccc-8ccc-cccccccccccc"))
                self.assertTrue(push.register_token("manager", first))
                push.unregister_install("manager", INSTALL)
                self.assertTrue(push.register_token("manager", first))  # alerts turned off and on again
                push.unregister_install("manager", INSTALL)
                self.assertTrue(push.register_token("other-manager", second))
                push.unregister_install("other-manager", INSTALL)
                self.assertFalse(push.register_token("manager", first))  # late: the next person wants no alerts
                self.assertEqual(self._active(), [])
                self.assertTrue(push.register_token("manager", third))
                push.unregister_install("manager", INSTALL)

    def test_every_earlier_sign_in_stays_refused(self):
        first, second, third = (
            registration("a" * 64, provider="apns", env="sandbox", registration_id=value)
            for value in (INSTALL, OTHER, "cccccccc-cccc-4ccc-8ccc-cccccccccccc"))
        self.assertTrue(push.register_token("manager", first))
        self.assertTrue(push.register_token("manager", second))
        self.assertFalse(push.register_token("manager", first))
        self.assertTrue(push.register_token("other-manager", third))
        for late in (first, second):
            self.assertFalse(push.register_token("manager", late))
        self.assertEqual([(row.username, row.registration_id) for row in self._active()],
                         [("other-manager", third.registration_id)])

    def test_another_install_does_not_end_a_sign_in(self):
        apple = registration("a" * 64, provider="apns", env="sandbox", registration_id=INSTALL)
        push.register_token("manager", apple)
        push.unregister_install("manager", INSTALL)
        copied = apple.model_copy(update={"device_install_id": OTHER, "registration_id": OTHER})
        self.assertTrue(push.register_token("other-manager", copied))
        push.unregister_install("other-manager", OTHER)
        self.assertTrue(push.register_token("manager", apple))

    def test_a_failed_takeover_changes_nothing(self):
        apple = registration("a" * 64, provider="apns", env="sandbox")
        push.register_token("manager", apple)
        with mock.patch.object(push, "_revoke_install", side_effect=RuntimeError("synthetic")), \
                self.assertRaises(RuntimeError):
            push.register_token("other-manager", apple)
        self.assertEqual([row.username for row in self._active()], ["manager"])
        self.assertEqual(self._takeovers(), [])

    async def test_concurrent_takeovers_leave_one_registration(self):
        with self.sessions.begin() as session:
            session.add(db.User(username="third-manager", password_hash="synthetic", role="admin"))
        apple = registration("a" * 64, provider="apns", env="sandbox")
        push.register_token("manager", apple)
        actors = ("other-manager", "third-manager")
        ready, begin = threading.Barrier(2, timeout=3), push.store_sql._immediate_transaction

        def begin_together(engine):
            ready.wait()
            return begin(engine)

        with mock.patch.object(push.store_sql, "_immediate_transaction", begin_together):
            taken = await asyncio.gather(*(asyncio.to_thread(push.register_token, actor, apple) for actor in actors))
        self.assertEqual(taken, [True, True])
        [active] = self._active()
        first, second = self._takeovers()
        self.assertEqual((first[1], second[1]), ("manager", first[0]))
        self.assertEqual(active.username, second[0])

    def test_a_rejection_spares_a_registration_renewed_at_the_same_moment(self):
        for old, new in ((INSTALL, OTHER), (None, OTHER), (INSTALL, None)):
            with self.subTest(old=old, new=new):
                first, second = (registration("token", **({"registration_id": value} if value else {}))
                                 for value in (old, new))
                push.register_token("manager", first, now=1.0)
                sent = push._destinations(("fcm",))
                push.register_token("manager", second, now=1.0)
                self.assertEqual(push._revoke_rejected(sent), 0)
                self.assertEqual(push._revoke_rejected(push._destinations(("fcm",))), 1)
                self._forget()

    async def _deliver(self, change, *statuses):
        """Deliver one alert with ``change`` made during the backoff; the ids sent and the audited counts."""
        sent, replies, audit = [], iter(statuses), mock.Mock()

        async def send(destination, _alert):
            sent.append((destination.token, destination.registration_id))
            status = next(replies)
            return push_providers.ProviderResponse(status, revoke=status == 404)

        async def change_during_backoff(_seconds):
            change()

        notifier = push.PushAlarmNotifier({}, audit, sleep=change_during_backoff)
        await notifier._deliver("event", push_providers.ACTIVITY, {"fcm": SimpleNamespace(send=send)})
        audit.assert_called_once()
        return sent, audit.call_args.kwargs

    async def test_a_retry_follows_the_same_person_on_the_same_phone(self):
        def signs_in_again(token="token"):
            push.register_token("manager", registration(token, registration_id=OTHER))

        def hands_over():
            push.unregister_install("manager", INSTALL)
            push.register_token("other-manager", registration("token", registration_id=OTHER))

        first = ("token", INSTALL)
        for name, change, statuses, sent, counts, left in (
            ("new sign-in", signs_in_again, (503, 200), [first, ("token", OTHER)], (1, 0, 0), ["manager"]),
            ("new token", lambda: signs_in_again("next"), (503, 200), [first, ("next", OTHER)], (1, 0, 0), ["manager"]),
            ("rejected then", signs_in_again, (503, 404), [first, ("token", OTHER)], (0, 1, 1), []),
            ("sign-out", lambda: push.unregister_install("manager", INSTALL), (503,), [first], (0, 0, 0), []),
            ("next person", hands_over, (503,), [first], (0, 0, 0), ["other-manager"]),
        ):
            with self.subTest(name):
                push.register_token("manager", registration("token", registration_id=INSTALL))
                self.assertEqual(await self._deliver(change, *statuses),
                                 (sent, dict(zip(("sent", "failed", "revoked"), counts, strict=True))))
                self.assertEqual([row.username for row in self._active()], left)
                self._forget()

    async def test_a_retry_stops_when_the_members_alarm_view_is_withdrawn(self):
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
            session.add(db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_VIEW))
        push.register_token("member", registration("token", registration_id=INSTALL))

        def revoke_view():
            with self.sessions.begin() as session:
                session.execute(delete(db.PermissionGrant).where(
                    db.PermissionGrant.username == "member", db.PermissionGrant.permission_id == alarm.PERMISSION_VIEW,
                ))

        self.assertEqual(await self._deliver(revoke_view, 503),
                         ([("token", INSTALL)], {"sent": 0, "failed": 0, "revoked": 0}))
        self.assertEqual([row.username for row in self._active()], ["member"])

    async def test_a_later_batch_uses_the_current_registration(self):
        push.register_token("manager", registration("first"))
        push.register_token("other-manager", registration("second", registration_id=INSTALL))
        sent = []

        async def send(destination, _alert):
            sent.append((destination.token, destination.registration_id))
            push.register_token("other-manager", registration("second", registration_id=OTHER))
            return push_providers.ProviderResponse(200)

        with mock.patch.object(push, "_CONCURRENCY", 1):
            await push.PushAlarmNotifier({}, mock.Mock())._deliver(
                "event", push_providers.ACTIVITY, {"fcm": SimpleNamespace(send=send)})
        self.assertEqual(sent, [("first", None), ("second", OTHER)])

    async def test_a_registration_that_cannot_be_read_is_tried_again(self):
        push.register_token("manager", registration("token", registration_id=INSTALL))
        known, error = push._destinations(("fcm",)), SQLAlchemyError("synthetic")
        for reads, sent in (([known, error, known], 1), ([known, error, error, error], 0)):
            with self.subTest(sent=sent), mock.patch.object(push, "_destinations", side_effect=reads):
                self.assertEqual(await self._deliver(mock.Mock(), 200),
                                 ([("token", INSTALL)] * sent, {"sent": sent, "failed": 1 - sent, "revoked": 0}))

    def test_recipients_follow_current_alarm_grants(self):
        push.register_token("manager", registration("manager-token"))
        push.register_token("other-manager", registration("other-manager-token"))
        push.register_token("member", registration("member-token"))
        push.register_token("operator", registration("operator-token"))
        self.assertEqual([d.token for d in push._destinations(("fcm",))], ["manager-token", "other-manager-token"])
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
            session.merge(db.PermissionGrant(username="manager", permission_id="alarm.control"))
            session.merge(db.PermissionGrant(username="manager", permission_id="system.manage_users"))
            session.merge(db.PermissionGrant(username="other-manager", permission_id="alarm.view"))
            session.merge(db.PermissionGrant(username="other-manager", permission_id="system.manage_users"))
            session.merge(db.PermissionGrant(username="operator", permission_id=alarm.PERMISSION_REPORT))
            session.merge(db.PermissionGrant(username="member", permission_id="alarm.view"))
            session.get(db.User, "other-manager").disabled = True
        push.register_token("manager", registration("next-manager-token", install=OTHER))
        self.assertEqual([d.token for d in push._destinations(("fcm",))],
                         ["manager-token", "member-token", "next-manager-token"])
        self.assertEqual([d.token for d in push._destinations(("fcm",), managers_only=True)],
                         ["manager-token", "next-manager-token"])
        self.assertEqual(push._destinations(("apns",)), [])
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add(db.PermissionGrant(username="member", permission_id="system.manage_users"))
        self.assertEqual([d.token for d in push._destinations(("fcm",), managers_only=True)],
                         ["manager-token", "member-token", "next-manager-token"])
        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(
                db.PermissionGrant.username == "member", db.PermissionGrant.permission_id == "alarm.view",
            ))
        self.assertEqual([d.token for d in push._destinations(("fcm",))], ["manager-token", "next-manager-token"])

    async def test_concurrent_registration_cannot_transfer_another_users_token(self):
        actors = ("manager", "other-manager")
        token = registration("synthetic-shared-token")
        registered = await asyncio.gather(*(asyncio.to_thread(push.register_token, actor, token) for actor in actors))
        self.assertCountEqual(registered, [True, False])
        [active] = self._active()
        self.assertEqual(active.username, actors[registered.index(True)])

    async def test_notifier_retries_and_revokes_after_fired_alarm(self):
        push.register_token("manager", registration("a" * 64, provider="apns", env="production"))
        push.register_token("manager", registration("token-retried"))
        push.register_token("manager", registration("token-exhausted", install=OTHER))
        replies = {
            "token-retried": iter((push_providers.ProviderResponse(429, retry_after=3),
                                   push_providers.ProviderResponse(503), push_providers.ProviderResponse(200))),
            "token-exhausted": iter([push_providers.ProviderResponse(500)] * 3),
        }

        async def fcm_send(destination, _alert):
            return next(replies[destination.token])

        fcm = SimpleNamespace(send=mock.AsyncMock(side_effect=fcm_send))
        apns = SimpleNamespace(send=mock.AsyncMock(return_value=push_providers.ProviderResponse(410, revoke=True)))
        audit = mock.Mock()
        sleep = mock.AsyncMock()
        notifier = push.PushAlarmNotifier({"apns": apns, "fcm": fcm}, audit, sleep=sleep, sessions=self.sessions)
        engine = alarm.AlarmEngine(notifier=notifier)
        engine._record_fired_push = notifier.record_fired
        self.addAsyncCleanup(engine.shutdown)
        engine.put_settings({"entry_delay_s": 0, "enabled_sensors": [{"node": 1, "kind": "door"}]}, "manager")
        engine.set_mode("disarmed", "manager")
        self.assertIsNone(engine.consider_trigger(1, "door"))
        engine.set_mode("armed", "manager")
        fired = engine.consider_trigger(1, "door")
        self.assertIsNotNone(fired)
        await engine._pending[fired]
        self.assertFalse(apns.send.called)
        self.assertIn(fired, self._owed())
        worker = asyncio.create_task(notifier.run())
        progress = asyncio.create_task(notifier.run_progress())
        try:
            async with asyncio.timeout(3):
                await notifier._events.join()
                await notifier._progress.join()
        finally:
            worker.cancel()
            progress.cancel()
            await asyncio.gather(worker, progress, return_exceptions=True)
        self.assertEqual(apns.send.await_count, 1)
        self.assertEqual(fcm.send.await_count, 6)
        self.assertEqual({call.args[1] for call in (*apns.send.await_args_list, *fcm.send.await_args_list)},
                         {push_providers.ACTIVITY})
        self.assertCountEqual([call.args[0] for call in sleep.call_args_list], [3, 1, 2, 2])
        audit.assert_called_once_with(fired, sent=1, failed=2, revoked=1)
        self.assertEqual([row.provider for row in self._active()], ["fcm", "fcm"])
        [remaining] = self._owed()[fired][1]
        self.assertEqual(remaining, push._destination_key(push._destinations(("fcm",))[1]))

    async def test_notifier_accepts_fired_events_from_a_worker_thread(self):
        running = asyncio.Event()
        delivered = asyncio.Event()
        audit = mock.Mock(side_effect=lambda *_args, **_counts: delivered.set())
        notifier = push.PushAlarmNotifier({}, audit)

        async def run():
            running.set()
            await notifier.run()

        worker = asyncio.create_task(run())
        try:
            async with asyncio.timeout(3):
                await running.wait()
                await asyncio.to_thread(notifier.notify_fired, {"id": "test-event"})
                await delivered.wait()
            audit.assert_called_once_with("test-event", sent=0, failed=0, revoked=0)
        finally:
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker

    async def test_auto_idle_notice_goes_to_alarm_managers_from_any_thread(self):
        push.register_token("manager", registration("manager-token"))
        push.register_token("member", registration("member-token"))
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
            session.add_all([
                db.PermissionGrant(username="manager", permission_id=alarm.PERMISSION_VIEW),
                db.PermissionGrant(username="manager", permission_id="system.manage_users"),
                db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_VIEW),
            ])
        provider = SimpleNamespace(send=mock.AsyncMock(return_value=push_providers.ProviderResponse(200)))
        audit = mock.Mock()
        notifier = push.PushAlarmNotifier({"fcm": provider}, audit)
        engine = IdleNotices()
        async with self._working(notifier, engine):
            engine.notice = "first"
            notifier.notify_auto_idle()
            await until(lambda: engine.sent == ["first"])
            engine.notice = "second"
            await asyncio.to_thread(notifier.notify_auto_idle)
            await until(lambda: engine.sent == ["first", "second"])
            notifier.notify_auto_idle()  # nothing left to send
            notifier.notify_fired({"id": "synthetic-fired"})
            await asyncio.wait_for(notifier._events.join(), 2)
            await asyncio.sleep(0.05)
        sent = [(call.args[0].token, call.args[1]) for call in provider.send.await_args_list]
        self.assertEqual(sent[:2], [("manager-token", push_providers.AUTO_IDLE)] * 2)
        self.assertCountEqual(sent[2:], [("manager-token", push_providers.ACTIVITY),
                                         ("member-token", push_providers.ACTIVITY)])
        self.assertEqual(audit.call_args_list, [mock.call("auto_idle", sent=1, failed=0, revoked=0)] * 2
                         + [mock.call("synthetic-fired", sent=2, failed=0, revoked=0)])

    async def test_every_kind_of_notice_goes_to_alarm_managers_and_one_failure_stops_no_other(self):
        self.assertEqual({alert.kind for alert in push_providers.NOTICES}, set(alarm._NOTICE_KEYS))
        self.assertEqual(len({alert.collapse_id for alert in (*push_providers.NOTICES, push_providers.ACTIVITY)}), 5)
        push.register_token("manager", registration("manager-token"))
        push.register_token("member", registration("member-token"))
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
            session.add_all([
                db.PermissionGrant(username="manager", permission_id=alarm.PERMISSION_VIEW),
                db.PermissionGrant(username="manager", permission_id="system.manage_users"),
                db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_VIEW),
            ])

        async def send(_destination, alert):
            return push_providers.ProviderResponse(403 if alert is push_providers.AUTO_STALE else 200)

        provider = SimpleNamespace(send=mock.AsyncMock(side_effect=send))
        audit = mock.Mock()
        notifier = push.PushAlarmNotifier({"fcm": provider}, audit)
        engine = IdleNotices()
        engine.notice = "idle"
        engine.others = {"member_missing": "missing", "auto_blocked": "blocked", "auto_stale": "stale"}
        async with self._working(notifier, engine):
            notifier.notify_auto_idle()
            await until(lambda: engine.notice is None)
        self.assertEqual([(call.args[0].token, call.args[1]) for call in provider.send.await_args_list],
                         [("manager-token", alert) for alert in push_providers.NOTICES])
        self.assertEqual((engine.sent, engine.others), (["blocked", "missing", "idle"], {"auto_stale": "stale"}))
        self.assertEqual(audit.call_args_list, [
            mock.call(kind, sent=sent, failed=1 - sent, revoked=0)
            for kind, sent in (("auto_blocked", 1), ("auto_stale", 0), ("member_missing", 1), ("auto_idle", 1))])

    async def test_auto_idle_notice_is_kept_until_no_send_fails(self):
        replies = {"good": 200, "bad": 403}
        provider = SimpleNamespace(send=mock.AsyncMock(
            side_effect=lambda destination, _alert: push_providers.ProviderResponse(replies[destination.token])))
        audit = mock.Mock()
        notifier = push.PushAlarmNotifier({"fcm": provider}, audit)
        engine = IdleNotices()
        async with self._working(notifier, engine):
            for token in (None, "bad", "good"):
                with self.subTest(added=token):
                    if token is not None:
                        push.register_token("manager", registration(token, install=OTHER if token == "bad" else INSTALL))
                    notice = f"notice-{token}"
                    engine.notice, engine.sent = notice, []
                    audit.reset_mock()
                    notifier.notify_auto_idle()
                    await until(lambda: audit.called)
                    await asyncio.sleep(0.05)
                    self.assertEqual(engine.sent, [])
            push.unregister_install("manager", OTHER)
            engine.notice, engine.sent = "notice", []
            audit.reset_mock()
            with mock.patch.object(push, "_destinations", side_effect=ValueError("synthetic failure")), \
                    self.assertLogs(push.log, "ERROR") as logs:
                for count in (1, 2):  # journalled once
                    notifier.notify_auto_idle()
                    await until(lambda count=count: len(logs.output) == count)
                await asyncio.sleep(0.05)
            self.assertNotIn("synthetic failure", logs.output[0])
            audit.assert_called_once_with("auto_idle", dispatch_errors=1)
            self.assertEqual(engine.sent, [])
            notifier.notify_auto_idle()  # the worker is still there
            await until(lambda: engine.sent == ["notice"])

    async def test_a_fired_alarm_neither_waits_for_nor_loses_to_idle_notices(self):
        push.register_token("manager", registration("manager-token"))
        held, release = asyncio.Event(), asyncio.Event()
        sent = []

        async def send(_destination, alert):
            sent.append(alert)
            if alert is push_providers.AUTO_IDLE:
                held.set()
                await release.wait()
            return push_providers.ProviderResponse(200)

        audit = mock.Mock()
        notifier = push.PushAlarmNotifier({"fcm": SimpleNamespace(send=send)}, audit)
        engine = IdleNotices()
        engine.notice, engine.repeats = "notice", True
        async with self._working(notifier, engine), asyncio.timeout(5):
            notifier.notify_auto_idle()
            await held.wait()
            count = 64
            for index in range(count):
                notifier.notify_auto_idle()
                notifier.notify_fired({"id": str(index)})
            await notifier._events.join()
            self.assertEqual(sent, [push_providers.AUTO_IDLE] + [push_providers.ACTIVITY] * count)
            self.assertEqual([call.args[0] for call in audit.call_args_list], [str(i) for i in range(count)])
            self.assertNotIn(mock.call(mock.ANY, dropped=1), audit.call_args_list)
            release.set()
            await until(lambda: len(engine.sent) == 2)  # the repeats were one
            await asyncio.sleep(0.05)
        self.assertEqual(sent.count(push_providers.AUTO_IDLE), 2)

    async def test_a_notice_that_is_obsolete_after_a_backoff_is_not_sent(self):
        push.register_token("manager", registration("manager-token"))
        for alert in push_providers.NOTICES:
            with self.subTest(alert.kind):
                await self._assert_obsolete_after_a_backoff(alert)

    async def _assert_obsolete_after_a_backoff(self, alert):
        def replace():
            with self.sessions.begin() as session:
                session.get(db.AppMeta, alarm._NOTICE_KEYS[alert.kind]).value = "newer"

        async def backoff(_seconds):
            next(changes)()

        provider = SimpleNamespace(send=mock.AsyncMock(return_value=push_providers.ProviderResponse(429)))
        audit = mock.Mock()
        notifier = push.PushAlarmNotifier({"fcm": provider}, audit, sleep=backoff)
        engine = alarm.AlarmEngine(notifier=notifier)
        engine.set_mode("auto", "manager")
        changes = iter((replace, lambda: engine.set_mode("armed", "manager")))
        self._leave_a_notice(alert.kind)
        async with self._working(notifier, engine):
            for count, left in enumerate(("newer", None), 1):
                notifier.notify_auto_idle()
                await until(lambda count=count: audit.call_count == count)
                self.assertEqual(engine.idle_notice(alert.kind), left)
                self.assertEqual(provider.send.await_count, count)
        self.assertEqual(provider.send.await_args.args[1], alert)
        self.assertEqual(audit.call_args_list, [mock.call(alert.kind, sent=0, failed=0, revoked=0)] * 2)

    @asynccontextmanager
    async def _service(self, *, apns=None, fcm=None):
        """``push_context`` with an idle notice to send: the engine, and the calls that write the journal."""
        self._leave_an_idle_notice()
        now = time.time()
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="fired", node=1, kind=alarm.KIND_DOOR, occurred_at=now, fire_at=now, state=alarm.EVENT_FIRED,
            ))
        engine = alarm.AlarmEngine()
        self.addAsyncCleanup(engine.shutdown)
        with (mock.patch.object(push_providers, "load_config", return_value=(apns, fcm)),
              mock.patch.object(push, "_audit") as audit):
            async with asynccontextmanager(push.push_context)(SimpleNamespace(alarm_engine=engine), engine):
                yield engine, audit

    async def test_a_stalled_idle_notice_costs_a_fired_alarm_nothing(self):
        push.register_token("manager", registration("manager-token"))
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        http = FCMSession()
        with mock.patch.object(push.aiohttp, "ClientSession", http.open):
            async with self._service(fcm=push_providers.FCMConfig("test-project", "robot@example.test", key)) as (
                engine, audit,
            ):
                await until(lambda: http.posts == [push_providers._OAUTH_URL])  # the idle notice's, which stalls
                engine.notifier.notify_fired({"id": "fired"})
                async with asyncio.timeout(3):  # far less than the stalled request may take
                    await engine.notifier._events.join()
                self.assertEqual([(call.kwargs["target"], json.loads(call.kwargs["detail"]))
                                  for call in audit.call_args_list],
                                 [("fired", {"sent": 1, "failed": 0, "revoked": 0})])
                self.assertEqual((http.opened, http.closed), (3, 0))
        self.assertEqual(http.closed, 3)

    async def test_idle_notices_and_fired_alarms_use_one_apns_token_over_separate_connections(self):
        push.register_token("manager", registration("a" * 64, provider="apns", env="sandbox"))
        connections = []

        def connect():
            requests = []
            connections.append(requests)
            return httpx.MockTransport(lambda request: requests.append(request) or httpx.Response(200))

        config = push_providers.APNsConfig("test-key", "test-team", "example.test",
                                           ec.generate_private_key(ec.SECP256R1()))
        with mock.patch.object(push_providers, "apns_transport", connect):
            async with self._service(apns=config) as (engine, _audit):
                await until(lambda: engine.idle_notice() is None)
                engine.notifier.notify_fired({"id": "fired"})
                async with asyncio.timeout(3):
                    await engine.notifier._events.join()
        (fired,), (idle,), replay = connections
        self.assertEqual(replay, [])
        self.assertEqual([request.headers["apns-collapse-id"] for request in (fired, idle)],
                         [push_providers.ACTIVITY.collapse_id, push_providers.AUTO_IDLE.collapse_id])
        self.assertEqual(fired.headers["authorization"], idle.headers["authorization"])

    async def test_the_regular_retry_does_not_repeat_a_notice_being_sent(self):
        self._leave_an_idle_notice()
        push.register_token("manager", registration("manager-token"))
        held, release = asyncio.Event(), asyncio.Event()

        async def send(_destination, _alert):
            held.set()
            await release.wait()
            return push_providers.ProviderResponse(200)

        provider = SimpleNamespace(send=mock.AsyncMock(side_effect=send))
        audit = mock.Mock()
        notifier = push.PushAlarmNotifier({"fcm": provider}, audit)
        engine = alarm.AlarmEngine(notifier=notifier)
        self.addAsyncCleanup(engine.shutdown)
        async with self._working(notifier, engine), asyncio.timeout(5):
            with mock.patch.object(alarm, "NOTICE_RETRY_INTERVAL_S", 0.01), \
                    mock.patch.object(engine, "_tell_auto_idle", wraps=engine._tell_auto_idle) as tell:
                engine.recover()
                await held.wait()
                ticks = tell.call_count
                await until(lambda: tell.call_count >= ticks + 3)
                release.set()
                await until(lambda: audit.called and engine.idle_notice() is None)
                ticks = tell.call_count
                await until(lambda: tell.call_count >= ticks + 3)
        provider.send.assert_awaited_once()
        audit.assert_called_once_with("auto_idle", sent=1, failed=0, revoked=0)

    def _leave_an_idle_notice(self):
        self._leave_a_notice("auto_idle")

    def _leave_a_notice(self, kind):
        with self.sessions.begin() as session:
            session.execute(delete(db.AppMeta).where(db.AppMeta.key.in_(
                (*alarm._NOTICE_KEYS.values(), *alarm._PROGRESS_KEYS.values(), *alarm._ASKED_KEYS.values()))))
            session.merge(db.AppMeta(key="alarm_quorum", value="empty"))
            session.merge(db.AppMeta(key=alarm._NOTICE_KEYS[kind], value="synthetic-notice"))

    def _two_phones(self):
        """The manager has two phones. Returns the notifier's ingredients: replies by token, sends and provider."""
        replies, sent = {"first": 200, "second": 403}, []
        for token, install in (("first", INSTALL), ("second", OTHER)):
            push.register_token("manager", registration(token, install=install))

        async def send(destination, _alert):
            sent.append(destination.token)
            return push_providers.ProviderResponse(replies[destination.token])

        return replies, sent, {"fcm": SimpleNamespace(send=send)}

    async def _tell(self, notifier, engine):
        """One pass over all kinds, as the worker makes for a reminder."""
        for alert in push_providers.NOTICES:
            await notifier._send_notice(engine, alert, notifier.providers)

    async def test_a_retry_spares_the_phones_already_reached_also_after_a_restart(self):
        for alert in push_providers.NOTICES:
            with self.subTest(alert.kind):
                replies, sent, providers = self._two_phones()
                self._leave_a_notice(alert.kind)
                audit, engine = mock.Mock(), alarm.AlarmEngine()
                notifier = push.PushAlarmNotifier(providers, audit)
                await self._tell(notifier, engine)
                self.assertCountEqual(sent, ["first", "second"])
                # The first phone signs in again, which is no reason to repeat the notice.
                push.register_token("manager", registration("first", registration_id=OTHER))
                await self._tell(notifier, engine)
                notifier = push.PushAlarmNotifier(providers, audit)
                await self._tell(notifier, engine)
                self.assertCountEqual(sent, ["first", "second", "second", "second"])
                self.assertIsNotNone(engine.idle_notice(alert.kind))
                replies["second"] = 200
                for _ in range(2):
                    await self._tell(notifier, engine)
                self.assertCountEqual(sent, ["first", "second", "second", "second", "second"])
                self.assertIsNone(engine.idle_notice(alert.kind))
                self.assertEqual(audit.call_args_list, [  # a retry that changes nothing isn't journalled
                    mock.call(alert.kind, sent=1, failed=1, revoked=0),
                    mock.call(alert.kind, sent=1, failed=0, revoked=0)])

    async def test_a_retry_stops_when_the_notice_is_no_longer_true(self):
        for alert in push_providers.NOTICES:
            with self.subTest(alert.kind):
                _replies, sent, providers = self._two_phones()
                engine = alarm.AlarmEngine()
                engine.set_mode("auto", "manager")
                self._leave_a_notice(alert.kind)
                notifier = push.PushAlarmNotifier(providers, mock.Mock())
                await self._tell(notifier, engine)
                self.assertCountEqual(sent, ["first", "second"])
                engine.set_mode("armed", "manager")
                await self._tell(notifier, engine)
                self.assertCountEqual(sent, ["first", "second"])

    async def _household(self, failure=403):
        """The real engine and worker. The first phone works, and the second one answers with ``failure``. The
        operator's phone went quiet a day ago, and the manager is at home."""
        home = Household(self.sessions, failure)
        self._forget()
        for token, install in (("first", INSTALL), ("second", OTHER)):
            push.register_token("manager", registration(token, install=install))
        await home.start()
        self.addAsyncCleanup(home.stop)
        home.engine.set_mode("auto", "manager")
        for username in ("operator", "manager"):
            _live_token(self.sessions, f"{username}-phone", username, home.now)
            home.engine.enroll(f"{username}-phone", username)
            home.engine.report_presence(f"{username}-phone", username, "home")
        await home.settle()
        home.got.clear()
        return home

    async def test_a_quiet_phone_is_told_once_although_another_manager_is_not_reached(self):
        for failure in (403, REJECTED):
            for restart in (False, True):
                with self.subTest(failure=failure, restart=restart):
                    home = await self._household(failure)
                    await home.report("home", after=86401)
                    for _departure in range(3):
                        await home.report("away")
                        if restart:
                            await home.restart()
                        await home.report("home", after=60)
                        if restart:
                            await home.restart()
                    self.assertEqual(home.got, [("first", "auto_stale")])
                    home.replies["second"] = 200
                    await home.report("away")
                    self.assertEqual(home.got[1:], [("second", "auto_stale")] * (failure == 403))
                    self.assertIsNone(home.engine.idle_notice("auto_stale"))
                    await home.stop()

    async def test_a_blocked_notice_that_reached_one_manager_keeps_the_pause(self):
        for failure in (403, REJECTED):
            for restart in (False, True):
                with self.subTest(failure=failure, restart=restart):
                    home = await self._household(failure)
                    home.engine.unenroll("operator-phone")
                    await home.report("away")
                    told = [("first", "auto_blocked")]  # the drop itself has the same cause
                    self.assertEqual(home.got, told)
                    for state in ("home", "away"):
                        if restart:
                            await home.restart()
                        await home.report(state, after=60)
                    self.assertEqual(home.got, told)
                    home.now += 600
                    home.engine.status()
                    await home.settle()
                    self.assertEqual(home.got, [*told, ("first", "auto_blocked")])
                    await home.stop()

    async def test_the_same_block_is_told_only_to_the_phone_that_missed_it(self):
        home = await self._household()
        home.engine.unenroll("operator-phone")
        await home.report("away")
        home.engine.set_mode("disarmed", "manager")
        await home.settle()
        home.got.clear()
        home.replies["second"] = 200
        home.engine.set_mode("auto", "manager")
        await home.settle()
        self.assertEqual(home.got, [("second", "auto_blocked")])

    async def test_a_notice_that_reached_nobody_is_sent_at_the_next_departure(self):
        for kind in ("auto_stale", "auto_blocked"):
            with self.subTest(kind):
                home = await self._household()
                if kind == "auto_stale":
                    await home.report("home", after=86401)
                else:
                    home.engine.unenroll("operator-phone")
                    await home.settle()
                home.replies["first"] = 403
                await home.report("away")
                await home.report("home", after=60)
                home.got.clear()
                home.replies["first"] = 200
                await home.report("away", after=60)
                self.assertEqual(home.got.count(("first", kind)), 1)
                await home.stop()

    @contextmanager
    def _days(self, kind, replies):
        """A notice, its engine, and a worker as after each start. ``at`` holds the time since the first pass and how
        far the clock is ahead of it, and ``sent`` the token of each try."""
        self._forget()
        self._leave_a_notice(kind)
        sent, audit, at = [], mock.Mock(), SimpleNamespace(elapsed=0, ahead=0)

        async def send(destination, _alert):
            sent.append(destination.token)
            if replies[destination.token] == REJECTED:
                return push_providers.ProviderResponse(404, revoke=True)
            return push_providers.ProviderResponse(replies[destination.token])

        def worker():
            return push.PushAlarmNotifier({"fcm": SimpleNamespace(send=send)}, audit,
                                          clock=lambda: NOW + at.elapsed + at.ahead)

        with mock.patch.object(push, "_monotonic", lambda: at.elapsed):
            yield alarm.AlarmEngine(), worker, at, sent, audit

    async def _assert_a_whole_first_day(self, notifier, engine, at, sent, *, start, token="new"):
        """From ``start`` on, the registration gets a try at every pass for a day, and then one a day."""
        before = sent.count(token)
        for after, count in ((0, 1), (300, 2), (DAY - 1, 3), (DAY + 300, 3), (2 * DAY - 2, 3), (2 * DAY - 1, 4)):
            at.elapsed = start + after
            await self._tell(notifier, engine)
            self.assertEqual(sent.count(token) - before, count, f"{after} s after the first try")

    async def test_a_notice_waits_while_nobody_gets_alerts(self):
        """Nobody has registered, the only registration is signed out after a failure, or the provider refuses it
        (#769)."""
        for alert, old in product(push_providers.NOTICES, (None, 403, REJECTED)):
            with self.subTest(alert.kind, old=old):
                await self._assert_a_notice_waits(alert.kind, old)

    async def test_a_waiting_notice_has_its_whole_first_day_of_tries(self):
        """Also if the last registration went only after days of failures, if the next one comes before the first pass
        after a restart, and if the clock jumps in between."""
        for old, late, restart, jump in product((403, REJECTED), (False, True), (False, True), (0, 2 * DAY)):
            with self.subTest(old=old, late=late, restart=restart, jump=jump):
                await self._assert_a_notice_waits(alarm.PUSH_AUTO_STALE, old, late=late, restart=restart, jump=jump)

    async def _assert_a_notice_waits(self, kind, old, *, late=False, restart=False, jump=0):
        """``old`` is how the provider answers for the only registration, which is gone afterwards. ``late``: it has
        failed for two days before that."""
        replies = {"old": 403 if late else old, "new": 403}
        with self._days(kind, replies) as (engine, worker, at, sent, audit):
            notifier = worker()
            if old is not None:
                push.register_token("manager", registration("old"))
            if late:
                for at.elapsed in (0, DAY - 1):
                    await self._tell(notifier, engine)
                replies["old"], at.elapsed = old, 2 * DAY - 1  # the daily try
            await self._tell(notifier, engine)
            tries = len(sent)
            if old == 403:
                self._forget()
            with mock.patch.object(engine, "store_notice_progress", wraps=engine.store_notice_progress) as store:
                for at.elapsed in (2 * DAY + 300, 2 * DAY + 600, 3 * DAY):
                    await self._tell(notifier, engine)
            self.assertEqual(store.call_count, int(old is not None))  # once, not at every pass
            self.assertEqual(len(sent), tries)
            self.assertIsNotNone(engine.idle_notice(kind))
            at.ahead = jump
            if restart:
                notifier = worker()
            push.register_token("manager", registration("new"))
            await self._assert_a_whole_first_day(notifier, engine, at, sent, start=3 * DAY + 300)
            replies["new"] = 200
            at.elapsed += DAY
            await self._tell(notifier, engine)
        self.assertIsNone(engine.idle_notice(kind))
        revoked = int(old == REJECTED)
        self.assertEqual(audit.call_args_list, [  # once, although nobody got it at any of the passes
            mock.call(kind, sent=0, failed=int(old is not None), revoked=0 if late else revoked),
            *[mock.call(kind, sent=0, failed=1, revoked=1)] * (late and revoked),
            mock.call(kind, sent=1, failed=0, revoked=0)])

    async def test_a_new_registration_does_not_inherit_the_daily_tries(self):
        """It comes after days of failures, and no pass finds nobody: right after the provider has refused the old one,
        or between two passes."""
        revoke_rejected = push._revoke_rejected
        replaced = partial(push.register_token, "manager", registration("new", install=OTHER))

        def refused(destinations):
            revoked = revoke_rejected(destinations)
            replaced()
            return revoked

        cases = (("refused", "new", None), ("second phone", "new", replaced),
                 ("new token", "new", partial(push.register_token, "manager", registration("new"))),
                 ("new sign-in", "old", partial(push.register_token, "manager",
                                                registration("old", registration_id=OTHER))))
        for (name, token, register), restart in product(cases, (False, True)):
            replies = {"old": 403, "new": 403}
            with self.subTest(name, restart=restart), \
                    self._days(alarm.PUSH_AUTO_STALE, replies) as (engine, worker, at, sent, _audit):
                notifier = worker()
                push.register_token("manager", registration("old"))
                for at.elapsed in (0, DAY - 1):
                    await self._tell(notifier, engine)
                at.elapsed = 2 * DAY - 1  # the daily try
                if register is None:
                    replies["old"] = REJECTED
                    with mock.patch.object(push, "_revoke_rejected", refused):
                        await self._tell(notifier, engine)
                else:
                    await self._tell(notifier, engine)
                    register()
                self.assertEqual(sent, ["old"] * 3)
                if restart:
                    notifier = worker()
                await self._assert_a_whole_first_day(notifier, engine, at, sent, start=2 * DAY + 299, token=token)

    async def test_the_registrations_of_another_notice_do_not_count(self):
        """2.6.0 stores the progress of a notice alone. It leaves the registrations of an earlier one behind, if a newer
        version ran before it. After the update they must not take the first day of tries away."""
        kind = alarm.PUSH_AUTO_STALE
        for behind in (False, True):
            with self.subTest(behind=behind), self._days(kind, {"new": 403}) as (engine, worker, at, sent, _audit):
                push.register_token("manager", registration("new"))
                if behind:
                    await self._tell(worker(), engine)
                    self.assertEqual(len(engine.notice_progress(kind)[3]), 1)
                with self.sessions.begin() as session:
                    session.merge(db.AppMeta(key=alarm._NOTICE_KEYS[kind], value="next-notice"))
                    session.merge(db.AppMeta(key=alarm._PROGRESS_KEYS[kind],
                                             value=json.dumps(["next-notice", NOW, []])))
                self.assertEqual(engine.notice_progress(kind), ("next-notice", NOW, [], []))
                await self._assert_a_whole_first_day(worker(), engine, at, sent, start=2 * DAY)

    async def test_that_a_notice_waits_is_written_again_after_a_failure(self):
        """Otherwise a restart would go on with the first day of a registration that is gone."""
        with self._days(alarm.PUSH_AUTO_STALE, {"old": 403}) as (engine, worker, at, _sent, _audit):
            notifier = worker()
            push.register_token("manager", registration("old"))
            await self._tell(notifier, engine)
            self._forget()
            store, writes = engine.store_notice_progress, []

            def busy_once(*progress):
                writes.append(progress)
                if len(writes) == 1:
                    raise OSError("synthetic")
                store(*progress)

            with mock.patch.object(engine, "store_notice_progress", busy_once), \
                    self.assertLogs("hestia.alarm_push", level="WARNING"):
                for at.elapsed, count in ((300, 1), (600, 2), (900, 2)):
                    await self._tell(notifier, engine)
                    self.assertEqual(len(writes), count)
        self.assertIsNone(engine.notice_progress(alarm.PUSH_AUTO_STALE)[1])

    async def test_a_manager_who_signs_in_again_is_told_of_the_silence(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                home = await self._household()
                self._forget()  # the only manager signs out of both phones
                await home.report("home", after=86401)
                await home.report("away")
                self.assertIsNotNone(home.engine.idle_notice("auto_stale"))
                if restart:
                    await home.restart()
                push.register_token("manager", registration("first"))
                await home.settle()
                self.assertEqual(home.got, [("first", "auto_stale")])
                self.assertIsNone(home.engine.idle_notice("auto_stale"))
                for state in ("home", "away"):  # one for each silence
                    await home.report(state, after=60)
                self.assertEqual(home.got, [("first", "auto_stale")])
                await home.stop()

    async def test_a_waiting_notice_is_dropped_when_it_is_no_longer_true(self):
        home = await self._household()
        self._forget()
        await home.report("home", after=86401)
        await home.report("away")
        await home.report("home", after=60)
        push.register_token("manager", registration("first"))
        await home.settle()
        self.assertEqual(home.got, [])
        await home.report("away", after=60)  # the same silence matters again, and nobody knows of it yet
        self.assertEqual(home.got, [("first", "auto_stale")])

    async def test_a_notice_whose_situation_ends_during_its_delivery_counts_as_told(self):
        for kind in ("auto_stale", "auto_blocked"):
            with self.subTest(kind):
                home = await self._household()
                if kind == "auto_stale":
                    await home.report("home", after=86401)
                else:
                    home.engine.unenroll("operator-phone")
                    await home.settle()
                home.hold = kind
                home.engine.report_presence("manager-phone", "manager", "away")
                async with asyncio.timeout(5):
                    await home.held.wait()
                home.engine.report_presence("manager-phone", "manager", "home")
                home.release.set()
                await home.settle()
                await home.report("away", after=60)
                self.assertEqual(home.got.count(("first", kind)), 1)
                await home.stop()

    async def test_a_notice_is_retried_often_for_a_day_and_then_daily(self):
        _replies, sent, providers = self._two_phones()
        self._leave_an_idle_notice()
        engine = alarm.AlarmEngine()
        now = [NOW]
        notifier = push.PushAlarmNotifier(providers, mock.Mock(), clock=lambda: now[0])
        with mock.patch.object(push, "_monotonic", lambda: now[0] - NOW):
            for elapsed, count in ((0, 1), (300, 2), (86399, 3), (86400, 3), (2 * 86400 - 2, 3), (2 * 86400 - 1, 4),
                                   (2 * 86400 + 300, 4)):
                with self.subTest(elapsed=elapsed):
                    now[0] = NOW + elapsed
                    await self._tell(notifier, engine)
                    self.assertEqual(sent.count("second"), count)
            # A restart tries at once.
            await self._tell(push.PushAlarmNotifier(providers, mock.Mock(), clock=lambda: now[0]), engine)
        self.assertEqual((sent.count("first"), sent.count("second")), (1, 5))

    async def test_a_restart_goes_on_with_the_same_first_day(self):
        _replies, sent, providers = self._two_phones()
        self._leave_an_idle_notice()
        engine, day, at = alarm.AlarmEngine(), 86400, SimpleNamespace(elapsed=0)
        with mock.patch.object(push, "_monotonic", lambda: at.elapsed):
            for steps in (((0, 1),), ((day - 600, 2), (day - 300, 3), (day, 3), (2 * day - 301, 3), (2 * day - 300, 4))):
                notifier = push.PushAlarmNotifier(providers, mock.Mock(), clock=lambda: NOW + at.elapsed)
                for at.elapsed, count in steps:
                    with self.subTest(elapsed=at.elapsed):
                        await self._tell(notifier, engine)
                        self.assertEqual(sent.count("second"), count)

    async def test_a_jump_of_the_clock_costs_a_notice_no_try(self):
        _replies, sent, providers = self._two_phones()
        self._leave_an_idle_notice()
        engine, day, at = alarm.AlarmEngine(), 86400, SimpleNamespace(elapsed=0, ahead=0)
        with mock.patch.object(push, "_monotonic", lambda: at.elapsed):
            for steps in (
                # Ahead by two days: the first day goes on, and the daily try comes a day after the last one before it.
                ((0, 0, 1), (300, 0, 2), (600, 2 * day, 3), (day - 1, 2 * day, 4), (day, 2 * day, 4),
                 (day + 299, 2 * day, 4), (day + 300, 2 * day, 5), (day + 600, 2 * day, 5)),
                # A restart with a clock that is behind and then set right: that is a first day again, and no more.
                ((2 * day, -9 * day, 6), (2 * day + 300, 0, 7), (3 * day, 0, 8), (3 * day + 300, 0, 8)),
            ):
                notifier = push.PushAlarmNotifier(providers, mock.Mock(), clock=lambda: NOW + at.elapsed + at.ahead)
                for at.elapsed, at.ahead, count in steps:
                    with self.subTest(elapsed=at.elapsed):
                        await self._tell(notifier, engine)
                        self.assertEqual(sent.count("second"), count)

    async def test_a_failing_database_does_not_repeat_a_notice(self):
        replies, sent, providers = self._two_phones()
        self._leave_an_idle_notice()
        engine = alarm.AlarmEngine()
        notifier = push.PushAlarmNotifier(providers, mock.Mock())
        with mock.patch.object(engine, "store_notice_progress", side_effect=OSError("synthetic")), \
                self.assertLogs(push.log, "WARNING") as logs:
            await self._tell(notifier, engine)
        self.assertNotIn("synthetic", logs.output[0])
        replies["second"] = 200
        with mock.patch.object(engine, "idle_notice_sent", side_effect=OSError("synthetic")), \
                self.assertLogs(push.log, "ERROR"):
            await self._tell(notifier, engine)
        await self._tell(notifier, engine)
        self.assertCountEqual(sent, ["first", "second", "second"])
        self.assertIsNone(engine.idle_notice())

    @asynccontextmanager
    async def _working(self, notifier, engine):
        """Run both of the notifier's workers, as ``push_context`` does."""
        workers = [asyncio.create_task(run) for run in (notifier.run(), notifier.run_idle(engine, notifier.providers))]
        try:
            yield
        finally:
            for worker in workers:
                worker.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await worker

    async def test_startup_sends_an_auto_idle_notice_left_undelivered(self):
        self._leave_an_idle_notice()
        push.register_token("manager", registration("manager-token"))
        provider = SimpleNamespace(send=mock.AsyncMock(return_value=push_providers.ProviderResponse(200)))
        rt = SimpleNamespace(audit_engine=None)
        with (quiet_startup(),
              mock.patch.object(push_providers, "load_config", return_value=(None, object())),
              mock.patch.object(push_providers, "FCM", return_value=provider)):
            handle = await web.start_web(rt, "127.0.0.1", 0)
            self.addAsyncCleanup(web.stop_web, handle)
        await until(lambda: rt.alarm_engine.idle_notice() is None)
        provider.send.assert_awaited_once_with(mock.ANY, push_providers.AUTO_IDLE)

    async def test_startup_sends_push_for_an_overdue_pending_alarm(self):
        now = time.time()
        with self.sessions.begin() as session:
            session.get(db.AlarmMode, 1).mode = alarm.MODE_ARMED
            session.add(db.AlarmEventRow(id="test-overdue", node=1, kind=alarm.KIND_DOOR,
                                         occurred_at=now - 60, fire_at=now - 30, state=alarm.EVENT_PENDING))
        push.register_token("manager", registration("test-overdue-token"))
        provider = SimpleNamespace(send=mock.AsyncMock(return_value=push_providers.ProviderResponse(200)))
        rt = SimpleNamespace(audit_engine=None)
        register_budget = budget_api.register

        def register_with_startup_check(app, read_json_body, **kwargs):
            async def check_recovery(_app):
                with self.sessions() as session:
                    self.assertEqual(session.get(db.AlarmEventRow, "test-overdue").state, alarm.EVENT_FIRED)
                yield

            app.cleanup_ctx.append(check_recovery)
            register_budget(app, read_json_body, **kwargs)

        with (mock.patch.object(push_providers, "load_config", return_value=(None, object())),
              mock.patch.object(push_providers, "FCM", return_value=provider),
              mock.patch.object(budget_api, "register", side_effect=register_with_startup_check)):
            handle = await web.start_web(rt, "127.0.0.1", 0)
            self.addAsyncCleanup(web.stop_web, handle)
        async with asyncio.timeout(3):
            await rt.alarm_engine.notifier._events.join()
        provider.send.assert_awaited_once()
        self.assertEqual(provider.send.await_args.args[0].token, "test-overdue-token")
        with self.sessions() as session:
            self.assertEqual(session.get(db.AlarmEventRow, "test-overdue").state, alarm.EVENT_FIRED)

    async def test_terminal_failure_timeout_and_dispatch_error(self):
        push.register_token("manager", registration("test-token"))
        destination, = push._destinations(("fcm",))
        sender = mock.AsyncMock(return_value=push_providers.ProviderResponse(403))
        audit = mock.Mock()
        sleep = mock.AsyncMock()
        provider = SimpleNamespace(send=sender)
        notifier = push.PushAlarmNotifier({"fcm": provider}, audit, sleep=sleep)
        self.assertEqual(await notifier._send(provider, destination, push_providers.ACTIVITY), ("failed", destination))
        sender.assert_awaited_once()
        sleep.assert_not_called()

        async def stalled(_destination, _alert):
            await asyncio.Event().wait()

        sender.side_effect = stalled
        with mock.patch.object(push, "_TIMEOUT_S", 0):
            self.assertEqual(await notifier._send(provider, destination, push_providers.ACTIVITY), ("failed", destination))
        notifier = push.PushAlarmNotifier({"fcm": SimpleNamespace(send=sender)}, audit)
        notifier.notify_fired({"id": "test-event"})
        with mock.patch.object(push, "_destinations", side_effect=ValueError("synthetic failure")):
            worker = asyncio.create_task(notifier.run())
            try:
                with self.assertLogs(push.log, "ERROR") as logs:
                    async with asyncio.timeout(3):
                        await notifier._events.join()
                self.assertNotIn("synthetic failure", logs.output[0])
            finally:
                worker.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await worker
        audit.assert_called_with("test-event", dispatch_errors=1)

    async def test_concurrency_is_bounded(self):
        count = push._CONCURRENCY * 2
        for index in range(count):
            push.register_token("manager", registration(f"token-{index}", install=f"{index:08x}" + INSTALL[8:]))
        active, peak = 0, 0
        full = asyncio.Barrier(push._CONCURRENCY)

        async def send(_destination, _alert):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await full.wait()
            active -= 1
            return push_providers.ProviderResponse(200)

        audit = mock.Mock()
        notifier = push.PushAlarmNotifier({"fcm": SimpleNamespace(send=send)}, audit)
        async with asyncio.timeout(10):
            await notifier._deliver("test-event", push_providers.ACTIVITY, notifier.providers)
        self.assertEqual(peak, push._CONCURRENCY)
        audit.assert_called_once_with("test-event", sent=count, failed=0, revoked=0)

    async def test_lifecycle_and_audit(self):
        engine = alarm.AlarmEngine()
        self.addAsyncCleanup(engine.shutdown)
        original = engine.notifier
        rt = SimpleNamespace(alarm_engine=engine)
        for apns, fcm in ((None, None), (object(), None), (None, object()), (object(), object())):
            with (mock.patch.object(push_providers, "load_config", return_value=(apns, fcm)),
                  mock.patch.object(push, "_audit") as audit):
                context = push.push_context(rt, engine)
                await anext(context)
                try:
                    if apns is None and fcm is None:
                        self.assertIs(engine.notifier, original)
                    else:
                        self.assertIsInstance(engine.notifier, push.PushAlarmNotifier)
                        self.assertEqual(set(engine.notifier.providers),
                                         {name for name, cfg in (("apns", apns), ("fcm", fcm)) if cfg})
                        engine.notifier.notify_fired({"id": "test-event", "node": 1, "kind": "door"})
                        async with asyncio.timeout(3):
                            await engine.notifier._events.join()
                        audit.assert_called_once()
                        self.assertEqual(audit.call_args.args, (rt, "system", "alarm_push"))
                        self.assertEqual(json.loads(audit.call_args.kwargs["detail"]),
                                         {"sent": 0, "failed": 0, "revoked": 0})
                finally:
                    with self.assertRaises(StopAsyncIteration):
                        await anext(context)
                self.assertIs(engine.notifier, original)

    def _engine(self, clock=lambda: NOW):
        engine = alarm.AlarmEngine(sessions=self.sessions, clock=clock)
        self.addAsyncCleanup(engine.shutdown)
        return engine

    def _pending(self, *event_ids, occurred_at=NOW - 60):
        with self.sessions.begin() as session:
            session.get(db.AlarmMode, 1).mode = alarm.MODE_ARMED
            session.add_all(db.AlarmEventRow(id=event_id, node=1, kind=alarm.KIND_DOOR,
                                            state=alarm.EVENT_PENDING, occurred_at=occurred_at,
                                            fire_at=occurred_at + 30) for event_id in event_ids)

    def _owed(self):
        with self.sessions() as session:
            return {row.key.removeprefix(push._OWED_PREFIX): json.loads(row.value)
                    for row in session.scalars(select(db.AppMeta))
                    if row.key.startswith(push._OWED_PREFIX)}

    def _fire_without_announcement(self, event_ids, clock=lambda: NOW, providers=("fcm",)):
        engine = self._engine(clock)
        engine._record_fired_push = push.PushAlarmNotifier(dict.fromkeys(providers), mock.Mock()).record_fired
        for event_id in event_ids:
            payload = engine._record_completion(event_id, alarm.EVENT_FIRED)
            self.assertEqual(payload["state"], alarm.EVENT_FIRED)

    @asynccontextmanager
    async def _push_web(self, *, fcm=None, apns=None, clock=lambda: NOW, minutes=None):
        timer_patch = mock.patch.object(
            push.PushAlarmNotifier, "retry_every_minute",
            lambda notifier, timer=push.PushAlarmNotifier.retry_every_minute: timer(notifier, minutes.sleep),
        ) if minutes is not None else nullcontext()
        if minutes is not None:
            clock = lambda: minutes.now
        engine = self._engine(clock)
        rt = SimpleNamespace(alarm_engine=engine, audit_engine=None)
        with (quiet_startup(),
              timer_patch,
              mock.patch.object(push_providers, "load_config", return_value=(apns, fcm)),
              mock.patch.object(push_providers, "FCM", return_value=fcm),
              mock.patch.object(push_providers, "APNs", return_value=apns),
              mock.patch.object(push, "_audit") as audit):
            handle = await web.start_web(rt, "127.0.0.1", 0)
            try:
                yield engine, audit
            finally:
                await web.stop_web(handle)

    @staticmethod
    def _counts(audit):
        return [(call.kwargs["target"], json.loads(call.kwargs["detail"])) for call in audit.call_args_list]

    @staticmethod
    def _provider(send=None):
        return SimpleNamespace(send=mock.AsyncMock(
            return_value=push_providers.ProviderResponse(200), side_effect=send), _authorization=mock.Mock())

    async def _join_push(self, engine):
        await engine.notifier._events.join()
        await engine.notifier._replays.join()
        await engine.notifier._progress.join()

    async def test_concurrency_stop_between_fire_commit_and_send(self):
        push.register_token("manager", registration("synthetic-token"))
        provider = self._provider()
        entered, committed, draining = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        loop = asyncio.get_running_loop()
        rt = proxy.ProxyRuntime()
        engine = rt.alarm_engine = self._engine()
        rt.audit_engine = None
        config = proxy.ProxyConfig(listen_host="127.0.0.1", listen_port=0, control_host="127.0.0.1",
                                   control_port=0, web_host="127.0.0.1", web_port=0)
        start_web, complete, shutdown = web.start_web, engine._record_completion, engine.shutdown

        async def start(*args):
            handle = await start_web(*args)
            entered.set()
            return handle

        def finish(*args):
            payload = complete(*args)
            loop.call_soon_threadsafe(committed.set)
            release.wait()
            return payload

        async def stop():
            draining.set()
            await shutdown()

        async def paused_worker(_notifier):
            await asyncio.Event().wait()

        with (quiet_startup(), mock.patch.object(push_providers, "load_config", return_value=(None, provider)),
              mock.patch.object(push_providers, "FCM", return_value=provider),
              mock.patch.object(web, "start_web", side_effect=start),
              mock.patch.object(engine, "_record_completion", side_effect=finish),
              mock.patch.object(engine, "shutdown", side_effect=stop),
              mock.patch.object(push.PushAlarmNotifier, "run", paused_worker), mock.patch.object(push, "_DRAIN_S", 0)):
            running = asyncio.create_task(proxy._serve(rt, config))
            try:
                await entered.wait()
                self._pending("committed")
                engine._schedule_fire("committed", alarm._monotonic())
                await committed.wait()
                self.assertEqual(set(self._owed()), {"committed"})
                running.cancel()
                await draining.wait()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await running
            finally:
                release.set()
                if not running.done():
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
        self.assertEqual(set(self._owed()), {"committed"})
        provider.send.assert_not_awaited()
        async with self._push_web(fcm=provider) as (restarted, _audit):
            await self._join_push(restarted)
        provider.send.assert_awaited_once()
        self.assertEqual(self._owed(), {})

    async def test_concurrency_drains_inflight_and_queued_alarms(self):
        push.register_token("manager", registration("synthetic-token"))
        sending, release, draining = asyncio.Event(), asyncio.Event(), asyncio.Event()
        real_drain = push.PushAlarmNotifier.drain

        async def send(_destination, _alert):
            sending.set()
            await release.wait()
            return push_providers.ProviderResponse(200)

        async def drain(notifier):
            self.assertTrue(engine._stopping)
            draining.set()
            await real_drain(notifier)

        provider = self._provider(send)
        with mock.patch.object(push.PushAlarmNotifier, "drain", drain):
            web_context = self._push_web(fcm=provider)
            engine, audit = await web_context.__aenter__()
            self._pending("inflight", "queued")
            for event_id in ("inflight", "queued"):
                engine._complete(event_id, alarm.EVENT_FIRED)
            stopping = asyncio.create_task(web_context.__aexit__(None, None, None))
            try:
                await sending.wait()
                await draining.wait()
            finally:
                release.set()
                await stopping
        self.assertEqual(self._counts(audit), [
            ("inflight", {"sent": 1, "failed": 0, "revoked": 0}),
            ("queued", {"sent": 1, "failed": 0, "revoked": 0}),
        ])
        self.assertEqual(self._owed(), {})

    async def test_concurrency_restart_during_backoff_keeps_successful_registration_progress(self):
        push.register_token("manager", registration("successful-token"))
        push.register_token("manager", registration("retry-token", install=OTHER))
        backed_off, persisted = asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()
        real_write = push._write_progress

        def write(sessions, event_id, registration_key):
            real_write(sessions, event_id, registration_key)
            loop.call_soon_threadsafe(persisted.set)

        async def send(destination, _alert):
            return push_providers.ProviderResponse(503 if destination.token == "retry-token" else 200)

        async def backoff(_delay):
            backed_off.set()
            await asyncio.Event().wait()

        provider = self._provider(send)
        with mock.patch.object(push, "_write_progress", side_effect=write), mock.patch.object(push, "_DRAIN_S", 0):
            async with self._push_web(fcm=provider) as (engine, audit):
                engine.notifier._sleep = backoff
                self._pending("partially-sent")
                engine._complete("partially-sent", alarm.EVENT_FIRED)
                await backed_off.wait()
                await persisted.wait()
                [remaining] = self._owed()["partially-sent"][1]
                self.assertEqual(remaining, push._destination_key(push._destinations(("fcm",))[1]))
            audit.assert_not_called()
        self.assertEqual(provider.send.await_count, 2)

        restarted = self._provider()
        async with self._push_web(fcm=restarted) as (engine, audit):
            await self._join_push(engine)
        restarted.send.assert_awaited_once()
        self.assertEqual(restarted.send.await_args.args[0].token, "retry-token")
        self.assertEqual(self._counts(audit), [("partially-sent", {"sent": 1, "failed": 0, "revoked": 0})])
        self.assertEqual(self._owed(), {})

    async def test_crash_leaves_two_fired_alarms_and_recovery_fires_another(self):
        push.register_token("manager", registration("synthetic-token"))
        self._pending("first", "second", "due")
        child = await asyncio.create_subprocess_exec(sys.executable, "-W", "ignore", "-c", """
import asyncio
import os
from hestia import alarm, alarm_push

async def crash_after_fire():
    engine = alarm.AlarmEngine(clock=lambda: 1_700_000_000.0)
    notifier = alarm_push.PushAlarmNotifier({"fcm": None}, None)
    engine._record_fired_push = notifier.record_fired
    for event_id in ("first", "second"):
        assert engine._record_completion(event_id, alarm.EVENT_FIRED)["state"] == alarm.EVENT_FIRED
    os._exit(17)

asyncio.run(crash_after_fire())
""")
        self.assertEqual(await child.wait(), 17)
        self.assertEqual(set(self._owed()), {"first", "second"})
        provider = self._provider()
        async with self._push_web(fcm=provider) as (engine, audit):
            await self._join_push(engine)
        self.assertEqual(provider.send.await_count, 3)
        self.assertCountEqual([event_id for event_id, _ in self._counts(audit)], ["first", "second", "due"])
        self.assertEqual(self._owed(), {})

    async def test_restart_drops_old_acknowledged_and_missing_events(self):
        push.register_token("manager", registration("synthetic-token"))
        self._pending("limit", "expired", "acknowledged", "missing", "cancelled", occurred_at=NOW - 7200)
        self._fire_without_announcement(("expired",), lambda: NOW - 2)
        self._fire_without_announcement(("limit", "acknowledged", "missing", "cancelled"))
        self._engine().ack_event("acknowledged", "manager")
        with self.sessions.begin() as session:
            session.execute(delete(db.AlarmEventRow).where(db.AlarmEventRow.id == "missing"))
            session.get(db.AlarmEventRow, "cancelled").state = alarm.EVENT_CANCELLED
        provider = self._provider()
        with self.assertLogs(push.log, "INFO") as logs:
            async with self._push_web(fcm=provider, clock=lambda: NOW + 3599) as (engine, audit):
                await self._join_push(engine)
        provider.send.assert_awaited_once()
        self.assertCountEqual(self._counts(audit), [
            ("limit", {"sent": 1, "failed": 0, "revoked": 0}),
            ("expired", {"dropped": 1}),
            ("acknowledged", {"dropped": 1}),
            ("missing", {"dropped": 1}),
            ("cancelled", {"dropped": 1}),
        ])
        for reason in ("event expired", "event acknowledged", "event missing"):
            self.assertTrue(any(reason in line for line in logs.output), logs.output)
        self.assertEqual(self._owed(), {})

    async def test_replay_skips_revoked_registrations_and_a_phone_taken_over_by_another_manager(self):
        phone = registration("a" * 64, provider="apns", env="sandbox", registration_id=INSTALL, install=OTHER)
        push.register_token("manager", phone)
        push.register_token("manager", registration("revoked-token"))
        push.register_token("manager", registration("still-registered-token", install=OTHER))
        self._pending("before-takeover")
        self._fire_without_announcement(("before-takeover",), providers=("apns", "fcm"))
        push.unregister_install("manager", INSTALL)
        self.assertTrue(push.register_token("other-manager", phone.model_copy(update={"registration_id": OTHER})))
        apns, fcm = self._provider(), self._provider()
        async with self._push_web(apns=apns, fcm=fcm) as (engine, _audit):
            await self._join_push(engine)
        apns.send.assert_not_awaited()
        fcm.send.assert_awaited_once()
        self.assertEqual(fcm.send.await_args.args[0].token, "still-registered-token")
        self.assertEqual(self._owed(), {})

    async def test_replay_rechecks_registration_when_it_is_replaced_after_selection(self):
        push.register_token("manager", registration("first-token", install=OTHER))
        push.register_token("manager", registration("old-token", registration_id=INSTALL))
        self._pending("before-replacement")
        self._fire_without_announcement(("before-replacement",))

        async def send(_destination, _alert):
            push.register_token("manager", registration("new-token", registration_id=OTHER))
            return push_providers.ProviderResponse(200)

        provider = self._provider(send)
        with mock.patch.object(push, "_CONCURRENCY", 1):
            async with self._push_web(fcm=provider) as (engine, _audit):
                await self._join_push(engine)
        provider.send.assert_awaited_once()
        self.assertEqual(provider.send.await_args.args[0].token, "first-token")
        self.assertEqual(self._owed(), {})

    async def test_fire_without_push_config_is_not_replayed_when_push_is_enabled(self):
        self._pending("no-push")
        async with self._push_web():
            with self.sessions() as session:
                self.assertEqual(session.get(db.AlarmEventRow, "no-push").state, alarm.EVENT_FIRED)
        self.assertEqual(self._owed(), {})

        push.register_token("manager", registration("synthetic-token"))
        provider = self._provider()
        async with self._push_web(fcm=provider) as (engine, audit):
            await self._join_push(engine)
        provider.send.assert_not_awaited()
        audit.assert_not_called()

    async def test_concurrency_burst_beyond_previous_queue_capacity_delivers_every_alarm(self):
        push.register_token("manager", registration("synthetic-token"))
        started, release = asyncio.Event(), asyncio.Event()

        async def send(_destination, _alert):
            started.set()
            await release.wait()
            return push_providers.ProviderResponse(200)

        provider = self._provider(send)
        event_ids = [f"burst-{index}" for index in range(66)]
        async with self._push_web(fcm=provider) as (engine, audit):
            self._pending(*event_ids)
            engine._complete(event_ids[0], alarm.EVENT_FIRED)
            await started.wait()
            try:
                for event_id in event_ids[1:]:
                    engine._complete(event_id, alarm.EVENT_FIRED)
                self.assertEqual(set(self._owed()), set(event_ids))
            finally:
                release.set()
            await self._join_push(engine)
        self.assertEqual(provider.send.await_count, len(event_ids))
        self.assertEqual([event_id for event_id, _ in self._counts(audit)], event_ids)
        self.assertEqual(self._owed(), {})

    async def test_concurrency_blocked_progress_does_not_delay_sends(self):
        push.register_token("manager", registration("synthetic-token"))
        writing, sent = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        write_progress = push._write_progress

        def write(sessions, event_id, registration_key):
            if event_id == "blocked" and registration_key is not None and not release.is_set():
                loop.call_soon_threadsafe(writing.set)
                release.wait()
                raise SQLAlchemyError("synthetic progress failure")
            write_progress(sessions, event_id, registration_key)

        def send(_destination, _alert):
            sent.set()
            return push_providers.ProviderResponse(200)

        provider = self._provider(send)
        with mock.patch.object(push, "_write_progress", side_effect=write), self.assertLogs(push.log, "WARNING") as logs:
            async with self._push_web(fcm=provider) as (engine, _audit):
                self._pending("blocked", "next")
                engine._complete("blocked", alarm.EVENT_FIRED)
                await writing.wait()
                try:
                    sent.clear()
                    engine._complete("next", alarm.EVENT_FIRED)
                    await sent.wait()
                    self.assertEqual(set(self._owed()), {"blocked", "next"})
                finally:
                    release.set()
                await self._join_push(engine)
        self.assertIn("Alarm push progress not stored for blocked", logs.output[0])
        self.assertEqual(provider.send.await_count, 2)
        self.assertEqual(self._owed(), {})

    async def test_obligation_write_failure_preserves_fired_event_and_live_push(self):
        push.register_token("manager", registration("synthetic-token"))
        provider = self._provider()
        async with self._push_web(fcm=provider) as (engine, _audit):
            self._pending("sql-failure", "runtime-failure")
            record = engine._record_fired_push

            for event_id, error in (
                ("sql-failure", SQLAlchemyError("synthetic outbox failure")),
                ("runtime-failure", RuntimeError("synthetic non-db failure")),
            ):
                def fail(session, eid, now, err=error):
                    record(session, eid, now)
                    session.flush()
                    raise err

                with mock.patch.object(engine, "_record_fired_push", side_effect=fail), \
                        self.assertLogs(alarm.log, "ERROR"):
                    engine._complete(event_id, alarm.EVENT_FIRED)
                self.assertEqual(self._owed(), {})
                with self.sessions() as session:
                    self.assertEqual(session.get(db.AlarmEventRow, event_id).state, alarm.EVENT_FIRED)
            await self._join_push(engine)
        self.assertEqual(provider.send.await_count, 2)

    async def test_sqlite_full_allows_the_fire_alone_in_recovery_and_in_the_worker(self):
        push.register_token("manager", registration("synthetic-token"))
        self._pending("overdue", "live")
        db_engine, _ = db.init_db()
        with db_engine.connect() as connection:
            page_size = connection.exec_driver_sql("PRAGMA page_size").scalar_one()
        # A registration snapshot larger than a page needs an overflow page even in an empty app_meta table.
        with self.sessions.begin() as session:
            session.add_all(db.PushToken(username="manager", platform="android", provider="fcm",
                                         token=f"synthetic-{index}", device_install_id=f"install-{index}",
                                         last_seen_at=NOW) for index in range(page_size // 64 + 1))
            session.get(db.AlarmEventRow, "live").fire_at = NOW + 60
        expected_destinations = len(push._destinations(("fcm",)))
        with db_engine.connect() as connection:
            connection.exec_driver_sql("VACUUM")
            pages = connection.exec_driver_sql("PRAGMA page_count").scalar_one()
            self.assertEqual(connection.exec_driver_sql("PRAGMA freelist_count").scalar_one(), 0)

        errors = []

        @db_event.listens_for(db_engine, "checkout")
        def limit(connection, *_):
            connection.execute(f"PRAGMA max_page_count={pages}")

        @db_event.listens_for(db_engine, "handle_error")
        def failed(context):
            errors.append(context.original_exception.sqlite_errorcode)

        provider = self._provider()
        with self.assertLogs(alarm.log, "ERROR") as logs:
            async with self._push_web(fcm=provider) as (engine, audit):
                await engine._complete_in_worker("live")
                await self._join_push(engine)
                self.assertEqual({row["state"] for row in engine.list_events()["events"]}, {alarm.EVENT_FIRED})
        self.assertEqual(errors, [sqlite3.SQLITE_FULL] * 2)
        self.assertEqual(sum("without storing" in line for line in logs.output), 2)
        self.assertCountEqual([event_id for event_id, _ in self._counts(audit)], ["overdue", "live"])
        self.assertEqual(provider.send.await_count, 2 * expected_destinations)
        self.assertEqual(self._owed(), {})

    async def test_busy_recovery_retries_with_the_row_then_reserves_attempts_for_the_fire(self):
        push.register_token("manager", registration("synthetic-token"))
        self._pending("busy")
        provider = self._provider()
        attempts = []
        started = threading.Event()
        self.addCleanup(started.set)
        locked = sqlite3.OperationalError("locked")
        locked.sqlite_errorcode = sqlite3.SQLITE_LOCKED_SHAREDCACHE
        busy = sqlite3.OperationalError("busy")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        commit = alarm.AlarmEngine._commit_completion

        def contend(engine, event_id, state, record_push):
            attempts.append(record_push is not None)
            if len(attempts) == 1:
                raise OperationalError("INSERT", {}, locked)
            started.wait()
            if len(attempts) < 5:
                raise busy
            return commit(engine, event_id, state, record_push)

        with (mock.patch.object(alarm.AlarmEngine, "_commit_completion", contend),
              mock.patch.object(alarm, "WRITE_RETRY_S", 0), mock.patch.object(alarm, "WRITE_ATTEMPTS", 4),
              self.assertLogs(alarm.log, "ERROR")):
            async with self._push_web(fcm=provider) as (engine, _audit):
                started.set()
                await engine._pending["busy"]
                await self._join_push(engine)
        self.assertEqual(attempts, [True, True, True, False, False])
        provider.send.assert_awaited_once()
        self.assertEqual(self._owed(), {})

    async def test_commit_failure_rechecks_the_event_and_propagates_an_unwritable_fire(self):
        engine = self._engine()
        engine._record_fired_push = mock.Mock()
        self._pending("unwritable")
        with mock.patch.object(engine, "_commit_completion", side_effect=[SQLAlchemyError(), None]):
            self.assertIsNone(engine._record_completion("unwritable", alarm.EVENT_FIRED))
        full = sqlite3.OperationalError("database or disk is full")
        full.sqlite_errorcode = sqlite3.SQLITE_FULL
        full_op = OperationalError("UPDATE", {}, full)
        with mock.patch.object(engine, "_commit_completion", side_effect=full_op) as commit:
            with self.assertRaises(OperationalError):
                engine.recover()
            self.assertEqual(commit.call_count, 2)
            commit.reset_mock()
            with self.assertRaises(OperationalError):
                await engine._persist_completion("unwritable")
            # Non-busy OperationalError (SQLITE_FULL) falls back once without spinning through busy retries.
            self.assertEqual(commit.call_count, 2)

    async def test_owed_lookup_failure_does_not_prevent_live_push(self):
        provider = self._provider()
        push.register_token("manager", registration("synthetic-token"))
        with mock.patch.object(push, "_owed_ids", side_effect=SQLAlchemyError), self.assertLogs(push.log, "WARNING"):
            async with self._push_web(fcm=provider) as (engine, _audit):
                self._pending("live")
                engine._complete("live", alarm.EVENT_FIRED)
                await self._join_push(engine)
        provider.send.assert_awaited_once()
        self.assertEqual(self._owed(), {})

    async def test_restart_offline_then_recover_in_the_same_run_with_a_rotated_token(self):
        push.register_token("manager", registration("first-token", registration_id=INSTALL))
        self._pending("offline")
        self._fire_without_announcement(("offline",))
        minutes = Minutes()
        provider = self._provider([OSError("offline"), push_providers.ProviderResponse(200)])
        async with self._push_web(fcm=provider, minutes=minutes) as (engine, audit):
            await self._join_push(engine)
            self.assertIn("offline", self._owed())
            push.register_token("manager", registration("replacement-token", registration_id=INSTALL))
            await minutes.advance()
            await self._join_push(engine)
            await minutes.advance()
            await self._join_push(engine)
        self.assertEqual([call.args[0].token for call in provider.send.await_args_list],
                         ["first-token", "replacement-token"])
        self.assertEqual(self._counts(audit), [
            ("offline", {"sent": 0, "failed": 1, "revoked": 0}),
            ("offline", {"sent": 1, "failed": 0, "revoked": 0}),
        ])
        self.assertEqual(self._owed(), {})

    async def test_failed_live_send_stops_on_acknowledgement_or_at_one_hour(self):
        push.register_token("manager", registration("synthetic-token"))
        provider = self._provider(OSError("offline"))
        minutes = Minutes()
        async with self._push_web(fcm=provider, minutes=minutes) as (engine, audit):
            self._pending("ack", "expire")
            for event_id in ("ack", "expire"):
                engine._complete(event_id, alarm.EVENT_FIRED)
            await self._join_push(engine)
            self.assertEqual(set(self._owed()), {"ack", "expire"})
            engine.ack_event("ack", "manager")
            with self.assertLogs(push.log, "WARNING") as logs:
                await minutes.advance(3599)
                await self._join_push(engine)
                self.assertEqual(set(self._owed()), {"expire"})
                await minutes.advance(1)
                await self._join_push(engine)
        self.assertEqual(provider.send.await_count, 3)
        self.assertIn("acknowledged", logs.output[0])
        self.assertIn("expired", logs.output[1])
        self.assertEqual([event_id for event_id, counts in self._counts(audit) if counts.get("dropped")],
                         ["ack", "expire"])
        self.assertEqual(self._owed(), {})

    async def test_concurrency_live_alarm_during_a_stalled_replay(self):
        push.register_token("manager", registration("synthetic-token"))
        self._pending("replay")
        self._fire_without_announcement(("replay",))
        stalled, release = asyncio.Event(), asyncio.Event()

        async def send(_destination, _alert):
            if not stalled.is_set():
                stalled.set()
                await release.wait()
            return push_providers.ProviderResponse(200)

        provider = self._provider(send)
        async with self._push_web(fcm=provider) as (engine, audit):
            await stalled.wait()
            try:
                self._pending("live")
                engine._complete("live", alarm.EVENT_FIRED)
                await engine.notifier._events.join()
                self.assertEqual(self._counts(audit), [("live", {"sent": 1, "failed": 0, "revoked": 0})])
            finally:
                release.set()
            await self._join_push(engine)
        self.assertEqual(provider.send.await_count, 2)
        self.assertEqual(self._owed(), {})

    async def test_concurrency_failed_progress_is_retried_without_repeating_successes(self):
        push.register_token("manager", registration("success"))
        push.register_token("manager", registration("retry", install=OTHER))
        minutes = Minutes()
        failed, retrying = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        loop = asyncio.get_running_loop()
        write_progress = push._write_progress
        writes = []

        busy_orig = sqlite3.OperationalError("database is locked")
        busy_orig.sqlite_errorcode = sqlite3.SQLITE_BUSY
        busy_error = OperationalError("UPDATE", {}, busy_orig)

        def write(sessions, event_id, key):
            writes.append(key)
            if len(writes) == 1:
                loop.call_soon_threadsafe(failed.set)
                raise busy_error
            loop.call_soon_threadsafe(retrying.set)
            release.wait()
            write_progress(sessions, event_id, key)

        async def send(destination, _alert):
            if destination.token == "retry":
                raise OSError("offline")
            return push_providers.ProviderResponse(200)

        provider = self._provider(send)
        with (mock.patch.object(push, "_write_progress", side_effect=write),
              mock.patch.object(alarm, "WRITE_RETRY_S", 0), self.assertLogs(alarm.log, "WARNING")):
            async with self._push_web(fcm=provider, minutes=minutes) as (engine, _audit):
                self._pending("progress")
                engine._complete("progress", alarm.EVENT_FIRED)
                await engine.notifier._events.join()
                await failed.wait()
                await retrying.wait()
                try:
                    await minutes.advance()
                    await engine.notifier._replays.join()
                    self.assertEqual(len(self._owed()["progress"][1]), 2)
                finally:
                    release.set()
                await self._join_push(engine)
        self.assertEqual(writes, [writes[0]] * 2)
        self.assertCountEqual([call.args[0].token for call in provider.send.await_args_list],
                              ["success", "retry", "retry"])
        self.assertEqual(len(self._owed()["progress"][1]), 1)
        recovered = self._provider()
        async with self._push_web(fcm=recovered) as (engine, _audit):
            await self._join_push(engine)
        recovered.send.assert_awaited_once()
        self.assertEqual(recovered.send.await_args.args[0].token, "retry")
        self.assertEqual(self._owed(), {})

    async def test_concurrency_busy_sqlite_progress_retries_and_prevents_duplicate_on_restart(self):
        push.register_token("manager", registration("synthetic-token"))
        busy_hit = asyncio.Event()
        loop = asyncio.get_running_loop()
        real_write = push._write_progress
        attempts = 0

        def observed_write(sessions, event_id, registration_key):
            nonlocal attempts
            attempts += 1
            try:
                real_write(sessions, event_id, registration_key)
            except Exception:
                loop.call_soon_threadsafe(busy_hit.set)
                raise

        locker = sqlite3.connect(db.db_path(), isolation_level=None)
        self.addCleanup(locker.close)
        locked = False

        async def send(_destination, _alert):
            nonlocal locked
            locker.execute("BEGIN IMMEDIATE")
            locked = True
            return push_providers.ProviderResponse(200)

        provider = self._provider(send)
        with (mock.patch.object(push, "_write_progress", side_effect=observed_write),
              mock.patch.object(alarm, "WRITE_RETRY_S", 0.05), self.assertLogs(alarm.log, "WARNING")):
            async with self._push_web(fcm=provider) as (engine, _audit):
                self._pending("busy-progress")
                try:
                    engine._complete("busy-progress", alarm.EVENT_FIRED)
                    await asyncio.wait_for(busy_hit.wait(), 5)
                finally:
                    if locked:
                        locker.execute("ROLLBACK")
                await self._join_push(engine)
        self.assertGreaterEqual(attempts, 2)
        provider.send.assert_awaited_once()
        self.assertEqual(self._owed(), {})
        restarted = self._provider()
        async with self._push_web(fcm=restarted) as (engine, _audit):
            await self._join_push(engine)
        restarted.send.assert_not_awaited()

    async def test_owed_registrations_leave_only_on_success_permanent_rejection_or_lost_entitlement(self):
        # Zero entitled registrations writes no owed row.
        push.register_token("operator", registration("unentitled-token"))
        self._pending("nobody-entitled")
        self._fire_without_announcement(("nobody-entitled",))
        self.assertEqual(self._owed(), {})

        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
            session.add_all([
                db.PermissionGrant(username="manager", permission_id=alarm.PERMISSION_VIEW),
                db.PermissionGrant(username="other-manager", permission_id=alarm.PERMISSION_VIEW),
                db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_VIEW),
            ])
        push.register_token("manager", registration("transient-token", install=INSTALL))
        push.register_token("other-manager", registration("rejected-token", install=INSTALL))
        push.register_token("member", registration("member-token", install=INSTALL))
        self._pending("mixed", "bulk-ack")
        self._fire_without_announcement(("mixed", "bulk-ack"))
        # Unentitled operator is omitted from the owed row at fire time.
        self.assertEqual(len(self._owed()["mixed"][1]), 3)

        attempts = {"transient-token": 0}

        async def send(destination, _alert):
            if destination.token == "rejected-token":
                return push_providers.ProviderResponse(404, revoke=True)
            if destination.token == "transient-token":
                attempts["transient-token"] += 1
                if attempts["transient-token"] < 4:
                    raise OSError("temporary outage")
                return push_providers.ProviderResponse(200)
            raise OSError("temporary outage")

        minutes = Minutes()
        provider = self._provider(send)
        async with self._push_web(fcm=provider, minutes=minutes) as (engine, _audit):
            await self._join_push(engine)
            # Permanent rejection revoked the token and left both owed rows; transient failures remain.
            self.assertEqual(len(self._owed()["mixed"][1]), 2)
            self.assertEqual(len(self._owed()["bulk-ack"][1]), 2)
            self.assertNotIn("other-manager", [row.username for row in self._active()])
            # Revoke member's alarm.view and bulk-ack the second event before the next minute retry.
            with self.sessions.begin() as session:
                session.execute(delete(db.PermissionGrant).where(
                    db.PermissionGrant.username == "member", db.PermissionGrant.permission_id == alarm.PERMISSION_VIEW,
                ))
            engine.ack_events_through("bulk-ack", "manager", lambda _session: None)
            await minutes.advance()
            await self._join_push(engine)
            # Member left the owed row because they lost entitlement; bulk-ack dropped; only manager remains.
            self.assertEqual(set(self._owed()), {"mixed"})
            self.assertEqual(list(self._owed()["mixed"][1]),
                             [push._destination_key(push._destinations(("fcm",))[0])])
            # Even if member regains alarm.view later, they do not receive the previously dropped alert.
            with self.sessions.begin() as session:
                session.add(db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_VIEW))
            await minutes.advance()
            await self._join_push(engine)
        self.assertEqual(self._owed(), {})
        sent_tokens = [call.args[0].token for call in provider.send.await_args_list]
        self.assertEqual(sent_tokens.count("rejected-token"), 1)  # permanently rejected and revoked; never retried
        self.assertEqual(sent_tokens.count("member-token"), 2)  # never sent again after losing entitlement
        self.assertEqual(sent_tokens.count("transient-token"), 4)  # 1 for bulk-ack + 3 for mixed

    async def test_registration_key_survives_token_rotation_without_matching_another_person(self):
        for reg_id in (INSTALL, None):
            with self.subTest(registration_id=reg_id):
                kwargs = {"registration_id": reg_id} if reg_id is not None else {}
                first = registration("a" * 64, provider="apns", env="sandbox", **kwargs)
                push.register_token("manager", first, now=1.0)
                [before] = push._destinations(("apns",))
                event_id = f"rotate-{reg_id or 'legacy'}"
                self._pending(event_id)
                self._fire_without_announcement((event_id,), providers=("apns",))
                # Token rotation allocates a new PushToken row id but preserves the registration key.
                rotated = registration("b" * 64, provider="apns", env="sandbox", **kwargs)
                push.register_token("manager", rotated, now=2.0)
                [after] = push._destinations(("apns",))
                self.assertNotEqual(before.id, after.id)
                self.assertEqual(push._destination_key(before), push._destination_key(after))
                # Another person on the exact same phone/token/registration_id must never match.
                self.assertNotEqual(
                    push._registration_key("apns", "manager", INSTALL, reg_id),
                    push._registration_key("apns", "other-manager", INSTALL, reg_id),
                )
                apns = self._provider()
                async with self._push_web(apns=apns) as (engine, _audit):
                    await self._join_push(engine)
                apns.send.assert_awaited_once()
                self.assertEqual(apns.send.await_args.args[0].token, "b" * 64)
                self.assertEqual(self._owed(), {})
                # Now verify takeover by another person with identical registration_id=None/INSTALL never delivers.
                takeover_event = f"takeover-{reg_id or 'legacy'}"
                self._pending(takeover_event)
                self._fire_without_announcement((takeover_event,), providers=("apns",))
                self.assertTrue(push.register_token("other-manager", rotated, now=3.0))
                apns_after = self._provider()
                async with self._push_web(apns=apns_after) as (engine, _audit):
                    await self._join_push(engine)
                apns_after.send.assert_not_awaited()
                self.assertEqual(self._owed(), {})
                self._forget()

    async def test_concurrency_blocked_replay_executor_does_not_delay_live_alarm(self):
        push.register_token("manager", registration("synthetic-token"))
        self._pending("slow-replay")
        self._fire_without_announcement(("slow-replay",))
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        entered = asyncio.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        replay_threads = []
        real_replay = push._replay_registrations

        def blocked_replay(*args, **kwargs):
            replay_threads.append(threading.current_thread().name)
            loop.call_soon_threadsafe(entered.set)
            release.wait()
            return real_replay(*args, **kwargs)

        provider = self._provider()
        with mock.patch.object(push, "_replay_registrations", side_effect=blocked_replay):
            async with self._push_web(fcm=provider) as (engine, audit):
                await asyncio.wait_for(entered.wait(), 3)
                try:
                    self._pending("urgent-live")
                    engine._complete("urgent-live", alarm.EVENT_FIRED)
                    await asyncio.wait_for(engine.notifier._events.join(), 3)
                    self.assertEqual(self._counts(audit), [("urgent-live", {"sent": 1, "failed": 0, "revoked": 0})])
                finally:
                    release.set()
                await self._join_push(engine)
        self.assertTrue(any(name.startswith("hestia-push-replay") for name in replay_threads), replay_threads)
        self.assertEqual(provider.send.await_count, 2)
        self.assertEqual(self._owed(), {})

    async def test_malformed_rows_are_removed_with_one_content_free_log_each(self):
        invalid = ["synthetic-content", "null", "[]", "[false, {}]", "[NaN, {}]", "[-1, {}]",
                   f"[{10 ** 400}, {{}}]", "[123, []]", '[123, {"synthetic-content": 1}]',
                   json.dumps([NOW, {"a" * 64: False}])]
        with self.sessions.begin() as session:
            session.add_all(db.AppMeta(key=f"{push._OWED_PREFIX}synthetic-key-{i}", value=value)
                            for i, value in enumerate(invalid))
        provider = self._provider()
        with self.assertLogs(push.log, "WARNING") as logs:
            async with self._push_web(fcm=provider) as (engine, audit):
                await self._join_push(engine)
        provider.send.assert_not_awaited()
        self.assertEqual(len(logs.output), len(invalid))
        self.assertTrue(all(
            "malformed row" in line and "synthetic-content" not in line and "synthetic-key-" not in line
            for line in logs.output
        ))
        self.assertEqual([counts for _, counts in self._counts(audit)], [{"dropped": 1}] * len(invalid))
        self.assertEqual(self._owed(), {})

    async def test_live_delivery_without_a_persisted_row_does_not_create_one_on_retry(self):
        push.register_token("manager", registration("ok-token"))
        push.register_token("manager", registration("retry-token", install=OTHER))
        minutes = Minutes()
        attempts = {"retry-token": 0}

        async def send(destination, _alert):
            if destination.token == "retry-token":
                attempts["retry-token"] += 1
                if attempts["retry-token"] == 1:
                    raise OSError("offline")
            return push_providers.ProviderResponse(200)

        provider = self._provider(send)
        async with self._push_web(fcm=provider, minutes=minutes) as (engine, audit):
            self._pending("no-row")
            with mock.patch.object(engine, "_record_fired_push", side_effect=SQLAlchemyError("synthetic disk full")), \
                    self.assertLogs(alarm.log, "ERROR"):
                engine._complete("no-row", alarm.EVENT_FIRED)
            await self._join_push(engine)
            self.assertEqual(self._owed(), {})
            await minutes.advance()
            await self._join_push(engine)
        sent_tokens = [call.args[0].token for call in provider.send.await_args_list]
        self.assertEqual(sent_tokens.count("ok-token"), 1)
        self.assertEqual(sent_tokens.count("retry-token"), 2)
        self.assertEqual(self._counts(audit), [
            ("no-row", {"sent": 1, "failed": 1, "revoked": 0}),
            ("no-row", {"sent": 1, "failed": 0, "revoked": 0}),
        ])
        self.assertEqual(self._owed(), {})

    async def test_in_memory_fallback_retry_stops_on_ack_expiry_missing_and_recovers_dispatch_error(self):
        push.register_token("manager", registration("synthetic-token"))
        minutes = Minutes()
        fail_destinations = True
        real_destinations = push._destinations

        def destinations(*args, **kwargs):
            nonlocal fail_destinations
            if fail_destinations:
                fail_destinations = False
                raise SQLAlchemyError("synthetic lookup error")
            return real_destinations(*args, **kwargs)

        provider = self._provider(OSError("offline"))
        async with self._push_web(fcm=provider, minutes=minutes) as (engine, audit):
            self._pending("ack-mem", "expire-mem", "missing-mem", "dispatch-mem")
            with mock.patch.object(engine, "_record_fired_push", side_effect=SQLAlchemyError("synthetic")), \
                    self.assertLogs(alarm.log, "ERROR"):
                for event_id in ("ack-mem", "expire-mem", "missing-mem"):
                    engine._complete(event_id, alarm.EVENT_FIRED)
                await self._join_push(engine)
                with mock.patch.object(push, "_destinations", side_effect=destinations), \
                        self.assertLogs(push.log, "ERROR"):
                    engine._complete("dispatch-mem", alarm.EVENT_FIRED)
                    await self._join_push(engine)
            with self.sessions.begin() as session:
                session.add(db.AlarmEventRow(
                    id="legacy-no-fire-at", node=1, kind=alarm.KIND_DOOR,
                    occurred_at=NOW, fire_at=None, state=alarm.EVENT_FIRED,
                ))
            engine.notifier.notify_fired({"id": "legacy-no-fire-at"})
            await self._join_push(engine)
            self.assertEqual(self._owed(), {})
            engine.ack_event("ack-mem", "manager")
            with self.sessions.begin() as session:
                session.execute(delete(db.AlarmEventRow).where(db.AlarmEventRow.id == "missing-mem"))
            provider.send.side_effect = lambda _d, _a: push_providers.ProviderResponse(200)
            with self.assertLogs(push.log, "WARNING") as logs:
                await minutes.advance(3599)
                await self._join_push(engine)
                # expire-mem and legacy-no-fire-at succeeded at 3599s; dispatch-mem retried and succeeded too.
                # Verify an unacknowledged rowless event expires at 3600s.
                self._pending("expire-at-hour")
                provider.send.side_effect = OSError("offline")
                with mock.patch.object(engine, "_record_fired_push", side_effect=SQLAlchemyError("synthetic")), \
                        self.assertLogs(alarm.log, "ERROR"):
                    engine._complete("expire-at-hour", alarm.EVENT_FIRED)
                await self._join_push(engine)
                await minutes.advance(3600)
                await self._join_push(engine)
        dropped = [event_id for event_id, counts in self._counts(audit) if counts.get("dropped")]
        self.assertCountEqual(dropped, ["ack-mem", "missing-mem", "expire-at-hour"])
        self.assertTrue(any("event acknowledged" in line for line in logs.output), logs.output)
        self.assertTrue(any("event missing" in line for line in logs.output), logs.output)
        self.assertTrue(any("event expired" in line for line in logs.output), logs.output)
        self.assertIn(("dispatch-mem", {"sent": 1, "failed": 0, "revoked": 0}), self._counts(audit))
        self.assertIn(("legacy-no-fire-at", {"sent": 1, "failed": 0, "revoked": 0}), self._counts(audit))
        self.assertEqual(self._owed(), {})

    async def test_owed_lookup_failure_retries_until_discovery_without_duplicating_live_pushes(self):
        push.register_token("manager", registration("synthetic-token"))
        self._pending("owed-before-start", "overdue-at-start")
        self._fire_without_announcement(("owed-before-start",))
        real_owed_ids = push._owed_ids
        lookup_calls = 0

        def flaky_owed_ids(sessions):
            nonlocal lookup_calls
            lookup_calls += 1
            if lookup_calls == 1:
                raise SQLAlchemyError("startup busy")
            if lookup_calls == 2:
                raise OSError("transient read error")
            return real_owed_ids(sessions)

        minutes = Minutes()
        live_retry_attempts = 0
        delivered_events = []

        async def send(_destination, _alert):
            nonlocal live_retry_attempts
            # First live-retry attempt fails so its owed row stays on disk when discovery succeeds.
            if len(delivered_events) == 2 and live_retry_attempts == 0:
                live_retry_attempts += 1
                raise OSError("offline")
            delivered_events.append("sent")
            return push_providers.ProviderResponse(200)

        provider = self._provider(send)
        with mock.patch.object(push, "_owed_ids", side_effect=flaky_owed_ids), \
                self.assertLogs(push.log, "WARNING") as logs:
            async with self._push_web(fcm=provider, minutes=minutes) as (engine, audit):
                # overdue-at-start was fired during startup recovery.
                await self._join_push(engine)
                self._pending("live-ok", "live-retry")
                engine._complete("live-ok", alarm.EVENT_FIRED)
                await self._join_push(engine)
                engine._complete("live-retry", alarm.EVENT_FIRED)
                await self._join_push(engine)
                self.assertEqual(set(self._owed()), {"owed-before-start", "live-retry"})
                # Minute 1: discovery fails again; live-retry succeeds.
                await minutes.advance()
                await self._join_push(engine)
                self.assertEqual(set(self._owed()), {"owed-before-start"})
                # Also fire another live event whose row is still on disk when minute 2 discovery succeeds.
                self._pending("live-still-owed")
                provider.send.side_effect = OSError("offline")
                engine._complete("live-still-owed", alarm.EVENT_FIRED)
                await self._join_push(engine)
                provider.send.side_effect = lambda _d, _a: push_providers.ProviderResponse(200)
                # Minute 2: discovery succeeds and replays ONLY owed-before-start (not live-still-owed!).
                await minutes.advance()
                await self._join_push(engine)
                # Minute 3: discovery is complete and does not run again.
                await minutes.advance()
                await self._join_push(engine)
        self.assertEqual(lookup_calls, 3)
        self.assertEqual(sum("Owed alarm pushes could not be loaded" in line for line in logs.output), 2)
        sent_by_event = {}
        for event_id, counts in self._counts(audit):
            sent_by_event[event_id] = sent_by_event.get(event_id, 0) + counts.get("sent", 0)
        self.assertEqual(sent_by_event, {
            "overdue-at-start": 1,
            "live-ok": 1,
            "live-retry": 1,
            "live-still-owed": 1,
            "owed-before-start": 1,
        })
        self.assertEqual(self._owed(), {})

    async def test_restart_with_one_provider_disabled_preserves_other_providers_owed_registrations(self):
        push.register_token("manager", registration("a" * 64, provider="apns", env="sandbox", install=INSTALL))
        push.register_token("other-manager", registration("b" * 64, provider="apns", env="sandbox", install=OTHER))
        push.register_token("manager", registration("fcm-token", install=INSTALL))
        [manager_apns] = [d for d in push._destinations(("apns",)) if d.username == "manager"]
        self._pending("partial-providers")
        self._fire_without_announcement(("partial-providers",), providers=("apns", "fcm"))
        self.assertEqual(len(self._owed()["partial-providers"][1]), 3)
        # Revoke other-manager's APNs registration before restarting with APNs disabled.
        push.unregister_install("other-manager", OTHER)

        minutes = Minutes()
        fcm = self._provider([OSError("offline"), push_providers.ProviderResponse(200)])
        async with self._push_web(fcm=fcm, minutes=minutes) as (engine, _audit):
            await self._join_push(engine)
            await minutes.advance()
            await self._join_push(engine)
        self.assertEqual(fcm.send.await_count, 2)
        # FCM delivered and revoked APNs removed, while manager's still-entitled APNs registration stays owed.
        self.assertEqual(set(self._owed()), {"partial-providers"})
        self.assertEqual(list(self._owed()["partial-providers"][1]), [push._destination_key(manager_apns)])

        apns_after, fcm_after = self._provider(), self._provider()
        async with self._push_web(apns=apns_after, fcm=fcm_after) as (engine, _audit):
            await self._join_push(engine)
        apns_after.send.assert_awaited_once()
        self.assertEqual(apns_after.send.await_args.args[0].token, "a" * 64)
        fcm_after.send.assert_not_awaited()
        self.assertEqual(self._owed(), {})

    async def test_concurrency_drain_persists_progress_when_contention_ends_before_deadline(self):
        push.register_token("manager", registration("synthetic-token"))
        loop = asyncio.get_running_loop()
        real_write = push._write_progress
        locker = sqlite3.connect(db.db_path(), isolation_level=None)
        self.addCleanup(locker.close)
        locked = False
        draining = False
        drain_busy_hits = 0
        first_busy = asyncio.Event()
        release_lock = asyncio.Event()

        def observed_write(sessions, event_id, registration_key):
            nonlocal drain_busy_hits
            try:
                real_write(sessions, event_id, registration_key)
            except Exception:
                loop.call_soon_threadsafe(first_busy.set)
                if draining:
                    drain_busy_hits += 1
                    if drain_busy_hits >= 2:
                        loop.call_soon_threadsafe(release_lock.set)
                raise

        async def send(_destination, _alert):
            nonlocal locked
            locker.execute("BEGIN IMMEDIATE")
            locked = True
            return push_providers.ProviderResponse(200)

        async def unlocker():
            nonlocal locked
            await release_lock.wait()
            if locked:
                locker.execute("ROLLBACK")
                locked = False

        real_drain = push.PushAlarmNotifier.drain

        async def marked_drain(notifier):
            nonlocal draining
            draining = True
            await real_drain(notifier)

        provider = self._provider(send)
        # Keep default alarm.WRITE_RETRY_S (2 s) > _DRAIN_S (1.5 s) so a naive sleep would miss the deadline.
        with (mock.patch.object(push, "_write_progress", side_effect=observed_write),
              mock.patch.object(push.PushAlarmNotifier, "drain", marked_drain),
              mock.patch.object(push, "_DRAIN_S", 1.5),
              self.assertLogs(alarm.log, "WARNING")):
            web_context = self._push_web(fcm=provider)
            engine, _audit = await web_context.__aenter__()
            unlock_task = asyncio.create_task(unlocker())
            try:
                self._pending("drain-contended")
                engine._complete("drain-contended", alarm.EVENT_FIRED)
                await asyncio.wait_for(first_busy.wait(), 5)
                # Progress worker is now sleeping in WRITE_RETRY_S (2 s); shutdown starts draining (1.5 s budget).
                await web_context.__aexit__(None, None, None)
            finally:
                release_lock.set()
                await unlock_task
                if locked:
                    locker.execute("ROLLBACK")
        self.assertGreaterEqual(drain_busy_hits, 2)
        self.assertEqual(self._owed(), {})
        restarted = self._provider()
        async with self._push_web(fcm=restarted) as (engine, _audit):
            await self._join_push(engine)
        restarted.send.assert_not_awaited()

    async def test_acknowledgement_or_expiry_during_backoff_stops_retry_attempts(self):
        push.register_token("manager", registration("synthetic-token"))
        for scenario in ("live-ack", "live-expire", "replay-ack"):
            with self.subTest(scenario=scenario):
                now = NOW
                provider = self._provider(lambda _d, _a: push_providers.ProviderResponse(503))
                event_id = f"backoff-{scenario}"
                if scenario == "replay-ack":
                    self._pending(event_id)
                    self._fire_without_announcement((event_id,))
                async def on_backoff(_delay):
                    nonlocal now
                    if scenario == "live-expire":
                        now += push._REPLAY_MAX_AGE_S
                    else:
                        self._engine(lambda: now).ack_event(event_id, "manager")

                real_init = push.PushAlarmNotifier.__init__

                def init_with_backoff(notifier, *args, **kwargs):
                    kwargs["sleep"] = on_backoff
                    real_init(notifier, *args, **kwargs)

                with mock.patch.object(push.PushAlarmNotifier, "__init__", init_with_backoff):
                    async with self._push_web(fcm=provider, clock=lambda: now) as (engine, audit):
                        if scenario != "replay-ack":
                            self._pending(event_id)
                            engine._complete(event_id, alarm.EVENT_FIRED)
                        await self._join_push(engine)
                provider.send.assert_awaited_once()
                self.assertEqual(self._counts(audit), [(event_id, {"sent": 0, "failed": 0, "revoked": 0})])
                self.assertEqual(self._owed(), {})

    async def test_non_contention_operational_error_without_code_falls_back_immediately(self):
        push.register_token("manager", registration("synthetic-token"))
        for original in (
            sqlite3.OperationalError("no such table: app_meta"),
            OSError("database is locked"),
        ):
            with self.subTest(original=original):
                engine = self._engine()
                notifier = push.PushAlarmNotifier({"fcm": self._provider()}, mock.Mock(), sessions=self.sessions)
                engine._record_fired_push = notifier.record_fired
                event_id = f"no-code-{type(original).__name__}"
                self._pending(event_id)
                real_commit = engine._commit_completion
                failure = OperationalError("INSERT", {}, original)
                calls = []

                def commit_once(eid, state, record_push):
                    calls.append(record_push is not None)
                    if record_push is not None:
                        raise failure
                    return real_commit(eid, state, record_push)

                with (mock.patch.object(engine, "_commit_completion", side_effect=commit_once),
                      mock.patch.object(alarm, "WRITE_ATTEMPTS", 5),
                      mock.patch.object(alarm, "WRITE_RETRY_S", 10),
                      self.assertLogs(alarm.log, "ERROR")):
                    payload = await asyncio.wait_for(engine._persist_completion(event_id), 1)
                self.assertEqual(calls, [True, False])
                self.assertEqual(payload["state"], alarm.EVENT_FIRED)
                self.assertEqual(self._owed(), {})

    async def test_concurrency_blocked_replay_audit_does_not_delay_live_alarm(self):
        push.register_token("manager", registration("synthetic-token"))
        self._pending("slow-audit-replay")
        self._fire_without_announcement(("slow-audit-replay",))
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        audit_entered = asyncio.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        audit_threads = {}
        real_append = store_sql.append_audit

        def blocked_audit(engine_db, **kwargs):
            target = kwargs.get("target")
            audit_threads[target] = threading.current_thread().name
            if target == "slow-audit-replay":
                loop.call_soon_threadsafe(audit_entered.set)
                release.wait()
            return real_append(engine_db, **kwargs)

        provider = self._provider()
        engine = self._engine()
        db_engine, _ = db.init_db()
        rt = SimpleNamespace(alarm_engine=engine, audit_engine=db_engine)
        with (quiet_startup(),
              mock.patch.object(push_providers, "load_config", return_value=(None, provider)),
              mock.patch.object(push_providers, "FCM", return_value=provider),
              mock.patch.object(store_sql, "append_audit", side_effect=blocked_audit)):
            handle = await web.start_web(rt, "127.0.0.1", 0)
            try:
                await asyncio.wait_for(audit_entered.wait(), 3)
                self._pending("urgent-live")
                engine._complete("urgent-live", alarm.EVENT_FIRED)
                await asyncio.wait_for(engine.notifier._events.join(), 3)
                self.assertEqual(provider.send.await_count, 2)
            finally:
                release.set()
                await web.stop_web(handle)
        self.assertTrue(audit_threads["slow-audit-replay"].startswith("hestia-push-replay"), audit_threads)
        self.assertEqual(self._owed(), {})

    async def test_dispatch_error_after_partial_sends_retries_only_unsent_registrations(self):
        push.register_token("manager", registration("already-sent", install=INSTALL))
        push.register_token("manager", registration("rejected-token", install=OTHER))
        push.register_token("other-manager", registration("failed-token", install=INSTALL))
        minutes = Minutes()
        progress_entered = asyncio.Event()
        release_progress = threading.Event()
        self.addCleanup(release_progress.set)
        loop = asyncio.get_running_loop()
        real_write = push._write_progress

        def blocked_progress(sessions, event_id, key):
            loop.call_soon_threadsafe(progress_entered.set)
            release_progress.wait()
            real_write(sessions, event_id, key)

        failed_once = False

        async def send(destination, _alert):
            nonlocal failed_once
            if destination.token == "rejected-token":
                return push_providers.ProviderResponse(404, revoke=True)
            if destination.token == "failed-token" and not failed_once:
                failed_once = True
                raise OSError("offline")
            return push_providers.ProviderResponse(200)

        provider = self._provider(send)
        with (mock.patch.object(push, "_write_progress", side_effect=blocked_progress),
              mock.patch.object(push, "_revoke_rejected", side_effect=SQLAlchemyError("synthetic revoke error")),
              self.assertLogs(push.log, "ERROR")):
            async with self._push_web(fcm=provider, minutes=minutes) as (engine, _audit):
                self._pending("partial-dispatch-err")
                engine._complete("partial-dispatch-err", alarm.EVENT_FIRED)
                await asyncio.wait_for(engine.notifier._events.join(), 3)
                await asyncio.wait_for(progress_entered.wait(), 3)
                try:
                    # Progress writes have NOT reached disk yet; retry must only resend failed-token.
                    await minutes.advance()
                    await asyncio.wait_for(engine.notifier._replays.join(), 3)
                finally:
                    release_progress.set()
                await self._join_push(engine)
        tokens = [call.args[0].token for call in provider.send.await_args_list]
        self.assertEqual(tokens.count("already-sent"), 1)
        self.assertEqual(tokens.count("rejected-token"), 1)
        self.assertEqual(tokens.count("failed-token"), 2)
        self.assertEqual(self._owed(), {})

        # Also verify a dispatch error AFTER every registration succeeded does not re-queue any retry.
        self._forget()
        push.register_token("manager", registration("all-sent-token", install=INSTALL))
        progress_entered.clear()
        release_progress.clear()
        minutes2 = Minutes()
        provider2 = self._provider()
        real_audit_calls = []

        def flaky_audit(*args, **kwargs):
            counts = json.loads(kwargs["detail"])
            real_audit_calls.append(counts)
            if "sent" in counts:
                raise RuntimeError("synthetic audit error")

        with (mock.patch.object(push, "_write_progress", side_effect=blocked_progress),
              self.assertLogs(push.log, "ERROR")):
            async with self._push_web(fcm=provider2, minutes=minutes2) as (engine, audit):
                audit.side_effect = flaky_audit
                self._pending("all-sent-err")
                engine._complete("all-sent-err", alarm.EVENT_FIRED)
                await asyncio.wait_for(engine.notifier._events.join(), 3)
                await asyncio.wait_for(progress_entered.wait(), 3)
                try:
                    await minutes2.advance()
                    await asyncio.wait_for(engine.notifier._replays.join(), 3)
                finally:
                    release_progress.set()
                await self._join_push(engine)
        provider2.send.assert_awaited_once()
        self.assertEqual(self._owed(), {})

    async def test_startup_replay_skips_vanished_row_and_progress_retries_respect_budget_and_deadline(self):
        push.register_token("manager", registration("synthetic-token"))
        provider = self._provider()
        async with self._push_web(fcm=provider) as (engine, audit):
            engine.notifier._replays.put_nowait(("already-cleared", None))
            await self._join_push(engine)
        provider.send.assert_not_awaited()
        audit.assert_not_called()

        busy_orig = sqlite3.OperationalError("database is locked")
        busy_orig.sqlite_errorcode = sqlite3.SQLITE_BUSY
        busy_err = OperationalError("UPDATE", {}, busy_orig)

        # Exhaust normal WRITE_ATTEMPTS outside drain, then verify drain retries once SQLite recovers.
        with (mock.patch.object(push, "_write_progress", side_effect=busy_err) as write_mock,
              mock.patch.object(alarm, "WRITE_ATTEMPTS", 1),
              self.assertLogs(push.log, "WARNING") as logs):
            async with self._push_web(fcm=provider) as (engine, _audit):
                engine.notifier._queue_delivery_progress("budget-exhausted", "a" * 64)
                await engine.notifier._progress.join()
                self.assertEqual(write_mock.call_count, 1)
                write_mock.side_effect = None
        self.assertEqual(write_mock.call_count, 2)
        self.assertIn("Alarm push progress not stored for budget-exhausted", logs.output[0])

        # Stop retrying immediately when the drain deadline has already elapsed.
        notifier = push.PushAlarmNotifier({"fcm": provider}, mock.Mock(), sessions=self.sessions)
        notifier._drain_deadline = push._monotonic() - 1
        self.assertFalse(await notifier._wait_progress_retry(1))

    async def test_send_checks_entitlement_and_event_state_in_one_snapshot(self):
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
            session.add(db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_VIEW))
        push.register_token("member", registration("member-token", registration_id=INSTALL))

        def revoke_member():
            with self.sessions.begin() as session:
                session.execute(delete(db.PermissionGrant).where(
                    db.PermissionGrant.username == "member", db.PermissionGrant.permission_id == alarm.PERMISSION_VIEW,
                ))

        def read_grants():
            with self.sessions() as session:
                session.scalars(select(db.PermissionGrant)).all()

        db_engine, _ = db.init_db()
        refreshing = threading.local()
        refreshes = []
        refreshes_before_send = []
        revoke_first = False
        real_refreshed = push._refreshed

        def on_execute(conn, _cursor, statement, *_rest):
            # Other workers read permissions at any time, each in its own thread. Only the refresh counts.
            tables = getattr(refreshing, "tables", None)
            if tables is None:
                return
            lowered = statement.lower()
            for table in ("alarm_events", "push_tokens", "permission_grants"):
                if f"from {table}" in lowered:
                    tables.setdefault(table, set()).add(conn.get_transaction())

        def tracked_refreshed(*args, **kwargs):
            if revoke_first:
                revoke_member()
            refreshing.tables = {}
            refreshes.append(refreshing.tables)
            try:
                other_worker = threading.Thread(target=read_grants)
                other_worker.start()
                other_worker.join()
                return real_refreshed(*args, **kwargs)
            finally:
                del refreshing.tables

        async def provider_send(_destination, _alert):
            refreshes_before_send.append(len(refreshes))
            return push_providers.ProviderResponse(200)

        db_event.listen(db_engine, "before_cursor_execute", on_execute)
        self.addCleanup(db_event.remove, db_engine, "before_cursor_execute", on_execute)
        provider = self._provider(provider_send)
        with mock.patch.object(push, "_refreshed", tracked_refreshed):
            async with self._push_web(fcm=provider) as (engine, _audit):
                self._pending("one-snapshot")
                engine._complete("one-snapshot", alarm.EVENT_FIRED)
                await self._join_push(engine)
        # One refresh before the one send, and it reads the event, the phone and the permission in one transaction.
        self.assertEqual(refreshes_before_send, [1])
        self.assertEqual(set(refreshes[0]), {"alarm_events", "push_tokens", "permission_grants"})
        self.assertEqual(len(set().union(*refreshes[0].values())), 1, refreshes[0])
        self.assertEqual(self._owed(), {})

        # Access revoked right before that refresh stops the delivery.
        revoke_first = True
        provider_revoked = self._provider()
        with mock.patch.object(push, "_refreshed", tracked_refreshed):
            async with self._push_web(fcm=provider_revoked) as (engine, audit):
                self._pending("revoked-before-snapshot")
                engine._complete("revoked-before-snapshot", alarm.EVENT_FIRED)
                await self._join_push(engine)
        provider_revoked.send.assert_not_awaited()
        self.assertEqual(self._counts(audit), [("revoked-before-snapshot", {"sent": 0, "failed": 0, "revoked": 0})])
        self.assertEqual(self._owed(), {})

    async def test_failed_live_send_after_new_sign_in_is_retried_while_entitled(self):
        # Case 1: registration changes between fire commit and live delivery; new sign-in fails and must be retried.
        push.register_token("manager", registration("before-signin", registration_id=INSTALL))
        minutes = Minutes()
        live_started = asyncio.Event()
        release_live = asyncio.Event()
        real_deliver_fired = push.PushAlarmNotifier._deliver_fired

        async def pause_first_live(notifier, event_id, *args, **kwargs):
            if event_id == "signin-before-live" and not release_live.is_set():
                live_started.set()
                await release_live.wait()
            return await real_deliver_fired(notifier, event_id, *args, **kwargs)

        sent_before_live = []
        fail_first = True

        async def send_before_live(destination, _alert):
            nonlocal fail_first
            sent_before_live.append((destination.token, destination.registration_id))
            if fail_first:
                fail_first = False
                raise OSError("offline")
            return push_providers.ProviderResponse(200)

        provider = self._provider(send_before_live)
        with mock.patch.object(push.PushAlarmNotifier, "_deliver_fired", pause_first_live):
            async with self._push_web(fcm=provider, minutes=minutes) as (engine, _audit):
                self._pending("signin-before-live")
                engine._complete("signin-before-live", alarm.EVENT_FIRED)
                await asyncio.wait_for(live_started.wait(), 3)
                # New sign-in replaces the registration stored in the persisted owed snapshot.
                push.register_token("manager", registration("after-signin", registration_id=OTHER))
                release_live.set()
                await self._join_push(engine)
                await minutes.advance()
                await self._join_push(engine)
        self.assertEqual(sent_before_live, [("after-signin", OTHER), ("after-signin", OTHER)])
        self.assertEqual(self._owed(), {})

        # Case 2: registration changes during live backoff, then the new sign-in fails and must be retried.
        self._forget()
        third_reg = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        push.register_token("manager", registration("backoff-old", registration_id=INSTALL))
        minutes2 = Minutes()
        sent_backoff = []
        switched = False
        recover_backoff = False

        async def send_backoff(destination, _alert):
            sent_backoff.append((destination.token, destination.registration_id))
            if recover_backoff:
                return push_providers.ProviderResponse(200)
            return push_providers.ProviderResponse(503)

        async def switch_on_backoff(_delay):
            nonlocal switched
            if not switched:
                switched = True
                push.register_token("manager", registration("backoff-new", registration_id=third_reg))

        real_init = push.PushAlarmNotifier.__init__

        def init_fast_backoff(notifier, *args, **kwargs):
            kwargs["sleep"] = switch_on_backoff
            real_init(notifier, *args, **kwargs)

        provider2 = self._provider(send_backoff)
        with mock.patch.object(push.PushAlarmNotifier, "__init__", init_fast_backoff):
            async with self._push_web(fcm=provider2, minutes=minutes2) as (engine, _audit):
                self._pending("signin-during-backoff")
                engine._complete("signin-during-backoff", alarm.EVENT_FIRED)
                await self._join_push(engine)
                recover_backoff = True
                await minutes2.advance()
                await self._join_push(engine)
        self.assertEqual(sent_backoff, [
            ("backoff-old", INSTALL),
            ("backoff-new", third_reg),
            ("backoff-new", third_reg),
            ("backoff-new", third_reg),
        ])
        self.assertEqual(self._owed(), {})

        # Case 3: failed new sign-in still respects lost entitlement and never sends to another person after takeover.
        self._forget()
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
            session.add_all([
                db.PermissionGrant(username="manager", permission_id=alarm.PERMISSION_VIEW),
                db.PermissionGrant(username="other-manager", permission_id=alarm.PERMISSION_VIEW),
                db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_VIEW),
            ])
        apple = registration("a" * 64, provider="apns", env="sandbox", registration_id=INSTALL)
        push.register_token("manager", apple)
        push.register_token("member", registration("member-old", registration_id=INSTALL))
        minutes3 = Minutes()
        live_started3, release_live3 = asyncio.Event(), asyncio.Event()
        apns_sent, fcm_sent = [], []
        apns_fail = fcm_fail = True

        async def pause_guardrails(notifier, event_id, *args, **kwargs):
            if event_id == "signin-guardrails" and not release_live3.is_set():
                live_started3.set()
                await release_live3.wait()
            return await real_deliver_fired(notifier, event_id, *args, **kwargs)

        async def send_apns(destination, _alert):
            apns_sent.append((destination.username, destination.registration_id))
            if apns_fail:
                raise OSError("offline")
            return push_providers.ProviderResponse(200)

        async def send_fcm(destination, _alert):
            fcm_sent.append((destination.username, destination.registration_id))
            if fcm_fail:
                raise OSError("offline")
            return push_providers.ProviderResponse(200)

        apns_provider, fcm_provider = self._provider(send_apns), self._provider(send_fcm)
        with mock.patch.object(push.PushAlarmNotifier, "_deliver_fired", pause_guardrails):
            async with self._push_web(apns=apns_provider, fcm=fcm_provider, minutes=minutes3) as (engine, _audit):
                self._pending("signin-guardrails")
                engine._complete("signin-guardrails", alarm.EVENT_FIRED)
                await asyncio.wait_for(live_started3.wait(), 3)
                push.register_token("manager", apple.model_copy(update={"registration_id": OTHER}))
                push.register_token("member", registration("member-new", registration_id=OTHER))
                release_live3.set()
                await self._join_push(engine)
                # Before the minute retry: revoke member's view grant and hand manager's iPhone to other-manager.
                with self.sessions.begin() as session:
                    session.execute(delete(db.PermissionGrant).where(
                        db.PermissionGrant.username == "member",
                        db.PermissionGrant.permission_id == alarm.PERMISSION_VIEW,
                    ))
                self.assertTrue(push.register_token("other-manager", apple.model_copy(
                    update={"registration_id": third_reg},
                )))
                apns_fail = fcm_fail = False
                await minutes3.advance()
                await self._join_push(engine)
        self.assertEqual(apns_sent, [("manager", OTHER)])
        self.assertEqual(fcm_sent, [("member", OTHER)])
        self.assertEqual(self._owed(), {})

    async def test_restart_replays_failed_replacement_after_live_backoff(self):
        event_id = "restart-after-sign-in"
        push.register_token("manager", registration("old-sign-in", registration_id=INSTALL))
        attempts = []

        async def send(destination, _alert):
            attempts.append(destination.registration_id)
            return push_providers.ProviderResponse(503)

        async def backoff(_delay):
            if attempts == [INSTALL]:
                push.register_token("manager", registration("new-sign-in", registration_id=OTHER))

        async with self._push_web(fcm=self._provider(send), minutes=Minutes()) as (engine, _audit):
            engine.notifier._sleep = backoff
            self._pending(event_id)
            engine._complete(event_id, alarm.EVENT_FIRED)
            await asyncio.wait_for(self._join_push(engine), 3)
            owed_before_restart = self._owed()
        self.assertEqual(attempts, [INSTALL, OTHER, OTHER])
        [replacement] = push._destinations(("fcm",))

        restarted = self._provider()
        async with self._push_web(fcm=restarted) as (engine, _audit):
            await self._join_push(engine)
        restarted.send.assert_awaited_once()
        self.assertEqual(restarted.send.await_args.args[0], replacement)
        self.assertEqual(owed_before_restart, {event_id: [NOW, {push._destination_key(replacement): 1}]})
        self.assertEqual(self._owed(), {})

    async def test_replay_preserves_source_of_a_pending_move(self):
        event_id = "replay-during-move"
        push.register_token("manager", registration("old-sign-in", registration_id=INSTALL))
        [original] = push._destinations(("fcm",))
        original_key = push._destination_key(original)
        busy_orig = sqlite3.OperationalError("database is locked")
        busy_orig.sqlite_errorcode = sqlite3.SQLITE_BUSY
        busy_err = OperationalError("UPDATE", {}, busy_orig)
        real_write = push._write_progress
        move_entered = asyncio.Event()
        loop = asyncio.get_running_loop()
        release_move = threading.Event()
        hold_move = False
        busy = True
        switched = False
        minutes = Minutes()

        def write_progress(sessions, event_id, key):
            if isinstance(key, tuple) and busy:
                if hold_move:
                    loop.call_soon_threadsafe(move_entered.set)
                    if not release_move.wait(3):
                        raise AssertionError("replay did not finish")
                raise busy_err
            return real_write(sessions, event_id, key)

        async def send(_destination, _alert):
            return push_providers.ProviderResponse(503)

        async def backoff(_delay):
            nonlocal switched
            if not switched:
                switched = True
                push.register_token("manager", registration("new-sign-in", registration_id=OTHER))

        with (mock.patch.object(push, "_write_progress", side_effect=write_progress) as write,
              mock.patch.object(alarm, "WRITE_ATTEMPTS", 2),
              mock.patch.object(alarm, "WRITE_RETRY_S", 0),
              self.assertLogs(push.log, "WARNING")):
            async with self._push_web(fcm=self._provider(send), minutes=minutes) as (engine, _audit):
                notifier = engine.notifier
                notifier._sleep = backoff
                self._pending(event_id)
                engine._complete(event_id, alarm.EVENT_FIRED)
                await self._join_push(engine)
                self.assertEqual(write.call_count, 2)
                self.assertEqual(self._owed(), {event_id: [NOW, {original_key: 1}]})
                [replacement] = push._destinations(("fcm",))
                replacement_key = push._destination_key(replacement)

                # Replay first with the move retained, then while it is back in the writer.
                notifier._replays.put_nowait((event_id, {replacement_key}))
                await self._join_push(engine)
                self.assertIn(event_id, notifier._retry)
                hold_move = True
                try:
                    notifier._requeue_progress()
                    await asyncio.wait_for(move_entered.wait(), 3)
                    await minutes.advance()  # enqueues the replay
                    self.assertNotIn(event_id, notifier._retry)
                    await asyncio.wait_for(notifier._replays.join(), 3)
                finally:
                    release_move.set()
                await notifier._progress.join()
                busy = False  # shutdown can now persist the move
        owed_before_restart = self._owed()

        restarted = self._provider()
        async with self._push_web(fcm=restarted) as (engine, _audit):
            await self._join_push(engine)
        restarted.send.assert_awaited_once()
        self.assertEqual(restarted.send.await_args.args[0], replacement)
        self.assertEqual(owed_before_restart, {event_id: [NOW, {replacement_key: 1}]})
        self.assertEqual(self._owed(), {})

    async def test_retained_progress_replays_in_insertion_order(self):
        event_id = "ordered-progress"
        push.register_token("manager", registration("device-a", install=INSTALL, registration_id=INSTALL))
        push.register_token("manager", registration("device-b", install=OTHER, registration_id=INSTALL))
        old_a, old_b = push._destinations(("fcm",))
        busy_orig = sqlite3.OperationalError("database is locked")
        busy_orig.sqlite_errorcode = sqlite3.SQLITE_BUSY
        busy_err = OperationalError("UPDATE", {}, busy_orig)

        with (mock.patch.object(push, "_write_progress", wraps=push._write_progress, side_effect=busy_err) as write,
              mock.patch.object(alarm, "WRITE_ATTEMPTS", 2),
              mock.patch.object(alarm, "WRITE_RETRY_S", 0),
              self.assertLogs(push.log, "WARNING")):
            async with self._push_web(fcm=self._provider(), minutes=Minutes()) as (engine, _audit):
                self._pending(event_id)
                self._fire_without_announcement((event_id,))
                push.register_token("manager", registration("device-a", install=INSTALL, registration_id=OTHER))
                push.register_token("manager", registration("device-b", install=OTHER, registration_id=OTHER))
                new_a, new_b = push._destinations(("fcm",))

                notifier = engine.notifier
                new_a_key = push._destination_key(new_a)
                writes = [
                    (push._destination_key(old_a), new_a_key),
                    new_a_key,
                    (push._destination_key(old_b), push._destination_key(new_b)),
                ]
                for progress in writes:
                    notifier._queue_delivery_progress(event_id, progress)
                await notifier._progress.join()
                write.side_effect = None
        # Both busy attempts are for the first move. The drain then replays everything in order.
        self.assertEqual([call.args[2] for call in write.call_args_list], [writes[0], writes[0], *writes])

        restarted = self._provider()
        async with self._push_web(fcm=restarted) as (engine, _audit):
            await self._join_push(engine)
        restarted.send.assert_awaited_once()
        self.assertEqual(restarted.send.await_args.args[0], new_b)
        self.assertEqual(self._owed(), {})

    async def test_fresh_settle_follows_retained_move_on_restart(self):
        await self._check_fresh_progress_order(chained=False, in_flight=False)

    async def test_fresh_chained_move_follows_retained_move_on_restart(self):
        for in_flight in (False, True):
            with self.subTest(in_flight=in_flight):
                self._forget()
                await self._check_fresh_progress_order(chained=True, in_flight=in_flight)

    async def _check_fresh_progress_order(self, *, chained, in_flight):
        event_id = f"fresh-progress-{chained}-{in_flight}"
        push.register_token("manager", registration("device-a", registration_id=INSTALL))
        push.register_token("manager", registration("device-b", install=OTHER))
        original, other = push._destinations(("fcm",))
        move_entered = asyncio.Event()
        release_move = threading.Event()
        loop = asyncio.get_running_loop()
        real_write = push._write_progress
        fail_first_move = True

        def write_progress(sessions, event_id, progress):
            if fail_first_move and progress == first_move:
                loop.call_soon_threadsafe(move_entered.set)
                if not release_move.wait(3):
                    raise AssertionError("move was not released")
                raise SQLAlchemyError("synthetic progress failure")
            return real_write(sessions, event_id, progress)

        with (mock.patch.object(push, "_write_progress", side_effect=write_progress),
              self.assertLogs(push.log, "WARNING")):
            async with self._push_web(fcm=self._provider(), minutes=Minutes()) as (engine, _audit):
                self._pending(event_id)
                self._fire_without_announcement((event_id,))
                push.register_token("manager", registration("device-a", registration_id=OTHER))
                _, middle = push._destinations(("fcm",))
                middle_key = push._destination_key(middle)
                first_move = (push._destination_key(original), middle_key)
                notifier = engine.notifier
                notifier._queue_delivery_progress(event_id, first_move)
                try:
                    await asyncio.wait_for(move_entered.wait(), 3)
                    if not in_flight:
                        release_move.set()
                        await notifier._progress.join()
                    if chained:
                        push.register_token("manager", registration(
                            "device-a", registration_id="cccccccc-cccc-4ccc-accc-cccccccccccc",
                        ))
                        _, latest = push._destinations(("fcm",))
                        fresh = (middle_key, push._destination_key(latest))
                    else:
                        fresh = middle_key
                    notifier._queue_delivery_progress(event_id, fresh)
                finally:
                    release_move.set()
                await notifier._progress.join()
                fail_first_move = False

        restarted = self._provider()
        async with self._push_web(fcm=restarted) as (engine, _audit):
            await self._join_push(engine)
        expected = [other, latest] if chained else [other]
        self.assertCountEqual([call.args[0] for call in restarted.send.await_args_list], expected)
        self.assertEqual(self._owed(), {})

    async def test_replay_guards_source_until_both_moves_have_been_written(self):
        event_id = "cycled-move-source"
        push.register_token("manager", registration("device-a", registration_id=INSTALL))
        push.register_token("manager", registration("device-b", install=OTHER))
        original, other = push._destinations(("fcm",))
        source = push._destination_key(original)
        last_entered = asyncio.Event()
        release_last = threading.Event()
        loop = asyncio.get_running_loop()
        real_write = push._write_progress

        def write_progress(sessions, event_id, progress):
            if progress == last_move:
                loop.call_soon_threadsafe(last_entered.set)
                if not release_last.wait(3):
                    raise AssertionError("replay did not finish")
            return real_write(sessions, event_id, progress)

        async def send(_destination, _alert):
            raise OSError("offline")

        with mock.patch.object(push, "_write_progress", side_effect=write_progress) as write:
            async with self._push_web(fcm=self._provider(send), minutes=Minutes()) as (engine, _audit):
                self._pending(event_id)
                self._fire_without_announcement((event_id,))
                notifier = engine.notifier
                push.register_token("manager", registration("device-a", registration_id=OTHER))
                _, middle = push._destinations(("fcm",))
                middle_key = push._destination_key(middle)
                notifier._queue_delivery_progress(event_id, (source, middle_key))
                self.assertTrue(push.register_token("manager", registration("device-a-rotated", registration_id=INSTALL)))
                _, returned = push._destinations(("fcm",))
                self.assertEqual(push._destination_key(returned), source)
                notifier._queue_delivery_progress(event_id, (middle_key, source))
                push.register_token("manager", registration(
                    "device-a-rotated", registration_id="cccccccc-cccc-4ccc-accc-cccccccccccc",
                ))
                _, latest = push._destinations(("fcm",))
                last_move = (source, push._destination_key(latest))
                notifier._queue_delivery_progress(event_id, last_move)
                try:
                    await asyncio.wait_for(last_entered.wait(), 3)
                    other_key = push._destination_key(other)
                    self.assertEqual(self._owed()[event_id][1], {source: 1, other_key: 1})
                    notifier._replays.put_nowait((event_id, {other_key}))
                    await asyncio.wait_for(notifier._replays.join(), 3)
                finally:
                    release_last.set()
                await notifier._progress.join()
                self.assertEqual([call.args[2] for call in write.call_args_list], [
                    (source, middle_key), (middle_key, source), last_move,
                ])
                self.assertEqual(self._owed()[event_id][1], {last_move[1]: 1, other_key: 1})

    @asynccontextmanager
    async def _progress_writer(self, side_effect):
        """A notifier whose progress writes are mocked, with only its progress worker running."""
        notifier = push.PushAlarmNotifier({}, mock.Mock(), sessions=self.sessions)
        with mock.patch.object(push, "_write_progress", side_effect=side_effect) as write:
            progress = asyncio.create_task(notifier.run_progress())
            try:
                yield notifier, write
            finally:
                progress.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await progress

    async def test_delete_supersedes_retained_move_only_when_written(self):
        event_id = "delete-after-move"
        source, replacement = "a" * 64, "b" * 64
        move = (source, replacement)
        with self.assertLogs(push.log, "WARNING"):
            async with self._progress_writer(SQLAlchemyError("synthetic failure")) as (notifier, write):
                notifier._queue_delivery_progress(event_id, move)
                await notifier._progress.join()
                notifier._queue_delivery_progress(event_id, None)
                await notifier._progress.join()
                self.assertEqual([call.args[2] for call in write.call_args_list], [move, None, move])
                self.assertEqual(list(notifier._progress_pending[event_id]), [move, None])
                self.assertEqual(notifier._pending_moves, {event_id: {source: 1}})
                self.assertIn(event_id, notifier._progress_retry)
                write.side_effect = None
                notifier._requeue_progress()
                await notifier._progress.join()
                self.assertEqual([call.args[2] for call in write.call_args_list], [move, None, move, None])
                self.assertEqual(notifier._progress_pending, {})
                self.assertEqual(notifier._pending_moves, {})
                self.assertEqual(notifier._progress_retry, {})

    async def test_pending_delete_is_written_before_earlier_progress(self):
        event_id = "delete-first"
        settled, move = "a" * 64, ("b" * 64, "c" * 64)
        async with self._progress_writer(None) as (notifier, write):
            for progress in (settled, move, None):
                notifier._queue_delivery_progress(event_id, progress)
            await notifier._progress.join()
            self.assertEqual([call.args[2] for call in write.call_args_list], [None])
            self.assertEqual(notifier._progress_pending, {})
            self.assertEqual(notifier._pending_moves, {})

    async def test_earlier_progress_still_lands_while_the_delete_fails(self):
        event_id = "delete-fails"
        settled, move = "a" * 64, ("b" * 64, "c" * 64)

        def write_progress(_sessions, _event_id, progress):
            if progress is None:
                raise SQLAlchemyError("synthetic delete failure")

        with self.assertLogs(push.log, "WARNING"):
            async with self._progress_writer(write_progress) as (notifier, write):
                for progress in (settled, move, None):
                    notifier._queue_delivery_progress(event_id, progress)
                await notifier._progress.join()
                self.assertEqual([call.args[2] for call in write.call_args_list], [None, settled, None, move, None])
                self.assertEqual(list(notifier._progress_pending[event_id]), [None])
                self.assertEqual(notifier._pending_moves, {})
                self.assertIn(event_id, notifier._progress_retry)

    async def test_delete_queued_during_a_failing_write_follows_it_unless_the_drain_is_over(self):
        event_id = "delete-in-flight"
        settled = "a" * 64
        loop = asyncio.get_running_loop()
        for drain_over in (False, True):
            with self.subTest(drain_over=drain_over), self.assertLogs(push.log, "WARNING"):
                entered = asyncio.Event()
                release = threading.Event()
                self.addCleanup(release.set)

                def write_progress(_sessions, _event_id, progress):
                    if progress is not None:
                        loop.call_soon_threadsafe(entered.set)
                        if not release.wait(3):
                            raise AssertionError("write was not released")
                        raise SQLAlchemyError("synthetic progress failure")

                async with self._progress_writer(write_progress) as (notifier, write):
                    notifier._queue_delivery_progress(event_id, settled)
                    await asyncio.wait_for(entered.wait(), 3)
                    notifier._queue_delivery_progress(event_id, None)
                    if drain_over:
                        notifier._drain_deadline = push._monotonic()
                    release.set()
                    await notifier._progress.join()
                    written = [call.args[2] for call in write.call_args_list]
                    if drain_over:
                        self.assertEqual(written, [settled])
                        self.assertEqual(list(notifier._progress_pending[event_id]), [settled, None])
                        self.assertIn(event_id, notifier._progress_retry)
                    else:
                        self.assertEqual(written, [settled, None])
                        self.assertEqual(notifier._progress_pending, {})

    async def test_failed_delete_does_not_start_earlier_progress_after_the_drain(self):
        event_id = "delete-after-drain"
        move = ("a" * 64, "b" * 64)
        with self.assertLogs(push.log, "WARNING"):
            async with self._progress_writer(SQLAlchemyError("synthetic failure")) as (notifier, write):
                notifier._drain_deadline = push._monotonic()
                notifier._queue_delivery_progress(event_id, move)
                notifier._queue_delivery_progress(event_id, None)
                await notifier._progress.join()
                self.assertEqual([call.args[2] for call in write.call_args_list], [None])
                self.assertEqual(list(notifier._progress_pending[event_id]), [move, None])
                self.assertEqual(notifier._pending_moves, {event_id: {move[0]: 1}})

    async def test_repeated_removals_and_deletes_are_queued_once(self):
        event_id = "repeated-removal"
        key, other = "a" * 64, "b" * 64
        recreate = (other, key)
        with self.assertLogs(push.log, "WARNING"):
            async with self._progress_writer(SQLAlchemyError("synthetic failure")) as (notifier, write):
                def queue(*writes):
                    for progress in writes:
                        notifier._queue_delivery_progress(event_id, progress)
                    return list(notifier._progress_pending[event_id])

                # One pending removal, first queued and then retained, absorbs its repeats.
                self.assertEqual(queue(key, key), [key])
                self.assertEqual(notifier._progress.qsize(), 1)
                await notifier._progress.join()
                self.assertEqual(queue(key, other, key), [key, other])
                self.assertEqual(notifier._progress.qsize(), 0)
                # A move that recreates the key needs another removal after it. Moves are never skipped.
                backlog = [key, other, recreate, key, recreate]
                self.assertEqual(queue(recreate, key, key, recreate), backlog)
                self.assertEqual(notifier._pending_moves, {event_id: {other: 2}})
                backlog += [key, None]
                self.assertEqual(queue(key, None, None), backlog)
                self.assertEqual(notifier._progress.qsize(), 1)
                await notifier._progress.join()
                # A repeated delete still wakes the retained backlog, as a first one does.
                write.side_effect = None
                self.assertEqual(queue(None), backlog)
                await notifier._progress.join()
                self.assertEqual(write.call_args.args[2], None)
                self.assertEqual(notifier._progress_pending, {})
                self.assertEqual(notifier._pending_moves, {})

    async def test_exhausted_progress_retries_are_kept_and_persisted_on_retry_tick_and_drain(self):
        busy_orig = sqlite3.OperationalError("database is locked")
        busy_orig.sqlite_errorcode = sqlite3.SQLITE_BUSY
        busy_err = OperationalError("UPDATE", {}, busy_orig)
        real_write = push._write_progress

        for recovery in ("drain", "retry-tick"):
            with self.subTest(recovery=recovery):
                self._forget()
                push.register_token("manager", registration("device-a", install=INSTALL))
                push.register_token("manager", registration("device-b", install=OTHER))
                device_b_key = push._destination_key(push._destinations(("fcm",))[1])
                busy = True
                failed_attempts = 0

                def write_progress(sessions, event_id, registration_key):
                    nonlocal failed_attempts
                    if busy:
                        failed_attempts += 1
                        raise busy_err
                    return real_write(sessions, event_id, registration_key)

                async def send(destination, _alert):
                    if destination.token == "device-b":
                        raise OSError("offline")
                    return push_providers.ProviderResponse(200)

                minutes = Minutes()
                provider = self._provider(send)
                event_id = f"exhausted-progress-{recovery}"
                drain_patch = mock.patch.object(push, "_DRAIN_S", 0) if recovery == "retry-tick" else nullcontext()
                with (mock.patch.object(push, "_write_progress", side_effect=write_progress),
                      mock.patch.object(alarm, "WRITE_ATTEMPTS", 2),
                      mock.patch.object(alarm, "WRITE_RETRY_S", 0),
                      drain_patch,
                      self.assertLogs(push.log, "WARNING") as logs):
                    async with self._push_web(fcm=provider, minutes=minutes) as (engine, _audit):
                        self._pending(event_id)
                        engine._complete(event_id, alarm.EVENT_FIRED)
                        await self._join_push(engine)
                        self.assertEqual(failed_attempts, 2)
                        self.assertEqual(len(self._owed()[event_id][1]), 2)
                        # SQLite recovers after all initial progress retry attempts were exhausted.
                        busy = False
                        if recovery == "retry-tick":
                            await minutes.advance()
                            await self._join_push(engine)
                            self.assertEqual(list(self._owed()[event_id][1]), [device_b_key])
                self.assertIn(f"Alarm push progress not stored for {event_id}", logs.output[0])
                # After recovery (via drain or minute retry tick), device A is no longer owed on disk.
                self.assertEqual(list(self._owed()[event_id][1]), [device_b_key])
                restarted = self._provider()
                async with self._push_web(fcm=restarted) as (engine, _audit):
                    await self._join_push(engine)
                restarted.send.assert_awaited_once()
                self.assertEqual(restarted.send.await_args.args[0].token, "device-b")
                self.assertEqual(self._owed(), {})

    async def test_shutdown_requeues_exhausted_progress_while_a_device_is_in_backoff(self):
        event_id = "shutdown-during-backoff"
        push.register_token("manager", registration("device-a", install=INSTALL))
        push.register_token("manager", registration("device-b", install=OTHER))
        _, device_b = push._destinations(("fcm",))
        backed_off = asyncio.Event()
        busy_orig = sqlite3.OperationalError("database is locked")
        busy_orig.sqlite_errorcode = sqlite3.SQLITE_BUSY
        busy_err = OperationalError("UPDATE", {}, busy_orig)

        async def send(destination, _alert):
            return push_providers.ProviderResponse(503 if destination == device_b else 200)

        async def backoff(_delay):
            backed_off.set()
            await asyncio.Event().wait()

        with (mock.patch.object(push, "_write_progress", wraps=push._write_progress, side_effect=busy_err) as write,
              mock.patch.object(alarm, "WRITE_ATTEMPTS", 2),
              mock.patch.object(alarm, "WRITE_RETRY_S", 0),
              self.assertLogs(push.log, "INFO") as logs):
            async with self._push_web(fcm=self._provider(send), minutes=Minutes()) as (engine, audit):
                notifier = engine.notifier
                notifier._sleep = backoff
                self._pending(event_id)
                engine._complete(event_id, alarm.EVENT_FIRED)
                await asyncio.wait_for(backed_off.wait(), 3)
                await until(lambda: event_id in notifier._progress_retry)
                self.assertEqual(write.call_count, 2)
                self.assertEqual(len(self._owed()[event_id][1]), 2)
                # The writer recovers before shutdown while device B remains in backoff.
                write.side_effect = None
            audit.assert_not_called()
        self.assertIn("Alarm push drain timed out", "\n".join(logs.output))
        owed_before_restart = self._owed()

        restarted = self._provider()
        async with self._push_web(fcm=restarted) as (engine, _audit):
            await self._join_push(engine)
        restarted.send.assert_awaited_once()
        self.assertEqual(restarted.send.await_args.args[0], device_b)
        self.assertEqual(owed_before_restart, {event_id: [NOW, {push._destination_key(device_b): 1}]})
        self.assertEqual(self._owed(), {})

    async def test_deferred_only_owed_rows_reconcile_on_ack_lost_access_and_expiry(self):
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
            session.add_all([
                db.PermissionGrant(username="manager", permission_id=alarm.PERMISSION_VIEW),
                db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_VIEW),
            ])
        push.register_token("member", registration("b" * 64, provider="apns", env="sandbox", install=OTHER))
        push.register_token("manager", registration("fcm-active", install=INSTALL))
        self._pending("deferred-lost-access", "deferred-ack", "deferred-expire")
        # deferred-lost-access is owed to member's APNs + manager's FCM.
        self._fire_without_announcement(("deferred-lost-access",), providers=("apns", "fcm"))
        # Register manager's APNs too for deferred-ack and deferred-expire.
        push.register_token("manager", registration("a" * 64, provider="apns", env="sandbox", install=INSTALL))
        [manager_apns] = [d for d in push._destinations(("apns",)) if d.username == "manager"]
        self._fire_without_announcement(("deferred-ack", "deferred-expire"), providers=("apns", "fcm"))

        minutes = Minutes()
        fcm = self._provider()
        real_replay = push._replay_registrations
        fail_once = True

        def flaky_replay(sessions, event_id, clock, remaining=None):
            nonlocal fail_once
            if event_id == "deferred-expire" and remaining == set() and fail_once:
                fail_once = False
                raise SQLAlchemyError("transient reconcile failure")
            return real_replay(sessions, event_id, clock, remaining)

        with (mock.patch.object(push, "_replay_registrations", side_effect=flaky_replay),
              self.assertLogs(push.log, "WARNING") as logs):
            async with self._push_web(fcm=fcm, minutes=minutes) as (engine, audit):
                await self._join_push(engine)
                # FCM delivered all three; all three rows are now held solely by deferred APNs registrations.
                self.assertEqual(fcm.send.await_count, 3)
                self.assertEqual(set(self._owed()), {"deferred-lost-access", "deferred-ack", "deferred-expire"})
                # Minute 1: ack deferred-ack, revoke member's alarm.view, and survive a transient error on deferred-expire.
                engine.ack_event("deferred-ack", "manager")
                with self.sessions.begin() as session:
                    session.execute(delete(db.PermissionGrant).where(
                        db.PermissionGrant.username == "member",
                        db.PermissionGrant.permission_id == alarm.PERMISSION_VIEW,
                    ))
                await minutes.advance(60)
                await self._join_push(engine)
                # deferred-ack dropped, deferred-lost-access deleted (no entitled deferred registrations left).
                self.assertEqual(set(self._owed()), {"deferred-expire"})
                # Minute 2: deferred-expire recovers from transient error and prunes member while keeping manager.
                await minutes.advance(60)
                await self._join_push(engine)
                self.assertEqual(list(self._owed()["deferred-expire"][1]), [push._destination_key(manager_apns)])
                # Just before the 1 h expiry, deferred-expire still remains with no spurious sent=0 audit entries.
                await minutes.advance(push._REPLAY_MAX_AGE_S - 121)
                await self._join_push(engine)
                self.assertEqual(set(self._owed()), {"deferred-expire"})
                # At 1 h, deferred-expire is dropped and deleted during this run.
                await minutes.advance(1)
                await self._join_push(engine)
                self.assertEqual(self._owed(), {})
        self.assertEqual(fcm.send.await_count, 3)
        self.assertTrue(any("event acknowledged" in line for line in logs.output), logs.output)
        self.assertTrue(any("event expired" in line for line in logs.output), logs.output)
        counts = self._counts(audit)
        self.assertIn(("deferred-ack", {"dropped": 1}), counts)
        self.assertIn(("deferred-expire", {"dropped": 1}), counts)
        self.assertNotIn(("deferred-expire", {"sent": 0, "failed": 0, "revoked": 0}), counts)

    async def test_deferred_discovery_seen_set_is_bounded_by_replay_window(self):
        push.register_token("manager", registration("synthetic-token"))
        real_owed_ids = push._owed_ids
        failing = True

        def flaky_owed_ids(sessions):
            if failing:
                raise SQLAlchemyError("persistent discovery failure")
            return real_owed_ids(sessions)

        minutes = Minutes()
        fail_send = False

        async def send(_destination, _alert):
            if fail_send:
                raise OSError("offline")
            return push_providers.ProviderResponse(200)

        provider = self._provider(send)
        with mock.patch.object(push, "_owed_ids", side_effect=flaky_owed_ids), \
                self.assertLogs(push.log, "WARNING"):
            async with self._push_web(fcm=provider, minutes=minutes) as (engine, audit):
                # Fire two live events at NOW; both deliver and clear from disk.
                self._pending("old-1", "old-2")
                for event_id in ("old-1", "old-2"):
                    engine._complete(event_id, alarm.EVENT_FIRED)
                await self._join_push(engine)
                self.assertEqual(set(engine.notifier._seen), {"old-1", "old-2"})
                # 30 minutes later: discovery still fails; old ids are still inside the 1 h window.
                await minutes.advance(1800)
                await self._join_push(engine)
                self.assertEqual(set(engine.notifier._seen), {"old-1", "old-2"})
                # Fire a newer live event at NOW + 1800.
                self._pending("fresh-live", occurred_at=minutes.now - 60)
                engine._complete("fresh-live", alarm.EVENT_FIRED)
                await self._join_push(engine)
                self.assertEqual(set(engine.notifier._seen), {"old-1", "old-2", "fresh-live"})
                # At NOW + 3600 (1 h): failed discovery drops old-1 and old-2 while keeping fresh-live.
                await minutes.advance(1800)
                await self._join_push(engine)
                self.assertEqual(set(engine.notifier._seen), {"fresh-live"})
                # Advance clock by another 30 min without a tick and fire a new live event: _note_live prunes fresh-live.
                minutes.now += 1800
                self._pending("newest-live", occurred_at=minutes.now - 60)
                engine._complete("newest-live", alarm.EVENT_FIRED)
                await self._join_push(engine)
                self.assertEqual(set(engine.notifier._seen), {"newest-live"})
                # Advance 1 h with no new live events: failed discovery empties _seen completely.
                await minutes.advance(push._REPLAY_MAX_AGE_S)
                await self._join_push(engine)
                self.assertEqual(set(engine.notifier._seen), set())
                # Recovery: a live event still owed on disk is not duplicated while an unseen owed event is replayed.
                self._pending("recent-live-owed", "unseen-owed", occurred_at=minutes.now - 60)
                self._fire_without_announcement(("unseen-owed",), clock=lambda: minutes.now)
                fail_send = True
                engine._complete("recent-live-owed", alarm.EVENT_FIRED)
                await self._join_push(engine)
                failing = False
                fail_send = False
                await minutes.advance(60)
                await self._join_push(engine)
                self.assertIsNone(engine.notifier._seen)
        sent_by_event = {}
        for event_id, counts in self._counts(audit):
            sent_by_event[event_id] = sent_by_event.get(event_id, 0) + counts.get("sent", 0)
        self.assertEqual(sent_by_event, {
            "old-1": 1,
            "old-2": 1,
            "fresh-live": 1,
            "newest-live": 1,
            "recent-live-owed": 1,
            "unseen-owed": 1,
        })
        self.assertEqual(self._owed(), {})
