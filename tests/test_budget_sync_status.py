"""Read-only bank_sync_status unit and delegate-masking tests (#597). Synthetic data only."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest
from unittest import mock

from hestia import authz, db, store_sql
from hestia.budget import ingress_credential, month_budget, sync_status
from hestia.budget.store import BudgetNotFound, ledger_coverage_meta_key
from hestia.budget.views import BudgetHTTPStore, BudgetQueryError
from tests.test_budget_analytics_core import identity
from tests.test_budget_analytics_store import AnalyticsCase


class SyncStatusTests(AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc).timestamp()
        self.http_store = BudgetHTTPStore(
            self.sessions, clock=lambda: self.now, cursor_secret=b"sync-status-test-secret",
        )

    def test_parse_sync_status_arguments(self):
        self.assertEqual(sync_status.parse_sync_status_arguments(None), {"connection_id": None})
        self.assertEqual(
            sync_status.parse_sync_status_arguments({"connection_id": "conn-1"}),
            {"connection_id": "conn-1"},
        )
        for bad in (
            "not-a-dict",
            {"extra": "1"},
            {"connection_id": 123},
            {"connection_id": ""},
            {"connection_id": "   "},
            {"connection_id": "x" * (sync_status.MAX_CONNECTION_ID + 1)},
            {"connection_id": "bad\x07id"},
        ):
            with self.subTest(bad=bad), self.assertRaises(BudgetQueryError):
                sync_status.parse_sync_status_arguments(bad)

    def test_owner_and_delegate_sync_status_freshness_coverage_iban_masking_and_delegate_neutrality(self):
        acc_a = self.accounts["a"]
        acc_b = self.accounts["b"]
        acc_c = self.accounts["c"]
        acc_d = self.accounts["d"]
        iban_conn_raw = "PL61109010140000071219818874"
        with self.sessions.begin() as session:
            row_a = session.get(db.BudgetAccount, acc_a)
            row_b = session.get(db.BudgetAccount, acc_b)
            row_c = session.get(db.BudgetAccount, acc_c)
            row_d = session.get(db.BudgetAccount, acc_d)
            conn_id = row_a.connection_id
            conn = session.get(db.BudgetConnection, conn_id)
            conn.bank_name = "Synthetic Bank"
            conn.valid_until = self.now + 86400 * 3  # renewal_due (<= 7 days)
            conn.last_error = "rate_limit"
            conn.attention = "reauthorize"
            conn.failures = 2
            conn.next_attempt = self.now + 600

            # Also add a connection whose operator ID is a compact IBAN:
            session.add(db.BudgetConnection(
                id=iban_conn_raw, owner="owner", application_id=conn.application_id,
                bank_name="IBAN ID Bank", country="PL",
                enabled=True, paused=False, valid_until=self.now + 86400 * 30,
                failures=0, next_attempt=0,
            ))

            row_a.enabled = True
            row_a.configured = True
            row_a.kind = "current"
            row_a.kind_confirmed_at = self.now - 3600
            row_a.last_error = "transactions_rate_limit"
            row_a.balances_json = json.dumps([
                {
                    "name": "Available",
                    "balance_type": "ITAV",
                    "balance_amount": {"amount": "1200.00", "currency": "PLN"},
                    "reference_date": "2026-12-19",
                },
                {
                    "name": "Booked",
                    "balance_type": "ITBD",
                    "balance_amount": {"amount": "1200.00", "currency": "PLN"},
                },
            ])

            # acc_b: fresh balance WITH transient component error (delegate must see state="ok", failures=0!)
            row_b.enabled = True
            row_b.configured = True
            row_b.kind_confirmed_at = None
            row_b.balances_json = "not-valid-json"

            # acc_c: stale balance WITH component error + empty balances_json
            row_c.enabled = True
            row_c.configured = True
            row_c.balances_json = ""

            # acc_d: never-succeeded balance WITH component error (delegate must see state="never", failures=0!)
            row_d.enabled = True
            row_d.configured = True
            row_d.balances_json = json.dumps({"not": "a-list"})

            session.merge(db.BudgetComponent(
                account_id=acc_a, operation="balances",
                last_attempt=self.now - 120, last_success=self.now - 120,
                failures=0, next_attempt=0,
            ))
            session.merge(db.BudgetComponent(
                account_id=acc_a, operation="transactions",
                last_attempt=self.now - 120, last_success=self.now - 120,
                failures=0, next_attempt=0,
            ))
            session.merge(db.BudgetComponent(
                account_id=acc_b, operation="balances",
                last_attempt=self.now - 60, last_success=self.now - 120,
                last_error="provider_timeout", failures=3, next_attempt=self.now + 900,
                retry_at=self.now + 900, suspended=True,
            ))
            session.merge(db.BudgetComponent(
                account_id=acc_b, operation="transactions",
                last_attempt=self.now - 120, last_success=self.now - 120,
                failures=0, next_attempt=0,
            ))
            session.merge(db.BudgetComponent(
                account_id=acc_c, operation="balances",
                last_attempt=self.now - 60, last_success=self.now - 200000,
                last_error="provider_500", failures=2, next_attempt=0,
            ))
            session.merge(db.BudgetComponent(
                account_id=acc_d, operation="balances",
                last_attempt=self.now - 60, last_success=None,
                last_error="provider_500", failures=1, next_attempt=0,
            ))
            session.merge(db.BudgetAccountDisplay(
                account_id=acc_a, product="Main Current", currency="PLN",
                masked_suffix="8874", source="offline_import", observed_at=self.now, imported_at=self.now,
                digest="0" * 64,
            ))
            session.merge(db.BudgetAccountIdentity(
                account_id=acc_a, owner="owner",
                identities_json=json.dumps([identity("PL61109010140000071219818874")]),
                source="offline_import", observed_at=self.now, version=1,
            ))
            # acc_a: full window covering active income/rent window through 2026-12-19 -> ready=True
            session.merge(db.AppMeta(
                key=ledger_coverage_meta_key(acc_a),
                value=json.dumps({
                    "balances_at": self.now - 120,
                    "transactions_at": self.now - 120,
                    "date_from": "2026-09-01",
                    "date_to": "2026-12-19",
                }),
            ))
            # acc_b: timestamp-aligned BUT short date_to ("2026-12-10" < "2026-12-19") -> aligned=True, ready=False!
            session.merge(db.AppMeta(
                key=ledger_coverage_meta_key(acc_b),
                value=json.dumps({
                    "balances_at": self.now - 120,
                    "transactions_at": self.now - 120,
                    "date_from": "2026-09-01",
                    "date_to": "2026-12-10",
                }),
            ))
            # acc_c: aligned timestamps with empty balances_json covers empty balances_json branch
            session.merge(db.AppMeta(
                key=ledger_coverage_meta_key(acc_c),
                value=json.dumps({
                    "balances_at": self.now - 200000,
                    "transactions_at": self.now - 200000,
                    "date_from": "2026-09-01",
                    "date_to": "2026-12-19",
                }),
            ))
            session.merge(db.BudgetComponent(
                account_id=acc_c, operation="transactions",
                last_attempt=self.now - 200000, last_success=self.now - 200000,
                failures=0, next_attempt=0,
            ))
            # acc_d: unaligned timestamps -> aligned=False, ready=False
            session.merge(db.AppMeta(
                key=ledger_coverage_meta_key(acc_d),
                value=json.dumps({
                    "balances_at": self.now - 999,
                    "transactions_at": self.now - 888,
                    "date_from": "2026-09-01",
                    "date_to": "2026-12-19",
                }),
            ))

        self.assertEqual(
            sync_status._required_window_start(
                "2026-12-19",
                month_budget.MonthBudgetSettings(income_category_ids=(), pass_through=None),
            ),
            "2026-12-19",
        )
        m_settings = {
            "owner": month_budget.MonthBudgetSettings(
                income_category_ids=("sal",),
                pass_through=month_budget.PassThroughSettings("rent", "mort"),
                income_window_start_day=18,
            ),
        }
        with mock.patch.object(month_budget, "load_month_config", return_value=m_settings):
            owner_view = sync_status.read_bank_sync_status(self.http_store, "owner", actor="owner")

        self.assertFalse(owner_view["delegated"])
        self.assertEqual(owner_view["summary"]["connection_count"], 2)
        self.assertEqual(owner_view["summary"]["renewal_due_count"], 1)
        self.assertGreaterEqual(owner_view["summary"]["stale_account_count"], 1)
        self.assertEqual(owner_view["summary"]["error_account_count"], 3)
        # Raw IBAN never leaks (neither from account identity nor from IBAN-shaped connection.id!):
        self.assertNotIn(iban_conn_raw, json.dumps(owner_view))

        iban_alias = next(
            c["connection_id"] for c in owner_view["connections"] if c["bank_name"] == "IBAN ID Bank"
        )
        self.assertTrue(iban_alias.startswith("conn_"))
        # Filtering by the opaque alias succeeds, whereas filtering by the raw IBAN is not accepted as unmasked ID:
        alias_filtered = sync_status.read_bank_sync_status(
            self.http_store, "owner", actor="owner", connection_id=iban_alias,
        )
        self.assertEqual(len(alias_filtered["connections"]), 1)
        self.assertEqual(alias_filtered["connections"][0]["connection_id"], iban_alias)

        conn_out = next(c for c in owner_view["connections"] if c["connection_id"] == conn_id)
        self.assertEqual(conn_out["last_error"], "rate_limit")
        self.assertEqual(conn_out["attention"], "reauthorize")
        self.assertIn("request_limits", conn_out)
        acc_a_out = next(item for item in conn_out["accounts"] if item["account_id"] == acc_a)
        self.assertIn("8874", acc_a_out["account_label"])
        self.assertTrue(acc_a_out["ledger_coverage"]["ready"])
        self.assertTrue(acc_a_out["ledger_coverage"]["aligned_with_balances"])
        self.assertTrue(acc_a_out["ledger_coverage"]["covers_balance_date"])
        self.assertTrue(acc_a_out["ledger_coverage"]["covers_active_window"])

        acc_b_out = next(item for item in conn_out["accounts"] if item["account_id"] == acc_b)
        self.assertTrue(acc_b_out["ledger_coverage"]["aligned_with_balances"])
        self.assertFalse(acc_b_out["ledger_coverage"]["covers_balance_date"])
        self.assertFalse(acc_b_out["ledger_coverage"]["ready"])
        self.assertEqual(acc_b_out["kind"], "unknown")

        acc_d_out = next(item for item in conn_out["accounts"] if item["account_id"] == acc_d)
        self.assertFalse(acc_d_out["ledger_coverage"]["aligned_with_balances"])
        self.assertFalse(acc_d_out["ledger_coverage"]["ready"])

        # Closed account is excluded from selected_account_count, stale_account_count, and error_account_count:
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, acc_c).closed = True
        after_close = sync_status.read_bank_sync_status(self.http_store, "owner", actor="owner")
        self.assertEqual(after_close["summary"]["selected_account_count"], 3)
        self.assertEqual(after_close["summary"]["error_account_count"], 2)
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, acc_c).closed = False

        # Single connection filter + unknown connection -> BudgetNotFound:
        filtered = sync_status.read_bank_sync_status(
            self.http_store, "owner", actor="owner", connection_id=conn_id,
        )
        self.assertEqual(len(filtered["connections"]), 1)
        with self.assertRaises(BudgetNotFound):
            sync_status.read_bank_sync_status(
                self.http_store, "owner", actor="owner", connection_id="missing-conn",
            )

        # Empty-owner connections branch:
        with self.sessions.begin() as session:
            session.add(db.User(username="emptyowner", password_hash="x", role="admin", disabled=False, budget_owner=True))
        empty_view = sync_status.read_bank_sync_status(self.http_store, "emptyowner", actor="emptyowner")
        self.assertEqual(empty_view["connections"], [])
        self.assertEqual(empty_view["summary"]["account_count"], 0)

        # 2. Delegate with budget.view sees freshness & staleness, while ALL owner-only failure counts,
        # error-derived component states, error_account_count, and IBAN connection IDs remain masked:
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.provision_budget_owner("owner", path=self.path)
        with self.sessions.begin() as session:
            session.add(db.User(username="delegate", password_hash="x", role="viewer", disabled=False, budget_owner=False))
            session.flush()
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add(db.PermissionGrant(username="delegate", permission_id="budget.view", target_owner="owner"))

        cred = ingress_credential.IngressCredential(
            username="delegate", generation=None, owner="owner",
            mcp_ceiling=frozenset({"budget.view"}),
        )
        with ingress_credential.bound(cred):
            delegated_store = BudgetHTTPStore(
                self.sessions, clock=lambda: self.now, cursor_secret=b"sync-status-test-secret",
            )
            del_view = sync_status.read_bank_sync_status(delegated_store, "owner", actor="delegate")

        self.assertTrue(del_view["delegated"])
        self.assertEqual(del_view["summary"]["error_account_count"], 0)
        self.assertNotIn(iban_conn_raw, json.dumps(del_view))
        del_conn = next(c for c in del_view["connections"] if c["connection_id"] == conn_id)
        self.assertIsNone(del_conn["last_error"])
        self.assertIsNone(del_conn["attention"])
        self.assertEqual(del_conn["next_attempt"], 0)
        self.assertEqual(del_conn["failures"], 0)
        self.assertNotIn("request_limits", del_conn)
        by_acc = {item["account_id"]: item for item in del_conn["accounts"]}
        self.assertEqual(by_acc[acc_b]["components"]["balances"]["state"], "ok")
        self.assertEqual(by_acc[acc_c]["components"]["balances"]["state"], "ready")
        self.assertEqual(by_acc[acc_d]["components"]["balances"]["state"], "never")
        for acc_item in del_conn["accounts"]:
            self.assertIsNone(acc_item["last_error"])
            for comp_item in acc_item["components"].values():
                self.assertEqual(comp_item["failures"], 0)
                self.assertNotEqual(comp_item["state"], "error")
                self.assertIsNone(comp_item["last_error"])
                self.assertIsNone(comp_item["retry_at"])
                self.assertFalse(comp_item["suspended"])
                self.assertEqual(comp_item["next_attempt"], 0)


if __name__ == "__main__":
    unittest.main()
