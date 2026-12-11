"""Alembic 0044: away-alarm presence, mode, settings, and events."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy.exc import IntegrityError

from hestia import db
from hestia.budget.device_token import _issued_mask
from tests.migration_head import HEAD


def _schema(conn):
    return conn.exec_driver_sql(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name").all()


class AwayAlarm0044MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "away_alarm.db"
        prior = db.make_engine(self.path)
        try:
            db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0043"))
            with prior.begin() as conn:
                self.assertIsNone(conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE name='alarm_presence'").scalar())
                self.before_schema = _schema(conn)
                conn.execute(db.User.__table__.insert().values(username="owner-a", password_hash="synthetic"))
                conn.execute(db.User.__table__.insert().values(username="owner-b", password_hash="synthetic"))
        finally:
            prior.dispose()
        self.engine, self.sessions = db.init_db(self.path)
        self.addCleanup(self.engine.dispose)

    def test_upgrade_creates_tables_defaults_and_downgrade_restores_0043(self):
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])
            self.assertEqual(conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall(), [])
            mode, actor, at = conn.exec_driver_sql("SELECT mode, set_by, set_at FROM alarm_mode").one()
            self.assertEqual((mode, actor, at), ("auto", None, 0))
            delay, start, end, stale, sensors = conn.exec_driver_sql(
                "SELECT entry_delay_s, quiet_start, quiet_end, presence_stale_s, enabled_sensors "
                "FROM alarm_settings").one()
            self.assertEqual((delay, start, end, stale, sensors), (30, 1380, 360, 86400, None))

        with self.sessions.begin() as session:
            session.add(db.AlarmPresence(
                device_id="phone-1", username="owner-a", state="away", reported_at=1.0,
            ))
            session.add(db.AlarmPresence(device_id="enrolled", username="owner-b"))  # one phone each (#476)
            session.add(db.AlarmEventRow(
                id="evt-1", node=18, kind="door", occurred_at=1.0, state="pending", fire_at=2.0,
            ))
        with self.assertRaises(IntegrityError), self.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO alarm_presence (device_id, username, state, reported_at) "
                "VALUES ('phone-2', 'owner-a', 'orbit', 1)")
        with self.assertRaises(IntegrityError), self.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO alarm_events (id, node, kind, occurred_at, state) "
                "VALUES ('evt-2', 18, 'smoke', 1, 'pending')")
        with self.assertRaises(IntegrityError), self.engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO alarm_mode (id, mode, set_at) VALUES (2, 'auto', 0)")
        with self.assertRaises(IntegrityError), self.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE alarm_settings SET quiet_start = 1440 WHERE id = 1")

        self.engine.dispose()
        db.downgrade_db(self.path, "0043")
        prior = db.make_engine(self.path)
        try:
            with prior.connect() as conn:
                self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0043")
                self.assertIsNone(conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE name='alarm_presence'").scalar())
                self.assertEqual(conn.exec_driver_sql("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(_schema(conn), self.before_schema)
        finally:
            prior.dispose()

        db.reset_engine_cache()
        reupgraded, _ = db.init_db(self.path)
        self.addCleanup(reupgraded.dispose)
        with reupgraded.connect() as conn:
            self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
            self.assertEqual(conn.exec_driver_sql("SELECT mode FROM alarm_mode").scalar_one(), "auto")

    def test_upgrade_inserts_manager_alarm_grants_in_catalog_compat(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "compat.db"
        prior = db.make_engine(path)
        try:
            db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0043"))
            with prior.begin() as conn:
                conn.execute(db.User.__table__.insert().values(
                    username="boss", password_hash="synthetic", role="admin",
                ))
                conn.execute(db.User.__table__.insert().values(
                    username="viewer", password_hash="synthetic", role="viewer",
                ))
                conn.execute(db.AppMeta.__table__.insert().values(
                    key="authz_policy_phase", value="catalog_compat",
                ))
                conn.execute(db.PermissionGrant.__table__.insert().values(
                    username="boss", permission_id="ioc.view", target_owner=None,
                ))
        finally:
            prior.dispose()
        engine = db.make_engine(path)
        self.addCleanup(engine.dispose)
        db._run_sqlite_migration(engine, lambda conn: command.upgrade(db._alembic_config(conn), "0044"))
        with engine.connect() as conn:
            grants = {
                (row.username, row.permission_id)
                for row in conn.exec_driver_sql(
                    "SELECT username, permission_id FROM permission_grants "
                    "WHERE permission_id IN ('alarm.view', 'alarm.control')"
                )
            }
            self.assertEqual(grants, {("boss", "alarm.view"), ("boss", "alarm.control")})
            reporting = {
                row.username
                for row in conn.exec_driver_sql(
                    "SELECT username FROM permission_grants WHERE permission_id = 'presence.report'"
                )
            }
            self.assertEqual(reporting, {"boss", "viewer"})
            leftover = conn.exec_driver_sql(
                "SELECT permission_id FROM permission_grants WHERE username = 'boss' AND permission_id = 'ioc.view'"
            ).scalar_one()
            self.assertEqual(leftover, "ioc.view")
        engine.dispose()
        db.reset_engine_cache()
        db.downgrade_db(path, "0043")
        prior = db.make_engine(path)
        self.addCleanup(prior.dispose)
        with prior.connect() as conn:
            leftover = {
                (row.username, row.permission_id)
                for row in conn.exec_driver_sql(
                    "SELECT username, permission_id FROM permission_grants "
                    "WHERE permission_id IN ('alarm.view', 'alarm.control', 'presence.report', 'ioc.view')"
                )
            }
            self.assertEqual(leftover, {("boss", "ioc.view")})

    def test_downgrade_preserves_budget_scopes_on_enrolled_tokens(self):
        budget = ["budget.receipts.view", "budget.view"]
        masks = {
            "mixed": json.dumps([*budget, "presence.report"]),
            "presence-only": '["presence.report"]',
            "budget-only": json.dumps(budget),
            "legacy": None,
            "malformed": '{"scope":"presence.report"}',
            "truncated": '["presence.report"',
        }
        with self.sessions.begin() as session:
            for index, (token_id, mask) in enumerate(masks.items()):
                session.add(db.BudgetReceiptDeviceToken(
                    id=token_id, owner="owner-a", actor="owner-a", device_name="Synthetic phone",
                    token_hmac=f"{index:064x}", created_at=1, expires_at=2, hard_expires_at=3,
                    sliding_written_at=1, issued_permissions=mask,
                ))
        db.downgrade_db(self.path, "0043")
        prior = db.make_engine(self.path)
        self.addCleanup(prior.dispose)
        with prior.connect() as conn:   # plain SQL: the model has columns that 0043 does not
            rows = {row.id: row for row in conn.exec_driver_sql(
                "SELECT id, issued_permissions FROM budget_receipt_device_tokens")}
        self.assertEqual(_issued_mask(rows["mixed"]), frozenset(budget))
        self.assertEqual(rows["presence-only"].issued_permissions, "[]")
        for token_id in ("budget-only", "legacy", "malformed", "truncated"):
            self.assertEqual(rows[token_id].issued_permissions, masks[token_id])


if __name__ == "__main__":
    unittest.main()
