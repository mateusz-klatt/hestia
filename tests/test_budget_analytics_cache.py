"""Synthetic proof that memoised analytics reads always equal a fresh projection of the current state."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
import sqlite3
import threading
import time
import unittest
from unittest import mock
import uuid

from sqlalchemy import and_, event, select

from hestia import db
from hestia.budget import analytics_core, analytics_views as views
from hestia.budget.analytics_core import AnalyticsError, financial_fingerprint
from hestia.budget.views import BudgetAccessDenied
from tests.test_budget_analytics_core import identity
from tests.test_budget_analytics_views import ProjectionCase
from tools import profile_budget_analytics as synthetic


class CacheCase(ProjectionCase):
    def setUp(self):
        super().setUp()
        views.clear_projection_cache()
        self.addCleanup(views.clear_projection_cache)
        self.computed = 0
        original = views._transfer_projection

        def counted(snapshot):
            self.computed += 1
            return original(snapshot)

        patch = mock.patch.object(views, "_transfer_projection", side_effect=counted)
        patch.start()
        self.addCleanup(patch.stop)
        self.pair()
        self.add_transaction("c", "shop", amount="12.30", remittance_information=["Synthetic SHOP"])

    def reads(self):
        return {"overview": self.store.overview("owner", "2026"),
                "month": self.store.overview("owner", "2026-11"),
                "transactions": self.store.transactions("owner", "2026"),
                **{status: self.store.transfers("owner", "2026", status=status)
                   for status in ("suggested", "accepted", "rejected", "undone")}}

    def fresh(self):
        views.clear_projection_cache()
        return self.reads()

    def assert_current(self):
        """One projection per committed state; its output equals a recomputation from scratch."""
        before = self.computed
        cached = self.reads()
        self.assertEqual(self.computed, before + 1)
        self.assertEqual(self.reads(), cached)
        self.assertEqual(self.computed, before + 1)
        self.assertEqual(cached, self.fresh())
        return cached

    def revision(self, session=None):
        if session is not None:
            return views._projection_revision(session, "owner")
        with self.sessions() as current:
            return views._projection_revision(current, "owner")


class MemoTests(CacheCase):
    def test_unchanged_state_is_projected_once_for_every_read(self):
        self.reads()
        self.assertEqual(self.computed, 1)
        self.reads()
        self.assertEqual(self.computed, 1)
        self.assertEqual(len(views._cache), 1)

    def test_configure_retries_keep_the_revision_and_cached_projection(self):
        expected = self.reads()
        original = self.revision()
        for _attempt in range(2):
            self.store.configure(self.config)
            self.assertEqual(self.revision(), original)
            self.assertEqual(self.reads(), expected)
        self.assertEqual(self.computed, 1)

        primary, other = self.config.connections
        reduced = replace(self.config, connections=(replace(primary, accounts=("a", "b", "d")), other))
        self.store.configure(reduced)
        retired = self.revision()
        self.assertEqual(retired.generation, original.generation)
        self.assertGreater(retired.revision, original.revision)
        reduced_reads = self.reads()
        self.assertNotEqual(reduced_reads, expected)

        self.store.configure(reduced)
        self.assertEqual(self.revision(), retired)
        self.assertEqual(self.reads(), reduced_reads)
        self.assertEqual(self.computed, 2)

        self.store.configure(self.config)
        restored = self.revision()
        self.assertEqual(restored.generation, original.generation)
        self.assertGreater(restored.revision, retired.revision)
        self.assertEqual(self.reads(), expected)
        self.assertEqual(self.computed, 3)

    def test_unchanged_revision_skips_the_ledger_for_shared_reads(self):
        self.now = datetime(2026, 11, 30, 12, tzinfo=timezone.utc).timestamp()
        expected = self.store.uncategorised("owner")
        self.assertTrue(expected["groups"])
        with mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("scanned unchanged ledger")):
            self.assertEqual(self.store.uncategorised("owner"), expected)
            self.reads()
        self.assertEqual(self.computed, 1)

    def test_unrelated_writes_and_new_connections_do_not_read_the_ledger_again(self):
        expected = self.store.overview("owner", "2026")
        before = self.revision()
        statements = []

        def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        with self.engine.connect():  # Hold the first reader's connection outside the pool.
            with self.sessions.begin() as writer:
                writer.add(db.AppMeta(key="synthetic_unrelated", value="unrelated"))
            self.store.create_category("other", "Synthetic Other")
            self.assertEqual(self.revision(), before)
            event.listen(self.engine, "before_cursor_execute", capture)
            try:
                self.assertEqual(self.store.overview("owner", "2026"), expected)
            finally:
                event.remove(self.engine, "before_cursor_execute", capture)

        self.assertTrue(statements)
        self.assertFalse(any("budget_transactions" in statement for statement in statements))
        self.assertEqual(self.computed, 1)

    def test_revision_detects_a_write_on_the_same_pooled_connection(self):
        def physical_connection():
            with self.engine.connect() as connection:
                return connection.connection.driver_connection

        connection = physical_connection()
        self.assertEqual(self.output("shop")["amount"], "12.30")
        self.change_transaction("c", "shop", amount="14.00")
        self.assertIs(physical_connection(), connection)
        self.assertEqual(self.output("shop")["amount"], "14.00")
        self.assertEqual(self.computed, 2)

    def test_reopening_the_same_path_does_not_reuse_the_previous_engine_cache(self):
        expected = self.store.overview("owner", "2026")
        before = self.revision()
        db.reset_engine_cache()
        engine, sessions = db.init_db(self.path)
        self.assertIsNot(engine, self.engine)
        with sessions() as session:
            self.assertEqual(views._projection_revision(session, "owner"), before)
        reopened = views.BudgetAnalyticsViews(sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only",
                                             rule_key_file=str(self.rule_key_file))
        self.assertEqual(reopened.overview("owner", "2026"), expected)
        self.assertEqual(self.computed, 2)

    def test_recreating_an_owner_starts_a_new_projection_generation(self):
        with self.sessions.begin() as session:
            user = db.User(username="synthetic", password_hash="unused", role="admin")
            session.add(user)
            session.flush()
            before = views._projection_revision(session, user.username)
            session.delete(user)
            session.flush()
            session.add(db.User(username="synthetic", password_hash="unused", role="admin"))
            session.flush()
            after = views._projection_revision(session, "synthetic")
        self.assertNotEqual(before.generation, after.generation)
        self.assertEqual((before.revision, after.revision), (0, 0))

    def test_raw_owner_delete_insert_and_rename_refresh_the_generation(self):
        original, target = "synthetic-original", "synthetic-target"
        insert = "INSERT INTO users (username, password_hash) VALUES (?, 'unused')"

        def revision(writer, owner):
            return writer.execute(
                "SELECT generation, revision FROM budget_projection_revisions WHERE owner = ?", (owner,),
            ).fetchone()

        for foreign_keys in ("OFF", "ON"):
            with self.subTest(foreign_keys=foreign_keys), closing(sqlite3.connect(self.path)) as writer, writer:
                writer.execute(f"PRAGMA foreign_keys={foreign_keys}")
                writer.execute(insert, (original,))
                initial = revision(writer, original)
                writer.execute("DELETE FROM users WHERE username = ?", (original,))
                self.assertIsNone(revision(writer, original))

                writer.execute(insert, (original,))
                recreated = revision(writer, original)
                self.assertNotEqual(recreated, initial)
                writer.execute(insert, (target,))
                replaced = revision(writer, target)
                writer.execute("UPDATE OR REPLACE users SET username = ? WHERE username = ?", (target, original))
                self.assertIsNone(revision(writer, original))
                renamed = revision(writer, target)
                self.assertIsNotNone(renamed)
                self.assertNotIn(renamed, (recreated, replaced))
                writer.execute("DELETE FROM users WHERE username = ?", (target,))

    def test_every_source_change_yields_a_new_projection_equal_to_a_fresh_one(self):
        def metadata():
            with self.sessions.begin() as session:
                row = session.get(db.BudgetTransaction, (self.accounts["c"], "shop"))
                session.add(db.BudgetTransactionMetadata(
                    account_id=row.account_id, entry_reference=row.entry_reference, owner="owner",
                    ledger_fingerprint=financial_fingerprint(json.loads(row.payload_json)),
                    payload_json=json.dumps({"creditor_name": "Synthetic Grocer"}), source="api",
                    observed_at=self.now, version=1))

        def unresolved():
            with self.sessions.begin() as session:
                session.add(db.BudgetUnresolved(account_id=self.accounts["a"], ordinal=0, payload_json="{}",
                                                observed_at=self.now))

        def imported():
            with self.sessions.begin() as session:
                batch = db.BudgetImportBatch(id=str(uuid.uuid4()), fingerprint=uuid.uuid4().hex,
                                             account_id=self.accounts["a"], fetched_at=self.now, imported_at=self.now,
                                             balances_json=None, report_json="{}")
                session.add(batch)
                session.flush()
                session.add(db.BudgetImportUnresolved(batch_id=batch.id, ordinal=0, reason="synthetic", payload_json="{}"))

        def delete():
            with self.sessions.begin() as session:
                session.delete(session.get(db.BudgetTransaction, (self.accounts["c"], "late")))

        category = {}
        changes = [
            ("bank entry", lambda: self.add_transaction("c", "late", amount="4", booking_date="2026-12-15")),
            ("bank correction", lambda: self.change_transaction("c", "late", amount="5")),
            ("uncertainty", lambda: self.change_transaction("c", "late", uncertain=True)),
            ("deletion", delete),
            ("category", lambda: category.update(self.store.create_category("owner", "Synthetic Food"))),
            ("annotation", lambda: self.annotation(account="c", reference="shop", category_id=category["id"])),
            ("category rename", lambda: self.store.update_category(
                "owner", category["id"], name="Synthetic Groceries", archived=False, expected_version=1)),
            ("rule", lambda: self.rule(value="synthetic", kind="excluded")),
            ("transfer accept", lambda: category.update(decision=self.decide()["id"])),
            ("transfer undo", lambda: self.decide(decision_id=category["decision"], debit=None, credit=None,
                                                  action="undo", expected_version=1, expected_debit_fingerprint=None,
                                                  expected_credit_fingerprint=None)),
            ("account excluded", lambda: self.select_account("b", False)),
            ("account selected", lambda: self.select_account("b", True)),
            ("own identity", lambda: self.identities("a", [identity("PL-SYNTHETIC-1")])),
            ("counterparty evidence", metadata),
            ("unresolved", unresolved),
            ("import uncertainty", imported),
        ]
        self.assert_current()
        previous = self.revision()
        for name, change in changes:
            with self.subTest(change=name):
                change()
                revision = self.revision()
                self.assertNotEqual(revision, previous)
                previous = revision
                self.assert_current()

    def test_every_column_of_every_source_row_enters_the_key(self):
        self.store.create_category("owner", "Synthetic Food")
        self.rule()
        self.decide()
        self.annotation(account="c", reference="shop")
        self.identities("a", [identity("PL-SYNTHETIC-1")])
        with self.sessions.begin() as session:
            row = session.get(db.BudgetTransaction, (self.accounts["c"], "shop"))
            session.add(db.BudgetTransactionMetadata(
                account_id=row.account_id, entry_reference=row.entry_reference, owner="owner",
                ledger_fingerprint="0" * 64, payload_json="{}", source="api", observed_at=self.now, version=1))
            session.add(db.BudgetUnresolved(account_id=self.accounts["a"], ordinal=0, payload_json="{}", observed_at=self.now))
            batch = db.BudgetImportBatch(id="batch", fingerprint="f" * 64, account_id=self.accounts["a"],
                                         fetched_at=self.now, imported_at=self.now, balances_json="[]", report_json="{}")
            session.add(batch)
            session.flush()
            session.add(db.BudgetImportUnresolved(batch_id="batch", ordinal=0, reason="synthetic", payload_json="{}"))
        models = (db.BudgetConnection, db.BudgetAccount, db.BudgetTransaction, db.BudgetTransactionMetadata,
                  db.BudgetAccountIdentity, db.BudgetAnnotation, db.BudgetCategory, db.BudgetRule,
                  db.BudgetTransferDecision, db.BudgetImportBatch)
        exercised = 0
        with self.sessions() as session:
            for model in models:
                table = model.__table__
                row = session.execute(select(table).where(
                    table.c.owner == "owner" if "owner" in table.c else
                    table.c.batch_id == "batch" if "batch_id" in table.c else
                    table.c.account_id == self.accounts["a"])).mappings().first()
                self.assertIsNotNone(row, table.name)
                keys = and_(*[column == row[column.name] for column in table.primary_key.columns])
                for column in table.columns:
                    value = row[column.name]
                    if column.primary_key or column.foreign_keys or value is None:
                        continue
                    changed = (not value if isinstance(value, bool) else value + 1 if isinstance(value, (int, float))
                               else value + " " if isinstance(value, str) else None)
                    with self.subTest(table=table.name, column=column.name):
                        before = self.revision(session)
                        nested = session.begin_nested()
                        session.execute(table.update().where(keys).values({column.name: changed}))
                        self.assertNotEqual(self.revision(session), before)
                        nested.rollback()
                        self.assertEqual(self.revision(session), before)
                        exercised += 1
            # The projection only counts unresolved observations, so deleting them changes its revision.
            for model in (db.BudgetUnresolved, db.BudgetImportUnresolved):
                with self.subTest(table=model.__table__.name):
                    before = self.revision(session)
                    nested = session.begin_nested()
                    session.execute(model.__table__.delete())
                    self.assertNotEqual(self.revision(session), before)
                    nested.rollback()
        self.assertGreater(exercised, 35)

    def test_excluded_ledger_is_never_scanned_but_still_counted(self):
        self.add_transaction("d", "excluded", amount="7")
        self.select_account("d", False)
        self.assert_current()
        before = self.revision()
        self.change_transaction("d", "excluded", amount="8")
        self.add_transaction("d", "excluded-2", amount="9")
        self.assertEqual(self.revision(), before)  # the projection never reads these payloads
        self.change_transaction("d", "excluded", uncertain=True)
        self.assertNotEqual(self.revision(), before)  # but it does count owner-wide uncertainty
        self.assertEqual(self.assert_current()["overview"]["scope"]["uncertain_count"], 1)

    def test_sqlite_replace_refreshes_uncertainty_on_an_excluded_account(self):
        self.add_transaction("d", "uncertain", amount="7")
        self.change_transaction("d", "uncertain", uncertain=True)
        self.select_account("d", False)
        self.assertEqual(self.store.overview("owner", "2026")["scope"]["uncertain_count"], 1)
        with closing(sqlite3.connect(self.path)) as writer, writer:
            writer.execute(
                "INSERT OR REPLACE INTO budget_transactions "
                "(account_id, entry_reference, payload_json, observed_at, uncertain, source, api_observed_at) "
                "SELECT account_id, entry_reference, payload_json, observed_at, 0, source, api_observed_at "
                "FROM budget_transactions WHERE account_id = ? AND entry_reference = ?",
                (self.accounts["d"], "uncertain"),
            )
        self.assertEqual(self.store.overview("owner", "2026")["scope"]["uncertain_count"], 0)
        self.assertEqual(self.computed, 2)

    def test_sqlite_replace_revises_both_owners_after_a_rule_moves(self):
        rule = self.rule(value="shop", kind="excluded")
        self.assertEqual(self.output("shop")["effective"]["kind"], "excluded")
        with self.sessions() as session:
            other_before = views._projection_revision(session, "other")
        before = self.revision()
        with closing(sqlite3.connect(self.path)) as writer, writer:
            writer.execute(
                "INSERT OR REPLACE INTO budget_rules "
                "(id, owner, field, operator, value, category_id, kind, priority, enabled, version, created_at, updated_at) "
                "SELECT id, ?, field, operator, value, category_id, kind, priority, enabled, version, created_at, updated_at "
                "FROM budget_rules WHERE id = ?", ("other", rule),
            )
        with self.sessions() as session:
            self.assertNotEqual(views._projection_revision(session, "other"), other_before)
        self.assertNotEqual(self.revision(), before)
        self.assertEqual(self.output("shop")["effective"]["kind"], "expense")

    def test_sqlite_update_or_replace_clears_the_displaced_owners_rule(self):
        source = self.rule(value="shop", kind="excluded")
        replaced = self.rule(owner="other", value="synthetic", kind="excluded")
        self.add_transaction("foreign", "entry", amount="17", remittance_information=["Synthetic Merchant"])

        def kind():
            return self.store.transactions("other", "2026")["transactions"][0]["effective"]["kind"]

        self.assertEqual(kind(), "excluded")
        with closing(sqlite3.connect(self.path)) as writer, writer:
            writer.execute("PRAGMA foreign_keys=ON")
            writer.execute("UPDATE OR REPLACE budget_rules SET id = ? WHERE id = ?", (replaced, source))
        self.assertEqual(kind(), "expense")

    def test_sqlite_update_or_replace_clears_displaced_uncertainty(self):
        self.add_transaction("d", "uncertain", amount="7")
        self.change_transaction("d", "uncertain", uncertain=True)
        self.select_account("d", False)
        self.add_transaction("foreign", "replacement", amount="9")
        self.assertEqual(self.store.overview("owner", "2026")["scope"]["uncertain_count"], 1)
        with closing(sqlite3.connect(self.path)) as writer, writer:
            writer.execute("PRAGMA foreign_keys=ON")
            writer.execute(
                "UPDATE OR REPLACE budget_transactions SET account_id = ?, entry_reference = ? "
                "WHERE account_id = ? AND entry_reference = ?",
                (self.accounts["d"], "uncertain", self.accounts["foreign"], "replacement"),
            )
        self.assertEqual(self.store.overview("owner", "2026")["scope"]["uncertain_count"], 0)

    def test_owner_and_connection_scope_changes_enter_the_key(self):
        def move(model, key, owner):
            with self.sessions.begin() as session:
                session.get(model, key).owner = owner

        with self.sessions() as session:
            connection = session.get(db.BudgetAccount, self.accounts["c"]).connection_id
        self.assert_current()
        for name, change in (("connection to other owner", lambda: move(db.BudgetConnection, connection, "other")),
                             ("connection back", lambda: move(db.BudgetConnection, connection, "owner")),
                             ("account to other owner", lambda: move(db.BudgetAccount, self.accounts["c"], "other")),
                             ("account back", lambda: move(db.BudgetAccount, self.accounts["c"], "owner"))):
            with self.subTest(change=name):
                before = self.revision()
                change()
                self.assertNotEqual(self.revision(), before)
                self.assert_current()

    def test_row_limit_is_enforced_before_any_projection_work(self):
        self.reads()
        with mock.patch.object(views, "MAX_ROWS", 2), \
                mock.patch.object(views, "_records", side_effect=AssertionError("classified")):
            for read in (lambda: self.store.overview("owner", "2026"), lambda: self.store.transactions("owner", "2026"),
                         lambda: self.store.transfers("owner", "2026")):
                self.assert_invalid(read, code="budget_analytics_limit", status=413)
        self.assertEqual(self.computed, 1)
        self.assertEqual(len(views._cache), 1)

    def test_authorization_is_rechecked_before_any_memoised_projection(self):
        self.reads()
        for change, status in (({"role": "user"}, 403), ({"disabled": True}, 401)):
            with self.subTest(change=change):
                with self.sessions.begin() as session:
                    user = session.get(db.User, "owner")
                    for key, value in change.items():
                        setattr(user, key, value)
                for read in (lambda: self.store.overview("owner", "2026"), lambda: self.store.transactions("owner", "2026"),
                             lambda: self.store.transfers("owner", "2026")):
                    with self.assertRaises(BudgetAccessDenied) as denied:
                        read()
                    self.assertEqual(denied.exception.status, status)
                with self.sessions.begin() as session:
                    user = session.get(db.User, "owner")
                    user.role, user.disabled = "admin", False
        self.assertEqual(self.computed, 1)

    def test_cursors_and_rule_previews_stay_fenced_by_the_current_state(self):
        first = self.store.transactions("owner", "2026", limit=1)
        preview = self.store.preview_rule("owner", {"rule_id": None, "field": "description", "operator": "contains",
                                                    "value": "shop", "category_id": None, "kind": "excluded",
                                                    "priority": 100, "enabled": True, "expected_version": 0})
        self.reads()
        self.change_transaction("c", "shop", amount="13")
        self.reads()
        self.assert_invalid(lambda: self.store.transactions("owner", "2026", limit=1, cursor=first["next_cursor"]),
                            code="budget_analytics_stale_cursor", status=409)
        self.assert_invalid(lambda: self.store.save_rule("owner", preview["preview_id"]),
                            code="budget_analytics_stale_preview", status=409)

    def test_classification_version_change_invalidates_cache_cursors_and_previews(self):
        ai = self.store.create_category("owner", "Subskrypcje AI")
        self.rule(category=ai["id"], field="counterparty_name", operator="contains", value="moonshot",
                  kind="expense", priority=10)
        self.add_transaction("a", "moon-dbit", amount="100", booking_date="2026-11-10",
                             remittance_information=["MOONSHOT AI charge"])
        self.metadata("a", "moon-dbit", {"creditor_name": "MOONSHOT AI"})
        self.add_transaction("b", "moon-crdt", amount="40", credit_debit_indicator="CRDT",
                             booking_date="2026-11-10", remittance_information=["MOONSHOT AI partial refund"])
        self.metadata("b", "moon-crdt", {"debtor_name": "MOONSHOT AI"})
        self.add_transaction("d", "pair2-dbit", amount="200", booking_date="2026-11-15")
        self.add_transaction("b", "pair2-crdt", amount="200", credit_debit_indicator="CRDT", booking_date="2026-11-16")
        keys = [f"{self.accounts['a']}/moon-dbit", f"{self.accounts['b']}/moon-crdt"]
        candidate = {"rule_id": None, "field": "description", "operator": "contains", "value": "shop",
                     "category_id": ai["id"], "kind": "expense", "priority": 50, "enabled": True, "expected_version": 0}

        with mock.patch.object(analytics_core, "CLASSIFICATION_VERSION", 1):
            old_tx = self.store.transactions("owner", "2026-11", limit=1)
            old_keys = self.store.transactions_by_keys("owner", row_keys=keys, limit=1)
            old_xfer = self.store.transfers("owner", "2026", limit=1)
            old_preview = self.store.preview_rule("owner", candidate)
            old_batch = self.store.preview_rules("owner", [candidate])
        self.assertEqual(self.computed, 1)
        self.assertIsNotNone(old_tx["next_cursor"])
        self.assertIsNotNone(old_keys["next_cursor"])
        self.assertIsNotNone(old_xfer["next_cursor"])

        for call in (lambda: self.store.transactions("owner", "2026-11", limit=1, cursor=old_tx["next_cursor"]),
                     lambda: self.store.transactions_by_keys("owner", row_keys=keys, limit=1, cursor=old_keys["next_cursor"]),
                     lambda: self.store.transfers("owner", "2026", limit=1, cursor=old_xfer["next_cursor"])):
            self.assert_invalid(call, code="budget_analytics_stale_cursor", status=409)
        self.assertEqual(self.computed, 2)

        for save in (lambda: self.store.save_rule("owner", old_preview["preview_id"]),
                     lambda: self.store.save_rules("owner", old_batch["preview_id"])):
            self.assert_invalid(save, code="budget_analytics_stale_preview", status=409)

        page1 = self.store.transactions_by_keys("owner", row_keys=keys, limit=1)
        page2 = self.store.transactions_by_keys("owner", row_keys=keys, limit=1, cursor=page1["next_cursor"])
        kinds = {row["entry_reference"]: row["effective"]["kind"] for row in page1["transactions"] + page2["transactions"]}
        self.assertEqual(kinds, {"moon-dbit": "expense", "moon-crdt": "refund"})

        from hestia.budget import household_views

        reader = household_views.HouseholdReader(self.sessions, cursor_secret=b"synthetic-only")
        ctx = household_views._cursor_context("viewer", "owner", "ab" * 32, "transactions",
                                              {"period": "2026-11", "limit": 1})
        safe_rows = [{"id": "tx-1", "kind": "unclassified_credit"}]
        with mock.patch.object(analytics_core, "CLASSIFICATION_VERSION", 1):
            old_hh_cursor = reader._cursor_encode(ctx, household_views._safe_digest(safe_rows), 1, self.now)
        self.assert_invalid(
            lambda: reader._cursor_index(old_hh_cursor, ctx, household_views._safe_digest(safe_rows), self.now),
            code="budget_analytics_stale_cursor", status=409,
        )
        legacy_hh_cursor = reader._cursor_encode(ctx, analytics_core.projection_digest(safe_rows), 1, self.now)
        self.assert_invalid(
            lambda: reader._cursor_index(legacy_hh_cursor, ctx, household_views._safe_digest(safe_rows), self.now),
            code="budget_analytics_stale_cursor", status=409,
        )

    def test_returned_rows_are_private_copies(self):
        cached = self.reads()
        row = cached["transactions"]["transactions"][0]
        row["annotation"]["mode"] = "tampered"
        row["remittance_information"].append("tampered")
        cached["suggested"]["transfers"][0]["debit"]["amount"] = "999"
        self.assertEqual(self.reads(), self.fresh())

    def test_failed_projection_is_never_memoised(self):
        self.reads()
        with self.sessions.begin() as session:
            session.get(db.BudgetTransaction, (self.accounts["c"], "shop")).payload_json = "[]"
        for _ in range(2):
            with self.assertRaises(AnalyticsError):
                self.store.overview("owner", "2026")
        with self.sessions.begin() as session:
            session.get(db.BudgetTransaction, (self.accounts["c"], "shop")).payload_json = json.dumps(
                {"amount": "1", "currency": "PLN", "credit_debit_indicator": "DBIT", "status": "BOOK",
                 "booking_date": "2026-11-30", "value_date": None, "transaction_date": None,
                 "remittance_information": ["Synthetic SHOP"]})
        self.assert_current()

    def test_concurrent_readers_of_one_state_share_one_projection(self):
        original = views.projection_snapshot

        def slow(session, owner, **kwargs):
            time.sleep(0.05)
            return original(session, owner, **kwargs)

        barrier, results, errors = threading.Barrier(3), {}, []

        def run(name, call):
            try:
                barrier.wait()
                results[name] = call()
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        calls = {"overview": lambda: self.store.overview("owner", "2026-11"),
                 "transactions": lambda: self.store.transactions("owner", "2026-11"),
                 "transfers": lambda: self.store.transfers("owner", "2026-11")}
        with mock.patch.object(views, "projection_snapshot", side_effect=slow):
            threads = [threading.Thread(target=run, args=item) for item in calls.items()]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.computed, 1)
        views.clear_projection_cache()
        self.assertEqual(results, {name: call() for name, call in calls.items()})

    def test_memo_is_bounded_and_keeps_one_state_per_database_and_owner(self):
        self.reads()
        self.change_transaction("c", "shop", amount="2")
        self.reads()
        self.assertEqual(len(views._cache), 1)
        self.store.overview("other", "2026")
        self.assertEqual(len(views._cache), 2)
        with mock.patch.object(views, "CACHE_ENTRIES", 1):
            self.change_transaction("c", "shop", amount="3")
            self.reads()
            self.assertEqual([key[1] for key in views._cache], ["owner"])


class SnapshotAndClockTests(CacheCase):
    def test_revision_and_projection_come_from_one_read_snapshot(self):
        with self.store._read("owner") as session:
            before = views._projection_revision(session, "owner")
            self.change_transaction("c", "shop", amount="99")  # another connection commits meanwhile
            self.assertEqual(views._projection_revision(session, "owner"), before)
            amounts = {row["entry_reference"]: row["payload"]["amount"]
                       for row in views.projection_snapshot(session, "owner")["transactions"]}
            self.assertEqual(amounts["shop"], "12.30")
        self.assertNotEqual(self.revision(), before)
        self.assertEqual(self.output("shop")["amount"], "99")

    def test_worker_commit_preserves_open_snapshot_and_refreshes_next_read(self):
        self.assertEqual(self.output("shop")["amount"], "12.30")
        with self.store._read("owner") as session:
            # An independent SQLite connection has no access to this worker's cache or SQLAlchemy pool.
            writer = sqlite3.connect(self.path)
            try:
                with writer:
                    writer.execute("UPDATE budget_transactions SET payload_json = json_set(payload_json, '$.amount', ?) "
                                   "WHERE account_id = ? AND entry_reference = ?", ("99", self.accounts["c"], "shop"))
            finally:
                writer.close()
            snapshot = self.store._projection(session, "owner")
            shop = next(row for row in snapshot["transactions"] if row["entry_reference"] == "shop")
            self.assertEqual(shop["payload"]["amount"], "12.30")
        self.assertEqual(self.output("shop")["amount"], "99")
        self.assertEqual(self.computed, 2)

    def test_clock_dependent_fields_are_evaluated_per_request(self):
        with self.sessions.begin() as session:
            for operation in ("transactions", "balances"):
                component = session.get(db.BudgetComponent, (self.accounts["a"], operation))
                if component is None:
                    component = db.BudgetComponent(account_id=self.accounts["a"], operation=operation)
                    session.add(component)
                component.last_attempt = component.last_success = self.now

        def freshness():
            rows = self.store.overview("owner", "2026")["scope"]["freshness"]
            value = next(row for row in rows if row["account_id"] == self.accounts["a"])
            return value["transactions"]["age_seconds"], value["transactions"]["stale"]

        self.assertEqual(freshness(), (0, False))
        self.now += 10 * 86400
        self.assertEqual(freshness(), (10 * 86400, True))
        with self.sessions.begin() as session:
            session.get(db.BudgetComponent, (self.accounts["a"], "transactions")).last_success = self.now
        self.assertEqual(freshness(), (0, False))
        first = self.store.transactions("owner", "2026", limit=1)
        self.now += views.CURSOR_TTL
        self.assert_invalid(lambda: self.store.transactions("owner", "2026", limit=1, cursor=first["next_cursor"]))
        # Acquisition state is read per request and never enters the projection key.
        self.assertEqual(self.computed, 1)

    def test_filters_and_pages_never_change_the_shared_projection(self):
        self.store.create_category("owner", "Synthetic Food")
        baseline = self.reads()
        for filters in ({"currency": "PLN"}, {"kind": "expense"}, {"category_id": "uncategorised"},
                        {"query": "shop"}, {"limit": 1}):
            self.store.transactions("owner", "2026", **filters)
            self.store.transfers("owner", "2026", **{key: value for key, value in filters.items()
                                                      if key in ("currency", "limit")})
        page = self.store.transactions("owner", "2026", limit=1)
        self.store.transactions("owner", "2026", limit=1, cursor=page["next_cursor"])
        self.store.overview("owner", "2026-12")
        self.assertEqual(self.reads(), baseline)
        self.assertEqual(baseline, self.fresh())

    def test_owners_never_share_a_projection(self):
        owner = self.store.overview("owner", "2026")
        other = self.store.overview("other", "2026")
        self.assertNotEqual(owner["snapshot_digest"], other["snapshot_digest"])
        self.assertEqual({key[1] for key in views._cache}, {"owner", "other"})
        views.clear_projection_cache()
        self.assertEqual(self.store.overview("other", "2026"), other)
        self.assertEqual(self.store.overview("owner", "2026"), owner)

    def test_writes_are_not_blocked_while_a_read_is_projecting(self):
        entered, release, results = threading.Event(), threading.Event(), {}
        original = views.projection_snapshot

        def held(session, owner, **kwargs):
            entered.set()
            self.assertTrue(release.wait(10))
            return original(session, owner, **kwargs)

        def read():
            results["read"] = self.store.overview("owner", "2026")

        with mock.patch.object(views, "projection_snapshot", side_effect=held):
            reader = threading.Thread(target=read)
            reader.start()
            self.assertTrue(entered.wait(10))
            started = time.monotonic()
            category = self.store.create_category("owner", "Synthetic Food")
            self.annotation(account="c", reference="shop", category_id=category["id"])
            self.assertLess(time.monotonic() - started, 5)
            release.set()
            reader.join(10)
        self.assertFalse(reader.is_alive())
        def categories(result):
            return {row["category_id"] for row in result["categories"]}

        self.assertEqual(categories(results["read"]), {None})  # its own snapshot, taken before the writes
        self.assertEqual(categories(self.store.overview("owner", "2026")), {None, category["id"]})


class WarmupTests(CacheCase):
    def _seed_recurring_and_loans(self):
        rule_key = self.path.parent / "warmup-rule.key"
        rule_key.write_bytes(b"synthetic-warmup-32-byte-rule-key")
        rule_key.chmod(0o400)
        env = mock.patch.dict(os.environ, {"HESTIA_BUDGET_RULE_KEY_FILE": str(rule_key)})
        env.start()
        self.addCleanup(env.stop)
        preview = self.store.preview_rule("owner", {
            "rule_id": None, "expected_version": 0, "field": "description", "operator": "contains",
            "value": "SPŁATA KREDYTU", "category_id": None,
            "kind": "excluded", "priority": 10, "enabled": True,
        })
        self.store.save_rule("owner", preview["preview_id"])
        for idx, month in enumerate(("2026-08", "2026-09", "2026-10")):
            self.add_transaction(
                "c", f"sub-{idx}", amount="29.99", booking_date=f"{month}-10",
                remittance_information=["Synthetic Streaming Subscription"],
            )
            self.add_transaction(
                "c", f"mtg-{idx}", amount="1500.00", booking_date=f"{month}-05",
                remittance_information=["Synthetic mortgage instalment"],
            )
            self.add_transaction(
                "c", f"bank-loan-{idx}", amount="400.00", booking_date=f"{month}-12",
                remittance_information=["SPŁATA KREDYTU 1234567890"],
            )
        views.clear_projection_cache()
        self.computed = 0

    def test_warm_owner_populates_ledger_and_recurring_outside_read_lock_and_skips_repeat(self):
        from hestia.budget import ingress_credential, recurring as recurring_mod

        self._seed_recurring_and_loans()
        with self.sessions.begin() as session:
            session.add(db.User(username="viewer", password_hash="unused", role="viewer"))

        self.assertFalse(self.store.warm_owner("viewer"))
        self.assertFalse(self.store.warm_owner("missing-user"))

        # Even if called inside an MCP-restricted context, warm_owner runs in a clean unbound Context.
        restricted = ingress_credential.IngressCredential(
            username="owner", generation=0, owner="owner", mcp_ceiling=frozenset({"budget.view"}),
        )
        token = ingress_credential._BOUND.set(restricted)
        try:
            self.assertTrue(self.store.warm_owner("owner"))
        finally:
            ingress_credential._BOUND.reset(token)

        self.assertEqual(self.computed, 1)
        self.assertEqual(len(views._cache), 1)
        cached_snapshot = next(iter(views._cache.values()))
        self.assertIn("_recurring", cached_snapshot)
        self.assertIn("_forecast_recurring", cached_snapshot)

        # Subsequent repeat warm_owner and foreground recurring/overview reads do zero rebuilds.
        with mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("unexpected ledger scan")), \
                mock.patch.object(recurring_mod, "detect_recurring_charges",
                                  side_effect=AssertionError("unexpected recurring scan")):
            self.assertTrue(self.store.warm_owner("owner"))
            self.assertTrue(self.store.recurring("owner")["hints"])
            self.assertEqual(self.store.overview("owner", "2026-10")["currencies"][0]["currency"], "PLN")

        # When _cache was populated by an overview() read (no receipt_merchants yet), warm_owner stores _recurring.
        views.clear_projection_cache()
        self.store.overview("owner", "2026-10")
        overview_only = next(iter(views._cache.values()))
        self.assertNotIn("receipt_merchants", overview_only)
        self.assertNotIn("_recurring", overview_only)
        self.assertTrue(self.store.warm_owner("owner"))
        self.assertIn("receipt_merchants", overview_only)
        self.assertIn("_recurring", overview_only)
        self.assertIn("_forecast_recurring", overview_only)

        # When _recurring was already populated by a foreground read, warm_owner only fills _forecast_recurring.
        views.clear_projection_cache()
        self.assertTrue(self.store.recurring("owner")["hints"])
        partial_snapshot = next(iter(views._cache.values()))
        self.assertIn("_recurring", partial_snapshot)
        self.assertNotIn("_forecast_recurring", partial_snapshot)
        self.assertTrue(self.store.warm_owner("owner"))
        self.assertIn("_forecast_recurring", partial_snapshot)

        # If receipt_merchants changes concurrently while Phase 2 runs outside _read_lock, stale hints are discarded.
        views.clear_projection_cache()
        original_hints = views._recurring_hints

        def mutate_merchants(snapshot_view, *args, **kwargs):
            result = original_hints(snapshot_view, *args, **kwargs)
            if not views._cache:
                self.store.overview("owner", "2026-10")
            live = next(iter(views._cache.values()))
            live["receipt_merchants"] = {("c", "shop"): "Concurrent Invoice Shop"}
            return result

        with mock.patch.object(views, "_recurring_hints", side_effect=mutate_merchants):
            self.assertTrue(self.store.warm_owner("owner"))
        raced_snapshot = next(iter(views._cache.values()))
        self.assertNotIn("_recurring", raced_snapshot)
        self.assertNotIn("_forecast_recurring", raced_snapshot)

        # If an existing cached entry is evicted while Phase 2 runs (candidate is None and live is None), return False.
        views.clear_projection_cache()
        self.store.overview("owner", "2026-10")

        def evict_during_phase2(snapshot_view, *args, **kwargs):
            result = original_hints(snapshot_view, *args, **kwargs)
            views.clear_projection_cache()
            return result

        with mock.patch.object(views, "_recurring_hints", side_effect=evict_during_phase2):
            self.assertFalse(self.store.warm_owner("owner"))
        self.assertEqual(len(views._cache), 0)

        # Cooperative stop at every checkpoint: entry, after BEGIN, before cold projection, candidate publish,
        # post-publish, mid-recurring, pre-recurring-publish, and under _read_lock at recurring publish time.
        views.clear_projection_cache()
        self.assertFalse(self.store.warm_owner("owner", stop=lambda: True))
        self.assertEqual(len(views._cache), 0)

        for false_prefix in (1, 2, 3):
            views.clear_projection_cache()
            checks = iter([False] * false_prefix + [True])
            self.assertFalse(self.store.warm_owner("owner", stop=lambda it=checks: next(it)))
            self.assertEqual(len(views._cache), 0)

        for false_prefix in (4, 6):
            views.clear_projection_cache()
            checks = iter([False] * false_prefix + [True])
            self.assertFalse(self.store.warm_owner("owner", stop=lambda it=checks: next(it)))
            self.assertNotIn("_recurring", next(iter(views._cache.values())))

        views.clear_projection_cache()
        stop_after_first_pass = False

        def trip_stop_in_first_pass(snapshot_view, *args, **kwargs):
            nonlocal stop_after_first_pass
            result = original_hints(snapshot_view, *args, **kwargs)
            stop_after_first_pass = True
            return result

        with mock.patch.object(views, "_recurring_hints", side_effect=trip_stop_in_first_pass) as mocked_hints:
            self.assertFalse(self.store.warm_owner("owner", stop=lambda: stop_after_first_pass))
            self.assertEqual(mocked_hints.call_count, 1)
        self.assertNotIn("_recurring", next(iter(views._cache.values())))

        # Real multi-threaded Phase 3 _read_lock boundary stop race: stop flips while waiting to publish hints.
        views.clear_projection_cache()
        in_phase2 = threading.Event()
        release_phase2 = threading.Event()
        phase3_stop = threading.Event()
        phase3_result = []

        def gated_hints(snapshot_view, *args, **kwargs):
            in_phase2.set()
            if not release_phase2.wait(5):
                raise TimeoutError("phase 2 not released")
            return original_hints(snapshot_view, *args, **kwargs)

        with mock.patch.object(views, "_recurring_hints", side_effect=gated_hints):
            t_p3 = threading.Thread(target=lambda: phase3_result.append(
                self.store.warm_owner("owner", stop=phase3_stop.is_set)
            ))
            t_p3.start()
            self.assertTrue(in_phase2.wait(5))
            with views._read_lock:
                release_phase2.set()
                time.sleep(0.02)
                phase3_stop.set()
            t_p3.join(5)
        self.assertEqual(phase3_result, [False])
        self.assertNotIn("_recurring", next(iter(views._cache.values())))

        # Warmer stalled in SQLite never holds _read_lock: concurrent foreground reads in asyncio.run's default
        # executor complete immediately, asyncio.run() teardown exits within grace_seconds, and if a foreground
        # reader populated _cache while a cold warmer was in SQLite, _publish_candidate_snapshot reuses live.
        import asyncio
        from hestia.budget import analytics_api

        views.clear_projection_cache()
        real_projection_snapshot = views.projection_snapshot
        raced_once = False

        def populate_live_during_cold_build(*args, **kwargs):
            nonlocal raced_once
            res = real_projection_snapshot(*args, **kwargs)
            if threading.current_thread().name == "cold-race-worker" and not raced_once:
                raced_once = True
                self.store.overview("owner", "2026-10")
            return res

        with mock.patch.object(views, "projection_snapshot", side_effect=populate_live_during_cold_build):
            race_ok = []
            t_race = threading.Thread(
                target=lambda: race_ok.append(self.store.warm_owner("owner")),
                name="cold-race-worker",
            )
            t_race.start()
            t_race.join(5)
        self.assertEqual(race_ok, [True])
        self.assertIn("_recurring", next(iter(views._cache.values())))

        # A paused rev-1 cold warmer must never evict a newer rev-2 foreground snapshot, whereas a newer rev-3
        # warmer upgrades the cached rev-2 snapshot cleanly.
        views.clear_projection_cache()
        rev1_built = threading.Event()
        release_rev1 = threading.Event()

        def pause_rev1_after_build(*args, **kwargs):
            res = real_projection_snapshot(*args, **kwargs)
            if threading.current_thread().name == "rev1-warmer":
                rev1_built.set()
                release_rev1.wait(5)
            return res

        with mock.patch.object(views, "projection_snapshot", side_effect=pause_rev1_after_build):
            rev1_ok = []
            t_rev1 = threading.Thread(
                target=lambda: rev1_ok.append(self.store.warm_owner("owner")),
                name="rev1-warmer",
            )
            t_rev1.start()
            self.assertTrue(rev1_built.wait(5))
            self.store.create_category("owner", "Synthetic Rev2 Category")
            self.store.overview("owner", "2026-10")
            rev2_key = next(iter(views._cache))
            rev2_snapshot = views._cache[rev2_key]
            release_rev1.set()
            t_rev1.join(5)
        self.assertEqual(rev1_ok, [False])
        self.assertEqual(list(views._cache), [rev2_key])
        self.assertIs(views._cache[rev2_key], rev2_snapshot)

        self.store.create_category("owner", "Synthetic Rev3 Category")
        self.assertTrue(self.store.warm_owner("owner"))
        rev3_key = next(iter(views._cache))
        rev3_snapshot = views._cache[rev3_key]
        self.assertGreater(rev3_key[6][1], rev2_key[6][1])
        self.assertIn("_recurring", rev3_snapshot)

        # Even a higher-revision warm candidate must not evict an existing foreground entry whose non-revision
        # key fields (such as rotated rule-key ID) or generation differ.
        rotated_rule_key = self.path.parent / "warmup-rotated-rule.key"
        rotated_rule_key.write_bytes(b"rotated-synthetic-32byte-rulekey")
        rotated_rule_key.chmod(0o400)
        views.clear_projection_cache()
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_RULE_KEY_FILE": str(rotated_rule_key)}):
            rotated_store = views.BudgetAnalyticsViews(self.sessions, cursor_secret=self.store._cursor_secret)
            rotated_store.overview("owner", "2026-10")
            rotated_key = next(iter(views._cache))
            rotated_snapshot = views._cache[rotated_key]
        self.store.create_category("owner", "Synthetic Rev4 Under Old Key")
        self.assertFalse(self.store.warm_owner("owner"))
        self.assertEqual(list(views._cache), [rotated_key])
        self.assertIs(views._cache[rotated_key], rotated_snapshot)

        diff_gen_key = (*rotated_key[:6], (rotated_key[6][0] + b"-alt", rotated_key[6][1] + 10))
        self.assertEqual(views._remember_warm_candidate(diff_gen_key, {"owner": "owner"}), (None, False))
        self.assertIs(views._cache[rotated_key], rotated_snapshot)

        views.clear_projection_cache()
        warmer_in_sqlite = threading.Event()
        release_sqlite = threading.Event()

        def stall_warmer_sqlite(*args, **kwargs):
            if threading.current_thread().name == "hestia-budget-warm":
                warmer_in_sqlite.set()
                release_sqlite.wait(30)
            return real_projection_snapshot(*args, **kwargs)

        async def run_with_stalled_warmer():
            stalled = analytics_api._ProjectionWarmer(
                runner=lambda **kw: analytics_api.warm_projections(self.path, **kw),
                grace_seconds=0.05,
            )
            self.assertTrue(await asyncio.to_thread(warmer_in_sqlite.wait, 5))
            fg = await asyncio.to_thread(self.store.overview, "owner", "2026-10")
            self.assertEqual(fg["currencies"][0]["currency"], "PLN")
            await stalled.stop()
            return stalled

        stalled_warmer = None
        try:
            with mock.patch.object(views, "projection_snapshot", side_effect=stall_warmer_sqlite):
                t0 = time.monotonic()
                stalled_warmer = asyncio.run(run_with_stalled_warmer())
                self.assertLess(time.monotonic() - t0, 10)  # far below the 30 s of the stalled warmer
        finally:
            release_sqlite.set()
            if stalled_warmer is not None:
                stalled_warmer._thread.join(5)

    def test_foreground_overview_does_not_wait_for_detached_recurring_warmup(self):
        self._seed_recurring_and_loans()
        in_recurring = threading.Event()
        release_recurring = threading.Event()
        original_hints = views._recurring_hints

        def slow_recurring(*args, **kwargs):
            in_recurring.set()
            if not release_recurring.wait(10):
                raise TimeoutError("recurring warmup was not released")
            return original_hints(*args, **kwargs)

        with mock.patch.object(views, "_recurring_hints", side_effect=slow_recurring):
            warmer_thread = threading.Thread(target=lambda: self.store.warm_owner("owner"))
            warmer_thread.start()
            try:
                self.assertTrue(in_recurring.wait(10))
                t0 = time.monotonic()
                foreground = self.store.overview("owner", "2026-10")
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 2.0)
                self.assertEqual(self.computed, 1)
                self.assertEqual(foreground["currencies"][0]["currency"], "PLN")
            finally:
                release_recurring.set()
                warmer_thread.join(10)
        self.assertFalse(warmer_thread.is_alive())

    def test_warm_projections_bounds_owners_resolves_connections_and_honors_stop(self):
        import logging
        from hestia.budget import analytics_api
        from hestia.budget.analytics_core import AnalyticsError

        with mock.patch.object(analytics_api.store_sql, "is_users_db_authoritative", return_value=False):
            self.assertEqual(analytics_api.warm_projections(self.path), 0)

        with mock.patch.object(analytics_api, "init_db", side_effect=AssertionError("unexpected db init")):
            self.assertEqual(analytics_api.warm_projections(self.path, stop=lambda: True), 0)

        self.assertEqual(
            analytics_api.warm_projections(self.path, owners=(), connections=("bank",), stop=lambda: False),
            1,
        )

        views.clear_projection_cache()
        targeted_owners = []
        with self.sessions.begin() as session:
            session.add(db.User(username="aa-viewer", password_hash="unused", role="viewer"))
            for idx in range(views.CACHE_ENTRIES + 1):
                uname = f"extra-owner-{idx}"
                targeted_owners.append(uname)
                session.add(db.User(username=uname, password_hash="unused",
                                    role="admin", budget_owner=True))
        # Startup (owners=None) caps warmed budget owners at CACHE_ENTRIES.
        self.assertEqual(analytics_api.warm_projections(self.path), views.CACHE_ENTRIES)
        self.assertEqual(len(views._cache), views.CACHE_ENTRIES)

        # Mid-batch cooperative stop exits between owners.
        views.clear_projection_cache()
        warmed_seen = 0
        orig_warm = views.BudgetAnalyticsViews.warm_owner

        def count_and_stop(store_self, owner, *, stop=None):
            nonlocal warmed_seen
            ok = orig_warm(store_self, owner, stop=stop)
            if ok:
                warmed_seen += 1
            return ok

        with mock.patch.object(views.BudgetAnalyticsViews, "warm_owner", autospec=True, side_effect=count_and_stop):
            self.assertEqual(
                analytics_api.warm_projections(self.path, owners=tuple(targeted_owners), stop=lambda: warmed_seen >= 1),
                1,
            )

        # Targeted batch does NOT drop owners past CACHE_ENTRIES, and isolates per-owner failures.
        views.clear_projection_cache()

        def fail_first_owner(store_self, owner, *, stop=None):
            if owner == targeted_owners[0]:
                raise AnalyticsError("budget_analytics_limit", 413)
            return orig_warm(store_self, owner, stop=stop)

        with self.assertLogs("hestia.budget.analytics_api", logging.WARNING) as logs, \
                mock.patch.object(views.BudgetAnalyticsViews, "warm_owner", autospec=True, side_effect=fail_first_owner):
            self.assertEqual(
                analytics_api.warm_projections(
                    self.path, owners=("owner", *targeted_owners),
                ),
                len(targeted_owners),
            )
        self.assertIn("Budget owner projection warm-up failed (AnalyticsError)", "".join(logs.output))
        self.assertNotIn(targeted_owners[0], "".join(logs.output))
        cached_owners = {key[1] for key in views._cache}
        self.assertIn(targeted_owners[-1], cached_owners)


class WarmerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_post_write_connection_schedule_failure_logging_and_shutdown(self):
        import asyncio
        import logging
        from aiohttp import web as aio_web
        from aiohttp.test_utils import TestClient, TestServer
        from hestia import auth, store_sql, web
        from hestia.budget import analytics_api, api as budget_api
        from tests import test_budget_store as store_fixture

        views.clear_projection_cache()
        self.addCleanup(views.clear_projection_cache)
        self.addCleanup(db.reset_engine_cache)

        # Bare app without analytics_api.register and JSON-mode app are safe no-ops for schedule_connection_warmup.
        bare = aio_web.Application()
        analytics_api.schedule_connection_warmup(bare, "bank")

        json_app = aio_web.Application()
        with mock.patch.dict(os.environ, {analytics_api.FLAG: "1", "HESTIA_PERSIST": "json"}):
            analytics_api.register(json_app, lambda *_a, **_kw: None, auth_enabled=True, session_secret=b"s" * 32)
            client_json = TestClient(TestServer(json_app))
            await client_json.start_server()
            analytics_api.schedule_connection_warmup(json_app, "bank")
            await client_json.close()

        # Direct unit test of _ProjectionWarmer error logging, deterministic coalescing, and post-stop no-ops.
        calls = []
        startup_entered = asyncio.Event()
        release_startup = threading.Event()
        batch_ran = asyncio.Event()
        loop = asyncio.get_running_loop()

        def failing_then_recording(*, owners=None, connections=(), stop=None):
            calls.append((owners, connections, stop()))
            if len(calls) == 1:
                loop.call_soon_threadsafe(startup_entered.set)
                release_startup.wait(5)
                raise RuntimeError("PRIVATE path detail")
            loop.call_soon_threadsafe(batch_ran.set)
            return 1

        with self.assertLogs("hestia.budget.analytics_api", logging.WARNING) as logs:
            warmer = analytics_api._ProjectionWarmer(runner=failing_then_recording)
            self.assertTrue(warmer._thread.daemon)
            await asyncio.wait_for(startup_entered.wait(), 5)
            warmer.schedule("alice")
            warmer.schedule("alice")
            warmer.schedule("bob")
            warmer.schedule_connection("conn-1")
            warmer.schedule_connection("conn-1")
            warmer.schedule_connection("conn-2")
            release_startup.set()
            await asyncio.wait_for(batch_ran.wait(), 5)
            await warmer.stop()
        self.assertIn("Budget projection warm-up failed (RuntimeError)", "".join(logs.output))
        self.assertNotIn("PRIVATE", "".join(logs.output))
        self.assertEqual(calls[0][:2], (None, ()))
        self.assertEqual(calls[1][:2], (("alice", "bob"), ("conn-1", "conn-2")))
        warmer.schedule("ignored-after-stop")
        warmer.schedule_connection("ignored-conn-after-stop")

        # Held-owner + saturated 1-worker default executor shutdown regression:
        # stop() waits only for its grace time, purely on the event loop, even when the default executor is saturated,
        # and late daemon-thread exit after loop.close() suppresses RuntimeError cleanly.
        from concurrent.futures import ThreadPoolExecutor

        def check_saturated_default_executor_stop():
            isolated = asyncio.new_event_loop()
            one_worker = ThreadPoolExecutor(max_workers=1)
            isolated.set_default_executor(one_worker)
            exec_started = threading.Event()
            release_exec = threading.Event()
            held_started = threading.Event()
            release_held = threading.Event()

            def saturate_executor():
                exec_started.set()
                release_exec.wait(30)

            def held_runner(*, owners=None, connections=(), stop=None):
                held_started.set()
                release_held.wait(30)
                return 0

            async def scenario():
                _bg_exec = isolated.run_in_executor(None, saturate_executor)
                self.assertTrue(exec_started.wait(5))
                held_warmer = analytics_api._ProjectionWarmer(runner=held_runner, grace_seconds=0.05)
                self.assertTrue(held_started.wait(5))
                await asyncio.wait_for(held_warmer.stop(), 10)  # far below the 30 s that both are held
                self.assertTrue(held_warmer.stopping.is_set())
                return held_warmer, _bg_exec

            held_warmer = None
            try:
                held_warmer, _ = isolated.run_until_complete(scenario())
            finally:
                release_exec.set()
                one_worker.shutdown(wait=True)
                isolated.close()
                release_held.set()
                if held_warmer is not None:
                    held_warmer._thread.join(5)

        await asyncio.to_thread(check_saturated_default_executor_stop)

        # Full aiohttp app lifecycle: startup warm-up + projection write vs non-projection write + slot-cleared write.
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "web-warm.db"
            secret_bytes = b"synthetic-session-secret-for-warmup-test"
            origin = "https://hestia.example.test"
            rule_key = Path(tmp) / "rule.key"
            rule_key.write_bytes(b"synthetic-32-byte-rule-key-value")
            rule_key.chmod(0o400)
            env = {
                "HESTIA_PERSIST": "sqlite",
                "HESTIA_DB": str(db_file),
                "HESTIA_BUDGET_HTTP_ENABLED": "1",
                "HESTIA_BUDGET_ANALYTICS_ENABLED": "1",
                "HESTIA_BUDGET_PUBLIC_ORIGIN": origin,
                "HESTIA_PUBLIC_ORIGIN": origin,
                "HESTIA_BUDGET_RULE_KEY_FILE": str(rule_key),
                "HESTIA_BUDGET_JOBS_ENABLED": "0",
                "HESTIA_BUDGET_POLLER_ENABLED": "0",
            }
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(web, "_AUTH_ENABLED", True), \
                    mock.patch.object(web, "_SESSION_SECRET", secret_bytes), \
                    mock.patch.object(auth, "load_users", return_value={"alice": "unused"}):
                engine, sessions = db.init_db(db_file)
                store_sql.cutover_users(engine, {"alice": "unused"})
                store_sql.activate_catalog_compat(path=db_file)
                store_sql.activate_sessions_v2(path=db_file)
                with sessions.begin() as s:
                    s.get(db.User, "alice").budget_owner = True
                store = views.BudgetAnalyticsViews(sessions, cursor_secret=secret_bytes)
                store_fixture.prepare_selected(store, store_fixture.configuration(owner="alice"))
                views.clear_projection_cache()

                from types import SimpleNamespace
                from tests.test_budget_api import quiet_startup
                app = web.make_app(SimpleNamespace())
                client = TestClient(TestServer(app))
                with quiet_startup():
                    await client.start_server()
                try:
                    for _ in range(50):
                        if len(views._cache) == 1:
                            break
                        await asyncio.sleep(0.02)
                    self.assertEqual(len(views._cache), 1)
                    initial_rev = next(iter(views._cache))[6]

                    cookie = auth.make_session(
                        "alice", now=web._now(), secret=secret_bytes, generation=0,
                        purpose=auth.SESSION_PURPOSE_BROWSER,
                    )
                    headers = {
                        "Cookie": f"hestia_session={cookie}",
                        "Origin": origin,
                        "Content-Type": "application/json",
                    }
                    # Projection-mutating write schedules an automatic background re-warm of the new revision.
                    resp = await client.post(
                        "/api/budget/analytics/category-create",
                        data=json.dumps({"name": "Synthetic Warm Category"}),
                        headers=headers,
                    )
                    self.assertEqual(resp.status, 200)
                    cat_id = (await resp.json())["category"]["id"]
                    for _ in range(50):
                        if views._cache and next(iter(views._cache))[6] != initial_rev:
                            break
                        await asyncio.sleep(0.02)
                    self.assertNotEqual(next(iter(views._cache))[6], initial_rev)

                    # Non-projection write (spending-limit-save) succeeds without scheduling a warm-up.
                    limit_resp = await client.post(
                        "/api/budget/analytics/spending-limit-save",
                        data=json.dumps({
                            "category_id": cat_id, "currency": "PLN", "monthly_limit": "500.00",
                            "warning_percent": 80, "enabled": True, "expected_version": 0,
                        }),
                        headers=headers,
                    )
                    self.assertEqual(limit_resp.status, 200)

                    # Connection warm-up schedule while slot is active.
                    analytics_api.schedule_connection_warmup(app, "bank")

                    # Request cancellation after _write commits still schedules warm-up via finally block.
                    pre_cancel_rev = next(iter(views._cache))[6]
                    real_settled = budget_api._settled_thread

                    async def commit_then_cancel(fn):
                        await real_settled(fn)
                        raise asyncio.CancelledError

                    import aiohttp
                    with mock.patch.object(budget_api, "_settled_thread", side_effect=commit_then_cancel), \
                            self.assertRaises(aiohttp.ClientError):
                        await client.post(
                            "/api/budget/analytics/category-create",
                            data=json.dumps({"name": "Synthetic Cancelled-After-Commit Category"}),
                            headers=headers,
                        )
                    for _ in range(50):
                        if views._cache and next(iter(views._cache))[6] != pre_cancel_rev:
                            break
                        await asyncio.sleep(0.02)
                    self.assertNotEqual(next(iter(views._cache))[6], pre_cancel_rev)

                    # Write when warmer slot is None (e.g. disabled) still succeeds cleanly.
                    active_warmer = app[analytics_api._WARMER_SLOT].warmer
                    app[analytics_api._WARMER_SLOT].warmer = None
                    try:
                        resp2 = await client.post(
                            "/api/budget/analytics/category-create",
                            data=json.dumps({"name": "Synthetic Second Category"}),
                            headers=headers,
                        )
                        self.assertEqual(resp2.status, 200)
                    finally:
                        app[analytics_api._WARMER_SLOT].warmer = active_warmer
                finally:
                    await client.close()


class ProductionShapeTests(ProjectionCase):
    def test_panel_and_projection_match_master_on_the_profile_fixture(self):
        views.clear_projection_cache()
        self.addCleanup(views.clear_projection_cache)
        with self.sessions.begin() as session:
            session.add(db.User(username=synthetic.OWNER, password_hash="unused", role="admin"))
        synthetic.seed_ledger(self.sessions)
        rule_key = self.rule_key_file.with_name("profile.key")
        rule_key.write_bytes(synthetic.RULE_SECRET)
        rule_key.chmod(0o400)
        self.now = synthetic.AS_OF.timestamp()
        store = views.BudgetAnalyticsViews(self.sessions, clock=lambda: self.now, cursor_secret=synthetic.SESSION_SECRET)
        environment = {"HESTIA_BUDGET_RULE_KEY_FILE": str(rule_key), "HESTIA_BUDGET_RECEIPTS_ENABLED": "1"}
        with mock.patch.dict(os.environ, environment):
            # Captured using the identical synthetic fixture on 4c48100. The projection hash
            # covers rule priority, effective kinds, fingerprints, exclusions and transfer state. It also covers every
            # column of an annotation, so budget_period (#562) changed it; the rows, transfers and counts did not change.
            self.assertEqual(synthetic._projection_digest(self.sessions),
                             "458e68e9064668e43ca0c7a6fadb5e0c5f7a440b033df0b7489ed8dcacb308af")
            with mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("scanned unchanged ledger")):
                panel = store.uncategorised(synthetic.OWNER)
            # The panel now groups eligible debits by merchant and currency.
            self.assertEqual(synthetic._digest(panel),
                             "d14251d8ac4d067a5d06b6becdcda8c99a5eb1b9bd20b672ec3be346569e8156")


class RowCacheTests(CacheCase):
    def _snap(self, *, classify=True, secret=None, key_id=None, owner="owner"):
        with self.sessions() as session:
            return views.projection_snapshot(
                session, owner, classify=classify, account_secret=secret, account_key_id=key_id)

    @staticmethod
    def _summary(snapshot):
        return (
            snapshot["digest"],
            [
                (row["account_id"], row["entry_reference"], row["financial_fp"], row["transfer_fp"],
                 row["metadata"], row["annotation"], row["effective"], row["source"], row["uncertain"],
                 row["eligible"], row["transfer"])
                for row in snapshot["_records"]
            ],
        )

    def _assert_matches_fresh(self, *, secret=None, key_id=None):
        incremental = self._snap(secret=secret, key_id=key_id)
        views.clear_projection_cache()
        fresh = self._snap(secret=secret, key_id=key_id)
        self.assertEqual(self._summary(incremental), self._summary(fresh))
        return incremental

    def test_row_cache_reuses_unchanged_rows_and_tracks_every_input(self):
        self.add_transaction("c", "second", amount="25.00", remittance_information=["Synthetic OTHER"])
        self.store.create_category("owner", "Synthetic Food")
        initial = self._snap()
        self.assertEqual(len(views._row_cache), 1)

        # Identical second rebuild reuses every row without re-parsing any payload JSON.
        with mock.patch.object(views, "_payload", side_effect=AssertionError("unexpected payload parse")):
            repeated = self._snap()
        self.assertEqual(self._summary(repeated), self._summary(initial))

        # Editing one annotation (even without bumping version) reparses 0 payloads and matches fresh.
        with self.sessions.begin() as session:
            session.add(db.BudgetAnnotation(
                account_id=self.accounts["c"], entry_reference="shop", owner="owner",
                mode="manual", category_id=None, kind="excluded",
                ledger_fingerprint=initial["_records"][0]["financial_fp"],
                version=1, updated_at=self.now,
            ))
            shop_fp = next(row["financial_fp"] for row in initial["_records"] if row["entry_reference"] == "shop")
            session.get(db.BudgetAnnotation, (self.accounts["c"], "shop")).ledger_fingerprint = shop_fp
        with mock.patch.object(views, "_payload", side_effect=AssertionError("unexpected payload parse")):
            self._snap()
        self._assert_matches_fresh()

        # Rewriting an annotation in place with the same version still invalidates that row only.
        with self.sessions.begin() as session:
            row = session.get(db.BudgetAnnotation, (self.accounts["c"], "shop"))
            row.kind, row.mode = "auto", "auto"
        with mock.patch.object(views, "_payload", side_effect=AssertionError("unexpected payload parse")):
            self._snap()
        self._assert_matches_fresh()

        # Adding a rule invalidates rules_stamp while reusing parsed base rows for every transaction.
        with self.sessions.begin() as session:
            session.add(db.BudgetRule(
                id="rule-other", owner="owner", field="description", operator="contains", value="Synthetic OTHER",
                category_id=None, kind="excluded", priority=10, enabled=True, version=1,
                created_at=self.now, updated_at=self.now,
            ))
        self._assert_matches_fresh()
        with mock.patch.object(views, "_payload", side_effect=AssertionError("unexpected payload parse")):
            with self.sessions.begin() as session:
                session.add(db.BudgetRule(
                    id="rule-shop", owner="owner", field="description", operator="contains", value="Synthetic SHOP",
                    category_id=None, kind="excluded", priority=5, enabled=True, version=1,
                    created_at=self.now, updated_at=self.now,
                ))
            self._snap()
        self._assert_matches_fresh()

        # Changing metadata payload_json with the same ledger_fingerprint reparses only that row.
        with self.sessions.begin() as session:
            fp = next(r["financial_fp"] for r in self._snap()["_records"] if r["entry_reference"] == "shop")
            session.merge(db.BudgetTransactionMetadata(
                account_id=self.accounts["c"], entry_reference="shop", owner="owner",
                ledger_fingerprint=fp, payload_json=json.dumps({"creditor_name": "Synthetic A"}),
                provenance_json="{}", source="bank", observed_at=self.now, version=1,
            ))
        self._snap()
        with self.sessions.begin() as session:
            row = session.get(db.BudgetTransactionMetadata, (self.accounts["c"], "shop"))
            row.payload_json = json.dumps({"creditor_name": "Synthetic B"})
        parsed = []
        real_payload = views._payload
        with mock.patch.object(views, "_payload", side_effect=lambda raw: (parsed.append(raw), real_payload(raw))[1]):
            self._snap()
        self.assertEqual(len(parsed), 1)
        self._assert_matches_fresh()

        # Changing row source / uncertain or deleting a row updates and evicts cleanly.
        with self.sessions.begin() as session:
            tx = session.get(db.BudgetTransaction, (self.accounts["c"], "second"))
            tx.uncertain = True
        self._assert_matches_fresh()
        with self.sessions.begin() as session:
            session.delete(session.get(db.BudgetTransaction, (self.accounts["c"], "second")))
        after_delete = self._assert_matches_fresh()
        entry = next(iter(views._row_cache.values()))
        self.assertNotIn((self.accounts["c"], "second"), entry[2])
        self.assertEqual(len(entry[2]), len(after_delete["_records"]))

        # Account identity or card-flag change invalidates env_stamp; classify=False never touches _row_cache.
        with self.sessions.begin() as session:
            session.merge(db.BudgetAccountIdentity(
                account_id=self.accounts["c"], owner="owner",
                identities_json=json.dumps([identity("PL00000000000000000000000099")]),
                source="bank", observed_at=self.now, version=2,
            ))
        self._assert_matches_fresh()
        views.clear_projection_cache()
        bare = self._snap(classify=False)
        self.assertEqual(views._row_cache, {})
        self.assertEqual(bare["digest"], self._snap()["digest"])

    def test_row_cache_isolates_rule_secrets_and_bounds_entries(self):
        secret_a = b"a" * 32
        secret_b = b"b" * 32
        kid_a = analytics_core.counterparty_key_id(secret_a)
        kid_b = analytics_core.counterparty_key_id(secret_b)
        self._snap(secret=secret_a, key_id=kid_a)
        self.assertEqual(len(views._row_cache), 1)
        # Rotating the rule secret replaces the prior entry for the same (bind, owner).
        self._snap(secret=secret_b, key_id=kid_b)
        self.assertEqual(len(views._row_cache), 1)
        self.assertEqual(next(iter(views._row_cache))[4], kid_b)
        # LRU bound holds at CACHE_ENTRIES across distinct owners.
        for idx in range(views.CACHE_ENTRIES + 1):
            owner = f"synthetic-extra-{idx}"
            with self.sessions.begin() as session:
                session.add(db.User(username=owner, password_hash="unused", role="admin"))
            self._snap(owner=owner)
        self.assertEqual(len(views._row_cache), views.CACHE_ENTRIES)
        views.clear_projection_cache()
        self.assertEqual(views._row_cache, {})


if __name__ == "__main__":
    unittest.main()
