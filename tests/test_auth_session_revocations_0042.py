"""Alembic 0042: the session-revocation deny-list table, its CHECKs, index and downgrade."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from hestia import db
from tests.migration_head import HEAD

_REVOCATIONS = db.AuthSessionRevocation.__table__
_INDEX = "ix_auth_session_revocations_expires_at"
_JTI = "synthetic-jti_00000000"


def _row(jti=_JTI, **changes):
    return dict(jti=jti, username="alice", expires_at=1_800_000_000, revoked_at=1_700_000_000.5) | changes


def _tables(conn):
    return {row[0] for row in conn.exec_driver_sql("SELECT name FROM sqlite_schema WHERE type = 'table'")}


class AuthSessionRevocations0042MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "revocations.db"
        prior = db.make_engine(self.path)
        try:
            db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0041"))
            with prior.begin() as conn:
                self.assertNotIn(_REVOCATIONS.name, _tables(conn))
                conn.execute(db.User.__table__.insert(), [
                    dict(username="alice", password_hash="synthetic", credential_generation=3),
                ])
                conn.execute(db.AppMeta.__table__.insert(), [dict(key="auth_session_phase", value="v2")])
        finally:
            prior.dispose()
        self.engine, _ = db.init_db(self.path)
        self.addCleanup(self.engine.dispose)

    def _rejects(self, values):
        with self.assertRaises(IntegrityError):
            with self.engine.begin() as conn:
                # Raw SQL keeps BLOB, text and float values away from SQLAlchemy's type coercion.
                conn.exec_driver_sql(f"INSERT INTO {_REVOCATIONS.name} ({', '.join(values)}) "
                                     f"VALUES ({', '.join('?' * len(values))})", tuple(values.values()))

    def test_upgrade_creates_table_and_index_and_keeps_existing_data(self):
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertIn(_REVOCATIONS.name, _tables(conn))
            self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
            columns = {row[1]: (row[2], row[3], row[5])
                       for row in conn.exec_driver_sql(f"PRAGMA table_info({_REVOCATIONS.name})")}
            self.assertEqual(columns, {"jti": ("VARCHAR", 1, 1), "username": ("VARCHAR", 1, 0),
                                       "expires_at": ("INTEGER", 1, 0), "revoked_at": ("FLOAT", 1, 0)})
            self.assertEqual(conn.exec_driver_sql(f"PRAGMA foreign_key_list({_REVOCATIONS.name})").all(), [])
            self.assertEqual([row[2] for row in conn.exec_driver_sql(f"PRAGMA index_info({_INDEX})")],
                             ["expires_at"])
            self.assertEqual(conn.exec_driver_sql(
                "SELECT username, password_hash, credential_generation FROM users").all(),
                [("alice", "synthetic", 3)])
            self.assertEqual(conn.exec_driver_sql("SELECT key, value FROM app_meta").all(),
                             [("auth_session_phase", "v2")])
            self.assertEqual(conn.exec_driver_sql(f"SELECT count(*) FROM {_REVOCATIONS.name}").scalar_one(), 0)

    def test_migration_ddl_matches_the_model(self):
        fresh = create_engine("sqlite://")
        db.metadata.create_all(fresh, tables=[_REVOCATIONS])
        query = f"SELECT name, sql FROM sqlite_schema WHERE tbl_name = '{_REVOCATIONS.name}' ORDER BY name"
        with fresh.connect() as conn:
            expected = conn.exec_driver_sql(query).all()
        fresh.dispose()
        with self.engine.connect() as conn:
            migrated = conn.exec_driver_sql(query).all()
        normalize = " ".join
        self.assertEqual([(name, normalize((sql or "").split())) for name, sql in migrated],
                         [(name, normalize((sql or "").split())) for name, sql in expected])

    def test_valid_rows_without_a_user_row(self):
        with self.engine.begin() as conn:
            conn.execute(_REVOCATIONS.insert(), [
                _row(),
                # No FK: a row for a username with no account is accepted.
                _row("ABCDEFGHIJKLMNOPQRSTUV", username="former-user", expires_at=1, revoked_at=0),
            ])
            conn.exec_driver_sql("DELETE FROM users WHERE username = 'alice'")
            self.assertEqual(conn.exec_driver_sql(
                f"SELECT jti, username, typeof(expires_at), typeof(revoked_at) FROM {_REVOCATIONS.name} "
                "ORDER BY jti").all(),
                [("ABCDEFGHIJKLMNOPQRSTUV", "former-user", "integer", "real"),
                 (_JTI, "alice", "integer", "real")])

    def test_duplicate_jti_is_rejected(self):
        with self.engine.begin() as conn:
            conn.execute(_REVOCATIONS.insert().values(**_row()))
        self._rejects(_row(username="bob"))

    def test_check_and_not_null_violations(self):
        bad = {
            "jti_short": dict(jti=_JTI[:-1]),
            "jti_long": dict(jti=_JTI + "A"),
            "jti_padding": dict(jti=_JTI[:-2] + "=="),
            "jti_plus": dict(jti=_JTI[:-1] + "+"),
            "jti_slash": dict(jti=_JTI[:-1] + "/"),
            "jti_blob": dict(jti=_JTI.encode()),
            "jti_null": dict(jti=None),
            "jti_nul_trailing": dict(jti=_JTI + "\x00suffix"),
            "jti_nul_inside": dict(jti=_JTI[:10] + "\x00" + _JTI[11:]),
            "username_null": dict(username=None),
            "username_empty": dict(username=""),
            "username_blob": dict(username=b"alice"),
            "username_nul": dict(username="ali\x00ce"),
            "expires_null": dict(expires_at=None),
            "expires_fraction": dict(expires_at=1.5),
            "expires_text": dict(expires_at="soon"),
            "expires_zero": dict(expires_at=0),
            "revoked_null": dict(revoked_at=None),
            "revoked_text": dict(revoked_at="now"),
            "revoked_negative": dict(revoked_at=-1.0),
            "revoked_infinite": dict(revoked_at=float("inf")),
        }
        for label, changes in bad.items():
            with self.subTest(label=label):
                self._rejects(_row(**changes))
        for column in ("username", "expires_at", "revoked_at"):
            with self.subTest(missing=column):
                self._rejects({key: value for key, value in _row().items() if key != column})

    def test_downgrade_drops_table_and_index_only(self):
        with self.engine.begin() as conn:
            conn.execute(_REVOCATIONS.insert().values(**_row()))
        self.engine.dispose()
        db.downgrade_db(self.path, "0041")
        prior = db.make_engine(self.path)
        try:
            with prior.connect() as conn:
                self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0041")
                self.assertNotIn(_REVOCATIONS.name, _tables(conn))
                self.assertIsNone(conn.exec_driver_sql(
                    f"SELECT name FROM sqlite_schema WHERE name = '{_INDEX}'").scalar_one_or_none())
                self.assertEqual(conn.exec_driver_sql("SELECT username FROM users").all(), [("alice",)])
        finally:
            prior.dispose()


if __name__ == "__main__":
    unittest.main()
