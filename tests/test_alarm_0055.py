"""Alembic 0055: members whose presence has counted for Auto mode (#525). Synthetic data only."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from zoneinfo import ZoneInfo

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy.orm import sessionmaker

from hestia import alarm, db, store_sql
from tests.migration_head import HEAD
from tests.test_alarm import _live_token, _Registry, stopped_afterwards

_TOKEN = (
    "INSERT INTO budget_receipt_device_tokens (id, owner, actor, token_hmac, device_name, issued_permissions, "
    "created_at, expires_at, hard_expires_at, sliding_written_at, revoked_at, presence_replaced_at) "
    "VALUES (?, 'ledger', ?, ?, 'Synthetic phone', ?, 1, 4000000000, 4000000000, 1, ?, ?)"
)
_REPORT = json.dumps(["presence.report"])
_BUDGET = json.dumps(["budget.view"])
SEEDED = ["disabled", "enrolled", "replaced", "revoked", "viewer", "withdrawn"]


def _schema(conn):
    return conn.exec_driver_sql(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name").all()


class HouseholdMembers0055MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "household_members.db"

    def upgrade(self):
        """Accounts of every kind, each with a trace of presence except ``ledger`` and ``budget-only``.

        ``reused`` was added again after the entry about its name, ``gone`` has no account any more."""
        prior = db.make_engine(self.path)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0054"))
        with prior.begin() as conn:
            self.before = _schema(conn)
            for username, role, disabled in (
                ("ledger", "admin", 0), ("budget-only", "admin", 0), ("enrolled", "admin", 0),
                ("revoked", "operator", 0), ("replaced", "operator", 0), ("withdrawn", "admin", 0),
                ("disabled", "admin", 1), ("viewer", "viewer", 0), ("reused", "admin", 0),
            ):
                conn.exec_driver_sql("INSERT INTO users (username, password_hash, role, disabled) "
                                     "VALUES (?, 'unused', ?, ?)", (username, role, disabled))
            for number, (actor, permissions, revoked_at, replaced_at) in enumerate((
                ("budget-only", _BUDGET, None, None), ("revoked", _REPORT, 2.0, None),
                ("replaced", _BUDGET, None, 2.0), ("disabled", _REPORT, 2.0, None), ("viewer", _REPORT, None, None),
            )):
                conn.exec_driver_sql(_TOKEN, (f"{actor}-token", actor, f"{number:064x}", permissions, revoked_at,
                                              replaced_at))
            conn.exec_driver_sql(_TOKEN, ("legacy-token", None, "f" * 64, None, None, None))
            for username in ("enrolled", "viewer"):
                conn.exec_driver_sql("INSERT INTO alarm_presence (device_id, username) VALUES (?, ?)",
                                     (f"{username}-phone", username))
            for action, target, detail in (
                ("user_add", "withdrawn", "role=admin"), ("alarm_device_unenrolled", "old-phone", "withdrawn"),
                ("user_add", "withdrawn", "{}"),  # not an entry about a new account
                ("alarm_device_unenrolled", "old-phone", "gone"),
                ("alarm_device_unenrolled", "old-phone", "disabled"),
                ("alarm_device_unenrolled", "old-phone", "reused"), ("user_add", "reused", "role=admin"),
                ("alarm_armed", None, "budget-only"),
            ):
                conn.exec_driver_sql("INSERT INTO audit (ts, actor, action, target, detail) "
                                     "VALUES (1.0, 'ledger', ?, ?, ?)", (action, target, detail))
        prior.dispose()
        engine, _sessions = db.init_db(self.path)
        self.addCleanup(engine.dispose)
        return engine

    def seeded(self, engine):
        with engine.connect() as conn:
            rows = conn.exec_driver_sql("SELECT username, held, left_out_by, left_out_at "
                                        "FROM alarm_household_members ORDER BY username").all()
        self.assertEqual({tuple(row[1:]) for row in rows}, {(None, None, None)})
        return [row[0] for row in rows]

    def test_every_account_with_a_trace_of_a_reporting_phone_is_seeded(self):
        engine = self.upgrade()
        self.assertEqual(self.seeded(engine), SEEDED)
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])

    def test_an_account_gets_no_row_without_a_trace_of_its_own(self):
        seeded = self.seeded(self.upgrade())
        for name, username in (("no trace", "ledger"), ("only a budget credential", "budget-only"),
                               ("deleted account", "gone"), ("entry from before the account", "reused")):
            with self.subTest(name):
                self.assertNotIn(username, seeded)

    def test_an_ineligible_account_blocks_only_once_it_is_eligible(self):
        engine = self.upgrade()
        sessions = sessionmaker(engine)
        alarm_engine = stopped_afterwards(
            self, alarm.AlarmEngine(sessions=sessions, registry=_Registry({}), zone=ZoneInfo("UTC")))

        def assert_state(armed, missing):
            status = alarm_engine.status()
            self.assertEqual({row["username"] for row in status["uncounted_members"] if row["status"] == "missing"},
                             missing)
            self.assertEqual({row["username"] for row in status["uncounted_members"]
                              if row["status"] == "never_counted"}, {"budget-only", "ledger", "reused"})
            self.assertEqual(status["effective_armed"], armed)
            self.assertEqual(status["auto_idle_reason"], None if armed else "member_not_counted")

        _live_token(sessions, "new-phone", "enrolled", time.time(), issued_permissions=_REPORT)
        alarm_engine.enroll("new-phone", "enrolled")
        alarm_engine.report_presence("new-phone", "enrolled", "away")
        assert_state(False, {"replaced", "revoked", "withdrawn"})
        for username in ("replaced", "revoked", "withdrawn"):
            alarm_engine.leave_member_out(username, True, "ledger")
        assert_state(True, set())
        self.assertEqual(store_sql.set_user_disabled("disabled", False, path=self.path), "ok")
        assert_state(False, {"disabled"})
        alarm_engine.leave_member_out("disabled", True, "ledger")
        assert_state(True, set())
        self.assertEqual(store_sql.set_user_role("viewer", "operator", path=self.path), "ok")
        assert_state(False, {"viewer"})

    def test_an_upgrade_while_everyone_is_away_keeps_the_alarm_armed_if_a_phone_is_lost_before_it_reports(self):
        prior = db.make_engine(self.path)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0054"))
        with prior.begin() as conn:
            for number, (username, disabled) in enumerate((("ledger", 0), ("spouse", 0), ("disabled", 1))):
                conn.exec_driver_sql("INSERT INTO users (username, password_hash, role, disabled) "
                                     "VALUES (?, 'unused', 'admin', ?)", (username, disabled))
                conn.exec_driver_sql(_TOKEN, (f"{username}-phone", username, f"{number:064x}", _REPORT,
                                              2.0 if disabled else None, None))
                if not disabled:
                    conn.exec_driver_sql("INSERT INTO alarm_presence (device_id, username, state, reported_at) "
                                         "VALUES (?, ?, 'away', ?)", (f"{username}-phone", username, time.time()))
        prior.dispose()
        engine, sessions = db.init_db(self.path)
        self.addCleanup(engine.dispose)
        self.assertEqual(self.seeded(engine), ["disabled", "ledger", "spouse"])
        alarm_engine = stopped_afterwards(
            self, alarm.AlarmEngine(sessions=sessions, registry=_Registry({}), zone=ZoneInfo("UTC")))
        self.assertTrue(alarm_engine.status()["effective_armed"])
        with sessions.begin() as session:
            self.assertIs(session.get(db.AlarmHouseholdMember, "disabled").held, False)
            # Seen only by the next evaluation, so nothing but the seed decides.
            session.get(db.BudgetReceiptDeviceToken, "spouse-phone").revoked_at = time.time()
        status = alarm_engine.status()
        self.assertEqual((status["effective_armed"], status["uncounted_members"]),
                         (True, [{"username": "spouse", "status": "held"}]))

    def test_downgrade_restores_0054_and_a_second_upgrade_seeds_again(self):
        dropped = {alarm._AUTO_WAS_ARMED_KEY, alarm._UNCOUNTED_KEY, alarm._BLOCKED_NOTED_KEY, alarm._STALE_NOTED_KEY,
                   *alarm._NOTICE_KEYS.values(), *alarm._PROGRESS_KEYS.values()} - {"alarm_idle_notice"}  # which 0054 has too
        engine = self.upgrade()
        with engine.begin() as conn:
            self.assertIsNone(conn.exec_driver_sql(
                "SELECT value FROM app_meta WHERE key = 'alarm_auto_was_armed'").scalar_one_or_none())
            for key in (*dropped, "alarm_idle_notice", "kept"):
                conn.exec_driver_sql("INSERT INTO app_meta (key, value) VALUES (?, '1')", (key,))
            conn.exec_driver_sql("UPDATE alarm_household_members SET held = 0, left_out_by = 'ledger', left_out_at = 1.0 "
                                 "WHERE username = 'revoked'")
        engine.dispose()
        db.reset_engine_cache()
        db.downgrade_db(self.path, "0054")
        older = db.make_engine(self.path)
        with older.connect() as conn:
            self.assertEqual(_schema(conn), self.before)
            self.assertEqual(conn.exec_driver_sql("PRAGMA integrity_check").fetchall(), [("ok",)])
            keys = conn.exec_driver_sql("SELECT key FROM app_meta").scalars().all()
            self.assertLessEqual({"alarm_idle_notice", "kept"}, set(keys))
            self.assertEqual(dropped & set(keys), set())
            self.assertEqual(conn.exec_driver_sql("SELECT device_id FROM alarm_presence ORDER BY device_id")
                             .scalars().all(), ["enrolled-phone", "viewer-phone"])
        older.dispose()
        again, _sessions = db.init_db(self.path)
        self.addCleanup(again.dispose)
        self.assertEqual(self.seeded(again), SEEDED)


if __name__ == "__main__":
    unittest.main()
