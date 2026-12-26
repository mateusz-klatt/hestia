"""Alembic 0052: one reporting phone per person (#476). Synthetic data only."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from zoneinfo import ZoneInfo

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from hestia import alarm, db
from tests.migration_head import HEAD
from tests.test_alarm import _Registry, stopped_afterwards

_TOKEN = (
    "INSERT INTO budget_receipt_device_tokens (id, owner, actor, device_name, token_hmac, issued_permissions, "
    "created_at, expires_at, hard_expires_at, sliding_written_at, revoked_at) VALUES (?, ?, NULL, 'Synthetic', ?, ?, "
    "?, ?, ?, 1, ?)"
)
_PRESENCE = "INSERT INTO alarm_presence (device_id, username, state, reported_at) VALUES (?, ?, ?, ?)"
_LIVE = 4_000_000_000.0  # far in the future
_REPORT = json.dumps(["presence.report"])
_MIXED = json.dumps(["budget.view", "presence.report"])


def _schema(conn):
    return conn.exec_driver_sql(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name").all()


class OneReportingPhone0052MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "one_reporting_phone.db"
        self.now = time.time()

    def upgrade(self, tokens, enrollments):
        prior = db.make_engine(self.path)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0051"))
        with prior.begin() as conn:
            self.before = _schema(conn)
            for username in ("owner", "spouse", "guest", "visitor", "lodger"):
                conn.exec_driver_sql("INSERT INTO users (username, password_hash, role, disabled) "
                                     "VALUES (?, 'unused', 'admin', 0)", (username,))
            for number, (device_id, owner, permissions, created, expires, revoked) in enumerate(tokens):
                conn.exec_driver_sql(_TOKEN, (device_id, owner, f"{number:064x}", permissions, created, expires,
                                              expires, revoked))
            for row in enrollments:
                conn.exec_driver_sql(_PRESENCE, row)
        prior.dispose()
        engine, sessions = db.init_db(self.path)
        self.addCleanup(engine.dispose)
        return engine, sessions

    def tokens(self, engine):
        with engine.connect() as conn:
            return {row[0]: tuple(row[1:]) for row in conn.exec_driver_sql(
                "SELECT id, issued_permissions, revoked_at IS NOT NULL, presence_replaced_at IS NOT NULL "
                "FROM budget_receipt_device_tokens")}

    def enrolled(self, engine):
        with engine.connect() as conn:
            return conn.exec_driver_sql("SELECT device_id FROM alarm_presence ORDER BY device_id").scalars().all()

    def occupancy(self, sessions, at):
        engine = alarm.AlarmEngine(sessions=sessions, clock=lambda: at, audit=lambda *a, **k: None,
                                   registry=_Registry({}), zone=ZoneInfo("UTC"))
        with sessions.begin() as session:
            occ = engine.occupancy(session)
        return {member["username"]: member["presence"] for member in occ["members"]}, occ["household"]

    def test_the_kept_phone_is_the_one_the_quorum_heard(self):
        fresh, long_ago = self.now - 60, 9.0
        engine, sessions = self.upgrade([
            # owner: a live phone gone silent, and an expired one whose home report is fresh
            ("o-silent", "owner", _MIXED, 1.0, _LIVE, None), ("o-expired", "owner", _REPORT, 1.0, 2.0, None),
            # spouse: an older live phone that reported away, and a newer live one that has not reported yet
            ("s-older", "spouse", _REPORT, fresh - 60, _LIVE, None),
            ("s-newer", "spouse", _REPORT, fresh + 30, _LIVE, None),
            # guest: a revoked phone, a broken scope, a lone credential still scoped, and the phone in use
            ("g-revoked", "guest", _REPORT, fresh, _LIVE, 5.0), ("g-broken", "guest", "not json", 1.0, 2.0, None),
            ("g-scoped", "guest", _MIXED, 1.0, _LIVE, None), ("g-phone", "guest", _REPORT, 1.0, _LIVE, None),
            # lodger: a live phone gone silent, and an expired one that reported away, which never counted as away
            ("l-silent", "lodger", _REPORT, 1.0, _LIVE, None), ("l-expired", "lodger", _REPORT, 1.0, 2.0, None),
        ], [
            ("o-silent", "owner", "home", long_ago), ("o-expired", "owner", "home", fresh),
            ("s-older", "spouse", "away", fresh), ("s-newer", "spouse", None, None),
            ("g-revoked", "guest", "away", fresh), ("g-broken", "guest", None, None),
            ("g-phone", "guest", "away", fresh), ("g-tokenless", "guest", "away", fresh + 1),
            # visitor: nothing left that can report
            ("v-a", "visitor", "home", fresh), ("v-b", "visitor", "home", fresh),
            ("l-silent", "lodger", "away", long_ago), ("l-expired", "lodger", "away", fresh),
        ])
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])
        self.assertEqual(self.enrolled(engine), ["g-phone", "l-silent", "o-silent", "s-newer", "v-a"])
        self.assertEqual(self.tokens(engine), {
            "o-silent": (_MIXED, 0, 0), "o-expired": ("[]", 1, 1),
            "s-older": ("[]", 1, 1), "s-newer": (_REPORT, 0, 0),
            "g-revoked": ("[]", 1, 1), "g-broken": ("[]", 1, 1),
            "g-scoped": ('["budget.view"]', 0, 1), "g-phone": (_REPORT, 0, 0),
            "l-silent": (_REPORT, 0, 0), "l-expired": ("[]", 1, 1),
        })
        with engine.connect() as conn:  # the expired phone's home moved to the owner's phone that can report
            self.assertEqual(conn.exec_driver_sql(
                "SELECT state, reported_at FROM alarm_presence WHERE device_id = 'o-silent'").one(), ("home", fresh))
            self.assertEqual(conn.exec_driver_sql(  # the lodger stays in the quorum as unknown, as before
                "SELECT state, reported_at FROM alarm_presence WHERE device_id = 'l-silent'").one(), (None, fresh))
        # The owner is still home and the spouse not yet known, so Auto does not arm.
        self.assertEqual(self.occupancy(sessions, self.now + 1),
                         ({"guest": "away", "lodger": "unknown", "owner": "home", "spouse": "unknown"}, "unknown"))
        # Up to the deadline the expired phones kept, everyone they kept in the quorum is still in it.
        members, household = self.occupancy(sessions, fresh + alarm.DEFAULT_SILENT_DEVICE_S - 1)
        self.assertEqual((members["lodger"], members["owner"], household), ("unknown", "unknown", "unknown"))
        # Long after the carried report has gone stale, the owner's phone still reports a return home.
        later = self.now + 2 * alarm.DEFAULT_SILENT_DEVICE_S
        engine_at_later = stopped_afterwards(self, alarm.AlarmEngine(
            sessions=sessions, clock=lambda: later, audit=lambda *a, **k: None,
            registry=_Registry({}), zone=ZoneInfo("UTC"),
        ))
        for device_id, username, state in (("o-silent", "owner", "home"), ("s-newer", "spouse", "away"),
                                           ("g-phone", "guest", "away"), ("l-silent", "lodger", "away")):
            engine_at_later.report_presence(device_id, username, state)
        self.assertEqual(self.occupancy(sessions, later),
                         ({"guest": "away", "lodger": "away", "owner": "home", "spouse": "away"}, "occupied"))
        with engine.begin() as conn:  # 0053: several reporting phones per person again
            conn.exec_driver_sql(_PRESENCE, ("g-second", "guest", None, None))

    def test_0053_downgrade_keeps_one_phone_per_person_again(self):
        engine, _sessions = self.upgrade([], [])
        with engine.begin() as conn:
            for number, (device_id, username, created) in enumerate((
                    ("a-older", "owner", 1.0), ("b-newer", "owner", self.now), ("c-spouse", "spouse", self.now))):
                conn.exec_driver_sql(_TOKEN, (device_id, username, f"{number:064x}", _REPORT, created, _LIVE, _LIVE,
                                              None))
                conn.exec_driver_sql(_PRESENCE, (device_id, username, None, None))
        engine.dispose()
        db.reset_engine_cache()
        db.downgrade_db(self.path, "0052")
        older = db.make_engine(self.path)
        with older.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT device_id FROM alarm_presence ORDER BY device_id")
                             .scalars().all(), ["b-newer", "c-spouse"])
            self.assertEqual(conn.exec_driver_sql(
                "SELECT revoked_at IS NOT NULL, presence_replaced_at IS NOT NULL FROM budget_receipt_device_tokens "
                "WHERE id = 'a-older'").one(), (1, 1))
            self.assertIn("CREATE UNIQUE INDEX", conn.exec_driver_sql(
                "SELECT sql FROM sqlite_schema WHERE name = 'ix_alarm_presence_username'").scalar_one())
        older.dispose()

    def test_downgrade_restores_0051_and_keeps_phones_narrowed(self):
        engine, _sessions = self.upgrade([
            ("a-phone", "owner", _MIXED, self.now, _LIVE, None), ("b-phone", "owner", _REPORT, 1.0, _LIVE, None),
        ], [("a-phone", "owner", None, None), ("b-phone", "owner", "away", 2.0)])
        engine.dispose()
        db.reset_engine_cache()
        db.downgrade_db(self.path, "0051")
        older = db.make_engine(self.path)
        with older.connect() as conn:
            self.assertEqual(_schema(conn), self.before)
            self.assertEqual(conn.exec_driver_sql("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(conn.exec_driver_sql(
                "SELECT id, issued_permissions, revoked_at IS NOT NULL FROM budget_receipt_device_tokens "
                "ORDER BY id").all(), [("a-phone", _MIXED, 0), ("b-phone", "[]", 1)])
            self.assertEqual(conn.exec_driver_sql("SELECT device_id FROM alarm_presence").scalars().all(),
                             ["a-phone"])
        older.dispose()


if __name__ == "__main__":
    unittest.main()
