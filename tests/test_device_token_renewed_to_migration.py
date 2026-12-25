"""Migration 0064 adds ``budget_receipt_device_tokens.renewed_to_id`` and rolls back cleanly."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect, text

from hestia import db

_PRIOR = "0063"
_TABLE = "budget_receipt_device_tokens"
_INDEX = "ix_budget_receipt_device_tokens_renewed_to"


class DeviceTokenRenewedToMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "renewed.db"

    def _columns(self, engine):
        return {column["name"] for column in inspect(engine).get_columns(_TABLE)}

    def _indexes(self, engine):
        return {index["name"] for index in inspect(engine).get_indexes(_TABLE)}

    def test_upgrade_from_0063_matches_metadata_and_keeps_existing_rows(self):
        prior = db.make_engine(self.path)
        try:
            db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), _PRIOR))
            self.assertNotIn("renewed_to_id", self._columns(prior))
            with prior.begin() as conn:
                conn.execute(text("INSERT INTO users (username, password_hash) VALUES ('member', 'synthetic')"))
                conn.execute(text(
                    f"INSERT INTO {_TABLE} (id, owner, device_name, token_hmac, created_at, expires_at, "
                    "hard_expires_at, sliding_written_at) "
                    f"VALUES ('old', 'member', 'Phone', '{'a' * 64}', 1.0, 2.0, 3.0, 1.0)"
                ))
        finally:
            prior.dispose()
        engine, sessions = db.init_db(self.path)
        with engine.connect() as conn:
            self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
        self.assertIn("renewed_to_id", self._columns(engine))
        self.assertIn(_INDEX, self._indexes(engine))
        with sessions() as session:
            row = session.get(db.BudgetReceiptDeviceToken, "old")
            self.assertIsNone(row.renewed_to_id)

    def test_downgrade_drops_index_and_column_and_deleting_successor_sets_null(self):
        _, sessions = db.init_db(self.path)
        with sessions.begin() as session:
            session.add(db.User(username="member", password_hash="synthetic"))
            session.flush()
            session.add_all((
                db.BudgetReceiptDeviceToken(
                    id="ended", owner="member", device_name="Phone", token_hmac="b" * 64,
                    created_at=1.0, expires_at=2.0, hard_expires_at=3.0, sliding_written_at=1.0,
                ),
                db.BudgetReceiptDeviceToken(
                    id="next", owner="member", device_name="Phone", token_hmac="c" * 64,
                    created_at=2.0, expires_at=5.0, hard_expires_at=6.0, sliding_written_at=2.0,
                ),
            ))
            session.flush()
            session.get(db.BudgetReceiptDeviceToken, "ended").renewed_to_id = "next"
        with sessions.begin() as session:
            session.delete(session.get(db.BudgetReceiptDeviceToken, "next"))
        with sessions() as session:
            self.assertIsNone(session.get(db.BudgetReceiptDeviceToken, "ended").renewed_to_id)
        db.downgrade_db(self.path, _PRIOR)
        prior = db.make_engine(self.path)
        try:
            self.assertNotIn("renewed_to_id", self._columns(prior))
            self.assertNotIn(_INDEX, self._indexes(prior))
        finally:
            prior.dispose()
        engine, sessions = db.init_db(self.path)
        self.assertIn("renewed_to_id", self._columns(engine))
        self.assertIn(_INDEX, self._indexes(engine))
        with sessions() as session:
            self.assertIsNotNone(session.get(db.BudgetReceiptDeviceToken, "ended"))


if __name__ == "__main__":
    unittest.main()
