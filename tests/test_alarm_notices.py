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

    def test_ending_a_hold_by_setting_auto_again_tells_that_the_alarm_is_off(self):
        self._everyone_leaves()
        self.engine.unenroll("spouse-phone")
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

    # -- Auto stayed off --------------------------------------------------------------------------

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
            (self._stale_unsent, (counted, mode("armed"), mode("disarmed"), mode("auto"),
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
        self.engine.unenroll("owner-phone")
        self.assertEqual(self._pending(), [BLOCKED, MISSING, IDLE])
        blocked = self.engine.idle_notice(BLOCKED)
        self.engine.idle_notice_sent(blocked, MISSING)  # another kind's id settles nothing
        self.engine.idle_notice_sent(blocked, BLOCKED)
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

    def test_a_phone_that_goes_quiet_while_armed_is_told_once_for_each_arming(self):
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

    def test_a_stale_report_is_no_news_if_auto_was_not_armed(self):
        for states in (("home", "home"), ("home", "away")):
            with self.subTest(states=states):
                self._both_home()
                for username, state in zip(("owner", "spouse"), states):
                    self._report(state, username)
                self.clock.advance(DAY + 1)
                self.engine.status()
                self._assert_sent()

    def test_a_new_phone_that_has_not_reported_yet_is_not_a_stale_one(self):
        self._count("owner", "away")
        self.assertTrue(self.engine.status()["effective_armed"])
        _live_token(self.sessions, "spouse-phone", "spouse", self.clock())
        self.engine.enroll("spouse-phone", "spouse")
        self.assertFalse(self.engine.status()["effective_armed"])
        self._assert_sent()

    # -- why a device left ------------------------------------------------------------------------

    def test_every_way_out_is_journalled_with_its_cause(self):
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
        self._assert_sent(MISSING)

    def test_a_journal_failure_does_not_undo_a_revocation(self):
        self._both_home()
        with mock.patch.object(store_sql, "append_audit_in_session", side_effect=RuntimeError("synthetic")), \
                self.assertLogs("hestia.alarm", level="ERROR"):
            store_sql.set_user_password("spouse", "synthetic-hash", path=self.path)
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmPresence, "spouse-phone"))
            self.assertIsNotNone(session.get(db.BudgetReceiptDeviceToken, "spouse-phone").revoked_at)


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
        # One that gives up presence is a drop.
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
            device_token.update_issued_permissions(
                session, row, frozenset(json.loads(row.issued_permissions)) - {alarm.PERMISSION_REPORT})
        self.assertIn(("alarm_device_unenrolled", device["token_id"], "revoked"),
                      await self._rows(api_contract.ALARM_MEMBERS_VERSION_LABEL))


if __name__ == "__main__":
    unittest.main()
