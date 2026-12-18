"""Alembic 0055: members whose presence has counted for Auto mode (#525). Synthetic data only."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from hestia import alarm, db
from tests.migration_head import HEAD

_TOKEN = (
    "INSERT INTO budget_receipt_device_tokens (id, owner, actor, token_hmac, device_name, issued_permissions, "
    "created_at, expires_at, hard_expires_at, sliding_written_at, revoked_at, presence_replaced_at) "
    "VALUES (?, 'ledger', ?, ?, 'Synthetic phone', ?, 1, 4000000000, 4000000000, 1, ?, ?)"
)
_REPORT = json.dumps(["presence.report"])
_BUDGET = json.dumps(["budget.view"])


def _schema(conn):
    return conn.exec_driver_sql(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name").all()


class HouseholdMembers0055MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "household_members.db"

    def upgrade(self, phase=None, *, granted=()):
        """Accounts of every kind, each with a trace of presence except ``ledger`` and ``budget-only``."""
        prior = db.make_engine(self.path)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0054"))
        with prior.begin() as conn:
            self.before = _schema(conn)
            for username, role, disabled in (
                ("ledger", "admin", 0), ("budget-only", "admin", 0), ("enrolled", "admin", 0),
                ("revoked", "operator", 0), ("replaced", "operator", 0), ("withdrawn", "admin", 0),
                ("disabled", "admin", 1), ("viewer", "viewer", 0),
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
            for action, username in (("alarm_device_unenrolled", "withdrawn"), ("alarm_device_unenrolled", "gone"),
                                     ("alarm_device_unenrolled", "disabled"), ("alarm_armed", "budget-only")):
                conn.exec_driver_sql("INSERT INTO audit (ts, actor, action, detail) VALUES (1.0, ?, ?, ?)",
                                     (username, action, username))
            if phase is not None:
                conn.exec_driver_sql("INSERT INTO app_meta (key, value) VALUES ('authz_policy_phase', ?)", (phase,))
            for username in granted:
                conn.exec_driver_sql("INSERT INTO permission_grants (username, permission_id) "
                                     "VALUES (?, 'presence.report')", (username,))
        prior.dispose()
        engine, _sessions = db.init_db(self.path)
        self.addCleanup(engine.dispose)
        return engine

    def seeded(self, engine):
        with engine.connect() as conn:
            rows = conn.exec_driver_sql("SELECT username, held, left_out_by, left_out_at "
                                        "FROM alarm_household_members ORDER BY username").all()
        self.assertEqual({tuple(row[1:]) for row in rows}, {(0, None, None)})
        return [row[0] for row in rows]

    def test_roles_decide_before_the_catalog(self):
        engine = self.upgrade()
        self.assertEqual(self.seeded(engine), ["enrolled", "replaced", "revoked", "withdrawn"])
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])

    def test_the_compatible_catalog_needs_the_role_and_the_grant(self):
        engine = self.upgrade("catalog_compat", granted=("enrolled", "withdrawn", "viewer", "disabled", "budget-only"))
        self.assertEqual(self.seeded(engine), ["enrolled", "withdrawn"])

    def test_the_custom_catalog_needs_only_the_grant(self):
        engine = self.upgrade("catalog_custom", granted=("enrolled", "viewer", "disabled", "budget-only"))
        self.assertEqual(self.seeded(engine), ["enrolled", "viewer"])

    def test_downgrade_restores_0054_and_a_second_upgrade_seeds_again(self):
        dropped = {alarm._AUTO_WAS_ARMED_KEY, alarm._UNCOUNTED_KEY, alarm._BLOCKED_NOTED_KEY, alarm._STALE_NOTED_KEY,
                   *alarm._NOTICE_KEYS.values()} - {"alarm_idle_notice"}  # which 0054 has too
        engine = self.upgrade()
        with engine.begin() as conn:
            self.assertIsNone(conn.exec_driver_sql(
                "SELECT value FROM app_meta WHERE key = 'alarm_auto_was_armed'").scalar_one_or_none())
            for key in (*dropped, "alarm_idle_notice", "kept"):
                conn.exec_driver_sql("INSERT INTO app_meta (key, value) VALUES (?, '1')", (key,))
            conn.exec_driver_sql("UPDATE alarm_household_members SET left_out_by = 'ledger', left_out_at = 1.0 "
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
        self.assertEqual(self.seeded(again), ["enrolled", "replaced", "revoked", "withdrawn"])


if __name__ == "__main__":
    unittest.main()
