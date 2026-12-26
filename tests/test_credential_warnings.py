"""The warnings before a phone's presence credential reaches its hard limit (#541). Synthetic data only."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from sqlalchemy import delete

from hestia import (
    alarm, alarm_push, api_contract, authz, credential_warnings, db, push_providers, store_sql, web,
)
from hestia.budget import device_token
from tests import test_alarm_api
from tests.test_alarm import _Clock, _live_token
from tests.test_alarm_push import registration, until

DAY = 86400
LIFE = device_token.HARD_TTL
PHONE, SECOND, THIRD, FOURTH = (f"{digit * 8}-{digit * 4}-4{digit * 3}-8{digit * 3}-{digit * 12}" for digit in "abcd")
SCOPE = json.dumps([alarm.PERMISSION_REPORT])
OWN, MANAGERS = push_providers.CREDENTIAL_ENDING, push_providers.MEMBER_CREDENTIAL_ENDING


class CredentialWarningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.enterContext(mock.patch.dict(os.environ, {"HESTIA_DB": str(Path(directory.name) / "test.db")}))
        _, self.sessions = db.init_db()
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
            for username, role, permissions in (
                ("manager", "admin", (alarm.PERMISSION_VIEW, alarm.PERMISSION_REPORT, "system.manage_users")),
                ("member", "operator", (alarm.PERMISSION_VIEW, alarm.PERMISSION_REPORT)),
                ("guest", "operator", (alarm.PERMISSION_VIEW,)),  # gets alarms, and manages nothing
            ):
                session.add(db.User(username=username, password_hash="synthetic", role=role))
                session.flush()
                session.add_all(db.PermissionGrant(username=username, permission_id=name) for name in permissions)
        self.clock = _Clock()
        self.start = self.clock()
        self.audit = mock.Mock()
        self.replies = {}
        self.sent = []
        self.backoff = mock.Mock()
        self._restart()

    def _restart(self):
        self.engine = alarm.AlarmEngine(clock=self.clock)
        self.addAsyncCleanup(self.engine.shutdown)
        self.notifier = alarm_push.PushAlarmNotifier({"fcm": SimpleNamespace(send=self._send)}, self.audit,
                                                     clock=self.clock, sleep=self._sleep)

    async def _sleep(self, _seconds):
        self.backoff()

    async def _send(self, destination, alert):
        status = self.replies.get((destination.token, alert), self.replies.get(destination.token, 200))
        if status == 200:
            self.sent.append((destination.token, alert))
        return push_providers.ProviderResponse(status, revoke=status == 404)

    def _pair(self, device_id=PHONE, username="member", **fields):
        """A credential that is used often enough for only the hard limit to end it."""
        end = self.clock() + LIFE
        _live_token(self.sessions, device_id, username, self.clock(), **{
            "issued_permissions": SCOPE, "expires_at": end, "hard_expires_at": end, **fields})
        self.engine.enroll(device_id, username)

    def _change(self, device_id=PHONE, **fields):
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceiptDeviceToken, device_id)
            for name, value in fields.items():
                setattr(row, name, value)

    @staticmethod
    def _register(username, token, install=PHONE):
        alarm_push.register_token(username, registration(token, install=install))

    def _stored(self):
        with self.sessions() as session:
            return json.loads(session.get(db.AppMeta, credential_warnings._KEY).value)

    async def _left(self, seconds, *, report=True):
        """Go to the moment with this much left of a credential from the start, and let the worker pass."""
        self.clock.value = self.start + LIFE - seconds
        if report:
            with self.sessions() as session:
                rows = [(r.device_id, r.username) for r in session.query(db.AlarmPresence).all()]
            for device_id, username in rows:
                with self.sessions() as session:
                    token = session.get(db.BudgetReceiptDeviceToken, device_id)
                    live = token is not None and alarm.device_token_live(token, self.clock())
                if live:
                    self.engine.report_presence(device_id, username, "home")
        await self._pass()

    async def _pass(self):
        await self.notifier._send_warnings(self.engine, self.notifier.providers)

    async def test_both_stages_are_told_once_to_the_member_also_across_restarts(self):
        self._pair()
        self._register("member", "first")
        self._register("member", "second", SECOND)
        self._register("manager", "manager-phone", THIRD)
        expected = []
        for seconds, due in ((21 * DAY + 1, False), (21 * DAY, True), (3 * DAY + 1, False), (3 * DAY, True),
                             (0, False), (-DAY, False)):
            with self.subTest(left=seconds):
                await self._left(seconds)
                if due:
                    expected += [("first", OWN), ("second", OWN)]
                self.assertCountEqual(self.sent, expected)  # the phones are told at the same time
                self._restart()
                await self._pass()
                self.assertCountEqual(self.sent, expected)
        self.assertEqual(self.audit.call_args_list, [mock.call("credential_ending", sent=2, failed=0, revoked=0)] * 2)

    async def test_a_late_first_warning_is_sent_once_for_the_stage_that_is_true(self):
        self._pair()
        self._register("member", "first")
        for seconds, stage in ((10 * DAY, 21), (2 * DAY, 3), (DAY, 3), (2 * 3600, 3)):
            with self.subTest(left=seconds):
                with self.sessions.begin() as session:  # as if the server had been off until now
                    session.execute(delete(db.AppMeta).where(db.AppMeta.key == credential_warnings._KEY))
                self.sent.clear()
                for _ in range(2):
                    await self._left(seconds)
                self.assertEqual(self.sent, [("first", OWN)])
                self.assertEqual(self._stored(), {PHONE: {"told": [stage], "progress": None}})

    def test_the_texts_name_no_period_and_ask_to_sign_in_then_unpair_then_pair(self):
        for alert in (OWN, MANAGERS):
            self.assertNotRegex(alert.body, r"\d|hour|day|week|month")
            self.assertRegex(alert.body, "ends soon.*[Ss]ign in again.* now, then unpair.* and pair it again")
        self.assertIn("Hestia's alarm page shows which phone it is.", OWN.body)

    async def test_a_clock_that_steps_back_prunes_told_and_warns_again_when_due(self):
        self._pair()
        self._register("member", "first")
        await self._left(20 * DAY)
        self.assertEqual(self.sent, [("first", OWN)])
        await self._left(60 * DAY)
        self.assertEqual(self._stored()[PHONE]["told"], [])
        await self._left(20 * DAY)
        self.assertEqual(self.sent, [("first", OWN), ("first", OWN)])

    async def test_a_clock_that_jumps_ahead_and_back_does_not_cost_any_stage(self):
        self._pair()
        self._register("member", "first")
        for seconds, count in ((DAY, 1), (60 * DAY, 1), (20 * DAY, 2), (DAY, 3)):
            await self._left(seconds)
            self.assertEqual(self.sent, [("first", OWN)] * count)

    async def test_silent_phone_warns_managers_if_untold_and_skips_if_managers_were_told(self):
        self._pair()
        self._register("member", "first")
        self._register("manager", "manager-phone", THIRD)
        # Silent and managers were never told auto_stale -> warning goes straight to managers.
        await self._left(20 * DAY, report=False)
        self.assertEqual(self.sent, [("manager-phone", MANAGERS)])
        self.sent.clear()
        # Simulate auto_stale already delivered to at least one manager -> last stage is skipped while silent.
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"member": "stale-1"}, None])))
            session.merge(db.AppMeta(key=alarm._STALE_REACHED_KEY, value=json.dumps(["stale-1"])))
        await self._left(2 * DAY, report=False)
        self.assertEqual(self.sent, [])
        # Once the phone reports again, the member gets the warning.
        self.engine.report_presence(PHONE, "member", "home")
        await self._pass()
        self.assertEqual(self.sent, [("first", OWN)])

    async def test_silent_phone_is_not_suppressed_when_auto_stale_reached_nobody(self):
        self._pair()
        self._register("member", "first")
        # Queue an auto_stale notice with no manager phones reachable, then settle it via idle_notice_sent(reached=False).
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._NOTICE_KEYS[alarm.PUSH_AUTO_STALE], value="stale-0"))
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"member": "stale-0"}, None])))
        self.engine.idle_notice_sent("stale-0", alarm.PUSH_AUTO_STALE, reached=False)
        # Because nobody received auto_stale, the silent-phone warning still goes out (to member fallback here).
        await self._left(20 * DAY, report=False)
        self.assertEqual(self.sent, [("first", OWN)])
        # Now simulate a real delivery reaching a manager phone, and verify _STALE_REACHED_KEY prunes cleanly.
        self.sent.clear()
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._NOTICE_KEYS[alarm.PUSH_AUTO_STALE], value="stale-2"))
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"member": "stale-2"}, None])))
        self.engine.idle_notice_sent("stale-2", alarm.PUSH_AUTO_STALE, reached=True)
        with self.sessions() as session:
            self.assertEqual(json.loads(session.get(db.AppMeta, alarm._STALE_REACHED_KEY).value), ["stale-2"])
        await self._left(2 * DAY, report=False)
        self.assertEqual(self.sent, [])
        # When _STALE_NOTED_KEY omits the member or matches the dropped notice, _managers_told_silent is False.
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"other": "stale-x"}, None])))
        self.assertEqual(self.engine.credential_warnings()[0].force_managers, True)
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"member": "stale-2"}, "stale-2"])))
        self.assertEqual(self.engine.credential_warnings()[0].force_managers, True)
        # When stale-2 is no longer live and another auto_stale notice finishes, stale-2 is pruned.
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._NOTICE_KEYS[alarm.PUSH_AUTO_STALE], value="stale-3"))
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{}, None])))
        self.engine.idle_notice_sent("stale-3", alarm.PUSH_AUTO_STALE, reached=True)
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AppMeta, alarm._STALE_REACHED_KEY))

    async def test_silent_phone_falls_back_to_member_when_no_manager_has_push(self):
        self._pair()
        self._register("member", "first")
        await self._left(20 * DAY, report=False)
        self.assertEqual(self.sent, [("first", OWN)])

    async def test_force_managers_uses_separate_retry_state_from_member_without_restart(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._pair()
        self._register("member", "first")
        self._register("manager", "mgr-1", THIRD)
        self._register("manager", "mgr-2", FOURTH)
        self.replies["mgr-2"] = 403
        # Partial force_managers failure reaches mgr-1 and puts the manager retry state into 24h backoff.
        for hours in (0, 12, 23, 25):
            await self._left(20 * DAY - hours * 3600, report=False)
        self.assertEqual(self.sent, [("mgr-1", MANAGERS)])
        self.assertIn(f"{PHONE}.managers", self.notifier._notice_tries)
        self.assertNotIn(PHONE, self.notifier._notice_tries)
        # Without restarting, the phone reports in: the member must get warned at once with clean progress state.
        self.sent.clear()
        self.replies["first"] = 403
        self.clock.advance(60)
        self.engine.report_presence(PHONE, "member", "home")
        await self._pass()
        self.assertIn(PHONE, self.notifier._notice_tries)
        self.assertEqual(len(self._stored()[PHONE]["managers_progress"][2]), 1)
        self.assertEqual(self._stored()[PHONE]["progress"][2], [])
        self.replies["first"] = 200
        self.clock.advance(300)
        await self._pass()
        self.assertEqual(self.sent, [("first", OWN)])
        self.assertEqual(self._stored()[PHONE]["told"], [21])
        self.assertEqual(len(self._stored()[PHONE]["managers_progress"][2]), 1)

    async def test_unreached_final_stage_escalates_to_managers_after_one_day(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._pair()
        self._register("member", "first")
        self._register("manager", "manager-phone", THIRD)
        self.replies["first"] = 403
        # First try at 3 days left fails; before 24h managers are not told.
        await self._left(3 * DAY)
        await self._left(3 * DAY - 23 * 3600)
        self.assertEqual(self.sent, [])
        # After 24h with member still failing (also across restart), managers are told too,
        # without marking the stage as told to the member.
        self._restart()
        await self._left(3 * DAY - 25 * 3600)
        self.assertEqual(self.sent, [("manager-phone", MANAGERS)])
        self.assertEqual(self._stored()[PHONE]["told"], [])
        self.assertEqual(self._stored()[PHONE]["managers_told"], [3])
        # Once the member's phone works again, it still receives the warning (and managers are not spammed again).
        self.sent.clear()
        self.replies.clear()
        self.clock.advance(25 * 3600)
        self.engine.report_presence(PHONE, "member", "home")
        await self._pass()
        self.assertEqual(self.sent, [("first", OWN)])
        self.assertEqual(self._stored()[PHONE]["told"], [3])
        self.assertEqual(self._stored()[PHONE]["managers_told"], [3])

    async def test_manager_and_member_progress_are_separate_across_restart(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._pair()
        self._register("member", "first")
        self._register("manager", "mgr-1", THIRD)
        self._register("manager", "mgr-2", FOURTH)
        self.replies["first"] = 403
        self.replies["mgr-2"] = 403
        await self._left(3 * DAY)
        # First escalation reaches mgr-1 only; mgr-2 fails. Member progress stays separate.
        await self._left(3 * DAY - 25 * 3600)
        self.assertEqual(self.sent, [("mgr-1", MANAGERS)])
        entry = self._stored()[PHONE]
        self.assertEqual(entry["progress"][2], [])
        self.assertEqual(len(entry["managers_progress"][2]), 1)
        # After restart, only mgr-2 is retried (mgr-1 is spared) before the daily wait elapses.
        self.sent.clear()
        self.replies["mgr-2"] = 200
        self._restart()
        await self._left(3 * DAY - 25 * 3600 - 300)
        self.assertEqual(self.sent, [("mgr-2", MANAGERS)])
        entry = self._stored()[PHONE]
        self.assertEqual(entry["managers_told"], [3])
        self.assertNotIn("managers_progress", entry)
        self.assertEqual(entry["told"], [])
        self.assertIsNotNone(entry["progress"])
        # Clock jump back past 3 days prunes managers_told and stale managers_progress as well.
        self.clock.advance(-60 * DAY)
        warning_list = self.engine.credential_warnings()
        self.assertEqual(warning_list, [])
        self.assertNotIn("managers_told", self._stored()[PHONE])

    async def test_unreached_final_stage_keeps_escalating_if_manager_send_fails_too(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._pair()
        self._register("member", "first")
        self._register("manager", "manager-phone", THIRD)
        self.replies["first"] = 403
        self.replies["manager-phone"] = 403
        await self._left(3 * DAY)
        await self._left(3 * DAY - 25 * 3600)
        self.assertEqual(self.sent, [])
        self.replies["manager-phone"] = 200
        self.clock.advance(25 * 3600)
        self.engine.report_presence(PHONE, "member", "home")
        await self._pass()
        self.assertEqual(self.sent, [("manager-phone", MANAGERS)])

    async def test_unreached_final_stage_spares_managers_if_member_recovers_on_retry(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._pair()
        self._register("member", "first")
        self._register("manager", "manager-phone", THIRD)
        self.replies["first"] = 403
        await self._left(3 * DAY)
        self.replies.clear()
        await self._left(3 * DAY - 25 * 3600)
        self.assertEqual(self.sent, [("first", OWN)])

    async def test_sliding_limit_earlier_than_hard_limit_drives_warning(self):
        self._pair()
        self._register("member", "first")
        self.clock.value = self.start + 5 * DAY
        self._change(expires_at=self.start + 20 * DAY, hard_expires_at=self.start + LIFE)
        self.engine.report_presence(PHONE, "member", "home")
        await self._pass()
        self.assertEqual(self.sent, [("first", OWN)])
        self.assertEqual(self._stored()[PHONE]["told"], [21])

    async def test_idle_notice_sent_is_idempotent_and_pruning_clears_stale_progress(self):
        self._pair()
        self.clock.value = self.start + LIFE - 2 * DAY
        self.engine.report_presence(PHONE, "member", "home")
        warning, = self.engine.credential_warnings()
        warning.store_notice_progress("", warning.notice, self.clock(), [])
        warning.idle_notice_sent(warning.notice, "")
        warning.idle_notice_sent(warning.notice, "")
        self.assertEqual(self._stored()[PHONE]["told"], [3])
        # Put a stale progress entry for stage 3, then jump clock back to 60 days left.
        warning.store_notice_progress("", f"{PHONE}:3", self.clock(), [])
        self.clock.value = self.start + LIFE - 60 * DAY
        self.assertEqual(self.engine.credential_warnings(), [])
        self.assertEqual(self._stored()[PHONE], {"told": [], "progress": None})

    async def test_incomplete_progress_is_pruned_when_end_moves_out_and_kept_while_stage_is_due(self):
        self._pair()
        self._register("member", "p1")
        self._register("member", "p2", SECOND)
        self.replies["p2"] = 403
        # Partial delivery leaves told=[] and progress set for stage 21.
        await self._left(20 * DAY)
        self.assertEqual(self.sent, [("p1", OWN)])
        self.assertEqual(self._stored()[PHONE]["told"], [])
        self.assertIsNotNone(self._stored()[PHONE]["progress"])
        # Moving out to 60d left (e.g. renewal or clock rollback) prunes stale progress even though told is still [].
        self.sent.clear()
        self.clock.value = self.start + LIFE - 60 * DAY
        self._restart()
        self.assertEqual(self.engine.credential_warnings(), [])
        self.assertIsNone(self._stored()[PHONE]["progress"])
        # When stage 21 genuinely arrives again, p1 receives the new cycle's warning.
        self.replies.clear()
        await self._left(20 * DAY)
        self.assertEqual(sorted(self.sent), [("p1", OWN), ("p2", OWN)])
        # Stale managers_progress is pruned when moving out, while due member progress is preserved when only
        # managers_told is pruned.
        # Calling idle_notice for managers returns None once managers_told already records the stage.
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=credential_warnings._KEY, value=json.dumps({
                PHONE: {
                    "told": [],
                    "progress": [f"{PHONE}:21", self.clock(), ["p1-hash"]],
                    "managers_told": [21, 3],
                    "managers_progress": [f"{PHONE}:3", self.clock(), []],
                },
            })))
        self.clock.value = self.start + LIFE - 15 * DAY
        self.engine.credential_warnings()
        entry = self._stored()[PHONE]
        self.assertEqual(entry["told"], [])
        self.assertEqual(entry["managers_told"], [21])
        self.assertNotIn("managers_progress", entry)
        self.assertEqual(entry["progress"][0], f"{PHONE}:21")
        with self.sessions() as session:
            mgr_warning = credential_warnings.CredentialWarning(self.engine, PHONE, "member", 21, to_managers=True)
            self.assertIsNone(mgr_warning.idle_notice("", session))
        # If another writer dropped the stored entry before due() prunes it, due() leaves it absent.
        self.clock.value = self.start + LIFE - 60 * DAY
        orig_stored = credential_warnings._stored
        calls = 0

        def race_stored(session):
            nonlocal calls
            calls += 1
            return orig_stored(session) if calls == 1 else {}

        with mock.patch.object(credential_warnings, "_stored", side_effect=race_stored):
            self.assertEqual(self.engine.credential_warnings(), [])
        self.assertEqual(self._stored(), {})

    async def test_a_warning_that_is_no_longer_true_is_not_sent_and_not_counted_as_told(self):
        self._pair()
        self._register("member", "first")
        self.replies["first"] = 503
        self.backoff.side_effect = lambda: setattr(self.clock, "value", self.start)
        await self._left(20 * DAY)
        self.backoff.assert_called_once()
        self.replies.clear()
        await self._left(20 * DAY)
        self.assertEqual(self.sent, [("first", OWN)])
        self.replies["first"] = 503
        self.backoff.side_effect = lambda: self._change(revoked_at=self.clock())
        await self._left(2 * DAY)
        self.replies.clear()
        await self._pass()
        self.assertEqual(len(self.sent), 1)

    async def test_only_a_credential_that_can_report_is_warned_of(self):
        self._register("member", "first")

        def disable():
            with self.sessions.begin() as session:
                session.get(db.User, "member").disabled = True

        for name, spoil in (
            ("revoked", lambda: self._change(revoked_at=self.clock())),
            ("without presence", lambda: self._change(issued_permissions='["budget.view"]')),
            ("from before stored scopes", lambda: self._change(issued_permissions=None)),
            ("expired from disuse", lambda: self._change(expires_at=self.start + 1)),
            ("not enrolled", lambda: self.engine.unenroll(PHONE)),
            ("disabled account", disable),
        ):
            with self.subTest(name):
                self.clock.value = self.start
                self._pair(revoked_at=None)
                self.clock.value = self.start + LIFE - DAY
                self.assertEqual([warning.days for warning in self.engine.credential_warnings()], [3])
                spoil()
                await self._pass()
                self.assertEqual(self.sent, [])

    async def test_a_newer_credential_on_the_same_phone_ends_the_warning(self):
        self._pair()
        self._register("member", "first")
        self.clock.advance(100 * DAY)
        self._pair(SECOND)
        self.clock.value = self.start + LIFE - 20 * DAY
        self.engine.report_presence(SECOND, "member", "home")
        await self._pass()
        self.assertEqual(self.sent, [])
        self._change(SECOND, revoked_at=self.clock())
        self.engine.report_presence(PHONE, "member", "home")
        await self._pass()
        self.assertEqual(self.sent, [("first", OWN)])

    async def test_several_phones_are_warned_of_one_by_one(self):
        self._pair()
        self._register("member", "first")
        self.clock.advance(DAY)
        self._pair(SECOND, device_name="another")
        self._pair(THIRD)  # the same name as the first phone, which still reports
        self.clock.advance(DAY)
        self.engine.report_presence(PHONE, "member", "home")
        for seconds, count in ((21 * DAY, 1), (20 * DAY, 3), (3 * DAY, 4), (2 * DAY, 6)):
            await self._left(seconds)
            self.assertEqual(len(self.sent), count)

    async def test_the_managers_are_told_if_the_member_gets_no_alerts(self):
        self._pair()
        self._register("guest", "guest-phone")
        await self._left(21 * DAY)
        self.audit.assert_not_called()  # nobody to tell yet
        self._register("manager", "manager-phone", THIRD)
        await self._pass()
        self._register("member", "first")
        await self._pass()
        await self._left(3 * DAY)
        self.assertEqual(self.sent, [("manager-phone", MANAGERS), ("first", OWN), ("first", OWN)])

    async def test_the_managers_are_told_if_the_only_phone_is_rejected(self):
        self._pair()
        self._register("member", "first")
        self._register("manager", "manager-phone", THIRD)
        self._register("guest", "guest-phone")
        self.replies["first"] = 404
        await self._left(21 * DAY)
        self.assertEqual(self.sent, [])
        await self._pass()
        self.assertEqual(self.sent, [("manager-phone", MANAGERS)])

    async def _fails_for_25_hours(self, token):
        """The phone is tried like any other for a day, and then only once a day."""
        self.replies[token] = 403
        for hours in (0, 12, 23, 25):
            await self._left(20 * DAY - hours * 3600)
        self.assertEqual(self.sent, [])
        self.replies.clear()

    async def test_whoever_is_told_instead_does_not_inherit_how_long_a_phone_has_failed(self):
        def the_member_leaves():
            alarm_push.unregister_install("member", PHONE)

        def a_member_joins():
            self._register("member", "first")

        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        for failing, change, told in (("first", the_member_leaves, ("manager-phone", MANAGERS)),
                                      ("manager-phone", a_member_joins, ("first", OWN))):
            for restart in (False, True):
                with self.subTest(failing=failing, restart=restart):
                    self.clock.value = self.start
                    self.sent.clear()
                    with self.sessions.begin() as session:
                        session.execute(delete(db.AppMeta).where(db.AppMeta.key == credential_warnings._KEY))
                        session.execute(delete(db.PushToken))
                    self._restart()
                    self._pair()
                    self._register("manager", "manager-phone", THIRD)
                    if failing == "first":
                        self._register("member", "first")
                    await self._fails_for_25_hours(failing)
                    change()
                    if restart:
                        self._restart()
                    self.replies[told[0]] = 403  # the first try fails, and the next reminder tries again
                    await self._pass()
                    self.replies.clear()
                    self.clock.advance(300)
                    await self._pass()
                    self.assertEqual(self.sent, [told])
                    field = "managers_told" if told[1] == MANAGERS else "told"
                    self.assertEqual(self._stored()[PHONE][field], [21])

    async def test_the_managers_get_the_warning_at_once_when_the_failing_phone_is_gone(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._pair()
        self._register("member", "first")
        self._register("manager", "manager-phone", THIRD)
        await self._fails_for_25_hours("first")
        alarm_push.unregister_install("member", PHONE)
        await self._pass()
        self.assertEqual(self.sent, [("manager-phone", MANAGERS)])

    async def test_a_phone_that_has_the_warning_is_spared_when_the_recipients_change_twice(self):
        self._pair()
        self._register("manager", "manager-phone", THIRD)
        self._register("manager", "second", SECOND)
        self.replies.update(first=403, second=403)
        await self._left(20 * DAY)
        self._register("member", "first")
        await self._pass()
        alarm_push.unregister_install("member", PHONE)
        self.replies.clear()
        await self._pass()
        self.assertEqual(self.sent, [("manager-phone", MANAGERS), ("second", MANAGERS)])

    async def test_a_retry_spares_the_phone_that_has_the_warning(self):
        self._pair()
        self._register("member", "first")
        self._register("member", "second", SECOND)
        self.replies["second"] = 403
        await self._left(20 * DAY)
        self._restart()
        await self._pass()
        self.assertEqual(self.sent, [("first", OWN)])
        self.replies.clear()
        for _ in range(2):
            await self._pass()
        self.assertEqual(self.sent, [("first", OWN), ("second", OWN)])

    async def test_a_failing_database_does_not_repeat_a_warning(self):
        self._pair()
        self._register("member", "first")
        broken = {"side_effect": OSError("synthetic")}
        warning = credential_warnings.CredentialWarning
        for seconds, count in ((20 * DAY, 1), (2 * DAY, 2)):
            with self.subTest(left=seconds), mock.patch.object(warning, "store_notice_progress", **broken), \
                    self.assertLogs(alarm_push.log, "WARNING"):
                if count == 2:  # what was told can't be stored either, at first
                    with mock.patch.object(warning, "idle_notice_sent", **broken):
                        await self._left(seconds)
                        await self._pass()
                    self.assertEqual(len(self.engine.credential_warnings()), 1)
                await self._left(seconds)
                self.assertEqual(self.sent, [("first", OWN)] * count)
                self.assertEqual(self.engine.credential_warnings(), [])
        self._restart()
        await self._pass()
        self.assertEqual(len(self.sent), 2)

    def test_the_check_for_a_phone_opens_no_other_session_and_reads_only_the_phones_of_the_member(self):
        self._pair()
        self._pair(THIRD, "manager")
        self.clock.value = self.start + LIFE - 20 * DAY
        warning, _of_the_manager = self.engine.credential_warnings()
        read, issued_mask = [], credential_warnings._issued_mask

        def wanted():
            with store_sql.authorization_snapshot() as session:
                return alarm_push._idle_notice_wanted(warning, warning.notice, PHONE, session)

        with mock.patch.object(self.engine, "_factory", side_effect=AssertionError("another session")), \
                mock.patch.object(credential_warnings, "_issued_mask",
                                  lambda token: read.append(token.id) or issued_mask(token)):
            self.assertTrue(wanted())
        self.assertEqual(read, [PHONE])
        self._pair(SECOND)  # the same phone, paired again
        self.assertFalse(wanted())
        self._change(SECOND, revoked_at=self.clock())
        self.assertTrue(wanted())
        self._change(revoked_at=self.clock())
        self.assertFalse(wanted())

    async def test_a_notice_does_not_wait_for_all_warnings(self):
        self._pair()
        self._pair(SECOND, "manager")
        self._register("member", "first")
        self._register("manager", "manager-phone", THIRD)
        self.replies["first"] = 503

        def come_up():
            self.replies.clear()
            with self.sessions.begin() as session:
                session.merge(db.AppMeta(key=alarm._NOTICE_KEYS["auto_idle"], value="synthetic-notice"))
            self.notifier._idle.set()

        self.backoff.side_effect = come_up
        await self._left(20 * DAY)
        self.assertEqual(self.sent, [("first", OWN), ("manager-phone", push_providers.AUTO_IDLE),
                                     ("manager-phone", OWN)])
        self.assertFalse(self.notifier._idle.is_set())

    async def test_a_failure_stops_no_other_warning(self):
        self._pair()
        self._pair(SECOND, "manager")
        self._register("member", "first")
        self._register("manager", "manager-phone", THIRD)
        with mock.patch.object(credential_warnings.CredentialWarning, "notice_progress",
                               side_effect=[OSError("synthetic"), None]), self.assertLogs(alarm_push.log, "ERROR"):
            await self._left(20 * DAY)
        self.assertEqual(self.sent, [("manager-phone", OWN)])
        self.assertEqual(self.audit.call_args_list[0], mock.call("credential_ending", dispatch_errors=1))
        await self._pass()
        self.assertEqual(self.sent[1:], [("first", OWN)])

    async def test_nothing_is_remembered_of_a_phone_that_is_gone(self):
        self._pair()
        self._pair(SECOND, "manager")
        self._register("member", "first")
        self._register("manager", "manager-phone", THIRD)
        self.replies["first"] = 403
        notices = {kind: alarm_push._NoticeTry("synthetic-notice") for kind in alarm._NOTICE_KEYS}
        self.notifier._notice_tries.update(notices)
        self.notifier._notice_errors.update(notices)
        with mock.patch.object(credential_warnings.CredentialWarning, "notice_progress",
                               side_effect=[None, OSError("synthetic")]), self.assertLogs(alarm_push.log, "ERROR"):
            await self._left(20 * DAY)
        self.assertEqual(self.notifier._notice_tries.keys(), {*notices, PHONE})
        self.assertEqual(self.notifier._notice_errors, {*notices, SECOND})
        self.engine.unenroll(PHONE)
        self.engine.unenroll(SECOND)
        await self._pass()
        self.assertEqual(self.notifier._notice_tries, notices)  # those of the engine stay
        self.assertEqual(self.notifier._notice_errors, set(notices))

    async def test_the_worker_survives_a_failure_and_no_evaluation_depends_on_it(self):
        self._pair()
        self._register("member", "first")
        self.clock.value = self.start + LIFE - DAY
        self.engine.report_presence(PHONE, "member", "home")
        worker = asyncio.create_task(self.notifier.run_idle(self.engine, self.notifier.providers))
        with mock.patch.object(credential_warnings, "due", side_effect=OSError("synthetic")), \
                self.assertLogs(alarm_push.log, "ERROR") as logs:
            self.assertFalse(self.engine.status()["effective_armed"])
            self.notifier.notify_auto_idle()
            await until(lambda: self.audit.called)
        self.assertNotIn("synthetic", logs.output[0])
        self.notifier.notify_auto_idle()
        await until(lambda: not self.engine.credential_warnings())
        self.assertEqual(self.sent, [("first", OWN)])
        worker.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await worker

    async def test_what_was_told_is_forgotten_with_the_enrollment(self):
        self._pair()
        self._pair(SECOND, "manager")
        self._register("member", "first")
        self._register("manager", "manager-phone", THIRD)
        await self._left(20 * DAY)
        self.engine.unenroll(PHONE)
        await self._left(2 * DAY)
        self.assertEqual(self._stored(), {SECOND: {"told": [21, 3], "progress": None}})


    def _add_second_manager(self):
        with self.sessions.begin() as session:
            session.add(db.User(username="manager2", password_hash="synthetic", role="admin"))
            session.flush()
            session.add_all(
                db.PermissionGrant(username="manager2", permission_id=name)
                for name in (alarm.PERMISSION_VIEW, alarm.PERMISSION_REPORT, "system.manage_users")
            )

    async def test_auto_stale_partial_delivery_to_two_managers_suppresses_force_managers(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._add_second_manager()
        self._pair()
        self._register("member", "first")
        self._register("manager", "mgr-1", THIRD)
        self._register("manager2", "mgr-2", FOURTH)
        self.replies["mgr-2"] = 403
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._NOTICE_KEYS[alarm.PUSH_AUTO_STALE], value="stale-partial"))
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"member": "stale-partial"}, None])))
        self.clock.value = self.start + LIFE - 20 * DAY
        delivered = await self.notifier._try_notice(
            self.engine, push_providers.AUTO_STALE, self.notifier.providers, "stale-partial",
        )
        self.assertFalse(delivered)
        self.assertEqual(self.sent, [("mgr-1", push_providers.AUTO_STALE)])
        with self.sessions() as session:
            saved_progress = session.get(db.AppMeta, alarm._PROGRESS_KEYS[alarm.PUSH_AUTO_STALE]).value
        # Even before manager2 receives auto_stale, manager1 has already been reached so the warning is suppressed,
        # including when auto_stale is re-queued with a suffix ("stale-partial.1") sharing the same notice base.
        self.assertEqual(self.engine.credential_warnings(), [])
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"member": "stale-partial.1"}, None])))
        self.assertEqual(self.engine.credential_warnings(), [])
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"member": "stale-partial"}, None])))
        # An unrelated progress notice or empty reached list still leaves force_managers True.
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(
                key=alarm._PROGRESS_KEYS[alarm.PUSH_AUTO_STALE], value=json.dumps(["other", self.clock(), ["x"]]),
            ))
        self.assertTrue(self.engine.credential_warnings()[0].force_managers)
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(
                key=alarm._PROGRESS_KEYS[alarm.PUSH_AUTO_STALE], value=json.dumps(["stale-partial", self.clock(), []]),
            ))
        self.assertTrue(self.engine.credential_warnings()[0].force_managers)
        # Restore real progress, recover manager2, and confirm only manager2 receives the retry.
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._PROGRESS_KEYS[alarm.PUSH_AUTO_STALE], value=saved_progress))
        self.sent.clear()
        self.replies["mgr-2"] = 200
        self.clock.advance(60)
        delivered = await self.notifier._try_notice(
            self.engine, push_providers.AUTO_STALE, self.notifier.providers, "stale-partial",
        )
        self.assertTrue(delivered)
        self.assertEqual(self.sent, [("mgr-2", push_providers.AUTO_STALE)])
        with self.sessions() as session:
            self.assertEqual(json.loads(session.get(db.AppMeta, alarm._STALE_REACHED_KEY).value), ["stale-partial"])

    async def test_two_distinct_managers_force_managers_partial_retry_across_restart(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._add_second_manager()
        self._pair()
        self._register("member", "first")
        self._register("manager", "mgr-1", THIRD)
        self._register("manager2", "mgr-2", FOURTH)
        self.replies["mgr-2"] = 403
        await self._left(20 * DAY, report=False)
        self.assertEqual(self.sent, [("mgr-1", MANAGERS)])
        self.sent.clear()
        self._restart()
        self.replies["mgr-2"] = 200
        self.clock.advance(60)
        await self._pass()
        self.assertEqual(self.sent, [("mgr-2", MANAGERS)])
        self.assertEqual(self._stored()[PHONE]["managers_told"], [21])

    async def test_stage3_two_phones_partial_reach_does_not_escalate_to_managers(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._pair()
        self._register("member", "first", PHONE)
        self._register("member", "second", SECOND)
        self._register("manager", "mgr-1", THIRD)
        self.replies["second"] = 403
        await self._left(3 * DAY)
        await self._left(3 * DAY - 25 * 3600)
        self.assertEqual(self.sent, [("first", OWN)])
        self.assertEqual(self._stored()[PHONE].get("managers_told"), None)

    async def test_unreached_final_stage_restart_mid_countdown_keeps_24h_timer(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._pair()
        self._register("member", "first")
        self._register("manager", "mgr-1", THIRD)
        self.replies["first"] = 403
        await self._left(3 * DAY)
        self.clock.advance(12 * 3600)
        self._restart()
        await self._pass()
        self.assertEqual(self.sent, [])
        await self._left(3 * DAY - 23 * 3600)
        self.assertEqual(self.sent, [])
        await self._left(3 * DAY - 25 * 3600)
        self.assertEqual(self.sent, [("mgr-1", MANAGERS)])
        self.assertEqual(self._stored()[PHONE]["managers_told"], [3])

    async def test_manager_delivery_continues_after_phone_reports_until_member_is_reached(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._add_second_manager()
        self._pair()
        self._register("member", "first")
        self._register("manager", "mgr-1", THIRD)
        self._register("manager2", "mgr-2", FOURTH)
        self.replies["mgr-2"] = 503
        await self._left(20 * DAY, report=False)
        self.assertEqual(self.sent, [("mgr-1", MANAGERS)])
        self.sent.clear()

        # The phone reports again, while the member's own alert fails: mgr-2 is still retried and mgr-1 is spared.
        self.replies["first"] = 503
        self.replies["mgr-2"] = 200
        self.engine.report_presence(PHONE, "member", "home")
        self.clock.advance(60)
        await self._pass()
        self.assertEqual(self.sent, [("mgr-2", MANAGERS)])
        self.assertEqual(self._stored()[PHONE]["managers_told"], [21])

        # If the member is reached on at least one own phone when reporting resumes, unfinished manager retries stop.
        self.sent.clear()
        self._register("member", "second", SECOND)
        self.replies["first"] = 200
        self.replies["second"] = 503
        self.replies["mgr-2"] = 503
        await self._left(2 * DAY, report=False)
        self.assertEqual(self.sent, [("mgr-1", MANAGERS)])
        self.sent.clear()
        self.replies["mgr-2"] = 200
        self.engine.report_presence(PHONE, "member", "home")
        self.clock.advance(60)
        await self._pass()
        self.assertEqual(self.sent, [("first", OWN)])
        self.assertNotIn(3, self._stored()[PHONE].get("managers_told", ()))
        # Once the member's second phone succeeds, the member stage is marked told.
        self.sent.clear()
        self.replies["second"] = 200
        self.clock.advance(60)
        await self._pass()
        self.assertEqual(self.sent, [("second", OWN)])
        self.assertEqual(self._stored()[PHONE]["told"], [3])

    async def test_dropped_auto_stale_spares_reached_manager_and_warns_unreached_manager(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._add_second_manager()
        self._pair()
        self._register("manager", "mgr-1", THIRD)
        self._register("manager2", "mgr-2", FOURTH)
        self.replies["mgr-2"] = 503
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._NOTICE_KEYS[alarm.PUSH_AUTO_STALE], value="stale-drop"))
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"member": "stale-drop"}, None])))
        self.clock.value = self.start + LIFE - 20 * DAY
        self.assertFalse(await self.notifier._try_notice(
            self.engine, push_providers.AUTO_STALE, self.notifier.providers, "stale-drop",
        ))
        self.assertEqual(self.sent, [("mgr-1", push_providers.AUTO_STALE)])
        with self.sessions() as session:
            saved_progress = session.get(db.AppMeta, alarm._PROGRESS_KEYS[alarm.PUSH_AUTO_STALE]).value
        # Drop the unsent auto_stale notice before mgr-2 receives it.
        with self.sessions.begin() as session:
            session.delete(session.get(db.AppMeta, alarm._NOTICE_KEYS[alarm.PUSH_AUTO_STALE]))
            session.merge(
                db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"member": "stale-drop"}, "stale-drop"]))
            )
            # Check _stale_reached_phones edge branches: other user, missing stale row, missing progress row, unrelated base, and newer phone.
            self.assertEqual(credential_warnings._stale_reached_phones(session, PHONE, "other"), set())
            self.assertEqual(credential_warnings._stale_reached_phones(session, SECOND, "member"), set())
            saved_stale = session.get(db.AppMeta, alarm._STALE_NOTED_KEY).value
            session.delete(session.get(db.AppMeta, alarm._STALE_NOTED_KEY))
            self.assertEqual(credential_warnings._stale_reached_phones(session, PHONE, "member"), set())
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=saved_stale))
            session.delete(session.get(db.AppMeta, alarm._PROGRESS_KEYS[alarm.PUSH_AUTO_STALE]))
            self.assertEqual(credential_warnings._stale_reached_phones(session, PHONE, "member"), set())
            session.merge(db.AppMeta(
                key=alarm._PROGRESS_KEYS[alarm.PUSH_AUTO_STALE], value=json.dumps(["other", self.clock(), ["x"]]),
            ))
            self.assertEqual(credential_warnings._stale_reached_phones(session, PHONE, "member"), set())
            session.merge(db.AppMeta(key=alarm._PROGRESS_KEYS[alarm.PUSH_AUTO_STALE], value=saved_progress))
        self.sent.clear()
        self.replies["mgr-2"] = 200
        await self._pass()
        self.assertEqual(self.sent, [("mgr-2", MANAGERS)])
        self.assertEqual(self._stored()[PHONE]["managers_told"], [21])

    async def test_dropped_auto_stale_does_not_consume_dual_role_member_warning(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._add_second_manager()
        self._pair(PHONE, "manager")
        self._register("manager", "mgr-tablet", THIRD)
        self._register("manager2", "mgr-2", FOURTH)
        self.replies["mgr-2"] = 503
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=alarm._NOTICE_KEYS[alarm.PUSH_AUTO_STALE], value="stale-self"))
            session.merge(db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"manager": "stale-self"}, None])))
        self.clock.value = self.start + LIFE - 20 * DAY
        self.assertFalse(await self.notifier._try_notice(
            self.engine, push_providers.AUTO_STALE, self.notifier.providers, "stale-self",
        ))
        self.assertEqual(self.sent, [("mgr-tablet", push_providers.AUTO_STALE)])
        with self.sessions.begin() as session:
            session.delete(session.get(db.AppMeta, alarm._NOTICE_KEYS[alarm.PUSH_AUTO_STALE]))
            session.merge(
                db.AppMeta(key=alarm._STALE_NOTED_KEY, value=json.dumps([{"manager": "stale-self"}, "stale-self"]))
            )
        # While silent, mgr-tablet is spared and mgr-2 fails; the stale receipt is not saved as expiry progress.
        self.sent.clear()
        await self._pass()
        self.assertEqual(self.sent, [])
        self.assertNotIn("reached", self._stored()[PHONE])
        self.assertEqual(self._stored()[PHONE]["managers_progress"][2], [])
        # When the silent phone reports again, the dual-role member still receives the 21-day credential warning.
        self.engine.report_presence(PHONE, "manager", "home")
        self.clock.advance(60)
        await self._pass()
        self.assertEqual(self.sent, [("mgr-tablet", OWN)])
        self.assertEqual(self._stored()[PHONE]["told"], [21])

    async def test_silent_phone_without_manager_push_keeps_daily_retry_limit_and_in_memory_receipt(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        attempts = []

        async def track_send(destination, alert):
            attempts.append((destination.token, alert))
            return await self._send(destination, alert)

        self.notifier.providers["fcm"].send = track_send
        self._pair()
        self._register("member", "member-phone")
        self.replies["member-phone"] = 503
        self.clock.value = self.start + LIFE - 20 * DAY
        await self._pass()
        first_try_count = len(attempts)
        self.assertGreater(first_try_count, 0)
        # Two days later, one pass a minute for 10 minutes retries only on the first pass, not every pass.
        attempts.clear()
        self.clock.advance(2 * DAY)
        for _ in range(10):
            await self._pass()
            self.clock.advance(60)
        self.assertEqual(len(attempts), first_try_count)

        # If the own push succeeds while both persistence writes fail, the next scan keeps the in-memory receipt.
        self.sent.clear()
        self.replies["member-phone"] = 200
        self.clock.advance(DAY)
        with (
            mock.patch.object(
                credential_warnings.CredentialWarning, "store_notice_progress", side_effect=RuntimeError("busy"),
            ),
            mock.patch.object(
                credential_warnings.CredentialWarning, "idle_notice_sent", side_effect=RuntimeError("busy"),
            ),
            self.assertLogs("hestia.alarm_push", level="WARNING"),
        ):
            await self._pass()
        self.assertEqual(self.sent, [("member-phone", OWN)])
        self.sent.clear()
        self.clock.advance(60)
        await self._pass()
        self.assertEqual(self.sent, [])
        self.clock.advance(DAY)
        await self._pass()
        self.assertEqual(self.sent, [])
        self.assertEqual(self._stored()[PHONE]["told"], [21])

    async def test_manager_who_is_also_the_member_receives_each_stage_once(self):
        self.enterContext(mock.patch.object(alarm_push, "_monotonic", self.clock))
        self._pair(SECOND, "manager")
        self._register("manager", "mgr-phone", SECOND)
        self.replies["mgr-phone"] = 503
        # Cache an in-memory member attempt first while the phone is active.
        await self._left(20 * DAY)
        self.assertEqual(self.sent, [])
        # The phone then goes silent while a second device of the same manager/member works.
        self._register("manager", "mgr-tablet", THIRD)
        self.clock.advance(8 * DAY)
        await self._pass()
        self.assertEqual(self.sent, [("mgr-tablet", MANAGERS)])
        # Extending a silent phone before the member stage finishes also prunes the stored stage-reached record.
        with self.sessions.begin() as session:
            saved_stored = session.get(db.AppMeta, credential_warnings._KEY).value
            tok = session.get(db.BudgetReceiptDeviceToken, SECOND)
            saved_exp = tok.expires_at
            tok.expires_at = tok.hard_expires_at = self.clock() + LIFE
        self.assertEqual(self.engine.credential_warnings(), [])
        self.assertNotIn("reached", self._stored()[SECOND])
        with self.sessions.begin() as session:
            tok = session.get(db.BudgetReceiptDeviceToken, SECOND)
            tok.expires_at = tok.hard_expires_at = saved_exp
            session.merge(db.AppMeta(key=credential_warnings._KEY, value=saved_stored))
        # Now the phone reports again and recovers push: mgr-tablet is spared, only mgr-phone gets OWN.
        self.sent.clear()
        self.replies["mgr-phone"] = 200
        self.engine.report_presence(SECOND, "manager", "home")
        self.clock.advance(60)
        await self._pass()
        self.assertEqual(self.sent, [("mgr-phone", OWN)])
        self.assertNotIn("reached", self._stored()[SECOND])

        # Stage 3: when a failing manager/member registers a working device after 24h, managers are not also sent.
        self.sent.clear()
        self.start = self.clock()
        self._pair(FOURTH, "manager")
        self.engine.unenroll(SECOND)
        with self.sessions.begin() as session:
            session.execute(delete(db.PushToken))
        self._register("manager", "mgr-only-phone", FOURTH)
        self.replies["mgr-only-phone"] = 503
        await self._left(3 * DAY)
        self.clock.advance(25 * 3600)
        self._register("manager", "mgr-new-tablet", THIRD)
        await self._pass()
        self.assertEqual(self.sent, [("mgr-new-tablet", OWN)])

        # Stage 3 opposite order: member send fails, manager escalation reaches the dual-role phone, and the
        # cached member attempt does not warn that phone a second time on the next daily retry.
        self.sent.clear()
        self.replies.clear()
        self.start = self.clock()
        self.engine.unenroll(FOURTH)
        with self.sessions.begin() as session:
            session.execute(delete(db.PushToken))
        self._pair(SECOND, "manager")
        self._register("manager", "mgr-dual-phone", SECOND)
        self.replies[("mgr-dual-phone", OWN)] = 503
        await self._left(3 * DAY)
        self.assertEqual(self.sent, [])
        self.clock.advance(25 * 3600)
        await self._pass()
        self.assertEqual(self.sent, [("mgr-dual-phone", MANAGERS)])
        self.sent.clear()
        self.replies.clear()
        self.clock.advance(25 * 3600)
        await self._pass()
        self.assertEqual(self.sent, [])
        self.assertEqual(self._stored()[SECOND]["told"], [3])


class CredentialApiTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_alarm_api.AlarmApiTests.asyncSetUp
    headers = test_alarm_api.AlarmApiTests.headers
    _hdt1 = test_alarm_api.AlarmApiTests._hdt1

    async def _get(self, path, version):
        response = await self.client.get(path, headers={
            **self.headers("admin"), "X-Hestia-Contract-Version": version})
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def test_the_end_of_a_credential_is_negotiated(self):
        device = self._hdt1()
        with self.sessions() as session:
            end = session.get(db.BudgetReceiptDeviceToken, device["token_id"]).hard_expires_at
        for left, ending in ((LIFE, False), (21 * DAY - 60, True)):
            with self.subTest(left=left):
                with self.sessions.begin() as session:
                    row = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
                    row.hard_expires_at = row.expires_at = end - LIFE + left
                page = api_contract.AlarmDevicesPage.model_validate(
                    await self._get(alarm.PATH_DEVICES, api_contract.ALARM_CREDENTIAL_VERSION_LABEL))
                self.assertEqual([(row.credential_ends_at, row.credential_ending) for row in page.devices],
                                 [(end - LIFE + left, ending)])
        older, = (await self._get(alarm.PATH_DEVICES, api_contract.ALARM_MEMBERS_VERSION_LABEL))["devices"]
        self.assertFalse({"credential_ends_at", "credential_ending"} & older.keys())

    async def test_the_delivery_row_is_negotiated(self):
        self.rt.audit_engine = self.engine_db
        with self.sessions.begin() as session:
            session.add_all(db.Audit(ts=1.0, actor="system", action="alarm_push", target=target)
                            for target in ("credential_ending", "synthetic-event"))
        for version, targets in ((api_contract.ALARM_CREDENTIAL_VERSION_LABEL, ["synthetic-event", "credential_ending"]),
                                 (api_contract.ALARM_MEMBERS_VERSION_LABEL, ["synthetic-event"])):
            self.assertEqual([row["target"] for row in (await self._get("/api/audit", version))["events"]], targets)

    async def test_a_rotation_neither_moves_the_limit_nor_repeats_a_stage(self):
        device = self._hdt1()
        clock = _Clock(web._now())
        store = device_token.DeviceTokenStore(self.sessions, clock=clock, session_secret=test_alarm_api.SECRET)
        engine = alarm.AlarmEngine(sessions=self.sessions, clock=clock)
        self.addAsyncCleanup(engine.shutdown)

        def rotate():
            rotated = store.exchange("admin", "Vesta", device["token"], generation=0, presence_opt_in=True)
            self.assertEqual(rotated["token_id"], device["token_id"])
            device.update(rotated)

        def due():
            return [(warning.device_id, warning.days) for warning in engine.credential_warnings()]

        clock.advance(80 * DAY)
        rotate()
        self.assertEqual(due(), [])
        clock.advance(80 * DAY)
        self.assertEqual(due(), [(device["token_id"], 21)])
        warning, = engine.credential_warnings()
        warning.idle_notice_sent(warning.notice, "")
        rotate()
        self.assertEqual(due(), [])
        clock.advance(18 * DAY)
        rotate()
        self.assertEqual(due(), [(device["token_id"], 3)])
        # Pairing again, which sends no earlier token, is what ends the warning.
        paired = store.exchange("admin", "Vesta", generation=0, presence_opt_in=True)
        self.assertNotEqual(paired["token_id"], device["token_id"])
        self.assertEqual(due(), [])


if __name__ == "__main__":
    unittest.main()
