"""The notices about members who aren't counted and about stale reports, and why a device left (#525, #530).
Synthetic data only."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from sqlalchemy import select

from hestia import alarm, api_contract, db, push_providers, store_sql, web
from hestia.budget import device_token
from tests import test_alarm_api, test_alarm_members
from tests.test_alarm import _live_token

DAY = 86400
SILENT = alarm.DEFAULT_SILENT_DEVICE_S
MISSING, BLOCKED, STALE, IDLE = "member_missing", "auto_blocked", "auto_stale", "auto_idle"


class Notifier:
    """Sends every pending notice as soon as it is woken, like the push worker, unless it is offline."""

    def __init__(self):
        self.engine = None
        self.offline = False
        self.sent = []

    def notify_fired(self, _event):
        """Fired alarms are not under test here."""

    def notify_auto_idle(self):
        if self.offline:
            return
        for alert in push_providers.NOTICES:
            notice = self.engine.idle_notice(alert.kind)
            if notice is not None:
                self.sent.append(alert.kind)
                self.engine.idle_notice_sent(notice, alert.kind)


class NoticeTests(unittest.TestCase):
    # Reuse the fixture without importing the TestCase (unittest would run it twice).
    _base = test_alarm_members.MemberRuleTests
    _count = _base._count

    def setUp(self):
        self.notifier = Notifier()
        self.notifier.offline = True  # there is no engine to ask yet
        self._base.setUp(self)
        self.notifier.engine = self.engine
        self.notifier.offline = False
        watched = alarm.watching_quorum(self.engine)
        watched.__enter__()
        self.addCleanup(watched.__exit__, None, None, None)

    def _engine(self):
        engine = self._base._engine(self)
        engine.notifier = self.notifier
        engine._audit = self._audit
        return engine

    def _audit(self, actor, action, *, target=None, detail=None, result=None):
        with self.sessions.begin() as session:
            store_sql.append_audit_in_session(session, actor=actor, action=action, target=target, detail=detail,
                                              result=result, ts=self.clock())

    def _both_home(self):
        """Both members counted and at home, with nothing sent or pending from before."""
        self.notifier.offline = False
        self.clock.advance(alarm.BLOCKED_NOTICE_GAP_S)
        self.engine.set_mode("auto", "owner")
        for username in ("owner", "spouse"):
            self._count(username, "home")
        self.assertEqual(self._pending(), [])
        self.notifier.sent.clear()

    def _report(self, state, *usernames):
        for username in usernames:
            self.engine.report_presence(f"{username}-phone", username, state)

    def _everyone_leaves(self):
        self._both_home()
        self._report("away", "spouse", "owner")
        self.assertTrue(self.engine.status()["effective_armed"])

    def _pending(self):
        return [alert.kind for alert in push_providers.NOTICES if self.engine.idle_notice(alert.kind) is not None]

    def _restart(self):
        self.engine = self.notifier.engine = self._engine()
        self.engine.recover()

    def _assert_sent(self, *kinds):
        """Exactly these, and neither another evaluation nor a restart repeats one."""
        self.assertEqual(self.notifier.sent, list(kinds))
        self.engine.status()
        self._engine().recover()
        self.clock.advance(60)
        self.engine.status()
        self.assertEqual(self.notifier.sent, list(kinds))
        self.assertEqual(self._pending(), [])

    def _journal(self, *actions):
        """Rows of these actions, or all of them, oldest first."""
        with self.sessions() as session:
            return [(row.actor, row.action, row.target, row.detail, row.result)
                    for row in session.scalars(select(db.Audit).order_by(db.Audit.id))
                    if not actions or row.action in actions]

    # -- a member starts to block -----------------------------------------------------------------

    def test_the_15_december_sequence(self):
        self._both_home()
        with self.sessions.begin() as session:
            session.query(db.Audit).delete()
        self.engine.withdraw_presence("spouse-phone", "spouse")
        self._assert_sent()
        self.clock.advance(alarm.MEMBER_MISSING_DELAY_S)
        self.engine.status()
        self._assert_sent(MISSING)
        self.clock.advance(600)
        self._report("away", "owner")
        self._assert_sent(MISSING, BLOCKED)
        self.assertFalse(self.engine.status()["effective_armed"])
        self.assertIsNone(self.engine.consider_trigger(18, "door"))
        self.assertEqual(self._journal(), [
            ("spouse", "alarm_device_unenrolled", "spouse-phone", "spouse", "withdrawn"),
            ("system", "alarm_member_uncounted", "spouse", None, None),
        ])
        # The next departure is another one.
        self.clock.advance(alarm.BLOCKED_NOTICE_GAP_S)
        self._report("home", "owner")
        self._report("away", "owner")
        self._assert_sent(MISSING, BLOCKED, BLOCKED)

    def test_a_member_who_drops_out_again_is_told_again(self):
        self._both_home()
        for count in (1, 2):
            self.engine.unenroll("spouse-phone")
            self._assert_sent(*[MISSING] * count)
            self._count("spouse", "home")
        self.assertEqual(len(self._journal("alarm_member_uncounted")), 2)

    def test_a_drop_made_by_another_process_is_told_by_the_next_evaluation(self):
        self._both_home()
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, "spouse-phone").revoked_at = self.clock()
        self.assertEqual(self.notifier.sent, [])
        self.engine.status()
        self._assert_sent(MISSING)

    def test_a_held_member_is_told_of_once_they_block(self):
        self._everyone_leaves()
        self.engine.unenroll("spouse-phone")
        self._assert_sent()
        self.assertEqual(len(self._journal("alarm_member_uncounted")), 1)
        self._report("home", "owner")
        self._assert_sent(MISSING)
        self.assertEqual(len(self._journal("alarm_member_uncounted")), 1)

    def test_choosing_the_mode_that_is_on_neither_tells_nor_drops_anything(self):
        self._everyone_leaves()
        self.engine.unenroll("spouse-phone")
        self.assertTrue(self.engine.set_mode("auto", "owner")["effective_armed"])
        self._assert_sent()
        for prepare in (self._missing_unsent, self._blocked_unsent, self._stale_unsent):
            with self.subTest(prepare.__name__):
                prepare()
                before = [self.engine.idle_notice(alert.kind) for alert in push_providers.NOTICES]
                self.engine.set_mode("auto", "owner")
                self.assertEqual([self.engine.idle_notice(alert.kind) for alert in push_providers.NOTICES], before)

    def test_ending_a_hold_by_changing_the_mode_tells_that_the_alarm_is_off(self):
        self._everyone_leaves()
        self.engine.unenroll("spouse-phone")
        self.engine.set_mode("disarmed", "owner")
        self._assert_sent()
        self.assertFalse(self.engine.set_mode("auto", "owner")["effective_armed"])
        self._assert_sent(BLOCKED)

    def test_a_drop_outside_auto_is_no_news_until_it_keeps_auto_from_arming(self):
        for mode in ("armed", "disarmed"):
            with self.subTest(mode=mode):
                self._both_home()
                self.engine.set_mode(mode, "owner")
                self.engine.unenroll("spouse-phone")
                self.engine.set_mode("auto", "owner")
                self._assert_sent()
                self._report("away", "owner")
                self._assert_sent(BLOCKED)

    def test_choosing_auto_with_everyone_away_tells_that_it_did_not_arm(self):
        self._both_home()
        self.engine.set_mode("disarmed", "owner")
        self.engine.unenroll("spouse-phone")
        self._report("away", "owner")
        self._assert_sent()
        self.engine.set_mode("auto", "owner")
        self._assert_sent(BLOCKED)

    def test_a_member_taken_back_by_a_manager_is_told_of(self):
        self._both_home()
        self.engine.unenroll("spouse-phone")
        self.engine.leave_member_out("spouse", True, "owner")
        self.engine.leave_member_out("spouse", False, "owner")
        self._assert_sent(MISSING, MISSING)

    # -- Auto isn't armed in an empty home --------------------------------------------------------

    def _armed_without_the_lodger(self, lose):
        """The lodger was counted, then lost their place, and everybody else has left."""
        self._both_home()
        self._count("lodger", "home")
        lose()
        self._report("away", "spouse", "owner")
        self.assertTrue(self.engine.status()["effective_armed"])
        self.assertEqual(self.notifier.sent, [])

    def test_a_member_who_is_eligible_again_and_disarms_an_empty_home_is_one_notice(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)

        def disabled(value):
            return lambda: self.assertEqual(store_sql.set_user_disabled("lodger", value, path=self.path), "ok")

        def role(value):
            return lambda: self.assertEqual(store_sql.set_user_role("lodger", value, path=self.path), "ok")

        def granted(*permissions):
            return lambda: store_sql.replace_user_grants(
                "lodger", [{"permission_id": permission, "target_owner": None} for permission in permissions],
                actor="owner", path=self.path)

        for name, lose, regain in (
            ("account", disabled(True), disabled(False)),
            ("role", role("viewer"), role("operator")),
            ("permission", granted("calendar.view"), granted("calendar.view", alarm.PERMISSION_REPORT)),
        ):
            with self.subTest(name):
                if name == "permission":
                    store_sql.activate_catalog_compat(path=self.path)
                self._armed_without_the_lodger(lose)
                before = len(self._journal("alarm_member_uncounted"))
                regain()
                self.assertFalse(self.engine.status()["effective_armed"])
                self._assert_sent(BLOCKED)
                self.assertEqual(self._journal("alarm_member_uncounted")[before:],
                                 [("system", "alarm_member_uncounted", "lodger", None, None)])

    def test_an_arming_between_two_blocks_of_one_departure_makes_the_second_one_news(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._both_home()
        self._count("lodger", "home")
        store_sql.set_user_disabled("lodger", True, path=self.path)
        self.engine.unenroll("spouse-phone")
        self._report("away", "owner")
        self.assertEqual(self.notifier.sent, [MISSING, BLOCKED])
        self.assertTrue(self.engine.leave_member_out("spouse", True, "owner")["effective_armed"])
        store_sql.set_user_disabled("lodger", False, path=self.path)
        self._assert_sent(MISSING, BLOCKED, BLOCKED)

    def test_an_ineligible_member_is_neither_told_of_nor_journalled(self):
        self._both_home()
        before = len(self._journal("alarm_member_uncounted"))
        store_sql.set_user_disabled("spouse", True, path=self.path)
        self._report("away", "owner")
        self.assertTrue(self.engine.status()["effective_armed"])
        self._assert_sent()
        self.assertEqual(len(self._journal("alarm_member_uncounted")), before)

    def test_taking_back_leave_out_in_an_empty_home_is_one_notice(self):
        self._both_home()
        self.engine.unenroll("spouse-phone")
        self.engine.leave_member_out("spouse", True, "owner")
        self._report("away", "owner")
        self._assert_sent(MISSING)
        self.assertFalse(self.engine.leave_member_out("spouse", False, "owner")["effective_armed"])
        self._assert_sent(MISSING, BLOCKED)

    def test_going_back_from_armed_by_hand_to_a_blocked_auto_is_told(self):
        self._both_home()
        self.engine.unenroll("spouse-phone")
        self._report("away", "owner")
        self.engine.set_mode("armed", "owner")
        self._assert_sent(MISSING, BLOCKED)
        self.engine.set_mode("auto", "owner")
        self._assert_sent(MISSING, BLOCKED, BLOCKED)

    def _second_departure(self, *, returns=1):
        """Blocked and told, then home and away again five minutes later, still unarmed."""
        self._both_home()
        self.engine.unenroll("spouse-phone")
        self._report("away", "owner")
        self.assertEqual(self.notifier.sent, [MISSING, BLOCKED])
        self.clock.advance(300)
        for _ in range(returns):
            for state in ("home", "away"):
                self.clock.advance(5)
                self._report(state, "owner")
                self.engine.status()
        self.assertFalse(self.engine.status()["effective_armed"])
        self.assertEqual(self.notifier.sent, [MISSING, BLOCKED])

    def test_a_second_departure_soon_after_the_notice_is_told_when_the_pause_ends(self):
        for returns in (1, 5):
            for restart in (False, True):
                with self.subTest(returns=returns, restart=restart):
                    self._second_departure(returns=returns)
                    if restart:
                        self._restart()
                    self.clock.advance(alarm.BLOCKED_NOTICE_GAP_S - 300 - 10 * returns - 1)
                    self.engine.status()
                    self.assertEqual(self.notifier.sent, [MISSING, BLOCKED])
                    self.clock.advance(1)
                    self.engine.status()
                    self._assert_sent(MISSING, BLOCKED, BLOCKED)
                    self.clock.advance(alarm.BLOCKED_NOTICE_GAP_S)
                    self._assert_sent(MISSING, BLOCKED, BLOCKED)  # time alone is no news

    def test_a_second_block_that_ends_during_the_pause_is_not_told(self):
        for name, end in (
            ("home", lambda: self._report("home", "owner")),
            ("armed", lambda: self.engine.set_mode("armed", "owner")),
            ("nobody missing", lambda: self.engine.leave_member_out("spouse", True, "owner")),
        ):
            with self.subTest(name):
                self._second_departure()
                end()
                self.clock.advance(alarm.BLOCKED_NOTICE_GAP_S)
                self._assert_sent(MISSING, BLOCKED)

    def test_a_clock_that_steps_back_does_not_extend_the_pause(self):
        self._second_departure()
        self.clock.advance(-DAY)
        self.engine.status()
        self._assert_sent(MISSING, BLOCKED, BLOCKED)
        self.clock.advance(DAY)
        self._assert_sent(MISSING, BLOCKED, BLOCKED)

    def test_a_member_who_was_counted_again_in_between_makes_the_next_block_news(self):
        self._both_home()
        self.engine.unenroll("spouse-phone")
        self._report("away", "owner")
        self._report("home", "owner")
        self._count("spouse", "home")
        self.engine.unenroll("spouse-phone")
        self._report("away", "owner")
        self._assert_sent(MISSING, BLOCKED, MISSING, BLOCKED)

    def test_a_report_that_goes_stale_during_a_block_is_not_the_cause(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._armed_without_the_lodger(lambda: store_sql.set_user_disabled("lodger", True, path=self.path))
        store_sql.set_user_disabled("lodger", False, path=self.path)
        self.clock.advance(DAY + 1)
        self.assertEqual(self.engine.status()["household"], "unknown")
        self._assert_sent(BLOCKED)

    def test_one_departure_is_told_once_whatever_happens_until_somebody_is_home(self):
        self._both_home()
        self.engine.unenroll("spouse-phone")
        self._report("away", "owner")
        self.clock.advance(alarm.DEFAULT_STALE_S + 1)
        self.assertEqual(self.engine.status()["household"], "unknown")
        self._report("away", "owner")
        for mode in ("disarmed", "auto"):
            self.engine.set_mode(mode, "owner")
        self._assert_sent(MISSING, BLOCKED)

    def test_a_drop_that_at_once_keeps_auto_from_arming_is_one_notice(self):
        self._both_home()
        self._report("away", "owner")
        self.engine.unenroll("spouse-phone")
        self._assert_sent(BLOCKED)

    def test_if_the_winning_notice_is_dropped_unsent_the_member_gets_their_own(self):
        self._both_home()
        self._report("away", "owner")
        self.notifier.offline = True
        self.engine.unenroll("spouse-phone")
        self.assertEqual(self._pending(), [BLOCKED])
        self._report("home", "owner")
        self.assertEqual(self._pending(), [MISSING])
        # The unsent one didn't count, so the next departure is told.
        self._report("away", "owner")
        self.assertEqual(self._pending(), [BLOCKED, MISSING])

    # -- no device can report ---------------------------------------------------------------------

    def test_the_idle_notice_wins_until_a_device_can_report_again(self):
        self._count("owner", "home")
        self.engine.unenroll("owner-phone")
        self._assert_sent(IDLE)
        self._count("spouse", "home")
        self._assert_sent(IDLE, MISSING)

    # -- delivery ---------------------------------------------------------------------------------

    def _missing_unsent(self):
        self._both_home()
        self.notifier.offline = True
        self.engine.unenroll("spouse-phone")

    def _blocked_unsent(self):
        self._both_home()
        self.engine.unenroll("spouse-phone")
        self.notifier.offline = True
        self._report("away", "owner")

    def _stale_unsent(self):
        self._everyone_leaves()
        self.notifier.offline = True
        self.clock.advance(DAY + 1)
        self._report("away", "owner")

    def test_a_notice_unsent_at_a_crash_is_sent_by_the_next_start(self):
        for kind, prepare in ((MISSING, self._missing_unsent), (BLOCKED, self._blocked_unsent),
                              (STALE, self._stale_unsent)):
            with self.subTest(kind):
                prepare()
                before = len(self.notifier.sent)
                self.engine.status()
                self.assertEqual(self._pending(), [kind])
                self.notifier.offline = False
                self._restart()
                self.assertEqual(self.notifier.sent[before:], [kind])
                self._assert_sent(*self.notifier.sent)

    def test_a_notice_that_stops_being_true_is_dropped(self):
        def mode(name):
            return lambda: self.engine.set_mode(name, "owner")

        def leave_out():
            self.engine.leave_member_out("spouse", True, "owner")

        def counted():
            self._count("spouse", "away")

        for prepare, changes in (
            (self._missing_unsent, (counted, leave_out, mode("armed"), mode("disarmed"))),
            (self._blocked_unsent, (counted, leave_out, mode("armed"), mode("disarmed"),
                                    lambda: self._report("home", "owner"))),
            (self._stale_unsent, (counted, mode("armed"), mode("disarmed"),
                                  lambda: self._report("home", "owner"))),
        ):
            for number, change in enumerate(changes):
                with self.subTest(prepare.__name__, change=number):
                    prepare()
                    self.assertEqual(len(self._pending()), 1)
                    before = list(self.notifier.sent)
                    change()
                    self.assertEqual(self._pending(), [])
                    self.notifier.offline = False
                    self._restart()
                    self.assertEqual(self.notifier.sent, before)

    def test_a_blocked_notice_dropped_by_a_mode_is_told_when_auto_returns(self):
        self._blocked_unsent()
        self.engine.set_mode("disarmed", "owner")
        self.notifier.offline = False
        self.engine.set_mode("auto", "owner")
        self._assert_sent(MISSING, BLOCKED)

    def test_notices_pending_together_are_all_sent(self):
        self._missing_unsent()
        self._report("away", "owner")
        self.assertEqual(self._pending(), [BLOCKED, MISSING])
        blocked = self.engine.idle_notice(BLOCKED)
        self.engine.idle_notice_sent(blocked, MISSING)  # another kind's id settles nothing
        self.assertEqual(self._pending(), [BLOCKED, MISSING])
        self.engine.unenroll("owner-phone")  # the only one who said that the home is empty
        self.assertEqual(self._pending(), [MISSING, IDLE])
        self.notifier.offline = False
        self._restart()
        self._assert_sent(MISSING, IDLE)

    def test_an_unsent_notice_covers_a_second_member_and_lasts_while_one_of_them_blocks(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._both_home()
        self._count("lodger", "home")
        self.notifier.offline = True
        self.engine.unenroll("spouse-phone")
        first = self.engine.idle_notice(MISSING)
        self.engine.unenroll("lodger-phone")
        second = self.engine.idle_notice(MISSING)
        self.assertNotIn(second, (None, first))
        self._count("lodger", "home")
        self.assertEqual(self.engine.idle_notice(MISSING), second)
        self._count("spouse", "home")
        self.assertEqual(self._pending(), [])

    def test_a_member_already_told_of_does_not_keep_another_ones_notice(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._both_home()
        self._count("lodger", "home")
        self.engine.unenroll("spouse-phone")
        self.assertEqual(self.notifier.sent, [MISSING])
        self.notifier.offline = True
        self.engine.unenroll("lodger-phone")
        self.assertEqual(self._pending(), [MISSING])
        self._count("lodger", "home")
        self.assertEqual(self._pending(), [])

    def test_a_failure_to_note_undoes_neither_the_change_nor_the_arming(self):
        for name, change in (("removed", lambda: self.engine.remove_device("spouse-phone", "owner")),
                             ("withdrawn", lambda: self.engine.withdraw_presence("spouse-phone", "spouse")),
                             ("revoked", lambda: self.engine.unenroll("spouse-phone"))):
            with self.subTest(name):
                self._both_home()
                with mock.patch.object(self.engine, "_note_uncounted", side_effect=RuntimeError("synthetic")), \
                        self.assertLogs("hestia.alarm", level="ERROR"):
                    change()
                with self.sessions() as session:
                    self.assertIsNone(session.get(db.AlarmPresence, "spouse-phone"))
                self.assertEqual(self.notifier.sent, [])
                self.engine.status()  # left to the next evaluation
                if name == "withdrawn":
                    self._assert_sent()
                    self.clock.advance(alarm.MEMBER_MISSING_DELAY_S)
                    self.engine.status()
                self._assert_sent(MISSING)

    def test_reading_the_status_notes_nothing(self):
        self._everyone_leaves()
        self.clock.advance(DAY + 1)

        def stored():
            with self.sessions() as session:
                return {row.key: row.value for row in session.scalars(select(db.AppMeta))}

        before = stored()
        self.assertFalse(self.engine.status_projection()["effective_armed"])
        self.assertEqual((stored(), self.notifier.sent), (before, []))

    # -- a stale report ---------------------------------------------------------------------------

    def _expire(self, device_id):
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, device_id).expires_at = self.clock()

    def _owner_reports_after(self, seconds, state="away"):
        self.clock.advance(seconds)
        self._report(state, "owner")

    def test_a_credential_that_expires_while_armed_is_told_at_once_and_only_once(self):
        self._everyone_leaves()
        self._expire("spouse-phone")
        self.assertFalse(self.engine.status()["effective_armed"])
        self._assert_sent(STALE)
        self._owner_reports_after(DAY + 1)  # now the report is stale too
        self._assert_sent(STALE)

    def test_a_phone_that_went_quiet_before_the_departure_is_told_once_until_it_reports(self):
        for silence in ("stale", "expired"):
            with self.subTest(silence):
                self._both_home()
                if silence == "expired":
                    self._report("away", "spouse")
                    self._expire("spouse-phone")
                self._owner_reports_after(DAY + 1, "home")
                self._assert_sent()
                for _departure in range(3):
                    self._report("away", "owner")
                    self._assert_sent(STALE)
                    self._restart()
                    self._report("home", "owner")
                    self._assert_sent(STALE)
                self._count("spouse", "away")
                self._report("away", "owner")
                self.assertTrue(self.engine.status()["effective_armed"])
                self._owner_reports_after(DAY + 1)
                self._assert_sent(STALE, STALE)

    def test_a_quiet_phone_is_no_news_while_a_counted_member_is_home_or_in_another_mode(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._both_home()
        self._count("lodger", "away")
        self._owner_reports_after(DAY + 1, "home")
        self._report("away", "lodger")
        self._assert_sent()
        self.engine.set_mode("disarmed", "owner")
        self._report("away", "owner")
        self._assert_sent()
        self.engine.set_mode("auto", "owner")
        self._assert_sent(STALE)

    def test_a_phone_that_is_revoked_or_removed_is_missing_and_not_quiet(self):
        for name, end in (("revoked", lambda: self.engine.unenroll("spouse-phone")),
                          ("removed", lambda: self.engine.remove_device("spouse-phone", "owner"))):
            for quiet in (False, True):
                with self.subTest(name, quiet=quiet):
                    self._both_home()
                    self._owner_reports_after(DAY + 1 if quiet else 1, "home")
                    end()
                    self._assert_sent(MISSING)
                    self._report("away", "owner")
                    self._assert_sent(MISSING, BLOCKED)

    def test_phones_that_go_quiet_one_after_the_other_are_told_one_by_one(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        for together in (False, True):
            with self.subTest(together=together):
                self._both_home()
                self._count("lodger", "away")
                self._report("away", "spouse", "owner")
                if not together:
                    self.clock.advance(DAY / 2)
                    self._report("away", "lodger")
                    self._owner_reports_after(DAY / 2 + 1)
                    self._assert_sent(STALE)
                # The last report of the owner is newer, so the other two go quiet first.
                self.clock.advance(DAY / 2)
                self.engine.status()
                self._report("away", "owner")
                if together:
                    self._assert_sent()
                    self._owner_reports_after(DAY / 2 + 1)
                    self._assert_sent(STALE)
                    continue
                self._assert_sent(STALE, STALE)
                self.clock.advance(DAY + 1)  # the owner's phone too, the last one that reported
                self.engine.status()
                self._assert_sent(STALE, STALE, STALE)

    def test_a_second_silence_joins_an_unsent_notice(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._both_home()
        self._count("lodger", "away")
        self._report("away", "spouse", "owner")
        self.notifier.offline = True
        self._expire("spouse-phone")
        self.engine.status()
        first = self.engine.idle_notice(STALE)
        self._expire("lodger-phone")
        self.engine.status()
        self.assertNotIn(self.engine.idle_notice(STALE), (None, first))
        self._count("lodger", "away", "lodger-tablet")  # the notice still tells of the spouse
        self.assertEqual(self._pending(), [STALE])
        self.notifier.offline = False
        self._restart()
        self._assert_sent(STALE)

    def test_a_member_with_another_phone_that_reports_is_not_quiet(self):
        self._both_home()
        self._count("spouse", "home", "spouse-tablet")
        self._owner_reports_after(DAY + 1, "home")
        self.engine.report_presence("spouse-tablet", "spouse", "away")
        self._report("away", "owner")
        self.assertTrue(self.engine.status()["effective_armed"])
        self._assert_sent()

    def test_a_quiet_phone_is_told_if_it_hides_that_a_missing_member_blocks(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._both_home()
        self._count("lodger", "home")
        self.engine.unenroll("lodger-phone")
        self._owner_reports_after(DAY + 1, "home")
        self._assert_sent(MISSING)
        self._report("away", "owner")  # the household is unknown over the spouse, so auto_blocked isn't due
        self._assert_sent(MISSING, STALE)

    def test_a_quiet_phone_is_told_after_a_block_that_has_ended_or_was_not_told(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._both_home()
        self._count("lodger", "home")
        self.engine.unenroll("lodger-phone")
        self._report("away", "spouse", "owner")
        self._assert_sent(MISSING, BLOCKED)
        self._owner_reports_after(DAY + 1, "home")
        self._report("away", "owner")
        self._assert_sent(MISSING, BLOCKED, STALE)

        self._both_home()
        self.notifier.offline = True
        self._report("away", "spouse", "owner")
        self.assertEqual(self._pending(), [BLOCKED])
        self.engine.set_mode("disarmed", "owner")
        self._owner_reports_after(DAY + 1)
        self.notifier.offline = False
        self.engine.set_mode("auto", "owner")
        self._assert_sent(STALE)

    def test_a_block_that_nobody_was_told_of_gives_way_when_the_last_report_is_too_old(self):
        # A phone that counts as silent for good before its report is too old leaves nobody to count at all.
        self.engine.put_settings({"presence_stale_s": 7 * DAY, "silent_device_threshold_s": DAY}, "owner")
        self._blocked_unsent()
        self.clock.advance(DAY + 1)
        self.engine.status()
        self.assertEqual(self._pending(), [IDLE])

        self.notifier.offline = False
        self.engine.put_settings({"presence_stale_s": DAY, "silent_device_threshold_s": 7 * DAY}, "owner")
        self._blocked_unsent()
        before = len(self.notifier.sent)
        self.clock.advance(DAY + 1)  # the owner's phone said "away" and then went quiet too
        self.engine.status()
        self.assertEqual(self._pending(), [STALE])
        self._report("away", "owner")
        self.assertEqual(self._pending(), [BLOCKED])
        self.notifier.offline = False
        self._restart()
        self.assertEqual(self.notifier.sent[before:], [BLOCKED])
        self.clock.advance(DAY + 1)  # now the managers know of this home
        self._assert_sent(*self.notifier.sent)

    def test_the_only_counted_phone_that_goes_quiet_while_armed_is_told(self):
        self._count("owner", "away")
        self.assertTrue(self.engine.status()["effective_armed"])
        self.clock.advance(DAY + 1)
        self.assertFalse(self.engine.status()["effective_armed"])
        self._assert_sent(STALE)

    def test_a_phone_that_stays_quiet_while_armed_is_told_once(self):
        self._everyone_leaves()
        died_at = self.clock()
        for day in (1, 3, 6):
            self.clock.value = died_at + day * DAY + 1
            self._report("away", "owner")
            self.assertFalse(self.engine.status()["effective_armed"])
            self._assert_sent(STALE)
        self.clock.value = died_at + SILENT
        self._report("away", "owner")
        self.assertTrue(self.engine.status()["effective_armed"])  # armed again without the silent phone
        self._assert_sent(STALE)
        self.clock.advance(DAY + 1)  # now the other phone goes quiet
        self.engine.status()
        self._assert_sent(STALE, STALE)

    def test_the_last_phones_that_go_quiet_are_told_although_auto_was_not_armed(self):
        for states in (("home", "home"), ("home", "away")):
            with self.subTest(states=states):
                self._both_home()
                for username, state in zip(("owner", "spouse"), states):
                    self._report(state, username)
                self.clock.advance(DAY - 1)
                self.engine.status()
                self.assertEqual(self.notifier.sent, [])
                self.clock.advance(2)
                self.assertFalse(self.engine.status()["effective_armed"])
                self._assert_sent(STALE)

    def test_the_only_phone_that_dies_at_home_is_told_once_for_each_silence(self):
        self._count("owner", "home")
        for silences in (1, 2):
            self.clock.advance(DAY + 1)
            self.engine.status()
            self._assert_sent(*[STALE] * silences)
            self._report("home", "owner")
        self.engine.set_mode("disarmed", "owner")
        self.clock.advance(DAY + 1)
        self.engine.status()
        self._assert_sent(STALE, STALE)
        self.engine.set_mode("auto", "owner")
        self._assert_sent(STALE, STALE, STALE)

    def test_the_last_phone_is_told_although_an_earlier_silence_was_told_before_somebody_came_home(self):
        self._everyone_leaves()
        self._owner_reports_after(DAY + 1)
        self._assert_sent(STALE)  # the spouse's phone
        self._report("home", "owner")
        self._assert_sent(STALE)
        self.clock.advance(DAY + 1)  # and now the owner's phone dies at home
        self.engine.status()
        self._assert_sent(STALE, STALE)

    def test_the_last_phone_is_no_news_after_the_notice_of_a_block(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._both_home()
        self._count("lodger", "home")
        self.engine.unenroll("lodger-phone")
        self._report("away", "spouse", "owner")
        self._assert_sent(MISSING, BLOCKED)
        self.clock.advance(DAY + 1)
        self.engine.status()
        self._assert_sent(MISSING, BLOCKED)

    def test_a_new_phone_that_has_not_reported_yet_is_not_a_stale_one(self):
        self._count("owner", "away")
        self.assertTrue(self.engine.status()["effective_armed"])
        _live_token(self.sessions, "spouse-phone", "spouse", self.clock())
        self.engine.enroll("spouse-phone", "spouse")
        self.assertFalse(self.engine.status()["effective_armed"])
        self._assert_sent()

    def test_pairing_a_new_phone_over_an_expired_one_does_not_fire_stale_immediately(self):
        """A newly paired phone supersedes an un-notified expired enrollment and must not immediately trigger
        auto_stale at T+0s; it triggers only once the new phone itself stays silent for presence_stale_s."""
        self._both_home()
        self._report("away", "spouse", "owner")
        self.assertTrue(self.engine.status()["effective_armed"])
        self._expire("spouse-phone")
        _live_token(self.sessions, "spouse-new", "spouse", self.clock())
        self.engine.enroll("spouse-new", "spouse")
        self.assertFalse(self.engine.status()["effective_armed"])
        self._assert_sent()
        self._owner_reports_after(DAY + 1)
        self._assert_sent(STALE)

    def test_a_second_phone_that_dies_after_a_withdrawal_blocks_auto_although_it_had_armed(self):
        """The choice for #544: a phone lost while armed holds its member, but one that dies doesn't, because its
        person may have come home with it. The managers are told."""
        self._both_home()
        self._count("spouse", "away", "spouse-tablet")
        self._report("away", "spouse")
        self.engine.withdraw_presence("spouse-phone", "spouse")
        died_at = self.clock()
        self._report("away", "owner")
        self.assertTrue(self.engine.status()["effective_armed"])
        self._assert_sent()
        for day in (1, 6):
            self._restart()
            self.clock.value = died_at + day * DAY + 1
            self._report("away", "owner")
            self.assertEqual(self.engine.status()["auto_idle_reason"], "location_unknown")
            self._assert_sent(STALE)
        self.clock.value = died_at + SILENT
        self._report("away", "owner")
        status = self.engine.status()
        self.assertEqual((status["effective_armed"], status["uncounted_members"]),
                         (False, [{"username": "spouse", "status": "missing"}]))
        self._assert_sent(STALE, BLOCKED)

    def _signs_in_without_reporting(self):
        _live_token(self.sessions, "spouse-new", "spouse", self.clock())
        self.engine.enroll("spouse-new", "spouse")
        self.signed_in_at = self.clock()
        self.assertFalse(self.engine.status()["effective_armed"])

    def _owner_is_away_after(self, seconds):
        """That long after the sign-in. Return whether the alarm is armed."""
        self.clock.value = self.signed_in_at + seconds
        self._report("away", "owner")
        return self.engine.status()["effective_armed"]

    def test_a_new_sign_in_that_never_reports_is_told_once_after_a_day(self):
        self._everyone_leaves()
        self.engine.unenroll("spouse-phone")
        self._signs_in_without_reporting()
        self.assertFalse(self._owner_is_away_after(DAY - 120))
        self._assert_sent()
        self._restart()
        self.clock.value = self.signed_in_at + DAY - 1
        self.engine.status()
        self.assertEqual(self.notifier.sent, [])
        self.assertFalse(self._owner_is_away_after(DAY))
        self._assert_sent(STALE)
        for day in (2, 6):
            self._restart()
            self.assertFalse(self._owner_is_away_after(day * DAY))
            self._assert_sent(STALE)
        self.assertTrue(self._owner_is_away_after(SILENT))  # the arming follows the same limit as before
        self._assert_sent(STALE)
        # Its first report ends the silence, and the next silence is told.
        self.engine.report_presence("spouse-new", "spouse", "away")
        self._assert_sent(STALE)
        self._owner_reports_after(DAY + 1)
        self._assert_sent(STALE, STALE)

    def test_a_new_sign_in_counts_as_quiet_by_the_stale_limit_of_the_settings(self):
        self.engine.put_settings({"presence_stale_s": 2 * DAY}, "owner")
        self._count("owner", "away")
        self._signs_in_without_reporting()
        self._owner_is_away_after(2 * DAY - 120)
        self._assert_sent()
        self._owner_is_away_after(2 * DAY)
        self._assert_sent(STALE)

    def test_a_new_sign_in_that_never_reports_is_no_news_while_somebody_is_home_or_in_another_mode(self):
        self._count("owner", "home")
        self._signs_in_without_reporting()
        self._owner_reports_after(DAY + 1, "home")
        self._assert_sent()
        self.engine.set_mode("disarmed", "owner")
        self._report("away", "owner")
        self._assert_sent()
        self.engine.set_mode("auto", "owner")
        self._assert_sent(STALE)

    def test_a_new_sign_in_and_the_last_phone_that_go_quiet_together_are_one_notice(self):
        self._count("owner", "home")
        self._signs_in_without_reporting()
        self.clock.advance(DAY + 1)
        self.engine.status()
        self._assert_sent(STALE)

    def test_a_new_sign_in_that_reports_in_time_is_no_news(self):
        self._count("owner", "away")
        self._signs_in_without_reporting()
        self.clock.advance(DAY - 60)
        self.engine.report_presence("spouse-new", "spouse", "away")
        self.assertTrue(self._owner_is_away_after(DAY + 1))
        self._assert_sent()

    def test_a_new_sign_in_without_a_report_continues_a_silence_that_was_told(self):
        self._everyone_leaves()
        self._owner_reports_after(DAY + 1)
        self._assert_sent(STALE)
        self._signs_in_without_reporting()
        self._owner_is_away_after(DAY + 1)
        self._assert_sent(STALE)

    # -- why a device left ------------------------------------------------------------------------

    def test_every_way_out_is_journalled_with_its_cause(self):
        def ended_by_the_phone():
            with self.sessions.begin() as session:
                alarm.unenroll_device(session, "spouse-phone", by_phone=True)

        def found_revoked():
            with self.sessions.begin() as session:
                session.get(db.BudgetReceiptDeviceToken, "spouse-phone").revoked_at = self.clock()
            self.engine.status()

        def revoked_then_password_reset():
            with self.sessions.begin() as session:
                session.get(db.BudgetReceiptDeviceToken, "spouse-phone").revoked_at = self.clock()
            store_sql.set_user_password("spouse", "synthetic-hash", path=self.path)

        def role_lost():
            store_sql.set_user_role("spouse", "viewer", path=self.path)
            self.engine.status()
            store_sql.set_user_role("spouse", "admin", path=self.path)

        for name, leave, actor, cause in (
            ("phone", lambda: self.engine.withdraw_presence("spouse-phone", "spouse"), "spouse", "withdrawn"),
            ("sign-out on the phone", ended_by_the_phone, "spouse", "withdrawn"),
            ("manager", lambda: self.engine.remove_device("spouse-phone", "owner"), "owner", "removed"),
            ("credential", lambda: self.engine.unenroll("spouse-phone"), "system", "revoked"),
            ("found by an evaluation", found_revoked, "system", "revoked"),
            ("password", lambda: store_sql.set_user_password("spouse", "synthetic-hash", path=self.path),
             "system", "revoked"),
            ("password after a revocation", revoked_then_password_reset, "system", "revoked"),
            ("role", role_lost, "system", "revoked"),
        ):
            with self.subTest(name):
                self._both_home()
                before = len(self._journal("alarm_device_unenrolled"))
                leave()
                self.engine.status()
                self.assertEqual(self._journal("alarm_device_unenrolled")[before:],
                                 [(actor, "alarm_device_unenrolled", "spouse-phone", "spouse", cause)])

    def test_a_replaced_device_that_withdraws_itself_leaves_once(self):
        self._both_home()
        _live_token(self.sessions, "old-phone", "spouse", self.clock(), expires_at=self.clock() + 1)
        self.engine.enroll("old-phone", "spouse")
        self.clock.advance(1)
        self.engine.withdraw_presence("old-phone", "spouse")
        self.assertEqual(self._journal("alarm_device_unenrolled"),
                         [("spouse", "alarm_device_unenrolled", "old-phone", "spouse", "withdrawn")])

    def test_a_phone_that_lost_its_enrollment_can_still_withdraw(self):
        self._both_home()
        with self.sessions.begin() as session:
            session.delete(session.get(db.AlarmPresence, "spouse-phone"))
        self.assertTrue(self.engine.withdraw_presence("spouse-phone", "spouse")["withdrawn"])
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.BudgetReceiptDeviceToken, "spouse-phone").revoked_at)
        self._assert_sent()
        self.clock.advance(alarm.MEMBER_MISSING_DELAY_S)
        self.engine.status()
        self._assert_sent(MISSING)

    def test_a_journal_failure_does_not_undo_a_revocation(self):
        self._both_home()
        with mock.patch.object(store_sql, "append_audit_in_session", side_effect=RuntimeError("synthetic")), \
                self.assertLogs("hestia.alarm", level="ERROR"):
            store_sql.set_user_password("spouse", "synthetic-hash", path=self.path)
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmPresence, "spouse-phone"))
            self.assertIsNotNone(session.get(db.BudgetReceiptDeviceToken, "spouse-phone").revoked_at)

    def test_ordinary_unsent_missing_notice_does_not_survive_arming_by_hand(self):
        store_sql.add_user("lodger", "h", "operator", path=self.path)
        self._both_home()
        self._count("lodger", "home")
        self.notifier.offline = True
        self.engine.unenroll("spouse-phone")
        self.assertEqual(self._pending(), [MISSING])
        self.engine.withdraw_presence("lodger-phone", "lodger")
        self.engine.set_mode("armed", "owner")
        self.assertEqual(self._pending(), [MISSING])
        # Once the delayed member is counted again while manually armed, the ordinary Auto notice is gone.
        self._count("lodger", "home")
        self.assertEqual(self._pending(), [])

        # Returning to Auto and queueing a newer Auto notice preserves the delayed withdrawal on rearming
        # until that delayed member recovers or the notice is delivered.
        self._both_home()
        self._count("lodger", "home")
        self.notifier.offline = True
        self.engine.withdraw_presence("lodger-phone", "lodger")
        self.engine.set_mode("armed", "owner")
        self.assertEqual(self._pending(), [MISSING])
        self.engine.set_mode("auto", "owner")
        self.engine.unenroll("spouse-phone")
        self.engine.set_mode("armed", "owner")
        self.assertEqual(self._pending(), [MISSING])
        # Rollback compatibility: _MISSING_ARMED_NOTICE_KEY stays a bare notice ID matching the pending notice.
        pending_id = self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING)
        with self.sessions() as session:
            lodger_audit_id = alarm._uncounted_audit_id(session, "lodger")
            self.assertIsNotNone(lodger_audit_id)
            self.assertEqual(session.get(db.AppMeta, alarm._MISSING_ARMED_NOTICE_KEY).value, pending_id)
            self.assertEqual(
                json.loads(session.get(db.AppMeta, alarm._MISSING_ARMED_MEMBERS_KEY).value),
                [pending_id, [["lodger", lodger_audit_id]]],
            )
        # Once lodger recovers in Auto leaving only spouse missing, rearming drops the Auto-only notice.
        self.engine.set_mode("auto", "owner")
        self._count("lodger", "home")
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AppMeta, alarm._MISSING_ARMED_NOTICE_KEY))
            self.assertIsNone(session.get(db.AppMeta, alarm._MISSING_ARMED_MEMBERS_KEY))
        self.engine.set_mode("armed", "owner")
        self.assertEqual(self._pending(), [])

        # Real multi-step chain: upgrade -> rollback to v2.4.2 -> Auto replacement notice -> upgrade again -> arm.
        def v242_note_uncounted(engine, session, now, occ, *, tell, auto, armed=False, blocked, dropped):
            row = session.get(db.AppMeta, alarm._UNCOUNTED_KEY)
            before = {} if row is None else json.loads(row.value)
            delay_row = session.get(db.AppMeta, alarm._MISSING_DELAY_KEY)
            delayed_before = {} if delay_row is None else json.loads(delay_row.value)
            delayed = dict(delayed_before)
            missing_now = {m["username"] for m in occ["uncounted_members"] if m["status"] == alarm.MEMBER_MISSING}
            for name in list(delayed):
                if name not in missing_now:
                    del delayed[name]
            noted = {}
            new = []
            armed_delayed = False
            for member in occ["uncounted_members"]:
                username, status = member["username"], member["status"]
                if status == alarm.MEMBER_NEVER_COUNTED:
                    continue
                if username not in before:
                    store_sql.append_audit_in_session(
                        session, actor="system", action=alarm.AUDIT_MEMBER_UNCOUNTED, target=username, ts=now,
                    )
                notice = before.get(username)
                noted[username] = None if status != alarm.MEMBER_MISSING or notice == dropped else notice
                if status == alarm.MEMBER_MISSING and noted[username] is None:
                    if username in delayed:
                        if armed and not auto:
                            armed_delayed = True
                        del delayed[username]
                    new.append(username)
            unsent = session.get(db.AppMeta, alarm._NOTICE_KEYS[alarm.PUSH_MEMBER_MISSING])
            armed_row = session.get(db.AppMeta, alarm._MISSING_ARMED_NOTICE_KEY)
            armed_notice = None if armed_row is None else armed_row.value
            armed_set = False
            if not auto and not armed_delayed:
                noted.update(dict.fromkeys(new, ""))
            elif blocked is not None:
                noted.update(dict.fromkeys(new, blocked))
            elif new and tell:
                waiting = [] if unsent is None else [n for n, v in noted.items() if v == unsent.value]
                notice = engine._queue_notice(session, alarm.PUSH_MEMBER_MISSING)
                noted.update(dict.fromkeys([*new, *waiting], notice))
                if armed_delayed:
                    session.merge(db.AppMeta(key=alarm._MISSING_ARMED_NOTICE_KEY, value=notice))
                    armed_notice = notice
                    armed_set = True
            keep = (
                unsent is not None
                and (auto or (armed and unsent.value == armed_notice))
                and unsent.value in noted.values()
            )
            if unsent is not None and not keep:
                session.delete(unsent)
            if not armed_set and armed_row is not None and not keep:
                session.delete(armed_row)
            if delayed != delayed_before:
                if delayed:
                    session.merge(db.AppMeta(key=alarm._MISSING_DELAY_KEY, value=json.dumps(delayed)))
                elif delay_row is not None:
                    session.delete(delay_row)
            if noted != before:
                session.merge(db.AppMeta(key=alarm._UNCOUNTED_KEY, value=json.dumps(noted)))

        self._both_home()
        self._count("lodger", "home")
        self.notifier.offline = True
        self.engine.withdraw_presence("lodger-phone", "lodger")
        self.engine.set_mode("armed", "owner")
        first_id = self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING)
        self.assertIsNotNone(first_id)
        with mock.patch.object(alarm.AlarmEngine, "_note_uncounted", v242_note_uncounted):
            self.engine.set_mode("auto", "owner")
            self.engine.unenroll("spouse-phone")
        replaced_id = self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING)
        self.assertIsNotNone(replaced_id)
        self.assertNotEqual(replaced_id, first_id)
        with self.sessions() as session:
            self.assertEqual(session.get(db.AppMeta, alarm._MISSING_ARMED_NOTICE_KEY).value, first_id)
            self.assertEqual(json.loads(session.get(db.AppMeta, alarm._MISSING_ARMED_MEMBERS_KEY).value)[0], first_id)
        # Re-upgraded engine preserves the replaced pending notice on manual arming because lodger never recovered.
        self.engine.set_mode("armed", "owner")
        self.assertEqual(self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING), replaced_id)
        # By contrast, if lodger recovered and dropped out anew via Auto unenroll during the v2.4.2 rollback while
        # spouse's unsent notice kept the old marker row alive, re-upgrading does not carry the stale marker forward.
        with mock.patch.object(alarm.AlarmEngine, "_note_uncounted", v242_note_uncounted):
            self.engine.set_mode("auto", "owner")
            self._count("lodger", "home")
            self.engine.unenroll("lodger-phone")
        with self.sessions() as session:
            self.assertEqual(session.get(db.AppMeta, alarm._MISSING_ARMED_NOTICE_KEY).value, replaced_id)
            self.assertEqual(json.loads(session.get(db.AppMeta, alarm._MISSING_ARMED_MEMBERS_KEY).value)[0], replaced_id)
        self.engine.set_mode("armed", "owner")
        self.assertEqual(self._pending(), [])

        # Upgrade compatibility: a bare hex notice ID written by v2.4.2 (without _MISSING_ARMED_MEMBERS_KEY),
        # including hex or all-digit IDs and stale leftover rows, never breaks evaluations and migrates cleanly.
        self._both_home()
        self._count("lodger", "home")
        self.notifier.offline = True
        self.engine.withdraw_presence("lodger-phone", "lodger")
        self.engine.set_mode("armed", "owner")
        legacy_id = "deadbeef01234567"
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._NOTICE_KEYS[alarm.PUSH_MEMBER_MISSING], value=legacy_id))
            session.merge(db.AppMeta(key=alarm._MISSING_ARMED_NOTICE_KEY, value=legacy_id))
            session.merge(db.AppMeta(key=alarm._UNCOUNTED_KEY, value=json.dumps({"lodger": legacy_id})))
            session.delete(session.get(db.AppMeta, alarm._MISSING_ARMED_MEMBERS_KEY))
        self.engine.set_mode("auto", "owner")
        self.engine.unenroll("spouse-phone")
        self.engine.set_mode("armed", "owner")
        self.assertEqual(self._pending(), [MISSING])
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._MISSING_ARMED_NOTICE_KEY, value="1234567890"))
            session.delete(session.get(db.AppMeta, alarm._MISSING_ARMED_MEMBERS_KEY))
        self._count("lodger", "home")
        self.assertEqual(self._pending(), [])
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AppMeta, alarm._MISSING_ARMED_NOTICE_KEY))

        # Delivering a manual-arm missing notice also removes both stored markers.
        self._both_home()
        self._count("lodger", "home")
        self.notifier.offline = False
        self.engine.withdraw_presence("lodger-phone", "lodger")
        self.engine.set_mode("armed", "owner")
        self._assert_sent(MISSING)
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AppMeta, alarm._MISSING_ARMED_NOTICE_KEY))
            self.assertIsNone(session.get(db.AppMeta, alarm._MISSING_ARMED_MEMBERS_KEY))

        # Pruning the member_uncounted audit row while the manual-arm notice is still unsent preserves it (#736).
        self._both_home()
        self._count("lodger", "home")
        self.notifier.offline = True
        self.engine.withdraw_presence("lodger-phone", "lodger")
        self.engine.set_mode("armed", "owner")
        pruned_notice_id = self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING)
        self.assertIsNotNone(pruned_notice_id)
        with self.sessions.begin() as session:
            saved_audit_id = alarm._uncounted_audit_id(session, "lodger")
            self.assertIsNotNone(saved_audit_id)
            session.query(db.Audit).filter_by(action=alarm.AUDIT_MEMBER_UNCOUNTED, target="lodger").delete()
            self.assertIsNone(alarm._uncounted_audit_id(session, "lodger"))
        self.engine.set_mode("auto", "owner")
        self.engine.unenroll("spouse-phone")
        self.engine.set_mode("armed", "owner")
        after_id = self.engine.idle_notice(alarm.PUSH_MEMBER_MISSING)
        self.assertIsNotNone(after_id)
        with self.sessions() as session:
            self.assertEqual(
                json.loads(session.get(db.AppMeta, alarm._MISSING_ARMED_MEMBERS_KEY).value),
                [after_id, [["lodger", saved_audit_id]]],
            )


class NoticeApiTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_alarm_api.AlarmApiTests.asyncSetUp
    headers = test_alarm_api.AlarmApiTests.headers
    _hdt1 = test_alarm_api.AlarmApiTests._hdt1

    async def _rows(self, version):
        response = await self.client.get("/api/audit", headers={
            **self.headers("admin"), "X-Hestia-Contract-Version": version})
        self.assertEqual(response.status, 200, await response.text())
        return [(row["action"], row["target"], row["result"]) for row in (await response.json())["events"]]

    async def test_new_rows_are_negotiated(self):
        self.rt.audit_engine = self.engine_db
        with self.sessions.begin() as session:
            session.add_all(db.Audit(ts=1.0, actor="system", action=action, target=target) for action, target in (
                ("alarm_member_uncounted", "operator"), ("alarm_push", MISSING), ("alarm_push", BLOCKED),
                ("alarm_push", STALE), ("alarm_push", "synthetic-event")))
        self.assertEqual(await self._rows(api_contract.ALARM_MEMBERS_VERSION_LABEL), [
            ("alarm_push", "synthetic-event", None), ("alarm_push", STALE, None), ("alarm_push", BLOCKED, None),
            ("alarm_push", MISSING, None), ("alarm_member_uncounted", "operator", None)])
        self.assertEqual(await self._rows(api_contract.ALARM_ACK_ALL_VERSION_LABEL),
                         [("alarm_push", "synthetic-event", None)])

    async def test_a_token_rotation_is_not_journalled_as_a_drop(self):
        self.rt.audit_engine = self.engine_db
        device = self._hdt1()
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=test_alarm_api.SECRET)
        store.exchange("admin", "Vesta", device["token"], generation=0, presence_opt_in=True)
        self.rt.alarm_engine.status()
        self.assertEqual(await self._rows(api_contract.ALARM_MEMBERS_VERSION_LABEL), [])
        # One that comes back without presence is a drop by the phone.
        device = self._hdt1()
        store.exchange("admin", "Vesta", device["token"], generation=0)
        self.assertIn(("alarm_device_unenrolled", device["token_id"], "withdrawn"),
                      await self._rows(api_contract.ALARM_MEMBERS_VERSION_LABEL))


if __name__ == "__main__":
    unittest.main()
