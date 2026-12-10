"""Alembic 0048: alarm_settings.silent_device_threshold_s (default seven days, 1-90 day bounds)."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy.exc import IntegrityError

from hestia import db
from tests.migration_head import HEAD

_ROW = (1, 45, 1320, 420, 3600, '[{"node": 18, "kind": "door"}]')
_COLUMNS = "id, entry_delay_s, quiet_start, quiet_end, presence_stale_s, enabled_sensors"


def _schema(conn):
    return conn.exec_driver_sql(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name").all()


def _settings_columns(conn):
    return {row[1]: row for row in conn.exec_driver_sql("PRAGMA table_info(alarm_settings)")}


class SilentDeviceThreshold0048MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "silent_threshold.db"
        prior = db.make_engine(self.path)
        try:
            db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0047"))
            with prior.begin() as conn:
                self.assertNotIn("silent_device_threshold_s", _settings_columns(conn))
                self.before_schema = _schema(conn)
                # 0044 seeds the singleton row; customize it so the upgrade must keep every value.
                conn.exec_driver_sql(
                    "UPDATE alarm_settings SET entry_delay_s = ?, quiet_start = ?, quiet_end = ?, "
                    "presence_stale_s = ?, enabled_sensors = ? WHERE id = ?", (*_ROW[1:], _ROW[0]))
        finally:
            prior.dispose()
        self.engine, self.sessions = db.init_db(self.path)
        self.addCleanup(self.engine.dispose)

    def test_upgrade_defaults_existing_settings_enforces_bounds_and_downgrade_restores_0047(self):
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            column = _settings_columns(conn)["silent_device_threshold_s"]
            self.assertEqual((column[2], column[3], column[4]), ("INTEGER", 1, "604800"))
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])
            self.assertEqual(conn.exec_driver_sql(
                f"SELECT {_COLUMNS}, silent_device_threshold_s FROM alarm_settings").one(), (*_ROW, 604800))
        for value in (86400, 7776000):
            with self.engine.begin() as conn:
                conn.exec_driver_sql("UPDATE alarm_settings SET silent_device_threshold_s = ?", (value,))
        for value in (86399, 7776001, 86400.5, "seven days", None):
            with self.subTest(value=value), self.assertRaises(IntegrityError), self.engine.begin() as conn:
                conn.exec_driver_sql("UPDATE alarm_settings SET silent_device_threshold_s = ?", (value,))

        self.engine.dispose()
        db.downgrade_db(self.path, "0047")
        prior = db.make_engine(self.path)
        try:
            with prior.connect() as conn:
                self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0047")
                self.assertNotIn("silent_device_threshold_s", _settings_columns(conn))
                self.assertEqual(conn.exec_driver_sql("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(_schema(conn), self.before_schema)
                self.assertEqual(conn.exec_driver_sql(f"SELECT {_COLUMNS} FROM alarm_settings").one(), _ROW)
        finally:
            prior.dispose()

        db.reset_engine_cache()
        reupgraded, _ = db.init_db(self.path)
        self.addCleanup(reupgraded.dispose)
        with reupgraded.connect() as conn:
            self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
            self.assertEqual(conn.exec_driver_sql(
                "SELECT silent_device_threshold_s FROM alarm_settings").scalar_one(), 604800)


if __name__ == "__main__":
    unittest.main()
