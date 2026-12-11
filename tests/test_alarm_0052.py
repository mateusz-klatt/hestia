"""Alembic 0052: one reporting phone per person (#476). Synthetic data only."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from hestia import db
from tests.migration_head import HEAD

_TOKEN = (
    "INSERT INTO budget_receipt_device_tokens (id, owner, actor, device_name, token_hmac, issued_permissions, "
    "created_at, expires_at, hard_expires_at, sliding_written_at, revoked_at) VALUES (?, ?, NULL, 'Synthetic', ?, ?, "
    "1, 2, 3, 1, ?)"
)
_PRESENCE = "INSERT INTO alarm_presence (device_id, username, state, reported_at) VALUES (?, ?, ?, ?)"
_TOKENS = "SELECT id, issued_permissions, revoked_at FROM budget_receipt_device_tokens ORDER BY id"


def _schema(conn):
    return conn.exec_driver_sql(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name").all()


class OneReportingPhone0052MigrationTests(unittest.TestCase):
    def test_upgrade_keeps_the_latest_reporter_and_downgrade_restores_0051(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        path = Path(directory.name) / "one_reporting_phone.db"
        prior = db.make_engine(path)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0051"))
        report = json.dumps(["presence.report"])
        mixed = json.dumps(["budget.view", "presence.report"])
        with prior.begin() as conn:
            before = _schema(conn)
            conn.exec_driver_sql("INSERT INTO users (username, password_hash, role, disabled) "
                                 "VALUES ('owner', 'unused', 'admin', 0), ('spouse', 'unused', 'admin', 0)")
            for device_id, owner, permissions, revoked in (
                ("a-latest", "owner", report, None), ("b-older", "owner", mixed, None),
                ("c-silent", "owner", report, None), ("d-spouse", "spouse", report, None),
                ("e-broken", "owner", "not json", None), ("f-revoked", "owner", report, 5.0),
            ):
                conn.exec_driver_sql(_TOKEN, (device_id, owner, device_id[0] * 64, permissions, revoked))
            for row in (("a-latest", "owner", "home", 9.0), ("b-older", "owner", "away", 4.0),
                        ("c-silent", "owner", None, None), ("d-spouse", "spouse", None, None),
                        ("e-broken", "owner", None, None), ("f-revoked", "owner", None, None),
                        ("g-tokenless", "owner", "away", 1.0)):
                conn.exec_driver_sql(_PRESENCE, row)
        prior.dispose()

        engine, _sessions = db.init_db(path)
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])
            self.assertEqual(conn.exec_driver_sql(
                "SELECT device_id FROM alarm_presence ORDER BY device_id").scalars().all(), ["a-latest", "d-spouse"])
            tokens = conn.exec_driver_sql(
                "SELECT id, issued_permissions, revoked_at, presence_replaced_at IS NOT NULL "
                "FROM budget_receipt_device_tokens ORDER BY id").all()
            replaced_at = conn.exec_driver_sql(
                "SELECT presence_replaced_at FROM budget_receipt_device_tokens WHERE id = 'b-older'").scalar_one()
        self.assertEqual(tokens, [
            ("a-latest", report, None, 0), ("b-older", '["budget.view"]', None, 1),
            ("c-silent", "[]", replaced_at, 1), ("d-spouse", report, None, 0),
            ("e-broken", "[]", replaced_at, 1), ("f-revoked", "[]", 5.0, 1),
        ])
        with engine.begin() as conn:
            with self.assertRaises(Exception):  # one reporting phone per person from now on
                conn.exec_driver_sql(_PRESENCE, ("h-second", "spouse", None, None))
        engine.dispose()
        db.reset_engine_cache()
        db.downgrade_db(path, "0051")
        older = db.make_engine(path)
        with older.connect() as conn:
            self.assertEqual(_schema(conn), before)
            self.assertEqual(conn.exec_driver_sql("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(len(conn.exec_driver_sql(_TOKENS).all()), 6)
        older.dispose()


if __name__ == "__main__":
    unittest.main()
