"""Alarm push registration persistence and the asynchronous fired-event hook."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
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

from hestia import alarm, alarm_push as push, api_contract, authz, db, proxy, push_providers, web
from hestia.budget import api as budget_api
from tests.app_startup import quiet_startup

INSTALL = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb"
NOW = 1_700_000_000.0


def registration(token, *, install=INSTALL, provider="fcm", **values):
    return api_contract.AlarmPushRegisterRequest.model_validate({
        "device_install_id": install, "provider": provider, "token": token, **values,
    }).root


class IdleNotices:
    """The part of the engine that the idle worker needs."""

    def __init__(self):
        self.notice = None
        self.repeats = False  # whether the quorum empties again during every send
        self.sent = []

    def idle_notice(self):
        return self.notice

    def idle_notice_sent(self, notice):
        self.sent.append(notice)
        if not self.repeats:
            self.notice = None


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


async def until(condition):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.01)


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
        self.assertTrue(push.register_token("manager", apple, now=1.0))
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
        push.unregister_install("manager", INSTALL.upper())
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
        self.assertEqual([(call.args[0].token, call.args[1]) for call in provider.send.await_args_list],
                         [("manager-token", push_providers.AUTO_IDLE)] * 2
                         + [("manager-token", push_providers.ACTIVITY), ("member-token", push_providers.ACTIVITY)])
        self.assertEqual(audit.call_args_list, [mock.call("auto_idle", sent=1, failed=0, revoked=0)] * 2
                         + [mock.call("synthetic-fired", sent=2, failed=0, revoked=0)])

    async def test_auto_idle_notice_is_sent_unless_every_send_fails(self):
        replies = {"good": 200, "bad": 403}
        provider = SimpleNamespace(send=mock.AsyncMock(
            side_effect=lambda destination, _alert: push_providers.ProviderResponse(replies[destination.token])))
        audit = mock.Mock()
        notifier = push.PushAlarmNotifier({"fcm": provider}, audit)
        engine = IdleNotices()
        async with self._working(notifier, engine):
            for token, expected in ((None, True), ("bad", False), ("good", True)):
                with self.subTest(added=token):
                    if token is not None:
                        push.register_token("manager", registration(token, install=OTHER if token == "bad" else INSTALL))
                    engine.notice, engine.sent = "notice", []
                    audit.reset_mock()
                    notifier.notify_auto_idle()
                    await until(lambda: audit.called)
                    await asyncio.sleep(0.05)
                    self.assertEqual(engine.sent, ["notice"] * expected)
            engine.notice, engine.sent = "notice", []
            audit.reset_mock()
            with mock.patch.object(push, "_destinations", side_effect=ValueError("synthetic failure")), \
                    self.assertLogs(push.log, "ERROR") as logs:
                notifier.notify_auto_idle()
                await until(lambda: audit.called)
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

    async def test_an_idle_notice_that_is_obsolete_after_a_backoff_is_not_sent(self):
        def replace():
            with self.sessions.begin() as session:
                session.get(db.AppMeta, "alarm_idle_notice").value = "newer"

        changes = iter((replace, lambda: engine.set_mode("armed", "manager")))

        async def backoff(_seconds):
            next(changes)()

        self._leave_an_idle_notice()
        push.register_token("manager", registration("manager-token"))
        provider = SimpleNamespace(send=mock.AsyncMock(return_value=push_providers.ProviderResponse(429)))
        audit = mock.Mock()
        notifier = push.PushAlarmNotifier({"fcm": provider}, audit, sleep=backoff)
        engine = alarm.AlarmEngine(notifier=notifier)
        async with self._working(notifier, engine):
            for count, left in enumerate(("newer", None), 1):
                notifier.notify_auto_idle()
                await until(lambda count=count: audit.call_count == count)
                self.assertEqual(engine.idle_notice(), left)
                self.assertEqual(provider.send.await_count, count)
        self.assertEqual(audit.call_args_list, [mock.call("auto_idle", sent=0, failed=0, revoked=0)] * 2)

    @asynccontextmanager
    async def _service(self, *, apns=None, fcm=None):
        """``push_context`` with an idle notice to send: the engine, and the calls that write the journal."""
        self._leave_an_idle_notice()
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

    async def test_the_daily_retry_does_not_repeat_a_notice_being_sent(self):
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
        with self.sessions.begin() as session:
            session.add_all((db.AppMeta(key="alarm_quorum", value="empty"),
                             db.AppMeta(key="alarm_idle_notice", value="synthetic-notice")))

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
        if minutes is not None:
            clock = lambda: minutes.now
            timer = push.PushAlarmNotifier.retry_every_minute
            self.enterContext(mock.patch.object(push.PushAlarmNotifier, "retry_every_minute",
                                                lambda notifier: timer(notifier, minutes.sleep)))
        engine = self._engine(clock)
        rt = SimpleNamespace(alarm_engine=engine, audit_engine=None)
        with (quiet_startup(),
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
                engine._schedule_fire("committed", NOW)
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

        def blocked_replay(sessions, event_id, clock):
            replay_threads.append(threading.current_thread().name)
            loop.call_soon_threadsafe(entered.set)
            release.wait()
            return real_replay(sessions, event_id, clock)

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
        push.register_token("manager", registration("synthetic-token"))
        provider = self._provider(OSError("offline"))
        minutes = Minutes()
        async with self._push_web(fcm=provider, minutes=minutes) as (engine, audit):
            engine.notifier.notify_fired({"id": "no-row"})
            await self._join_push(engine)
            await minutes.advance()
            await self._join_push(engine)
        provider.send.assert_awaited_once()
        self.assertEqual(len(self._counts(audit)), 1)
        self.assertEqual(self._owed(), {})
