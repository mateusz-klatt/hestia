"""Bank snapshot preparation runs without SQLite's write lock and commits only changed rows (#621)."""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest import mock

from sqlalchemy import event, select, text

from hestia import db
from hestia.budget import bank_metadata, store as store_module
from hestia.budget.analytics_core import financial_fingerprint
from tests import test_budget_store as fixtures

IBAN = "PL61109010140000071219812874"


class BankImportWriteLockTests(unittest.TestCase):
    setUp = fixtures.BudgetStoreTests.setUp
    tearDown = fixtures.BudgetStoreTests.tearDown
    rows = fixtures.BudgetStoreTests.rows

    def write_lock_is_free(self) -> bool:
        connection = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("ROLLBACK")
        except sqlite3.OperationalError:
            return False
        finally:
            connection.close()
        return True

    @staticmethod
    def snapshot_with_metadata(transactions, *, account_hash="synthetic-hash", valid_until=1_000_000, extra_meta=()):
        collector = bank_metadata.MetadataCollector({"account_id": {"iban": IBAN}})
        for tx in transactions:
            if tx.get("entry_reference"):
                collector.add({"creditor": {"name": f"Shop {tx['entry_reference']}"}}, tx)
        meta = collector.finish()
        if extra_meta:
            meta = bank_metadata.BankMetadata(meta.account_identities, (*meta.transactions, *extra_meta),
                                              meta.digest, meta.rejected)
        account = SimpleNamespace(
            identification_hash=account_hash,
            balances=({"name": "Booked", "balance_type": "CLBD",
                       "balance_amount": {"amount": "-12.345", "currency": "PLN"}},),
            transactions=tuple(transactions),
            bank_metadata=meta,
            transactions_after_balances=True,
        )
        return SimpleNamespace(valid_until=valid_until, accounts=(account,), errors=(),
                               date_from="2026-01-01", date_to="2026-12-31")

    def test_preparation_runs_without_write_lock_and_writes_only_new_or_changed_rows(self):
        fixtures.prepare_selected(self.store, fixtures.configuration())
        initial = [fixtures.transaction(f"ref-{index}", amount=f"{index + 1}.25") for index in range(10)]
        initial.append(fixtures.transaction("pending-1", status="PDNG"))
        self.store.commit_snapshot("bank", self.snapshot_with_metadata(initial))

        free_during_plan = []
        real_plan = store_module._plan_account_import

        def observe_plan(*args, **kwargs):
            free_during_plan.append(self.write_lock_is_free())
            return real_plan(*args, **kwargs)

        statements = []

        def record_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
            upper = statement.lstrip().upper()
            if upper.startswith(("INSERT INTO BUDGET_TRANSACTIONS", "UPDATE BUDGET_TRANSACTIONS",
                                 "INSERT INTO BUDGET_TRANSACTION_METADATA", "UPDATE BUDGET_TRANSACTION_METADATA",
                                 "DELETE FROM BUDGET_UNRESOLVED", "INSERT INTO BUDGET_UNRESOLVED")):
                statements.append(upper.split("(", 1)[0].split(" SET ", 1)[0].split(" WHERE ", 1)[0].strip())

        self.now += 60
        # 9 unchanged booked rows, 1 unchanged pending row, 1 updated booked row, 1 new booked row.
        second = [
            *initial[:9],
            fixtures.transaction("ref-9", amount="99.50"),
            fixtures.transaction("ref-10", amount="42.00"),
            initial[10],
        ]
        # Also include a metadata item referencing an older row outside incoming (`ref-extra` absent -> mismatch)
        # and an invalid fingerprint to cover metadata planning branches without extra writes.
        extra_meta = (
            bank_metadata.TransactionMetadata("ref-missing", "a" * 64, {"mcc": "1234"}),
            bank_metadata.TransactionMetadata("ref-0", "bad-fp", {"mcc": "1234"}),
        )
        event.listen(self.engine, "before_cursor_execute", record_sql)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", record_sql)
        with mock.patch.object(store_module, "_plan_account_import", observe_plan):
            self.store.commit_snapshot("bank", self.snapshot_with_metadata(second, extra_meta=extra_meta))

        self.assertEqual(free_during_plan, [True])
        # Only 1 INSERT and 1 UPDATE on budget_transactions and budget_transaction_metadata, 0 on budget_unresolved.
        self.assertEqual(statements, [
            "INSERT INTO BUDGET_TRANSACTIONS",
            "UPDATE BUDGET_TRANSACTIONS",
            "INSERT INTO BUDGET_TRANSACTION_METADATA",
            "UPDATE BUDGET_TRANSACTION_METADATA",
        ])
        with self.sessions() as session:
            unchanged = session.scalar(select(db.BudgetTransaction).where(db.BudgetTransaction.entry_reference == "ref-0"))
            updated = session.scalar(select(db.BudgetTransaction).where(db.BudgetTransaction.entry_reference == "ref-9"))
            added = session.scalar(select(db.BudgetTransaction).where(db.BudgetTransaction.entry_reference == "ref-10"))
            self.assertEqual(unchanged.observed_at, 1000)
            self.assertEqual((updated.observed_at, json.loads(updated.payload_json)["amount"]), (1060, "99.50"))
            self.assertEqual((added.observed_at, json.loads(added.payload_json)["amount"]), (1060, "42.00"))

        # Third sync with zero changes writes zero transaction, metadata, or unresolved rows.
        statements.clear()
        self.now += 60
        self.store.commit_snapshot("bank", self.snapshot_with_metadata(second))
        self.assertEqual(statements, [])

    def test_concurrent_ledger_change_during_unlocked_planning_replans_under_write_lock(self):
        fixtures.prepare_selected(self.store, fixtures.configuration())
        tx = fixtures.transaction("ref-1", amount="10.00")
        self.store.commit_snapshot("bank", self.snapshot_with_metadata([tx]))
        account_id = self.rows(db.BudgetAccount)[0].id
        fp = financial_fingerprint(tx)

        # Downgrade metadata provenance to offline_import so an API replay with identical value upgrades provenance,
        # and mutate the transaction row from another writer while _plan_snapshot_unlocked runs.
        with self.sessions.begin() as session:
            meta_row = session.get(db.BudgetTransactionMetadata, (account_id, "ref-1"))
            meta_row.source = "offline_import"
            meta_row.provenance_json = json.dumps({"creditor_name": {"source": "offline_import", "observed_at": 500}})

        real_unlocked = store_module.BudgetStore._plan_snapshot_unlocked
        calls = []

        def unlocked_with_concurrent_write(store_self, connection_id, prepared, now, window):
            result = real_unlocked(store_self, connection_id, prepared, now, window)
            calls.append(self.write_lock_is_free())
            # Another writer deletes ref-1 after the unlocked read snapshot finished!
            with self.sessions.begin() as other:
                other.execute(text("DELETE FROM budget_transaction_metadata WHERE entry_reference = 'ref-1'"))
                other.execute(text("DELETE FROM budget_transactions WHERE entry_reference = 'ref-1'"))
            return result

        self.now += 60
        with mock.patch.object(store_module.BudgetStore, "_plan_snapshot_unlocked", unlocked_with_concurrent_write):
            self.store.commit_snapshot("bank", self.snapshot_with_metadata([tx]))

        self.assertEqual(calls, [True])
        with self.sessions() as session:
            restored = session.get(db.BudgetTransaction, (account_id, "ref-1"))
            self.assertIsNotNone(restored)
            self.assertEqual(restored.observed_at, self.now)
            upgraded_meta = session.get(db.BudgetTransactionMetadata, (account_id, "ref-1"))
            self.assertEqual((upgraded_meta.source, upgraded_meta.ledger_fingerprint), ("api", fp))
            self.assertEqual(json.loads(upgraded_meta.provenance_json)["creditor_name"]["source"], "api")
            # Repeat once more without concurrent deletion after offline_import provenance downgrade to cover
            # the provenance-source upgrade branch on an existing unchanged payload.
            upgraded_meta.source = "offline_import"
            upgraded_meta.provenance_json = json.dumps({"creditor_name": {"source": "offline_import", "observed_at": 500}})
            session.commit()
        self.now += 60
        self.store.commit_snapshot("bank", self.snapshot_with_metadata([tx]))
        with self.sessions() as session:
            upgraded_meta = session.get(db.BudgetTransactionMetadata, (account_id, "ref-1"))
            self.assertEqual(upgraded_meta.source, "api")
            self.assertEqual(json.loads(upgraded_meta.provenance_json)["creditor_name"]["source"], "api")

    def test_limit_exceeded_error_on_sibling_account_does_not_invalidate_unlocked_plan(self):
        fixtures.prepare_selected(self.store, fixtures.configuration(accounts=("synthetic-hash", "second-hash")))
        tx = fixtures.transaction("ref-1", amount="10.00")
        base = self.snapshot_with_metadata([tx])
        snapshot = SimpleNamespace(
            valid_until=base.valid_until,
            accounts=base.accounts,
            errors=(SimpleNamespace(identification_hash="second-hash", code="limit_exceeded"),),
            date_from=base.date_from,
            date_to=base.date_to,
        )
        free_during_plan = []
        real_plan = store_module._plan_account_import

        def observe_plan(*args, **kwargs):
            free_during_plan.append(self.write_lock_is_free())
            return real_plan(*args, **kwargs)

        with mock.patch.object(store_module, "_plan_account_import", observe_plan):
            self.store.commit_snapshot("bank", snapshot)

        self.assertEqual(free_during_plan, [True])
        accounts = {row.identification_hash: row for row in self.rows(db.BudgetAccount)}
        self.assertEqual(accounts["second-hash"].last_error, "limit_exceeded")


if __name__ == "__main__":
    unittest.main()
