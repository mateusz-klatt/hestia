"""When each person was home or away, for those who agreed to it (#543). Synthetic data only."""
from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import delete, select, text
from sqlalchemy.exc import OperationalError

from hestia import alarm, api_contract, db, presence_history, store_sql
from tests import test_alarm_api
from tests.migration_head import HEAD
from tests.test_alarm import _Clock, _live_token, _Registry, stopped_afterwards

NEW = {"X-Hestia-Contract-Version": api_contract.PRESENCE_HISTORY_VERSION_LABEL}
OLD = {"X-Hestia-Contract-Version": api_contract.ALARM_MEMBERS_VERSION_LABEL}
HOUR = 3600.0
DAY = 86400.0
ANNA, BEN = "anna", "ben"


def _schema(conn):
    return conn.exec_driver_sql(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name").all()


class MergeTests(unittest.TestCase):
    def merged(self, *spans):
        return [(span["state"], span["start"], span["end"]) for span in presence_history.merge(spans)]

    def test_one_phone_away_outranks_another_at_home(self):
        self.assertEqual(self.merged(("home", 0.0, 10.0), ("away", 4.0, 6.0)),
                         [("home", 0.0, 4.0), ("away", 4.0, 6.0), ("home", 6.0, 10.0)])

    def test_nothing_known_is_a_gap(self):
        self.assertEqual(self.merged(("home", 0.0, 1.0), ("home", 3.0, 4.0)), [("home", 0.0, 1.0), ("home", 3.0, 4.0)])

    def test_the_same_state_is_one_span_whoever_reports_it(self):
        self.assertEqual(self.merged(("home", 0.0, 3.0), ("home", 2.0, 5.0), ("home", 5.0, 6.0)), [("home", 0.0, 6.0)])

    def test_empty_spans_are_left_out(self):
        self.assertEqual(self.merged(("home", 2.0, 2.0)), [])
        self.assertEqual(self.merged(), [])


class RecordingTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "history.db"
        _engine, self.sessions = db.init_db(self.path)
        self.clock = _Clock()
        self.start = self.clock.value
        with self.sessions.begin() as session:
            for username in (ANNA, BEN):
                session.add(db.User(username=username, password_hash="unused", role="admin", disabled=False))
        self.engine = stopped_afterwards(self, alarm.AlarmEngine(
            sessions=self.sessions, registry=_Registry({}), clock=self.clock, zone=ZoneInfo("UTC"),
        ))
        for device, username in (("anna-1", ANNA), ("anna-2", ANNA), ("ben-1", BEN)):
            _live_token(self.sessions, device, username, self.start,
                        issued_permissions=json.dumps(["presence.report"]))
            self.engine.enroll(device, username)

    def flush(self):
        self.engine._history_worker.submit(lambda: None).result(timeout=10)

    def report(self, device, state):
        self.engine.report_presence(device, device.split("-")[0], state)
        self.flush()

    def accept(self, username):
        return presence_history.accept(self.engine._factory, username, self.clock, lambda _session: None)

    def unseen(self, username):
        """``username`` loses the right to see the alarm for as long as this lasts."""
        permitted = alarm.permitted
        return mock.patch.object(alarm, "permitted", lambda session, actor, permission: (
            actor != username and permitted(session, actor, permission)))

    def spans(self):
        with self.sessions() as session:
            return [(row.device_id, row.state, row.started_at - self.start, row.ended_at - self.start)
                    for row in session.scalars(select(db.AlarmPresenceSpan).order_by(db.AlarmPresenceSpan.id))]

    def seen(self, viewer, days=7):
        return presence_history.read(self.engine._factory, viewer, self.clock(), days)

    def timeline(self, viewer, username):
        person, = (person for person in self.seen(viewer)["people"] if person["username"] == username)
        return [(span["state"], span["start"] - self.start, span["end"] - self.start) for span in person["spans"]]

    def test_nothing_is_recorded_without_the_persons_own_agreement(self):
        self.accept(BEN)
        self.report("anna-1", "home")
        self.assertEqual(self.spans(), [])
        self.report("ben-1", "away")
        self.assertEqual(self.spans(), [("ben-1", "away", 0.0, DAY)])

    def test_without_any_agreement_the_write_lock_is_not_taken(self):
        with self.sessions.begin() as writer:
            writer.execute(text("BEGIN IMMEDIATE"))
            started = time.monotonic()
            presence_history.settle(self.engine._factory, self.clock)
            self.assertLess(time.monotonic() - started, 2)

    def test_repeated_reports_make_one_span_and_a_change_starts_another(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(HOUR)
        self.report("anna-1", "home")
        self.clock.advance(HOUR)
        self.report("anna-1", "away")
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, 2 * HOUR),
                                        ("anna-1", "away", 2 * HOUR, 2 * HOUR + DAY)])
        self.clock.advance(HOUR)
        self.assertEqual(self.timeline(ANNA, ANNA), [("home", 0.0, 2 * HOUR), ("away", 2 * HOUR, 3 * HOUR)])

    def test_silence_is_a_gap_and_not_home(self):
        with self.sessions.begin() as session:
            self.engine.load_settings(session)[0].presence_stale_s = int(HOUR)
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(5 * HOUR)
        self.report("anna-1", "home")
        self.clock.advance(60)
        self.assertEqual(self.timeline(ANNA, ANNA), [("home", 0.0, HOUR), ("home", 5 * HOUR, 5 * HOUR + 60)])

    def test_the_history_follows_the_alarms_rule_for_several_phones(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.report("anna-2", "home")
        self.clock.advance(HOUR)
        self.report("anna-2", "away")
        self.clock.advance(HOUR)
        self.assertEqual(self.engine.status()["members"], [{"username": ANNA, "presence": "away"},
                                                           {"username": BEN, "presence": "unknown"}])
        self.assertEqual(self.timeline(ANNA, ANNA), [("home", 0.0, HOUR), ("away", HOUR, 2 * HOUR)])

    def test_an_away_phone_stops_counting_when_its_credential_expires(self):
        for device, username, state, end in (("anna-1", ANNA, "away", HOUR), ("ben-1", BEN, "home", DAY)):
            with self.subTest(state):
                _live_token(self.sessions, device, username, self.start, expires_at=self.start + HOUR)
                self.accept(username)
                self.report(device, state)
                self.assertIn((device, state, 0.0, end), self.spans())

    def test_accepting_records_what_the_phones_say_now_and_not_the_past(self):
        self.report("anna-1", "home")
        self.report("anna-2", "away")
        self.clock.advance(DAY - HOUR)
        self.report("anna-1", "home")
        self.clock.advance(2 * HOUR)  # the second phone's report is stale by now
        self.assertEqual(self.accept(ANNA), self.clock())
        now = DAY + HOUR
        self.assertEqual(self.spans(), [("anna-1", "home", now, 2 * DAY - HOUR)])
        self.clock.advance(HOUR)
        self.assertEqual(self.accept(ANNA), self.start + now)
        self.assertEqual(len(self.spans()), 1)

    def test_a_removed_phone_leaves_a_gap_and_keeps_the_history(self):
        def remove(device):
            self.engine.remove_device(device, BEN)

        def unenroll(device):
            self.engine.unenroll(device)

        def revoke(device):  # in somebody else's transaction, as at a sign-out
            with alarm.watching_quorum(self.engine), self.sessions.begin() as session:
                alarm.unenroll_device(session, device, clock=self.clock)

        def daily(device):  # by a process without an engine, so the next evaluation finds it
            with self.sessions.begin() as session:
                session.execute(delete(db.AlarmPresence).where(db.AlarmPresence.device_id == device))
            presence_history.settle(self.engine._factory, self.clock)

        self.engine.recover()
        self.accept(ANNA)
        for index, change in enumerate((remove, unenroll, revoke, daily)):
            with self.subTest(change.__name__):
                device = f"anna-9{index}"
                _live_token(self.sessions, device, ANNA, self.clock(),
                            issued_permissions=json.dumps(["presence.report"]))
                self.engine.enroll(device, ANNA)
                self.report(device, "home")
                began = self.clock() - self.start
                self.clock.advance(60)
                if change is unenroll:
                    with alarm.watching_quorum(self.engine):
                        change(device)
                else:
                    change(device)
                self.flush()
                self.assertIn((device, "home", began, began + 60), self.spans())
                self.clock.advance(60)

    def test_a_rolled_back_removal_ends_nothing(self):
        self.engine.recover()
        self.accept(ANNA)
        self.report("anna-1", "home")
        with self.assertRaises(RuntimeError), alarm.watching_quorum(self.engine):
            with self.sessions.begin() as session:
                alarm.unenroll_device(session, "anna-1", clock=self.clock)
                raise RuntimeError("undone")
        self.flush()
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, DAY)])

    def test_withdrawing_deletes_only_ones_own_history_at_once(self):
        self.accept(ANNA)
        self.accept(BEN)
        self.report("anna-1", "home")
        self.report("ben-1", "home")
        presence_history.withdraw(self.engine._factory, ANNA, lambda _session: None)
        self.assertEqual([row[0] for row in self.spans()], ["ben-1"])
        self.report("anna-1", "away")
        self.assertEqual([row[0] for row in self.spans()], ["ben-1"])
        self.assertEqual(self.engine.status()["members"][0], {"username": ANNA, "presence": "away"})

    def test_a_report_still_to_be_written_is_dropped_after_a_withdrawal(self):
        self.accept(ANNA)
        reconcile = presence_history._reconcile

        def withdrawn_meanwhile(session, now):
            reconcile(session, now)
            if not session.in_transaction() or session.autoflush:
                return
            session.rollback()
            presence_history.withdraw(self.engine._factory, ANNA, lambda _session: None)
            session.add(db.AlarmPresenceSpan(username=ANNA, device_id="anna-1", state="home", started_at=1.0,
                                             ended_at=2.0))  # what makes it go on to the write

        with mock.patch.object(presence_history, "_reconcile", withdrawn_meanwhile):
            self.report("anna-1", "home")
        self.assertEqual(self.spans(), [])

    def test_a_new_agreement_brings_nothing_back(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(60)
        presence_history.withdraw(self.engine._factory, ANNA, lambda _session: None)
        self.accept(ANNA)
        presence_history.settle(self.engine._factory, self.clock)
        self.assertEqual(self.spans(), [("anna-1", "home", 60.0, DAY)])

    def test_a_write_that_waited_for_the_lock_uses_the_time_it_got_it(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(60)
        with self.unseen(ANNA):
            presence_history.settle(self.engine._factory, self.clock)
        self.clock.advance(60)
        writing = presence_history._writing

        @contextmanager
        def waiting(factory):
            self.clock.advance(5)
            with writing(factory) as session:
                yield session

        with mock.patch.object(presence_history, "_writing", waiting):
            presence_history.settle(self.engine._factory, self.clock)  # seen again
            self.accept(BEN)
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, 60.0), ("anna-1", "home", 125.0, DAY)])
        with self.sessions() as session:
            anna, ben = (session.get(db.AlarmPresenceHistoryConsent, name) for name in (ANNA, BEN))
            self.assertEqual(anna.kept_since, self.start + 125)
            self.assertEqual((ben.accepted_at, ben.kept_since), (self.start + 130, self.start + 130))

    def test_a_write_that_failed_is_made_up_for(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(HOUR)
        busy = OperationalError("x", {}, Exception("busy"))
        with mock.patch.object(presence_history, "_writing", side_effect=busy), \
                self.assertLogs("hestia.presence_history", "ERROR"):
            self.report("anna-1", "away")
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, DAY)])
        self.clock.advance(60)
        presence_history.settle(self.engine._factory, self.clock)
        expected = [("anna-1", "home", 0.0, HOUR), ("anna-1", "away", HOUR, HOUR + DAY)]
        self.assertEqual(self.spans(), expected)
        with mock.patch.object(presence_history, "_writing") as writing:  # and then there is nothing to write
            presence_history.settle(self.engine._factory, self.clock)
        writing.assert_not_called()

    def test_the_usual_limits_count_before_any_settings_are_stored(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        with self.sessions.begin() as session:
            session.execute(delete(db.AlarmSettings))
        presence_history.settle(self.engine._factory, self.clock)
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, DAY)])

    def test_a_late_change_that_no_longer_counts_still_ends_the_old_state(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(HOUR)
        with mock.patch.object(presence_history, "settle"):
            self.report("anna-1", "away")
        self.clock.advance(2 * DAY)
        presence_history.settle(self.engine._factory, self.clock)
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, HOUR)])

    def test_the_history_follows_the_alarms_settings_and_keeps_the_past(self):
        def limit(**values):
            with self.sessions.begin() as session:
                for name, value in values.items():
                    setattr(self.engine.load_settings(session)[0], name, value)
            presence_history.settle(self.engine._factory, self.clock)

        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(5 * HOUR)
        limit(presence_stale_s=int(HOUR))
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, 5 * HOUR)])
        self.clock.advance(HOUR)
        limit(presence_stale_s=int(3 * DAY), silent_device_threshold_s=int(2 * DAY))
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, 5 * HOUR), ("anna-1", "home", 6 * HOUR, 2 * DAY)])
        limit(presence_stale_s=int(2 * HOUR))
        self.assertEqual(self.spans()[1], ("anna-1", "home", 6 * HOUR, 6 * HOUR))

    def test_history_older_than_the_retention_is_deleted(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(DAY + presence_history.RETENTION_S)
        presence_history.settle(self.engine._factory, self.clock)
        self.assertEqual(len(self.spans()), 1)
        self.clock.advance(1)
        presence_history.settle(self.engine._factory, self.clock)
        self.assertEqual(self.spans(), [])
        self.report("anna-1", "home")
        self.clock.advance(DAY + presence_history.RETENTION_S + 2 * HOUR)
        presence_history.settle(self.engine._factory, self.clock)
        self.assertEqual(self.spans(), [])

    def test_a_stay_longer_than_the_retention_loses_its_old_start(self):
        with self.sessions.begin() as session:
            self.engine.load_settings(session)[0].presence_stale_s = int(7 * DAY)
        self.accept(ANNA)
        for _ in range(20):
            self.report("anna-1", "home")
            self.clock.advance(5 * DAY)
        presence_history.settle(self.engine._factory, self.clock)
        self.assertEqual(self.spans(), [("anna-1", "home", 10 * DAY, 102 * DAY)])

    def test_a_clock_that_went_back_never_breaks_a_span(self):
        self.accept(ANNA)
        self.clock.advance(2 * HOUR)
        self.report("anna-1", "home")
        self.clock.advance(-HOUR)
        self.report("anna-1", "away")
        self.assertEqual(self.spans(), [("anna-1", "away", HOUR, HOUR + DAY)])

    def test_the_same_state_goes_on_after_the_clock_went_back_by_days(self):
        self.accept(ANNA)
        self.clock.advance(3 * DAY)
        self.report("anna-1", "home")
        self.clock.advance(-2 * DAY)
        self.report("anna-1", "home")
        self.assertEqual(self.spans(), [("anna-1", "home", DAY, 2 * DAY)])
        self.clock.advance(2 * HOUR)
        self.report("anna-2", "home")
        self.clock.advance(-HOUR)
        self.engine.remove_device("anna-2", BEN)  # its span starts later than now
        self.flush()
        self.assertEqual([row[0] for row in self.spans()], ["anna-1"])

    def test_an_agreement_from_before_the_clock_went_back_goes_on(self):
        self.accept(BEN)
        self.report("ben-1", "home")
        self.report("anna-1", "home")
        self.clock.advance(HOUR)
        self.accept(ANNA)  # accepted at +HOUR
        self.clock.advance(-3 * HOUR)  # stepped back to -2*HOUR
        self.report("anna-1", "home")
        # BEN's pre-rollback span [0, 24h] lies past now (-2h) and is dropped on rollback.
        self.assertEqual(self.spans(), [("anna-1", "home", -2 * HOUR, DAY - 2 * HOUR)])
        # At +0.5*HOUR (still before ANNA's accepted_at at +HOUR), ANNA sees her own post-step-back span
        # while BEN's post-rollback span stays hidden because accepted_at is immutable.
        self.report("ben-1", "home")
        self.clock.value = self.start + 0.5 * HOUR
        self.assertEqual(self.seen(ANNA)["recorded_since"], self.start + HOUR)
        self.assertEqual(self.timeline(ANNA, ANNA), [("home", -2 * HOUR, 0.5 * HOUR)])
        self.assertEqual(self.timeline(ANNA, BEN), [])
        self.assertEqual(len(self.spans()), 2)

    def test_consent_after_clock_rollback_hides_pre_rollback_peer_spans(self):
        self.accept(BEN)
        self.report("ben-1", "home")  # 09:00
        self.clock.advance(HOUR)
        self.report("ben-1", "away")  # 10:00 -> closes [09:00, 10:00] and opens [10:00, 10:00+24h]
        self.report("anna-2", "away")  # 10:00 -> future report on anna's second phone too
        self.clock.advance(-0.5 * HOUR)  # clock rolls back to 09:30
        self.accept(ANNA)  # first opt-in at repeated 09:30
        # Pre-rollback future span [10:00, ...] is deleted and [09:00, 10:00] is clamped to 09:30.
        self.assertEqual(self.spans(), [("ben-1", "home", 0.0, 0.5 * HOUR)])
        self.clock.advance(0.25 * HOUR)  # 09:45
        self.assertEqual(self.timeline(ANNA, BEN), [])
        self.assertEqual(self.timeline(BEN, BEN), [("home", 0.0, 0.5 * HOUR)])
        # Same-timestamp state flip replaces the span rather than leaving a zero-length row.
        self.report("anna-1", "home")
        self.report("anna-1", "away")
        self.assertEqual([row for row in self.spans() if row[0] == "anna-1"],
                         [("anna-1", "away", 0.75 * HOUR, 0.75 * HOUR + DAY)])
        # Once the clock reaches the exact original report timestamp (10:00) without a fresh report,
        # ben-1's pre-rollback away report must NOT reappear and expose pre-consent history to ANNA.
        self.clock.advance(0.25 * HOUR)  # 10:00 (exact original report timestamp)
        presence_history.settle(self.engine._factory, self.clock)
        self.assertEqual(self.timeline(ANNA, BEN), [])
        self.assertEqual([row for row in self.spans() if row[0] == "ben-1"], [("ben-1", "home", 0.0, 0.5 * HOUR)])
        # A fresh post-rollback report on ben-1 at the exact repeated timestamp (10:00) clears ben-1's
        # invalidation (updating AppMeta while anna-2 stays) and is recorded immediately.
        self.report("ben-1", "home")
        self.clock.advance(0.25 * HOUR)  # 10:15
        self.assertEqual(self.timeline(ANNA, BEN), [("home", HOUR, 1.25 * HOUR)])
        # Even if anna-2 is unenrolled before ANNA withdraws, withdrawal still removes ANNA's marker
        # and deletes the now-empty AppMeta row in the same transaction.
        with self.sessions.begin() as session:
            alarm.drop_enrollment(session, "anna-2")
        presence_history.withdraw(self.engine._factory, ANNA, lambda _session: None)
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AppMeta, presence_history._ROLLBACK_IGNORED_KEY))

    def test_accept_succeeds_when_post_commit_compaction_fails(self):
        self.accept(BEN)
        for idx in range(10):
            if idx:
                self.clock.advance(100)
            self.report("ben-1", "home" if idx % 2 == 0 else "away")
        # Queue one unsettled report on ben-1 so accept(ANNA) adds a new span for ben-1 and hits overflow.
        self.clock.advance(100)
        with mock.patch.object(presence_history, "settle"):
            self.engine.report_presence("ben-1", BEN, "home")
            self.flush()
        real_writing = presence_history._writing
        writes = 0

        @contextmanager
        def fail_second_write(factory):
            nonlocal writes
            writes += 1
            if writes == 2:
                raise OperationalError("BEGIN IMMEDIATE", {}, Exception("busy"))
            with real_writing(factory) as session:
                yield session

        with mock.patch.object(presence_history, "_MAX_SPANS_PER_DEVICE", 3), \
                mock.patch.object(presence_history, "_CAP_PRUNE_BATCH", 2), \
                mock.patch.object(presence_history, "_writing", fail_second_write), \
                self.assertLogs("hestia.presence_history", "ERROR") as logs:
            accepted_at = self.accept(ANNA)
        self.assertEqual(accepted_at, self.clock())
        self.assertIn("OperationalError", "".join(logs.output))
        self.assertNotIn(ANNA, "".join(logs.output))
        self.assertEqual(self.seen(ANNA)["recorded_since"], accepted_at)
        # Background settle finishes compacting the remaining overage on ben-1.
        with mock.patch.object(presence_history, "_MAX_SPANS_PER_DEVICE", 3), \
                mock.patch.object(presence_history, "_CAP_PRUNE_BATCH", 2):
            presence_history.settle(self.engine._factory, self.clock)
            # Re-running compaction on an already-compacted device is a clean no-op.
            presence_history._compact_excess(self.engine._factory, [("ben-1", BEN)])
        self.assertEqual(len([row for row in self.spans() if row[0] == "ben-1"]), 3)

    def test_only_somebody_whose_own_history_is_kept_sees_the_others(self):
        self.report("ben-1", "home")
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(60)
        hidden = self.seen(BEN)
        self.assertEqual((hidden["recorded_since"], hidden["people"]), (None, []))
        page = self.seen(ANNA)
        self.assertEqual(page["recorded_since"], self.start)
        self.assertEqual([(person["username"], person["recorded_since"], len(person["spans"]))
                          for person in page["people"]], [(ANNA, self.start, 1), (BEN, None, 0)])
        api_contract.AlarmPresenceHistory.model_validate(page)

    def test_a_person_who_left_the_household_is_not_shown(self):
        self.accept(ANNA)
        self.accept(BEN)
        self.assertEqual(store_sql.set_user_disabled(BEN, True, path=self.path), "ok")
        self.assertEqual([person["username"] for person in self.seen(ANNA)["people"]], [ANNA])

    def test_somebody_the_others_cannot_see_sees_nobody(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        with self.sessions.begin() as session:
            session.add(db.User(username="cara", password_hash="unused", role="viewer", disabled=False))
        with self.assertRaises(PermissionError):
            self.accept("cara")
        with self.sessions.begin() as session:  # agreed while still in the household
            session.add(db.AlarmPresenceHistoryConsent(username="cara", accepted_at=self.start))
        page = self.seen("cara")
        self.assertEqual((page["recorded_since"], page["can_accept"], page["people"]), (self.start, False, []))
        self.assertEqual([person["username"] for person in self.seen(ANNA)["people"]], [ANNA, BEN])

    def test_nothing_is_kept_of_somebody_who_may_no_longer_see_the_alarm(self):
        self.accept(ANNA)
        self.accept(BEN)
        self.report("anna-1", "home")
        self.clock.advance(60)
        with self.unseen(ANNA):
            presence_history.settle(self.engine._factory, self.clock)
            self.assertEqual([person["username"] for person in self.seen(BEN)["people"]], [BEN])
            self.clock.advance(60)
            self.report("anna-1", "away")
            self.clock.advance(60)
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, 60.0)])
        # Seen again: from now on, and not from that report.
        presence_history.settle(self.engine._factory, self.clock)
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, 60.0), ("anna-1", "away", 180.0, 120.0 + DAY)])

    def test_a_deleted_account_takes_its_history_with_it(self):
        with self.sessions.begin() as session:
            session.add(db.User(username="cara", password_hash="unused", role="admin", disabled=False))
        self.accept("cara")
        _live_token(self.sessions, "cara-1", "cara", self.start, issued_permissions=json.dumps(["presence.report"]))
        self.engine.enroll("cara-1", "cara")
        self.report("cara-1", "home")
        self.assertEqual([row[0] for row in self.spans()], ["cara-1"])
        with self.sessions.begin() as session:
            session.execute(delete(db.AlarmPresence).where(db.AlarmPresence.username == "cara"))
            session.execute(delete(db.BudgetReceiptDeviceToken).where(db.BudgetReceiptDeviceToken.id == "cara-1"))
            session.execute(delete(db.User).where(db.User.username == "cara"))
        self.assertEqual(self.spans(), [])

    def test_the_period_cuts_longer_spans(self):
        self.accept(ANNA)
        for _ in range(4):
            self.report("anna-1", "home")
            self.clock.advance(DAY)
        page = self.seen(ANNA, days=1)
        self.assertEqual((page["start"], page["end"]), (self.clock() - DAY, self.clock()))
        self.assertEqual(page["people"][0]["spans"], [{"state": "home", "start": page["start"], "end": page["end"]}])

    def test_a_failing_history_never_holds_up_the_alarm(self):
        self.accept(ANNA)
        self.engine.set_mode("auto", ANNA)
        with self.sessions.begin() as session:
            session.execute(text("CREATE TRIGGER no_history BEFORE INSERT ON alarm_presence_spans "
                                 "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"))
        with self.assertLogs("hestia.presence_history", "ERROR"):
            self.report("anna-1", "away")
            self.report("anna-2", "away")
        result = self.engine.report_presence("ben-1", BEN, "away")
        self.assertTrue(result["effective_armed"])

    def test_the_alarm_answers_while_the_history_still_waits_for_the_database(self):
        self.accept(ANNA)
        go_on, finished = threading.Event(), []
        with mock.patch.object(presence_history, "settle", lambda *_args: finished.append(go_on.wait(10))):
            try:
                result = self.engine.report_presence("anna-1", ANNA, "away")
                self.assertEqual((result["state"], finished), ("away", []))
            finally:
                go_on.set()
                self.flush()
        self.assertEqual(finished, [True])

    def test_a_stopped_history_worker_is_logged_and_the_report_counts(self):
        self.engine._history_worker.shutdown()
        with self.assertLogs("hestia.alarm", "ERROR"):
            self.assertEqual(self.engine.report_presence("anna-1", ANNA, "home")["state"], "home")

    def test_a_failure_while_settling_is_logged(self):
        failure = OperationalError("INSERT", {"username": ANNA}, Exception("busy"))
        self.accept(ANNA)
        with mock.patch.object(presence_history, "_reconcile", side_effect=failure), \
                self.assertLogs("hestia.presence_history", "ERROR") as logs:
            presence_history.settle(self.engine._factory, self.clock)
        self.assertNotIn(ANNA, "".join(logs.output))  # a withdrawal couldn't delete it from there

    def test_reconcile_queries_use_span_indexes(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        checks = (
            (presence_history._open_spans_stmt(self.start + 100.0),
             "USING INDEX ix_alarm_presence_spans_ended_at"),
            (presence_history._expired_spans_stmt(self.start + 100.0),
             "USING INDEX ix_alarm_presence_spans_ended_at"),
            (presence_history._trim_spans_stmt(self.start + 100.0),
             "USING INDEX ix_alarm_presence_spans_started_at"),
            (presence_history._excess_cutoff_stmt("anna-1", ANNA, 10_000),
             "USING INDEX ix_alarm_presence_spans_device_id_ended_at"),
            (presence_history._oldest_excess_stmt("anna-1", ANNA, self.start + 100.0, 1, 250),
             "USING INDEX ix_alarm_presence_spans_device_id_ended_at"),
        )
        with self.sessions() as session:
            dialect = session.bind.dialect
            for stmt, expected_index in checks:
                sql = str(stmt.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))
                with self.subTest(sql=sql):
                    plan = " | ".join(
                        row[3] for row in session.execute(text(f"EXPLAIN QUERY PLAN {sql}")).all()
                    )
                    self.assertIn(expected_index, plan)
                    self.assertNotIn("SCAN alarm_presence_spans", plan)
                    self.assertNotIn("USE TEMP B-TREE", plan)
            over_cap_sql = str(
                presence_history._over_cap_devices_stmt(10_000)
                .compile(dialect=dialect, compile_kwargs={"literal_binds": True})
            )
            over_cap_plan = " | ".join(
                row[3] for row in session.execute(text(f"EXPLAIN QUERY PLAN {over_cap_sql}")).all()
            )
            self.assertIn("USING COVERING INDEX ix_alarm_presence_spans_device_id_ended_at", over_cap_plan)
            self.assertNotIn("USE TEMP B-TREE", over_cap_plan)

    def test_device_spans_are_capped_by_evicting_oldest(self):
        self.accept(ANNA)
        self.accept(BEN)
        self.report("ben-1", "home")
        with mock.patch.object(presence_history, "_MAX_SPANS_PER_DEVICE", 3):
            for step, state in enumerate(("home", "away", "home", "away", "home")):
                if step:
                    self.clock.advance(HOUR)
                self.report("anna-1", state)
            anna_spans = [row for row in self.spans() if row[0] == "anna-1"]
            self.assertEqual(anna_spans, [
                ("anna-1", "home", 2 * HOUR, 3 * HOUR),
                ("anna-1", "away", 3 * HOUR, 4 * HOUR),
                ("anna-1", "home", 4 * HOUR, 4 * HOUR + DAY),
            ])
        with mock.patch.object(presence_history, "_MAX_SPANS_PER_DEVICE", 2):
            self.clock.advance(HOUR)
            self.report("anna-1", "away")
        anna_spans = [row for row in self.spans() if row[0] == "anna-1"]
        self.assertEqual(anna_spans, [
            ("anna-1", "home", 4 * HOUR, 5 * HOUR),
            ("anna-1", "away", 5 * HOUR, 5 * HOUR + DAY),
        ])
        self.assertEqual([row for row in self.spans() if row[0] == "ben-1"], [("ben-1", "home", 0.0, DAY)])

    def test_a_late_agreement_does_not_reveal_earlier_history_of_others(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(HOUR)
        self.report("anna-1", "away")
        self.clock.advance(HOUR)
        self.report("anna-1", "home")
        self.clock.advance(HOUR)
        self.accept(BEN)  # at 3 * HOUR
        self.clock.advance(HOUR)
        ben_view = self.seen(BEN, days=7)
        self.assertEqual((ben_view["start"], ben_view["end"]), (self.clock() - 7 * DAY, self.clock()))
        self.assertEqual(self.timeline(BEN, ANNA), [("home", 3 * HOUR, 4 * HOUR)])
        self.assertEqual(self.timeline(ANNA, ANNA), [
            ("home", 0.0, HOUR), ("away", HOUR, 2 * HOUR), ("home", 2 * HOUR, 4 * HOUR),
        ])
        presence_history.withdraw(self.engine._factory, BEN, lambda _session: None)
        self.clock.advance(HOUR)
        self.accept(BEN)  # re-accepted at 5 * HOUR
        self.clock.advance(HOUR)
        self.assertEqual(self.timeline(BEN, ANNA), [("home", 5 * HOUR, 6 * HOUR)])

    def test_read_uses_one_consistent_snapshot_across_concurrent_reaccept(self):
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(HOUR)
        self.accept(BEN)  # accepted at HOUR
        self.clock.advance(2 * HOUR)  # now = 3 * HOUR
        real_kept = presence_history._kept
        interleaved = False

        def mutate_after_consent_lookup(session):
            nonlocal interleaved
            if not interleaved:
                interleaved = True
                # Concurrent writer withdraws BEN, re-accepts BEN at 4 * HOUR, and writes a new span for ANNA.
                presence_history.withdraw(self.engine._factory, BEN, lambda _s: None)
                self.clock.advance(HOUR)  # 4 * HOUR
                self.accept(BEN)
                with self.sessions.begin() as writer:
                    writer.add(db.AlarmPresenceSpan(
                        username=ANNA, device_id="anna-2", state="away",
                        started_at=self.start + 3 * HOUR, ended_at=self.start + 5 * HOUR,
                    ))
            return real_kept(session)

        with mock.patch.object(presence_history, "_kept", mutate_after_consent_lookup):
            page = presence_history.read(self.engine._factory, BEN, self.start + 5 * HOUR, 7)
        self.assertTrue(interleaved)
        self.assertEqual(page["recorded_since"], self.start + HOUR)
        anna_person, = (p for p in page["people"] if p["username"] == ANNA)
        # Snapshot isolation hides the concurrently committed "away" span instead of applying the stale cutoff to it.
        self.assertEqual(
            [(span["state"], span["start"] - self.start, span["end"] - self.start) for span in anna_person["spans"]],
            [("home", HOUR, 5 * HOUR)],
        )

    def test_burst_reports_coalesce_history_settle_calls(self):
        entered, release = threading.Event(), threading.Event()
        calls = 0

        def blocked_settle(*_args):
            nonlocal calls
            calls += 1
            entered.set()
            release.wait(10)

        with mock.patch.object(presence_history, "settle", blocked_settle):
            try:
                self.engine._keep_history()
                self.assertTrue(entered.wait(5))
                for _ in range(10):
                    self.engine._keep_history()
            finally:
                release.set()
            self.flush()
        self.assertEqual(calls, 2)

    def test_orderly_shutdown_preserves_committed_interval_and_restart_accepts_new_work(self):
        with self.sessions.begin() as session:
            self.engine.load_settings(session)[0].presence_stale_s = 60
        self.accept(ANNA)
        self.report("anna-1", "home")
        entered, release = threading.Event(), threading.Event()
        real_settle = presence_history.settle
        calls = 0

        def blocking_first_settle(factory, clock):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                release.wait(10)
            real_settle(factory, clock)

        worker = self.engine._history_worker
        real_shutdown = worker.shutdown

        def release_on_shutdown(*args, **kwargs):
            # Simulate an in-flight quorum commit arriving after worker detachment during drain.
            self.engine._keep_history()
            release.set()
            return real_shutdown(*args, **kwargs)

        with mock.patch.object(presence_history, "settle", blocking_first_settle), \
                mock.patch.object(worker, "shutdown", side_effect=release_on_shutdown):
            self.engine._keep_history()
            self.assertTrue(entered.wait(5))
            self.clock.advance(30)
            # Committed report while settle #1 is blocked queues the single trailing settle #2.
            self.engine.report_presence("anna-1", ANNA, "away")
            asyncio.run(self.engine.shutdown())
        self.assertEqual(calls, 3)  # active #1 + trailing #2 + final missed settle after drain
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, 30.0), ("anna-1", "away", 30.0, 90.0)])
        # Calling shutdown a second time while stopped is a clean no-op.
        asyncio.run(self.engine.shutdown())
        # After recover() restarts workers, new reports settle again.
        self.engine.recover()
        self.clock.advance(10)
        self.report("anna-1", "home")
        self.assertEqual(self.spans()[-1], ("anna-1", "home", 40.0, 100.0))

    def test_stop_web_drains_http_runner_before_shutting_down_alarm(self):
        from types import SimpleNamespace
        from hestia import web

        order: list[str] = []

        async def cleanup():
            order.append("cleanup")

        async def shutdown():
            order.append("shutdown")

        rt = SimpleNamespace(alarm_engine=SimpleNamespace(shutdown=shutdown))
        handle = web._WebHandle(
            runner=SimpleNamespace(app={web._RT_KEY: rt}, cleanup=cleanup),
            address=("127.0.0.1", 0),
        )
        asyncio.run(web.stop_web(handle))
        self.assertEqual(order, ["cleanup", "shutdown"])

    def test_proxy_serve_stops_web_and_joins_quorum_writes_before_alarm_shutdown(self):
        from hestia import alarm_api, proxy, web

        self.engine.recover()
        self.accept(ANNA)
        self.report("anna-1", "home")
        self.clock.advance(60)
        entered = threading.Event()
        release = threading.Event()
        order: list[str] = []

        async def scenario():
            # 1. Verify proxy._serve closes event_bus first and then calls stop_web, which shuts the alarm engine down.
            bus = proxy.EventBus()
            rt_order = proxy.ProxyRuntime(event_bus=bus)

            async def fake_start(*_args):
                class _Srv:
                    async def __aenter__(self):
                        return self
                    async def __aexit__(self, *_exc):
                        return None
                    async def start_serving(self):
                        raise asyncio.CancelledError
                    def close(self):
                        """Nothing is open."""
                    abort_clients = close
                return _Srv(), _Srv()

            async def fake_start_web(*_args):
                return "handle"

            async def fake_stop_web(_handle):
                self.assertTrue(bus._closing)                # the streams end first, so the web page doesn't wait for them
                order.append("stop_web")

            async def fake_engine_shutdown():
                order.append("direct_engine_shutdown")

            rt_order.alarm_engine = type("_E", (), {"shutdown": staticmethod(fake_engine_shutdown)})()
            cfg = proxy.ProxyConfig(listen_host="127.0.0.1", listen_port=0,
                                    control_host="127.0.0.1", control_port=0)
            with mock.patch.object(proxy, "_start", side_effect=fake_start), \
                    mock.patch.object(web, "start_web", side_effect=fake_start_web), \
                    mock.patch.object(web, "stop_web", side_effect=fake_stop_web):
                with self.assertRaises(asyncio.CancelledError):
                    await proxy._serve(rt_order, cfg)
            self.assertEqual(order, ["stop_web"])

            # 2. Verify an in-flight executor-backed quorum write is joined while watching_quorum is still active
            #    and before engine.shutdown() drains the history worker.
            ctx = alarm_api.quorum_context(self.engine)
            await ctx.__anext__()

            def delayed_disable():
                entered.set()
                release.wait(5)
                self.assertIn(self.engine, alarm._watching)
                self.assertFalse(self.engine._stopping)
                with self.sessions.begin() as session:
                    with alarm.changing_quorum(session, clock=self.clock):
                        session.get(db.User, ANNA).disabled = True

            request_task = asyncio.create_task(alarm.run_quorum_write(delayed_disable))
            await asyncio.to_thread(entered.wait, 5)
            # Simulate aiohttp cancelling the HTTP handler after shutdown_timeout while its worker thread runs on.
            request_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request_task

            async def teardown_quorum():
                await ctx.aclose()

            handle = web._WebHandle(
                runner=type("_R", (), {
                    "app": {web._RT_KEY: type("_RT", (), {"alarm_engine": self.engine})()},
                    "cleanup": staticmethod(teardown_quorum),
                })(),
                address=("127.0.0.1", 0),
            )
            stopping = asyncio.create_task(web.stop_web(handle))
            await asyncio.sleep(0.05)
            self.assertFalse(stopping.done())  # blocked in drain_quorum_writes, before engine.shutdown
            release.set()
            await stopping

        asyncio.run(scenario())
        # The disabled user's open span was closed at +60s by the history worker drained during shutdown.
        self.assertEqual(self.spans(), [("anna-1", "home", 0.0, 60.0)])

    def test_cancelled_quorum_write_failure_does_not_leak_and_corrupt_marker_does_not_block_report(self):
        import gc

        async def scenario():
            loop = asyncio.get_running_loop()
            unhandled: list[dict] = []
            loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

            # 1. Live caller still receives exceptions from run_quorum_write.
            def fail_live():
                raise ValueError("live-failure")

            with self.assertRaisesRegex(ValueError, "live-failure"):
                await alarm.run_quorum_write(fail_live)

            # 2. A shielded write that fails after its HTTP handler was cancelled must not trigger
            #    "Future exception was never retrieved" (which could log SQLAlchemy parameters).
            entered = threading.Event()
            release = threading.Event()

            def fail_after_cancel():
                entered.set()
                release.wait(5)
                raise RuntimeError("synthetic-sql-param")

            task = asyncio.create_task(alarm.run_quorum_write(fail_after_cancel))
            await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            release.set()
            await alarm.drain_quorum_writes()

            # 3. Directly cancelled tracked futures clean up cleanly without raising in _done.
            cancelled_fut = alarm.track_quorum_write(loop.create_future())
            cancelled_fut.cancel()
            await asyncio.sleep(0)

            gc.collect()
            self.assertEqual(unhandled, [])

        asyncio.run(scenario())

        # 4. Malformed rollback-marker JSON in AppMeta must never fail alarm.report_presence or log payload values.
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=presence_history._ROLLBACK_IGNORED_KEY, value="{broken"))
        with self.assertLogs("hestia.alarm", "ERROR") as logs:
            self.engine.report_presence("anna-1", ANNA, "home")
        self.assertIn("JSONDecodeError", "".join(logs.output))
        self.assertNotIn("{broken", "".join(logs.output))
        self.assertNotIn(ANNA, "".join(logs.output))
        self.assertEqual(self.engine.status()["members"][0]["presence"], "home")


class HistoryApiTests(unittest.IsolatedAsyncioTestCase):
    # Reuse the alarm API fixture without importing the TestCase (unittest would run it twice).
    asyncSetUp = test_alarm_api.AlarmApiTests.asyncSetUp
    headers = test_alarm_api.AlarmApiTests.headers
    _hdt1 = test_alarm_api.AlarmApiTests._hdt1
    _auth_device = test_alarm_api.AlarmApiTests._auth_device

    async def call(self, method, path, user="admin", version=NEW, headers=None):
        response = await self.client.request(method, path, headers={**(headers or self.headers(user)), **version})
        text = await response.text()  # the sign-in check refuses without a body
        return response.status, json.loads(text) if text.startswith("{") else text, response.headers

    async def test_accept_read_and_withdraw(self):
        status, body, headers = await self.call("GET", alarm.PATH_PRESENCE_HISTORY)
        self.assertEqual((status, body["people"], body["recorded_since"]), (200, [], None))
        self.assertEqual(headers["Cache-Control"], "no-store")
        status, body, _ = await self.call("PUT", alarm.PATH_PRESENCE_HISTORY_CONSENT)
        self.assertEqual(status, 200)
        since = api_contract.AlarmPresenceHistoryConsent.model_validate(body).recorded_since
        self.assertAlmostEqual(since, time.time(), delta=60)
        status, body, _ = await self.call("GET", alarm.PATH_PRESENCE_HISTORY + "?days=90")
        page = api_contract.AlarmPresenceHistory.model_validate(body)
        self.assertEqual([(person.username, person.recorded_since) for person in page.people], [("admin", since)])
        self.assertAlmostEqual(page.end - page.start, 90 * DAY, places=3)
        status, body, _ = await self.call("DELETE", alarm.PATH_PRESENCE_HISTORY_CONSENT)
        self.assertEqual((status, body), (200, {"ok": True, "recorded_since": None}))
        status, body, _ = await self.call("GET", alarm.PATH_PRESENCE_HISTORY)
        self.assertEqual(body["people"], [])

    async def test_who_may_call_it(self):
        for method, path in (("GET", alarm.PATH_PRESENCE_HISTORY), ("PUT", alarm.PATH_PRESENCE_HISTORY_CONSENT)):
            self.assertEqual((await self.call(method, path, "viewer"))[0], 403)
        # Somebody who may no longer see the alarm can still delete their history.
        with self.sessions.begin() as session:
            session.add(db.AlarmPresenceHistoryConsent(username="viewer", accepted_at=1.0))
        self.assertEqual((await self.call("DELETE", alarm.PATH_PRESENCE_HISTORY_CONSENT, "viewer"))[0], 200)
        with self.sessions() as session:
            self.assertEqual(session.scalars(select(db.AlarmPresenceHistoryConsent)).all(), [])
        phone = self._auth_device(self._hdt1())
        for method, path in (("GET", alarm.PATH_PRESENCE_HISTORY), ("PUT", alarm.PATH_PRESENCE_HISTORY_CONSENT),
                             ("DELETE", alarm.PATH_PRESENCE_HISTORY_CONSENT)):
            self.assertIn((await self.call(method, path, headers=phone))[0], (401, 403))

    async def test_refusals(self):
        for method, path in (("GET", alarm.PATH_PRESENCE_HISTORY), ("PUT", alarm.PATH_PRESENCE_HISTORY_CONSENT),
                             ("DELETE", alarm.PATH_PRESENCE_HISTORY_CONSENT)):
            status, body, _ = await self.call(method, path, version=OLD)
            self.assertEqual((status, body["error"]), (400, "contract_version_invalid"))
        for days in ("0", "91", "-1", "x", "", "1.5", "٣"):
            status, body, _ = await self.call("GET", f"{alarm.PATH_PRESENCE_HISTORY}?days={days}")
            self.assertEqual((status, body["error"]), (400, "alarm_history_invalid"), days)
        with mock.patch.object(test_alarm_api.alarm_api, "_RATE_HISTORY_CONSENT", 1):
            alarm.reset_limits()
            self.assertEqual((await self.call("PUT", alarm.PATH_PRESENCE_HISTORY_CONSENT))[0], 200)
            status, _body, headers = await self.call("DELETE", alarm.PATH_PRESENCE_HISTORY_CONSENT)
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)

    async def test_access_withdrawn_while_waiting_for_the_lock_changes_nothing(self):
        refused = test_alarm_api.alarm_api.BudgetAccessDenied(403)
        with mock.patch.object(test_alarm_api.alarm_api, "_session_write_check",
                               return_value=mock.Mock(side_effect=refused)):
            status, body, _ = await self.call("PUT", alarm.PATH_PRESENCE_HISTORY_CONSENT)
        self.assertEqual((status, body["error"]), (403, "auth_forbidden"))
        with self.sessions() as session:
            self.assertEqual(session.scalars(select(db.AlarmPresenceHistoryConsent)).all(), [])

    async def test_an_agreement_that_fails_logs_nobodys_presence(self):
        name, phone = "-".join(("synthetic", "name")), "-".join(("synthetic", "phone"))

        def full(session, _now):
            session.execute(text("INSERT INTO alarm_presence_spans (username, device_id, state) VALUES (:a, :b, :c)"),
                            {"a": name, "b": phone, "c": "home"})

        with mock.patch.object(presence_history, "_reconcile", full), self.assertLogs(level="WARNING") as logs:
            status, _, _ = await self.call("PUT", alarm.PATH_PRESENCE_HISTORY_CONSENT)
        self.assertGreaterEqual(status, 500)
        self.assertNotIn(name, "".join(logs.output))
        self.assertNotIn(phone, "".join(logs.output))

    async def test_somebody_outside_the_household_cannot_accept(self):
        with mock.patch.object(presence_history, "_members", return_value=set()):
            status, body, _ = await self.call("PUT", alarm.PATH_PRESENCE_HISTORY_CONSENT)
            self.assertEqual((status, body["error"]), (403, "auth_forbidden"))
            self.assertFalse((await self.call("GET", alarm.PATH_PRESENCE_HISTORY))[1]["can_accept"])

    async def test_a_withdrawal_waits_for_a_short_write(self):
        phone = self._auth_device(self._hdt1())
        with self.sessions() as writer:
            writer.execute(text("BEGIN IMMEDIATE"))
            asyncio.get_running_loop().call_later(0.3, writer.rollback)
            answer = await self.client.delete(alarm.PATH_PRESENCE, headers={**phone, **NEW})
        self.assertEqual(answer.status, 200, await answer.text())

    async def test_a_phones_report_reaches_the_history_over_http(self):
        phone = self._auth_device(self._hdt1())
        self.assertEqual((await self.call("PUT", alarm.PATH_PRESENCE_HISTORY_CONSENT))[0], 200)
        response = await self.client.post(alarm.PATH_PRESENCE, json={"state": "away"}, headers=phone)
        self.assertEqual(response.status, 200, await response.text())
        self.rt.alarm_engine._history_worker.submit(lambda: None).result(timeout=10)
        _status, body, _ = await self.call("GET", alarm.PATH_PRESENCE_HISTORY)
        self.assertEqual([span["state"] for span in body["people"][0]["spans"]], ["away"])
        self.assertEqual((await self.client.delete(alarm.PATH_PRESENCE, headers={**phone, **NEW})).status, 200)
        self.rt.alarm_engine._history_worker.submit(lambda: None).result(timeout=10)
        with self.sessions() as session:
            self.assertLessEqual(session.scalars(select(db.AlarmPresenceSpan)).one().ended_at, time.time())


class PresenceHistory0056MigrationTests(unittest.TestCase):
    def test_upgrade_starts_empty_and_downgrade_restores_0055(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        path = Path(directory.name) / "presence_history.db"
        prior = db.make_engine(path)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0055"))
        with prior.begin() as conn:
            before = _schema(conn)
            conn.exec_driver_sql("INSERT INTO users (username, password_hash, role, disabled) "
                                 "VALUES ('anna', 'unused', 'admin', 0)")
            conn.exec_driver_sql("INSERT INTO alarm_presence (device_id, username, state, reported_at) "
                                 "VALUES ('phone', 'anna', 'home', 1.0)")
        prior.dispose()
        engine, _sessions = db.init_db(path)
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])
            for table in ("alarm_presence_history_consents", "alarm_presence_spans"):
                self.assertEqual(conn.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one(), 0)
        engine.dispose()
        db.reset_engine_cache()
        engine = db.make_engine(path)
        self.addCleanup(engine.dispose)
        db._run_sqlite_migration(engine, lambda conn: command.downgrade(db._alembic_config(conn), "0055"))
        with engine.connect() as conn:
            self.assertEqual(_schema(conn), before)
            self.assertEqual(conn.exec_driver_sql("SELECT state FROM alarm_presence").scalar_one(), "home")


class PresenceHistory0058MigrationTests(unittest.TestCase):
    def test_upgrade_adds_span_time_indexes_and_downgrade_restores_0057(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        path = Path(directory.name) / "presence_history_0058.db"
        prior = db.make_engine(path)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0057"))
        with prior.begin() as conn:
            before = _schema(conn)
            conn.exec_driver_sql("INSERT INTO users (username, password_hash, role, disabled) "
                                 "VALUES ('anna', 'unused', 'admin', 0)")
            conn.exec_driver_sql("INSERT INTO alarm_presence_history_consents (username, accepted_at, kept_since) "
                                 "VALUES ('anna', 1.0, 1.0)")
            conn.exec_driver_sql("INSERT INTO alarm_presence_spans (username, device_id, state, started_at, ended_at) "
                                 "VALUES ('anna', 'phone', 'home', 1.0, 2.0)")
        prior.dispose()
        engine, _sessions = db.init_db(path)
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])
            indexes = {row[0] for row in conn.exec_driver_sql(
                "SELECT name FROM sqlite_schema WHERE type = 'index' AND tbl_name = 'alarm_presence_spans'"
            ).all()}
            self.assertTrue({"ix_alarm_presence_spans_ended_at", "ix_alarm_presence_spans_started_at"} <= indexes)
            self.assertEqual(conn.exec_driver_sql("SELECT state FROM alarm_presence_spans").scalar_one(), "home")
        engine.dispose()
        db.reset_engine_cache()
        engine = db.make_engine(path)
        self.addCleanup(engine.dispose)
        db._run_sqlite_migration(engine, lambda conn: command.downgrade(db._alembic_config(conn), "0057"))
        with engine.connect() as conn:
            self.assertEqual(_schema(conn), before)
            self.assertEqual(conn.exec_driver_sql("SELECT state FROM alarm_presence_spans").scalar_one(), "home")

    def test_legacy_0057_overage_is_compacted_in_bounded_batches(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        path = Path(directory.name) / "presence_history_legacy_0057.db"
        prior = db.make_engine(path)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0057"))
        base = 1_700_000_000.0
        with prior.begin() as conn:
            conn.exec_driver_sql("INSERT INTO users (username, password_hash, role, disabled) "
                                 "VALUES ('anna', 'unused', 'admin', 0)")
            conn.exec_driver_sql("INSERT INTO alarm_presence_history_consents (username, accepted_at, kept_since) "
                                 f"VALUES ('anna', {base}, {base})")
            for idx in range(10):
                state = "home" if idx % 2 == 0 else "away"
                conn.exec_driver_sql(
                    "INSERT INTO alarm_presence_spans (username, device_id, state, started_at, ended_at) "
                    f"VALUES ('anna', 'anna-1', '{state}', {base + idx * 100.0}, {base + (idx + 1) * 100.0})"
                )
            for idx in range(6):
                state = "home" if idx % 2 == 0 else "away"
                conn.exec_driver_sql(
                    "INSERT INTO alarm_presence_spans (username, device_id, state, started_at, ended_at) "
                    f"VALUES ('anna', 'anna-2', '{state}', {base + idx * 100.0}, {base + (idx + 1) * 100.0})"
                )
        prior.dispose()
        engine, sessions = db.init_db(path)
        self.addCleanup(engine.dispose)
        clock = _Clock(base + 2000.0)
        _live_token(sessions, "anna-1", ANNA, clock(), issued_permissions=json.dumps(["presence.report"]))
        alarm_engine = alarm.AlarmEngine(sessions=sessions, registry=_Registry({}), clock=clock, zone=ZoneInfo("UTC"))
        self.addCleanup(lambda: asyncio.run(alarm_engine.shutdown()))
        alarm_engine.enroll("anna-1", ANNA)
        with mock.patch.object(presence_history, "settle"):
            alarm_engine.report_presence("anna-1", ANNA, "away")
            alarm_engine._history_worker.submit(lambda: None).result(timeout=10)
        real_writing = presence_history._writing
        real_over_cap = presence_history._over_cap_devices_stmt
        counts_after_tx: list[int] = []
        fail_once = True
        in_write = False
        over_cap_under_write = False

        def guarded_over_cap(keep: int):
            nonlocal over_cap_under_write
            if in_write:
                over_cap_under_write = True
            return real_over_cap(keep)

        @contextmanager
        def counting_writing(factory):
            nonlocal fail_once, in_write
            if len(counts_after_tx) == 1 and fail_once:
                fail_once = False
                raise OperationalError("BEGIN IMMEDIATE", {}, Exception("busy"))
            with real_writing(factory) as session:
                in_write = True
                try:
                    yield session
                finally:
                    in_write = False
                session.flush()
                counts_after_tx.append(
                    session.execute(text("SELECT count(*) FROM alarm_presence_spans")).scalar_one()
                )

        with mock.patch.object(presence_history, "_MAX_SPANS_PER_DEVICE", 3), \
                mock.patch.object(presence_history, "_CAP_PRUNE_BATCH", 2), \
                mock.patch.object(presence_history, "_over_cap_devices_stmt", guarded_over_cap), \
                mock.patch.object(presence_history, "_writing", counting_writing):
            # First settle commits Tx 1 (16 -> 15: anna-1 +1/-2 only; anna-2 is deferred to per-device batches),
            # then hits contention on the first follow-up batch.
            with self.assertLogs("hestia.presence_history", "ERROR"):
                presence_history.settle(alarm_engine._factory, clock)
            self.assertEqual(counts_after_tx, [15])
            # Even if anna-1 is unenrolled before the retry, both unenrolled devices compact in separate
            # bounded per-device batches (<= 2 rows deleted per transaction).
            clock.advance(10)
            with sessions.begin() as session:
                alarm.drop_enrollment(session, "anna-1")
            presence_history.settle(alarm_engine._factory, clock)
        self.assertFalse(over_cap_under_write)
        # Tx 1: 16->15 (anna-1 +1/-2); Tx 2: 15->15 (close anna-1 open span);
        # Tx 3..5: anna-1 15->13->11->9; Tx 6..7: anna-2 9->7->6 (never >2 deletes in any single tx).
        self.assertEqual(counts_after_tx, [15, 15, 13, 11, 9, 7, 6])
        with sessions() as session:
            remaining = [
                (row.device_id, row.state, row.started_at - base, row.ended_at - base)
                for row in session.scalars(select(db.AlarmPresenceSpan).order_by(db.AlarmPresenceSpan.id))
            ]
        self.assertEqual(remaining, [
            ("anna-1", "home", 800.0, 900.0),
            ("anna-1", "away", 900.0, 1000.0),
            ("anna-2", "away", 300.0, 400.0),
            ("anna-2", "home", 400.0, 500.0),
            ("anna-2", "away", 500.0, 600.0),
            ("anna-1", "away", 2000.0, 2010.0),
        ])


if __name__ == "__main__":
    unittest.main()
