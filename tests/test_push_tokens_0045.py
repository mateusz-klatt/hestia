"""Alembic 0045 maintains active push-token uniqueness and rolls back to H1."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from hestia import db
from tests.migration_head import HEAD


class PushTokens0045MigrationTests(unittest.TestCase):
    def test_round_trip_preserves_alarm_event_and_enforces_token_constraints(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            self.addCleanup(db.reset_engine_cache)
            prior = db.make_engine(path)
            try:
                db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0044"))
                self.assertFalse(inspect(prior).has_table("push_tokens"))
                with prior.begin() as conn:
                    conn.execute(db.User.__table__.insert().values(username="test-user", password_hash="synthetic"))
                    conn.execute(db.AlarmEventRow.__table__.insert().values(
                        id="test-event", node=1, kind="door", occurred_at=1.0, state="fired",
                    ))
            finally:
                prior.dispose()
            engine, sessions = db.init_db(path)
            with engine.connect() as conn:
                self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
                self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
                self.assertEqual(conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall(), [])
            values = {"username": "test-user", "platform": "ios", "provider": "apns", "token": "a" * 64,
                      "env": "sandbox", "device_install_id": "test-install", "last_seen_at": 4.0}
            with sessions.begin() as session:
                session.add(db.PushToken(**values))
            for invalid in ({"device_install_id": "test-other"}, {"token": "b" * 64}, {"env": None},
                            {"platform": "android", "env": "production"}, {"username": "test-absent"}):
                with self.subTest(invalid=invalid), self.assertRaises(IntegrityError), sessions.begin() as session:
                    session.add(db.PushToken(**(values | invalid)))
            with sessions.begin() as session:
                session.scalar(select(db.PushToken)).revoked_at = 5.0
                session.add(db.PushToken(**values))
            db.downgrade_db(path, "0044")
            before = db.make_engine(path)
            try:
                self.assertFalse(inspect(before).has_table("push_tokens"))
                with before.connect() as conn:
                    self.assertEqual(conn.exec_driver_sql("SELECT id FROM alarm_events").scalar_one(), "test-event")
            finally:
                before.dispose()
            reupgraded, sessions = db.init_db(path)
            with sessions() as session:
                self.assertIsNone(session.scalar(select(db.PushToken)))
                self.assertEqual(session.get(db.AlarmEventRow, "test-event").state, "fired")
            reupgraded.dispose()
