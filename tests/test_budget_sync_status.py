"""The ``bank_sync_status`` tool: what the owner sees and what a delegate must not see (#597). Synthetic data only."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest

from hestia import authz, db, store_sql
from hestia.budget import ingress_credential, sync_status
from hestia.budget.analytics_core import AnalyticsError
from hestia.budget.store import ledger_coverage_meta_key
from hestia.budget.views import BudgetHTTPStore
from tests.test_budget_analytics_core import identity
from tests.test_budget_analytics_store import AnalyticsCase

HOUR = 3600
IBAN_ID = "mainPL61-1090-1014-0000-0712-1981-2874"


class SyncStatusTests(AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 12, 19, 12, tzinfo=timezone.utc).timestamp()
        with self.sessions.begin() as session:
            self.connection = session.get(db.BudgetAccount, self.accounts["a"]).connection_id
            session.get(db.BudgetConnection, self.connection).valid_until = self.now + 90 * 24 * HOUR
            for account_id in self.accounts.values():
                for operation in ("balances", "transactions"):
                    session.merge(db.BudgetComponent(
                        account_id=account_id, operation=operation, last_attempt=self.now - 120,
                        last_success=self.now - 120, failures=0, next_attempt=0,
                    ))

    def change(self, model, key, **values):
        """Set columns of one row and return the old values."""
        with self.sessions.begin() as session:
            row = session.get(model, key)
            old = {name: getattr(row, name) for name in values}
            for name, value in values.items():
                setattr(row, name, value)
        return old

    def read(self, actor="owner", owner="owner"):
        store = BudgetHTTPStore(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only")
        credential = ingress_credential.IngressCredential(
            username=actor, generation=None, owner=owner, mcp_ceiling=frozenset({"budget.view"}))
        with ingress_credential.bound(credential):
            return sync_status.read_bank_sync_status(store, owner, actor=actor)

    def account(self, view, name="a"):
        return next(account for connection in view["connections"] for account in connection["accounts"]
                    if account["account_id"] == self.accounts[name])

    def add_delegate(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.provision_budget_owner("owner", path=self.path)
        with self.sessions.begin() as session:
            session.add(db.User(username="delegate", password_hash="x", role="viewer", disabled=False))
            session.flush()
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add(db.PermissionGrant(username="delegate", permission_id="budget.view", target_owner="owner"))

    def test_fresh_accounts_of_the_owner_without_connection_ids(self):
        with self.sessions.begin() as session:
            main = session.get(db.BudgetConnection, self.connection)
            session.add(db.BudgetConnection(
                id=IBAN_ID, owner="owner", application_id=main.application_id, bank_name="A Synthetic Bank",
                country="PL", enabled=True, paused=False, valid_until=None, failures=0, next_attempt=0,
            ))
        view = self.read()
        self.assertEqual(view["evaluated_at"], self.now)
        self.assertFalse(view["delegated"])
        self.assertEqual(view["summary"], {
            "connection_count": 2, "account_count": 4, "selected_account_count": 4, "stale_account_count": 0,
            "renewal_due_count": 0, "attention_count": 0, "error_account_count": 0,
        })
        empty, main = view["connections"]
        self.assertEqual((empty["bank_name"], empty["accounts"]), ("A Synthetic Bank", []))
        self.assertEqual({account["account_id"] for account in main["accounts"]},
                         {self.accounts[name] for name in "abcd"})
        self.assertIn("request_limits", main)
        self.assertEqual(self.account(view)["components"]["transactions"]["age_seconds"], 120)
        self.assertNotIn("2874", json.dumps(view))
        self.assertFalse([connection for connection in view["connections"] if "connection_id" in connection])

    def test_the_summary_counts_what_needs_the_owner(self):
        self.change(db.BudgetComponent, (self.accounts["a"], "transactions"), last_success=self.now - 37 * HOUR)
        self.change(db.BudgetComponent, (self.accounts["b"], "balances"), last_error="rate_limit")
        self.change(db.BudgetAccount, self.accounts["c"], last_error="transactions_rate_limit")
        self.change(db.BudgetConnection, self.connection, valid_until=self.now + 3 * 24 * HOUR)
        summary = self.read()["summary"]
        self.assertEqual((summary["stale_account_count"], summary["error_account_count"]), (1, 2))
        self.assertEqual((summary["renewal_due_count"], summary["attention_count"]), (1, 0))

        # After the bank ended the consent no account shows an error of its own, but the owner has to act.
        self.change(db.BudgetConnection, self.connection, last_error="expired_session", attention="expired_session")
        self.assertEqual(self.read()["summary"]["attention_count"], 1)

        # Accounts that aren't in use need nothing.
        for name, values in (("a", {"enabled": False}), ("b", {"closed": True}), ("c", {"configured": False})):
            self.change(db.BudgetAccount, self.accounts[name], **values)
        view = self.read()
        self.assertEqual({name: view["summary"][name] for name in (
            "account_count", "selected_account_count", "stale_account_count", "error_account_count")},
            {"account_count": 4, "selected_account_count": 1, "stale_account_count": 0, "error_account_count": 0})
        shown = {name: self.account(view, name) for name in "abcd"}
        self.assertEqual([(shown[name]["selected"], shown[name]["closed"]) for name in "abcd"],
                         [(False, False), (False, True), (False, False), (True, False)])

    def test_coverage_says_which_days_are_stored_and_whether_the_balance_was_read_with_them(self):
        self.assertIsNone(self.account(self.read())["ledger_coverage"])
        read_at = self.now - 120
        key = ledger_coverage_meta_key(self.accounts["a"])
        with self.sessions.begin() as session:
            session.add(db.AppMeta(key=key, value="{}"))
        for balances_at, transactions_at, newest_balance_at, together in (
            (read_at, read_at, read_at, True), (read_at - 60, read_at, read_at, False),
            (read_at, read_at - 60, read_at, False), (read_at - 60, read_at - 60, read_at, False),
            (read_at, read_at, self.now, False),
            # Each is the newest of its kind, but they come from two reads.
            (read_at - 60, read_at, read_at - 60, False),
        ):
            with self.subTest(balances_at=balances_at, transactions_at=transactions_at, newest=newest_balance_at):
                self.change(db.BudgetComponent, (self.accounts["a"], "balances"), last_success=newest_balance_at)
                self.change(db.AppMeta, key, value=json.dumps({
                    "balances_at": balances_at, "transactions_at": transactions_at,
                    "date_from": "2026-09-01", "date_to": "2026-12-19",
                }))
                self.assertEqual(self.account(self.read())["ledger_coverage"], {
                    "date_from": "2026-09-01", "date_to": "2026-12-19", "read_with_balance": together})
        self.change(db.AppMeta, key, value="damaged")
        with self.assertRaises(AnalyticsError) as failure:
            self.read()
        self.assertEqual(failure.exception.status, 500)

    def test_digits_of_an_account_that_is_not_in_use_come_only_from_an_import(self):
        account = self.accounts["a"]
        with self.sessions.begin() as session:
            session.add(db.BudgetAccountIdentity(
                account_id=account, owner="owner", source="offline_import", observed_at=self.now, version=1,
                identities_json=json.dumps([identity("61109010140000071219812874")]),
            ))
        for values, label in (({}, "•• 2874"), ({"enabled": False}, None), ({"configured": False}, None),
                              ({"closed": True}, None)):
            with self.subTest(values=values):
                old = self.change(db.BudgetAccount, account, **values)
                self.assertEqual(self.account(self.read())["account_label"], label)
                self.change(db.BudgetAccount, account, **old)
        with self.sessions.begin() as session:
            session.add(db.BudgetAccountDisplay(
                account_id=account, product="Synthetic Current", currency="PLN", masked_suffix="4411",
                source="offline_import", observed_at=self.now, imported_at=self.now, digest="0" * 64,
            ))
        self.change(db.BudgetAccount, account, closed=True, kind="current", kind_confirmed_at=self.now)
        shown = self.account(self.read())
        self.assertEqual([shown[name] for name in ("account_label", "product", "currency", "kind")],
                         ["•• 4411", "Synthetic Current", "PLN", "current"])
        self.change(db.BudgetAccount, self.accounts["b"], kind="savings", kind_confirmed_at=None)
        self.assertEqual(self.account(self.read(), "b")["kind"], "unknown")

    def test_a_delegate_cannot_tell_that_anything_failed(self):
        self.add_delegate()
        account = self.accounts["a"]
        component = (account, "transactions")
        view = self.read("delegate")
        self.assertTrue(view["delegated"])
        self.assertIsNone(view["summary"]["error_account_count"])
        self.assertIsNone(view["summary"]["attention_count"])
        self.assertNotIn("request_limits", view["connections"][0])
        owner_only = (
            (db.BudgetConnection, self.connection, {"last_error": "rate_limit"}),
            (db.BudgetConnection, self.connection, {"last_error": "expired_session", "attention": "expired_session"}),
            (db.BudgetConnection, self.connection, {"failures": 3}),
            (db.BudgetConnection, self.connection, {"next_attempt": self.now + 600}),
            (db.BudgetAccount, account, {"last_error": "transactions_rate_limit"}),
            (db.BudgetComponent, component, {"last_error": "rate_limit", "failures": 2}),
            (db.BudgetComponent, component, {"attempt_id": "synthetic", "lease_until": self.now - 1}),
            (db.BudgetComponent, component, {"next_attempt": self.now + 900}),
            (db.BudgetComponent, component, {"backoff_until": self.now + 900}),
            (db.BudgetComponent, component, {"retry_at": self.now + 900}),
            (db.BudgetComponent, component, {"suspended": True}),
        )
        for last_success, state in ((self.now - 120, "ok"), (self.now - 40 * HOUR, "ready"), (None, "never")):
            self.change(db.BudgetComponent, component, last_success=last_success)
            for_delegate, for_owner = self.read("delegate"), self.read()
            self.assertEqual(self.account(for_delegate)["components"]["transactions"]["state"], state)
            for model, key, values in owner_only:
                with self.subTest(state=state, values=values):
                    old = self.change(model, key, **values)
                    self.assertEqual(self.read("delegate"), for_delegate)
                    self.assertNotEqual(self.read(), for_owner)
                    self.change(model, key, **old)

    def test_an_owner_without_a_bank(self):
        with self.sessions.begin() as session:
            session.add(db.User(username="new", password_hash="x", role="admin", disabled=False, budget_owner=True))
        view = self.read("new", owner="new")
        self.assertEqual(view["connections"], [])
        self.assertEqual(set(view["summary"].values()), {0})


if __name__ == "__main__":
    unittest.main()
