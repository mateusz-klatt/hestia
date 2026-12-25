"""Migration 0065 adds ``budget_receipts.date_assumed`` and keeps pre-0065 writes working."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect, text

from hestia import db

_PRIOR = "0064"
_TABLE = "budget_receipts"


class ReceiptDateAssumedMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "receipt_date_assumed.db"

    def _columns(self, engine):
        return {column["name"]: column for column in inspect(engine).get_columns(_TABLE)}

    def test_upgrade_from_0064_keeps_rows_and_allows_pre_0065_inserts(self):
        prior = db.make_engine(self.path)
        try:
            db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), _PRIOR))
            self.assertNotIn("date_assumed", self._columns(prior))
            with prior.begin() as conn:
                conn.execute(text("INSERT INTO users (username, password_hash) VALUES ('owner', 'synthetic')"))
                conn.execute(text(
                    "INSERT INTO budget_receipts (id, owner, receipt_kind, receipt_date, total_amount, currency, "
                    "payment_method, status, source_kind, version, created_at, updated_at) "
                    "VALUES ('old-draft', 'owner', 'purchase', '2026-12-20', '10.00', 'PLN', 'card', "
                    "'draft', 'live_text', 1, 1.0, 1.0)"
                ))
                conn.execute(text(
                    "INSERT INTO budget_receipts (id, owner, receipt_kind, receipt_date, total_amount, currency, "
                    "payment_method, status, source_kind, version, created_at, updated_at) "
                    "VALUES ('old-confirmed', 'owner', 'purchase', '2026-12-19', '20.00', 'PLN', 'card', "
                    "'confirmed', 'live_text', 2, 1.0, 2.0)"
                ))
        finally:
            prior.dispose()
        engine, sessions = db.init_db(self.path)
        with engine.connect() as conn:
            self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
        column = self._columns(engine)["date_assumed"]
        self.assertFalse(column["nullable"])
        with sessions() as session:
            self.assertIs(session.get(db.BudgetReceipt, "old-draft").date_assumed, False)
            self.assertIs(session.get(db.BudgetReceipt, "old-confirmed").date_assumed, False)
        # Simulate a rollback server built before 0065 inserting a row without mentioning date_assumed.
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO budget_receipts (id, owner, receipt_kind, receipt_date, total_amount, currency, "
                "payment_method, status, source_kind, version, created_at, updated_at) "
                "VALUES ('pre-0065-write', 'owner', 'purchase', '2026-12-21', '15.00', 'PLN', 'card', "
                "'draft', 'live_text', 1, 3.0, 3.0)"
            ))
        with sessions() as session:
            self.assertIs(session.get(db.BudgetReceipt, "pre-0065-write").date_assumed, False)

    def test_downgrade_and_reupgrade_keep_rows_and_integrity(self):
        engine, sessions = db.init_db(self.path)
        with sessions.begin() as session:
            session.add(db.User(username="owner", password_hash="synthetic"))
            session.flush()
            session.add(db.BudgetReceipt(
                id="assumed-draft", owner="owner", receipt_kind="purchase", receipt_date="2026-12-25",
                date_assumed=True, total_amount="12.50", currency="PLN", payment_method="card",
                status="draft", source_kind="live_text", version=1, created_at=1.0, updated_at=1.0,
            ))
        self.assertIn("date_assumed", self._columns(engine))
        db.downgrade_db(self.path, _PRIOR)
        prior = db.make_engine(self.path)
        try:
            self.assertNotIn("date_assumed", self._columns(prior))
            with prior.connect() as conn:
                self.assertEqual(conn.execute(text("PRAGMA integrity_check")).scalar_one(), "ok")
                self.assertEqual(conn.execute(text("PRAGMA foreign_key_check")).all(), [])
                self.assertEqual(
                    conn.execute(text("SELECT receipt_date FROM budget_receipts WHERE id = 'assumed-draft'")).scalar_one(),
                    "2026-12-25",
                )
        finally:
            prior.dispose()
        _, sessions = db.init_db(self.path)
        with sessions() as session:
            row = session.get(db.BudgetReceipt, "assumed-draft")
            self.assertIsNotNone(row)
            self.assertIs(row.date_assumed, False)


if __name__ == "__main__":
    unittest.main()
