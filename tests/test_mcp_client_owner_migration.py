"""The migration that adds the owner of a connector client keeps old rows open to everybody and rolls back safely."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect, select, text

from hestia import db

_PRIOR = "0062"
_CLIENTS = "mcp_oauth_clients"


def _client(client_id, **values):
    return db.McpOAuthClient(client_id=client_id, name="Synthetic", secret_hash="0" * 64,
                             auth_method="client_secret_post", redirect_uris="[]", scopes="hestia.budget.read",
                             created_by="member", created_at=1.0, **values)


def _connection(client_id, **values):
    """A grant of ``client_id`` with one access token."""
    return (db.McpOAuthGrant(id=client_id, client_id=client_id, username="member", scopes="hestia.budget.read",
                             resource="r", created_at=1.0, **values),
            db.McpOAuthToken(token_hash=client_id, grant_id=client_id, kind="access", family_id="f",
                             scopes="hestia.budget.read", created_at=1.0, expires_at=2.0,
                             revoked_at=values.get("revoked_at")))


class McpClientOwnerMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "owner.db"

    def _columns(self, engine):
        return {column["name"] for column in inspect(engine).get_columns(_CLIENTS)}

    def test_existing_clients_stay_open_to_everybody(self):
        prior = db.make_engine(self.path)
        try:
            db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), _PRIOR))
            self.assertNotIn("owner", self._columns(prior))
            with prior.begin() as conn:
                conn.execute(text(
                    f"INSERT INTO {_CLIENTS} (client_id, name, secret_hash, auth_method, redirect_uris, scopes, "
                    "created_by, created_at) VALUES ('old', 'Synthetic', 'h', 'client_secret_post', '[]', '', "
                    "'somebody', 1.0)"))
        finally:
            prior.dispose()
        engine, sessions = db.init_db(self.path)
        with engine.connect() as conn:
            self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
        with sessions() as session:
            row = session.get(db.McpOAuthClient, "old")
            self.assertEqual((row.owner, row.revoked_at), (None, None))

    def test_downgrade_revokes_what_belongs_to_a_member_and_nothing_else(self):
        _, sessions = db.init_db(self.path)
        with sessions.begin() as session:
            session.add(db.User(username="member", password_hash="synthetic"))
            session.flush()
            session.add_all((_client("own", owner="member"), _client("ended", owner="member", revoked_at=5.0),
                             _client("shared")))
            session.flush()
            grants, tokens = zip(_connection("own"), _connection("shared"),
                                 _connection("ended", revoked_at=5.0, revoked_reason="user_revoked"))
            session.add_all(grants)
            session.flush()
            session.add_all(tokens)
        db.downgrade_db(self.path, _PRIOR)
        prior = db.make_engine(self.path)
        try:
            self.assertNotIn("owner", self._columns(prior))
            with prior.connect() as conn:
                for table, key in ((db.McpOAuthClient, "client_id"), (db.McpOAuthGrant, "id"),
                                   (db.McpOAuthToken, "token_hash")):
                    revoked = dict(conn.execute(select(getattr(table, key), table.revoked_at)).all())
                    with self.subTest(table=table.__tablename__):
                        self.assertIsNone(revoked["shared"])
                        self.assertEqual(revoked["ended"], 5.0)
                        self.assertGreater(revoked["own"], 1_000_000_000)
                self.assertEqual(
                    dict(conn.execute(select(db.McpOAuthGrant.id, db.McpOAuthGrant.revoked_reason)).all()),
                    {"own": "client_revoked", "shared": None, "ended": "user_revoked"})
        finally:
            prior.dispose()
        _, sessions = db.init_db(self.path)
        with sessions() as session:
            self.assertEqual(set(session.scalars(select(db.McpOAuthClient.owner))), {None})
            self.assertIsNotNone(session.get(db.McpOAuthClient, "own").revoked_at)

    def test_a_deleted_account_takes_its_clients_along(self):
        _, sessions = db.init_db(self.path)
        with sessions.begin() as session:
            session.add(db.User(username="member", password_hash="synthetic"))
            session.flush()
            session.add_all((_client("own", owner="member"), _client("shared")))
        with sessions.begin() as session:
            session.delete(session.get(db.User, "member"))
        with sessions() as session:
            self.assertEqual(session.scalars(select(db.McpOAuthClient.client_id)).all(), ["shared"])


if __name__ == "__main__":
    unittest.main()
