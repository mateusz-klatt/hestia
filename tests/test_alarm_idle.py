"""Auto mode losing its presence quorum: the one-time notice, the idle reason, and every route there (#457)."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from sqlalchemy import delete, event as orm_event, func, select, text

from hestia import alarm, api_contract, auth, db, store_sql, web
from hestia.alarm import AlarmEngine
from hestia.budget import device_token
from tests import test_alarm_api
from tests.test_alarm import _Clock, _live_token, _Registry

DAY = 86400
SILENT = alarm.DEFAULT_SILENT_DEVICE_S
PRESENCE_SCOPE = json.dumps([alarm.PERMISSION_REPORT])


def idle_rows(sessions):
    """The journal's idle notices, oldest first."""
    with sessions() as session:
        return [(row.actor, row.target, row.detail) for row in session.scalars(
            select(db.Audit).where(db.Audit.action == alarm.AUDIT_AUTO_IDLE).order_by(db.Audit.id))]


OPERATOR_PHONE = "00000000-0000-4000-8000-000000000001"


class Notifier:
    """Sends the idle notice as soon as it is woken, like the push worker, unless it is offline."""

    def __init__(self):
        self.engine = None
        self.offline = False
        self.woken = 0
        self.sent = []

    def notify_fired(self, _event):
        raise AssertionError("no alarm fires in these tests")

    def notify_auto_idle(self):
        self.woken += 1
        notice = None if self.offline else self.engine.idle_notice()
        if notice is not None:
            self.sent.append(notice)
            self.engine.idle_notice_sent(notice)


class IdleEngineTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "alarm-idle.db"
        os.environ["HESTIA_DB"] = str(self.path)
        self.addCleanup(lambda: os.environ.pop("HESTIA_DB", None))
        self.engine_db, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(self.engine_db, {"owner": "h", "spouse": "h"})
        self.clock = _Clock()
        self.notifier = Notifier()
        self.engine = self.notifier.engine = self._engine()
        self.engine.recover()
        watched = alarm.watching_quorum(self.engine)
        watched.__enter__()
        self.addCleanup(watched.__exit__, None, None, None)

    def _engine(self):
        return AlarmEngine(
            sessions=self.sessions, clock=self.clock, zone=ZoneInfo("Europe/Warsaw"),
            notifier=self.notifier,
            registry=_Registry({"18": {"type": "door"}}),
        )

    def _enroll(self, device_id, username="owner", **fields):
        _live_token(self.sessions, device_id, username, self.clock(), **fields)
        self.engine.enroll(device_id, username)

    def _revoke_behind_the_engine(self, device_id):
        """What another process does: the credential goes, and nothing tells the running engine."""
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, device_id).revoked_at = self.clock()

    def assert_notices(self, *reasons):
        self.assertEqual(idle_rows(self.sessions), [("system", None, reason) for reason in reasons])
        self.assertEqual(len(self.notifier.sent), len(reasons))

    def _watch_the_lock(self):
        """Have the engine's clock record whether the write lock is held each time it is read."""
        held = []

        def clock():
            with closing(sqlite3.connect(self.path, timeout=0)) as other:
                try:
                    other.execute("BEGIN IMMEDIATE")
                    held.append(False)
                except sqlite3.OperationalError:
                    held.append(True)
            return self.clock()

        self.engine._clock = clock
        return held

    # -- when there is a notice -----------------------------------------------------------------

    def test_a_fresh_install_and_the_first_enrollment_are_silent(self):
        for _ in range(2):
            self.engine.status()
            self.engine.consider_trigger(18, "door")
            self.engine.unenroll("phone")
            self._engine().recover()
        self._enroll("phone")
        self.engine.report_presence("phone", "owner", "home")
        self.engine.status()
        self.assert_notices()

    def test_the_last_device_leaving_is_told_once(self):
        self._enroll("phone")
        self._enroll("tablet", "spouse")
        self.engine.remove_device("tablet", "manager")
        self.assert_notices()
        self.engine.remove_device("phone", "manager")
        self.assert_notices("no_device")
        # Neither another evaluation, a trigger, nor a restart repeats it.
        self.engine.status()
        self.engine.consider_trigger(18, "door")
        restarted = self._engine()
        restarted.recover()
        restarted.status()
        self.assert_notices("no_device")
        # A device that joins and leaves again is the next transition.
        self._enroll("phone")
        self.engine.unenroll("phone")
        self.assert_notices("no_device", "no_device")

    def test_the_removal_is_journalled_before_its_consequence(self):
        self._enroll("phone")
        self.engine.remove_device("phone", "manager")
        self.assertEqual([row["action"] for row in store_sql.recent_audit(self.engine_db)],
                         ["alarm_auto_idle", "alarm_device_unenrolled"])

    def test_no_notice_outside_auto_mode_or_for_a_departure_noted_there(self):
        for mode in ("armed", "disarmed"):
            with self.subTest(mode=mode):
                self.engine.set_mode("auto", "owner")
                self._enroll("phone")
                self.engine.set_mode(mode, "owner")
                self.engine.unenroll("phone")
                self.assertIsNone(self.engine.status()["auto_idle_reason"])
                self.assert_notices()
                self.engine.set_mode("auto", "owner")
                self.assertEqual(self.engine.status()["auto_idle_reason"], "no_device")
                self.assert_notices()

    def test_a_manager_changing_the_mode_is_not_told_what_the_mode_change_found(self):
        for previous, mode in (("auto", "armed"), ("armed", "auto"), ("auto", "disarmed"), ("disarmed", "auto")):
            with self.subTest(previous=previous, mode=mode):
                self.engine.set_mode(previous, "owner")
                self._enroll("phone")
                self._revoke_behind_the_engine("phone")
                self.engine.set_mode(mode, "owner")
                self.engine.status()
                self.assert_notices()

    # -- causes the existing evaluation finds ----------------------------------------------------

    def test_an_expired_credential_is_found_by_every_evaluation(self):
        def restart():
            self._engine().recover()

        def settings():
            self.engine.put_settings({"entry_delay_s": 5}, "owner")

        def refused_report():
            with self.assertRaises(ValueError):
                self.engine.report_presence("phone", "owner", "home")

        evaluations = {
            "status": lambda: self.engine.status(),
            "trigger": lambda: self.engine.consider_trigger(18, "door"),
            "settings": settings,
            "mode": lambda: self.engine.set_mode("auto", "owner"),
            "removal of another device": lambda: self.engine.remove_device("other", "manager"),
            "own report": refused_report,
            "pending event": lambda: self.engine._complete("pending", "fired"),
            "restart": restart,
        }
        for count, (name, evaluate) in enumerate(evaluations.items(), 1):
            with self.subTest(name):
                self._enroll("phone", expires_at=self.clock() + 10)
                if name == "removal of another device":
                    self._enroll("other", "spouse", expires_at=self.clock() + 10)
                self.engine.report_presence("phone", "owner", "home")
                with self.sessions.begin() as session:
                    session.merge(db.AlarmEventRow(id="pending", node=18, kind="door", occurred_at=self.clock(),
                                                   state="pending", fire_at=self.clock()))
                self.clock.advance(10)
                self.assertEqual(len(idle_rows(self.sessions)), count - 1)
                evaluate()
                self.assert_notices(*["no_device"] * count)
                self.engine.unenroll("phone")
                self.assert_notices(*["no_device"] * count)

    def test_long_silence_is_found_and_a_returning_device_is_not_reported_gone(self):
        self._enroll("phone")
        self.engine.report_presence("phone", "owner", "away")
        self.clock.advance(SILENT)
        # Nothing looked while the phone was silent, and its own report is the first evaluation.
        self.engine.report_presence("phone", "owner", "away")
        self.assert_notices()
        self.clock.advance(SILENT)
        self.assertEqual(self.engine.status()["auto_idle_reason"], "silent_devices")
        self.assert_notices("silent_devices")
        self.engine.report_presence("phone", "owner", "away")
        self.assertIsNone(self.engine.status()["auto_idle_reason"])
        self.clock.advance(SILENT)
        self.engine.status()
        self.assert_notices("silent_devices", "silent_devices")

    def test_a_shorter_silence_threshold_takes_effect_at_once(self):
        self.engine.put_settings({"silent_device_threshold_s": 3 * DAY}, "owner")
        self._enroll("phone")
        self.clock.advance(2 * DAY)
        self.engine.put_settings({"silent_device_threshold_s": 2 * DAY}, "owner")
        self.assert_notices("silent_devices")

    def test_a_credential_revoked_by_another_process_is_found(self):
        self._enroll("phone")
        self._revoke_behind_the_engine("phone")
        self.assert_notices()
        self.engine.status()
        self.assert_notices("no_device")

    def test_every_evaluation_reads_the_clock_under_the_write_lock(self):
        """A time read before the lock could be older than what another evaluation has just noted."""
        def foreign():
            with self.sessions.begin() as session:
                alarm.unenroll_device(session, "phone")

        self._enroll("other", "spouse")
        held = self._watch_the_lock()
        for evaluate in (
            self.engine.status,
            lambda: self.engine.consider_trigger(18, "door"),
            lambda: self.engine.put_settings({"entry_delay_s": 5}, "owner"),
            lambda: self.engine.set_mode("auto", "owner"),
            lambda: self.engine.report_presence("phone", "owner", "home"),
            lambda: self.engine.remove_device("other", "manager"),
            lambda: self.engine._complete("pending", "fired"),
            self.engine.recover,
            foreign,
        ):
            self._enroll("phone")
            with self.sessions.begin() as session:
                session.merge(db.AlarmEventRow(id="pending", node=18, kind="door", occurred_at=self.clock(),
                                               state="pending", fire_at=self.clock() + 60))
            held.clear()
            evaluate()
            self.assertTrue(held)
            self.assertNotIn(False, held)

    # -- transactions ---------------------------------------------------------------------------

    def test_a_rolled_back_departure_is_neither_journalled_nor_pushed(self):
        self._enroll("phone")
        with mock.patch.object(store_sql, "append_audit_in_session", side_effect=RuntimeError("synthetic")):
            with self.assertRaisesRegex(RuntimeError, "synthetic"):
                self.engine.remove_device("phone", "manager")
        with self.sessions() as session:
            alarm.unenroll_device(session, "phone")
            self.assertIsNotNone(session.scalar(select(db.Audit.id).where(db.Audit.action == alarm.AUDIT_AUTO_IDLE)))
            session.rollback()
        with self.sessions.begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            savepoint = session.begin_nested()
            alarm.unenroll_device(session, "phone")
            savepoint.rollback()
        self.engine.status()
        self.assert_notices()

    def test_a_failed_evaluation_does_not_undo_a_revocation(self):
        self._enroll("phone")
        with mock.patch.object(store_sql, "append_audit_in_session", side_effect=RuntimeError("synthetic")), \
                self.assertLogs("hestia.alarm", level="ERROR"):
            self.engine.unenroll("phone")
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmPresence, "phone"))
        self.assert_notices()
        self.engine.status()  # the transition was left to the next evaluation
        self.assert_notices("no_device")

    def test_the_push_waits_for_the_outermost_commit(self):
        for device_id, username in (("phone", "owner"), ("tablet", "spouse")):
            self._enroll(device_id, username)
        self.notifier.woken = 0
        with self.sessions.begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            for device_id in ("phone", "tablet"):
                with session.begin_nested():
                    alarm.unenroll_device(session, device_id)
            self.assertEqual(self.notifier.woken, 0)
        self.assertEqual(self.notifier.woken, 1)
        self.assert_notices("no_device")

    def test_a_rollback_sends_nothing_even_with_an_older_notice_unsent(self):
        self._lose_the_notice()
        older = self.engine.idle_notice()
        with self.sessions() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            alarm.enroll_device(session, "owner", "phone")
            self.assertIsNone(session.get(db.AppMeta, "alarm_idle_notice"))
            with session.begin_nested():
                alarm.unenroll_device(session, "phone")
            self.assertNotIn(session.get(db.AppMeta, "alarm_idle_notice").value, (None, older))
            session.rollback()
        self.assertEqual(self.notifier.woken, 0)
        self._engine().recover()  # the older one is still true
        self.assertEqual(self.notifier.sent, [older])

    def test_a_change_right_after_the_departure_cannot_hide_it(self):
        """The other change commits as soon as the departure has, before anything else can look at the quorum."""
        for count, change in enumerate((lambda: self.engine.set_mode("armed", "owner"),
                                        lambda: self._enroll("tablet", "spouse")), 1):
            with self.subTest(change=count):
                self.engine.set_mode("auto", "owner")
                self._enroll("phone")
                changed = []

                def ended(_session, transaction, change=change, changed=changed):
                    if transaction.parent is None:
                        changed.append(True)
                        change()

                with self.sessions.begin() as session:
                    orm_event.listen(session, "after_transaction_end", ended)
                    alarm.unenroll_device(session, "phone")
                self.assertEqual(changed, [True])
                self.assert_notices(*["no_device"] * count)

    def test_an_engine_that_has_not_started_leaves_the_notice_to_its_start(self):
        self._enroll("phone")
        self._revoke_behind_the_engine("phone")
        restarting = self._engine()
        with self.sessions.begin() as session:
            restarting.note_quorum(session)
        self.assert_notices()
        restarting.recover()
        self.assert_notices("no_device")

    # -- delivery -------------------------------------------------------------------------------

    def _lose_the_notice(self):
        """The last device leaves, and the process stops after the commit but before the push is sent."""
        self._enroll("phone")
        self.notifier.offline = True
        self.engine.unenroll("phone")
        self.notifier.offline = False
        self.notifier.woken = 0

    def test_an_unsent_notice_is_sent_after_a_restart(self):
        self._lose_the_notice()
        self.engine.status()
        self.assertEqual(self.notifier.sent, [])
        for _ in range(2):  # once
            self._engine().recover()
            self.assert_notices("no_device")

    def test_a_notice_that_stops_being_true_is_dropped(self):
        for change in (lambda: self._enroll("phone"), lambda: self.engine.set_mode("armed", "owner"),
                       lambda: self.engine.set_mode("disarmed", "owner")):
            self.engine.set_mode("auto", "owner")
            self._lose_the_notice()
            self.engine.status()
            self.assertIsNotNone(self.engine.idle_notice())
            change()
            self.assertIsNone(self.engine.idle_notice())
        self.assertEqual(self.notifier.sent, [])

    def test_sending_one_notice_does_not_settle_the_next(self):
        notices = []
        for _ in range(2):
            self._lose_the_notice()
            notices.append(self.engine.idle_notice())
        first, second = notices
        self.engine.idle_notice_sent(first)
        self.assertEqual(self.engine.idle_notice(), second)
        self.engine.idle_notice_sent(second)
        self.assertIsNone(self.engine.idle_notice())

    def test_a_failing_notifier_breaks_nothing_and_is_retried_by_a_restart(self):
        self._enroll("phone")
        with mock.patch.object(self.notifier, "notify_auto_idle", side_effect=RuntimeError("synthetic")), \
                self.assertLogs("hestia.alarm", level="ERROR"):
            self.engine.remove_device("phone", "manager")
        self.engine.status()
        self.assertEqual((len(idle_rows(self.sessions)), self.notifier.sent), (1, []))
        self._engine().recover()
        self.assert_notices("no_device")

    def test_two_last_devices_leaving_at_once_are_one_notice(self):
        for round_number in range(1, 4):
            self._enroll("phone")
            self._enroll("tablet", "spouse")
            together = threading.Barrier(2)

            def leave(device_id):
                together.wait(10)
                self.engine.unenroll(device_id)

            threads = [threading.Thread(target=leave, args=(device_id,)) for device_id in ("phone", "tablet")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            self.assert_notices(*["no_device"] * round_number)

    # -- the reason -----------------------------------------------------------------------------

    def _reason(self):
        projected = self.engine.status_projection()["auto_idle_reason"]
        self.assertEqual(self.engine.status()["auto_idle_reason"], projected)
        return projected

    def test_the_reason_names_what_keeps_auto_from_arming(self):
        self.assertEqual(self._reason(), "no_device")
        self._enroll("phone")
        self.assertEqual(self._reason(), "location_unknown")  # enrolled, not heard from yet
        for state in ("home", "away"):
            self.engine.report_presence("phone", "owner", state)
            self.assertIsNone(self._reason())
        self._enroll("tablet", "spouse")
        self.assertEqual(self._reason(), "location_unknown")  # one member of two
        self.engine.report_presence("tablet", "spouse", "home")
        self.clock.advance(alarm.DEFAULT_STALE_S + 1)
        self.assertEqual(self._reason(), "location_unknown")  # both reports are stale
        self.engine.report_presence("phone", "owner", "away")
        self.clock.advance(SILENT - 10)
        self.assertEqual(self._reason(), "location_unknown")  # one silent, one stale
        self.clock.advance(10)
        self.assertEqual(self._reason(), "silent_devices")
        for mode in ("armed", "disarmed"):
            self.engine.set_mode(mode, "owner")
            self.assertIsNone(self._reason())
        self.engine.set_mode("auto", "owner")
        self.engine.unenroll("phone")
        self.assertEqual(self._reason(), "silent_devices")
        self.engine.unenroll("tablet")
        self.assertEqual(self._reason(), "no_device")

    def test_an_expired_credential_is_no_device_once_its_last_home_is_stale(self):
        self._enroll("phone", expires_at=self.clock() + 10)
        self.engine.report_presence("phone", "owner", "home")
        self.clock.advance(10)
        self.assertEqual(self.engine.status()["household"], "occupied")
        self.assertIsNone(self._reason())  # known to be home, so nothing is unknown yet
        self.clock.advance(alarm.DEFAULT_STALE_S)
        self.assertEqual(self._reason(), "no_device")

    def test_reasons_match_the_contract(self):
        field = api_contract.AlarmStatus.model_json_schema()["properties"]["auto_idle_reason"]
        self.assertEqual(field["anyOf"][0]["enum"],
                         [alarm.IDLE_NO_DEVICE, alarm.IDLE_SILENT_DEVICES, alarm.IDLE_LOCATION_UNKNOWN])


class IdlePruneLoopTests(unittest.IsolatedAsyncioTestCase):
    setUp = IdleEngineTests.setUp
    _engine = IdleEngineTests._engine
    _enroll = IdleEngineTests._enroll
    assert_notices = IdleEngineTests.assert_notices
    _lose_the_notice = IdleEngineTests._lose_the_notice
    _watch_the_lock = IdleEngineTests._watch_the_lock

    async def test_the_daily_evaluation_finds_an_expired_credential_in_a_quiet_house(self):
        with mock.patch.object(alarm, "PRUNE_INTERVAL_S", 0.01):
            self._enroll("phone", expires_at=self.clock() + 10)
            self.engine.recover()
            self.addAsyncCleanup(self.engine.shutdown)
            self.clock.advance(10)
            held = self._watch_the_lock()
            async with asyncio.timeout(10):
                while not self.notifier.sent:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
        self.assert_notices("no_device")
        self.assertNotIn(False, held)

    async def test_the_daily_evaluation_sends_an_unsent_notice_again(self):
        self._lose_the_notice()
        with mock.patch.object(alarm, "PRUNE_INTERVAL_S", 0.01):
            self.engine._ensure_prune_task()
            self.addAsyncCleanup(self.engine.shutdown)
            async with asyncio.timeout(10):
                while not self.notifier.sent:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
        self.assert_notices("no_device")


CURRENT = {"X-Hestia-Contract-Version": api_contract.ALARM_IDLE_VERSION_LABEL}
PREVIOUS = {"X-Hestia-Contract-Version": api_contract.ALARM_DEVICES_VERSION_LABEL}


class IdleApiTests(unittest.IsolatedAsyncioTestCase):
    # Reuse the alarm API fixture without importing the TestCase (unittest would run it twice).
    headers = test_alarm_api.AlarmApiTests.headers
    _hdt1 = test_alarm_api.AlarmApiTests._hdt1
    _auth_device = test_alarm_api.AlarmApiTests._auth_device

    async def asyncSetUp(self):
        await test_alarm_api.AlarmApiTests.asyncSetUp(self)
        self.notifier = self.rt.alarm_engine.notifier = Notifier()
        self.notifier.engine = self.rt.alarm_engine

    def _store(self):
        return device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=test_alarm_api.SECRET)

    def assert_notices(self, count):
        self.assertEqual(idle_rows(self.sessions), [("system", None, "no_device")] * count)
        self.assertEqual(len(self.notifier.sent), count)

    def _drop_grant(self, permission):
        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(
                db.PermissionGrant.username == "admin", db.PermissionGrant.permission_id == permission))

    async def test_every_route_that_empties_the_quorum_tells_at_once(self):
        """No evaluation runs between the departure and the assertion, so each route reports it itself."""
        with self.sessions.begin() as session:  # a second admin, so that "admin" may be disabled
            session.get(db.User, "operator").role = "admin"

        async def manager(device):
            response = await self.client.post(alarm.PATH_DEVICES_UNENROLL, json={"device_id": device["token_id"]},
                                              headers={**self.headers("admin"), **PREVIOUS})
            self.assertEqual(response.status, 200, await response.text())

        async def itself(device):
            response = await self.client.post(device_token.REVOKE_PATH, json={"token_id": device["token_id"]},
                                              headers=self._auth_device(device))
            self.assertEqual((response.status, await response.json()), (200, {"ok": True}))

        async def owner(device):
            self._store().revoke("admin", device["token_id"])

        async def rotation(device):
            self._store().exchange("admin", "Vesta", device["token"], generation=self._generation())

        async def own_password(_device):
            store_sql.set_user_password("admin", auth.hash_password("synthetic-pass-1"), path=self.path)

        async def password_reset(_device):
            store_sql.set_user_db("admin", auth.hash_password("synthetic-pass-2"), path=self.path)

        async def permission(_device):
            current = store_sql.get_user_grants("admin", actor="admin", path=self.path)
            store_sql.replace_user_grants("admin", [row for row in current["direct"]
                                                    if row["permission_id"] != alarm.PERMISSION_REPORT],
                                          actor="admin", path=self.path)
            with self.sessions.begin() as session:
                session.add(db.PermissionGrant(username="admin", permission_id=alarm.PERMISSION_REPORT))

        async def permission_found_by_use(device):
            self._drop_grant(alarm.PERMISSION_REPORT)
            self.assertEqual(self._store().identify(device["token"], slide=False)["status"], "ok")
            with self.sessions.begin() as session:
                session.add(db.PermissionGrant(username="admin", permission_id=alarm.PERMISSION_REPORT))

        async def permission_of_a_presence_only_device(device):
            with self.sessions.begin() as session:
                row = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
                row.issued_permissions = PRESENCE_SCOPE
            self._drop_grant(alarm.PERMISSION_REPORT)
            self.assertEqual(self._store().identify(device["token"], slide=False)["status"], "forbidden")
            with self.sessions.begin() as session:
                session.add(db.PermissionGrant(username="admin", permission_id=alarm.PERMISSION_REPORT))

        async def token_room(_device):
            store = self._store()
            for number in range(device_token.MAX_ACTIVE_TOKENS):
                with mock.patch.object(store, "_moment", return_value=web._now() + number + 1):
                    store.redeem(store.issue_code("admin")["code"], f"Synthetic phone {number}")

        async def same_name_login(_device):
            store = self._store()
            with store._transaction() as session:
                store._make_token_room(session, "admin", "Vesta", web._now(), rotate=True)

        async def owner_lost(device):
            with self.sessions.begin() as session:
                session.get(db.User, "admin").disabled = True
            self.assertEqual(self._store().identify(device["token"], slide=False)["status"], "revoked")
            with self.sessions.begin() as session:
                session.get(db.User, "admin").disabled = False

        async def disabled(_device):
            self.assertEqual(store_sql.set_user_disabled("admin", True, path=self.path), "ok")
            self.assertEqual(store_sql.set_user_disabled("admin", False, path=self.path), "ok")

        routes = (manager, itself, owner, rotation, own_password, password_reset, permission, permission_found_by_use,
                  permission_of_a_presence_only_device, token_room, same_name_login, owner_lost, disabled)
        for count, leave in enumerate(routes, 1):
            with self.subTest(route=leave.__name__):
                device = self._hdt1_again()
                self.assert_notices(count - 1)
                await leave(device)
                self.assert_notices(count)
                with self.sessions.begin() as session:  # leave the next route no other credential
                    session.execute(delete(db.AlarmPresence))
                    session.query(db.BudgetReceiptDeviceToken).update(
                        {"revoked_at": web._now(), "owner_revoked_at": None})

    def _generation(self):
        with self.sessions() as session:
            return session.get(db.User, "admin").credential_generation

    def _hdt1_again(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        return self._store().exchange("admin", "Vesta", generation=self._generation(), presence_opt_in=True)

    async def test_a_lower_role_that_may_not_report_presence_tells_at_once(self):
        store_sql.activate_catalog_compat(path=self.path)
        _live_token(self.sessions, "operator-phone", "admin", web._now(), actor="operator",
                    issued_permissions=PRESENCE_SCOPE)
        self.rt.alarm_engine.enroll("operator-phone", "operator")
        self.assert_notices(0)
        self.assertEqual(store_sql.set_user_role("operator", "viewer", path=self.path), "ok")
        with self.sessions() as session:  # nobody revoked it: only the role stopped it counting
            self.assertIsNone(session.get(db.BudgetReceiptDeviceToken, "operator-phone").revoked_at)
        self.assert_notices(1)

    async def test_two_devices_revoked_at_once_are_one_notice(self):
        store_sql.activate_catalog_compat(path=self.path)
        _live_token(self.sessions, OPERATOR_PHONE, "admin", web._now(), actor="operator",
                    issued_permissions=PRESENCE_SCOPE)
        self.rt.alarm_engine.enroll(OPERATOR_PHONE, "operator")
        devices = [self._hdt1()["token_id"], OPERATOR_PHONE]  # one phone each (#476)
        self.assert_notices(0)
        together = threading.Barrier(2)

        def revoke(token_id):
            together.wait(10)
            return self._store().revoke("admin", token_id)

        await asyncio.gather(*(asyncio.to_thread(revoke, token_id) for token_id in devices))
        self.assert_notices(1)

    async def test_a_replaced_phone_is_no_departure(self):
        self._hdt1()
        self._hdt1()  # takes reporting over from the first in one transaction (#476)
        self.assert_notices(0)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(db.Audit).where(
                db.Audit.action == alarm.AUDIT_AUTO_IDLE)), 0)

    async def test_the_service_stops_watching_when_it_stops(self):
        device = self._hdt1()
        self.assertEqual(alarm._watching, [self.rt.alarm_engine])
        await self.client.close()
        self.assertEqual(alarm._watching, [])
        self._store().revoke("admin", device["token_id"])
        self.assert_notices(0)

    async def test_the_reason_is_negotiated_and_old_payloads_are_byte_identical(self):
        async def status(extra):
            response = await self.client.get(alarm.PATH_STATUS, headers={**self.headers("admin"), **extra})
            self.assertEqual(response.status, 200)
            return await response.read()

        current = json.loads(await status(CURRENT))
        api_contract.AlarmStatus.model_validate(current)
        self.assertEqual(current.pop("auto_idle_reason"), "no_device")
        for extra in ({}, PREVIOUS, {"X-Hestia-Contract-Version": "0.90.0"}, {"X-Hestia-Contract-Version": "nope"}):
            with self.subTest(header=extra):
                old = await status(extra)
                self.assertEqual(old, json.dumps(current).encode())
                api_contract.AlarmStatus.model_validate_json(old)
        await self.client.put(alarm.PATH_MODE, json={"mode": "armed"}, headers=self.headers("admin"))
        self.assertIsNone(json.loads(await status(CURRENT))["auto_idle_reason"])

    async def test_the_journal_row_is_negotiated_and_for_alarm_viewers_only(self):
        self.rt.audit_engine = self.engine_db
        device = self._hdt1()
        self._store().revoke("admin", device["token_id"])

        async def actions(user, extra):
            response = await self.client.get("/api/audit", headers={**self.headers(user), **extra})
            self.assertEqual(response.status, 200)
            return [row["action"] for row in (await response.json())["events"]]

        self.assertIn("alarm_auto_idle", await actions("admin", CURRENT))
        self.assertNotIn("alarm_auto_idle", await actions("viewer", CURRENT))
        with self.sessions.begin() as session:
            session.add_all(db.Audit(ts=1.0, actor="system", action="alarm_push", target=target)
                            for target in (None, "synthetic-event"))
            session.flush()
            # Enough to fill the feed on their own: an old client must not get a shorter one.
            session.add_all(db.Audit(ts=2.0, actor="system", action=action, target="auto_idle")
                            for action in ("alarm_push", "alarm_auto_idle") for _ in range(store_sql.AUDIT_FEED_ROWS))
        self.assertEqual(await actions("admin", CURRENT), ["alarm_auto_idle"] * store_sql.AUDIT_FEED_ROWS)
        for extra in ({}, PREVIOUS, {"X-Hestia-Contract-Version": "nope"}):
            with self.subTest(header=extra):
                self.assertEqual(await actions("admin", extra), ["alarm_push"] * 2)


if __name__ == "__main__":
    unittest.main()
