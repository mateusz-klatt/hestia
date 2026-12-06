"""Alembic 0043: nullable match_references_key_id on budget_mortgage_schedules (#373)."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy.exc import IntegrityError

from hestia import db
from tests.migration_head import HEAD

_LEGACY = [{"hash": sha256(b"1234567890").hexdigest(), "last4": "7890"}]


def _schema(conn):
    return conn.exec_driver_sql(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name").all()


def _schedule_columns(conn):
    return {row[1]: row for row in conn.exec_driver_sql("PRAGMA table_info(budget_mortgage_schedules)")}


class MortgageReferenceKeyId0043MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "mortgage_reference_key_id.db"
        prior = db.make_engine(self.path)
        try:
            db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0042"))
            with prior.begin() as conn:
                self.assertNotIn("match_references_key_id", _schedule_columns(conn))
                self.before_schema = _schema(conn)
                conn.execute(db.User.__table__.insert().values(username="owner-a", password_hash="synthetic"))
                conn.exec_driver_sql(
                    "INSERT INTO budget_mortgage_schedules "
                    "(id, owner, label, amount, currency, due_day, start_date, remind_days_before, "
                    "destination_kind, enabled, match_references, version, created_at, updated_at) "
                    "VALUES ('legacy', 'owner-a', 'Synthetic loan', '100', 'PLN', 5, '2026-01-01', 5, "
                    "'owner_inbox', 1, ?, 1, 1, 1)", (json.dumps(_LEGACY),))
                conn.execute(db.BudgetMortgagePayment.__table__.insert().values(
                    schedule_id="legacy", month="2026-01", owner="owner-a", marked_at=1))
        finally:
            prior.dispose()
        self.engine, self.sessions = db.init_db(self.path)
        self.addCleanup(self.engine.dispose)

    def test_upgrade_adds_a_null_key_id_keeps_legacy_references_and_downgrade_removes_it(self):
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            columns = _schedule_columns(conn)
            self.assertEqual((columns["match_references_key_id"][2], columns["match_references_key_id"][3]),
                             ("VARCHAR(16)", 0))
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])
            table_sql = conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE name = 'budget_mortgage_schedules'").scalar_one()
            self.assertIn("ck_budget_mortgage_schedules_match_references_key_id", table_sql)
            self.assertEqual(conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(conn.exec_driver_sql(
                "SELECT count(*) FROM budget_mortgage_payments").scalar_one(), 1)
            stored, key_id = conn.exec_driver_sql(
                "SELECT match_references, match_references_key_id FROM budget_mortgage_schedules").one()
            self.assertEqual((json.loads(stored), key_id), (_LEGACY, None))

        with self.sessions.begin() as session:
            session.get(db.BudgetMortgageSchedule, "legacy").match_references_key_id = "0123456789abcdef"
        with self.assertRaises(IntegrityError), self.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE budget_mortgage_schedules SET match_references_key_id = 'NOT-A-KEY-ID-XYZ'")

        self.engine.dispose()
        db.downgrade_db(self.path, "0042")
        prior = db.make_engine(self.path)
        try:
            with prior.connect() as conn:
                self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0042")
                self.assertNotIn("match_references_key_id", _schedule_columns(conn))
                self.assertEqual(conn.exec_driver_sql("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(_schema(conn), self.before_schema)
                self.assertEqual(conn.exec_driver_sql(
                    "SELECT schedule_id, month FROM budget_mortgage_payments").one(), ("legacy", "2026-01"))
                row = conn.exec_driver_sql("SELECT id, label, match_references FROM budget_mortgage_schedules").one()
                self.assertEqual((row[0], row[1], json.loads(row[2])), ("legacy", "Synthetic loan", _LEGACY))
        finally:
            prior.dispose()

        db.reset_engine_cache()
        reupgraded, _ = db.init_db(self.path)
        self.addCleanup(reupgraded.dispose)
        with reupgraded.connect() as conn:
            self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
            self.assertIsNone(conn.exec_driver_sql(
                "SELECT match_references_key_id FROM budget_mortgage_schedules").scalar_one())


if __name__ == "__main__":
    unittest.main()
