"""Auto mode waits for a household member who dropped out of the count (#525). Synthetic data only."""
from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from hestia import alarm, api_contract, authz, db, store_sql, web
from hestia.alarm import AlarmEngine
from hestia.budget import device_token
from tests import test_alarm_api
from tests.test_alarm import _Clock, _live_token, _Registry, stopped_afterwards

DAY = 86400
SILENT = alarm.DEFAULT_SILENT_DEVICE_S
PRESENCE_SCOPE = json.dumps([alarm.PERMISSION_REPORT])


class MemberRuleTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "alarm-members.db"
        os.environ["HESTIA_DB"] = str(self.path)
        self.addCleanup(lambda: os.environ.pop("HESTIA_DB", None))
        self.engine_db, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(self.engine_db, {"owner": "h", "spouse": "h"})
        self.clock = _Clock()
        self.engine = self._engine()
        self.engine.recover()
        self.engine.put_settings({"entry_delay_s": 0}, "owner")

    def _engine(self):
        return stopped_afterwards(self, AlarmEngine(
            sessions=self.sessions, clock=self.clock, zone=ZoneInfo("Europe/Warsaw"),
            registry=_Registry({"18": {"type": "door"}}),
        ))

    def _count(self, username, state, device_id=None):
        """Enroll a phone (once) and report from it."""
        device_id = device_id or f"{username}-phone"
        _live_token(self.sessions, device_id, username, self.clock(), issued_permissions=PRESENCE_SCOPE)
        self.engine.enroll(device_id, username)
        self.engine.report_presence(device_id, username, state)

    def _reset(self):
        """Both members counted and at home, with nothing left over from before."""
        self.engine.set_mode("auto", "owner")
        for username in ("owner", "spouse"):
            self._count(username, "home")
        self._assert_state(False, {}, household="occupied")

    def _statuses(self):
        """Who isn't counted and why; the read-only status must agree with the settled one."""
        projected = self.engine.status_projection()
        self.assertEqual(self.engine.status(), projected)
        self.assertEqual(self.engine.status_projection(), projected)
        return projected, {row["username"]: row["status"] for row in projected["uncounted_members"]}

    def _assert_state(self, armed, uncounted, *, household=None, reason=None):
        status, statuses = self._statuses()
        self.assertEqual((status["effective_armed"], statuses), (armed, uncounted))
        self.assertEqual(status["auto_idle_reason"], reason)
        if household is not None:
            self.assertEqual(status["household"], household)

    def _assert_blocked(self):
        self._assert_state(False, {"spouse": "missing"}, household="unknown", reason="member_not_counted")
        self.assertIsNone(self.engine.consider_trigger(18, "door"))

    def _assert_held(self):
        self._assert_state(True, {"spouse": "held"}, household="empty")

    def _door_fires(self):
        self.clock.advance(61)
        self.assertIsNotNone(self.engine.consider_trigger(18, "door"))
        self.assertEqual(self.engine.status()["last_event"]["state"], "fired")

    def _drops(self):
        """Every way the spouse's only phone leaves the count at once."""
        def revoked_by_another_process():
            with self.sessions.begin() as session:
                session.get(db.BudgetReceiptDeviceToken, "spouse-phone").revoked_at = self.clock()

        def password_reset():
            store_sql.set_user_password("spouse", "synthetic-hash", path=self.path)

        def password_reset_seen_by_the_engine():
            with alarm.watching_quorum(self.engine):
                password_reset()

        return (
            ("withdrawn by the phone", lambda: self.engine.withdraw_presence("spouse-phone", "spouse")),
            ("removed by a manager", lambda: self.engine.remove_device("spouse-phone", "owner")),
            ("unenrolled", lambda: self.engine.unenroll("spouse-phone")),
            ("revoked by another process", revoked_by_another_process),
            ("password reset by another process", password_reset),
            ("password reset", password_reset_seen_by_the_engine),
        )

    # -- dropping out -----------------------------------------------------------------------------

    def test_a_member_who_drops_out_at_home_keeps_auto_from_arming(self):
        for name, drop in self._drops():
            with self.subTest(name):
                self._reset()
                drop()
                self._assert_state(False, {"spouse": "missing"}, household="occupied")
                self.assertFalse(self.engine.report_presence("owner-phone", "owner", "away")["effective_armed"])
                self._assert_blocked()
                # Counted again, the same departure arms.
                self._count("spouse", "away")
                self._assert_state(True, {}, household="empty")

    def test_a_drop_while_everyone_is_away_leaves_the_alarm_armed(self):
        for name, drop in self._drops():
            with self.subTest(name):
                self._reset()
                for username in ("owner", "spouse"):
                    self.engine.report_presence(f"{username}-phone", username, "away")
                with self.sessions() as session:
                    before = session.get(db.AppMeta, alarm._ARMING_ORDER_KEY).value
                drop()
                self._door_fires()
                self._assert_held()
                with self.sessions() as session:  # the same arming, not a new one
                    self.assertEqual(session.get(db.AppMeta, alarm._ARMING_ORDER_KEY).value, before)
                # A counted member comes home, and leaves again.
                self.engine.report_presence("owner-phone", "owner", "home")
                self._assert_state(False, {"spouse": "missing"}, household="occupied")
                self.engine.report_presence("owner-phone", "owner", "away")
                self._assert_blocked()

    def test_silence_while_armed_holds_the_arming(self):
        self.engine.put_settings({"presence_stale_s": 7 * DAY, "silent_device_threshold_s": DAY}, "owner")
        self._reset()
        self.engine.report_presence("spouse-phone", "spouse", "away")
        self.clock.advance(DAY - 60)
        self.engine.report_presence("owner-phone", "owner", "away")
        self._assert_state(True, {}, household="empty")
        self.clock.advance(60)
        self._assert_held()
        self._door_fires()
        self.engine.report_presence("spouse-phone", "spouse", "away")  # it was only offline
        self._assert_state(True, {}, household="empty")

    # -- a phone that dies while everyone is away, with the default limits: stale after day 1, silent after day 7

    def _everyone_leaves_and_one_phone_dies(self):
        self._reset()
        self.died_at = self.clock()
        for username in ("spouse", "owner"):
            self.engine.report_presence(f"{username}-phone", username, "away")
        self._assert_state(True, {}, household="empty")

    def _only_the_owner_reports(self, *days):
        """Between day 1 and day 7 the household is unknown, so Auto is idle and an opening must not alert."""
        for day in days:
            self.clock.value = self.died_at + day * DAY + 1
            self.engine.report_presence("owner-phone", "owner", "away")
            self._assert_state(False, {}, household="unknown", reason="location_unknown")
            self.assertIsNone(self.engine.consider_trigger(18, "door"))
            self.assertIsNone(self.engine.status()["last_event"])

    def _the_dead_phone_goes_silent(self):
        self.clock.value = self.died_at + SILENT
        self.engine.report_presence("owner-phone", "owner", "away")

    def test_a_phone_that_dies_while_everyone_is_away_lets_auto_arm_again_once_it_is_silent(self):
        self._everyone_leaves_and_one_phone_dies()
        self._only_the_owner_reports(1, 3, 6)
        self._the_dead_phone_goes_silent()
        self._assert_held()
        self._door_fires()

    def test_a_restart_while_the_dead_phone_is_stale_still_lets_auto_arm_again(self):
        self._everyone_leaves_and_one_phone_dies()
        self._only_the_owner_reports(1, 3)
        self.engine = self._engine()
        self.engine.recover()
        self._only_the_owner_reports(4, 6)
        self._the_dead_phone_goes_silent()
        self._assert_held()
        self._door_fires()

    def test_a_counted_member_coming_home_while_the_dead_phone_is_stale_keeps_auto_from_arming(self):
        self._everyone_leaves_and_one_phone_dies()
        self._only_the_owner_reports(1, 3)
        self.engine.report_presence("owner-phone", "owner", "home")
        self._assert_state(False, {}, household="unknown", reason="location_unknown")  # the other phone is stale
        self._only_the_owner_reports(4, 6)
        self._the_dead_phone_goes_silent()
        self._assert_blocked()

    def test_switching_to_disarmed_and_back_while_the_dead_phone_is_stale_keeps_auto_from_arming(self):
        self._everyone_leaves_and_one_phone_dies()
        self._only_the_owner_reports(1, 3)
        self._start_afresh()
        self._only_the_owner_reports(4, 6)
        self._the_dead_phone_goes_silent()
        self._assert_blocked()

    def test_15_december_a_withdrawal_at_home_then_the_other_member_leaving_does_not_arm(self):
        self._reset()
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.clock.advance(600)
        self.assertFalse(self.engine.report_presence("owner-phone", "owner", "away")["effective_armed"])
        self._assert_blocked()

    def test_issue_497_auto_does_not_arm_when_the_only_phone_at_home_goes_silent(self):
        """One member is away and the other's only phone, at home, is about to count as silent."""
        for mode_before in ("auto", "disarmed"):
            for evaluated in (True, False):
                with self.subTest(mode_before=mode_before, evaluated_while_stale=evaluated):
                    self._reset()
                    self.engine.set_mode(mode_before, "owner")
                    self.engine.set_mode("auto", "owner")
                    self.clock.advance(SILENT - 1)
                    self.engine.report_presence("owner-phone", "owner", "away")
                    if evaluated:
                        self._assert_state(False, {}, household="unknown", reason="location_unknown")
                    self.clock.advance(1)  # only time passes
                    self._assert_blocked()
                    self.clock.advance(3600)
                    self._assert_blocked()
                    self._engine().recover()
                    self._assert_blocked()

    def test_auto_does_not_arm_when_the_only_counted_member_goes_silent(self):
        """Afterwards nobody is counted."""
        for state in ("home", "away"):
            for stale_s in (DAY, 7 * DAY):
                with self.subTest(state=state, stale_s=stale_s):
                    self.engine.put_settings({"presence_stale_s": stale_s}, "owner")
                    self._count("owner", state)
                    self._assert_state(state == "away", {"spouse": "never_counted"})
                    self.clock.advance(SILENT)
                    for _ in range(2):  # at the threshold, and an hour later
                        status, statuses = self._statuses()
                        self.assertEqual((status["effective_armed"], status["members"], status["household"],
                                          status["auto_idle_reason"]), (False, [], "unknown", "silent_devices"))
                        self.assertNotEqual(statuses["owner"], "never_counted")
                        self.assertIsNone(self.engine.consider_trigger(18, "door"))
                        self.clock.advance(3600)

    def test_an_expired_credential_at_home_never_lets_auto_arm(self):
        self._reset()
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, "spouse-phone").expires_at = self.clock()
        self.engine.report_presence("owner-phone", "owner", "away")
        self._assert_state(False, {}, household="occupied")
        self.clock.advance(alarm.DEFAULT_STALE_S + 1)
        self.engine.report_presence("owner-phone", "owner", "away")
        self._assert_state(False, {}, household="unknown", reason="location_unknown")
        self.clock.advance(SILENT)
        self.engine.report_presence("owner-phone", "owner", "away")
        self._assert_blocked()

    def test_a_drop_while_the_report_is_stale_is_held(self):
        for name, drop in self._drops()[1:]:  # not by the phone itself
            with self.subTest(name):
                self._reset()
                self.engine.report_presence("spouse-phone", "spouse", "away")
                self.clock.advance(10)
                self.engine.report_presence("owner-phone", "owner", "away")
                self.clock.advance(alarm.DEFAULT_STALE_S - 5)
                self._assert_state(False, {}, household="unknown", reason="location_unknown")
                drop()
                self._assert_held()

    def test_a_phone_that_withdraws_itself_while_the_alarm_is_idle_makes_its_member_missing(self):
        """Everyone left and one report went stale. That person came home unseen and turned reporting off."""
        self._everyone_leaves_and_one_phone_dies()
        self._only_the_owner_reports(1)
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self._assert_blocked()
        self._restart()
        self.engine.report_presence("owner-phone", "owner", "away")
        self._assert_blocked()

    def test_a_silent_phone_that_comes_back_to_withdraw_itself_makes_a_held_member_missing(self):
        self._everyone_leaves_and_one_phone_dies()
        self._the_dead_phone_goes_silent()
        self._assert_held()
        self.clock.advance(alarm.DEFAULT_STALE_S + 1)
        self._assert_state(False, {"spouse": "held"}, household="unknown", reason="location_unknown")
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.engine.report_presence("owner-phone", "owner", "away")
        self._assert_blocked()

    def test_another_phone_of_the_same_member_keeps_them_counted(self):
        self._reset()
        self._count("spouse", "home", "spouse-tablet")
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self._assert_state(False, {}, household="occupied")

    # -- a member with a second, dead phone (#544) -------------------------------------------------

    def _everyone_leaves_and_the_spouse_has_two_phones(self):
        self._reset()
        self._count("spouse", "home", "spouse-tablet")
        self.died_at = self.clock()
        for device_id, username in (("spouse-tablet", "spouse"), ("spouse-phone", "spouse"), ("owner-phone", "owner")):
            self.engine.report_presence(device_id, username, "away")
        self._assert_state(True, {}, household="empty")

    def test_a_dead_phone_does_not_undo_that_its_owner_turned_reporting_off_on_the_other_one(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self._everyone_leaves_and_the_spouse_has_two_phones()
                self._only_the_owner_reports(1)
                self.engine.withdraw_presence("spouse-phone", "spouse")  # at home, unseen
                for day in (2, 4, 6):
                    if restart:
                        self._restart()
                    self._only_the_owner_reports(day)
                self._the_dead_phone_goes_silent()
                self._assert_blocked()
                self._restart()
                self._assert_blocked()

    def test_a_report_from_the_other_phone_ends_the_memory_of_a_withdrawal(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self._everyone_leaves_and_the_spouse_has_two_phones()
                self._only_the_owner_reports(1)
                self.engine.withdraw_presence("spouse-phone", "spouse")
                if restart:
                    self._restart()
                self.died_at = self.clock()
                self.engine.report_presence("spouse-tablet", "spouse", "away")  # only now does it die
                self._assert_state(True, {}, household="empty")
                if restart:
                    self._restart()
                self._only_the_owner_reports(1, 6)
                self._the_dead_phone_goes_silent()
                self._assert_held()

    def test_with_a_second_phone_a_withdrawal_while_armed_or_a_removal_by_a_manager_is_not_remembered(self):
        for name, days, drop in (
            ("withdrawn while armed", (), lambda: self.engine.withdraw_presence("spouse-phone", "spouse")),
            ("removed while idle", (1,), lambda: self.engine.remove_device("spouse-phone", "owner")),
        ):
            with self.subTest(name):
                self._everyone_leaves_and_the_spouse_has_two_phones()
                self._only_the_owner_reports(*days)
                drop()
                self._restart()
                self._only_the_owner_reports(2, 6)
                self._the_dead_phone_goes_silent()
                self._assert_held()

    def test_losing_the_second_phone_while_armed_keeps_the_alarm_armed_despite_an_earlier_withdrawal(self):
        def signs_out():
            with self.sessions.begin() as session:
                alarm.unenroll_device(session, "spouse-tablet", clock=self.clock, by_phone=True)

        def password_reset():
            with alarm.watching_quorum(self.engine):
                store_sql.set_user_password("spouse", "synthetic-hash", path=self.path)

        for name, drop in (
            ("withdrawn", lambda: self.engine.withdraw_presence("spouse-tablet", "spouse")),
            ("removed by a manager", lambda: self.engine.remove_device("spouse-tablet", "owner")),
            ("signed out", signs_out),
            ("revoked", lambda: self.engine.unenroll("spouse-tablet")),
            ("password reset", password_reset),
        ):
            for restart in (False, True):
                with self.subTest(name, restart=restart):
                    self._reset()
                    self._count("spouse", "away", "spouse-tablet")
                    self.engine.report_presence("spouse-phone", "spouse", "away")
                    self.engine.withdraw_presence("spouse-phone", "spouse")
                    self._assert_state(False, {}, household="occupied")
                    self.engine.report_presence("owner-phone", "owner", "away")
                    self._assert_state(True, {}, household="empty")
                    if restart:
                        self._restart()
                    drop()
                    self._assert_held()
                    if restart:
                        self._restart()
                    self._door_fires()
                    self._assert_held()

    def test_dropping_a_silent_or_extra_phone_while_counted_preserves_an_unarmed_withdrawal(self):
        """A remembered unarmed withdrawal stays in place while another phone still counts, even if a silent or
        extra enrollment is dropped while armed in Auto or manual Armed mode."""
        cases = (
            ("silent removed in auto", "auto", "silent", lambda: self.engine.remove_device("spouse-extra", "owner")),
            ("silent unenrolled in auto", "auto", "silent", lambda: self.engine.unenroll("spouse-extra")),
            ("counted withdrawn in auto", "auto", "counted",
             lambda: self.engine.withdraw_presence("spouse-extra", "spouse")),
            ("silent removed in manual armed", "armed", "silent",
             lambda: self.engine.remove_device("spouse-extra", "owner")),
        )
        for name, mode, extra_kind, drop_extra in cases:
            with self.subTest(name):
                self._reset()
                self._count("spouse", "away", "spouse-extra")
                if extra_kind == "silent":
                    self.clock.advance(SILENT + 1)
                    self.engine.report_presence("owner-phone", "owner", "home")
                self._count("spouse", "away", "spouse-tablet")
                self.engine.report_presence("spouse-phone", "spouse", "away")
                self.died_at = self.clock()
                self.engine.withdraw_presence("spouse-phone", "spouse")  # unarmed withdrawal -> held=False
                self.assertFalse(self.engine.status()["effective_armed"])
                if mode == "armed":
                    self.engine.set_mode("armed", "owner")
                    self.engine.report_presence("owner-phone", "owner", "away")
                    drop_extra()
                    self.engine.set_mode("auto", "owner")
                else:
                    self.engine.report_presence("owner-phone", "owner", "away")
                    self._assert_state(True, {}, household="empty")
                    drop_extra()
                self._assert_state(True, {}, household="empty")
                self._only_the_owner_reports(1, 6)
                self._the_dead_phone_goes_silent()
                self._assert_blocked()

    def test_unenroll_device_survives_member_hold_update_failure(self):
        """A failed post-drop occupancy check must not abort credential revocation."""
        self._reset()
        for username in ("owner", "spouse"):
            self.engine.report_presence(f"{username}-phone", username, "away")
        self._assert_state(True, {}, household="empty")
        with mock.patch.object(alarm, "_member_counted", side_effect=RuntimeError("synthetic occupancy failure")), \
                self.assertLogs("hestia.alarm", "ERROR") as logs:
            with self.sessions.begin() as session:
                token = session.get(db.BudgetReceiptDeviceToken, "spouse-phone")
                token.revoked_at = self.clock()
                alarm.unenroll_device(session, "spouse-phone", clock=self.clock)
        self.assertTrue(any("alarm member hold not updated" in line for line in logs.output))
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmPresence, "spouse-phone"))
            self.assertIsNotNone(session.get(db.BudgetReceiptDeviceToken, "spouse-phone").revoked_at)

    def test_unenroll_device_reuses_changing_quorum_clock_across_silence_cutoff(self):
        """A clock step between changing_quorum entry and unenroll_device must not erase held=False."""
        for nested in (False, True):
            with self.subTest(nested=nested):
                self._reset()
                with self.sessions.begin() as session:
                    self.engine.load_settings(session)[0].presence_stale_s = SILENT
                self._count("spouse", "away", "spouse-extra")
                self.clock.advance(SILENT + 1)
                self.engine.report_presence("owner-phone", "owner", "home")
                self._count("spouse", "away", "spouse-tablet")
                tablet_at = self.clock()
                self.engine.report_presence("spouse-phone", "spouse", "away")
                self.engine.withdraw_presence("spouse-phone", "spouse")  # held=False remembered
                self.engine.report_presence("owner-phone", "owner", "away")
                self._assert_state(True, {}, household="empty")
                # Advance to 1s before spouse-tablet crosses SILENT while Auto is still armed, then step
                # past SILENT on any second clock read.
                t_before = tablet_at + SILENT - 1
                self.clock.value = t_before
                self.engine.report_presence("owner-phone", "owner", "away")
                self._assert_state(True, {}, household="empty")
                reads = iter((t_before, t_before + 2, t_before + 2))
                stepped = lambda: next(reads)
                with self.sessions.begin() as session:
                    if nested:
                        with alarm.changing_quorum(session, clock=stepped):
                            alarm.unenroll_device(session, "spouse-extra", clock=stepped)
                    else:
                        alarm.unenroll_device(session, "spouse-extra", clock=stepped)
                with self.sessions() as session:
                    self.assertIs(session.get(db.AlarmHouseholdMember, "spouse").held, False)
                self.clock.value = tablet_at + SILENT + 1
                self.engine.report_presence("owner-phone", "owner", "away")
                self._assert_blocked()

    def test_withdrawing_a_phone_in_manual_armed_mode_sets_held_false_while_another_counts(self):
        """In manual MODE_ARMED, self-withdrawing a phone persists held=False even while another phone counts."""
        self._reset()
        self._count("spouse", "away", "spouse-tablet")
        self.engine.report_presence("owner-phone", "owner", "away")
        self.engine.report_presence("spouse-phone", "spouse", "away")
        self.engine.set_mode("armed", "owner")
        self.engine.withdraw_presence("spouse-phone", "spouse")
        with self.sessions() as session:
            self.assertIs(session.get(db.AlarmHouseholdMember, "spouse").held, False)
        self.engine.set_mode("auto", "owner")
        self._assert_state(True, {}, household="empty")
        self.died_at = self.clock()
        self._only_the_owner_reports(1, 6)
        self._the_dead_phone_goes_silent()
        self._assert_blocked()

    def test_a_left_out_member_who_signs_in_again_and_never_reports_is_missing_once_that_phone_drops_out(self):
        self._left_out_while_missing()
        self.died_at = self.clock()
        _live_token(self.sessions, "spouse-new", "spouse", self.clock(), issued_permissions=PRESENCE_SCOPE)
        self.engine.enroll("spouse-new", "spouse")
        self._only_the_owner_reports(1, 6)
        self._the_dead_phone_goes_silent()
        self._assert_blocked()

    def test_removing_the_silent_phone_of_a_left_out_member_keeps_what_a_take_back_restores(self):
        self._everyone_leaves_and_one_phone_dies()
        self.engine.report_presence("owner-phone", "owner", "home")
        self._the_dead_phone_goes_silent()
        self._assert_blocked()
        self.assertTrue(self.engine.leave_member_out("spouse", True, "owner")["effective_armed"])
        self.assertTrue(self.engine.remove_device("spouse-phone", "owner")["effective_armed"])
        self._take_back(False)
        self._assert_blocked()

    def test_a_new_sign_in_that_never_reports_does_not_undo_a_withdrawal(self):
        self._everyone_leaves_and_one_phone_dies()
        self._only_the_owner_reports(1)
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self._assert_blocked()
        self.died_at = self.clock()
        _live_token(self.sessions, "spouse-new", "spouse", self.clock(), issued_permissions=PRESENCE_SCOPE)
        self.engine.enroll("spouse-new", "spouse")
        self._restart()
        self._only_the_owner_reports(1, 6)
        self._the_dead_phone_goes_silent()
        self._assert_blocked()

    # -- how a hold ends --------------------------------------------------------------------------

    def _hold(self):
        self._reset()
        for username in ("owner", "spouse"):
            self.engine.report_presence(f"{username}-phone", username, "away")
        self.engine.unenroll("spouse-phone")
        self._assert_held()

    def _start_afresh(self):
        for mode in ("disarmed", "auto"):
            self.engine.set_mode(mode, "owner")

    def test_choosing_auto_while_auto_is_on_keeps_an_empty_home_armed(self):
        self._hold()
        with self.sessions() as session:
            before = session.get(db.AppMeta, alarm._ARMING_ORDER_KEY).value
        self.assertTrue(self.engine.set_mode("auto", "owner")["effective_armed"])
        self._assert_held()
        with self.sessions() as session:  # the same arming, not a new one
            self.assertEqual(session.get(db.AppMeta, alarm._ARMING_ORDER_KEY).value, before)
        self._restart()
        self._door_fires()

    def test_choosing_auto_while_auto_is_on_keeps_the_memory_of_an_arming(self):
        self._everyone_leaves_and_one_phone_dies()
        self._only_the_owner_reports(1, 3)
        self.engine.set_mode("auto", "owner")
        self._only_the_owner_reports(4, 6)
        self._the_dead_phone_goes_silent()
        self._assert_held()

    def test_disarming_and_choosing_auto_again_ends_the_hold(self):
        for modes in (("disarmed", "auto"), ("armed", "auto")):
            with self.subTest(modes=modes):
                self._hold()
                for mode in modes:
                    result = self.engine.set_mode(mode, "owner")
                self.assertEqual((result["effective_armed"], result["household"]), (False, "unknown"))
                self._assert_blocked()

    def test_a_gap_in_reports_does_not_end_the_hold(self):
        self._hold()
        self.clock.advance(alarm.DEFAULT_STALE_S + 1)
        self._assert_state(False, {"spouse": "held"}, household="unknown", reason="location_unknown")
        self.assertTrue(self.engine.report_presence("owner-phone", "owner", "away")["effective_armed"])
        self._assert_held()
        self._door_fires()

    def test_a_member_who_drops_out_during_a_gap_is_held_too(self):
        self._reset()
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._count("lodger", "away")
        for username in ("owner", "spouse"):
            self.engine.report_presence(f"{username}-phone", username, "away")
        self.engine.unenroll("spouse-phone")
        self._assert_held()
        self.clock.advance(alarm.DEFAULT_STALE_S + 1)
        self.engine.unenroll("lodger-phone")
        self.engine.report_presence("owner-phone", "owner", "away")
        self._assert_state(True, {"spouse": "held", "lodger": "held"}, household="empty")

    def test_a_held_member_who_is_counted_again_is_not_held_any_more(self):
        self._hold()
        self._count("spouse", "home")
        self._assert_state(False, {}, household="occupied")

    def test_a_drop_in_a_manual_mode_blocks_once_auto_is_set(self):
        for mode, armed in (("armed", True), ("disarmed", False)):
            with self.subTest(mode=mode):
                self._reset()
                for username in ("owner", "spouse"):
                    self.engine.report_presence(f"{username}-phone", username, "away")
                self.engine.set_mode(mode, "owner")
                self.engine.unenroll("spouse-phone")
                self._assert_state(armed, {"spouse": "missing"}, household="empty")
                self.engine.set_mode("auto", "owner")
                self._assert_blocked()

    def test_when_nobody_is_counted_any_more_auto_cannot_arm(self):
        self._hold()
        self.engine.unenroll("owner-phone")
        self._assert_state(False, {"owner": "held", "spouse": "held"}, household="unknown", reason="no_device")

    # -- restarts and the clock -------------------------------------------------------------------

    def test_a_restart_keeps_every_state(self):
        def missing():
            self._reset()
            self.engine.unenroll("spouse-phone")
            self.engine.report_presence("owner-phone", "owner", "away")

        def left_out():
            missing()
            self.engine.leave_member_out("spouse", True, "owner")

        for prepare in (self._hold, missing, left_out):
            with self.subTest(prepare.__name__):
                prepare()
                before = self.engine.status()
                self.engine = self._engine()
                self.engine.recover()
                self.assertEqual(self.engine.status(), before)

    def test_a_phone_revoked_while_the_server_is_down_is_held_or_missing_as_if_it_ran(self):
        for away, check in ((True, self._assert_held), (False, self._assert_blocked)):
            with self.subTest(away=away):
                self._reset()
                if away:
                    self.engine.report_presence("spouse-phone", "spouse", "away")
                self.engine.report_presence("owner-phone", "owner", "away")
                with self.sessions.begin() as session:
                    session.get(db.BudgetReceiptDeviceToken, "spouse-phone").revoked_at = self.clock()
                self.engine = self._engine()
                self.assertEqual(self.engine.status_projection()["effective_armed"], away)
                self.engine.recover()
                check()

    def test_a_clock_step_back_changes_nothing(self):
        self._hold()
        self.clock.advance(-3600)
        self._assert_held()
        self._start_afresh()
        self.clock.advance(-3600)
        self._assert_blocked()
        self.engine.leave_member_out("spouse", True, "owner")
        self.clock.advance(-3600)
        self._assert_state(True, {"spouse": "left_out"}, household="empty")

    # -- leaving out ------------------------------------------------------------------------------

    def _journal(self):
        return [(row["actor"], row["action"], row["target"]) for row in store_sql.recent_audit(self.engine_db)
                if row["action"].startswith("alarm_member")]

    def test_leaving_a_member_out_lets_auto_arm_until_they_are_counted_again(self):
        self._reset()
        self.engine.unenroll("spouse-phone")
        self.engine.report_presence("owner-phone", "owner", "away")
        self._assert_blocked()
        for _ in range(2):  # a repeat changes nothing
            self.assertEqual(self.engine.leave_member_out("spouse", True, "owner"),
                             {"username": "spouse", "left_out": True, "effective_armed": True})
            self.clock.advance(1)
        with self.sessions() as session:
            self.assertEqual(float(session.get(db.AppMeta, alarm._ARMED_AT_KEY).value), self.clock() - 2)
            row = session.get(db.AlarmHouseholdMember, "spouse")
            self.assertEqual((row.held, row.left_out_by, row.left_out_at), (False, "owner", self.clock() - 2))
        self.assertEqual(self._journal(), [("owner", "alarm_member_left_out", "spouse"),
                                           ("system", "alarm_member_uncounted", "spouse")])
        self._assert_state(True, {"spouse": "left_out"}, household="empty")
        self._door_fires()
        # A return and the next departure, and setting the mode, keep the confirmation.
        self.engine.report_presence("owner-phone", "owner", "home")
        self.engine.set_mode("auto", "owner")
        self.assertTrue(self.engine.report_presence("owner-phone", "owner", "away")["effective_armed"])
        # Counted again, the confirmation is gone, so the next drop asks again.
        self._count("spouse", "home")
        self.engine.unenroll("spouse-phone")
        self._assert_blocked()

    def test_taking_it_back_at_home_is_audited_once_and_the_member_is_missing_again(self):
        self._reset()
        self.engine.unenroll("spouse-phone")
        self.engine.leave_member_out("spouse", True, "owner")
        for _ in range(2):
            self.assertFalse(self.engine.leave_member_out("spouse", False, "owner")["effective_armed"])
        self._assert_state(False, {"spouse": "missing"}, household="occupied")
        self.assertEqual(self._journal(), [("owner", "alarm_member_restored", "spouse"),
                                           ("owner", "alarm_member_left_out", "spouse"),
                                           ("system", "alarm_member_uncounted", "spouse")])

    def _restart(self):
        before = self.engine.status()
        self.engine = self._engine()
        self.engine.recover()
        self.assertEqual(self.engine.status(), before)

    def _take_back(self, armed):
        self._assert_state(True, {"spouse": "left_out"}, household="empty")
        self.assertEqual(self.engine.leave_member_out("spouse", False, "owner")["effective_armed"], armed)

    def _left_out_while_missing(self):
        self._reset()
        self.engine.unenroll("spouse-phone")
        self.engine.report_presence("owner-phone", "owner", "away")
        self._assert_blocked()
        self.assertTrue(self.engine.leave_member_out("spouse", True, "owner")["effective_armed"])

    def test_taking_back_a_member_who_was_missing_disarms_auto(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self._left_out_while_missing()
                if restart:
                    self._restart()
                self._take_back(False)
                self._assert_blocked()
                self._restart()
                self.engine.report_presence("owner-phone", "owner", "away")
                self._assert_blocked()

    def test_taking_back_a_missing_member_after_a_return_and_a_new_departure_blocks(self):
        self._left_out_while_missing()
        self.engine.report_presence("owner-phone", "owner", "home")
        self.assertTrue(self.engine.report_presence("owner-phone", "owner", "away")["effective_armed"])
        self._take_back(False)
        self._assert_blocked()

    def test_taking_back_a_missing_member_leaves_the_hold_of_another_one(self):
        self._left_out_while_missing()
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._count("lodger", "away")
        self._assert_state(True, {"spouse": "left_out"}, household="empty")
        self.engine.leave_member_out("spouse", False, "owner")
        self.engine.unenroll("lodger-phone")  # drops out while that arming is still remembered
        self._assert_state(False, {"spouse": "missing", "lodger": "held"}, reason="member_not_counted")
        self.assertTrue(self.engine.leave_member_out("spouse", True, "owner")["effective_armed"])

    def test_taking_back_a_held_member_during_the_same_arming_keeps_the_alarm_armed(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self._hold()
                self.engine.leave_member_out("spouse", True, "owner")
                if restart:
                    self._restart()
                self._take_back(True)
                self._assert_held()
                self._door_fires()

    def test_taking_back_a_held_member_after_that_arming_ended_blocks_despite_a_newer_one(self):
        def comes_home():
            self.engine.report_presence("owner-phone", "owner", "home")

        for end in (comes_home, self._start_afresh):
            for restart in (False, True):
                with self.subTest(end=end.__name__, restart=restart):
                    self._hold()
                    self.engine.leave_member_out("spouse", True, "owner")
                    end()
                    with self.sessions() as session:
                        self.assertFalse(session.get(db.AlarmHouseholdMember, "spouse").held)
                    self.engine.report_presence("owner-phone", "owner", "away")  # the newer arming
                    if restart:
                        self._restart()
                    self._take_back(False)
                    self._assert_blocked()

    def test_a_member_enrolled_again_while_left_out_counts_by_their_own_reports(self):
        for prepare in (self._hold, self._left_out_while_missing):
            with self.subTest(prepare.__name__):
                prepare()
                self.engine.leave_member_out("spouse", True, "owner")
                self._count("spouse", "home")
                for state, armed, household in (("home", False, "occupied"), ("away", True, "empty")):
                    self.engine.report_presence("spouse-phone", "spouse", state)
                    with self.assertRaises(ValueError) as caught:
                        self.engine.leave_member_out("spouse", False, "owner")
                    self.assertEqual(caught.exception.args, ("alarm_member_counted",))
                    self._assert_state(armed, {}, household=household)

    def test_removing_the_dead_phone_of_somebody_who_came_home_can_arm_at_once(self):
        """What the removal warning says: ``alarm.devices.unenrollArmWarning`` in the web UI."""
        self._reset()
        for username in ("owner", "spouse"):
            self.engine.report_presence(f"{username}-phone", username, "away")
        self.clock.advance(alarm.DEFAULT_STALE_S + 1)
        self.engine.report_presence("spouse-phone", "spouse", "away")
        self._assert_state(False, {}, household="unknown", reason="location_unknown")
        self.assertTrue(self.engine.remove_device("owner-phone", "spouse")["effective_armed"])
        self._assert_state(True, {"owner": "held"}, household="empty")
        self._door_fires()

    def test_a_held_member_can_be_left_out(self):
        self._hold()
        self.assertTrue(self.engine.leave_member_out("spouse", True, "owner")["effective_armed"])
        self.engine.report_presence("owner-phone", "owner", "home")
        self.assertTrue(self.engine.report_presence("owner-phone", "owner", "away")["effective_armed"])

    def test_only_a_member_who_dropped_out_can_be_left_out(self):
        store_sql.add_user("observer", "h", "viewer", path=self.path)
        self._count("owner", "away")
        for left_out in (True, False):
            for username, error, code in (
                ("owner", ValueError, "alarm_member_counted"), ("spouse", ValueError, "alarm_member_never_counted"),
                ("observer", KeyError, "alarm_member_missing"), ("nobody", KeyError, "alarm_member_missing"),
            ):
                with self.subTest(username=username, left_out=left_out), self.assertRaises(error) as caught:
                    self.engine.leave_member_out(username, left_out, "owner")
                self.assertEqual(caught.exception.args, (code,))
        self.assertEqual(self._journal(), [])

    # -- who belongs to the household -------------------------------------------------------------

    def test_a_member_who_never_had_a_phone_is_listed_and_does_not_block(self):
        store_sql.add_user("observer", "h", "viewer", path=self.path)
        self._count("owner", "away")
        self._assert_state(True, {"spouse": "never_counted"}, household="empty")

    def test_an_account_that_loses_eligibility_and_gets_it_back_blocks_until_counted_or_left_out(self):
        """Disabling an account, or changing its role or permission, must not let Auto forget who was counted."""
        def grant(*permissions):
            store_sql.replace_user_grants("spouse", [
                {"permission_id": permission, "target_owner": None} for permission in (*permissions, "calendar.view")
            ], actor="owner", path=self.path)

        cases = (
            ("disabled", lambda: store_sql.set_user_disabled("spouse", True, path=self.path),
             lambda: store_sql.set_user_disabled("spouse", False, path=self.path)),
            ("role", lambda: store_sql.set_user_role("spouse", "viewer", path=self.path),
             lambda: store_sql.set_user_role("spouse", "admin", path=self.path)),
            ("permission", grant, lambda: grant(alarm.PERMISSION_REPORT)),
        )
        for name, lose, regain in cases:
            if name == "permission":  # the custom policy has no way back, so this case is the last one
                store_sql.activate_catalog_compat(path=self.path)
            for counted, restart in ((True, False), (True, True), (False, False)):
                with self.subTest(name, counted=counted, restart=restart):
                    self._reset()
                    for username in ("owner", "spouse"):
                        self.engine.report_presence(f"{username}-phone", username, "away")
                    if not counted:  # already held when the account loses eligibility
                        self.engine.unenroll("spouse-phone")
                        self._assert_held()
                    lose()
                    self._assert_state(True, {}, household="empty")  # ignored meanwhile
                    with self.sessions() as session:
                        self.assertIs(session.get(db.AlarmHouseholdMember, "spouse").held, False)
                    if restart:
                        self._restart()
                    regain()
                    self._assert_blocked()
                    if restart:
                        self._restart()
                    self.engine.report_presence("owner-phone", "owner", "away")
                    self._assert_blocked()
                    if restart:
                        self._count("spouse", "away")
                        self._assert_state(True, {}, household="empty")
                    else:
                        self.assertTrue(self.engine.leave_member_out("spouse", True, "owner")["effective_armed"])

    def test_losing_eligibility_ends_a_confirmation_too(self):
        self._left_out_while_missing()
        store_sql.set_user_disabled("spouse", True, path=self.path)
        store_sql.set_user_disabled("spouse", False, path=self.path)
        self._assert_blocked()

    def test_an_account_deleted_and_created_again_under_the_same_name_was_never_counted(self):
        self._reset()
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self.engine.report_presence("owner-phone", "owner", "away")
        self._assert_blocked()
        with self.sessions.begin() as session:  # accounts are deleted only before the database owns them
            session.delete(session.get(db.AppMeta, "users_authoritative"))
            session.delete(session.get(db.BudgetReceiptDeviceToken, "spouse-phone"))
        store_sql.cutover_users(self.engine_db, {"owner": "h"})
        with self.sessions() as session:
            self.assertIsNone(session.get(db.User, "spouse"))
            self.assertIsNone(session.get(db.AlarmHouseholdMember, "spouse"))
        self._assert_state(True, {}, household="empty")
        self.assertEqual(store_sql.add_user("spouse", "h", "admin", path=self.path), "ok")
        self._assert_state(True, {"spouse": "never_counted"}, household="empty")

    def test_entering_the_catalog_phase_keeps_who_dropped_out(self):
        self._reset()
        self.engine.unenroll("spouse-phone")
        self.engine.report_presence("owner-phone", "owner", "away")
        self.assertEqual(store_sql.activate_catalog_compat(path=self.path), "activated")
        with self.sessions() as session:
            self.assertEqual(authz.policy_phase(session), authz.POLICY_PHASE_COMPAT)
        self._assert_blocked()

    def test_reading_the_status_stores_nothing(self):
        self._reset()
        for username in ("owner", "spouse"):
            self.engine.report_presence(f"{username}-phone", username, "away")
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, "spouse-phone").revoked_at = self.clock()

        def held():
            with self.sessions() as session:
                return session.get(db.AlarmHouseholdMember, "spouse").held

        self.assertEqual(self.engine.status_projection()["uncounted_members"],
                         [{"username": "spouse", "status": "held"}])
        self.assertIsNone(held())
        self.engine.status()
        self.assertTrue(held())

    def test_the_table_refuses_an_incomplete_confirmation(self):
        for fields in ({"held": False, "left_out_by": "owner"}, {"held": False, "left_out_at": 1.0},
                       {"held": False, "left_out_by": "", "left_out_at": 1.0},
                       {"left_out_by": "owner", "left_out_at": 1.0}):
            with self.subTest(fields), self.assertRaises(IntegrityError), self.sessions.begin() as session:
                session.add(db.AlarmHouseholdMember(username="owner", **fields))


CURRENT = {"X-Hestia-Contract-Version": api_contract.ALARM_MEMBERS_VERSION_LABEL}
PREVIOUS = {"X-Hestia-Contract-Version": api_contract.ALARM_ACK_ALL_VERSION_LABEL}


class MemberApiTests(unittest.IsolatedAsyncioTestCase):
    # Reuse the alarm API fixture without importing the TestCase (unittest would run it twice).
    asyncSetUp = test_alarm_api.AlarmApiTests.asyncSetUp
    headers = test_alarm_api.AlarmApiTests.headers
    _hdt1 = test_alarm_api.AlarmApiTests._hdt1

    def _block(self):
        """The admin is away, and the operator's phone is gone."""
        device = self._hdt1()
        engine = self.rt.alarm_engine
        _live_token(self.sessions, "operator-phone", "admin", web._now(), actor="operator",
                    issued_permissions=PRESENCE_SCOPE)
        engine.enroll("operator-phone", "operator")
        engine.unenroll("operator-phone")
        engine.report_presence(device["token_id"], "admin", "away")
        return device

    async def _status(self, extra, user="admin"):
        response = await self.client.get(alarm.PATH_STATUS, headers={**self.headers(user), **extra})
        self.assertEqual(response.status, 200, await response.text())
        payload = await response.json()
        api_contract.AlarmStatus.model_validate(payload)
        return payload

    async def _leave_out(self, body, extra=CURRENT, user="admin"):
        return await self.client.post(alarm.PATH_MEMBERS_LEAVE_OUT, json=body,
                                      headers={**self.headers(user), **extra})

    def test_paths_and_statuses_match_the_contract(self):
        self.assertEqual(alarm.PATH_MEMBERS_LEAVE_OUT, api_contract.ALARM_MEMBERS_LEAVE_OUT_PATH)
        status = api_contract.AlarmUncountedMember.model_json_schema()["properties"]["status"]
        self.assertEqual(status["enum"], [alarm.MEMBER_MISSING, alarm.MEMBER_HELD, alarm.MEMBER_LEFT_OUT,
                                          alarm.MEMBER_NEVER_COUNTED])

    async def test_older_versions_read_an_unknown_location(self):
        self._block()
        current = await self._status(CURRENT)
        self.assertEqual((current["household"], current["auto_idle_reason"], current["uncounted_members"]),
                         ("unknown", "member_not_counted", [{"username": "operator", "status": "missing"}]))
        previous = await self._status(PREVIOUS)
        self.assertEqual(previous["auto_idle_reason"], "location_unknown")
        self.assertEqual(previous.keys(), current.keys() - {"uncounted_members"})
        oldest = await self._status({})
        self.assertEqual(oldest.keys(), previous.keys() - {"auto_idle_reason"})

    async def test_a_manager_leaves_a_member_out_and_takes_it_back(self):
        self._block()
        self.rt.audit_engine = self.engine_db
        for left_out, armed, status in ((True, True, "left_out"), (False, False, "missing")):
            response = await self._leave_out({"username": "operator", "left_out": left_out})
            self.assertEqual(response.status, 200, await response.text())
            result = api_contract.AlarmMemberLeaveOutResult.model_validate(await response.json())
            self.assertEqual((result.username, result.left_out, result.effective_armed),
                             ("operator", left_out, armed))
            self.assertEqual((await self._status(CURRENT))["uncounted_members"],
                             [{"username": "operator", "status": status}])

        async def rows(extra):
            response = await self.client.get("/api/audit", headers={**self.headers("admin"), **extra})
            return [(row["actor"], row["action"], row["target"]) for row in (await response.json())["events"]
                    if row["action"].startswith("alarm_member")]

        self.assertEqual(await rows(CURRENT), [("admin", "alarm_member_restored", "operator"),
                                               ("admin", "alarm_member_left_out", "operator"),
                                               ("system", "alarm_member_uncounted", "operator")])
        for extra in (PREVIOUS, {}):
            self.assertEqual(await rows(extra), [])

    async def test_refusals(self):
        self._block()
        body = {"username": "operator", "left_out": True}
        self.assertEqual((await self._leave_out(body, user="operator")).status, 403)  # not a manager
        for name, response, expected in (
            ("version", await self._leave_out(body, PREVIOUS), (400, "contract_version_invalid")),
            ("invalid", await self._leave_out({"username": "operator"}), (400, "alarm_invalid_request")),
            ("counted", await self._leave_out({**body, "username": "admin"}), (409, "alarm_member_counted")),
            ("unknown", await self._leave_out({**body, "username": "nobody"}), (404, "alarm_member_missing")),
        ):
            with self.subTest(name):
                self.assertEqual((response.status, (await response.json())["error"]), expected)
        self.assertEqual((await self._status(CURRENT))["auto_idle_reason"], "member_not_counted")
        for _ in range(20):
            response = await self._leave_out(body)
        self.assertEqual((response.status, (await response.json())["error"]), (429, "alarm_rate_limited"))
        self.assertIn("Retry-After", response.headers)

    async def test_a_drop_the_phone_causes_itself_is_held_only_while_the_alarm_is_armed(self):
        engine = None
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=test_alarm_api.SECRET)

        async def withdraws(device):
            response = await self.client.delete(alarm.PATH_PRESENCE, headers={
                "Authorization": "Bearer " + device["token"],
                "X-Hestia-Contract-Version": api_contract.CONTRACT_VERSION})
            self.assertEqual(response.status, 200, await response.text())

        async def rotates_without_presence(device):
            rotated = store.exchange("admin", "Vesta", device["token"], generation=0)
            self.assertEqual(rotated["token_id"], device["token_id"])
            self.assertNotIn(alarm.PERMISSION_REPORT, rotated["issued_permissions"])

        async def signs_out(device):
            store.revoke("admin", device["token_id"], actor_token_id=device["token_id"])

        async def removed_by_a_manager(device):
            engine.remove_device(device["token_id"], "admin")

        async def revoked_from_the_browser(device):
            store.revoke("admin", device["token_id"])

        for drop, by_phone in ((withdraws, True), (rotates_without_presence, True), (signs_out, True),
                               (removed_by_a_manager, False), (revoked_from_the_browser, False)):
            for armed in (True, False):
                with self.subTest(drop.__name__, armed=armed):
                    device = self._hdt1()
                    engine = self.rt.alarm_engine
                    _live_token(self.sessions, "operator-phone", "admin", web._now(), actor="operator",
                                issued_permissions=PRESENCE_SCOPE)
                    engine.enroll("operator-phone", "operator")
                    for state in ("home", "away"):
                        engine.report_presence(device["token_id"], "admin", state)
                        engine.report_presence("operator-phone", "operator", state)
                    self.assertTrue(engine.status()["effective_armed"])
                    if not armed:  # the report went stale, so Auto is idle but the arming is remembered
                        with self.sessions.begin() as session:
                            session.get(db.AlarmPresence, device["token_id"]).reported_at -= alarm.DEFAULT_STALE_S + 60
                        self.assertFalse(engine.status()["effective_armed"])
                    await drop(device)
                    projected = engine.status_projection()
                    self.assertEqual(engine.status(), projected)
                    held = armed or not by_phone
                    self.assertEqual((projected["effective_armed"], projected["uncounted_members"]),
                                     (held, [{"username": "admin", "status": "held" if held else "missing"}]))
                    with self.sessions.begin() as session:  # make room, and don't bar the next sign-in
                        token = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
                        token.revoked_at, token.owner_revoked_at = web._now(), None

    async def test_a_token_rotation_is_not_a_drop(self):
        device = self._hdt1()
        engine = self.rt.alarm_engine
        self.assertTrue(engine.report_presence(device["token_id"], "admin", "away")["effective_armed"])
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=test_alarm_api.SECRET)
        rotated = store.exchange("admin", "Vesta", device["token"], generation=0, presence_opt_in=True)
        self.assertEqual(rotated["token_id"], device["token_id"])
        status = await self._status(CURRENT)
        self.assertTrue(status["effective_armed"])
        self.assertEqual(status["uncounted_members"], [{"username": "operator", "status": "never_counted"}])


if __name__ == "__main__":
    unittest.main()
