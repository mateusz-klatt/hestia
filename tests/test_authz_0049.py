"""Alembic 0049: dormant foreign ``budget.edit`` grants are removed before they could gain effect (#432)."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command

from hestia import authz, db
from tests.migration_head import HEAD

_USERS = ("owner", "member")
_GRANTS = (
    ("member", "budget.edit", "owner"),  # dormant: self-only before 0.95.0
    ("member", "budget.view", "owner"),
    ("member", "calendar.view", None),
    ("owner", "budget.edit", "owner"),
    ("owner", "budget.view", "owner"),
)
_INSERT = "INSERT INTO permission_grants (username, permission_id, target_owner) VALUES (?, ?, ?)"


class DormantEditGrants0049MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "dormant.db"
        prior = db.make_engine(self.path)
        try:
            db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0048"))
            with prior.begin() as conn:
                for user in _USERS:
                    conn.exec_driver_sql(
                        "INSERT INTO users (username, password_hash, role, budget_owner) VALUES (?, 'unused', ?, ?)",
                        (user, "admin" if user == "owner" else "operator", int(user == "owner")))
                for grant in _GRANTS:
                    conn.exec_driver_sql(_INSERT, grant)
                conn.exec_driver_sql("INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)",
                                     (authz.POLICY_PHASE_KEY, authz.POLICY_PHASE_CUSTOM))
        finally:
            prior.dispose()
        self.engine, self.sessions = db.init_db(self.path)
        self.addCleanup(self.engine.dispose)

    @staticmethod
    def grants(engine):
        with engine.connect() as conn:
            return set(conn.exec_driver_sql(
                "SELECT username, permission_id, target_owner FROM permission_grants").all())

    def test_upgrade_removes_only_the_dormant_grant_and_downgrade_does_not_recreate_it(self):
        kept = set(_GRANTS[1:])
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
        self.assertEqual(self.grants(self.engine), kept)
        with self.sessions() as session:
            self.assertFalse(authz.authorize(session, "member", "budget.edit", owner="owner"))
            self.assertTrue(authz.authorize(session, "member", "budget.view", owner="owner"))
            self.assertTrue(authz.authorize(session, "owner", "budget.edit", owner="owner"))
        self.engine.dispose()
        db.downgrade_db(self.path, "0048")
        prior = db.make_engine(self.path)
        try:
            self.assertEqual(self.grants(prior), kept)
        finally:
            prior.dispose()


if __name__ == "__main__":
    unittest.main()
