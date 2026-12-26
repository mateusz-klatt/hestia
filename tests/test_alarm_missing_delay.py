"""A self-withdrawal while unarmed delays ``member_missing`` by 15 minutes (#555). Synthetic data only."""
from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zoneinfo import ZoneInfo

from hestia import alarm, db, store_sql
from hestia.alarm import AlarmEngine
from tests.test_alarm import _Clock, _Registry, _live_token, stopped_afterwards

PRESENCE_SCOPE = json.dumps([alarm.PERMISSION_REPORT])


class MemberMissingDelayTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "delay.db"
        os.environ["HESTIA_DB"] = str(self.path)
        self.addCleanup(lambda: os.environ.pop("HESTIA_DB", None))
        self.engine_db, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(self.engine_db, {"owner": "h", "spouse": "h"})
        self.clock = _Clock()
        self.engine = self._engine()
        self.engine.recover()
        self.engine.put_settings({"entry_delay_s": 0}, "owner")
        self.engine.set_mode("auto", "owner")
        self._count("owner", "home")
        self._count("spouse", "home")

    def _engine(self):
        return stopped_afterwards(self, AlarmEngine(
            sessions=self.sessions, clock=self.clock, zone=ZoneInfo("Europe/Warsaw"),
            registry=_Registry({"18": {"type": "door"}}),
        ))

    def _count(self, username, state, device_id=None):
        device_id = device_id or f"{username}-phone"
        _live_token(self.sessions, device_id, username, self.clock(), issued_permissions=PRESENCE_SCOPE)
        self.engine.enroll(device_id, username)
        self.engine.report_presence(device_id, username, state)

    def _delayed(self):
        with self.sessions() as session:
            row = session.get(db.AppMeta, alarm._MISSING_DELAY_KEY)
            return {} if row is None else json.loads(row.value)

    def test_withdraw_while_unarmed_delays_notice_and_repair_clears_it_across_restart(self):
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.assertIsNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        self.assertIn("spouse", self._delayed())
        # Restart keeps the pending delay.
        self.engine = self._engine()
        self.engine.recover()
        self.assertIsNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        self.assertIn("spouse", self._delayed())
        # Re-pairing within 15 minutes clears the delay and sends nothing.
        self.clock.advance(600)
        self._count("spouse", "home")
        self.engine.status()
        self.assertEqual(self._delayed(), {})
        self.assertIsNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))

    def test_delayed_notice_fires_after_fifteen_minutes_including_after_restart(self):
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.clock.advance(alarm.MEMBER_MISSING_DELAY_S - 1)
        self.engine.status()
        self.assertIsNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        # Backward clock step clamps the deadline to at most 15 minutes from now.
        self.clock.advance(-5000)
        self.engine.status()
        self.assertEqual(self._delayed()["spouse"], self.clock() + alarm.MEMBER_MISSING_DELAY_S)
        self.clock.advance(alarm.MEMBER_MISSING_DELAY_S)
        self.engine = self._engine()
        self.engine.recover()
        self.assertIsNotNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        self.assertEqual(self._delayed(), {})

    def test_arming_by_hand_sends_delayed_member_missing_at_once(self):
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.assertIsNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        self.engine.set_mode("armed", "owner")
        self.assertIsNotNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        self.assertEqual(self._delayed(), {})

    def test_disarming_or_leaving_out_or_auto_blocked_clears_delay(self):
        # Disarming clears delay with no notice.
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.engine.set_mode("disarmed", "owner")
        self.assertEqual(self._delayed(), {})
        self.assertIsNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        # Leaving out clears delay.
        self.engine.set_mode("auto", "owner")
        self._count("spouse", "home")
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.assertIn("spouse", self._delayed())
        self.engine.leave_member_out("spouse", True, "owner")
        self.assertEqual(self._delayed(), {})
        # Auto blocked fires immediately and clears delay.
        self.engine.leave_member_out("spouse", False, "owner")
        self._count("spouse", "home")
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.engine.report_presence("owner-phone", "owner", "away")
        self.assertIsNotNone(self.engine.idle_notice(alarm.PUSH_AUTO_BLOCKED))
        self.assertEqual(self._delayed(), {})

    def test_manager_removal_and_withdrawal_while_armed_do_not_delay(self):
        self.engine.remove_device("spouse-phone", "owner")
        self.assertIsNotNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        self.assertEqual(self._delayed(), {})
        # Withdrawal while armed also does not delay.
        self._count("spouse", "home")
        self.engine.set_mode("armed", "owner")
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.assertEqual(self._delayed(), {})

    def test_manual_arm_while_delayed_keeps_notice_until_disarmed_or_delivered(self):
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.assertIn("spouse", self._delayed())
        self.engine.set_mode("armed", "owner")
        notice = self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING)
        self.assertIsNotNone(notice)
        self.assertEqual(self._delayed(), {})
        # Subsequent status evaluations while manually armed keep this delayed notice alive.
        self.engine.status()
        self.assertEqual(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING), notice)
        # Disarming drops it and cleans up the armed-notice marker.
        self.engine.set_mode("disarmed", "owner")
        self.assertIsNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AppMeta, alarm._MISSING_ARMED_NOTICE_KEY))
        # By contrast, an ordinary unsent member_missing from Auto mode is dropped when armed by hand.
        self.engine.set_mode("auto", "owner")
        self._count("spouse", "home")
        self.engine.remove_device("spouse-phone", "owner")
        self.assertIsNotNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        self.engine.set_mode("armed", "owner")
        self.assertIsNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))

    def test_withdrawing_one_of_two_phones_starts_no_delay(self):
        self._count("spouse", "home", device_id="spouse-phone-2")
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.assertEqual(self._delayed(), {})
        self.assertIsNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))

    def test_manual_arm_delayed_notice_survives_restart_and_clears_when_counted_or_left_out(self):
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.engine.set_mode("armed", "owner")
        notice = self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING)
        self.assertIsNotNone(notice)
        self.engine = self._engine()
        self.engine.recover()
        self.assertEqual(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING), notice)
        self._count("spouse", "home")
        self.assertIsNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AppMeta, alarm._MISSING_ARMED_NOTICE_KEY))
        # Repeat, clearing by leaving the member out while manually armed.
        self.engine.set_mode("auto", "owner")
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.engine.set_mode("armed", "owner")
        self.assertIsNotNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        self.engine.leave_member_out("spouse", True, "owner")
        self.assertIsNone(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING))
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AppMeta, alarm._MISSING_ARMED_NOTICE_KEY))


if __name__ == "__main__":
    unittest.main()
