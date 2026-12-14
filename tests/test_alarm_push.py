"""Alarm push registration persistence and the asynchronous fired-event hook."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from cryptography.hazmat.primitives.asymmetric import ec, rsa
import httpx
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError

from hestia import alarm, alarm_push as push, api_contract, authz, db, push_providers, web
from hestia.budget import api as budget_api
from tests.app_startup import quiet_startup

INSTALL = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb"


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
        notifier = push.PushAlarmNotifier({"apns": apns, "fcm": fcm}, audit, sleep=sleep)
        engine = alarm.AlarmEngine(notifier=notifier)
        engine.put_settings({"entry_delay_s": 0, "enabled_sensors": [{"node": 1, "kind": "door"}]}, "manager")
        engine.set_mode("disarmed", "manager")
        self.assertIsNone(engine.consider_trigger(1, "door"))
        engine.set_mode("armed", "manager")
        fired = engine.consider_trigger(1, "door")
        self.assertIsNotNone(fired)
        await engine._pending[fired]
        self.assertFalse(apns.send.called)
        worker = asyncio.create_task(notifier.run())
        try:
            async with asyncio.timeout(3):
                await notifier._events.join()
        finally:
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker
        self.assertEqual(apns.send.await_count, 1)
        self.assertEqual(fcm.send.await_count, 6)
        self.assertEqual({call.args[1] for call in (*apns.send.await_args_list, *fcm.send.await_args_list)},
                         {push_providers.ACTIVITY})
        self.assertCountEqual([call.args[0] for call in sleep.call_args_list], [3, 1, 2, 2])
        audit.assert_called_once_with(fired, sent=1, failed=2, revoked=1)
        self.assertEqual([row.provider for row in self._active()], ["fcm", "fcm"])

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
            for index in range(push._QUEUE_SIZE):
                notifier.notify_auto_idle()
                notifier.notify_fired({"id": str(index)})
            await notifier._events.join()
            self.assertEqual(sent, [push_providers.AUTO_IDLE] + [push_providers.ACTIVITY] * push._QUEUE_SIZE)
            self.assertEqual([call.args[0] for call in audit.call_args_list], [str(i) for i in range(push._QUEUE_SIZE)])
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
                self.assertEqual((http.opened, http.closed), (2, 0))
        self.assertEqual(http.closed, 2)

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
        (fired,), (idle,) = connections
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

    async def test_terminal_failure_timeout_overflow_and_dispatch_error(self):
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
        for index in range(push._QUEUE_SIZE + 1):
            notifier.notify_fired({"id": str(index)})
        audit.assert_called_once_with(str(push._QUEUE_SIZE), dropped=1)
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
