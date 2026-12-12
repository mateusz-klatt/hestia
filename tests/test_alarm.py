"""Occupancy, arming, quiet hours, debounce, entry delay, and notifier hook."""
from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import os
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
        self.clock = _Clock()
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
                session.add(db.AlarmEventRow(id=event_id, node=18, kind="door", occurred_at=ts, state=state))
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
        # An existing boundary of any state can cap the operation.
        self.assertEqual(self.engine.ack_events_through("pending", "owner", check), 0)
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
                                            occurred_at=self.clock(), state="fired"))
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
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="stale-read", node=1, kind="door",
                occurred_at=self.clock.value - 91 * 86400, state="fired",
            ))
        self.engine.list_events()
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmEventRow, "stale-read"))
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
        due_at = self.clock.value - 1
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="due", node=18, kind="door", occurred_at=due_at, state="pending", fire_at=due_at,
            ))
            session.add(db.AlarmEventRow(
                id="undated", node=18, kind="door", occurred_at=self.clock.value, state="pending",
            ))
        self.engine.recover()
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
        store_sql.cutover_users(self.engine_db, {"owner": "h"})
        self.hold = asyncio.Event()
        self.engine = AlarmEngine(
            sessions=self.sessions, event_bus=proxy.EventBus(),
            sleeper=self._sleep, clock=_Clock(),
        )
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

    async def test_an_alarm_outlasts_a_busy_database(self):
        self.addAsyncCleanup(self.engine.shutdown)
        self.engine.notifier = mock.Mock()
        self.engine.recover()
        ticks = []

        async def tick():
            while True:
                ticks.append(asyncio.get_running_loop().time())
                await asyncio.sleep(0.01)

        ticking = asyncio.create_task(tick())
        self.addAsyncCleanup(asyncio.gather, ticking, return_exceptions=True)
        self.addCleanup(ticking.cancel)

        async def while_locked(task, begin=None):
            with self.sessions() as writer, mock.patch.object(alarm, "WRITE_RETRY_S", 0.01):
                writer.execute(text("BEGIN IMMEDIATE"))
                if begin is not None:
                    begin()
                with self.assertLogs("hestia.alarm", level="WARNING") as logs:
                    async with asyncio.timeout(10):
                        while not logs.output:
                            await asyncio.sleep(0.01)
                writer.rollback()
                await asyncio.wait_for(task, 10)

        db_event.listen(self.engine_db, "checkout",
                        lambda connection, *_: connection.execute("PRAGMA busy_timeout=100"))
        await while_locked(self.engine.queue_state(18, {"door": "open"}))
        [(event_id, timer)] = self.engine._pending.items()
        await while_locked(timer, self.hold.set)
        self.engine.notifier.notify_fired.assert_called_once()
        self.assertEqual(self.engine.notifier.notify_fired.call_args.args[0]["id"], event_id)
        self.assertLess(max(after - before for before, after in itertools.pairwise(ticks)), 1)

    async def test_an_alarm_without_an_entry_delay_is_tried_again_too(self):
        self.engine.put_settings({"entry_delay_s": 0}, "owner")
        self.engine.notifier = mock.Mock()
        self.hold.set()
        failure = db_error.OperationalError("BEGIN IMMEDIATE", {}, OSError("test database lock timeout"))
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
        failure = db_error.OperationalError("BEGIN IMMEDIATE", {}, OSError("test database lock timeout"))
        event_id = self.engine.consider_trigger(18, "door")
        timer = self.engine._pending[event_id]
        with (mock.patch.object(alarm, "WRITE_ATTEMPTS", 3), mock.patch.object(alarm, "WRITE_RETRY_S", 0),
              mock.patch.object(self.engine, "_record_completion", side_effect=failure) as write,
              self.assertLogs("hestia.alarm", level="ERROR")):
            self.hold.set()
            await asyncio.wait_for(timer, 2)
        self.assertEqual(write.call_count, 3)
        self.assertEqual(self.engine.status()["last_event"]["state"], "pending")

    async def test_shutdown_waits_for_a_completion_but_not_for_a_busy_database(self):
        for busy, state in ((False, "fired"), (True, "pending")):
            with self.subTest(busy=busy):
                self.hold.clear()
                self.engine = AlarmEngine(sessions=self.sessions, sleeper=self._sleep, clock=_Clock(),
                                          notifier=mock.Mock())
                with self.sessions.begin() as session:
                    session.execute(delete(db.AlarmEventRow))
                self.engine.consider_trigger(18, "door")
                started, release = asyncio.Event(), threading.Event()
                loop, record = asyncio.get_running_loop(), self.engine._record_completion

                def completion(*args):
                    loop.call_soon_threadsafe(started.set)
                    release.wait(5)
                    if busy:
                        raise db_error.OperationalError("BEGIN IMMEDIATE", {}, OSError("test lock timeout"))
                    return record(*args)

                with mock.patch.object(self.engine, "_record_completion", side_effect=completion) as write:
                    self.hold.set()
                    await asyncio.wait_for(started.wait(), 2)
                    stopping = asyncio.create_task(self.engine.shutdown())
                    await asyncio.sleep(0)
                    release.set()
                    await asyncio.wait_for(stopping, 5)
                write.assert_called_once()
                self.assertEqual(self.engine.notifier.notify_fired.call_count, 0 if busy else 1)
                self.assertEqual(self.engine.status()["last_event"]["state"], state)

    async def test_queued_trigger_completes_after_armed_refresh_fails(self):
        self.addAsyncCleanup(self.engine.shutdown)
        self.engine._last_effective = None  # Force the post-commit arming refresh.
        failure = db_error.OperationalError("BEGIN IMMEDIATE", {}, OSError("test database lock timeout"))
        with mock.patch.object(self.engine, "_current_armed", side_effect=failure) as refresh:
            with self.assertLogs("hestia.alarm", level="ERROR"):
                await self.engine.queue_state(18, {"door": "open"})
        refresh.assert_called_once_with()
        event = self.engine.status()["last_event"]
        self.assertEqual(event["state"], "pending")
        self.hold.set()
        await asyncio.wait_for(self.engine._pending[event["id"]], 2)
        completed = self.engine.status()["last_event"]
        self.assertEqual((completed["id"], completed["state"]), (event["id"], "fired"))

    async def test_entry_delay_converts_when_mode_disarmed_in_db(self):
        event_id = self.engine.consider_trigger(18, "door")
        with self.sessions.begin() as session:
            session.get(db.AlarmMode, 1).mode = "disarmed"
        self.hold.set()
        await asyncio.sleep(0)
        self.assertEqual(self.engine.status()["last_event"]["id"], event_id)
        self.assertEqual(self.engine.status()["last_event"]["state"], "cancelled")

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

    async def test_shutdown_cancels_timers_and_recover_reschedules(self):
        await self.engine.shutdown()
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


if __name__ == "__main__":
    unittest.main()
