"""Alembic 0047 creates the MCP connector tables, enforces their constraints and rolls back."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from hestia import db
from tests.migration_head import HEAD

_TABLES = ("mcp_oauth_clients", "mcp_oauth_requests", "mcp_oauth_grants", "mcp_oauth_codes", "mcp_oauth_tokens")


class McpOAuth0047MigrationTests(unittest.TestCase):
    def test_round_trip_and_constraints(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            self.addCleanup(db.reset_engine_cache)
            prior = db.make_engine(path)
            try:
                db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0046"))
                self.assertFalse(any(inspect(prior).has_table(table) for table in _TABLES))
                with prior.begin() as conn:
                    conn.execute(db.User.__table__.insert().values(username="test-user", password_hash="synthetic"))
            finally:
                prior.dispose()
            engine, sessions = db.init_db(path)
            with engine.connect() as conn:
                self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
                self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
            client = {"client_id": "test-client", "name": "Synthetic", "secret_hash": "0" * 64,
                      "auth_method": "client_secret_post", "redirect_uris": "[]", "scopes": "offline_access",
                      "created_by": "test-user", "created_at": 1.0}
            grant = {"id": "test-grant", "client_id": "test-client", "username": "test-user",
                     "scopes": "offline_access", "resource": "https://hestia.example.test/api/mcp",
                     "created_at": 1.0}
            token = {"token_hash": "1" * 64, "grant_id": "test-grant", "kind": "access", "family_id": "f",
                     "scopes": "offline_access", "created_at": 1.0, "expires_at": 2.0}
            with sessions.begin() as session:
                session.add(db.McpOAuthClient(**client))
                session.flush()
                session.add(db.McpOAuthGrant(**grant))
                session.flush()
                session.add(db.McpOAuthToken(**token))
                session.add(db.McpOAuthCode(code_hash="2" * 64, grant_id="test-grant", redirect_uri="https://x.test/",
                                            code_challenge="c", expires_at=2.0))
                session.add(db.McpOAuthRequest(id_hash="3" * 64, client_id="test-client",
                                               redirect_uri="https://x.test/", scopes="offline_access",
                                               code_challenge="c", resource="r", created_at=1.0, expires_at=2.0))
            for model, values in ((db.McpOAuthClient, {**client, "client_id": "c2", "auth_method": "none"}),
                                  (db.McpOAuthToken, {**token, "token_hash": "4" * 64, "kind": "id"}),
                                  (db.McpOAuthGrant, {**grant, "id": "g2", "username": "test-absent"})):
                with self.subTest(model=model), self.assertRaises(IntegrityError), sessions.begin() as session:
                    session.add(model(**values))
            with sessions.begin() as session:
                session.delete(session.get(db.User, "test-user"))
            with sessions() as session:
                self.assertIsNone(session.get(db.McpOAuthGrant, "test-grant"))
                self.assertIsNone(session.get(db.McpOAuthToken, "1" * 64))
            db.downgrade_db(path, "0046")
            before = db.make_engine(path)
            try:
                self.assertFalse(any(inspect(before).has_table(table) for table in _TABLES))
            finally:
                before.dispose()
            reupgraded, sessions = db.init_db(path)
            with sessions() as session:
                self.assertIsNone(session.get(db.McpOAuthClient, "test-client"))
            reupgraded.dispose()
