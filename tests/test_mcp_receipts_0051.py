"""Alembic 0051 adds the MCP receipt submissions and rolls back."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import IntegrityError

from hestia import db
from tests.migration_head import HEAD

_TABLE = "mcp_receipt_submissions"


class McpReceipts0051MigrationTests(unittest.TestCase):
    def test_round_trip_and_constraints(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            self.addCleanup(db.reset_engine_cache)
            prior = db.make_engine(path)
            try:
                db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0050"))
                self.assertFalse(inspect(prior).has_table(_TABLE))
            finally:
                prior.dispose()
            engine, sessions = db.init_db(path)
            with engine.connect() as conn:
                self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
                self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
            values = {"client_id": "test-client", "actor": "test-user", "owner": "test-user", "fingerprint": "f",
                      "receipt_id": "absent", "created_at": 1.0}
            with sessions.begin() as session:
                session.add(db.User(username="test-user", password_hash="synthetic"))
                session.add(db.McpOAuthClient(client_id="test-client", name="Synthetic", secret_hash="0" * 64,
                                              auth_method="client_secret_post", redirect_uris="[]", scopes="",
                                              created_by="test-user", created_at=1.0))
                session.flush()
                for key_hash in (None, None, "k"):
                    session.add(db.McpReceiptSubmission(**values, key_hash=key_hash))
            with self.assertRaises(IntegrityError), sessions.begin() as session:
                session.add(db.McpReceiptSubmission(**values, key_hash="k"))
            with sessions.begin() as session:
                session.delete(session.get(db.User, "test-user"))
            with sessions() as session:
                self.assertEqual(session.scalar(select(func.count()).select_from(db.McpReceiptSubmission)), 0)
            write = "hestia.receipts.write"
            with sessions.begin() as session:
                session.add(db.AppMeta(key="mcp_receipt_fingerprint_key", value="00"))
                session.get(db.McpOAuthClient, "test-client").scopes = f"hestia.budget.read {write} offline_access"
                for number, scopes in enumerate((write, f"offline_access {write}", "hestia.budget.read")):
                    session.add(db.McpOAuthRequest(id_hash=str(number), client_id="test-client", scopes=scopes,
                                                   redirect_uri="https://x.test/", code_challenge="c", resource="r",
                                                   created_at=1.0, expires_at=2.0))
            db.downgrade_db(path, "0050")
            before = db.make_engine(path)
            try:
                self.assertFalse(inspect(before).has_table(_TABLE))
                with before.connect() as conn:
                    self.assertEqual(conn.execute(select(db.McpOAuthClient.scopes)).scalars().all(),
                                     ["hestia.budget.read offline_access"])
                    self.assertEqual(conn.execute(select(db.McpOAuthRequest.scopes)).scalars().all(),
                                     ["hestia.budget.read"])
                    self.assertIsNone(conn.execute(select(db.AppMeta.value).where(
                        db.AppMeta.key == "mcp_receipt_fingerprint_key")).scalar())
            finally:
                before.dispose()
            db.init_db(path)[0].dispose()
