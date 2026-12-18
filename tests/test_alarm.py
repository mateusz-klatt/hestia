"""Occupancy, arming, quiet hours, debounce, entry delay, and notifier hook."""
from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from sqlalchemy import delete, event as db_event, exc as db_error, text

from hestia import alarm, alarm_api, authz, db, proxy, server, store_sql, web
from hestia.alarm import AlarmEngine, NoOpAlarmNotifier
from hestia.budget.device_token import DeviceTokenStore
from hestia.protocol import Frame, build_frame, tlv


def _live_token(sessions, device_id, username, now, **fields):
    """A synthetic live hdt1 credential row for an enrollment (no bearer, synthetic HMAC)."""
    values = dict(
        id=device_id, owner=username, actor=None, device_name="synthetic",
        token_hmac=hashlib.sha256(device_id.encode()).hexdigest(), issued_permissions=None,
        created_at=now, expires_at=now + 10 ** 7, hard_expires_at=now + 10 ** 8,
        sliding_written_at=now, last_used_at=None, revoked_at=None,
    )
    values.update(fields)
    with sessions.begin() as session:
        session.merge(db.BudgetReceiptDeviceToken(**values))


class _Clock:
    def __init__(self, value=1_700_000_000.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class _AlarmClock(_Clock):
    def __init__(self, test):
        super().__init__()
        self.monotonic = _Clock(0.0)
        test.enterContext(mock.patch.object(alarm, "_monotonic", self.monotonic))

    def advance(self, seconds):
        super().advance(seconds)
        self.monotonic.advance(max(0, seconds))


class _WorkerBarrier:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.release = threading.Event()

    def pause(self):
        self.loop.call_soon_threadsafe(self.entered.set)
        if not self.release.wait(10):
            raise TimeoutError("test did not release worker")

    async def wait(self):
        await asyncio.wait_for(self.entered.wait(), 10)


class _Registry:
    def __init__(self, nodes):
        self.nodes = nodes


class HelperTests(unittest.TestCase):
    def test_quiet_hours_same_day_wrap_and_invalid(self):
        zone = ZoneInfo("Europe/Warsaw")
        from datetime import datetime
        winter_late = datetime(2026, 1, 15, 23, 30, tzinfo=zone).timestamp()
        winter_early = datetime(2026, 1, 16, 5, 30, tzinfo=zone).timestamp()
        winter_day = datetime(2026, 1, 16, 12, 0, tzinfo=zone).timestamp()
        self.assertTrue(alarm.in_quiet_hours(winter_late, "23:00", "06:00", zone=zone))
        self.assertTrue(alarm.in_quiet_hours(winter_early, "23:00", "06:00", zone=zone))
        self.assertFalse(alarm.in_quiet_hours(winter_day, "23:00", "06:00", zone=zone))
        self.assertTrue(alarm.in_quiet_hours(winter_day, "10:00", "18:00", zone=zone))
        self.assertFalse(alarm.in_quiet_hours(winter_day, "23:00", "23:00", zone=zone))
        self.assertFalse(alarm.in_quiet_hours(winter_day, "nope", "06:00", zone=zone))
        self.assertTrue(alarm.in_quiet_hours(winter_late, 1380, 360, zone=zone))
        self.assertFalse(alarm.in_quiet_hours(winter_day, 1440, 360, zone=zone))
        self.assertEqual(alarm.format_hhmm(1380), "23:00")
        self.assertEqual(alarm.format_hhmm(360), "06:00")
        self.assertIsNone(alarm.parse_hhmm("24:00"))
        self.assertIsNone(alarm.parse_hhmm(None))
        with mock.patch.object(alarm, "configured_zone", return_value=zone):
            self.assertTrue(alarm.in_quiet_hours(winter_late, "23:00", "06:00"))

    def test_configured_zone_fallback(self):
        self.assertEqual(str(alarm.configured_zone("Europe/Warsaw")), "Europe/Warsaw")
        self.assertEqual(str(alarm.configured_zone("Not/A_Zone")), "Europe/Warsaw")
        self.assertEqual(str(alarm.configured_zone("")), "Europe/Warsaw")
        with mock.patch.dict(os.environ, {"HESTIA_TZ": "Not/A_Zone"}):
            self.assertEqual(str(alarm.configured_zone()), "Europe/Warsaw")

    def test_sensors_from_registry_and_parse(self):
        registry = _Registry({
            "18": {"type": "door", "name": "Front"},
            "15": {"type": "motion"},
            "5": {"type": "light"},
            "bad": {"type": "door"},
            "300": {"type": "door"},
            "018": {"type": "door"},
            16: "not-a-dict",
        })
        sensors = alarm.sensors_from_registry(registry)
        self.assertEqual(sensors, [{"node": 15, "kind": "motion"}, {"node": 18, "kind": "door"}])
        self.assertEqual(alarm.sensors_from_registry(SimpleNamespace()), [])
        self.assertEqual(alarm.parse_sensors("not-json"), [])
        self.assertEqual(alarm.parse_sensors('[{"node": 1, "kind": "door"}]'), [{"node": 1, "kind": "door"}])
        self.assertEqual(alarm.parse_sensors({"node": 1}), [])
        self.assertEqual(alarm.parse_sensors([None, {"node": True, "kind": "door"}, {"node": 1, "kind": "door"},
                                              {"node": 1, "kind": "door"}]),
                         [{"node": 1, "kind": "door"}])

    def test_coordinates_and_quota(self):
        self.assertTrue(alarm.forbidden_coordinates({"state": "home", "lat": 1}))
        self.assertFalse(alarm.forbidden_coordinates({"state": "home"}))
        self.assertFalse(alarm.forbidden_coordinates("x"))
        alarm.reset_limits()
        self.assertIsNone(alarm.take_quota(("t", "a"), 2, 60.0, 10.0))
        self.assertIsNone(alarm.take_quota(("t", "a"), 2, 60.0, 11.0))
        self.assertEqual(alarm.take_quota(("t", "a"), 2, 60.0, 12.0), 58)
        alarm.reset_limits()
        self.assertIsNone(alarm.take_quota(("old",), 1, 60.0, 10.0))
        self.assertIsNone(alarm.take_quota(("old",), 1, 60.0, 80.0))
        alarm.reset_limits()
        with mock.patch.object(alarm, "_MAX_BUCKETS", 0):
            self.assertEqual(alarm.take_quota(("new",), 1, 60.0, 1.0), 60)

    def test_noop_notifier_and_effective_armed(self):
        NoOpAlarmNotifier().notify_fired({"id": "x"})
        NoOpAlarmNotifier().notify_auto_idle()
        self.assertFalse(alarm.effective_armed("disarmed", "empty"))
        self.assertTrue(alarm.effective_armed("armed", "occupied"))
        self.assertTrue(alarm.effective_armed("auto", "empty"))
        self.assertFalse(alarm.effective_armed("auto", "unknown"))
        self.assertFalse(alarm.effective_armed("auto", "occupied"))

    def test_occupancy_quorum_per_person(self):
        now = 1000.0
        stale = 100
        owner_home = ("owner", "home", now)
        owner_away = ("owner", "away", now)
        spouse_away = ("spouse", "away", now)
        # owner iPhone home + owner Android away = owner away; spouse away → empty.
        occ = alarm.occupancy_from_reports([owner_home, owner_away, spouse_away], now=now, stale_s=stale)
        self.assertEqual(occ["household"], "empty")
        self.assertEqual({row["username"]: row["presence"] for row in occ["members"]},
                         {"owner": "away", "spouse": "away"})
        stale_home = ("owner", "home", now - 200)
        occ = alarm.occupancy_from_reports([stale_home], now=now, stale_s=stale)
        self.assertEqual(occ["household"], "unknown")
        self.assertEqual(occ["members"][0]["presence"], "unknown")
        occ = alarm.occupancy_from_reports([owner_home, spouse_away], now=now, stale_s=stale)
        self.assertEqual(occ["household"], "occupied")
        self.assertEqual(alarm.occupancy_from_reports([], now=now, stale_s=stale)["household"], "unknown")
        self.assertEqual(alarm._person_presence([("maybe", now)], now=now, stale_s=stale), "unknown")
        enrolled = ("owner", None, None)
        occ = alarm.occupancy_from_reports([enrolled, spouse_away], now=now, stale_s=stale)
        self.assertEqual(occ["household"], "unknown")
        self.assertEqual({row["username"]: row["presence"] for row in occ["members"]},
                         {"owner": "unknown", "spouse": "away"})
        self.assertEqual(alarm._person_presence([(None, None)], now=now, stale_s=stale), "unknown")
        self.assertEqual(alarm._person_presence([("home", None)], now=now, stale_s=stale), "unknown")


class EngineTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "alarm.db"
        os.environ["HESTIA_DB"] = str(self.path)
        self.addCleanup(lambda: os.environ.pop("HESTIA_DB", None))
        self.engine_db, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(self.engine_db, {"owner": "h", "spouse": "h"})
        self.clock = _AlarmClock(self)
        self.audit = []
        self.bus = proxy.EventBus()
        self.fired = []
        self.engine = AlarmEngine(
            sessions=self.sessions, event_bus=self.bus, clock=self.clock,
            audit=lambda actor, action, **kw: self.audit.append((actor, action, kw)),
            notifier=SimpleNamespace(notify_fired=self.fired.append, notify_auto_idle=mock.Mock()),
            registry=_Registry({"18": {"type": "door"}, "16": {"type": "motion"}}),
            zone=ZoneInfo("Europe/Warsaw"),
        )

    def _arm_sensors(self):
        self.engine.put_settings({
            "entry_delay_s": 0,
            "enabled_sensors": [{"node": 18, "kind": "door"}, {"node": 16, "kind": "motion"}],
            "quiet_hours": {"start": "23:00", "end": "06:00"},
        }, "owner")
        self.engine.set_mode("armed", "owner")

    def _enroll(self, device_id, username="owner"):
        _live_token(self.sessions, device_id, username, self.clock())
        self.engine.enroll(device_id, username)

    def test_a_failed_arming_check_does_not_undo_the_change(self):
        for results in ([ValueError("before"), (True, {}, None)], [(False, {}, None), ValueError("after")]):
            with self.subTest(results=results):
                self._enroll("phone")
                with (mock.patch.object(AlarmEngine, "_arming_projection", side_effect=results),
                      self.assertLogs(alarm.log, "ERROR") as logs):
                    self.engine.unenroll("phone")
                self.assertEqual(len(logs.output), 1)
                self.assertIn("alarm arming check failed", logs.output[0])
                with self.sessions() as session:
                    self.assertFalse(alarm.is_enrolled(session, "phone"))
                    self.assertIsNone(session.get(db.AppMeta, alarm._ARMED_AT_KEY))

    def test_a_failed_arming_time_write_does_not_undo_a_revocation(self):
        for device_id, username, state in (("home-phone", "spouse", "home"), ("away-phone", "owner", "away")):
            self._enroll(device_id, username)
            self.engine.report_presence(device_id, username, state)
        self.assertFalse(self.engine.status()["effective_armed"])
        with self.sessions.begin() as session:
            session.execute(text(
                "CREATE TRIGGER refuse_armed_at BEFORE INSERT ON app_meta WHEN NEW.key = 'alarm_armed_at' "
                "BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END"))
        with alarm.watching_quorum(self.engine), self.assertLogs(alarm.log, "ERROR") as logs:
            self.assertEqual(store_sql.set_user_disabled("spouse", True, path=self.path), "ok")
        self.assertIn("alarm arming time not stored", logs.output[0])
        with self.sessions() as session:
            self.assertTrue(session.get(db.User, "spouse").disabled)
            self.assertFalse(alarm.is_enrolled(session, "home-phone"))
            self.assertIsNone(session.get(db.AppMeta, alarm._ARMED_AT_KEY))
        self.assertTrue(self.engine.status()["effective_armed"])

    def test_an_arming_time_write_that_ends_the_transaction_fails_the_revocation(self):
        """SQLite undoes the whole transaction on some errors, such as a full disk."""
        for device_id, username, state in (("home-phone", "spouse", "home"), ("away-phone", "owner", "away")):
            self._enroll(device_id, username)
            self.engine.report_presence(device_id, username, state)
        with self.sessions.begin() as session:
            session.execute(text(
                "CREATE TRIGGER refuse_armed_at BEFORE INSERT ON app_meta WHEN NEW.key = 'alarm_armed_at' "
                "BEGIN SELECT RAISE(ROLLBACK, 'synthetic full disk'); END"))
        with alarm.watching_quorum(self.engine), self.assertRaises(db_error.SQLAlchemyError):
            store_sql.set_user_disabled("spouse", True, path=self.path)
        with self.sessions() as session:
            self.assertFalse(session.get(db.User, "spouse").disabled)
            self.assertTrue(alarm.is_enrolled(session, "home-phone"))

    def test_explicit_auto_arming_is_timestamped_in_its_transaction(self):
        def armed_at():
            with self.sessions() as session:
                return float(session.get(db.AppMeta, alarm._ARMED_AT_KEY).value)

        self._enroll("away-phone")
        self.clock.advance(1)
        self.engine.report_presence("away-phone", "owner", "away")
        self.assertEqual(armed_at(), self.clock())

        self.engine.put_settings({"presence_stale_s": 60}, "owner")
        self.clock.advance(61)
        self.engine.put_settings({"presence_stale_s": 120}, "owner")
        self.assertEqual(armed_at(), self.clock())

        for remove in (lambda: self.engine.unenroll("home-phone"),
                       lambda: self.engine.remove_device("home-phone", "owner"),
                       lambda: self.engine.withdraw_presence("home-phone", "spouse")):
            old = armed_at()
            self.clock.advance(1)
            _live_token(self.sessions, "home-phone", "spouse", self.clock(),
                        issued_permissions=json.dumps([alarm.PERMISSION_REPORT]))
            self.engine.enroll("home-phone", "spouse")
            self.assertEqual(armed_at(), old)
            self.engine.report_presence("home-phone", "spouse", "home")
            self.clock.advance(1)
            remove()
            self.assertEqual(armed_at(), self.clock())

        self._enroll("rollback-phone", "spouse")
        self.engine.report_presence("rollback-phone", "spouse", "home")
        old = armed_at()
        self.clock.advance(1)
        with self.sessions() as session, alarm.watching_quorum(self.engine):
            alarm.unenroll_device(session, "rollback-phone")
            self.assertEqual(float(session.get(db.AppMeta, alarm._ARMED_AT_KEY).value), self.clock())
            session.rollback()
        self.assertEqual(armed_at(), old)

    def test_status_defaults_and_settings_seed_from_registry(self):
        status = self.engine.status()
        self.assertEqual(status["mode"], "auto")
        self.assertFalse(status["effective_armed"] is None)
        self.assertIsNone(status["last_event"])
        settings = self.engine.get_settings()
        self.assertEqual(settings["entry_delay_s"], 30)
        self.assertEqual(settings["enabled_sensors"],
                         [{"node": 16, "kind": "motion"}, {"node": 18, "kind": "door"}])
        self.engine.put_settings({"enabled_sensors": []}, "owner")
        self.assertEqual(self.engine.get_settings()["enabled_sensors"], [])
        self.engine.registry = _Registry({"1": {"type": "door"}})
        self.assertEqual(self.engine.get_settings()["enabled_sensors"], [])

    def test_presence_quorum_auto_arm_and_unknown_blocks(self):
        self._enroll("iphone")
        self._enroll("android")
        self._enroll("spouse-phone", "spouse")
        self.engine.report_presence("iphone", "owner", "home")
        self.engine.report_presence("android", "owner", "away")
        self.engine.report_presence("spouse-phone", "spouse", "away")
        status = self.engine.status()
        self.assertEqual(status["household"], "empty")
        self.assertTrue(status["effective_armed"])
        self.clock.advance(90_000)
        status = self.engine.status()
        self.assertEqual(status["household"], "unknown")
        self.assertFalse(status["effective_armed"])
        self._enroll("ghost-phone")
        status = self.engine.status()
        self.assertEqual(status["household"], "unknown")
        self.assertFalse(status["effective_armed"])
        self.engine.unenroll("ghost-phone")
        self.engine.unenroll("iphone")
        self.engine.unenroll("android")
        status = self.engine.status()
        self.assertEqual(status["household"], "unknown")
        self.assertEqual([row["username"] for row in status["members"]], ["spouse"])

    def test_no_enrollment_never_auto_arms(self):
        self.engine.set_mode("auto", "owner")
        status = self.engine.status()
        self.assertEqual((status["household"], status["members"], status["effective_armed"]),
                         ("unknown", [], False))
        self.engine.set_mode("armed", "owner")
        self.assertTrue(self.engine.status()["effective_armed"])

    def test_enrolled_without_report_blocks_auto_arm(self):
        self._enroll("iphone")
        self._enroll("spouse-phone", "spouse")
        self.engine.report_presence("spouse-phone", "spouse", "away")
        status = self.engine.status()
        self.assertEqual(status["household"], "unknown")
        self.assertFalse(status["effective_armed"])
        with self.assertRaises(ValueError) as caught:
            self.engine.report_presence("unenrolled", "owner", "away")
        self.assertEqual(str(caught.exception), "alarm_device_forbidden")

    def test_withdrawn_device_tokens_leave_the_quorum_and_are_unenrolled(self):
        now = self.clock()
        self._enroll("spouse-phone", "spouse")
        self.engine.report_presence("spouse-phone", "spouse", "away")
        for name, fields in (("revoked", {"revoked_at": now - 1}), ("missing", None)):
            with self.subTest(token=name):
                self._enroll("owner-phone")
                self.engine.report_presence("owner-phone", "owner", "home")
                self.assertFalse(self.engine.status()["effective_armed"])
                with self.sessions.begin() as session:
                    token = session.get(db.BudgetReceiptDeviceToken, "owner-phone")
                    if fields is None:
                        session.delete(token)
                    else:
                        token.revoked_at = fields["revoked_at"]
                status = self.engine.status()
                self.assertTrue(status["effective_armed"])
                self.assertEqual([row["username"] for row in status["members"]], ["spouse"])
                with self.sessions() as session:
                    self.assertIsNone(session.get(db.AlarmPresence, "owner-phone"))
                with self.assertRaises(ValueError):
                    self.engine.report_presence("owner-phone", "owner", "home")

    def test_expired_device_away_becomes_unknown_while_fresh(self):
        self._enroll("owner-phone")
        self._enroll("spouse-phone", "spouse")
        self.engine.report_presence("owner-phone", "owner", "away")
        self.engine.report_presence("spouse-phone", "spouse", "away")
        self.assertTrue(self.engine.status()["effective_armed"])

        with self.sessions.begin() as session:
            token = session.get(db.BudgetReceiptDeviceToken, "owner-phone")
            token.expires_at = self.clock()

        status = self.engine.status()
        self.assertEqual((status["household"], status["effective_armed"]), ("unknown", False))
        self.assertEqual({row["username"]: row["presence"] for row in status["members"]},
                         {"owner": "unknown", "spouse": "away"})

    def test_expired_device_home_counts_until_stale(self):
        self._enroll("spouse-phone", "spouse")
        self.engine.report_presence("spouse-phone", "spouse", "away")
        for name, fields in (("expired", ("expires_at",)), ("hard-expired", ("expires_at", "hard_expires_at"))):
            with self.subTest(token=name):
                self._enroll("owner-phone")
                self.engine.report_presence("owner-phone", "owner", "home")
                with self.sessions.begin() as session:
                    token = session.get(db.BudgetReceiptDeviceToken, "owner-phone")
                    for key in fields:
                        setattr(token, key, self.clock() - 1)
                status = self.engine.status()
                self.assertEqual((status["household"], status["effective_armed"]), ("occupied", False))
                self.assertEqual(status["members"][0], {"username": "owner", "presence": "home"})
                with self.assertRaises(ValueError):
                    self.engine.report_presence("owner-phone", "owner", "away")
                self.clock.advance(alarm.DEFAULT_STALE_S + 1)
                self.engine.report_presence("spouse-phone", "spouse", "away")
                status = self.engine.status()
                self.assertEqual((status["household"], status["effective_armed"]), ("unknown", False))
                self.clock.advance(alarm.DEFAULT_SILENT_DEVICE_S)
                self.engine.report_presence("spouse-phone", "spouse", "away")
                status = self.engine.status()
                self.assertEqual((status["household"], status["effective_armed"]), ("empty", True))
                with self.sessions.begin() as session:
                    alarm.unenroll_device(session, "owner-phone")

    def test_an_only_phone_expiring_never_auto_arms_and_is_replaced(self):
        self._enroll("owner-phone")
        self.engine.report_presence("owner-phone", "owner", "home")
        with self.sessions.begin() as session:
            token = session.get(db.BudgetReceiptDeviceToken, "owner-phone")
            token.expires_at = token.hard_expires_at = self.clock() - 1
        for advance, household in ((0, "occupied"), (alarm.DEFAULT_STALE_S + 1, "unknown"),
                                   (alarm.DEFAULT_SILENT_DEVICE_S, "unknown")):
            self.clock.advance(advance)
            status = self.engine.status()
            self.assertEqual((status["household"], status["effective_armed"]), (household, False))
        self._enroll("owner-new-phone")
        self.engine.report_presence("owner-new-phone", "owner", "away")
        status = self.engine.status()
        self.assertEqual((status["household"], status["effective_armed"]), ("empty", True))
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmPresence, "owner-phone"))

    def test_long_silent_device_leaves_the_quorum_until_it_reports(self):
        self._enroll("spouse-phone", "spouse")
        self.engine.report_presence("spouse-phone", "spouse", "away")
        self._enroll("lost-phone")
        self.clock.advance(alarm.DEFAULT_SILENT_DEVICE_S - 1)
        for offset, members, household in (
            (-1, ["owner", "spouse"], "unknown"), (0, ["spouse"], "empty"), (1, ["spouse"], "empty"),
        ):
            with self.subTest(seconds_from_cutoff=offset):
                self.engine.report_presence("spouse-phone", "spouse", "away")
                status = self.engine.status()
                self.assertEqual((status["household"], status["effective_armed"]), (household, offset >= 0))
                self.assertEqual([row["username"] for row in status["members"]], members)
                self.clock.advance(1)
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.AlarmPresence, "lost-phone"))
        self.engine.report_presence("lost-phone", "owner", "home")
        status = self.engine.status()
        self.assertEqual((status["household"], status["effective_armed"]), ("occupied", False))
        self.clock.advance(alarm.DEFAULT_SILENT_DEVICE_S + 1)
        self.engine.report_presence("spouse-phone", "spouse", "home")
        self.assertEqual([row["username"] for row in self.engine.status()["members"]], ["spouse"])

    def test_only_silent_devices_keep_the_household_unknown(self):
        self._enroll("lost-phone")
        self.engine.report_presence("lost-phone", "owner", "away")
        self.assertTrue(self.engine.status()["effective_armed"])
        self.clock.advance(alarm.DEFAULT_SILENT_DEVICE_S + 1)
        status = self.engine.status()
        self.assertEqual((status["household"], status["members"], status["effective_armed"]),
                         ("unknown", [], False))

    def test_viewer_home_or_stale_does_not_block_auto_arm(self):
        store_sql.set_user_role("spouse", "operator", path=self.path)
        store_sql.add_user("observer", "synthetic", "viewer", path=self.path)
        store_sql.activate_catalog_compat(path=self.path)
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="observer", permission_id=alarm.PERMISSION_REPORT))
        self._enroll("operator-phone", "spouse")
        for state, age in (("home", 0), ("away", alarm.DEFAULT_STALE_S + 1)):
            with self.subTest(state=state, age=age):
                _live_token(self.sessions, "observer-phone", "observer", self.clock())
                with self.sessions.begin() as session:
                    session.merge(db.AlarmPresence(
                        device_id="observer-phone", username="observer",
                        state=state, reported_at=self.clock() - age,
                    ))
                report = self.engine.report_presence("operator-phone", "spouse", "away")
                self.assertTrue(report["effective_armed"])
                status = self.engine.status()
                self.assertTrue(status["effective_armed"])
                self.assertEqual([row["username"] for row in status["members"]], ["spouse"])
                with self.sessions() as session:
                    self.assertIsNone(session.get(db.AlarmPresence, "observer-phone"))
        self.engine.report_presence("operator-phone", "spouse", "home")
        self.assertFalse(self.engine.status()["effective_armed"])

    def test_compat_projects_presence_only_for_household_roles(self):
        store_sql.add_user("observer", "synthetic", "viewer", path=self.path)
        store_sql.set_user_role("spouse", "operator", path=self.path)
        store_sql.activate_catalog_compat(path=self.path)
        for username, allowed in (("owner", True), ("spouse", True), ("observer", False)):
            with self.subTest(username=username), self.sessions() as session:
                self.assertEqual(authz.authorize(session, username, alarm.PERMISSION_REPORT), allowed)
        store_sql.set_user_role("spouse", "viewer", path=self.path)
        with self.sessions() as session:
            self.assertFalse(authz.authorize(session, "spouse", alarm.PERMISSION_REPORT))

    def test_custom_quorum_rechecks_grants_and_unenrolls_revoked_devices(self):
        store_sql.add_user("observer", "synthetic", "viewer", path=self.path)
        self._enroll("owner-phone")
        self._enroll("observer-phone", "observer")
        self._enroll("observer-tablet", "observer")
        with self.sessions.begin() as session:
            session.add(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_CUSTOM))
            session.add_all(db.PermissionGrant(username=username, permission_id=alarm.PERMISSION_REPORT)
                            for username in ("owner", "observer"))
        self.engine.report_presence("owner-phone", "owner", "away")
        self.engine.report_presence("observer-phone", "observer", "home")
        self.assertEqual(self.engine.status()["household"], "occupied")
        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(
                db.PermissionGrant.username == "observer",
                db.PermissionGrant.permission_id == alarm.PERMISSION_REPORT,
            ))
        with self.assertRaisesRegex(ValueError, "alarm_device_forbidden"):
            self.engine.report_presence("observer-phone", "observer", "home")
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmPresence, "observer-phone"))
            self.assertIsNone(session.get(db.AlarmPresence, "observer-tablet"))
        self.assertTrue(self.engine.status()["effective_armed"])

    def test_presence_rejects_bad_state_device_and_user(self):
        with self.assertRaises(ValueError):
            self.engine.report_presence("iphone", "owner", "orbit")
        with self.assertRaises(ValueError):
            self.engine.report_presence("", "owner", "home")
        with self.assertRaises(ValueError):
            self.engine.report_presence("iphone", "ghost", "home")
        self._enroll("iphone")
        self.engine.report_presence("iphone", "owner", "home")
        self.engine.report_presence("iphone", "owner", "away")
        with self.assertRaises(ValueError):
            self.engine.report_presence("iphone", "spouse", "away")
        with self.sessions.begin() as session:
            with self.assertRaises(ValueError):
                alarm.enroll_device(session, "ghost", "x")
            with self.assertRaises(ValueError):
                alarm.enroll_device(session, "owner", "")
            with self.assertRaises(ValueError):
                alarm.enroll_device(session, "spouse", "iphone")
            alarm.enroll_device(session, "owner", "iphone")
            alarm.unenroll_device(session, "missing")

    def test_manual_override_and_invalid_mode(self):
        self._enroll("iphone")
        self.engine.report_presence("iphone", "owner", "home")
        self.engine.set_mode("armed", "owner")
        self.assertTrue(self.engine.status()["effective_armed"])
        self.engine.set_mode("disarmed", "owner")
        self.assertFalse(self.engine.status()["effective_armed"])
        self.engine.set_mode("auto", "owner")
        self.assertFalse(self.engine.status()["effective_armed"])
        with self.assertRaises(ValueError):
            self.engine.set_mode("panic", "owner")

    def test_settings_validation_and_list_ack(self):
        with self.assertRaises(ValueError):
            self.engine.put_settings({"entry_delay_s": -1}, "owner")
        with self.assertRaises(ValueError):
            self.engine.put_settings({"entry_delay_s": True}, "owner")
        with self.assertRaises(ValueError):
            self.engine.put_settings({"quiet_hours": "night"}, "owner")
        with self.assertRaises(ValueError):
            self.engine.put_settings({"quiet_hours": {"start": "25:00", "end": "06:00"}}, "owner")
        with self.assertRaises(ValueError):
            self.engine.put_settings({"presence_stale_s": 1}, "owner")
        with self.assertRaises(ValueError):
            self.engine.put_settings({"presence_stale_s": True}, "owner")
        with self.assertRaises(ValueError):
            self.engine.put_settings({"enabled_sensors": [{"node": 1, "kind": "smoke"}]}, "owner")
        self.engine.put_settings({}, "owner")
        self.engine.put_settings({"quiet_hours": {"end": "07:00"}}, "owner")
        self.assertEqual(self.engine.get_settings()["quiet_hours"]["end"], "07:00")
        self.engine.put_settings({"quiet_hours": {"start": "22:00"}}, "owner")
        self.assertEqual(self.engine.get_settings()["quiet_hours"]["start"], "22:00")
        with self.assertRaises(ValueError):
            self.engine.list_events(limit=0)
        with self.assertRaises(ValueError):
            self.engine.list_events(cursor="nocolon")
        with self.assertRaises(ValueError):
            self.engine.list_events(cursor="x:id")
        with self.assertRaises(KeyError):
            self.engine.ack_event("missing", "owner")
        self._arm_sensors()
        event_id = self.engine.consider_trigger(18, "door")
        row = self.engine.ack_event(event_id, "owner")
        self.assertEqual(row["acked_by"], "owner")
        again = self.engine.ack_event(event_id, "spouse")
        self.assertEqual(again["acked_by"], "owner")
        self.assertIsNone(self.engine.consider_trigger(18, "door"))
        self.clock.advance(61)
        second = self.engine.consider_trigger(18, "door")
        self.assertEqual(self.engine.ack_event(second, "owner")["id"], second)
        page = self.engine.list_events(limit=1)
        self.assertEqual(len(page["events"]), 1)
        self.assertIsNotNone(page["next_cursor"])
        page2 = self.engine.list_events(limit=1, cursor=page["next_cursor"])
        self.assertEqual(len(page2["events"]), 1)
        stamp = self.clock.value
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(id="tie-b", node=1, kind="door", occurred_at=stamp, state="fired"))
            session.add(db.AlarmEventRow(id="tie-a", node=1, kind="door", occurred_at=stamp, state="fired"))
        tied = self.engine.list_events(limit=1, cursor=f"{stamp}:tie-b")
        self.assertEqual(tied["events"][0]["id"], "tie-a")
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="expired-ack", node=1, kind="door",
                occurred_at=self.clock.value - 91 * 86400, state="fired",
            ))
        with self.assertRaises(KeyError):
            self.engine.ack_event("expired-ack", "owner")

    def test_ack_events_through_respects_history_order_and_audits_only_new_acks(self):
        now = self.clock()
        with self.sessions.begin() as session:
            for event_id, ts, state in (
                ("tie-z", now, "fired"), ("tie-b", now, "fired"), ("tie-a", now, "fired"),
                ("pending", now - 1, "pending"), ("cancelled", now - 1, "cancelled"),
                ("already", now - 2, "fired"), ("oldest", now - alarm.EVENT_RETENTION_S, "fired"),
            ):
                session.add(db.AlarmEventRow(id=event_id, node=18, kind="door", occurred_at=ts, state=state,
                                             fire_at=ts))
            already = session.get(db.AlarmEventRow, "already")
            already.acked_by, already.acked_at = "spouse", now - 1
        page = self.engine.list_events(limit=2)
        self.assertEqual([event["id"] for event in page["events"]], ["tie-z", "tie-b"])
        with self.sessions.begin() as session:
            session.add_all([
                db.AlarmEventRow(id="later", node=18, kind="door", occurred_at=now + 1, state="fired"),
                db.AlarmEventRow(id="expired", node=18, kind="door",
                                 occurred_at=now - alarm.EVENT_RETENTION_S - 1, state="fired"),
            ])

        check = mock.Mock()
        self.assertEqual(self.engine.ack_events_through("tie-b", "owner", check), 3)
        check.assert_called_once()
        self.assertEqual(self.engine.ack_events_through("tie-b", "spouse", check), 0)
        with self.assertRaisesRegex(ValueError, "alarm_event_not_fired"):
            self.engine.ack_events_through("pending", "owner", check)
        for missing in ("unknown", "expired"):
            with self.assertRaisesRegex(KeyError, "alarm_event_missing"):
                self.engine.ack_events_through(missing, "owner", check)
        with self.sessions() as session:
            for event_id in ("tie-a", "tie-b", "oldest"):
                row = session.get(db.AlarmEventRow, event_id)
                self.assertEqual((row.acked_by, row.acked_at), ("owner", now))
            for event_id in ("tie-z", "later", "pending", "cancelled", "expired"):
                row = session.get(db.AlarmEventRow, event_id)
                self.assertEqual((row.acked_by, row.acked_at), (None, None))
            already = session.get(db.AlarmEventRow, "already")
            self.assertEqual((already.acked_by, already.acked_at), ("spouse", now - 1))
        self.assertEqual(
            [(row["actor"], row["action"], row["target"], row["detail"])
             for row in store_sql.recent_audit(self.engine_db)],
            [("owner", "alarm_acked", "tie-b", "3")],
        )

    def test_ack_events_through_rolls_back_events_and_audit_together(self):
        with self.sessions.begin() as session:
            for event_id in ("first", "second"):
                session.add(db.AlarmEventRow(id=event_id, node=18, kind="door",
                                            occurred_at=self.clock(), state="fired", fire_at=self.clock()))
        write_audit = store_sql.append_audit_in_session

        def fail_after_audit(session, **fields):
            write_audit(session, **fields)
            self.assertEqual(session.get(db.AlarmEventRow, "first").acked_by, "owner")
            raise RuntimeError("synthetic audit failure")

        with mock.patch.object(store_sql, "append_audit_in_session", side_effect=fail_after_audit):
            with self.assertRaisesRegex(RuntimeError, "synthetic audit failure"):
                self.engine.ack_events_through("second", "owner", mock.Mock())
        self.assertEqual(store_sql.recent_audit(self.engine_db), [])
        self.assertEqual([event["acked_at"] for event in self.engine.list_events()["events"]], [None, None])

    def test_triggers_quiet_hours_unwatched_and_handle_state(self):
        self._arm_sensors()
        from datetime import datetime
        zone = ZoneInfo("Europe/Warsaw")
        self.clock.value = datetime(2026, 1, 15, 23, 30, tzinfo=zone).timestamp()
        self.assertIsNone(self.engine.consider_trigger(16, "motion"))
        door = self.engine.consider_trigger(18, "door")
        self.assertIsNotNone(door)
        self.assertEqual(self.fired[-1]["id"], door)
        self.assertIsNone(self.engine.consider_trigger(99, "door"))
        self.assertIsNone(self.engine.handle_state(18, {"door": "closed"}))
        self.assertIsNone(self.engine.handle_state(16, {"motion": False}))
        self.clock.advance(61)
        self.clock.value = datetime(2026, 1, 16, 12, 0, tzinfo=zone).timestamp()
        self.assertIsNotNone(self.engine.handle_state(16, {"motion": True}))
        self.clock.advance(61)
        self.assertIsNotNone(self.engine.handle_state(18, {"door": "open"}))
        self.engine.set_mode("disarmed", "owner")
        self.clock.advance(61)
        self.assertIsNone(self.engine.consider_trigger(18, "door"))

    def test_corrupt_arming_order_does_not_prevent_recording_or_firing(self):
        self._arm_sensors()
        for value in ("not-json", "[]", json.dumps([alarm._timeline, "x"]),
                      json.dumps([alarm._timeline, True]), '[42, 0]', '{"timeline": 0}'):
            with self.subTest(value=value):
                with self.sessions.begin() as session:
                    session.merge(db.AppMeta(key=alarm._ARMING_ORDER_KEY, value=value))
                event_id = self.engine.consider_trigger(18, "door")
                self.assertIsNotNone(event_id)
                self.assertEqual(self.fired[-1]["id"], event_id)
                with self.sessions() as session:
                    timing = session.get(db.AppMeta, alarm._EVENT_TIMING_PREFIX + event_id)
                    self.assertIsNone(json.loads(timing.value)[2])
                self.clock.advance(61)

    def test_disarm_clears_the_arming_order_and_preserves_armed_at(self):
        self._arm_sensors()
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.AppMeta, alarm._ARMING_ORDER_KEY))
            armed_at = session.get(db.AppMeta, alarm._ARMED_AT_KEY).value
        self.clock.advance(1)
        self.engine.set_mode("disarmed", "owner")
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AppMeta, alarm._ARMING_ORDER_KEY))
            self.assertEqual(session.get(db.AppMeta, alarm._ARMED_AT_KEY).value, armed_at)

    def test_restart_only_debounces_legacy_rows_without_an_epoch(self):
        self._arm_sensors()
        self.clock.advance(1)
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="legacy", node=18, kind="door", occurred_at=self.clock(), state="fired",
            ))
        with mock.patch.object(alarm, "_timeline", "restarted"):
            self.assertIsNotNone(self.engine.consider_trigger(18, "door"))
            with self.sessions.begin() as session:
                session.execute(delete(db.AppMeta).where(db.AppMeta.key == alarm._ARMING_ORDER_KEY))
            self.assertIsNone(self.engine.consider_trigger(18, "door"))
            with self.sessions.begin() as session:
                session.execute(delete(db.AppMeta).where(db.AppMeta.key == alarm._ARMED_AT_KEY))
            self.assertIsNone(self.engine.consider_trigger(18, "door"))

    def test_load_missing_singletons_and_prune(self):
        with self.sessions.begin() as session:
            session.get(db.AlarmMode, 1).mode = "auto"
            session.delete(session.get(db.AlarmSettings, 1))
            session.delete(session.get(db.AlarmMode, 1))
        self.engine.registry = None
        settings = self.engine.get_settings()
        self.assertEqual(settings["enabled_sensors"], [])
        with self.sessions.begin() as session:
            session.delete(session.get(db.AlarmSettings, 1))
        self.engine.registry = _Registry({"5": {"type": "light"}})
        self.assertEqual(self.engine.get_settings()["enabled_sensors"], [])
        status = self.engine.status()
        self.assertEqual(status["mode"], "auto")
        self._arm_sensors()
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="old", node=1, kind="door", occurred_at=self.clock.value - 91 * 86400, state="fired",
            ))
        self.clock.advance(61)
        self.engine.consider_trigger(18, "door")
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmEventRow, "old"))
        timing_key = alarm._EVENT_TIMING_PREFIX + "stale-read"
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="stale-read", node=1, kind="door",
                occurred_at=self.clock.value - 91 * 86400, state="fired",
            ))
            session.add(db.AppMeta(key=timing_key, value=json.dumps([alarm._timeline, 0.0, None])))
        self.engine.list_events()
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmEventRow, "stale-read"))
            self.assertIsNone(session.get(db.AppMeta, timing_key))
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="stale-recover", node=1, kind="door",
                occurred_at=self.clock.value - 91 * 86400, state="fired",
            ))
        self.engine.recover()
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmEventRow, "stale-recover"))

    def test_json_persist_attach_recovers_due_pending(self):
        self._arm_sensors()
        due_at = time.time() - 1
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="json-due", node=18, kind="door", occurred_at=due_at,
                state="pending", fire_at=due_at,
            ))
        rt = SimpleNamespace()
        with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json"}):
            attached = alarm_api.attach_engine(rt)
        self.assertEqual(attached.status()["last_event"]["id"], "json-due")
        self.assertEqual(attached.status()["last_event"]["state"], "fired")

    def test_json_startup_survives_unavailable_alarm_database(self):
        rt = SimpleNamespace()

        async def start_and_stop():
            handle = await web.start_web(rt, "127.0.0.1", 0)
            await web.stop_web(handle)

        # A directory is a writable parent with an unusable database path.
        with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json", "HESTIA_DB": str(self.path.parent)}):
            with self.assertLogs("hestia.alarm_api", level="WARNING"):
                asyncio.run(start_and_stop())
            self.assertFalse(rt.alarm_engine._recovered)
        with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "sqlite", "HESTIA_DB": str(self.path.parent)}):
            with self.assertRaises(db_error.OperationalError):
                alarm_api.attach_engine(SimpleNamespace())

    def test_notifier_runs_if_live_publish_fails(self):
        self._arm_sensors()
        with mock.patch.object(self.bus, "publish", side_effect=RuntimeError("test publish failure")):
            with self.assertLogs("hestia.alarm", level="ERROR"):
                event_id = self.engine.consider_trigger(18, "door")
        self.assertEqual(self.fired[0]["id"], event_id)

    def test_recover_skips_when_sqlite_parent_is_unwritable(self):
        engine = AlarmEngine()
        os.environ.pop("HESTIA_DB", None)
        with mock.patch("os.access", return_value=False):
            engine.recover()
        self.assertFalse(engine._recovered)

    def test_recover_fires_due_pending_and_cancels_when_idle(self):
        self._arm_sensors()
        self.clock.advance(-5)
        observed = self.engine._observe_trigger()
        self.clock.advance(6)
        with (mock.patch.object(self.engine, "_schedule_fire"),
              mock.patch.object(self.engine, "_observe_trigger", return_value=observed)):
            recorded = self.engine.consider_trigger(18, "door")
        self.assertIsNotNone(recorded)
        due_at = self.clock.value - 1
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="due", node=16, kind="motion", occurred_at=due_at, state="pending", fire_at=due_at,
            ))
            session.add(db.AlarmEventRow(
                id="undated", node=16, kind="motion", occurred_at=self.clock.value, state="pending",
            ))
        with mock.patch.object(alarm, "_timeline", "restarted"):
            self.engine.recover()
            with self.sessions() as session:
                self.assertEqual(session.get(db.AlarmEventRow, recorded).state, "fired")
            self.assertIsNone(self.engine.consider_trigger(18, "door"))
        self.assertEqual(self.engine.status()["last_event"]["state"], "fired")
        self.engine.set_mode("disarmed", "owner")
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="idle", node=18, kind="door", occurred_at=self.clock.value, state="pending",
                fire_at=self.clock.value + 10,
            ))
        idle = AlarmEngine(sessions=self.sessions, clock=self.clock)
        idle.recover()
        with self.sessions() as session:
            self.assertEqual(session.get(db.AlarmEventRow, "idle").state, "cancelled")
        idle.recover()

    def test_corrupt_event_timing_does_not_block_debounce_or_recovery(self):
        self._arm_sensors()
        with mock.patch.object(self.engine, "_schedule_fire"):
            first = self.engine.consider_trigger(18, "door")
            with self.sessions.begin() as session:
                session.get(db.AppMeta, alarm._EVENT_TIMING_PREFIX + first).value = "not-json"
            second = self.engine.consider_trigger(18, "door")
        self.assertIsNotNone(second)
        with self.sessions.begin() as session:
            for event_id, value, occurred_at in (
                ("bad-shape", "[]", self.clock()),
                ("bad-timeline", '[0, 0.0, null]', self.clock()),
                ("bad-monotonic", '["timeline", true, null]', self.clock()),
                ("nonfinite-monotonic", '["timeline", 1e999, null]', self.clock()),
                ("bad-epoch", '["timeline", 0.0, "x"]', self.clock() - 1),
            ):
                session.add(db.AlarmEventRow(
                    id=event_id, node=16, kind="motion", occurred_at=occurred_at,
                    state="pending", fire_at=self.clock(),
                ))
                session.add(db.AppMeta(key=alarm._EVENT_TIMING_PREFIX + event_id, value=value))
        self.engine.recover()
        self.assertEqual({event["id"] for event in self.fired},
                         {first, second, "bad-shape", "bad-timeline", "bad-monotonic", "nonfinite-monotonic"})
        with self.sessions() as session:
            self.assertEqual(session.get(db.AlarmEventRow, "bad-epoch").state, "cancelled")

    def test_recovery_caps_the_delay_after_a_wall_clock_step_back(self):
        self._arm_sensors()
        self.engine.put_settings({"entry_delay_s": 30}, "owner")
        self.clock.advance(10)
        with mock.patch.object(self.engine, "_schedule_fire") as schedule:
            event_id = self.engine.consider_trigger(18, "door")
            schedule.reset_mock()
            self.clock.advance(-3600)
            self.engine.recover()
            schedule.assert_called_once_with(event_id, self.clock.monotonic() + 30)

    def test_presence_does_not_journal_per_device(self):
        self._enroll("iphone")
        self.engine.report_presence("iphone", "owner", "away")
        self.assertFalse(any(action == "alarm_presence" for _, action, _ in self.audit))

    def test_proxy_hook_swallows_engine_errors(self):
        rt = SimpleNamespace(event_bus=proxy.EventBus(), alarm_engine=SimpleNamespace(
            handle_state=mock.Mock(side_effect=RuntimeError("db")),
        ))
        with mock.patch.object(proxy, "_feed_discovery", return_value=False):
            proxy._publish_proxy_events(rt, SimpleNamespace(), b"\x12", {"door": "open"}, None)
            rt.alarm_engine.handle_state.assert_called_once()
            rt.alarm_engine = None
            proxy._publish_proxy_events(rt, SimpleNamespace(), b"\x12", {"door": "open"}, None)
            proxy.dispatch_alarm_state(rt, None, {"door": "open"})
            proxy.dispatch_alarm_state(rt, b"\x12", {})
        handle = mock.Mock()
        first = SimpleNamespace(event_bus=proxy.EventBus(), alarm_engine=SimpleNamespace(handle_state=handle))
        with mock.patch.object(proxy, "_feed_discovery", return_value=True), \
             mock.patch.object(server, "_feed_discovery", return_value=True):
            proxy._publish_proxy_events(first, SimpleNamespace(), b"\x12", {"door": "open"}, None)
            handle.assert_called_once_with(0x12, {"door": "open"})
            server._publish_observed_events(first, SimpleNamespace(), b"\x12", {"door": "open"}, None)
            self.assertEqual(handle.call_count, 2)
        self._arm_sensors()
        live = SimpleNamespace(event_bus=proxy.EventBus(), alarm_engine=self.engine)
        with mock.patch.object(proxy, "_feed_discovery", return_value=False):
            proxy._publish_proxy_events(live, SimpleNamespace(), b"\x12", {"door": "open"}, None)

    def test_sync_delay_without_running_loop_fires(self):
        self.engine.put_settings({
            "entry_delay_s": 5,
            "enabled_sensors": [{"node": 18, "kind": "door"}],
        }, "owner")
        self.engine.set_mode("armed", "owner")
        event_id = self.engine.consider_trigger(18, "door")
        self.assertEqual(self.engine.status()["last_event"]["id"], event_id)
        self.assertEqual(self.engine.status()["last_event"]["state"], "fired")
        self.engine._complete("missing", "fired")
        self.engine._complete(event_id, "fired")
        AlarmEngine(sessions=self.sessions, clock=self.clock).status()
        self.engine._factory()  # cached
        bare = AlarmEngine(sessions=self.sessions, clock=self.clock)
        self.assertIsNone(bare.handle_state(1, {"level": 1}))
        with mock.patch.object(alarm, "init_db", return_value=(None, self.sessions)):
            AlarmEngine(clock=self.clock)._factory()
        with self.sessions.begin() as session:
            self.assertIn(self.engine.occupancy(session)["household"], {"empty", "occupied", "unknown"})
        silent = AlarmEngine(sessions=self.sessions, clock=self.clock)
        silent.put_settings({"entry_delay_s": 0, "enabled_sensors": [{"node": 18, "kind": "door"}]}, "owner")
        silent.set_mode("armed", "owner")
        self.clock.advance(61)
        self.assertIsNotNone(silent.consider_trigger(18, "door"))


class DelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "alarm-async.db"
        os.environ["HESTIA_DB"] = str(self.path)
        self.addCleanup(lambda: os.environ.pop("HESTIA_DB", None))
        self.engine_db, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(self.engine_db, {"owner": "h", "spouse": "h"})
        self.hold = asyncio.Event()
        self.engine = AlarmEngine(
            sessions=self.sessions, event_bus=proxy.EventBus(),
            sleeper=self._sleep, clock=_AlarmClock(self),
        )
        self.addAsyncCleanup(self.engine.shutdown)
        self.engine.put_settings({
            "entry_delay_s": 30,
            "enabled_sensors": [{"node": 18, "kind": "door"}],
        }, "owner")
        self.engine.set_mode("armed", "owner")

    async def _sleep(self, _seconds):
        await self.hold.wait()

    async def test_entry_delay_cancel_on_disarm(self):
        event_id = self.engine.consider_trigger(18, "door")
        self.assertEqual(self.engine.status()["last_event"]["state"], "pending")
        with self.assertRaises(ValueError):
            self.engine.ack_event(event_id, "owner")
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="orphan", node=18, kind="door", occurred_at=1.0, state="pending",
            ))
        self.engine.set_mode("disarmed", "owner")
        self.hold.set()
        await asyncio.sleep(0)
        self.assertEqual(self.engine.status()["last_event"]["state"], "cancelled")
        self.assertEqual(self.engine.status()["last_event"]["id"], event_id)

    async def test_entry_delay_fires_when_still_armed(self):
        self.hold.set()
        event_id = self.engine.consider_trigger(18, "door")
        await asyncio.wait_for(self.engine._pending[event_id], 2)
        self.assertEqual(self.engine.status()["last_event"]["id"], event_id)
        self.assertEqual(self.engine.status()["last_event"]["state"], "fired")

    async def test_debounce_only_counts_pending_or_fired_events_in_the_current_arming(self):
        clock = self.engine._clock
        for state, rearm in (("pending", False), ("cancelled", False), ("cancelled", True), ("fired", True)):
            with self.subTest(state=state, rearm=rearm):
                previous = len(self._event_rows())
                clock.advance(61)
                first = self.engine.consider_trigger(18, "door")
                timer = self.engine._pending[first]
                clock.advance(1)
                if state == "fired":
                    self.hold.set()
                    await timer
                    self.hold.clear()
                elif state == "cancelled" and not rearm:
                    self.engine._complete(first, "cancelled")
                if rearm:
                    self.engine.set_mode("disarmed", "owner")
                    self.engine.set_mode("armed", "owner")
                self.assertEqual(self._event_rows()[-1][2], state)

                second = self.engine.consider_trigger(18, "door")
                expected = [state]
                if state == "pending":
                    self.assertIsNone(second)
                else:
                    self.assertIsNotNone(second)
                    self.assertIsNone(self.engine.consider_trigger(18, "door"))
                    expected.append("pending")
                self.assertEqual([row[2] for row in self._event_rows()[previous:]], expected)
                self.engine.set_mode("disarmed", "owner")
                self.engine.set_mode("armed", "owner")

    def _barrier(self):
        barrier = _WorkerBarrier()
        self.addCleanup(barrier.release.set)
        return barrier

    def _event_rows(self):
        with self.sessions() as session:
            return [(row.occurred_at, row.fire_at, row.state) for row in session.query(db.AlarmEventRow)
                    .order_by(db.AlarmEventRow.occurred_at)]

    async def test_concurrency_proxy_alarm_outlasts_a_busy_database(self):
        self.engine.notifier = mock.Mock()
        rt = proxy.ProxyRuntime()
        rt.alarm_engine = self.engine
        proxy_session = proxy.ProxySession(rt, None, mock.Mock(), "cloud.example.test", 1)
        frame = Frame(build_frame(0x1E, 0x09, tlv(0x0047, b"\x12")
                                  + tlv(0x0046, bytes.fromhex("7105000000ff061600")))[1:-1])

        async def while_locked(method, start):
            barrier, retry = self._barrier(), asyncio.Event()
            original = getattr(self.engine, method)

            def write(*args, **kwargs):
                barrier.pause()
                return original(*args, **kwargs)

            with (self.sessions() as writer,
                  mock.patch.object(self.engine, method, side_effect=write),
                  mock.patch.object(alarm.log, "warning", side_effect=lambda *_: retry.set())):
                writer.execute(text("BEGIN IMMEDIATE"))
                task = start()
                await barrier.wait()
                self.assertFalse(task.done())
                barrier.release.set()
                await asyncio.wait_for(retry.wait(), 10)
                writer.rollback()
                await asyncio.wait_for(task, 10)

        def observe_frame():
            proxy_session._observe(frame, "D->C")
            [task] = self.engine._dispatch_tasks
            return task

        def finish_entry_delay():
            self.hold.set()
            return timer

        db_event.listen(self.engine_db, "checkout",
                        lambda connection, *_: connection.execute("PRAGMA busy_timeout=30"))
        with mock.patch.object(alarm, "WRITE_RETRY_S", 0.01):
            await while_locked("_record_triggers", observe_frame)
            [(event_id, timer)] = self.engine._pending.items()
            observed_at = self.engine._clock()
            self.assertEqual(self._event_rows(), [(observed_at, observed_at + 30, "pending")])
            self.engine._clock.advance(45)
            await while_locked("_record_completion", finish_entry_delay)
        self.assertEqual(self._event_rows(), [(observed_at, observed_at + 45, "fired")])
        self.engine.notifier.notify_fired.assert_called_once()
        self.assertEqual(self.engine.notifier.notify_fired.call_args.args[0]["id"], event_id)

    async def test_concurrency_retries_keep_observation_arming_and_time(self):
        db_event.listen(self.engine_db, "checkout",
                        lambda connection, *_: connection.execute("PRAGMA busy_timeout=30"))
        self.engine.notifier = mock.Mock()
        clock = self.engine._clock
        for initially_armed, rearm, spacing, count in (
            (False, True, None, 0), (True, True, None, 0), (True, False, 59, 1), (True, False, 61, 2),
        ):
            with self.subTest(initially_armed=initially_armed, rearm=rearm, spacing=spacing):
                self.engine.set_mode("armed" if initially_armed else "disarmed", "owner")
                self.engine.notifier.reset_mock()
                self.hold.clear()
                with self.sessions.begin() as session:
                    session.execute(delete(db.AlarmEventRow))
                first = clock()
                retry = asyncio.Event()
                with (self.sessions() as writer, mock.patch.object(alarm, "WRITE_RETRY_S", 0.01),
                      mock.patch.object(alarm.log, "warning", side_effect=lambda *_: retry.set())):
                    writer.execute(text("BEGIN IMMEDIATE"))
                    task = self.engine.queue_state(18, {"door": "open"})
                    await asyncio.wait_for(retry.wait(), 10)
                    if spacing is not None:
                        clock.advance(spacing)
                        second = self.engine.queue_state(18, {"door": "open"})
                        self.assertIs(second, task)
                    clock.advance(31)
                    writer.rollback()
                    if rearm:
                        self.engine.set_mode("disarmed", "owner")
                        self.engine.set_mode("armed", "owner")
                    await asyncio.wait_for(task, 10)
                    await asyncio.wait_for(asyncio.gather(*self.engine._pending.values()), 10)
                observed = [first, clock() - 31][:count]
                self.assertEqual(self._event_rows(), [(at, clock(), "fired") for at in observed])
                self.assertEqual(self.engine.notifier.notify_fired.call_count, count)

    async def test_concurrency_out_of_order_observations_debounce_in_both_directions(self):
        clock = self.engine._clock
        self.hold.set()
        for spacing, count in ((59, 1), (61, 2)):
            with self.subTest(spacing=spacing):
                with self.sessions.begin() as session:
                    session.execute(delete(db.AlarmEventRow))
                earlier = clock()
                barrier, record = self._barrier(), self.engine._record_triggers

                def write(*args):
                    if threading.current_thread() is not threading.main_thread():
                        barrier.pause()
                    return record(*args)

                with mock.patch.object(self.engine, "_record_triggers", side_effect=write):
                    task = self.engine.queue_state(18, {"door": "open"})
                    await barrier.wait()
                    clock.advance(spacing)
                    self.engine.consider_trigger(18, "door")
                    barrier.release.set()
                    await asyncio.wait_for(task, 10)
                await asyncio.wait_for(asyncio.gather(*self.engine._pending.values()), 10)
                observed = [earlier, clock()][-count:]
                self.assertEqual(self._event_rows(), [(at, clock(), "fired") for at in observed])

    async def test_concurrency_waiting_duplicate_cannot_hide_a_later_observation(self):
        clock = self.engine._clock
        first = clock()
        self.engine.consider_trigger(18, "door")
        barrier, record = self._barrier(), self.engine._record_triggers
        batches = []

        def write(node, kind, observations):
            batches.append([item.wall_time for item in observations])
            if len(batches) == 1:
                barrier.pause()
                raise db_error.OperationalError("BEGIN IMMEDIATE", {}, OSError("test lock timeout"))
            return record(node, kind, observations)

        with (mock.patch.object(self.engine, "_record_triggers", side_effect=write),
              mock.patch.object(alarm, "WRITE_RETRY_S", 0)):
            clock.advance(50)
            task = self.engine.queue_state(18, {"door": "open"})
            await barrier.wait()
            clock.advance(20)
            self.assertIs(self.engine.queue_state(18, {"door": "open"}), task)
            barrier.release.set()
            await asyncio.wait_for(task, 10)
        self.assertEqual(batches, [[first + 50], [first + 50, first + 70]])
        self.hold.set()
        await asyncio.wait_for(asyncio.gather(*self.engine._pending.values()), 10)
        self.assertEqual([(occurred_at, state) for occurred_at, _, state in self._event_rows()],
                         [(first, "fired"), (first + 70, "fired")])

    async def test_concurrency_arming_between_observation_and_first_write_rejects_it(self):
        self.engine.set_mode("disarmed", "owner")
        barrier, record = self._barrier(), self.engine._record_triggers

        def write(*args):
            barrier.pause()
            return record(*args)

        with mock.patch.object(self.engine, "_record_triggers", side_effect=write) as writes:
            task = self.engine.queue_state(18, {"door": "open"})
            await barrier.wait()
            self.engine._clock.advance(1)
            self.engine.set_mode("armed", "owner")
            barrier.release.set()
            await asyncio.wait_for(task, 10)
        self.assertEqual(writes.call_count, 1)
        self.assertEqual(self._event_rows(), [])

    async def test_concurrency_revocation_arms_auto_even_while_the_cache_is_disarmed(self):
        clock = self.engine._clock
        store_sql.add_user("neighbor", "h", "operator", path=self.path)
        blocked = "00000000-0000-4000-8000-000000000001"
        for token_id, username, state in (("phone", "owner", "away"), (blocked, "neighbor", "home")):
            _live_token(self.sessions, token_id, username, clock(), owner="owner", actor=username)
            self.engine.enroll(token_id, username)
            self.engine.report_presence(token_id, username, state)
        self.engine.set_mode("auto", "owner")
        self.engine.recover()
        self.assertFalse(self.engine._last_effective)
        before = self.engine._observe_trigger()
        clock.advance(1)
        with alarm.watching_quorum(self.engine):
            DeviceTokenStore(self.sessions, clock=clock).revoke("owner", blocked)
        with self.sessions() as session:
            self.assertEqual(float(session.get(db.AppMeta, alarm._ARMED_AT_KEY).value), clock())
        self.assertFalse(self.engine._last_effective)
        self.assertEqual(self.engine._record_triggers(18, "door", deque([before]))[0], [])

        clock.advance(1)
        observed = clock()
        failure = db_error.OperationalError("BEGIN IMMEDIATE", {}, OSError("test lock timeout"))
        record = self.engine._record_triggers
        with (mock.patch.object(alarm, "WRITE_RETRY_S", 0), mock.patch.object(alarm, "WRITE_ATTEMPTS", 1),
              mock.patch.object(self.engine, "_record_triggers",
                                side_effect=[failure, failure, mock.DEFAULT], wraps=record)):
            await asyncio.wait_for(self.engine.queue_state(18, {"door": "open"}), 10)
        self.hold.set()
        await asyncio.wait_for(asyncio.gather(*self.engine._pending.values()), 10)
        self.assertEqual(self._event_rows(), [(observed, clock(), "fired")])

    async def test_concurrency_retry_checks_quiet_hours_at_observation(self):
        clock = self.engine._clock
        self.engine._zone = ZoneInfo("UTC")
        self.engine.put_settings({"enabled_sensors": [{"node": 16, "kind": "motion"}],
                                  "quiet_hours": {"start": "22:14", "end": "23:00"}}, "owner")
        failure = db_error.OperationalError("BEGIN IMMEDIATE", {}, OSError("test lock timeout"))
        retry = asyncio.Event()
        first = clock()
        record = self.engine._record_triggers

        def write(*args, **kwargs):
            if not retry.is_set():
                raise failure
            return record(*args, **kwargs)

        def on_retry(*_args):
            clock.advance(60)
            retry.set()

        with (mock.patch.object(self.engine, "_record_triggers", side_effect=write),
              mock.patch.object(alarm, "WRITE_RETRY_S", 0),
              mock.patch.object(alarm.log, "warning", side_effect=on_retry)):
            await asyncio.wait_for(self.engine.queue_state(16, {"motion": True}), 10)
        await asyncio.wait_for(asyncio.gather(*self.engine._pending.values()), 10)
        self.assertEqual(self._event_rows(), [(first, clock(), "fired")])

    async def test_concurrency_observations_expire_in_a_batch_and_in_the_waiting_queue(self):
        barrier, record = self._barrier(), self.engine._record_triggers
        batches = []

        def write(node, kind, observations):
            batches.append(len(observations))
            if len(batches) == 1:
                barrier.pause()
            return record(node, kind, observations)

        with (mock.patch.object(self.engine, "_record_triggers", side_effect=write),
              self.assertLogs("hestia.alarm", level="ERROR") as logs):
            task = self.engine.queue_state(18, {"door": "open"})
            await barrier.wait()
            self.engine.queue_state(18, {"door": "open"})
            self.engine._clock.advance(alarm.TRIGGER_MAX_AGE_S)
            self.assertIs(self.engine.queue_state(18, {"door": "open"}), task)
            barrier.release.set()
            await asyncio.wait_for(task, 10)
        self.assertEqual(batches, [1, 1])
        self.assertEqual([entry.getMessage() for entry in logs.records],
                         ["alarm observation expired for node 18 (door)"] * 2)
        self.hold.set()
        await asyncio.wait_for(asyncio.gather(*self.engine._pending.values()), 10)
        now = self.engine._clock()
        self.assertEqual(self._event_rows(), [(now, now, "fired")])

    async def test_concurrency_busy_write_is_retried_only_until_expiration(self):
        monotonic = _Clock(0)
        failure = db_error.OperationalError("BEGIN IMMEDIATE", {}, OSError("test lock timeout"))

        def advance(*_args):
            monotonic.advance(alarm.TRIGGER_MAX_AGE_S)

        with (mock.patch.object(alarm, "_monotonic", monotonic),
              mock.patch.object(alarm, "WRITE_RETRY_S", 0),
              mock.patch.object(self.engine, "_record_triggers", side_effect=failure) as write,
              mock.patch.object(alarm.log, "warning", side_effect=advance),
              self.assertLogs("hestia.alarm", level="ERROR") as logs):
            await asyncio.wait_for(self.engine.queue_state(18, {"door": "open"}), 10)
        write.assert_called_once()
        self.assertEqual([entry.getMessage() for entry in logs.records], ["alarm observation expired for node 18 (door)"])
        self.assertEqual(self._event_rows(), [])

    async def test_an_event_from_before_the_last_arming_does_not_fire(self):
        clock = self.engine._clock
        self.engine.notifier = mock.Mock()
        store_sql.add_user("neighbor", "h", "operator", path=self.path)
        for device_id, username in (("phone", "owner"), ("new-phone", "neighbor")):
            _live_token(self.sessions, device_id, username, clock(), owner="owner", actor=username)
        self.engine.enroll("phone", "owner")
        self.engine.report_presence("phone", "owner", "away")
        self.engine.set_mode("auto", "owner")
        for timeline in (alarm._timeline, "restarted"):
            with self.subTest(timeline=timeline):
                self.hold.clear()
                clock.advance(1)
                event_id = self.engine.consider_trigger(18, "door")
                timer = self.engine._pending[event_id]
                with mock.patch.object(alarm, "_timeline", timeline):
                    self.engine.enroll("new-phone", "neighbor")  # Auto is idle until this phone reports
                    self.assertFalse(self.engine.status_projection()["effective_armed"])
                    clock.advance(31)
                    self.engine.unenroll("new-phone")
                    self.assertTrue(self.engine.status_projection()["effective_armed"])
                    self.hold.set()
                    await asyncio.wait_for(timer, 10)
        self.assertEqual([state for _, _, state in self._event_rows()], ["cancelled", "cancelled"])
        self.engine.notifier.notify_fired.assert_not_called()

    async def test_time_only_arming_does_not_replace_an_explicit_timestamp(self):
        clock = self.engine._clock
        first_arm = clock()
        store_sql.add_user("neighbor", "h", "operator", path=self.path)
        for token_id, username, state in (("phone", "owner", "away"), ("other", "neighbor", "home")):
            _live_token(self.sessions, token_id, username, clock())
            self.engine.enroll(token_id, username)
            self.engine.report_presence(token_id, username, state)
        self.engine.set_mode("auto", "owner")
        clock.advance(alarm.DEFAULT_SILENT_DEVICE_S - 10)
        self.engine.report_presence("phone", "owner", "away")
        self.assertFalse(self.engine._last_effective)
        clock.advance(10)
        observed = clock()
        task = self.engine.queue_state(18, {"door": "open"})
        clock.advance(1)
        self.engine._record_evaluation()
        await asyncio.wait_for(task, 10)
        with self.sessions() as session:
            self.assertEqual(float(session.get(db.AppMeta, alarm._ARMED_AT_KEY).value), first_arm)
        self.hold.set()
        await asyncio.wait_for(asyncio.gather(*self.engine._pending.values()), 10)
        self.assertEqual(self._event_rows(), [(observed, clock(), "fired")])

    async def test_an_opening_after_clock_rollback_fires_after_the_clock_catches_up(self):
        clock = self.engine._clock
        armed_at = clock()
        clock.advance(-5)
        event_id = self.engine.consider_trigger(18, "door")
        timer = self.engine._pending[event_id]
        with self.sessions() as session:
            stored = session.get(db.AppMeta, alarm._ARMED_AT_KEY)
        clock.advance(30)
        self.assertGreater(clock(), armed_at)
        self.hold.set()
        await timer
        self.assertEqual(self._event_rows(), [(armed_at - 5, armed_at + 25, "fired")])
        self.assertIsNone(stored)

    async def test_clock_rollback_before_observation_does_not_cancel_the_alert(self):
        clock = self.engine._clock
        armed_at = clock()
        clock.advance(-5)
        observed_at = clock()
        barrier, record = self._barrier(), self.engine._record_triggers

        def write(*args):
            barrier.pause()
            result = record(*args)
            clock.value += 10  # A wall-clock correction consumes none of the entry delay.
            return result

        with (mock.patch.object(self.engine, "_record_triggers", side_effect=write),
              mock.patch.object(self.engine, "_sleep", wraps=self._sleep) as sleep):
            task = self.engine.queue_state(18, {"door": "open"})
            await barrier.wait()
            clock.advance(6)
            barrier.release.set()
            await asyncio.wait_for(task, 10)
            self.assertEqual(len(self.engine._pending), 1)
            [timer] = self.engine._pending.values()
            await asyncio.sleep(0)
            sleep.assert_awaited_once_with(24)
            self.hold.set()
            await asyncio.wait_for(timer, 10)
        self.assertEqual(self._event_rows(), [(observed_at, armed_at + 11, "fired")])

    async def test_clock_rollback_at_rearming_does_not_charge_the_old_window(self):
        clock = self.engine._clock
        self.hold.set()
        old_opening = clock()
        first = self.engine.consider_trigger(18, "door")
        await asyncio.wait_for(self.engine._pending[first], 10)
        self.engine.set_mode("disarmed", "owner")
        clock.advance(-5)
        self.engine.set_mode("armed", "owner")
        clock.advance(1)
        new_opening = clock()
        second = self.engine.consider_trigger(18, "door")
        self.assertIsNotNone(second)
        await asyncio.wait_for(self.engine._pending[second], 10)
        self.assertIsNone(self.engine.consider_trigger(18, "door"))
        clock.monotonic.advance(61)  # Real time advances even though wall time remains in the old window.
        third = self.engine.consider_trigger(18, "door")
        self.assertIsNotNone(third)
        await asyncio.wait_for(self.engine._pending[third], 10)
        self.assertEqual(self._event_rows(), [
            (new_opening, new_opening, "fired"),
            (new_opening, new_opening, "fired"),
            (old_opening, old_opening, "fired"),
        ])

    async def test_clock_rollback_at_arming_keeps_a_queued_earlier_opening_out(self):
        self.engine.set_mode("disarmed", "owner")
        clock = self.engine._clock
        barrier, record = self._barrier(), self.engine._record_triggers

        def write(*args):
            barrier.pause()
            return record(*args)

        with mock.patch.object(self.engine, "_record_triggers", side_effect=write):
            task = self.engine.queue_state(18, {"door": "open"})
            await barrier.wait()
            clock.advance(-5)
            self.engine.set_mode("armed", "owner")
            barrier.release.set()
            await asyncio.wait_for(task, 10)
        self.assertEqual(self._event_rows(), [])

    def _two_seconds_before_arming_by_time(self):
        """Auto mode, disarmed: the spouse is away and the owner's phone is about to count as silent."""
        clock = self.engine._clock
        self.engine.set_mode("armed", "owner")
        for device_id, username in (("home-phone", "owner"), ("away-phone", "spouse")):
            _live_token(self.sessions, device_id, username, clock())
            self.engine.enroll(device_id, username)
        self.engine.report_presence("home-phone", "owner", "home")
        clock.advance(alarm.DEFAULT_SILENT_DEVICE_S - 2)
        self.engine.report_presence("away-phone", "spouse", "away")
        self.engine.set_mode("auto", "owner")
        self.assertIs(self.engine._last_effective, False)

    def _store_arming_order(self, value):
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._ARMING_ORDER_KEY, value=value))

    async def test_concurrency_an_opening_before_arming_by_time_is_not_recorded_after_it(self):
        db_event.listen(self.engine_db, "checkout",
                        lambda connection, *_: connection.execute("PRAGMA busy_timeout=30"))
        clock = self.engine._clock
        self._two_seconds_before_arming_by_time()
        self.hold.set()
        retry = asyncio.Event()
        with (self.sessions() as writer, mock.patch.object(alarm, "WRITE_RETRY_S", 0.01),
              mock.patch.object(alarm.log, "warning", side_effect=lambda *_: retry.set())):
            writer.execute(text("BEGIN IMMEDIATE"))
            task = self.engine.queue_state(18, {"door": "open"})
            await asyncio.wait_for(retry.wait(), 10)
            clock.advance(3)
            self.assertIs(self.engine.queue_state(18, {"door": "open"}), task)
            writer.rollback()
            await asyncio.wait_for(task, 10)
        await asyncio.wait_for(asyncio.gather(*self.engine._pending.values()), 10)
        self.assertTrue(self.engine._last_effective)
        self.assertEqual(self._event_rows(), [(clock(), clock(), "fired")])

    async def test_an_opening_not_certainly_before_arming_by_time_still_fires(self):
        clock = self.engine._clock
        self.hold.set()

        def arm_by_time():
            clock.advance(3)

        def announce_arming_then_step_back():
            clock.advance(3)
            self.assertTrue(self.engine.status()["effective_armed"])
            clock.advance(-3)

        def correct_the_clock_forward():
            clock.value += 3

        def switch_to_auto():
            self.engine.set_mode("auto", "owner")
            clock.advance(3)

        def armed_mode_not_noted_yet():
            self.engine.set_mode("armed", "owner")
            self.engine._last_effective = False

        def store(value):
            def arm():
                clock.advance(3)
                self._store_arming_order(value)
            return arm

        def nothing():
            """The case needs no step here."""

        unreadable = mock.patch.object(AlarmEngine, "_arming_projection", side_effect=ValueError("synthetic"))
        for name, before, after, observing in (
            ("armed by time but not noted yet", arm_by_time, nothing, None),
            ("state never noted", lambda: setattr(self.engine, "_last_effective", None), arm_by_time, None),
            ("clock stepped back after arming", announce_arming_then_step_back, arm_by_time, None),
            ("clock corrected while waiting", nothing, correct_the_clock_forward, None),
            ("armed mode changed to auto while waiting", armed_mode_not_noted_yet, switch_to_auto, None),
            ("corrupt arming order", nothing, store("broken"), None),
            ("arming order of another process", nothing, store(json.dumps(["restarted", 1])), None),
            ("state unreadable", nothing, arm_by_time, unreadable),
        ):
            with self.subTest(name):
                self._two_seconds_before_arming_by_time()
                with self.sessions.begin() as session:
                    session.execute(delete(db.AlarmEventRow))
                before()
                opened = clock()
                barrier, record = self._barrier(), self.engine._record_triggers

                def write(*args):
                    barrier.pause()
                    return record(*args)

                with mock.patch.object(self.engine, "_record_triggers", side_effect=write):
                    if observing is None:
                        task = self.engine.queue_state(18, {"door": "open"})
                    else:
                        with observing, self.assertLogs(alarm.log, "WARNING") as logs:
                            task = self.engine.queue_state(18, {"door": "open"})
                        self.assertIn("alarm state unknown for an observation (ValueError)", logs.output[0])
                    await barrier.wait()
                    after()
                    barrier.release.set()
                    await asyncio.wait_for(task, 10)
                await asyncio.wait_for(asyncio.gather(*self.engine._pending.values()), 10)
                self.assertEqual(self._event_rows(), [(opened, clock(), "fired")])

    async def test_a_disarm_during_an_observation_does_not_prove_it_was_disarmed(self):
        self._two_seconds_before_arming_by_time()
        self.assertTrue(self.engine._observe_trigger().disarmed)
        self.engine._clock.advance(3)
        read = self.engine._read_observation

        def disarm_first():
            self.engine.set_mode("disarmed", "owner")
            return read()

        with mock.patch.object(self.engine, "_read_observation", side_effect=disarm_first):
            self.assertFalse(self.engine._observe_trigger().disarmed)
        self.assertTrue(self.engine._observe_trigger().disarmed)

    async def test_armed_timestamp_missing_or_invalid_keeps_observations(self):
        clock = self.engine._clock
        self.hold.set()
        with mock.patch.object(alarm, "_timeline", "restarted"):
            for value in (None, "unknown", "NaN", str(clock() + 1000)):
                with self.subTest(value=value), self.sessions.begin() as session:
                    session.execute(delete(db.AppMeta).where(db.AppMeta.key == alarm._ARMED_AT_KEY))
                    if value is not None:
                        session.add(db.AppMeta(key=alarm._ARMED_AT_KEY, value=value))
                    else:
                        session.execute(delete(db.AppMeta).where(db.AppMeta.key == alarm._ARMING_ORDER_KEY))
                clock.advance(61)
                await asyncio.wait_for(self.engine.queue_state(18, {"door": "open"}), 10)
                await asyncio.wait_for(asyncio.gather(*self.engine._pending.values()), 10)
        self.assertEqual([state for _, _, state in self._event_rows()], ["fired"] * 4)

    async def test_a_tick_leaves_sensor_discovery_open_until_settings_or_a_trigger(self):
        self.engine.registry = _Registry({"18": {"type": "door"}})
        for seed in (lambda: self.engine.get_settings(), lambda: self.engine.consider_trigger(19, "door")):
            with self.sessions.begin() as session:
                session.get(db.AlarmSettings, 1).enabled_sensors = None
            self.engine.registry.nodes.pop("19", None)
            await self.engine._evaluate(False)
            with self.sessions() as session:
                self.assertIsNone(session.get(db.AlarmSettings, 1).enabled_sensors)
            self.engine.registry.nodes["19"] = {"type": "door"}
            seed()
            with self.sessions() as session:
                self.assertEqual(json.loads(session.get(db.AlarmSettings, 1).enabled_sensors),
                                 [{"node": 18, "kind": "door"}, {"node": 19, "kind": "door"}])

    async def test_concurrency_burst_leaves_workers_for_status_and_due_completion(self):
        self.engine.notifier = mock.Mock()
        due = self.engine.consider_trigger(18, "door")
        barriers = {19: self._barrier(), 20: self._barrier()}
        trigger_threads = set()
        record = self.engine._record_triggers

        def write(node, *args, **kwargs):
            trigger_threads.add(threading.current_thread())
            barriers[node].pause()
            return record(node, *args, **kwargs)

        with mock.patch.object(self.engine, "_record_triggers", side_effect=write) as writes:
            triggers = [self.engine.queue_state(node, {"door": "open"}) for node in barriers]
            for barrier in barriers.values():
                await barrier.wait()
            for _ in range(100):
                for node, trigger in zip(barriers, triggers):
                    self.assertIs(self.engine.queue_state(node, {"door": "open"}), trigger)
            self.assertEqual(self.engine._dispatch_tasks, set(triggers))
            self.assertEqual(len(trigger_threads), 2)
            status = await asyncio.wait_for(asyncio.to_thread(self.engine.status_projection), 10)
            self.assertEqual(status["last_event"]["state"], "pending")
            timer = self.engine._pending[due]
            self.hold.set()
            await asyncio.wait_for(timer, 10)
            self.engine.notifier.notify_fired.assert_called_once()
            self.assertTrue(all(not task.done() for task in triggers))
            for barrier in barriers.values():
                barrier.release.set()
            await asyncio.wait_for(asyncio.gather(*triggers), 10)
            self.assertEqual(writes.call_count, 4)
            self.assertEqual(sorted(len(call.args[2]) for call in writes.call_args_list), [1, 1, 100, 100])
        await self.engine.shutdown()
        self.assertTrue(all(not thread.is_alive() for thread in trigger_threads))

    async def test_an_alarm_without_an_entry_delay_is_tried_again_too(self):
        self.engine.put_settings({"entry_delay_s": 0}, "owner")
        self.engine.notifier = mock.Mock()
        self.hold.set()
        failure = db_error.OperationalError("BEGIN IMMEDIATE", {}, sqlite3.OperationalError("database is locked"))
        record, outcomes = self.engine._record_completion, iter((failure, None))

        def completion(*args):
            if (error := next(outcomes)) is not None:
                raise error
            return record(*args)

        with mock.patch.object(alarm, "WRITE_RETRY_S", 0), \
                mock.patch.object(self.engine, "_record_completion", side_effect=completion):
            await self.engine.queue_state(18, {"door": "open"})
            [timer] = self.engine._pending.values()
            await asyncio.wait_for(timer, 2)
        self.engine.notifier.notify_fired.assert_called_once()

    async def test_a_write_that_keeps_failing_is_given_up(self):
        failure = db_error.OperationalError("BEGIN IMMEDIATE", {}, sqlite3.OperationalError("database is locked"))
        event_id = self.engine.consider_trigger(18, "door")
        timer = self.engine._pending[event_id]
        with (mock.patch.object(alarm, "WRITE_ATTEMPTS", 3), mock.patch.object(alarm, "WRITE_RETRY_S", 0),
              mock.patch.object(self.engine, "_record_completion", side_effect=failure) as write,
              self.assertLogs("hestia.alarm", level="ERROR")):
            self.hold.set()
            await asyncio.wait_for(timer, 2)
        self.assertEqual(write.call_count, 3)
        self.assertEqual(self.engine.status()["last_event"]["state"], "pending")

    async def test_concurrency_shutdown_waits_for_a_completion_but_not_for_a_busy_database(self):
        for busy, state in ((False, "fired"), (True, "pending")):
            with self.subTest(busy=busy):
                self.hold.clear()
                self.engine = AlarmEngine(sessions=self.sessions, sleeper=self._sleep, clock=_Clock(),
                                          notifier=mock.Mock())
                self.addAsyncCleanup(self.engine.shutdown)
                with self.sessions.begin() as session:
                    session.execute(delete(db.AlarmEventRow))
                self.engine.consider_trigger(18, "door")
                barrier, record = self._barrier(), self.engine._record_completion

                def completion(*args):
                    barrier.pause()
                    if busy:
                        raise db_error.OperationalError(
                            "BEGIN IMMEDIATE", {}, sqlite3.OperationalError("database is locked"),
                        )
                    return record(*args)

                with mock.patch.object(self.engine, "_record_completion", side_effect=completion) as write:
                    self.hold.set()
                    await barrier.wait()
                    stopping = asyncio.create_task(self.engine.shutdown())
                    await asyncio.sleep(0)
                    self.assertFalse(stopping.done())
                    barrier.release.set()
                    await asyncio.wait_for(stopping, 10)
                write.assert_called_once()
                self.assertEqual(self.engine.notifier.notify_fired.call_count, 0 if busy else 1)
                self.assertEqual(self.engine.status()["last_event"]["state"], state)

    async def test_concurrency_shutdown_skips_a_retry_after_sleep(self):
        failure = db_error.OperationalError("BEGIN IMMEDIATE", {}, sqlite3.OperationalError("database is locked"))
        lost = mock.Mock()
        for method in ("_record_triggers", "_record_completion"):
            with self.subTest(method=method):
                self.engine.recover()
                sleeping, release = asyncio.Event(), asyncio.Event()
                self.addCleanup(release.set)

                async def retry_sleep(_delay):
                    sleeping.set()
                    await release.wait()

                with (mock.patch.object(alarm, "asyncio", wraps=asyncio) as engine_asyncio,
                      mock.patch.object(alarm.log, "error", lost),
                      mock.patch.object(self.engine, method, side_effect=failure) as write):
                    self.engine._evaluations[0].cancel()
                    self.engine._evaluations[1].cancel()
                    engine_asyncio.sleep.side_effect = retry_sleep
                    if method == "_record_triggers":
                        self.engine.queue_state(18, {"door": "open"})
                    else:
                        self.engine.consider_trigger(18, "door")
                        self.hold.set()
                    await asyncio.wait_for(sleeping.wait(), 10)
                    if method == "_record_triggers":
                        self.engine.queue_state(18, {"door": "open"})
                    stopping = asyncio.create_task(self.engine.shutdown())
                    await asyncio.sleep(0)
                    self.assertFalse(stopping.done())
                    release.set()
                    await asyncio.wait_for(stopping, 10)
                    write.assert_called_once()
                self.assertIsNone(self.engine.queue_state(18, {"door": "open"}))
        self.assertEqual(lost.call_args_list, [mock.call("alarm observation lost at shutdown for node %s (%s)",
                                                         18, "door")] * 2)
        self.assertEqual([state for _, _, state in self._event_rows()], ["pending"])

    async def test_concurrency_runtime_drains_fired_alarms_before_closing_the_bus(self):
        for startup_fails, factory in ((False, proxy._proxy_session), (True, server._standalone_session)):
            with self.subTest(startup_fails=startup_fails):
                self.hold.clear()
                bus = proxy.EventBus()
                self.engine = AlarmEngine(sessions=self.sessions, event_bus=bus, clock=_Clock(), sleeper=self._sleep)
                self.addAsyncCleanup(self.engine.shutdown)
                with self.sessions.begin() as session:
                    session.execute(delete(db.AlarmEventRow))
                sub = await bus.try_subscribe()
                self.addCleanup(sub.close)
                rt = proxy.ProxyRuntime(event_bus=bus)
                rt.alarm_engine = self.engine
                config = proxy.ProxyConfig(listen_host="127.0.0.1", listen_port=0,
                                           control_host="127.0.0.1", control_port=0)
                barrier = self._barrier()
                web_start, fail_now, draining = asyncio.Event(), asyncio.Event(), asyncio.Event()
                real_start, real_shutdown = proxy._start, self.engine.shutdown
                record = self.engine._record_completion
                servers = []

                async def start(*args):
                    servers.extend(await real_start(*args))
                    return servers

                async def start_web(*_args):
                    web_start.set()
                    if startup_fails:
                        await fail_now.wait()
                        raise OSError("synthetic web startup failure")
                    return object()

                async def shutdown():
                    self.assertTrue(all(not srv.is_serving() for srv in servers))
                    self.assertFalse(bus._closing)
                    draining.set()
                    await real_shutdown()

                async def stop(_handle):
                    await real_shutdown()

                def complete(*args):
                    result = record(*args)
                    barrier.pause()
                    return result

                with (mock.patch.object(proxy, "_start", side_effect=start),
                      mock.patch.object(web, "start_web", side_effect=start_web),
                      mock.patch.object(web, "stop_web", side_effect=stop) as stop_web,
                      mock.patch.object(self.engine, "shutdown", side_effect=shutdown),
                      mock.patch.object(self.engine, "_record_completion", side_effect=complete)):
                    running = asyncio.create_task(proxy._serve(rt, config, factory))
                    self.addCleanup(running.cancel)
                    await asyncio.wait_for(web_start.wait(), 10)
                    event_id = self.engine.consider_trigger(18, "door")
                    self.hold.set()
                    await barrier.wait()
                    if startup_fails:
                        # A gateway accepted now would hold up the teardown.
                        self.assertFalse(any(srv.is_serving() for srv in servers))
                        fail_now.set()
                    else:
                        running.cancel()
                    await asyncio.wait_for(draining.wait(), 10)
                    barrier.release.set()
                    with self.assertRaises(OSError if startup_fails else asyncio.CancelledError):
                        await asyncio.wait_for(running, 10)
                    self.assertEqual(stop_web.await_count, 0 if startup_fails else 1)
                self.assertEqual(sub.queue.get_nowait()["id"], event_id)
                self.assertIs(sub.queue.get_nowait(), proxy._CLOSED_SENTINEL)

    async def test_control_bind_failure_closes_device_listener_and_bus(self):
        rt = proxy.ProxyRuntime()
        config = proxy.ProxyConfig(listen_host="127.0.0.1", listen_port=0,
                                   control_host="127.0.0.1", control_port=0)
        real_start = asyncio.start_server
        servers = []

        async def start(*args, **kwargs):
            if servers:
                raise OSError("synthetic control bind failure")
            srv = await real_start(*args, **kwargs)
            servers.append(srv)
            return srv

        with mock.patch.object(asyncio, "start_server", side_effect=start), self.assertRaises(OSError):
            await proxy._serve(rt, config)
        self.assertFalse(servers[0].is_serving())
        self.assertTrue(rt.event_bus._closing)

    async def test_concurrency_shutdown_applies_an_evaluation_that_already_started(self):
        self.engine._audit = mock.Mock()
        event_id = self.engine.consider_trigger(18, "door")
        timer = self.engine._pending[event_id]
        with self.sessions.begin() as session:
            session.get(db.AlarmMode, 1).mode = "disarmed"
        barrier, record = self._barrier(), self.engine._record_evaluation

        def evaluate():
            result = record()
            barrier.pause()
            return result

        with (mock.patch.object(alarm, "EVALUATION_INTERVAL_S", 0),
              mock.patch.object(self.engine, "_record_evaluation", side_effect=evaluate) as evaluation):
            self.engine._ensure_evaluations()
            await barrier.wait()
            self.assertTrue(self.engine._last_effective)
            stopping = asyncio.create_task(self.engine.shutdown())
            await asyncio.sleep(0)
            self.assertFalse(stopping.done())
            barrier.release.set()
            await asyncio.wait_for(stopping, 10)
            evaluation.assert_called_once()
        self.assertTrue(timer.cancelled())
        self.assertFalse(self.engine._last_effective)
        self.assertIn(mock.call("system", "alarm_cancelled", target="18", detail="door", result=None),
                      self.engine._audit.call_args_list)
        self.assertEqual(self._event_rows()[0][2], "cancelled")

    async def test_concurrency_shutdown_skips_jobs_queued_at_the_executor(self):
        barriers = {18: self._barrier(), 19: self._barrier()}
        record = self.engine._record_triggers

        def write(node, *args, **kwargs):
            barriers[node].pause()
            if node == 19:
                raise db_error.OperationalError("BEGIN IMMEDIATE", {}, OSError("test lock timeout"))
            return record(node, *args, **kwargs)

        with (mock.patch.object(self.engine, "_record_triggers", side_effect=write) as writes,
              mock.patch.object(alarm, "EVALUATION_INTERVAL_S", 0),
              mock.patch.object(self.engine, "_record_evaluation") as evaluation,
              mock.patch.object(self.engine, "_write_in_worker", wraps=self.engine._write_in_worker) as submit,
              self.assertLogs(alarm.log, "ERROR") as logs):
            for node in barriers:
                self.engine.queue_state(node, {"door": "open"})
            self.engine.queue_state(19, {"door": "open"})
            for barrier in barriers.values():
                await barrier.wait()
            self.engine.queue_state(20, {"door": "open"})
            self.engine._ensure_evaluations()
            async with asyncio.timeout(10):
                while submit.await_count < 4:
                    await asyncio.sleep(0)
            self.engine.queue_state(21, {"door": "open"})
            stopping = asyncio.create_task(self.engine.shutdown())
            await asyncio.sleep(0)
            self.assertFalse(stopping.done())
            for barrier in barriers.values():
                barrier.release.set()
            await asyncio.wait_for(stopping, 10)
            evaluation.assert_not_called()
            self.assertEqual(writes.call_count, 2)
        self.assertCountEqual([entry.getMessage() for entry in logs.records], [
            f"alarm observation lost at shutdown for node {node} (door)" for node in (19, 19, 20, 21)
        ])
        self.assertFalse(self.engine._pending)
        self.assertEqual(self._event_rows()[0][2], "pending")

    async def test_concurrency_late_refresh_rechecks_after_another_arming_change(self):
        record_barrier, refresh_barrier = self._barrier(), self._barrier()
        record, current = self.engine._record_triggers, self.engine._current_armed
        refresh_states = []

        def write(*args, **kwargs):
            result = record(*args, **kwargs)
            record_barrier.pause()
            return result

        def refresh():
            armed = current()
            refresh_states.append(armed)
            if len(refresh_states) == 1:
                refresh_barrier.pause()
            return armed

        with (mock.patch.object(self.engine, "_record_triggers", side_effect=write),
              mock.patch.object(self.engine, "_current_armed", side_effect=refresh)):
            task = self.engine.queue_state(18, {"door": "open"})
            await record_barrier.wait()
            self.engine.set_mode("disarmed", "owner")
            record_barrier.release.set()
            await refresh_barrier.wait()
            self.engine.set_mode("armed", "owner")
            refresh_barrier.release.set()
            await asyncio.wait_for(task, 10)
        self.assertEqual(refresh_states, [False, True])
        self.assertTrue(self.engine._last_effective)

    async def test_concurrency_failed_refresh_preserves_committed_trigger_and_cancellation(self):
        self.engine._audit = mock.Mock()
        self.engine.notifier = mock.Mock()
        self.engine.consider_trigger(18, "door")
        [old_timer] = self.engine._pending.values()
        await asyncio.sleep(0)  # Start the entry delay before advancing the clock.
        failure = db_error.OperationalError("BEGIN", {}, OSError("test refresh failure"))
        record = self.engine._record_triggers

        for disarm in (True, False):
            with self.subTest(disarm=disarm):
                self.engine._clock.advance(61)
                if disarm:
                    with self.sessions.begin() as session:
                        session.get(db.AlarmMode, 1).mode = "disarmed"
                barrier = self._barrier()

                def write(*args, **kwargs):
                    result = record(*args, **kwargs)
                    barrier.pause()
                    return result

                with (mock.patch.object(self.engine, "_record_triggers", side_effect=write),
                      mock.patch.object(self.engine, "_current_armed", side_effect=failure) as refresh,
                      self.assertLogs("hestia.alarm", level="ERROR")):
                    task = self.engine.queue_state(18, {"door": "open"})
                    await barrier.wait()
                    self.engine.set_mode("armed", "owner")
                    barrier.release.set()
                    await asyncio.wait_for(task, 10)
                refresh.assert_called_once_with()
                self.assertTrue(self.engine._last_effective)

        self.assertTrue(old_timer.cancelled())
        self.assertEqual([call.args[1] for call in self.engine._audit.call_args_list].count("alarm_cancelled"), 1)
        [new_timer] = self.engine._pending.values()
        self.hold.set()
        await asyncio.wait_for(new_timer, 10)
        self.assertEqual([state for _, _, state in self._event_rows()], ["cancelled", "fired"])
        self.engine.notifier.notify_fired.assert_called_once()

    async def test_entry_delay_converts_when_mode_disarmed_in_db(self):
        self.engine.notifier = mock.Mock()
        event_id = self.engine.consider_trigger(18, "door")
        completion = self.engine._pending[event_id]
        with self.sessions.begin() as session:
            session.get(db.AlarmMode, 1).mode = "disarmed"
        self.hold.set()
        await asyncio.wait_for(completion, 10)
        with self.sessions() as session:
            self.assertEqual(session.get(db.AlarmEventRow, event_id).state, "cancelled")
        self.engine.notifier.notify_fired.assert_not_called()

    async def test_presence_home_cancels_pending_auto_arm(self):
        _live_token(self.sessions, "iphone", "owner", self.engine._clock())
        self.engine.enroll("iphone", "owner")
        self.engine.report_presence("iphone", "owner", "away")
        self.engine.set_mode("auto", "owner")
        event_id = self.engine.consider_trigger(18, "door")
        self.assertEqual(self.engine.status()["last_event"]["state"], "pending")
        self.engine._last_effective = None
        self.engine.report_presence("iphone", "owner", "home")
        self.hold.set()
        await asyncio.sleep(0)
        self.assertEqual(self.engine.status()["last_event"]["id"], event_id)
        self.assertEqual(self.engine.status()["last_event"]["state"], "cancelled")

    async def test_concurrency_shutdown_cancels_timers_and_recover_reschedules(self):
        event_id = self.engine.consider_trigger(18, "door")
        self.assertIn(event_id, self.engine._pending)
        self.engine.recover()
        self.assertIn(event_id, self.engine._pending)
        await self.engine.shutdown()
        self.assertEqual(self.engine._pending, {})
        with self.sessions() as session:
            self.assertEqual(session.get(db.AlarmEventRow, event_id).state, "pending")
        self.engine.recover()
        self.assertIn(event_id, self.engine._pending)
        self.hold.set()
        await asyncio.wait_for(self.engine._pending[event_id], 2)
        self.assertEqual(self.engine.status()["last_event"]["state"], "fired")
        self.engine._clock.advance(61)
        await self.engine.queue_state(18, {"door": "open"})
        [timer] = self.engine._pending.values()
        await asyncio.wait_for(timer, 10)
        self.assertEqual([state for _, _, state in self._event_rows()], ["fired", "fired"])

    async def test_stale_away_during_delay_does_not_fire_on_refresh(self):
        self.engine.put_settings({"presence_stale_s": 60, "entry_delay_s": 30}, "owner")
        self.engine.set_mode("auto", "owner")
        _live_token(self.sessions, "iphone", "owner", self.engine._clock())
        self.engine.enroll("iphone", "owner")
        self.engine.report_presence("iphone", "owner", "away")
        event_id = self.engine.consider_trigger(18, "door")
        self.assertEqual(self.engine.status()["last_event"]["state"], "pending")
        self.engine._clock.advance(90)
        self.engine.report_presence("iphone", "owner", "away")
        self.hold.set()
        await asyncio.sleep(0)
        self.assertEqual(self.engine.status()["last_event"]["id"], event_id)
        self.assertEqual(self.engine.status()["last_event"]["state"], "cancelled")

    async def test_stale_away_during_delay_does_not_fire_on_rearming(self):
        for update in ("settings", "mode"):
            with self.subTest(update=update):
                self.hold.clear()
                self.engine.put_settings({"presence_stale_s": 60}, "owner")
                self.engine.set_mode("auto", "owner")
                _live_token(self.sessions, "phone", "owner", self.engine._clock())
                self.engine.enroll("phone", "owner")
                self.engine.report_presence("phone", "owner", "away")
                event_id = self.engine.consider_trigger(18, "door")
                self.assertIsNotNone(event_id)
                self.engine._clock.advance(61)
                if update == "settings":
                    self.engine.put_settings({"presence_stale_s": 120}, "owner")
                else:
                    self.engine.set_mode("armed", "owner")
                self.hold.set()
                await asyncio.sleep(0)
                state = self.engine.status()
                self.assertTrue(state["effective_armed"])
                self.assertEqual(state["last_event"]["id"], event_id)
                self.assertEqual(state["last_event"]["state"], "cancelled")

    async def test_periodic_prune_deletes_expired_events(self):
        with mock.patch.object(alarm, "EVALUATION_INTERVAL_S", 0.01):
            self.engine.recover()
            self.engine.recover()
            with self.sessions.begin() as session:
                session.add(db.AlarmEventRow(
                    id="idle-old", node=1, kind="door", occurred_at=1.0, state="fired",
                ))
            with self.assertLogs("hestia.alarm", level="ERROR"):
                with mock.patch.object(self.engine, "_prune_events", side_effect=RuntimeError("x")):
                    await asyncio.sleep(0.04)
            await asyncio.sleep(0.04)
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmEventRow, "idle-old"))
        await self.engine.shutdown()

    async def test_evaluation_retries_while_database_is_busy_and_succeeds(self):
        db_event.listen(self.engine_db, "checkout",
                        lambda connection, *_: connection.execute("PRAGMA busy_timeout=30"))
        self.engine._audit = mock.Mock()
        event_id = self.engine.consider_trigger(18, "door")
        timer = self.engine._pending[event_id]
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="busy-old", node=1, kind="door", occurred_at=1.0, state="fired",
            ))
            session.get(db.AlarmMode, 1).mode = "disarmed"
        loop = asyncio.get_running_loop()
        first_failed = asyncio.Event()
        attempts = 0
        record = self.engine._record_evaluation

        def evaluate():
            nonlocal attempts
            attempts += 1
            try:
                return record()
            except db_error.OperationalError:
                loop.call_soon_threadsafe(first_failed.set)
                raise

        with (self.sessions() as writer,
              mock.patch.object(alarm, "WRITE_RETRY_S", 0.01),
              mock.patch.object(self.engine, "_record_evaluation", side_effect=evaluate),
              self.assertNoLogs("hestia.alarm", level="WARNING")):
            writer.execute(text("BEGIN IMMEDIATE"))
            task = asyncio.create_task(self.engine._evaluate(False))
            await asyncio.wait_for(first_failed.wait(), 10)
            self.assertFalse(task.done())
            writer.rollback()
            await asyncio.wait_for(task, 10)
        await asyncio.sleep(0)

        self.assertGreaterEqual(attempts, 2)
        self.assertTrue(timer.cancelled())
        self.assertFalse(self.engine._last_effective)
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmEventRow, "busy-old"))
            self.assertEqual(session.get(db.AlarmEventRow, event_id).state, "cancelled")
        audit_actions = [call.args[1] for call in self.engine._audit.call_args_list]
        self.assertEqual(audit_actions.count("alarm_cancelled"), 1)
        self.assertEqual(audit_actions.count("alarm_effective"), 1)

    async def test_evaluation_logs_one_warning_when_database_stays_busy_and_recovers_next_tick(self):
        self.engine._audit = mock.Mock()
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="still-busy-old", node=1, kind="door", occurred_at=1.0, state="fired",
            ))
            session.get(db.AlarmMode, 1).mode = "disarmed"
        locked = sqlite3.OperationalError("/synthetic/hestia.db: database table is locked")
        locked.sqlite_errorcode = sqlite3.SQLITE_LOCKED_SHAREDCACHE
        failures = (
            sqlite3.OperationalError("database is locked"),
            sqlite3.OperationalError("database is busy"),
            locked,
        )
        record = self.engine._record_evaluation
        recovered = asyncio.Event()
        calls = 0

        def evaluate():
            nonlocal calls
            calls += 1
            if calls <= len(failures):
                raise db_error.OperationalError("BEGIN IMMEDIATE", {}, failures[calls - 1])
            result = record()
            loop.call_soon_threadsafe(recovered.set)
            return result

        loop = asyncio.get_running_loop()
        with (mock.patch.object(alarm, "EVALUATION_INTERVAL_S", 0.01),
              mock.patch.object(alarm, "WRITE_ATTEMPTS", len(failures)),
              mock.patch.object(alarm, "WRITE_RETRY_S", 0),
              mock.patch.object(self.engine, "_record_evaluation", side_effect=evaluate),
              self.assertLogs("hestia.alarm", level="WARNING") as logs):
            self.engine._ensure_evaluations()
            await asyncio.wait_for(recovered.wait(), 10)
            await self.engine.shutdown()

        self.assertGreaterEqual(calls, 4)
        self.assertEqual(len(logs.records), 1)
        warning = logs.records[0]
        self.assertEqual(warning.levelno, logging.WARNING)
        self.assertIsNone(warning.exc_info)
        self.assertEqual(warning.getMessage(), "alarm evaluation skipped, database busy")
        self.assertNotIn("/synthetic/hestia.db", warning.getMessage())
        self.assertNotIn("database is locked", warning.getMessage())
        self.assertFalse(self.engine._last_effective)
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmEventRow, "still-busy-old"))

    async def test_evaluation_logs_error_with_traceback_on_non_busy_failure(self):
        with (mock.patch.object(alarm, "WRITE_ATTEMPTS", 3),
              mock.patch.object(alarm, "WRITE_RETRY_S", 0),
              mock.patch.object(self.engine, "_record_evaluation",
                                side_effect=RuntimeError("synthetic evaluation failure")) as write,
              self.assertLogs("hestia.alarm", level="WARNING") as logs):
            await self.engine._evaluate(False)

        write.assert_called_once()
        self.assertEqual(len(logs.records), 1)
        entry = logs.records[0]
        self.assertEqual(entry.levelno, logging.ERROR)
        self.assertIsNotNone(entry.exc_info)
        self.assertEqual(entry.getMessage(), "alarm evaluation failed")

    async def test_evaluation_does_not_retry_non_busy_operational_errors(self):
        disk_error = sqlite3.OperationalError("disk I/O error")
        disk_error.sqlite_errorcode = sqlite3.SQLITE_IOERR
        for original in (sqlite3.OperationalError("no such table: alarm_events"), disk_error,
                         OSError("database is locked")):
            with self.subTest(original=original):
                failure = db_error.OperationalError("SELECT id FROM alarm_events", {}, original)
                with (mock.patch.object(alarm, "WRITE_ATTEMPTS", 3),
                      mock.patch.object(alarm, "WRITE_RETRY_S", 0),
                      mock.patch.object(self.engine, "_record_evaluation", side_effect=failure) as write,
                      self.assertLogs(alarm.log, level="WARNING") as logs):
                    await self.engine._evaluate(False)

                write.assert_called_once()
                [entry] = logs.records
                self.assertEqual(entry.levelno, logging.ERROR)
                self.assertEqual(entry.getMessage(), "alarm evaluation failed")
                self.assertIsNotNone(entry.exc_info)
                self.assertIs(entry.exc_info[1], failure)
                self.assertIsNotNone(entry.exc_info[2])


if __name__ == "__main__":
    unittest.main()
