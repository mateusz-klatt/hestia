"""Alembic 0054: an optional id on alarm push registrations (#485). Synthetic data only."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from hestia import db
from tests.migration_head import HEAD

_ROW = "SELECT username, token, env, device_install_id, last_seen_at, revoked_at FROM push_tokens"


def _schema(conn):
    return conn.exec_driver_sql(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name").all()


class PushRegistrationId0054MigrationTests(unittest.TestCase):
    def test_registrations_survive_both_ways(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        path = Path(directory.name) / "push_registration.db"
        prior = db.make_engine(path)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0053"))
        with prior.begin() as conn:
            before = _schema(conn)
            conn.exec_driver_sql("INSERT INTO users (username, password_hash, role, disabled) "
                                 "VALUES ('owner', 'unused', 'admin', 0)")
            conn.exec_driver_sql("INSERT INTO push_tokens (username, platform, provider, token, env, device_install_id, "
                                 "last_seen_at) VALUES ('owner', 'android', 'fcm', 'synthetic', NULL, 'install', 1.0)")
            row = conn.exec_driver_sql(_ROW).one()
        prior.dispose()
        engine, _ = db.init_db(path)
        self.addCleanup(engine.dispose)
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertEqual(compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}),
                                              db.metadata), [])
            self.assertEqual(conn.exec_driver_sql(_ROW).one(), row)
            self.assertIsNone(conn.exec_driver_sql("SELECT registration_id FROM push_tokens").scalar_one())
        db._run_sqlite_migration(engine, lambda conn: command.downgrade(db._alembic_config(conn), "0053"))
        with engine.connect() as conn:
            self.assertEqual(_schema(conn), before)
            self.assertEqual(conn.exec_driver_sql(_ROW).one(), row)


if __name__ == "__main__":
    unittest.main()
