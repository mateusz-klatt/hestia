"""Alarm push registration persistence and the asynchronous fired-event hook."""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from sqlalchemy import delete, select

from hestia import alarm, alarm_push as push, api_contract, authz, db, push_providers, web
from hestia.budget import api as budget_api

INSTALL = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb"


def registration(token, *, install=INSTALL, provider="fcm", **values):
    return api_contract.AlarmPushRegisterRequest.model_validate({
        "device_install_id": install, "provider": provider, "token": token, **values,
    }).root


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

    def test_registration_rotation_conflict_and_race_with_rejection(self):
        apple = registration("A" * 64, provider="apns", env="sandbox", install=INSTALL.upper())
        self.assertTrue(push.register_token("manager", apple, now=1.0))
        self.assertFalse(push.register_token("other-manager", apple, now=2.0))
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
            session.merge(db.PermissionGrant(username="manager", permission_id=alarm.PERMISSION_REPORT))
            session.merge(db.PermissionGrant(username="other-manager", permission_id="alarm.view"))
            session.merge(db.PermissionGrant(username="other-manager", permission_id="system.manage_users"))
            session.merge(db.PermissionGrant(username="other-manager", permission_id=alarm.PERMISSION_REPORT))
            session.merge(db.PermissionGrant(username="operator", permission_id=alarm.PERMISSION_REPORT))
            session.merge(db.PermissionGrant(username="member", permission_id="alarm.view"))
            session.merge(db.PermissionGrant(username="member", permission_id="system.manage_users"))
            session.get(db.User, "other-manager").disabled = True
        push.register_token("manager", registration("next-manager-token", install=OTHER))
        self.assertEqual([d.token for d in push._destinations(("fcm",))], ["manager-token", "next-manager-token"])
        self.assertEqual(push._destinations(("apns",)), [])
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
        self.assertEqual([d.token for d in push._destinations(("fcm",))], ["manager-token", "next-manager-token"])
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_REPORT))
        self.assertEqual([d.token for d in push._destinations(("fcm",))],
                         ["manager-token", "member-token", "next-manager-token"])
        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(
                db.PermissionGrant.username == "member", db.PermissionGrant.permission_id == alarm.PERMISSION_REPORT,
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

        async def fcm_send(destination):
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
        notifier = push.PushAlarmNotifier({"fcm": SimpleNamespace(send=sender)}, audit, sleep=sleep)
        self.assertEqual(await notifier._send(destination), "failed")
        sender.assert_awaited_once()
        sleep.assert_not_called()

        async def stalled(_destination):
            await asyncio.Event().wait()

        sender.side_effect = stalled
        with mock.patch.object(push, "_TIMEOUT_S", 0):
            self.assertEqual(await notifier._send(destination), "failed")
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

        async def send(_destination):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            return push_providers.ProviderResponse(200)

        audit = mock.Mock()
        notifier = push.PushAlarmNotifier({"fcm": SimpleNamespace(send=send)}, audit)
        await notifier._deliver("test-event")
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
