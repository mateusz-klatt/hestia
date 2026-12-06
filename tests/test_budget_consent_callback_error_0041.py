"""Alembic 0041: nullable callback_error diagnostic column on budget_consent_flows."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from hestia import db
from tests.migration_head import HEAD


def _flow_columns(conn):
    return {row[1]: row for row in conn.exec_driver_sql("PRAGMA table_info(budget_consent_flows)")}


class ConsentCallbackError0041MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "consent_callback_error.db"
        prior = db.make_engine(self.path)
        try:
            db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0040"))
            with prior.begin() as conn:
                self.assertNotIn("callback_error", _flow_columns(conn))
                conn.execute(db.User.__table__.insert().values(username="alice", password_hash="synthetic"))
                conn.execute(db.BudgetConnection.__table__.insert().values(
                    id="bank", owner="alice", application_id="app", bank_name="Synthetic Bank",
                    country="PL", enabled=True, next_attempt=0, failures=0,
                ))
                conn.exec_driver_sql(
                    "INSERT INTO budget_consent_flows "
                    "(id, owner, connection_id, application_id, bank_name, country, intent, "
                    "expected_connection_version, expected_generation, state_hash, nonce_hash, "
                    "auth_fingerprint, binding_revision, flow_revision, created_at, expires_at, status) "
                    "VALUES ('flow-existing', 'alice', 'bank', 'app', 'Synthetic Bank', 'PL', 'connect', "
                    "1, 0, ?, ?, ?, 1, 1, 100.0, 1000.0, 'started')",
                    ("a" * 64, "b" * 64, "c" * 64),
                )
        finally:
            prior.dispose()
        self.engine, self.sessions = db.init_db(self.path)
        self.addCleanup(self.engine.dispose)

    def test_upgrade_adds_column_preserves_existing_rows_and_downgrade_removes_column(self):
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            columns = _flow_columns(conn)
            self.assertIn("callback_error", columns)
            self.assertEqual(columns["callback_error"][2], "VARCHAR(32)")
            self.assertEqual(columns["callback_error"][3], 0)
            self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])
            self.assertEqual(conn.exec_driver_sql(
                "SELECT status, error, callback_error FROM budget_consent_flows WHERE id = 'flow-existing'"
            ).one(), ("started", None, None))

        with self.sessions.begin() as session:
            session.add(db.BudgetConsentFlow(
                id="flow-failed", owner="alice", connection_id="bank", application_id="app",
                bank_name="Synthetic Bank", country="PL", intent="renew",
                expected_connection_version=1, expected_generation=0,
                state_hash="d" * 64, nonce_hash="e" * 64, auth_fingerprint="f" * 64,
                binding_revision=2, flow_revision=2, created_at=200.0, expires_at=1100.0,
                status="failed", error="authorization", callback_error="server_error",
            ))

        with self.sessions() as session:
            row = session.get(db.BudgetConsentFlow, "flow-failed")
            self.assertEqual((row.status, row.error, row.callback_error),
                             ("failed", "authorization", "server_error"))

        self.engine.dispose()
        db.downgrade_db(self.path, "0040")
        prior = db.make_engine(self.path)
        try:
            with prior.connect() as conn:
                self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0040")
                self.assertNotIn("callback_error", _flow_columns(conn))
                self.assertEqual(conn.exec_driver_sql("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(conn.exec_driver_sql(
                    "SELECT id, status, error FROM budget_consent_flows ORDER BY created_at"
                ).fetchall(), [
                    ("flow-existing", "started", None),
                    ("flow-failed", "failed", "authorization"),
                ])
        finally:
            prior.dispose()

        db.reset_engine_cache()
        reupgraded, _ = db.init_db(self.path)
        self.addCleanup(reupgraded.dispose)
        with reupgraded.connect() as conn:
            self.assertIn("callback_error", _flow_columns(conn))
            self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
            self.assertEqual(conn.exec_driver_sql(
                "SELECT id, status, error, callback_error FROM budget_consent_flows ORDER BY created_at"
            ).fetchall(), [
                ("flow-existing", "started", None, None),
                ("flow-failed", "failed", "authorization", None),
            ])


if __name__ == "__main__":
    unittest.main()
