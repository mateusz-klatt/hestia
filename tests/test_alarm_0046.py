"""Household presence grant cleanup and rollback."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command

from hestia import db


class HouseholdPresenceMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.engine = db.make_engine(Path(directory.name) / "presence.db")
        self.addCleanup(self.engine.dispose)
        self._migrate(command.upgrade, "0043")

    def _migrate(self, action, revision):
        db._run_sqlite_migration(self.engine, lambda conn: action(db._alembic_config(conn), revision))

    def _seed(self, phase):
        with self.engine.begin() as conn:
            conn.execute(db.User.__table__.insert(), [
                {"username": role, "password_hash": "synthetic", "role": role}
                for role in ("admin", "operator", "viewer")
            ])
            conn.execute(db.AppMeta.__table__.insert().values(key="authz_policy_phase", value=phase))
        self._migrate(command.upgrade, "0045")
        self.push_tokens = [
            {"id": 1, "username": "admin", "platform": "ios", "provider": "apns", "token": "a" * 64,
             "env": "sandbox", "device_install_id": "admin-install", "last_seen_at": 1.0, "revoked_at": None},
            {"id": 2, "username": "viewer", "platform": "android", "provider": "fcm", "token": "synthetic-push",
             "env": None, "device_install_id": "viewer-install", "last_seen_at": 2.0, "revoked_at": 3.0},
        ]
        with self.engine.begin() as conn:
            conn.execute(db.PushToken.__table__.insert(), self.push_tokens)
            if phase == "catalog_custom":
                conn.execute(db.PermissionGrant.__table__.insert().values(
                    username="viewer", permission_id="presence.report",
                ))
            conn.execute(db.PermissionGrant.__table__.insert().values(
                username="viewer", permission_id="calendar.view",
            ))
            conn.execute(db.AlarmPresence.__table__.insert(), [
                {"device_id": f"{role}-phone", "username": role, "state": "home", "reported_at": 1.0}
                for role in ("admin", "operator", "viewer")
            ])
            for index, (device_id, expires_at, revoked_at, scope) in enumerate((
                ("viewer-phone", 4_000_000_000, None, '["presence.report"]'),
                ("expired-phone", 2, None, '["presence.report"]'),
                ("revoked-phone", 4_000_000_000, 2, '["presence.report"]'),
                ("receipt-phone", 4_000_000_000, None, '["budget.receipts.view"]'),
            )):
                conn.exec_driver_sql(   # plain SQL: the model has columns that this revision does not
                    "INSERT INTO budget_receipt_device_tokens (id, owner, actor, device_name, token_hmac, "
                    "created_at, expires_at, hard_expires_at, sliding_written_at, revoked_at, issued_permissions) "
                    "VALUES (?, 'admin', 'viewer', 'Synthetic phone', ?, 1, ?, 4000000001, 1, ?, ?)",
                    (device_id, f"{index:064x}", expires_at, revoked_at, scope),
                )

    def _assert_state(self, reporters, enrolled, revision="0046"):
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), revision)
            # Plain SQL: the model has a column that this revision does not.
            self.assertEqual(conn.exec_driver_sql("SELECT * FROM push_tokens ORDER BY id").mappings().all(),
                             self.push_tokens)
            self.assertEqual(conn.exec_driver_sql("PRAGMA foreign_key_check").all(), [])
            self.assertEqual(set(conn.exec_driver_sql(
                "SELECT username FROM permission_grants WHERE permission_id = 'presence.report'"
            ).scalars()), reporters)
            self.assertEqual(set(conn.exec_driver_sql("SELECT username FROM alarm_presence").scalars()), enrolled)
            self.assertEqual(conn.exec_driver_sql(
                "SELECT username FROM permission_grants WHERE permission_id = 'calendar.view'"
            ).scalar_one(), "viewer")

    def test_compat_upgrade_and_downgrade(self):
        self._seed("catalog_compat")
        self._migrate(command.upgrade, "0046")
        self._assert_state({"admin", "operator"}, {"admin", "operator"})
        self._migrate(command.downgrade, "0045")
        self._assert_state({"admin", "operator", "viewer"}, {"admin", "operator", "viewer"}, "0045")
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql(
                "SELECT device_id, state, reported_at FROM alarm_presence WHERE username = 'viewer'"
            ).all(), [("viewer-phone", None, None)])
        self._migrate(command.upgrade, "0046")
        self._assert_state({"admin", "operator"}, {"admin", "operator"})

    def test_custom_grant_and_enrollment_survive_both_directions(self):
        self._seed("catalog_custom")
        self._migrate(command.upgrade, "0046")
        self._assert_state({"viewer"}, {"admin", "operator", "viewer"})
        self._migrate(command.downgrade, "0045")
        self._assert_state({"viewer"}, {"admin", "operator", "viewer"}, "0045")
