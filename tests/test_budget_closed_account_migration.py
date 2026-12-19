"""Migration 0057 adds the closed flag without closing anything."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from hestia import db
from tests.migration_head import HEAD


class ClosedAccount0057MigrationTests(unittest.TestCase):
    def test_upgrade_closes_nothing_and_downgrade_keeps_the_account(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        path = Path(directory.name) / "closed.db"
        prior = db.make_engine(path)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0056"))
        with prior.begin() as conn:
            conn.exec_driver_sql("INSERT INTO users (username, password_hash, role, disabled) "
                                 "VALUES ('owner', 'unused', 'admin', 0)")
            conn.exec_driver_sql("INSERT INTO budget_connections (id, owner, application_id, bank_name, country, enabled, "
                                 "next_attempt, failures) VALUES ('bank', 'owner', 'app', 'Synthetic', 'PL', 1, 0, 0)")
            conn.exec_driver_sql("INSERT INTO budget_accounts (id, connection_id, owner, identification_hash, enabled, "
                                 "balances_json) VALUES ('account', 'bank', 'owner', 'synthetic-hash', 1, '[]')")
        prior.dispose()
        engine, _sessions = db.init_db(path)
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])
            self.assertEqual(conn.exec_driver_sql("SELECT enabled, closed FROM budget_accounts").one(), (1, 0))
        engine.dispose()
        db.reset_engine_cache()
        engine = db.make_engine(path)
        self.addCleanup(engine.dispose)
        db._run_sqlite_migration(engine, lambda conn: command.downgrade(db._alembic_config(conn), "0056"))
        with engine.connect() as conn:
            columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(budget_accounts)")}
            self.assertNotIn("closed", columns)
            self.assertEqual(conn.exec_driver_sql("SELECT identification_hash FROM budget_accounts").scalar_one(),
                             "synthetic-hash")


if __name__ == "__main__":
    unittest.main()
