"""One balance per account and day, from made-up banks (#627)."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError

from hestia import db
from hestia.budget import store
from hestia.budget.balance_history import record_day
from hestia.budget.normalize import AccountFailure, AccountSnapshot, Snapshot
from hestia.budget.store import BudgetStore, BudgetStoreError
from tests.migration_head import HEAD
from tests.test_budget_store import configuration, prepare_selected, transaction


def at(text):
    return datetime.fromisoformat(text).timestamp()


def balance(amount, balance_type="ITAV", currency="PLN", reference_date=None):
    return {"name": "Synthetic", "balance_type": balance_type, "reference_date": reference_date,
            "balance_amount": {"amount": amount, "currency": currency}}


class DailyBalanceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        _, self.sessions = db.init_db(Path(directory.name) / "balances.db")
        with self.sessions.begin() as session:
            session.add(db.User(username="owner", password_hash="unused", role="admin"))
        self.store = BudgetStore(self.sessions, clock=lambda: self.now)
        self.now = at("2026-11-20T08:00:00+01:00")
        prepare_selected(self.store, configuration())
        self.account_id, = (row["id"] for row in self.store.accounts("owner"))

    def read(self, when, *balances, **changes):
        """One sync at ``when``, in which the bank tells these balances."""
        self.now = at(when)
        account = AccountSnapshot(**{"identification_hash": "synthetic-hash", "balances": balances,
                                     "transactions": (transaction(),), **changes})
        self.store.commit_snapshot("bank", Snapshot(self.now + 86400, (account,), "2026-01-01", "2026-12-31"))

    def rows(self):
        row = db.BudgetBalanceDay
        with self.sessions() as session:
            return [tuple(found) for found in session.execute(select(
                row.day, row.balance_type, row.currency, row.amount, row.reference_date, row.fetched_at,
            ).order_by(row.day, row.balance_type, row.currency))]

    def test_the_last_balance_of_each_day_stays(self):
        self.read("2026-11-20T08:00:00+01:00", balance("100.5", reference_date="2026-11-19"))
        self.read("2026-11-20T20:00:00+01:00", balance("80", reference_date="2026-11-20"))
        self.read("2026-11-22T08:00:00+01:00", balance("-3.25"))
        self.assertEqual(self.rows(), [
            ("2026-11-20", "ITAV", "PLN", "80", "2026-11-20", at("2026-11-20T20:00:00+01:00")),
            ("2026-11-22", "ITAV", "PLN", "-3.25", None, at("2026-11-22T08:00:00+01:00"))])

    def test_a_day_begins_at_midnight_in_warsaw(self):
        for when, day in (("2026-11-30T22:59:59+00:00", "2026-11-30"), ("2026-11-30T23:00:00+00:00", "2026-12-01"),
                          ("2026-06-30T21:59:59+00:00", "2026-06-30"), ("2026-06-30T22:00:00+00:00", "2026-07-01")):
            with self.subTest(when=when):
                self.read(when, balance("1"))
                self.assertIn((day, "ITAV", "PLN", "1", None, at(when)), self.rows())
        self.assertEqual(len(self.rows()), 4)

    def test_every_type_and_currency_has_its_own_row(self):
        self.read("2026-11-20T08:00:00+01:00", balance("1"), balance("2", "ITBD"), balance("3", currency="EUR"),
                  balance("4", "ITBD", "EUR"))
        # The next read of the day knows less. What it doesn't tell stays, with its own time.
        self.read("2026-11-20T20:00:00+01:00", balance("5"))
        morning, evening = at("2026-11-20T08:00:00+01:00"), at("2026-11-20T20:00:00+01:00")
        self.assertEqual(self.rows(), [
            ("2026-11-20", "ITAV", "EUR", "3", None, morning), ("2026-11-20", "ITAV", "PLN", "5", None, evening),
            ("2026-11-20", "ITBD", "EUR", "4", None, morning), ("2026-11-20", "ITBD", "PLN", "2", None, morning)])

    def test_two_balances_of_the_same_type_and_currency_are_left_out(self):
        self.read("2026-11-20T08:00:00+01:00", balance("1"), balance("2"), balance("3", "ITBD"))
        self.assertEqual([row[1:4] for row in self.rows()], [("ITBD", "PLN", "3")])

    def test_a_failed_read_writes_nothing(self):
        self.read("2026-11-20T08:00:00+01:00", balance("100"))
        before = self.rows()
        self.read("2026-11-20T20:00:00+01:00", balances=None, balances_error="network")
        self.read("2026-11-21T08:00:00+01:00", balances=None, balances_error="network")
        self.now = at("2026-11-22T08:00:00+01:00")
        self.store.commit_snapshot("bank", Snapshot(
            self.now + 86400, (), "2026-01-01", "2026-12-31", (AccountFailure("synthetic-hash", "limit_exceeded"),)))
        self.assertEqual(self.rows(), before)
        # The balances count even if the transactions of the same sync fail.
        self.read("2026-11-23T08:00:00+01:00", balance("90"), transactions=None, transactions_error="network")
        self.assertEqual([row[0] for row in self.rows()], ["2026-11-20", "2026-11-23"])

    def test_it_is_saved_with_the_sync_or_not_at_all(self):
        prepare_selected(self.store, configuration(accounts=("synthetic-hash", "second-hash")))
        good = AccountSnapshot("synthetic-hash", (balance("100"),), (transaction(),))
        ambiguous = AccountSnapshot("second-hash", None, (transaction("ref-2"),), transactions_error="network")
        with mock.patch.object(store, "record_day", wraps=record_day) as recorded, self.assertRaises(BudgetStoreError):
            self.store.commit_snapshot("bank", Snapshot(self.now + 86400, (good, ambiguous), "2026-01-01", "2026-12-31"))
        self.assertEqual(recorded.call_count, 1)
        self.assertEqual(self.rows(), [])

    def test_the_budget_is_not_calculated_again_because_of_it(self):
        def revision():
            with self.sessions() as session:
                return session.get(db.BudgetProjectionRevision, "owner").revision

        before = revision()
        with self.sessions.begin() as session:
            record_day(session, self.account_id, [balance("1")], self.now)
        with self.sessions.begin() as session:
            record_day(session, self.account_id, [balance("2")], self.now)
        with self.sessions.begin() as session:
            session.execute(delete(db.BudgetBalanceDay))
        self.assertEqual(revision(), before)
        self.read("2026-11-20T08:00:00+01:00", balance("100"))
        self.assertGreater(revision(), before)

    def test_the_rows_go_with_their_account(self):
        with self.sessions.begin() as session:
            session.add(db.BudgetAccount(id="synthetic-other", connection_id="bank", owner="owner", enabled=False,
                                         identification_hash="synthetic-other-hash", balances_json="[]"))
            session.flush()
            for account_id in (self.account_id, "synthetic-other"):
                record_day(session, account_id, [balance("1")], self.now)
        with self.sessions.begin() as session:
            session.delete(session.get(db.BudgetAccount, "synthetic-other"))
        with self.sessions() as session:
            self.assertEqual(session.scalars(select(db.BudgetBalanceDay.account_id)).all(), [self.account_id])


class BalanceDays0060MigrationTests(unittest.TestCase):
    night = at("2026-11-30T23:30:00+00:00")

    def prior(self, stored):
        """A database before the migration: the stored balances and the time of the last read by account."""
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        path = Path(directory.name) / "upgrade.db"
        prior = db.make_engine(path)
        self.addCleanup(prior.dispose)
        db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0059"))
        with prior.begin() as conn:
            conn.exec_driver_sql("INSERT INTO users (username, password_hash, role, disabled) "
                                 "VALUES ('owner', 'unused', 'admin', 0)")
            conn.exec_driver_sql("INSERT INTO budget_connections (id, owner, application_id, bank_name, country, enabled, "
                                 "next_attempt, failures) VALUES ('bank', 'owner', 'app', 'Synthetic', 'PL', 1, 0, 0)")
            for name, (balances, fetched_at) in stored.items():
                conn.exec_driver_sql(
                    "INSERT INTO budget_accounts (id, connection_id, owner, identification_hash, enabled, balances_json) "
                    "VALUES (?, 'bank', 'owner', ?, 1, ?)", (name, name, balances))
                for operation, moment in (("balances", fetched_at), ("transactions", self.night + 86400)):
                    conn.exec_driver_sql("INSERT INTO budget_components (account_id, operation, last_success) VALUES (?, ?, ?)",
                                         (name, operation, moment))
        return path, prior

    def test_the_history_begins_with_the_balances_that_are_stored(self):
        night = self.night
        stored = {
            "good": (json.dumps([balance("100", reference_date="2026-11-30"), balance("-2.5", "ITBD", "EUR")]), night),
            "twice": (json.dumps([balance("1"), balance("2"), balance("3", "ITBD")]), night),
            "older": ('[{"balance_type": "ITAV", "balance_amount": {"amount": "7", "currency": "PLN"}}]', night),
            "never": (json.dumps([balance("4")]), None), "empty": ("[]", night),
            "broken": ("[", night), "strange": ('["text"]', night), "missing": ('[{"balance_type": "ITAV"}]', night),
            "number": ("[1]", night), "deep": ("[" * 200_000, night), "late": (json.dumps([balance("5")]), 1e20),
            # Readable, but not storable. The good balance of such an account isn't taken over either.
            "null": (json.dumps([balance("6", "ITBD"), balance(None)]), night),
            "nested": (json.dumps([balance("6", "ITBD"), balance(["6"])]), night),
            "surrogate": (json.dumps([balance("6", "ITBD"), balance("\ud800")]), night)}
        path, prior = self.prior(stored)
        prior.dispose()
        engine, _sessions = db.init_db(path)
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertEqual(compare_metadata(MigrationContext.configure(
                conn, opts={"compare_type": True}), db.metadata), [])
            rows = conn.exec_driver_sql("SELECT * FROM budget_balance_days ORDER BY account_id, balance_type").all()
        self.assertEqual([tuple(row) for row in rows], [
            ("good", "2026-12-01", "ITAV", "PLN", "100", "2026-11-30", night),
            ("good", "2026-12-01", "ITBD", "EUR", "-2.5", None, night),
            ("older", "2026-12-01", "ITAV", "PLN", "7", None, night),
            ("twice", "2026-12-01", "ITBD", "PLN", "3", None, night)])
        engine.dispose()
        db.reset_engine_cache()
        engine = db.make_engine(path)
        self.addCleanup(engine.dispose)
        db._run_sqlite_migration(engine, lambda conn: command.downgrade(db._alembic_config(conn), "0059"))
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql(
                "SELECT count(*) FROM sqlite_master WHERE name = 'budget_balance_days'").scalar_one(), 0)
            self.assertEqual({row[0]: row[1] for row in conn.exec_driver_sql("SELECT id, balances_json FROM budget_accounts")},
                             {name: balances for name, (balances, _) in stored.items()})

    def test_a_full_disk_undoes_the_whole_migration(self):
        path, prior = self.prior({
            "many": (json.dumps([balance("1", currency=f"X{number}") for number in range(3000)]), self.night)})

        def upgrade(conn):
            pages = conn.exec_driver_sql("PRAGMA page_count").scalar_one()
            conn.exec_driver_sql(f"PRAGMA max_page_count = {pages + 20}")
            command.upgrade(db._alembic_config(conn), "0060")

        with self.assertRaises(OperationalError):
            db._run_sqlite_migration(prior, upgrade)
        with prior.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0059")
            self.assertEqual(conn.exec_driver_sql(
                "SELECT count(*) FROM sqlite_master WHERE name = 'budget_balance_days'").scalar_one(), 0)
        # With enough space the next start goes through.
        engine, _sessions = db.init_db(path)
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT count(*) FROM budget_balance_days").scalar_one(), 3000)


if __name__ == "__main__":
    unittest.main()
