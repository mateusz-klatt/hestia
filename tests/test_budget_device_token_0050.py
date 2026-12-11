"""Alembic 0050: when a budget owner revoked a device."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from hestia import db
from tests.migration_head import HEAD

_INSERT = (
    "INSERT INTO budget_receipt_device_tokens (id, owner, actor, device_name, token_hmac, issued_permissions, "
    "created_at, expires_at, hard_expires_at, sliding_written_at) "
    "VALUES ('device-1', 'owner', 'owner', 'Synthetic phone', ?, '[]', 1, 2, 3, 1)"
)
_ROW = "SELECT id, owner, device_name, token_hmac, revoked_at FROM budget_receipt_device_tokens"


def _schema(conn):
    return conn.exec_driver_sql(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name").all()


class DeviceTokenOwnerRevoke0050MigrationTests(unittest.TestCase):
    def test_upgrade_keeps_devices_and_downgrade_restores_0049(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        path = Path(directory.name) / "owner_revoke.db"
        prior = db.make_engine(path)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0049"))
        with prior.begin() as conn:
            before = _schema(conn)
            conn.exec_driver_sql("INSERT INTO users (username, password_hash, role, disabled) "
                                 "VALUES ('owner', 'unused', 'admin', 0), ('bystander', 'unused', 'viewer', 0)")
            conn.exec_driver_sql(_INSERT, ("a" * 64,))
            row = conn.exec_driver_sql(_ROW).one()
        prior.dispose()

        for barred in (False, True):   # upgrade, downgrade, upgrade and downgrade again
            engine, _sessions = db.init_db(path)
            with engine.connect() as conn:
                self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
                self.assertEqual(compare_metadata(MigrationContext.configure(
                    conn, opts={"compare_type": True}), db.metadata), [])
                self.assertEqual(conn.exec_driver_sql(_ROW).one(), row)
                self.assertEqual(conn.exec_driver_sql(
                    "SELECT owner_revoked_at FROM budget_receipt_device_tokens").scalar_one(), None)
            with engine.begin() as conn:
                if barred:
                    conn.exec_driver_sql("UPDATE budget_receipt_device_tokens SET owner_revoked_at = 2")
            engine.dispose()
            db.reset_engine_cache()
            db.downgrade_db(path, "0049")
            older = db.make_engine(path)
            with older.connect() as conn:
                self.assertEqual(_schema(conn), before)
                self.assertEqual(conn.exec_driver_sql(_ROW).one(), row)
                self.assertEqual(conn.exec_driver_sql("PRAGMA integrity_check").fetchall(), [("ok",)])
                # Older code would let the revoked member's sessions back in, so they are signed out.
                self.assertEqual(conn.exec_driver_sql(
                    "SELECT username, credential_generation FROM users ORDER BY username").all(),
                    [("bystander", 0), ("owner", int(barred))])
            older.dispose()
            db.reset_engine_cache()


if __name__ == "__main__":
    unittest.main()
