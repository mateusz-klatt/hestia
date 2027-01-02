"""Synthetic, owner-private reports: exact arithmetic, durable decisions and snapshot fences."""
from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
import unittest
from unittest import mock
import uuid

from sqlalchemy import delete, event, text

from hestia import api_contract, db
from hestia.budget import analytics_views as views
from hestia.budget import forecast, ingress_credential
from hestia.budget import month_budget
from hestia.budget import uncategorised
from hestia.budget.analytics_core import MAX_ROW_KEY_LENGTH, AnalyticsError, parse_row_keys, sum_money
from hestia.budget.analytics_views import BudgetAnalyticsViews, projection_snapshot
from hestia.budget.config import BudgetConfigError
from hestia.budget.views import BudgetAccessDenied
from tests.test_budget_analytics_core import identity
from tests.test_budget_analytics_store import AnalyticsCase


class ProjectionCase(AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.store = BudgetAnalyticsViews(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only",
                                          rule_key_file=str(self.rule_key_file))
        with self.sessions.begin() as session:
            session.execute(delete(db.BudgetTransaction))

    def output(self, reference, *, period="2026", **filters):
        return next(row for row in self.store.transactions("owner", period, **filters)["transactions"]
                    if row["entry_reference"] == reference)

    def rule(self, *, category=None, **changes):
        values = {"id": str(uuid.uuid4()), "owner": "owner", "field": "description", "operator": "contains",
                  "value": "shop", "category_id": category, "kind": "expense", "priority": 100,
                  "enabled": True, "version": 1, "created_at": self.now, "updated_at": self.now, **changes}
        with self.sessions.begin() as session:
            session.add(db.BudgetRule(**values))
        return values["id"]

    def select_account(self, account, enabled):
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts[account]).enabled = enabled

    def pair(self, *, debit_date="2026-11-30", credit_date="2026-12-01", amount="100"):
        self.add_transaction("a", "debit", amount=amount, booking_date=debit_date)
        self.add_transaction("b", "credit", amount=amount, credit_debit_indicator="CRDT", booking_date=credit_date)

    def identities(self, account, values):
        with self.sessions.begin() as session:
            session.add(db.BudgetAccountIdentity(account_id=self.accounts[account], owner="owner",
                        identities_json=json.dumps(values), source="api", observed_at=self.now, version=1))

    def assert_invalid(self, call, *, code="budget_analytics_invalid_request", status=400):
        with self.assertRaises(AnalyticsError) as error:
            call()
        self.assertEqual((error.exception.code, error.exception.status, str(error.exception)), (code, status, code))


class UncategorisedTests(ProjectionCase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 11, 29, 23, tzinfo=timezone.utc).timestamp()

    def merchant_transaction(self, reference, name, *, account="a", owner="owner", **changes):
        value = self.add_transaction(account, reference, **changes)
        field = "creditor_name" if value["credit_debit_indicator"] == "DBIT" else "debtor_name"
        with self.sessions.begin() as session:
            session.add(db.BudgetTransactionMetadata(
                account_id=self.accounts[account], entry_reference=reference, owner=owner,
                ledger_fingerprint=self.fingerprint(account, reference), payload_json=json.dumps({field: name}),
                source="api", observed_at=self.now, version=1,
            ))

    def receipt(self, reference, *, receipt_id, account="a", owner="owner", raw_name=None, shop=None, group=None,
                status="confirmed"):
        with self.sessions.begin() as session:
            receipt = db.BudgetReceipt(id=receipt_id, owner=owner, shop_id=shop, raw_shop_name=raw_name,
                                       status=status, source_kind="paste", receipt_date="2026-11-01",
                                       total_amount="12", currency="PLN", payment_method="card",
                                       version=1, created_at=self.now, updated_at=self.now)
            session.add(receipt)
            if group is None:
                receipt.linked_account_id = self.accounts[account]
                receipt.linked_entry_ref = reference
                receipt.linked_fingerprint = self.fingerprint(account, reference)
                receipt.linked_evidence = "{}"
            else:
                session.flush()
                session.add(db.BudgetReceiptLinkMember(group_id=group, owner=owner, receipt_id=receipt_id))

    def groups(self, owner="owner", period=None):
        return {row["counterparty_key"]: row for row in self.store.uncategorised(owner, period)["groups"]}

    def test_groups_by_analytics_key_with_description_fallback_and_trailing_window(self):
        self.merchant_transaction("named-one", "SYNTHETIC CAFFÈ", amount="12.00")
        self.merchant_transaction("named-two", "Synthetic Caffe\u0300", amount="3.50", currency="EUR",
                                  credit_debit_indicator="CRDT", booking_date="2026-10-01")
        self.add_transaction("a", "first-fallback", amount="4", booking_date="2025-12-01",
                             remittance_information=["Synthetic Caffe\u0300"])
        self.merchant_transaction("different", "Synthetic Caffe", amount="50")
        self.merchant_transaction("too-early", "Synthetic Caffè", booking_date="2025-11-30")
        self.merchant_transaction("future", "Synthetic Caffè", booking_date="2026-12-01")
        self.merchant_transaction("pending", "Synthetic Caffè", status="PDNG")
        self.add_transaction("a", "unnamed", remittance_information=[])
        self.add_transaction("a", "named-category-unnamed-payee", remittance_information=[])
        self.add_transaction("a", "fallback-1", remittance_information=["SYNTHETIC ROUTE", "CAFFE\u0300"])
        self.add_transaction("a", "fallback-2", remittance_information=["Synthetic Route", "Caffè"])
        self.add_transaction("a", "fallback-history", remittance_information=["Synthetic ROUTE", "Caffè"])
        category = self.store.create_category("owner", "Synthetic category")["id"]
        self.annotation(reference="named-category-unnamed-payee", category_id=category)
        self.annotation(reference="fallback-history", category_id=category)
        groups = self.groups()
        self.assertEqual(set(groups), {"synthetic caffè", "synthetic caffe", "synthetic route\ncaffè", ""})
        self.assertEqual(groups["synthetic caffè"]["counterparty_name"], "SYNTHETIC CAFFÈ")
        self.assertCountEqual(groups["synthetic caffè"]["amounts"], [
            {"amount": "12.00", "currency": "PLN"}, {"amount": "4", "currency": "PLN"},
        ])
        fallback_group = groups["synthetic route\ncaffè"]
        self.assertEqual(fallback_group["counterparty_name"], "")
        self.assertEqual(len(fallback_group["amounts"]), 2)
        self.assertEqual(fallback_group["suggestion"], {"category_id": category, "source": "history"})
        self.assertEqual(groups[""]["counterparty_name"], "")
        self.assertIsNone(groups[""]["suggestion"])
        self.assertEqual(self.groups(period="2026-09"), groups)

    def test_outflows_are_grouped_by_match_key_and_currency(self):
        self.merchant_transaction("pln-outflow", "Synthetic Merchant", amount="12")
        self.merchant_transaction("eur-outflow", "Synthetic Merchant", amount="7", currency="EUR")
        self.merchant_transaction("second-eur-outflow", "Synthetic Merchant", amount="4", currency="EUR")
        self.merchant_transaction("refund", "Synthetic Merchant", amount="2", credit_debit_indicator="CRDT")
        self.merchant_transaction("income", "Synthetic Payer", amount="6", credit_debit_indicator="CRDT")
        groups = self.store.uncategorised("owner")["groups"]
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(group["counterparty_key"] == "synthetic merchant" for group in groups))
        self.assertCountEqual([group["amounts"] for group in groups], [
            [{"amount": "12", "currency": "PLN"}],
            [{"amount": "7", "currency": "EUR"}, {"amount": "4", "currency": "EUR"}],
        ])

    def test_generic_descriptions_form_one_unsuggested_bucket_per_currency(self):
        category = self.store.create_category("owner", "Synthetic fees")["id"]
        self.rule(value="opłata za Synthetic Service", operator="equals", category=category)
        for index, description in enumerate(("WPŁATA", "przelew 1234", "Opłata bankowa", "Polecenie zapłaty"), start=1):
            self.add_transaction("a", f"generic-{index}", amount=str(index), remittance_information=[description])
        self.add_transaction("a", "other-currency", amount="5", currency="EUR", remittance_information=["Bank fee"])
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_RECEIPTS_ENABLED": "1"}):
            groups = self.store.uncategorised("owner")["groups"]
        self.assertCountEqual(groups, [
            {"counterparty_key": "", "counterparty_name": "", "suggestion": None,
             "amounts": [{"amount": str(amount), "currency": "PLN"} for amount in range(1, 5)]},
            {"counterparty_key": "", "counterparty_name": "", "suggestion": None,
             "amounts": [{"amount": "5", "currency": "EUR"}]},
        ])

        self.merchant_transaction("named-fee", "Synthetic Collector", remittance_information=["opłata"])
        self.add_transaction("a", "descriptive-fee", remittance_information=["Opłata za Synthetic Service invoice"])
        self.assertEqual(set(self.groups()), {"", "synthetic collector", "opłata za synthetic service invoice"})

    def test_trailing_window_at_leap_day_and_invalid_clock(self):
        self.now = datetime(2028, 2, 29, 12, tzinfo=timezone.utc).timestamp()
        self.merchant_transaction("outside", "Synthetic Outside", booking_date="2027-02-28")
        self.merchant_transaction("inside", "Synthetic Inside", booking_date="2027-03-01")
        self.assertEqual(set(self.groups()), {"synthetic inside"})
        self.now = 1e20
        self.assert_invalid(self.groups, code="budget_analytics_data_error", status=500)

    def test_transfers_card_repayments_and_excluded_never_enter_groups_or_history(self):
        with self.sessions.begin() as session:
            card = session.get(db.BudgetAccount, self.accounts["b"])
            card.kind, card.kind_confirmed_at = "credit_card", self.now
        self.pair(debit_date="2026-11-20", credit_date="2026-11-21")
        self.decide()
        self.add_transaction("a", "card-repayment", amount="800", remittance_information=["Spłata karty kredytowej"])
        self.add_transaction("a", "manual-exclusion", remittance_information=["Synthetic Skip"])
        self.annotation(reference="manual-exclusion", kind="excluded")
        self.merchant_transaction("present", "Synthetic Visible")
        self.merchant_transaction("skip-history", "Synthetic Visible", booking_date="2026-09-01")
        self.merchant_transaction("early-history", "Synthetic Visible", booking_date="2025-11-30")
        category = self.store.create_category("owner", "Synthetic hidden")["id"]
        self.annotation(reference="skip-history", category_id=category, kind="excluded")
        self.annotation(reference="early-history", category_id=category)
        self.assertEqual(self.groups(), {"synthetic visible": {
            "counterparty_key": "synthetic visible", "counterparty_name": "Synthetic Visible",
            "amounts": [{"amount": "12.30", "currency": "PLN"}], "suggestion": None,
        }})

    def test_history_majority_then_confirmed_receipt_chain_then_nearest_rule(self):
        receipt_category = self.store.create_category("owner", "Synthetic provisions")["id"]
        history_category = self.store.create_category("owner", "Synthetic meals")["id"]
        rule_category = self.store.create_category("owner", "Synthetic supplies")["id"]
        archived_category = self.store.create_category("owner", "Synthetic archived")["id"]
        self.merchant_transaction("target-with-receipt", "Synthetic Branch")
        self.merchant_transaction("target-receipt-only", "Asset Outlet")
        self.merchant_transaction("unconfirmed-receipt", "Different Payee")
        self.merchant_transaction("target-with-history", "Synthetic Counter")
        self.merchant_transaction("target-with-rule", "Synthetic Stall")
        self.merchant_transaction("chain-history", "Another Descriptor", booking_date="2026-09-01")
        for index, name in enumerate(("Synthetic Branch", "Synthetic Counter", "SYNTHETIC COUNTER", "Synthetic Counter")):
            reference = f"history-{index}"
            self.merchant_transaction(reference, name, booking_date="2026-10-01")
            self.annotation(reference=reference, category_id=history_category if index != 1 else rule_category)
        self.annotation(reference="chain-history", category_id=receipt_category)
        self.rule(value="Synthetic Stall Far Away", operator="equals", category=receipt_category, priority=1)
        self.rule(value="Synthetic Stall Nearby", category=rule_category, priority=10)
        self.rule(value="Asset Outlet Elsewhere", category=rule_category, priority=10)
        self.rule(value="Synthetic Branch Elsewhere", category=rule_category, priority=10)
        self.rule(value="Synthetic Counter Elsewhere", category=rule_category, priority=10)
        self.rule(value="Synthetic Stall", category=history_category, priority=0, enabled=False)
        self.rule(field="mcc", value="Synthetic Stall", category=history_category, priority=0)
        self.rule(value="Synthetic Stall", category=archived_category, priority=0)
        self.store.update_category("owner", archived_category, name="Synthetic archived", archived=True, expected_version=1)
        with self.sessions.begin() as session:
            for identifier in ("chain-target", "chain-history"):
                session.add(db.BudgetShop(id=identifier, owner="owner", chain_key="synthetic-chain", name=identifier,
                                          version=1, created_at=self.now, updated_at=self.now))
            session.add(db.BudgetReceiptLinkGroup(
                id="receipt-group", owner="owner", account_id=self.accounts["a"], entry_reference="target-receipt-only",
                currency="PLN", tx_amount="12", credit_debit_indicator="DBIT", status="confirmed",
                linked_fingerprint=self.fingerprint("a", "target-receipt-only"), linked_evidence="{}",
                version=1, created_at=self.now, updated_at=self.now,
            ))
        self.receipt("target-with-receipt", receipt_id="receipt-1", shop="chain-target")
        self.receipt("chain-history", receipt_id="receipt-2", shop="chain-history")
        self.receipt("target-receipt-only", receipt_id="receipt-3", shop="chain-target", group="receipt-group")
        self.receipt("unconfirmed-receipt", receipt_id="receipt-4", shop="chain-target", status="needs_review")
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_RECEIPTS_ENABLED": "1"}):
            groups = self.groups()
            with mock.patch.object(uncategorised, "MAX_RECEIPT_LINKS", 1):
                self.assert_invalid(self.groups, code="budget_analytics_limit", status=413)
        self.assertEqual(groups["synthetic branch"]["suggestion"], {"category_id": history_category, "source": "history"})
        self.assertEqual(groups["asset outlet"]["suggestion"], {"category_id": receipt_category, "source": "receipt"})
        self.assertEqual(groups["synthetic counter"]["suggestion"], {"category_id": history_category, "source": "history"})
        self.assertEqual(groups["synthetic stall"]["suggestion"], {"category_id": rule_category, "source": "rule"})
        self.assertIsNone(groups["different payee"]["suggestion"])
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_RECEIPTS_ENABLED": "0"}):
            self.assertEqual(self.groups()["asset outlet"]["suggestion"], {"category_id": rule_category, "source": "rule"})

    def test_receipt_shop_requires_categorised_links_and_is_owner_private(self):
        owner_category = self.store.create_category("owner", "Synthetic Garden")["id"]
        foreign_category = self.store.create_category("other", "Synthetic Foreign Garden")["id"]
        self.merchant_transaction("owner-group", "Synthetic Payee", amount="12")
        self.merchant_transaction("owner-no-evidence", "Synthetic Private", amount="13")
        self.merchant_transaction("owner-unknown-shop", "Synthetic Unknown Shop", amount="14")
        self.merchant_transaction("owner-empty-receipt", "Synthetic Blank Document", amount="15")
        self.merchant_transaction("owner-earlier", "Synthetic Private", booking_date="2025-11-30")
        self.merchant_transaction("owner-receipt-history", "Synthetic Old Payee", booking_date="2026-10-01")
        self.store.create_category("owner", "Synthetic Unknown Shop")
        self.annotation(reference="owner-receipt-history", category_id=owner_category)
        self.annotation(reference="owner-earlier", category_id=owner_category)
        self.merchant_transaction("foreign-group", "SYNTHETIC PAYEE", account="foreign", owner="other", amount="80")
        self.merchant_transaction("foreign-history", "Synthetic Private", account="foreign", owner="other",
                                  booking_date="2026-10-01")
        self.store.annotate("other", self.accounts["foreign"], "foreign-history", mode="manual", category_id=foreign_category,
                            kind="auto", expected_version=0, expected_fingerprint=self.fingerprint("foreign", "foreign-history"))
        self.rule(owner="other", value="Synthetic Private Elsewhere", category=foreign_category)
        self.receipt("owner-group", receipt_id="receipt-1", raw_name="SYNTHETIC GARDEN")
        self.receipt("owner-unknown-shop", receipt_id="receipt-2", raw_name="Synthetic Unknown Shop")
        self.receipt("owner-empty-receipt", receipt_id="receipt-3")
        self.receipt("owner-earlier", receipt_id="receipt-5", raw_name="Synthetic Unknown Shop")
        self.receipt("owner-receipt-history", receipt_id="receipt-6", raw_name="Synthetic Garden")
        self.receipt("foreign-group", receipt_id="receipt-4", account="foreign", owner="other",
                     raw_name="Synthetic Garden")
        self.receipt("foreign-history", receipt_id="receipt-7", account="foreign", owner="other",
                     raw_name="Synthetic Garden")
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_RECEIPTS_ENABLED": "1"}):
            groups = self.groups()
            foreign_groups = self.groups(owner="other")
        self.assertEqual(groups["synthetic payee"]["amounts"], [{"amount": "12", "currency": "PLN"}])
        self.assertEqual(groups["synthetic payee"]["suggestion"], {"category_id": owner_category, "source": "receipt"})
        for key in ("synthetic private", "synthetic unknown shop", "synthetic blank document"):
            self.assertIsNone(groups[key]["suggestion"])
        self.assertEqual(set(foreign_groups), {"synthetic payee"})
        self.assertEqual(foreign_groups["synthetic payee"]["amounts"], [{"amount": "80", "currency": "PLN"}])
        self.assertEqual(foreign_groups["synthetic payee"]["suggestion"],
                         {"category_id": foreign_category, "source": "receipt"})

    def test_empty_window(self):
        self.assertEqual(self.groups(), {})

    def test_receipt_link_changes_refresh_suggestions_on_a_projection_cache_hit(self):
        category = self.store.create_category("owner", "Synthetic receipts")["id"]
        self.merchant_transaction("target", "Synthetic Target")
        self.merchant_transaction("history", "Synthetic History")
        self.annotation(reference="history", category_id=category)
        self.receipt("history", receipt_id="history-receipt", raw_name="Synthetic Receipt Merchant")
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_RECEIPTS_ENABLED": "1"}):
            self.assertIsNone(self.groups()["synthetic target"]["suggestion"])
            self.receipt("target", receipt_id="target-receipt", raw_name="Synthetic Receipt Merchant")
            with mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("projection rebuilt")):
                self.assertEqual(self.groups()["synthetic target"]["suggestion"],
                                 {"category_id": category, "source": "receipt"})


class ReportTests(ProjectionCase):
    def test_empty_reports_and_wire_models(self):
        overview = self.store.overview("owner", "2026-02")
        self.assertEqual((overview["start"], overview["end"]), ("2026-02-01", "2026-02-28"))
        self.assertEqual(overview["currencies"], [])
        self.assertEqual(overview["categories"], [])
        self.assertEqual(overview["months"], [])
        self.assertEqual(overview["scope"]["selected_accounts"], 4)
        self.assertEqual(len(overview["scope"]["freshness"]), 4)
        transactions = self.store.transactions("owner", "2026")
        transfers = self.store.transfers("owner", "2026")
        recurring = self.store.recurring("owner")
        limits = self.store.spending_limits("owner", "2026-02")
        self.assertEqual((transactions["filtered_total"], transfers["filtered_total"]), (0, 0))
        self.assertEqual((recurring["total_hints"], recurring["truncated"], recurring["hints"]), (0, False, []))
        self.assertEqual((limits["limits"], limits["statuses"]), ([], []))
        self.assertIsNone(transactions["next_cursor"])
        api_contract.BudgetAnalyticsOverview.model_validate(overview)
        api_contract.BudgetAnalyticsTransactions.model_validate(transactions)
        api_contract.BudgetAnalyticsTransfers.model_validate(transfers)
        api_contract.BudgetAnalyticsRecurring.model_validate(recurring)
        api_contract.BudgetAnalyticsSpendingLimits.model_validate(limits)

    def test_exact_amounts_negative_net_and_separate_currencies(self):
        enormous, tiny = "9" * 80, "0." + "0" * 77 + "1"
        self.add_transaction("a", "enormous", amount=enormous)
        self.add_transaction("a", "tiny", amount=tiny)
        self.add_transaction("a", "ordinary", amount="1.20", currency="EUR")
        self.add_transaction("a", "refund", amount="3.20", currency="EUR", credit_debit_indicator="CRDT")
        self.annotation(account="a", reference="refund", kind="refund")
        self.add_transaction("a", "credit", amount="7.30", currency="EUR", credit_debit_indicator="CRDT")
        self.add_transaction("a", "income", amount="12", currency="EUR", credit_debit_indicator="CRDT")
        self.annotation(account="a", reference="income", kind="income")
        self.add_transaction("a", "excluded-d", amount="2", currency="EUR")
        self.add_transaction("a", "excluded-c", amount="4", currency="EUR", credit_debit_indicator="CRDT")
        for reference in ("excluded-d", "excluded-c"):
            self.annotation(reference=reference, kind="excluded")
        result = self.store.overview("owner", "2026")
        eur, pln = result["currencies"]
        self.assertEqual((eur["expenses"], eur["refunds"], eur["net_spending"]), ("1.2", "3.2", "-2"))
        self.assertEqual((eur["income"], eur["unclassified_credit"], eur["excluded_debits"], eur["excluded_credits"]),
                         ("12", "7.3", "2", "4"))
        self.assertEqual(pln["expenses"], enormous + "." + "0" * 77 + "1")
        self.assertEqual(result["categories"][0]["name"], None)
        self.assertEqual(self.output("credit")["effective"]["kind"], "unclassified_credit")
        self.assertEqual(self.store.overview("owner", "2026", currency="EUR")["currencies"], [eur])
        api_contract.BudgetAnalyticsOverview.model_validate(result)

    def test_selection_is_independent_of_pause_configuration_and_provider_status(self):
        self.add_transaction("a", "visible", amount="12")
        self.add_transaction("b", "excluded", amount="300")
        self.add_transaction("foreign", "private-other-owner", amount="900")
        self.select_account("b", False)
        with self.sessions.begin() as session:
            account = session.get(db.BudgetAccount, self.accounts["a"])
            account.configured = False
            connection = session.get(db.BudgetConnection, "bank")
            connection.enabled, connection.paused = False, True
            connection.valid_until, connection.next_attempt = 1, self.now + 100_000
            connection.last_error = "network"
        result = self.store.overview("owner", "2026")
        self.assertEqual(result["currencies"][0]["expenses"], "12")
        self.assertEqual((result["scope"]["selected_accounts"], result["scope"]["excluded_accounts"]), (3, 1))
        self.assertEqual(self.store.transactions("owner", "2026")["filtered_total"], 1)
        freshness = {row["account_id"]: row for row in result["scope"]["freshness"]}
        self.assertEqual(freshness[self.accounts["a"]]["transactions"]["state"], "blocked")
        self.assertNotIn(self.accounts["foreign"], freshness)

    def test_global_uncertainty_counts_and_effective_dates_do_not_enter_figures(self):
        self.add_transaction("a", "booked", amount="5", booking_date=None, value_date="2026-01-01")
        self.add_transaction("a", "pending", amount="100", status="PDNG")
        self.add_transaction("a", "undated", amount="200", booking_date=None, value_date=None)
        self.add_transaction("b", "uncertain-excluded", amount="300")
        self.change_transaction("b", "uncertain-excluded", uncertain=True)
        self.select_account("b", False)
        self.add_transaction("foreign", "foreign-uncertain")
        self.change_transaction("foreign", "foreign-uncertain", uncertain=True)
        with self.sessions.begin() as session:
            for account in ("a", "b", "foreign"):
                session.add(db.BudgetUnresolved(account_id=self.accounts[account], ordinal=0,
                            payload_json="{}", observed_at=self.now))
                batch = db.BudgetImportBatch(id="batch-" + account, fingerprint="batch-fp-" + account,
                            account_id=self.accounts[account], fetched_at=self.now, imported_at=self.now, report_json="{}")
                session.add(batch)
                session.flush()
                session.add(db.BudgetImportUnresolved(batch_id=batch.id, ordinal=0, reason="unknown_date", payload_json="{}"))
        result = self.store.overview("owner", "2026")
        self.assertEqual((result["scope"]["uncertain_count"], result["scope"]["unresolved_count"],
                          result["scope"]["import_unresolved_count"]), (1, 2, 2))
        self.assertEqual([(row["month"], row["currencies"][0]["expenses"]) for row in result["months"]], [("2026-01", "5")])
        self.assertEqual(self.store.transactions("owner", "2026")["filtered_total"], 1)
        self.assertEqual(self.store.overview("owner", "2026-11")["currencies"], [])

    def test_reads_never_mutate_and_foreign_parent_is_not_an_ownership_bridge(self):
        self.add_transaction("a", "private")
        statements = []
        def capture(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement.strip().split()[0].upper())
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            self.store.overview("owner", "2026")
            self.store.transactions("owner", "2026")
            self.store.transfers("owner", "2026")
            self.store.recurring("owner")
            self.store.spending_limits("owner", "2026-11")
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)
        self.assertLessEqual(set(statements), {"SELECT", "BEGIN"})
        self.assertEqual(self.rows(db.Audit), [])
        self.assertEqual(self.rows(db.BudgetAnalyticsAudit), [])
        self.assertEqual(self.rows(db.BudgetAcquisition), [])
        with self.sessions.begin() as session:
            session.get(db.BudgetConnection, "bank").owner = "other"
        self.assertEqual(self.store.overview("owner", "2026")["currencies"], [])
        self.assertEqual(self.store.transactions("owner", "2026")["transactions"], [])
        with self.sessions.begin() as session:
            session.get(db.User, "owner").disabled = True
        with self.assertRaises(BudgetAccessDenied):
            self.store.overview("owner", "2026")


class ClassificationTests(ProjectionCase):
    def test_rule_manual_uncategorised_stale_manual_and_archived_history(self):
        for reference in ("automatic", "manual", "stale", "nonmatch"):
            self.add_transaction("a", reference, remittance_information=["Synthetic SHOP" if reference != "nonmatch" else "Else"])
        category = self.store.create_category("owner", "Food")
        disabled = self.rule(category=category["id"], enabled=False, priority=1)
        self.rule(category=category["id"], kind="income", priority=2)
        rule_id = self.rule(category=category["id"])
        self.annotation(reference="manual")
        self.annotation(reference="stale", category_id=category["id"])
        self.change_transaction("a", "stale", amount="20")
        self.store.update_category("owner", category["id"], name="Old Food", archived=True, expected_version=1)
        automatic, manual, stale = (self.output(ref) for ref in ("automatic", "manual", "stale"))
        self.assertEqual((automatic["effective"]["source"], automatic["effective"]["rule_id"]), ("rule", rule_id))
        self.assertNotEqual(automatic["effective"]["rule_id"], disabled)
        self.assertEqual((manual["effective"]["source"], manual["effective"]["category_id"]), ("manual", None))
        self.assertTrue(stale["annotation"]["stale"])
        self.assertEqual(stale["effective"]["source"], "default")
        totals = self.store.overview("owner", "2026")["categories"]
        self.assertTrue(next(row for row in totals if row["category_id"] == category["id"])["archived"])
        self.assertEqual(self.store.transactions("owner", "2026", category_id=category["id"])["filtered_total"], 1)
        self.assertEqual(self.store.transactions("owner", "2026", category_id="uncategorised")["filtered_total"], 3)
        self.assertEqual(self.store.transactions("owner", "2026", kind="income")["filtered_total"], 0)
        self.assertEqual(self.store.transactions("owner", "2026", query="else")["filtered_total"], 1)
        self.assert_invalid(lambda: self.store.transactions("owner", "2026", category_id="foreign"),
                            code="budget_analytics_not_found", status=404)

    def test_only_current_sidecar_supplies_names_rules_search_and_identity_evidence(self):
        self.add_transaction("a", "current")
        self.add_transaction("a", "stale")
        metadata = {"creditor_name": "Synthetic Cafe", "debtor_name": None, "mcc": "5812",
                    "creditor_accounts": [identity("owned-destination")], "debtor_accounts": []}
        self.metadata("a", "current", metadata)
        self.metadata("a", "stale", metadata, fingerprint="f" * 64)
        self.identities("b", [identity("owned-destination")])
        self.rule(field="counterparty_name", value="cafe", kind="excluded")
        current, stale = self.output("current"), self.output("stale")
        self.assertEqual(current["metadata"], {"creditor_name": "Synthetic Cafe", "debtor_name": None, "mcc": "5812"})
        self.assertIsNone(stale["metadata"])
        self.assertNotEqual(current["transfer_fingerprint"], stale["transfer_fingerprint"])
        self.assertEqual(self.store.transactions("owner", "2026", query="CAFE")["filtered_total"], 1)
        self.assertEqual(current["effective"]["kind"], "excluded")
        self.assertEqual(self.store.transactions("owner", "2026", query="")["filtered_total"], 2)
        api_contract.BudgetAnalyticsTransactions.model_validate(self.store.transactions("owner", "2026"))

    def test_effective_helper_compiles_rules_and_folds_texts_when_omitted(self):
        category = self.store.create_category("owner", "Food")
        categories = {category["id"]: category}
        annotation = {"mode": "auto", "stale": False, "kind": "auto", "category_id": None}
        rules = [{"id": "r1", "enabled": True, "kind": "expense", "field": "description",
                  "operator": "contains", "value": "shop", "category_id": category["id"], "priority": 1}]
        tx = {"credit_debit_indicator": "DBIT", "remittance_information": ["Synthetic SHOP"]}
        self.assertEqual(views._effective(tx, None, annotation, categories, rules),
                         {"kind": "expense", "category_id": category["id"], "source": "rule", "rule_id": "r1"})
        miss = views._effective({"credit_debit_indicator": "DBIT", "remittance_information": ["Other"]},
                                None, annotation, categories, rules)
        self.assertEqual(miss, {"kind": "expense", "category_id": None, "source": "default", "rule_id": None})
        refund = views._effective({"credit_debit_indicator": "CRDT", "remittance_information": ["Synthetic SHOP refund"]},
                                  None, annotation, categories, rules)
        self.assertEqual(refund, {"kind": "refund", "category_id": category["id"], "source": "rule", "rule_id": "r1"})

    def test_projection_reuses_repeated_rule_inputs_with_a_bounded_memo(self):
        rule_id = self.rule()
        inputs = (
            ("debit-first", "DBIT", "Synthetic SHOP"),
            ("debit-repeat", "DBIT", "Synthetic shop"),
            ("refund-first", "CRDT", "Synthetic SHOP"),
            ("refund-repeat", "CRDT", "Synthetic shop"),
            ("miss-first", "DBIT", "Synthetic Merchant"),
            ("miss-repeat", "DBIT", "Synthetic merchant"),
            ("manual", "DBIT", "Synthetic SHOP"),
        )
        for reference, direction, description in inputs:
            self.add_transaction("a", reference, credit_debit_indicator=direction,
                                 remittance_information=[description])
        self.annotation(reference="manual", kind="excluded")

        for limit, expected_calls in ((3, 3), (1, 5)):
            views.clear_projection_cache()
            with (self.subTest(limit=limit), self.store._read("owner") as session,
                  mock.patch.object(views, "_RULE_MATCH_MEMO_ENTRIES", limit),
                  mock.patch.object(views.core, "match_rule", wraps=views.core.match_rule) as matcher):
                rows = self.store._account_projection(session, "owner")["transactions"]
                self.assertEqual(matcher.call_count, expected_calls)
                effective = {row["entry_reference"]: row["effective"] for row in rows}
                self.assertEqual(effective["debit-first"], effective["debit-repeat"])
                self.assertEqual(effective["refund-first"], effective["refund-repeat"])
                self.assertEqual(effective["miss-first"], effective["miss-repeat"])
                self.assertEqual((effective["debit-first"]["kind"], effective["debit-first"]["rule_id"]),
                                 ("expense", rule_id))
                self.assertEqual((effective["refund-first"]["kind"], effective["refund-first"]["rule_id"]),
                                 ("refund", rule_id))
                self.assertEqual(effective["miss-first"]["source"], "default")
                self.assertEqual(effective["manual"]["kind"], "excluded")

    def test_moonshot_refund_inherits_expense_rule_nets_monthly_budget_and_preserves_recurring_forecast(self):
        self.now = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc).timestamp()
        salary = self.store.create_category("owner", "Wynagrodzenie")
        ai = self.store.create_category("owner", "Subskrypcje AI")
        other_inc = self.store.create_category("owner", "Zwroty inne")
        rule_id = self.rule(category=ai["id"], field="counterparty_name", operator="contains",
                            value="moonshot", kind="expense", priority=10)
        # Disabled higher-priority expense rule must never match.
        self.rule(category=other_inc["id"], field="counterparty_name", operator="contains",
                  value="moonshot", kind="expense", priority=1, enabled=False)

        with self.sessions.begin() as session:
            acct = session.get(db.BudgetAccount, self.accounts["a"])
            acct.kind, acct.kind_confirmed_at = "credit_card", self.now

        # 3 historical monthly subscriptions (Aug, Sep, Oct) + Nov charge & same-day partial refund.
        for month in ("08", "09", "10"):
            ref = f"moonshot-{month}"
            self.add_transaction("a", ref, amount="100.00", currency="PLN",
                                 booking_date=f"2026-{month}-10", transaction_date=f"2026-{month}-10",
                                 remittance_information=[f"Moonshot {month}"])
            self.metadata("a", ref, {"creditor_name": "MOONSHOT AI"})
        self.add_transaction("a", "moonshot-nov-debit", amount="100.00", currency="PLN",
                             booking_date="2026-11-10", transaction_date="2026-11-10",
                             remittance_information=["Moonshot upgrade"])
        self.metadata("a", "moonshot-nov-debit", {"creditor_name": "MOONSHOT AI"})
        self.add_transaction("a", "moonshot-nov-refund", amount="40.00", currency="PLN",
                             credit_debit_indicator="CRDT", booking_date="2026-11-10",
                             remittance_information=["Moonshot partial refund"])
        self.metadata("a", "moonshot-nov-refund", {"debtor_name": "MOONSHOT AI"})
        # Also a refund from a disabled-rule merchant only -> stays unclassified_credit.
        self.add_transaction("a", "other-crdt", amount="15.00", currency="PLN",
                             credit_debit_indicator="CRDT", booking_date="2026-11-11",
                             remittance_information=["Other merchant"])
        self.metadata("a", "other-crdt", {"debtor_name": "OTHER MERCHANT"})
        # Income in November to verify budget start/spent/remaining.
        self.add_transaction("a", "sal-nov", amount="5000", currency="PLN",
                             credit_debit_indicator="CRDT", booking_date="2026-11-01")
        self.annotation(account="a", reference="sal-nov", category_id=salary["id"], kind="income")

        self.store.save_spending_limit("owner", category_id=ai["id"], currency="PLN",
                                       monthly_limit="100", warning_percent=80, enabled=True, expected_version=0)

        tx_debit = self.output("moonshot-nov-debit", period="2026-11")
        tx_refund = self.output("moonshot-nov-refund", period="2026-11")
        tx_other = self.output("other-crdt", period="2026-11")
        self.assertEqual(tx_debit["effective"],
                         {"kind": "expense", "category_id": ai["id"], "source": "rule", "rule_id": rule_id})
        self.assertEqual(tx_refund["effective"],
                         {"kind": "refund", "category_id": ai["id"], "source": "rule", "rule_id": rule_id})
        self.assertEqual(tx_other["effective"],
                         {"kind": "unclassified_credit", "category_id": None, "source": "default", "rule_id": None})

        overview = self.store.overview("owner", "2026-11")
        self.assertEqual((overview["currencies"][0]["expenses"], overview["currencies"][0]["refunds"],
                          overview["currencies"][0]["net_spending"], overview["currencies"][0]["unclassified_credit"]),
                         ("100", "40", "60", "15"))
        ai_cat = next(row for row in overview["categories"] if row["category_id"] == ai["id"])
        self.assertEqual((ai_cat["expenses"], ai_cat["refunds"], ai_cat["net_spending"]), ("100", "40", "60"))

        limits = self.store.spending_limits("owner", "2026-11")
        self.assertEqual((limits["statuses"][0]["net_spending"], limits["statuses"][0]["remaining"],
                          limits["statuses"][0]["status"]), ("60", "40", "within"))

        cfg = json.dumps({"owner": {"income_category_ids": [salary["id"]]}})
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            budget = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
            charts = self.store.monthly_budget_charts("owner", period="2026-11", currency="PLN")
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(budget)
        self.assertEqual(budget["summary"], {"start_budget": "5000", "spent": "60", "remaining": "4940"})
        self.assertEqual(budget["coverage"]["pending_transfer_rows"], 0)
        ai_spend = next(row for row in budget["category_spend"] if row["category_id"] == ai["id"])
        self.assertEqual((ai_spend["expenses"], ai_spend["refunds"], ai_spend["net_spending"]), ("100", "40", "60"))
        self.assertEqual(charts["budget"], budget)

        # Recurring detects only the DBIT monthly charges (not the CRDT refund).
        recurring = self.store.recurring("owner", currency="PLN")
        self.assertEqual(recurring["total_hints"], 1)
        self.assertEqual((recurring["hints"][0]["label"], recurring["hints"][0]["amount"],
                          recurring["hints"][0]["occurrence_count"]), ("MOONSHOT AI", "100", 4))

        # Forecast stays consistent: recurring hint projects normally, and category baseline nets the refund.
        fc = self.store.forecast("owner", months="2", currency="PLN")
        self.assertEqual([(item["source"], item["label"], item["amount"]) for item in fc["months"][1]["items"]],
                         [("recurring", "MOONSHOT AI", "100")])
        # Also verify baselines_for_snapshot nets the rule-derived refund when a category uses baselines.
        self.add_transaction("a", "other-exp-09", amount="50", booking_date="2026-09-15",
                             remittance_information=["Tooling"])
        self.add_transaction("a", "other-exp-10", amount="70", booking_date="2026-10-15",
                             remittance_information=["Tooling"])
        self.add_transaction("a", "other-ref-10", amount="20", credit_debit_indicator="CRDT",
                             booking_date="2026-10-16", remittance_information=["Tooling refund"])
        self.rule(category=other_inc["id"], field="description", operator="contains", value="tooling", kind="expense")
        fc_cfg = json.dumps({"owner": {"category_ids": [other_inc["id"]], "history_months": 3, "estimator": "median"}})
        with mock.patch.dict(os.environ, {forecast.FORECAST_CONFIG_ENV: fc_cfg}):
            fc_base = self.store.forecast("owner", months="1", currency="PLN")
        baseline_item = next(item for item in fc_base["months"][0]["items"] if item["source"] == "category_baseline")
        self.assertEqual(baseline_item["amount"], "50")  # sorted([0, 50, 70 - 20])[1] = 50

        # Adding a lower-priority income rule for the same merchant overrides expense fallback on CRDT only.
        inc_rule_id = self.rule(category=other_inc["id"], field="counterparty_name", operator="contains",
                                value="moonshot", kind="income", priority=100)
        self.assertEqual(self.output("moonshot-nov-debit", period="2026-11")["effective"]["rule_id"], rule_id)
        self.assertEqual(self.output("moonshot-nov-refund", period="2026-11")["effective"],
                         {"kind": "income", "category_id": other_inc["id"], "source": "rule", "rule_id": inc_rule_id})


class TransferProjectionTests(ProjectionCase):
    def test_suggestions_keep_exact_amounts_and_structured_evidence(self):
        self.add_transaction("a", "padded", amount="00042.5000", booking_date=None, value_date="2026-11-30")
        self.add_transaction("b", "credit", amount="42.50", credit_debit_indicator="CRDT")
        self.add_transaction("a", "signed-zero", amount="-0.00")
        self.add_transaction("b", "zero", amount="0.0", credit_debit_indicator="CRDT")
        counterparty = identity("SYNTHETIC-BBAN")
        self.identities("b", [counterparty])
        self.metadata("a", "padded", {"creditor_accounts": [counterparty, counterparty]})

        suggested = self.store.transfers("owner", "2026")["transfers"]
        self.assertEqual(len(suggested), 1)
        pair = suggested[0]
        self.assertEqual((pair["source"], pair["date_distance"]), ("account_identity", 0))
        self.assertEqual((pair["debit"]["entry_reference"], pair["debit"]["amount"]), ("padded", "00042.5000"))
        self.assertEqual((pair["credit"]["entry_reference"], pair["credit"]["amount"]), ("credit", "42.50"))

    def test_manual_and_rule_exclusions_remove_suggestions_and_ambiguity_edges(self):
        self.pair()
        self.add_transaction("c", "rule-noise", amount="100", credit_debit_indicator="CRDT",
                             remittance_information=["Literal ignored credit"])
        self.add_transaction("d", "manual-noise", amount="100", credit_debit_indicator="CRDT")
        initial = self.store.transfers("owner", "2026")["transfers"]
        self.assertEqual(len(initial), 3)
        self.assertTrue(all(row["ambiguous"] for row in initial))
        self.annotation(account="d", reference="manual-noise", kind="excluded")
        self.rule(field="description", operator="equals", value="Literal ignored credit", kind="excluded")
        remaining = self.store.transfers("owner", "2026")["transfers"]
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["credit"]["entry_reference"], "credit")
        self.assertFalse(remaining[0]["ambiguous"])
        self.assertEqual(self.output("debit")["transfer"],
                         {"status": "suggested", "decision_id": None, "candidate_count": 1, "ambiguous": False})
        for reference in ("rule-noise", "manual-noise"):
            self.assertEqual(self.output(reference)["transfer"]["candidate_count"], 0)
        self.annotation(kind="excluded")
        self.assertEqual(self.store.transfers("owner", "2026")["filtered_total"], 0)

    def test_stale_manual_exclusion_uses_current_default_and_can_suggest_again(self):
        self.pair()
        self.annotation(kind="excluded")
        self.assertEqual(self.store.transfers("owner", "2026")["filtered_total"], 0)
        self.change_transaction("a", "debit", amount="101")
        self.change_transaction("b", "credit", amount="101")
        current = self.output("debit")
        self.assertTrue(current["annotation"]["stale"])
        self.assertEqual(current["effective"]["kind"], "expense")
        self.assertEqual(self.store.transfers("owner", "2026")["filtered_total"], 1)

    def test_exclusions_never_change_accepted_or_review_decisions_and_reservations(self):
        self.pair()
        saved = self.decide()
        self.annotation(kind="excluded")
        self.rule(kind="excluded")
        self.assertEqual(self.store.transfers("owner", "2026", status="accepted")["filtered_total"], 1)
        self.assertEqual(self.output("debit")["effective"]["kind"], "transfer")
        self.persisted_review(saved["id"])
        self.add_transaction("c", "alternative", amount="100", credit_debit_indicator="CRDT")
        self.assertEqual(self.store.transfers("owner", "2026", status="review")["filtered_total"], 1)
        self.assertEqual(self.store.transfers("owner", "2026")["filtered_total"], 0)
        self.assertEqual(self.output("debit")["effective"]["kind"], "excluded")
        self.assertEqual(len(self.rows(db.BudgetTransferLeg)), 2)

    def test_global_ambiguity_and_cross_month_acceptance_with_restart(self):
        self.pair()
        self.add_transaction("c", "second", amount="100", credit_debit_indicator="CRDT", booking_date="2026-12-02")
        candidates = self.store.transfers("owner", "2026-11")["transfers"]
        self.assertEqual(len(candidates), 2)
        self.assertTrue(all(row["ambiguous"] for row in candidates))
        self.assertEqual(self.output("debit")["transfer"]["candidate_count"], 2)
        self.assertEqual(self.store.overview("owner", "2026-11")["currencies"][0]["expenses"], "100")
        saved = self.decide()
        accepted = self.store.transfers("owner", "2026-11", status="accepted")["transfers"]
        self.assertEqual((len(accepted), accepted[0]["id"]), (1, saved["id"]))
        self.assertEqual(self.store.transfers("owner", "2026-12", status="accepted")["filtered_total"], 1)
        totals = self.store.overview("owner", "2026-11")["currencies"][0]
        self.assertEqual((totals["expenses"], totals["transfer_debits"]), ("0", "100"))
        self.store = BudgetAnalyticsViews(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only")
        self.assertEqual(self.output("debit")["effective"]["kind"], "transfer")
        self.assertEqual(self.output("credit")["effective"]["kind"], "transfer")
        api_contract.BudgetAnalyticsTransfers.model_validate(self.store.transfers("owner", "2026", status="accepted"))

    def test_stale_source_uncertainty_and_boundary_never_hide_expense(self):
        self.pair()
        self.decide()
        self.change_transaction("a", "debit", remittance_information=["corrected description"])
        self.assertEqual(self.output("debit")["transfer"]["status"], "accepted")
        self.change_transaction("a", "debit", amount="101")
        review = self.store.transfers("owner", "2026", status="review")["transfers"][0]
        self.assertTrue(review["stale"])
        self.assertEqual(self.store.overview("owner", "2026-11")["currencies"][0]["expenses"], "101")
        self.assertEqual(self.store.transfers("owner", "2026")["filtered_total"], 0, "stale accepted legs stay reserved")
        self.change_transaction("a", "debit", amount="100", uncertain=True)
        self.assertEqual(self.store.transfers("owner", "2026", status="review")["filtered_total"], 1)
        self.change_transaction("a", "debit", uncertain=False)
        self.select_account("b", False)
        boundary = self.store.transfers("owner", "2026", status="boundary")["transfers"][0]
        self.assertTrue(boundary["boundary"])
        self.assertEqual({key: boundary["credit"][key] for key in ("selected", "amount", "fingerprint", "date")},
                         {"selected": False, "amount": None, "fingerprint": None, "date": None})
        self.assertEqual(self.store.overview("owner", "2026-11")["currencies"][0]["expenses"], "100")
        self.assertEqual(self.store.transfers("owner", "2026", status="review")["filtered_total"], 0)

    def test_status_priority_and_exact_rejected_undone_tabs(self):
        self.pair()
        self.add_transaction("c", "second", amount="100", credit_debit_indicator="CRDT")
        rejected = self.decide(credit=("c", "second"), action="reject")
        with self.sessions.begin() as session:
            row = session.get(db.BudgetTransferDecision, rejected["id"])
            row.id = "ffffffff-ffff-4fff-8fff-ffffffffffff"
        accepted = self.decide()
        row = self.output("debit")
        self.assertEqual((row["transfer"]["status"], row["transfer"]["decision_id"]), ("accepted", accepted["id"]))
        self.assertEqual(row["effective"]["source"], "transfer")
        self.assertEqual(self.store.transfers("owner", "2026", status="rejected")["filtered_total"], 1)
        self.assertEqual(self.store.transfers("owner", "2026", status="undone")["filtered_total"], 0)
        self.store.decide_transfer("owner", decision_id=accepted["id"], action="undo", expected_version=1)
        self.assertEqual(self.store.transfers("owner", "2026", status="undone")["filtered_total"], 1)
        self.assertEqual(self.store.transfers("owner", "2026", status="rejected")["filtered_total"], 1)
        self.assertEqual(self.store.transfers("owner", "2026")["filtered_total"], 0)
        self.assertEqual(self.store.overview("owner", "2026")["transfer_summary"]["rejected"], 1)

    def test_identity_changes_stale_pair_without_exposing_identifications(self):
        self.pair()
        self.identities("b", [identity("synthetic-bban")])
        self.metadata("a", "debit", {"creditor_accounts": [identity("synthetic-bban")]})
        candidate = self.store.transfers("owner", "2026")["transfers"][0]
        self.assertEqual(candidate["source"], "account_identity")
        self.assertNotIn("synthetic-bban", json.dumps(candidate))
        self.decide(source="account_identity")
        with self.sessions.begin() as session:
            row = session.get(db.BudgetAccountIdentity, self.accounts["b"])
            row.identities_json = json.dumps([identity("changed-owned-identity")])
            row.version += 1
        self.assertEqual(self.store.transfers("owner", "2026", status="review")["filtered_total"], 1)

    def persisted_review(self, decision_id):
        # Ingestion persists this transition while keeping original evidence and leg reservations.
        with self.sessions.begin() as session:
            decision = session.get(db.BudgetTransferDecision, decision_id)
            decision.status, decision.version, decision.updated_at = "review", decision.version + 1, self.now

    def test_persisted_review_with_matching_evidence_never_reactivates_and_undo_releases_alternatives(self):
        self.pair()
        self.add_transaction("c", "alternative", amount="100", credit_debit_indicator="CRDT")
        saved = self.decide()
        self.persisted_review(saved["id"])
        self.store = BudgetAnalyticsViews(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only")
        review = self.store.transfers("owner", "2026", status="review")["transfers"][0]
        current = self.pair_fps()
        with self.sessions() as session:
            decision = session.get(db.BudgetTransferDecision, saved["id"])
            self.assertEqual((decision.debit_fingerprint, decision.credit_fingerprint), tuple(current))
        self.assertEqual((review["stale"], review["version"]), (True, 2))
        self.assertEqual(self.store.transfers("owner", "2026", status="accepted")["filtered_total"], 0)
        self.assertEqual(self.store.transfers("owner", "2026")["filtered_total"], 0)
        self.assertEqual(self.store.overview("owner", "2026-11")["currencies"][0]["expenses"], "100")
        self.assertEqual(self.output("debit")["effective"]["source"], "default")
        self.assertEqual(self.output("debit")["transfer"]["status"], "review")
        self.assertEqual(len(self.rows(db.BudgetTransferLeg)), 2)
        self.store.decide_transfer("owner", decision_id=saved["id"], action="undo", expected_version=2)
        suggestions = self.store.transfers("owner", "2026")["transfers"]
        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]["credit"]["entry_reference"], "alternative")
        self.assertEqual(self.store.transfers("owner", "2026", status="undone")["filtered_total"], 1)
        self.assertEqual(self.rows(db.BudgetTransferLeg), [])

    def test_persisted_review_requires_explicit_reconfirmation_before_report_exclusion(self):
        self.pair()
        saved = self.decide()
        self.persisted_review(saved["id"])
        with self.sessions() as session:
            snapshot = projection_snapshot(session, "owner")
        self.assertTrue(all(row["effective"]["source"] != "transfer" for row in snapshot["transactions"]))
        reconfirmed = self.decide(decision_id=saved["id"], expected_version=2)
        self.assertEqual((reconfirmed["status"], reconfirmed["version"]), ("accepted", 3))
        self.assertEqual(self.store.transfers("owner", "2026", status="review")["filtered_total"], 0)
        self.assertEqual(self.store.overview("owner", "2026-11")["currencies"][0]["expenses"], "0")

    def test_graph_limit_is_explicit_and_does_not_invalidate_accepted_pairs(self):
        self.pair()
        with mock.patch.object(views, "MAX_EDGES", 0):
            result = self.store.transfers("owner", "2026")
            self.assertEqual((result["scan_limited"], result["transfers"]), (True, []))
            self.assertEqual(self.store.overview("owner", "2026-11")["currencies"][0]["expenses"], "100")
        self.decide()
        self.add_transaction("c", "more-debit", amount="15")
        self.add_transaction("d", "more-credit", amount="15", credit_debit_indicator="CRDT")
        with mock.patch.object(views, "MAX_EDGES", 0):
            result = self.store.overview("owner", "2026-11")
        self.assertTrue(result["transfer_summary"]["scan_limited"])
        self.assertEqual((result["currencies"][0]["expenses"], result["currencies"][0]["transfer_debits"]), ("15", "100"))


class PaginationTests(ProjectionCase):
    def seed_rows(self):
        for index, day in enumerate(("2026-11-01", "2026-12-31", "2026-11-30")):
            self.add_transaction("a", str(index), amount="1", booking_date=day)

    def test_whole_period_totals_and_snapshot_bound_pages_with_opaque_references(self):
        self.seed_rows()
        reference = "\x00" + "😀" * 1023
        self.add_transaction("a", reference, amount="2", booking_date="2026-12-31")
        page = self.store.transactions("owner", "2026", limit=1)
        references = []
        while True:
            references.extend(row["entry_reference"] for row in page["transactions"])
            self.assertEqual(page["filtered_total"], 4)
            if page["next_cursor"] is None:
                break
            self.assertLess(len(page["next_cursor"]), 8192)
            self.assertNotIn("amount", base64.urlsafe_b64decode(page["next_cursor"] + "=" * (-len(page["next_cursor"]) % 4)).decode("utf-8", "ignore"))
            page = self.store.transactions("owner", "2026", limit=1, cursor=page["next_cursor"])
        self.assertEqual(len(set(references)), 4)
        self.assertEqual(set(references), {"0", "1", "2", reference})
        self.assertEqual(self.store.overview("owner", "2026")["currencies"][0]["expenses"], "5")
        self.assertEqual(len(self.store.overview("owner", "2026")["months"]), 2)

    def test_cursor_rejects_owner_filter_change_expiry_corruption_and_material_updates(self):
        self.seed_rows()
        first = self.store.transactions("owner", "2026", limit=1)
        cursor = first["next_cursor"]
        for change in ({"currency": "EUR"}, {"limit": 2}, {"period": "2026-11"}):
            values = {"period": "2026", "limit": 1, "cursor": cursor, **change}
            self.assert_invalid(lambda: self.store.transactions("owner", **values))
        self.assert_invalid(lambda: self.store.transactions("other", "2026", limit=1, cursor=cursor))
        for invalid in ("!bad", "a", "x" * 8193, 1, ""):
            self.assert_invalid(lambda: self.store.transactions("owner", "2026", limit=1, cursor=invalid))
        self.now += 900
        self.assert_invalid(lambda: self.store.transactions("owner", "2026", limit=1, cursor=cursor))
        self.now -= 900
        self.change_transaction("a", "0", amount="2")
        self.assert_invalid(lambda: self.store.transactions("owner", "2026", limit=1, cursor=cursor),
                            code="budget_analytics_stale_cursor", status=409)

    def test_operational_updates_do_not_stale_cursor_but_selection_and_search_content_do(self):
        self.seed_rows()
        first = self.store.transactions("owner", "2026", limit=1)
        with self.sessions.begin() as session:
            account = session.get(db.BudgetAccount, self.accounts["a"])
            account.configured, account.control_version, account.kind = False, account.control_version + 1, "other"
            connection = session.get(db.BudgetConnection, "bank")
            connection.paused, connection.last_attempt, connection.next_attempt = True, self.now + 3, self.now + 100
            row = session.get(db.BudgetTransaction, (account.id, "0"))
            row.observed_at, row.api_observed_at = self.now + 4, self.now + 5
        self.assertEqual(self.store.transactions("owner", "2026", limit=1, cursor=first["next_cursor"])["snapshot_digest"],
                         first["snapshot_digest"])
        self.change_transaction("a", "0", remittance_information=["updated search text"])
        self.assert_invalid(lambda: self.store.transactions("owner", "2026", limit=1, cursor=first["next_cursor"]),
                            code="budget_analytics_stale_cursor", status=409)
        fresh = self.store.transactions("owner", "2026", limit=1)
        self.select_account("b", False)
        self.assert_invalid(lambda: self.store.transactions("owner", "2026", limit=1, cursor=fresh["next_cursor"]),
                            code="budget_analytics_stale_cursor", status=409)

    def test_transfer_pagination_is_bound_to_status_currency_and_owner(self):
        self.pair()
        self.add_transaction("c", "second", amount="100", credit_debit_indicator="CRDT")
        first = self.store.transfers("owner", "2026", limit=1)
        self.assertEqual(first["filtered_total"], 2)
        second = self.store.transfers("owner", "2026", limit=1, cursor=first["next_cursor"])
        self.assertIsNone(second["next_cursor"])
        self.assertNotEqual(first["transfers"][0]["credit"]["account_id"], second["transfers"][0]["credit"]["account_id"])
        self.assert_invalid(lambda: self.store.transfers("owner", "2026", status="accepted", limit=1, cursor=first["next_cursor"]))
        self.assertEqual(self.store.transfers("owner", "2026", currency="EUR")["filtered_total"], 0)


class ValidationTests(ProjectionCase):
    def test_projection_decodes_each_payload_and_computes_each_fingerprint_once(self):
        self.add_transaction("a", "fresh", amount="12")
        self.add_transaction("a", "stale", amount="13")
        fresh_metadata = json.dumps({"creditor_name": "Synthetic Fresh",
                                     "exchange_rate": {"unit_currency": "PLN", "exchange_rate": "1.2"}})
        stale_metadata = json.dumps({"creditor_name": "Synthetic Stale"})
        fresh_fingerprint = self.fingerprint("a", "fresh")
        account = self.accounts["a"]
        with self.sessions.begin() as session:
            for reference, raw, fingerprint in (("fresh", fresh_metadata, fresh_fingerprint),
                                                ("stale", stale_metadata, "0" * 64)):
                session.add(db.BudgetTransactionMetadata(
                    account_id=account, entry_reference=reference, owner="owner", ledger_fingerprint=fingerprint,
                    payload_json=raw, source="api", observed_at=self.now, version=1,
                ))
            payloads = [session.get(db.BudgetTransaction, (account, reference)).payload_json
                        for reference in ("fresh", "stale")]

        with mock.patch.object(views, "_json", wraps=views._json) as decode, \
                mock.patch.object(views.core, "financial_fingerprint", wraps=views.core.financial_fingerprint) as financial, \
                mock.patch.object(views.core, "pair_fingerprint", wraps=views.core.pair_fingerprint) as pair:
            with self.sessions() as session:
                snapshot = projection_snapshot(session, "owner")
        self.assertCountEqual([call.args[0] for call in decode.call_args_list], [*payloads, fresh_metadata, stale_metadata])
        self.assertEqual((financial.call_count, pair.call_count), (2, 2))
        rows = {row["entry_reference"]: row for row in snapshot["transactions"]}
        self.assertEqual(rows["fresh"]["metadata"], {"creditor_name": "Synthetic Fresh"})
        self.assertIsNone(rows["stale"]["metadata"])

    def test_pair_defence_cannot_accept_missing_ineligible_zero_or_incompatible_legs(self):
        self.pair()
        with self.sessions() as session:
            snapshot = projection_snapshot(session, "owner")
        first = next(row for row in snapshot["transactions"] if row["entry_reference"] == "debit")
        second = next(row for row in snapshot["transactions"] if row["entry_reference"] == "credit")
        self.assertTrue(views._valid_pair(first, second))
        for left, right in ((None, second), (first, None), (first | {"eligible": False}, second),
                            (first, second | {"eligible": False}), (first, first),
                            (first | {"payload": first["payload"] | {"amount": "0"}}, second),
                            (first, second | {"payload": second["payload"] | {"currency": "EUR"}}),
                            (first, second | {"payload": second["payload"] | {"booking_date": "2026-12-31"}})):
            self.assertFalse(views._valid_pair(left, right))

    def test_corrupt_canonical_reference_is_not_dropped_from_the_matching_graph(self):
        self.add_transaction("a", "x" * 1025, amount="100")
        self.add_transaction("b", "credit", amount="100", credit_debit_indicator="CRDT")
        self.assert_invalid(lambda: self.store.overview("owner", "2026"))

    def test_authenticated_cursor_outside_snapshot_and_invalid_payload_are_refused(self):
        self.add_transaction("a", "one")
        response = self.store.transactions("owner", "2026")
        filters = {"owner": "owner", "operation": "transactions", "period": "2026", "currency": None,
                   "category_id": None, "kind": None, "query": None, "limit": 50}
        context = views.core.projection_digest(filters)
        outside = self.store._cursor_encode(context, response["snapshot_digest"], 2, self.now)
        self.assert_invalid(lambda: self.store.transactions("owner", "2026", cursor=outside))
        original = {"context": context, "snapshot": response["snapshot_digest"], "index": 0,
                    "issued": self.now, "expires": self.now + 900}
        for payload in ([], original | {"index": True}, original | {"index": -1}, original | {"extra": 1},
                        original | {"issued": "private"}, original | {"expires": float("inf")},
                        original | {"expires": self.now + 901}, original | {"issued": self.now + 1}):
            nonce = b"synthetic-iv"
            token = base64.urlsafe_b64encode(nonce + self.store._cipher.encrypt(
                nonce, json.dumps(payload).encode(), views._DOMAIN)).rstrip(b"=").decode()
            self.assert_invalid(lambda: self.store.transactions("owner", "2026", cursor=token))

    def test_invalid_filters_and_row_limits_fail_without_partial_totals(self):
        for method in (self.store.overview, self.store.transactions, self.store.transfers):
            for value in (None, "2026-13", "2026-1", "1899", True):
                self.assert_invalid(lambda: method("owner", value))
            for value in ("pln", "PLNN", 3, "€"):
                self.assert_invalid(lambda: method("owner", "2026", currency=value))
        for value in ("pln", "PLNN", 3, "€"):
            self.assert_invalid(lambda: self.store.recurring("owner", currency=value))
        for values in ({"kind": "auto"}, {"kind": []}, {"query": 1}, {"query": "x" * 257},
                       {"category_id": []}, {"category_id": ""}, {"category_id": "x" * 129}):
            self.assert_invalid(lambda: self.store.transactions("owner", "2026", **values))
        self.assert_invalid(lambda: self.store.transfers("owner", "2026", status="all"))
        for limit in (True, 0, 201, "1"):
            self.assert_invalid(lambda: self.store.transactions("owner", "2026", limit=limit))
        self.assertEqual((views.MAX_ROWS, views.MAX_EDGES), (100_000, 100_000))
        for index in range(3):
            self.add_transaction("a", str(index))
        with mock.patch.object(views, "MAX_ROWS", 2):
            self.assert_invalid(lambda: self.store.overview("owner", "2026"), code="budget_analytics_limit", status=413)

    def test_transactions_row_keys_crosses_periods_ignores_foreign_and_validates(self):
        self.add_transaction("a", "nov-pln", amount="10", currency="PLN", booking_date="2026-11-10")
        self.add_transaction("a", "dec-pln", amount="20", currency="PLN", booking_date="2026-12-02",
                             transaction_date="2026-11-29", remittance_information=["Adjacent December"])
        self.add_transaction("b", "oct-eur", amount="30", currency="EUR", credit_debit_indicator="CRDT",
                             booking_date="2026-10-28", remittance_information=["Adjacent October"])
        self.add_transaction("d", "deselected-nov", amount="40", booking_date="2026-11-15")
        self.select_account("d", False)
        self.add_transaction("foreign", "bob-tx", amount="50", booking_date="2026-11-10")

        nov_only = self.store.transactions("owner", "2026-11")
        self.assertEqual([row["entry_reference"] for row in nov_only["transactions"]], ["nov-pln"])

        requested = [
            f"{self.accounts['a']}/dec-pln",
            f"{self.accounts['a']}/nov-pln",
            f"{self.accounts['b']}/oct-eur",
            f"{self.accounts['d']}/deselected-nov",
            f"{self.accounts['foreign']}/bob-tx",
            f"{self.accounts['a']}/unknown-ref",
        ]
        all_matched = self.store.transactions_by_keys("owner", row_keys=requested)
        api_contract.BudgetAnalyticsTransactions.model_validate(all_matched)
        self.assertEqual((all_matched["period"], all_matched["start"], all_matched["end"]), ("", "", ""))
        self.assertEqual(all_matched["filtered_total"], 3)
        self.assertEqual([row["entry_reference"] for row in all_matched["transactions"]],
                         ["dec-pln", "nov-pln", "oct-eur"])

        pln_only = self.store.transactions_by_keys("owner", currency="PLN", row_keys=requested)
        self.assertEqual([row["entry_reference"] for row in pln_only["transactions"]], ["dec-pln", "nov-pln"])

        first = self.store.transactions_by_keys("owner", limit=1, row_keys=requested)
        second = self.store.transactions_by_keys("owner", limit=1, cursor=first["next_cursor"], row_keys=requested)
        self.assertEqual(
            [first["transactions"][0]["entry_reference"], second["transactions"][0]["entry_reference"]],
            ["dec-pln", "nov-pln"],
        )
        self.assert_invalid(
            lambda: self.store.transactions_by_keys("owner", limit=1, cursor=first["next_cursor"],
                                                    row_keys=[f"{self.accounts['a']}/nov-pln"]),
        )

        too_many = [f"{self.accounts['a']}/r{i}" for i in range(501)]
        too_long = "a/" + ("b" * MAX_ROW_KEY_LENGTH)
        for bad in (None, [], "not-a-list", too_many, ["no-slash"], ["/ref"], ["acc/"], ["acc/bad\x00ref"],
                    ["a" * 129 + "/ref"], ["acc/" + "r" * 1025], ["ab"], [too_long], [None], [1]):
            self.assert_invalid(lambda: self.store.transactions_by_keys("owner", row_keys=bad))
        # None is rejected before parsing; the helper still treats an omitted list as "no key filter".
        self.assertIsNone(parse_row_keys(None))

    def test_corrupt_ledger_and_metadata_never_yield_partial_figures(self):
        self.add_transaction("a", "debit")
        original = self.transaction().payload_json
        invalid = ("[]", "{", '{"amount":NaN}', '{"amount":"1","amount":"2"}',
                   json.dumps(json.loads(original) | {"remittance_information": "private"}),
                   json.dumps(json.loads(original) | {"remittance_information": [1]}),
                   json.dumps(json.loads(original) | {"booking_date": "2026-02-30"}),
                   json.dumps(json.loads(original) | {"transaction_date": 3}))
        for value in invalid:
            with self.sessions.begin() as session:
                session.get(db.BudgetTransaction, (self.accounts["a"], "debit")).payload_json = value
            self.assert_invalid(lambda: self.store.overview("owner", "2026"))
        with self.sessions.begin() as session:
            session.get(db.BudgetTransaction, (self.accounts["a"], "debit")).payload_json = original
        self.metadata("a", "debit", {})
        for value in ({"raw": "private"}, {"creditor_name": 3}, {"debtor_accounts": {}},
                      {"creditor_accounts": [{}]}, {"creditor_accounts": [{"scheme": "", "identification": "x"}]}):
            with self.sessions.begin() as session:
                session.get(db.BudgetTransactionMetadata, (self.accounts["a"], "debit")).payload_json = json.dumps(value)
            self.assert_invalid(lambda: self.store.transactions("owner", "2026"))

    def test_corrupt_annotation_category_and_decision_are_fixed_errors(self):
        self.pair()
        self.annotation()
        for mode, kind in (("invalid", "auto"), ("manual", "invalid"), ("manual", "income")):
            with self.sessions.begin() as session:
                row = session.get(db.BudgetAnnotation, (self.accounts["a"], "debit"))
                row.mode, row.kind = mode, kind
            self.assert_invalid(lambda: self.store.transactions("owner", "2026"))
        foreign = self.store.create_category("other", "Private category")
        with self.sessions.begin() as session:
            row = session.get(db.BudgetAnnotation, (self.accounts["a"], "debit"))
            row.mode, row.kind, row.category_id = "manual", "auto", foreign["id"]
        self.assert_invalid(lambda: self.store.overview("owner", "2026"))
        with self.sessions.begin() as session:
            session.delete(session.get(db.BudgetAnnotation, (self.accounts["a"], "debit")))
        saved = self.decide()
        for field, value in (("source", "private"), ("status", "private"), ("credit_account_id", self.accounts["foreign"])):
            with self.sessions.begin() as session:
                row = session.get(db.BudgetTransferDecision, saved["id"])
                old = getattr(row, field)
                # The last case changes the referenced tuple together to remain a valid FK.
                if field == "credit_account_id":
                    session.add(db.BudgetTransaction(account_id=value, entry_reference="credit", payload_json=self.transaction("b", "credit").payload_json,
                                observed_at=self.now, source="api", uncertain=False))
                    session.flush()
                setattr(row, field, value)
            self.assert_invalid(lambda: self.store.transfers("owner", "2026"))
            with self.sessions.begin() as session:
                setattr(session.get(db.BudgetTransferDecision, saved["id"]), field, old)


class RecurringProjectionTests(ProjectionCase):
    def link_recurring_invoice(self, reference, merchant, *, amount="100"):
        fingerprint = self.fingerprint("a", reference)
        with self.sessions.begin() as session:
            session.add(db.BudgetReceipt(
                id=f"invoice-{reference}", owner="owner", raw_shop_name=merchant, status="confirmed",
                source_kind="attachment", document_kind="invoice", receipt_date="2026-10-10",
                total_amount=amount, currency="PLN", payment_method="card", linked_account_id=self.accounts["a"],
                linked_entry_ref=reference, linked_fingerprint=fingerprint, linked_evidence="{}",
                version=1, created_at=self.now, updated_at=self.now,
            ))

    def test_partial_or_off_cycle_invoices_keep_established_bank_series(self):
        for month in (8, 9, 10):
            day = f"2026-{month:02d}-10"
            self.add_transaction("a", f"description-{month}", amount="100", booking_date=day,
                                 remittance_information=["Synthetic Description"])
            reference = f"creditor-{month}"
            self.add_transaction("a", reference, amount="100", booking_date=day)
            self.metadata("a", reference, {"creditor_name": "Synthetic Creditor"})
        self.add_transaction("a", "extra-payment", amount="100", booking_date="2026-09-20",
                             remittance_information=["Separate purchase"])
        before = self.store.recurring("owner")["hints"]
        self.assertEqual([(h["label"], h["occurrence_count"]) for h in before],
                         [("Synthetic Creditor", 3), ("Synthetic Description", 3)])
        self.link_recurring_invoice("description-10", "Synthetic Description")
        self.link_recurring_invoice("extra-payment", "Synthetic Creditor")
        self.assertEqual(self.store.recurring("owner")["hints"], before)

    def test_invoices_do_not_duplicate_or_conflate_established_series(self):
        for month in range(1, 7):
            self.add_transaction("a", f"payment-{month}", amount="100", booking_date=f"2026-{month:02d}-10",
                                 remittance_information=["Synthetic First" if month <= 3 else "Synthetic Second"])
        bank = self.store.recurring("owner")["hints"]
        self.assertEqual([(h["label"], h["occurrence_count"]) for h in bank],
                         [("Synthetic First", 3), ("Synthetic Second", 3)])
        for start in (1, 4):
            for month in range(start, start + 3):
                self.link_recurring_invoice(f"payment-{month}", "Synthetic Supplier")
            self.assertEqual(self.store.recurring("owner")["hints"], bank)

    def test_invoice_merchant_does_not_create_mortgage_candidates(self):
        for month in (8, 9, 10):
            reference = f"utility-{month}"
            self.add_transaction("a", reference, amount="95", booking_date=f"2026-{month:02d}-10",
                                 remittance_information=[f"Synthetic bill {month}"])
            self.link_recurring_invoice(reference, "Synthetic Leasing NR LOAN998877", amount="95")
        self.assertEqual(self.store.recurring("owner")["total_hints"], 1)
        self.assertEqual(self.store.mortgage_reference_candidates("owner")["candidates"], [])

    def test_opt_in_report_dates_use_matching_debit_and_keep_booking_dates(self):
        for month in (8, 9, 10):
            day = f"2026-{month:02d}-02"
            self.add_transaction("a", f"card-{month}", amount="95", booking_date=day,
                                 transaction_date="2026-09-30" if month == 10 else None,
                                 remittance_information=["Synthetic card subscription"])
            self.add_transaction("a", f"posted-{month}", amount="100", booking_date=day,
                                 remittance_information=["Synthetic posted subscription"])
        legacy = self.store.recurring("owner")["hints"]
        self.assertEqual(len(legacy), 2)
        self.assertTrue(all("last_report_date" not in hint for hint in legacy))
        card, posted = self.store.recurring("owner", include_report_dates=True)["hints"]
        self.assertEqual((card["last_report_date"], card["last_date"], card["evidence"][-1]["date"]),
                         ("2026-09-30", "2026-10-02", "2026-10-02"))
        self.assertEqual((posted["last_report_date"], posted["last_date"]), ("2026-10-02", "2026-10-02"))

        with self.store._read("owner") as session:
            snapshot = self.store._projection(session, "owner")
            hint = views._snapshot_recurring(snapshot)[0]
        latest = hint.evidence[-1]
        key = latest.account_id, latest.entry_reference
        row = next(item for item in snapshot["transactions"] if item["entry_reference"] == latest.entry_reference)
        for invalid_hint, invalid_rows in (
            (replace(hint, evidence=()), {key: row}),
            (hint, {}),
            (hint, {key: {**row, "financial_fp": "0" * 64}}),
            (hint, {key: {**row, "eligible": False}}),
            (hint, {key: {**row, "effective": {"kind": "transfer"}}}),
            (hint, {key: {**row, "payload": {**row["payload"], "credit_debit_indicator": "CRDT"}}}),
            (replace(hint, last_date="2026-10-03"), {key: row}),
        ):
            with self.subTest(hint=invalid_hint.last_date):
                self.assertNotIn("last_report_date", views._wire_recurring(invalid_hint, invalid_rows))

    def test_recurring_hints_respect_currency_transfers_exclusions_selection_cache_and_bounds(self):
        # 25 monthly charges on PLN via structured counterparty_name -> evidence capped to latest 24.
        for index in range(25):
            year = 2024 + (index // 12)
            month = (index % 12) + 1
            ref = f"sub-pln-{index:02d}"
            self.add_transaction("a", ref, amount="49.90", currency="PLN",
                                 booking_date=f"{year:04d}-{month:02d}-10",
                                 remittance_information=["ignored fallback"])
            self.metadata("a", ref, {"creditor_name": "Synthetic Stream"})
        # 3 monthly charges on EUR via remittance description fallback.
        for month in ("2026-09-05", "2026-10-05", "2026-11-05"):
            self.add_transaction("a", f"sub-eur-{month}", amount="9.99", currency="EUR",
                                 booking_date=month, remittance_information=["Synthetic Cloud"])
        # 3 monthly charges that will be accepted as own transfers -> must not produce hints.
        for month in ("2026-09-12", "2026-10-12", "2026-11-12"):
            self.add_transaction("a", f"xfer-d-{month}", amount="500", booking_date=month,
                                 remittance_information=["Own move"])
            self.add_transaction("b", f"xfer-c-{month}", amount="500", credit_debit_indicator="CRDT",
                                 booking_date=month, remittance_information=["Own move"])
            self.decide(debit=("a", f"xfer-d-{month}"), credit=("b", f"xfer-c-{month}"))
        # 3 monthly charges marked excluded -> must not produce hints.
        for month in ("2026-09-18", "2026-10-18", "2026-11-18"):
            ref = f"excl-{month}"
            self.add_transaction("a", ref, amount="15", booking_date=month, remittance_information=["Excluded plan"])
            self.annotation(account="a", reference=ref, kind="excluded")
        # Zero amount (including signed -0.00) must not fail recurring or emit a hint.
        self.add_transaction("a", "zero-signed", amount="-0.00", currency="PLN",
                             booking_date="2026-11-11", remittance_information=["Zero fee"])
        # 3 monthly charges on deselected account -> must not produce hints.
        for month in ("2026-09-20", "2026-10-20", "2026-11-20"):
            self.add_transaction("c", f"desel-{month}", amount="30", booking_date=month,
                                 remittance_information=["Deselected plan"])
        self.select_account("c", False)

        result = self.store.recurring("owner")
        api_contract.BudgetAnalyticsRecurring.model_validate(result)
        self.assertEqual((result["total_hints"], result["truncated"], len(result["hints"])), (2, False, 2))
        eur_hint, pln_hint = result["hints"]
        self.assertEqual((eur_hint["currency"], eur_hint["label"], eur_hint["label_source"],
                          eur_hint["amount"], eur_hint["occurrence_count"], eur_hint["evidence_truncated"]),
                         ("EUR", "Synthetic Cloud", "description", "9.99", 3, False))
        self.assertEqual((pln_hint["currency"], pln_hint["label"], pln_hint["label_source"],
                          pln_hint["amount"], pln_hint["occurrence_count"], pln_hint["distinct_months"],
                          pln_hint["first_date"], pln_hint["last_date"], pln_hint["evidence_truncated"]),
                         ("PLN", "Synthetic Stream", "counterparty_name", "49.9", 25, 25,
                          "2024-01-10", "2026-01-10", True))
        self.assertEqual(len(pln_hint["evidence"]), views.MAX_RECURRING_EVIDENCE)
        self.assertEqual((pln_hint["evidence"][0]["date"], pln_hint["evidence"][-1]["date"]),
                         ("2024-02-10", "2026-01-10"))
        self.assertNotIn("fingerprint", json.dumps(result))

        # Second call hits cached _recurring tuple on the same committed snapshot digest.
        with mock.patch.object(views, "_recurring_hints", side_effect=AssertionError("expected cached recurring")):
            eur_only = self.store.recurring("owner", currency="EUR")
        self.assertEqual((eur_only["snapshot_digest"], eur_only["total_hints"], len(eur_only["hints"])),
                         (result["snapshot_digest"], 1, 1))
        self.assertEqual(eur_only["hints"][0]["currency"], "EUR")

        with mock.patch.object(views, "MAX_RECURRING_HINTS", 1):
            capped = self.store.recurring("owner")
        self.assertEqual((capped["total_hints"], capped["truncated"], capped["hints"]), (2, True, [eur_hint]))

    def test_a_long_history_leaves_out_the_series_that_ended_first(self):
        for label, months in (("Alpha ended", (1, 2, 3)), ("Beta runs", (8, 9, 10)), ("Gamma ended", (4, 5, 6)),
                              ("Omega runs", (8, 9, 10))):
            for month in months:
                self.add_transaction("a", f"{label}-{month}", amount="15", booking_date=f"2026-{month:02d}-15",
                                     remittance_information=[label])
        for cap, expected in ((4, ["Alpha ended", "Beta runs", "Gamma ended", "Omega runs"]),
                              (3, ["Beta runs", "Gamma ended", "Omega runs"]), (2, ["Beta runs", "Omega runs"]),
                              (1, ["Beta runs"])):
            with self.subTest(cap=cap), mock.patch.object(views, "MAX_RECURRING_HINTS", cap):
                listed = self.store.recurring("owner")
                self.assertEqual([hint["label"] for hint in listed["hints"]], expected)
                self.assertEqual((listed["total_hints"], listed["truncated"]), (4, cap < 4))

    def test_corrupt_long_creditor_name_fails_closed_in_recurring(self):
        self.add_transaction("a", "bad-meta", amount="10", booking_date="2026-11-10")
        self.metadata("a", "bad-meta", {"creditor_name": "x" * 1025})
        self.assert_invalid(lambda: self.store.recurring("owner"))

    def test_unambiguous_receipt_merchants_normalization_and_conflict_dropping(self):
        fingerprints = {
            ("a", "tx-shop"): "fp-shop",
            ("a", "tx-raw"): "fp-raw",
            ("a", "tx-blank"): "fp-blank",
            ("a", "tx-agree"): "fp-agree",
            ("a", "tx-conflict"): "fp-conflict",
            ("a", "tx-stale-only"): "fp-current",
        }
        rows = [
            ("a", "tx-shop", "fp-stale-conflict", "Stale Conflict Ignored", None),
            ("a", "tx-shop", "fp-shop", "  GridPower\tUtility ", "Ignored Raw"),
            ("a", "tx-raw", "fp-raw", "   ", "Northside HOA"),
            ("a", "tx-blank", "fp-blank", None, "   "),
            ("a", "tx-agree", "fp-agree", "GridPower Utility", None),
            ("a", "tx-agree", "fp-agree", None, "gridpower  utility"),
            ("a", "tx-conflict", "fp-conflict", "GridPower Utility", None),
            ("a", "tx-conflict", "fp-conflict", "WaterWorks", None),
            ("a", "tx-conflict", "fp-conflict", "GridPower Utility", None),
            ("a", "tx-stale-only", "fp-wrong", "Stale Merchant", None),
            ("a", "tx-missing-key", "fp-any", "Missing Transaction", None),
            ("a", "tx-missing-key", None, "Null Fingerprint", None),
        ]
        self.assertEqual(views._unambiguous_receipt_merchants([], fingerprints), {})
        self.assertEqual(
            views._unambiguous_receipt_merchants(rows, fingerprints),
            {
                ("a", "tx-shop"): "GridPower Utility",
                ("a", "tx-raw"): "Northside HOA",
                ("a", "tx-agree"): "GridPower Utility",
            },
        )

    def test_receipt_backed_recurring_fallback_precedence_exclusions_and_cache_refresh(self):
        self.now = datetime(2026, 11, 5, 12, tzinfo=timezone.utc).timestamp()

        def link_receipt(ref, *, receipt_id, account="a", owner="owner", status="confirmed",
                         document_kind="invoice", shop_id=None, raw_name=None,
                         evidence_for=None, linked_fingerprint=None):
            with self.sessions.begin() as session:
                receipt = db.BudgetReceipt(
                    id=receipt_id, owner=owner, shop_id=shop_id, raw_shop_name=raw_name, status=status,
                    source_kind="attachment", document_kind=document_kind,
                    receipt_date="2026-10-12", total_amount="400",
                    currency="PLN", payment_method="card", evidence_for_receipt_id=evidence_for,
                    linked_account_id=self.accounts[account], linked_entry_ref=ref,
                    linked_fingerprint=(self.fingerprint(account, ref) if linked_fingerprint is None
                                        else linked_fingerprint),
                    linked_evidence="{}",
                    version=1, created_at=self.now, updated_at=self.now,
                )
                session.add(receipt)

        with self.sessions.begin() as session:
            session.add(db.BudgetShop(
                id="shop-gridpower", owner="owner", name="GridPower Utility",
                version=1, created_at=self.now, updated_at=self.now,
            ))
            session.add(db.BudgetShop(
                id="shop-market", owner="owner", name="Northside Market",
                version=1, created_at=self.now, updated_at=self.now,
            ))

        # Three monthly utility debits with varying remittance refs and missing/blank bank creditor_name.
        utility_rows = (
            ("util-08", "2026-08-12", "412.50", ["FV/2026/08/1001"]),
            ("util-09", "2026-09-14", "478.90", ["FV/2026/09/2042"]),
            ("util-10", "2026-10-12", "395.20", ["FV/2026/10/3088"]),
        )
        for ref, day, amount, remittance in utility_rows:
            self.add_transaction("a", ref, amount=amount, booking_date=day, remittance_information=remittance)
        self.metadata("a", "util-09", {"creditor_name": "   "})

        # Bank creditor_name takes precedence over linked receipt merchant when non-blank.
        for month, day in (("08", "2026-08-15"), ("09", "2026-09-15"), ("10", "2026-10-15")):
            ref = f"bank-cred-{month}"
            self.add_transaction("a", ref, amount="75.00", booking_date=day, remittance_information=[f"Ref {month}"])
            self.metadata("a", ref, {"creditor_name": "Bank Provided Utility"})
            link_receipt(ref, receipt_id=f"rcpt-bank-{month}", raw_name="Receipt Override Ignored")

        # Frequent retail receipts (short 0-22d gaps) must never become a recurring hint.
        for idx, (day, amount) in enumerate((
            ("2026-08-03", "64.10"), ("2026-08-11", "48.20"), ("2026-08-22", "91.50"),
            ("2026-09-02", "53.40"), ("2026-09-14", "77.80"), ("2026-10-03", "61.90"),
        )):
            ref = f"market-{idx}"
            self.add_transaction("a", ref, amount=amount, booking_date=day, remittance_information=[f"POS {idx}"])
            link_receipt(ref, receipt_id=f"rcpt-market-{idx}", shop_id="shop-market")

        # Loan remittance preference overrides creditor and must not fall back to linked receipt merchant.
        for month, day in (("08", "2026-08-10"), ("09", "2026-09-10"), ("10", "2026-10-10")):
            ref = f"loan-{month}"
            self.add_transaction("a", ref, amount="1200.00", booking_date=day,
                                 remittance_information=["RATA KREDYTU NR LOAN123456"])
            self.metadata("a", ref, {"creditor_name": "Synthetic Bank"})
            link_receipt(ref, receipt_id=f"rcpt-loan-{month}", raw_name="Receipt Loan Ignored")

        # Twice-monthly invoiced shopping (5th & 20th across 3 months -> 2 cadence lanes for one
        # merchant) and single-lane invoices with >50% amount spread must NOT produce recurring hints.
        for idx, (day, amount) in enumerate((
            ("2026-08-05", "100.00"), ("2026-09-05", "105.00"), ("2026-10-05", "102.00"),
            ("2026-08-20", "110.00"), ("2026-09-20", "115.00"), ("2026-10-20", "112.00"),
        )):
            ref = f"twicemonth-{idx}"
            self.add_transaction("a", ref, amount=amount, booking_date=day,
                                 remittance_information=[f"INV/2M/{idx}"])
            link_receipt(ref, receipt_id=f"rcpt-2m-{idx}", raw_name="Twice Monthly Supply")

        for idx, (day, amount) in enumerate((
            ("2026-08-16", "100.00"), ("2026-09-16", "200.00"), ("2026-10-16", "120.00"),
        )):
            ref = f"widespread-{idx}"
            self.add_transaction("a", ref, amount=amount, booking_date=day,
                                 remittance_information=[f"INV/SPREAD/{idx}"])
            link_receipt(ref, receipt_id=f"rcpt-spread-{idx}", raw_name="Wide Spread Retail")

        # Non-invoice documents (document_kind="receipt" / "payment_confirmation") must never
        # seed receipt-backed recurring fallback even on an exact monthly cadence.
        for kind, prefix, merchant in (
            ("receipt", "slip", "Retail Slip Store"),
            ("payment_confirmation", "payconf", "Retail Confirmation Store"),
        ):
            for month, day in (("08", "2026-08-18"), ("09", "2026-09-18"), ("10", "2026-10-18")):
                ref = f"{prefix}-{month}"
                self.add_transaction("a", ref, amount="120.00", booking_date=day,
                                     remittance_information=[f"POS {prefix} {month}"])
                link_receipt(ref, receipt_id=f"rcpt-{prefix}-{month}", document_kind=kind, raw_name=merchant)

        # Non-confirmed and secondary-evidence receipts must be excluded.
        for idx, (day, status, evidence_for) in enumerate((
            ("2026-08-20", "needs_review", None),
            ("2026-09-20", "confirmed", "rcpt-bank-08"),
            ("2026-10-20", "confirmed", None),
        )):
            ref = f"excl-rcpt-{idx}"
            self.add_transaction("a", ref, amount="88.00", booking_date=day, remittance_information=[f"NoMatch {idx}"])
            link_receipt(ref, receipt_id=f"rcpt-excl-{idx}", status=status,
                         raw_name="Excluded Merchant", evidence_for=evidence_for)

        # Three bank-creditor debits (100, 110, 120) already qualify independently; linking a 4th
        # blank-creditor invoice debit (190, >1.5x spread) must NOT drop the established bank hint.
        for month, day, amount in (
            ("07", "2026-07-25", "100.00"),
            ("08", "2026-08-25", "110.00"),
            ("09", "2026-09-25", "120.00"),
        ):
            ref = f"est-bank-{month}"
            self.add_transaction("a", ref, amount=amount, booking_date=day,
                                 remittance_information=[f"INV/EST/{month}"])
            self.metadata("a", ref, {"creditor_name": "Established Bank Utility"})
        self.add_transaction("a", "est-bank-10", amount="190.00", booking_date="2026-10-25",
                             remittance_information=["INV/EST/10"])

        # Warm the cached projection BEFORE linking the utility receipts.
        before = self.store.recurring("owner", currency="PLN")
        self.assertEqual([h["label"] for h in before["hints"]],
                         ["Bank Provided Utility", "Established Bank Utility", "RATA KREDYTU NR LOAN123456"])
        fc_before = self.store.forecast("owner", months="1", currency="PLN")
        self.assertEqual([item["label"] for item in fc_before["months"][0]["items"]],
                         ["RATA KREDYTU NR ••••3456", "Bank Provided Utility", "Established Bank Utility"])

        # Linking primary confirmed receipts refreshes recurring & forecast without rebuilding projection_snapshot.
        link_receipt("util-08", receipt_id="rcpt-util-08", shop_id="shop-gridpower")
        link_receipt("util-09", receipt_id="rcpt-util-09", shop_id="shop-gridpower")
        link_receipt("util-10", receipt_id="rcpt-util-10", raw_name="GridPower Utility")
        link_receipt("est-bank-10", receipt_id="rcpt-est-10", raw_name="Established Bank Utility")

        with mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("projection rebuilt")):
            after = self.store.recurring("owner", currency="PLN")
            fc_after = self.store.forecast("owner", months="1", currency="PLN")
        api_contract.BudgetAnalyticsRecurring.model_validate(after)
        api_contract.BudgetAnalyticsForecast.model_validate(fc_after)
        grid_hint = next(h for h in after["hints"] if h["label"] == "GridPower Utility")
        self.assertEqual((grid_hint["label_source"], grid_hint["amount"], grid_hint["occurrence_count"],
                          grid_hint["distinct_months"]), ("counterparty_name", "395.2", 3, 3))
        est_hint = next(h for h in after["hints"] if h["label"] == "Established Bank Utility")
        self.assertEqual((est_hint["amount"], est_hint["occurrence_count"], est_hint["distinct_months"]),
                         ("190", 4, 4))
        self.assertNotIn("Northside Market", [h["label"] for h in after["hints"]])
        self.assertNotIn("Twice Monthly Supply", [h["label"] for h in after["hints"]])
        self.assertNotIn("Wide Spread Retail", [h["label"] for h in after["hints"]])
        self.assertNotIn("Retail Slip Store", [h["label"] for h in after["hints"]])
        self.assertNotIn("Retail Confirmation Store", [h["label"] for h in after["hints"]])
        self.assertNotIn("Excluded Merchant", [h["label"] for h in after["hints"]])
        grid_forecast = next(item for item in fc_after["months"][0]["items"] if item["label"] == "GridPower Utility")
        self.assertEqual((grid_forecast["source"], grid_forecast["confidence"], grid_forecast["amount"]),
                         ("recurring", "high", "395.2"))

        # Renaming BudgetShop immediately refreshes recurring & forecast caches.
        with self.sessions.begin() as session:
            session.get(db.BudgetShop, "shop-gridpower").name = "Northside HOA"
            session.get(db.BudgetReceipt, "rcpt-util-10").shop_id = "shop-gridpower"
        with mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("projection rebuilt")):
            renamed = self.store.recurring("owner", currency="PLN")
            fc_renamed = self.store.forecast("owner", months="1", currency="PLN")
        self.assertIn("Northside HOA", [h["label"] for h in renamed["hints"]])
        self.assertNotIn("GridPower Utility", [h["label"] for h in renamed["hints"]])
        self.assertIn("Northside HOA", [item["label"] for item in fc_renamed["months"][0]["items"]])

        # A stale linked_fingerprint immediately disqualifies the receipt on a warm cache.
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, "rcpt-util-10").linked_fingerprint = "0" * 64
        with mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("projection rebuilt")):
            stale = self.store.recurring("owner", currency="PLN")
            fc_stale = self.store.forecast("owner", months="1", currency="PLN")
        self.assertNotIn("Northside HOA", [h["label"] for h in stale["hints"]])
        self.assertNotIn("Northside HOA", [item["label"] for item in fc_stale["months"][0]["items"]])

        # Restoring the matching fingerprint restores the hint; unconfirming drops it again.
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, "rcpt-util-10").linked_fingerprint = self.fingerprint("a", "util-10")
        with mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("projection rebuilt")):
            restored = self.store.recurring("owner", currency="PLN")
        self.assertIn("Northside HOA", [h["label"] for h in restored["hints"]])

        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, "rcpt-util-10").status = "needs_review"
        dropped = self.store.recurring("owner", currency="PLN")
        self.assertNotIn("Northside HOA", [h["label"] for h in dropped["hints"]])

    def test_blank_creditor_variable_loan_keeps_title_over_linked_receipt_for_forecast_and_candidates(self):
        self.now = datetime(2026, 11, 5, 12, tzinfo=timezone.utc).timestamp()
        schedule = self.store.save_mortgage_schedule(
            "owner",
            label="Synthetic Home Loan",
            amount="2000",
            currency="PLN",
            due_day=10,
            start_date="2026-08-01",
            remind_days_before=5,
            destination_kind="owner_inbox",
            enabled=True,
            expected_version=0,
        )
        with self.sessions.begin() as session:
            session.add(db.BudgetShop(
                id="shop-bank", owner="owner", name="Synthetic Bank",
                version=1, created_at=self.now, updated_at=self.now,
            ))
        for ref, day, amount in (
            ("varloan-08", "2026-08-10", "1980.00"),
            ("varloan-09", "2026-09-10", "2010.00"),
            ("varloan-10", "2026-10-10", "1995.00"),
        ):
            self.add_transaction("a", ref, amount=amount, booking_date=day,
                                 remittance_information=["RATA KREDYTU NR LOAN998877"])
            with self.sessions.begin() as session:
                session.add(db.BudgetReceipt(
                    id=f"rcpt-{ref}", owner="owner", shop_id="shop-bank", raw_shop_name=None, status="confirmed",
                    source_kind="attachment", document_kind="invoice", receipt_date=day, total_amount=amount,
                    currency="PLN", payment_method="card", evidence_for_receipt_id=None,
                    linked_account_id=self.accounts["a"], linked_entry_ref=ref,
                    linked_fingerprint=self.fingerprint("a", ref), linked_evidence="{}",
                    version=1, created_at=self.now, updated_at=self.now,
                ))

        recurring = self.store.recurring("owner", currency="PLN")
        self.assertEqual(len(recurring["hints"]), 1)
        self.assertEqual(recurring["hints"][0]["label"], "RATA KREDYTU NR LOAN998877")
        self.assertEqual(recurring["hints"][0]["label_source"], "description")

        candidates = self.store.mortgage_reference_candidates("owner")["candidates"]
        self.assertEqual([(item["last4"], item["label"]) for item in candidates],
                         [("8877", "RATA KREDYTU NR ••••8877")])

        projected = self.store.forecast("owner", months="1", currency="PLN")
        api_contract.BudgetAnalyticsForecast.model_validate(projected)
        self.assertEqual(
            [(row["schedule_id"], row["recurring_label"], row["amount"], row["match_type"])
             for row in projected["deduplications"]],
            [(schedule["id"], "RATA KREDYTU NR ••••8877", "1995", "inferred")],
        )
        self.assertEqual([(item["source"], item["schedule_id"]) for item in projected["months"][0]["items"]],
                         [("mortgage", schedule["id"])])


class ForecastProjectionTests(ProjectionCase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 11, 22, 0, 1, tzinfo=timezone.utc).timestamp()

    def add_hint(self, label, *, account="a", amount="15", currency="PLN", day=15):
        for month in (8, 9, 10):
            self.add_transaction(account, f"{label}-{month}", amount=amount, currency=currency,
                                 booking_date=f"2026-{month:02d}-{day:02d}", remittance_information=[label])

    def add_schedule(self, label, **overrides):
        defaults = {"label": label, "amount": "2000", "currency": "PLN", "due_day": 15,
                    "start_date": "2026-08-01", "remind_days_before": 5,
                    "destination_kind": "owner_inbox", "enabled": True, "expected_version": 0}
        return self.store.save_mortgage_schedule("owner", **(defaults | overrides))

    def test_forecast_and_recurring_share_opt_in_evidence_key_despite_masked_label(self):
        bank_label = "RATA KREDYTU NR TESTLN1234"
        self.add_hint(bank_label, amount="95", day=12)
        bank_reference, = self.store.mortgage_reference_candidates("owner")["candidates"]
        schedule = self.add_schedule("Synthetic mortgage", amount="100", due_day=10,
                                     match_references=[{key: bank_reference[key] for key in ("hash", "last4")}])
        self.store.set_mortgage_payment("owner", schedule_id=schedule["id"], month="2026-10", paid=True,
                                       expected_version=schedule["version"])

        legacy_hint, = self.store.recurring("owner")["hints"]
        legacy_audit, = self.store.forecast("owner", months="1")["deduplications"]
        self.assertNotIn("last_evidence_key", legacy_hint)
        self.assertNotIn("matched_evidence_key", legacy_audit)
        current_hint, = self.store.recurring("owner", include_report_dates=True)["hints"]
        current_audit, = self.store.forecast("owner", months="1", include_late_paid_links=True)["deduplications"]
        self.assertEqual(current_hint["label"], bank_label)
        self.assertEqual(current_audit["recurring_label"], "RATA KREDYTU NR ••••1234")
        self.assertRegex(current_hint["last_evidence_key"], r"^[0-9a-f]{64}$")
        self.assertEqual(current_audit["matched_evidence_key"], current_hint["last_evidence_key"])
        self.assertNotIn("TESTLN1234", json.dumps(current_audit))

    def test_own_named_unconnected_instalment_is_linkable_and_spend_is_counted_once(self):
        owner_name = "SYNTHETIC OWNER"
        unconnected = identity("XX00SYNTHETICLOAN000000003")
        self.identities("a", [identity("XX00SYNTHETICOWN000000001")])
        self.identities("b", [identity("XX00SYNTHETICSAV000000002")])
        series = (
            ("bank-one", "TESTLN0001", "Synthetic Bank Alpha", "241"),
            ("bank-two", "TESTLN0002", "Synthetic Bank Beta", "310"),
            ("own-loan", "TESTLN0003", owner_name, "179"),
        )
        for month in (9, 10, 11):
            day = f"2026-{month:02d}-05"
            for key, token, creditor, amount in series:
                reference = f"{key}-{month}"
                self.add_transaction("a", reference, amount=amount, booking_date=day,
                                     remittance_information=[f"RATA KREDYTU NR {token} Zlec na ra. synt"])
                metadata = {"creditor_name": creditor, "debtor_name": owner_name}
                if key == "own-loan":
                    metadata["creditor_accounts"] = [unconnected]
                self.metadata("a", reference, metadata)
            self.add_transaction("a", f"own-move-{month}", amount="40", booking_date=f"2026-{month:02d}-08",
                                 remittance_information=["Synthetic own-account move"])
            self.metadata("a", f"own-move-{month}", {"creditor_name": owner_name, "debtor_name": owner_name,
                                                     "creditor_accounts": [unconnected]})
            self.add_transaction("a", f"plain-pair-{month}", amount="25", booking_date=f"2026-{month:02d}-10",
                                 remittance_information=["Synthetic pocket transfer"])
            self.metadata("a", f"plain-pair-{month}", {
                "creditor_name": owner_name, "debtor_name": owner_name,
                "creditor_accounts": [identity("XX00SYNTHETICSAV000000002")],
            })
            self.add_transaction("b", f"plain-pair-credit-{month}", amount="25", credit_debit_indicator="CRDT",
                                 booking_date=f"2026-{month:02d}-10",
                                 remittance_information=["Synthetic pocket transfer"])
            self.metadata("b", f"plain-pair-credit-{month}", {"creditor_name": owner_name, "debtor_name": owner_name})
            self.add_transaction("a", f"paired-{month}", amount="80", booking_date=f"2026-{month:02d}-12",
                                 remittance_information=["RATA KREDYTU NR TESTODD0004 Zlec na ra. synt"])
            self.metadata("a", f"paired-{month}", {
                "creditor_name": owner_name, "debtor_name": owner_name,
                "creditor_accounts": [identity("XX00SYNTHETICSAV000000002")],
            })
            self.add_transaction("b", f"paired-credit-{month}", amount="80", credit_debit_indicator="CRDT",
                                 booking_date=f"2026-{month:02d}-12",
                                 remittance_information=["RATA KREDYTU NR TESTODD0004 Zlec na ra. synt"])
            self.metadata("b", f"paired-credit-{month}", {"creditor_name": owner_name, "debtor_name": owner_name})

        candidates = self.store.mortgage_reference_candidates("owner")["candidates"]
        self.assertCountEqual([item["last4"] for item in candidates], ["0001", "0002", "0003", "0004"])
        self.assertTrue(all("TESTLN" not in json.dumps(item) for item in candidates))
        own_candidate = next(item for item in candidates if item["last4"] == "0003")
        hints = {hint["label"]: hint for hint in self.store.recurring("owner")["hints"]}
        self.assertEqual(hints["RATA KREDYTU NR TESTLN0003 Zlec na ra. synt"]["label_source"], "description")
        self.assertIn("RATA KREDYTU NR TESTODD0004 Zlec na ra. synt", hints)
        self.assertNotIn("Synthetic own-account move", hints)
        self.assertNotIn("Synthetic pocket transfer", hints)
        self.assertEqual(self.output("own-loan-11")["effective"]["kind"], "expense")
        self.assertEqual(self.output("paired-11")["effective"]["kind"], "expense")
        self.assertEqual(self.output("paired-11")["transfer"]["status"], "suggested")
        self.assertEqual(self.output("plain-pair-11")["transfer"]["status"], "suggested")
        self.assertEqual(self.output("own-move-11")["effective"]["kind"], "expense")

        schedule = self.add_schedule("Synthetic own-account loan", amount="180", due_day=5,
                                     start_date="2026-09-01",
                                     match_references=[{key: own_candidate[key] for key in ("hash", "last4")}])
        mortgages = self.store.mortgages("owner", include_match_references=True, include_auto_paid_months=True)
        linked = next(row for row in mortgages["schedules"] if row["id"] == schedule["id"])
        self.assertEqual(linked["auto_paid_months"], ["2026-09", "2026-10", "2026-11"])

        for month in (9, 10, 11):
            self.decide(debit=("a", f"paired-{month}"), credit=("b", f"paired-credit-{month}"))
            self.decide(debit=("a", f"plain-pair-{month}"), credit=("b", f"plain-pair-credit-{month}"))
        self.assertEqual(self.output("paired-11")["effective"]["kind"], "transfer")
        self.assertEqual(self.output("plain-pair-11")["effective"]["kind"], "transfer")
        self.assertCountEqual(
            [item["last4"] for item in self.store.mortgage_reference_candidates("owner")["candidates"]],
            ["0001", "0002", "0003"],
        )
        self.assertNotIn("RATA KREDYTU NR TESTODD0004 Zlec na ra. synt",
                         {hint["label"] for hint in self.store.recurring("owner")["hints"]})
        cfg = json.dumps({"owner": {"income_category_ids": []}})
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            budget = self.store.monthly_budget("owner", period="2026-11", include_pass_through_evidence=True)
        totals = self.store.overview("owner", "2026-11")["currencies"][0]
        self.assertEqual(totals["expenses"], "770")
        self.assertEqual(totals["transfer_debits"], "105")
        self.assertEqual(sum_money([totals["expenses"], totals["transfer_debits"]]), totals["gross_debits"])
        self.assertEqual(budget["summary"]["spent"], "770")
        self.assertIsNone(budget["pass_through"])

    def test_instalment_hint_survives_insurance_titles_that_embed_its_account_digits(self):
        acct_a, acct_b, acct_c = ("11112222333344445555666677", "22223333444455556666777788",
                                  "33334444555566667777888899")
        tail = acct_c[-10:]
        amounts = {
            acct_a: ("5810.11", "5790.22", "5820.33", "5785.44", "5801.55", "5799.66", "5805.77"),
            acct_b: ("1410.11", "1390.22", "1420.33", "1385.44", "1401.55", "1399.66", "1405.77"),
            acct_c: ("2290.33", "2283.85", "2270.75", "2285.51", "2277.79", "2283.97", "2274.71"),
        }
        insurance = ("148.11", "151.22", "149.33", "152.44", "147.55", "150.66", "153.77")
        self.rule(value="RATA KREDYTU", field="description", kind="expense", priority=10)
        self.rule(value="BEZP KREDYT", field="description", kind="expense", priority=20)
        for index, month in enumerate(range(5, 12)):
            day = f"2026-{month:02d}-05"
            for acct, series in amounts.items():
                prefix = {acct_a: "a", acct_b: "b", acct_c: "c"}[acct]
                remittance = [f"RATA KREDYTU NR  {acct} Zlec na ra.  50/{acct}/000/00"]
                self.add_transaction("a", f"{prefix}-{month}", amount=series[index], booking_date=day,
                                     remittance_information=remittance)
            self.add_transaction("a", f"ins-{month}", amount=insurance[index], booking_date=day,
                                 remittance_information=[f"{tail}SKŁADKA Twój Bezp Kredyt SYNTHNAME 444455556666"])
        hints = {hint["label"]: hint for hint in self.store.recurring("owner")["hints"]}
        instalment_c = next(label for label in hints if acct_c in label)
        insurance = next(label for label in hints if "składka" in label.casefold() or "skladka" in label.casefold())
        self.assertEqual(hints[instalment_c]["label_source"], "description")
        self.assertEqual(hints[instalment_c]["occurrence_count"], 7)
        self.assertEqual(hints[instalment_c]["amount"], "2274.71")
        self.assertNotEqual(instalment_c, insurance)
        last4s = [item["last4"] for item in self.store.mortgage_reference_candidates("owner")["candidates"]]
        self.assertIn(acct_c[-4:], last4s)

    def test_cadence_regime_change_keeps_the_recent_instalment_hint_and_picker_last4(self):
        self.now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc).timestamp()
        account = "11112222333344445555666677"
        title = f"RATA KREDYTU NR  {account} Zlec na ra.  50/{account}/000/00"
        older_days = {(2025, 8): 18, (2026, 3): 25}
        year, month = 2025, 4
        for index in range(14):
            day = older_days.get((year, month), 15)
            self.add_transaction("a", f"old-{year}-{month:02d}", amount=f"{2500 + (index % 5) * 3.11:.2f}",
                                 booking_date=f"{year}-{month:02d}-{day:02d}", remittance_information=[title])
            month += 1
            if month == 13:
                year, month = year + 1, 1
        recent_amounts = ("2232.75", "2258.40", "2241.18", "2266.05", "2247.90", "2272.11", "2254.62")
        for month, amount in zip(range(6, 13), recent_amounts):
            self.add_transaction("a", f"new-{month}", amount=amount, booking_date=f"2026-{month:02d}-05",
                                 remittance_information=[title])
        self.add_transaction("a", "refund", amount="2250.00", credit_debit_indicator="CRDT",
                             booking_date="2026-09-20", remittance_information=[title])
        hints = self.store.recurring("owner")["hints"]
        recent = next(hint for hint in hints if hint["last_date"] == "2026-12-05")
        self.assertEqual(recent["label_source"], "description")
        self.assertIn(account, recent["label"])
        self.assertEqual((recent["occurrence_count"], recent["amount"], recent["first_date"]),
                         (7, "2254.62", "2026-06-05"))
        candidates = self.store.mortgage_reference_candidates("owner")["candidates"]
        self.assertIn(account[-4:], [item["last4"] for item in candidates])
        self.assertTrue(all(account not in json.dumps(item) for item in candidates))

        def january_items(result):
            return [(item["source"], item["expected_date"], item["amount"])
                    for item in result["months"][1]["items"]]

        fresh = self.store.forecast("owner", months="2")
        self.assertEqual(january_items(fresh), [("recurring", "2027-01-05", "2254.62")])
        stale_at = self.now - 8 * 86400
        with self.sessions.begin() as session:
            session.query(db.BudgetTransaction).filter_by(account_id=self.accounts["a"]).update(
                {"observed_at": stale_at})
            component = session.get(db.BudgetComponent, (self.accounts["a"], "transactions"))
            if component is not None:
                component.last_success = stale_at
        stale = self.store.forecast("owner", months="2")
        self.assertEqual(january_items(stale), [("recurring", "2027-01-05", "2254.62")])
        with self.sessions.begin() as session:
            session.query(db.BudgetTransaction).filter_by(account_id=self.accounts["a"]).update(
                {"observed_at": self.now})
            component = session.get(db.BudgetComponent, (self.accounts["a"], "transactions"))
            if component is not None:
                component.last_success = self.now

        bank_reference = next(item for item in candidates if item["last4"] == account[-4:])
        schedule = self.add_schedule("Synthetic instalment", amount="2254.62", due_day=10,
                                     start_date="2026-06-01",
                                     match_references=[{key: bank_reference[key] for key in ("hash", "last4")}])
        mortgages = self.store.mortgages("owner", include_match_references=True, include_auto_paid_months=True)
        linked = next(row for row in mortgages["schedules"] if row["id"] == schedule["id"])
        self.assertIn("2026-12", linked["auto_paid_months"])
        reminder = next(row for row in mortgages["reminders"] if row["schedule_id"] == schedule["id"])
        self.assertEqual((reminder["due_date"], reminder["status"], reminder["reminder_active"]),
                         ("2027-01-10", "upcoming", False))
        linked_forecast = self.store.forecast("owner", months="2")
        self.assertEqual(linked_forecast["months"][0]["items"], [])
        self.assertEqual(
            [(item["source"], item["schedule_id"], item["expected_date"])
             for item in linked_forecast["months"][1]["items"]],
            [("mortgage", schedule["id"], "2027-01-10")],
        )

    def test_cadence_regime_change_keeps_older_debits_as_schedule_match_evidence(self):
        self.now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc).timestamp()
        account = "11112222333344445555666677"
        title = f"RATA KREDYTU NR  {account} Zlec na ra.  50/{account}/000/00"
        older_days = {(2025, 8): 18, (2026, 3): 25}
        year, month = 2025, 4
        for index in range(14):
            day = older_days.get((year, month), 15)
            self.add_transaction("a", f"old-{year}-{month:02d}", amount=f"{2500 + (index % 5) * 3.11:.2f}",
                                 booking_date=f"{year}-{month:02d}-{day:02d}", remittance_information=[title])
            month += 1
            if month == 13:
                year, month = year + 1, 1
        recent_amounts = ("2232.75", "2258.40", "2241.18", "2266.05", "2247.90", "2272.11", "2254.62")
        for month, amount in zip(range(6, 13), recent_amounts):
            self.add_transaction("a", f"new-{month}", amount=amount, booking_date=f"2026-{month:02d}-05",
                                 remittance_information=[title])
        bank_reference = next(item for item in self.store.mortgage_reference_candidates("owner")["candidates"]
                              if item["last4"] == account[-4:])
        schedule = self.add_schedule("Synthetic instalment", amount="2254.62", due_day=10,
                                     start_date="2026-02-01",
                                     match_references=[{key: bank_reference[key] for key in ("hash", "last4")}])
        mortgages = self.store.mortgages("owner", include_match_references=True, include_auto_paid_months=True)
        linked = next(row for row in mortgages["schedules"] if row["id"] == schedule["id"])
        self.assertIn("2026-02", linked["auto_paid_months"])
        self.assertNotIn("2026-03", linked["auto_paid_months"])
        reminder = next(row for row in mortgages["reminders"] if row["schedule_id"] == schedule["id"])
        self.assertEqual((reminder["due_date"], reminder["status"]), ("2026-03-10", "overdue"))

    def test_isolated_march_debit_does_not_clear_the_overdue_mortgage_reminder(self):
        self.now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc).timestamp()
        account = "11112222333344445555666677"
        title = f"RATA KREDYTU NR  {account} Zlec na ra.  50/{account}/000/00"
        older_days = {(2025, 8): 18, (2026, 3): 25}
        year, month = 2025, 4
        for index in range(14):
            day = older_days.get((year, month), 15)
            self.add_transaction("a", f"old-{year}-{month:02d}", amount=f"{2500 + (index % 5) * 3.11:.2f}",
                                 booking_date=f"{year}-{month:02d}-{day:02d}", remittance_information=[title])
            month += 1
            if month == 13:
                year, month = year + 1, 1
        recent_amounts = ("2232.75", "2258.40", "2241.18", "2266.05", "2247.90", "2272.11", "2254.62")
        for month, amount in zip(range(6, 13), recent_amounts):
            self.add_transaction("a", f"new-{month}", amount=amount, booking_date=f"2026-{month:02d}-05",
                                 remittance_information=[title])
        self.add_transaction("a", "isolated-mar", amount="2250.00", booking_date="2026-03-05",
                             remittance_information=[title])
        bank_reference = next(item for item in self.store.mortgage_reference_candidates("owner")["candidates"]
                              if item["last4"] == account[-4:])
        schedule = self.add_schedule("Synthetic instalment", amount="2254.62", due_day=10,
                                     start_date="2026-02-01",
                                     match_references=[{key: bank_reference[key] for key in ("hash", "last4")}])
        mortgages = self.store.mortgages("owner", include_match_references=True, include_auto_paid_months=True)
        linked = next(row for row in mortgages["schedules"] if row["id"] == schedule["id"])
        self.assertIn("2026-02", linked["auto_paid_months"])
        self.assertNotIn("2026-03", linked["auto_paid_months"])
        reminder = next(row for row in mortgages["reminders"] if row["schedule_id"] == schedule["id"])
        self.assertEqual((reminder["due_date"], reminder["status"]), ("2026-03-10", "overdue"))

    def test_snapshot_recurring_omits_rule_excluded_bank_loan_series_that_forecast_still_dedups(self):
        schedule = self.add_schedule("Rata + ubezpieczenie", amount="100", due_day=15, start_date="2026-08-01")
        self.rule(value="RATA KREDYTU", kind="excluded")
        self.rule(value="BEZP KREDYT", kind="excluded")
        for month in (8, 9, 10):
            installment = f"installment-{month}"
            insurance = f"insurance-{month}"
            self.add_transaction("a", installment, amount="80", booking_date=f"2026-{month:02d}-15",
                                 remittance_information=["RATA KREDYTU NR TESTEX0001"])
            self.add_transaction("a", insurance, amount="20", booking_date=f"2026-{month:02d}-16",
                                 remittance_information=["SKŁADKA MIESIĘCZNA BEZP KREDYT TESTEX0001"])
            self.metadata("a", installment, {"creditor_name": "Synthetic Bank"})
            self.metadata("a", insurance, {"creditor_name": "Synthetic Bank"})
        self.assertEqual(self.output("installment-10")["effective"]["kind"], "excluded")
        self.assertEqual(self.output("insurance-10")["effective"]["kind"], "excluded")
        labels = [hint["label"] for hint in self.store.recurring("owner")["hints"]]
        self.assertFalse(any("RATA KREDYTU" in label or "BEZP KREDYT" in label for label in labels))
        self.assertEqual(self.store.mortgage_reference_candidates("owner")["candidates"], [])
        projected = self.store.forecast("owner", months="1")
        self.assertCountEqual(
            [(row["schedule_id"], row["recurring_label"]) for row in projected["deduplications"]],
            [(schedule["id"], "RATA KREDYTU NR ••••0001"),
             (schedule["id"], "SKŁADKA MIESIĘCZNA BEZP KREDYT ••••0001")],
        )
        self.assertEqual([row["source"] for row in projected["months"][0]["items"]], ["mortgage"])

    def test_instalment_hints_survive_heuristic_boundary_and_review_pairs(self):
        self.identities("c", [identity("XX00SYNTHETICSAV00000000C")])
        self.identities("d", [identity("XX00SYNTHETICSAV00000000D")])
        for month in (9, 10, 11):
            self.add_transaction("a", f"heuristic-{month}", amount="90", booking_date=f"2026-{month:02d}-05",
                                 remittance_information=["RATA KREDYTU NR TESTFP0005"])
            self.metadata("a", f"heuristic-{month}", {"creditor_name": "SYNTHETIC OWNER"})
            self.add_transaction("b", f"heuristic-credit-{month}", amount="90", credit_debit_indicator="CRDT",
                                 booking_date=f"2026-{month:02d}-06")
            self.add_transaction("a", f"boundary-{month}", amount="70", booking_date=f"2026-{month:02d}-08",
                                 remittance_information=["RATA KREDYTU NR TESTBD0006"])
            self.metadata("a", f"boundary-{month}", {
                "creditor_name": "SYNTHETIC OWNER",
                "creditor_accounts": [identity("XX00SYNTHETICSAV00000000C")],
            })
            self.add_transaction("c", f"boundary-credit-{month}", amount="70", credit_debit_indicator="CRDT",
                                 booking_date=f"2026-{month:02d}-08")
            self.add_transaction("a", f"review-{month}", amount="60", booking_date=f"2026-{month:02d}-12",
                                 remittance_information=["RATA KREDYTU NR TESTRV0007"])
            self.metadata("a", f"review-{month}", {
                "creditor_name": "SYNTHETIC OWNER",
                "creditor_accounts": [identity("XX00SYNTHETICSAV00000000D")],
            })
            self.add_transaction("d", f"review-credit-{month}", amount="60", credit_debit_indicator="CRDT",
                                 booking_date=f"2026-{month:02d}-12")

        heuristic = next(row for row in self.store.transfers("owner", "2026-11")["transfers"]
                         if row["debit"]["entry_reference"] == "heuristic-11")
        self.assertEqual((heuristic["source"], heuristic["status"]), ("heuristic", "suggested"))
        self.assertEqual(self.output("heuristic-11")["effective"]["kind"], "expense")
        self.assertCountEqual(
            [item["last4"] for item in self.store.mortgage_reference_candidates("owner")["candidates"]],
            ["0005", "0006", "0007"],
        )

        for month in (9, 10, 11):
            self.decide(debit=("a", f"boundary-{month}"), credit=("c", f"boundary-credit-{month}"))
            saved = self.decide(debit=("a", f"review-{month}"), credit=("d", f"review-credit-{month}"))
            with self.sessions.begin() as session:
                decision = session.get(db.BudgetTransferDecision, saved["id"])
                decision.status, decision.version, decision.updated_at = "review", decision.version + 1, self.now
        self.select_account("c", False)
        self.assertEqual(self.output("boundary-11")["transfer"]["status"], "boundary")
        self.assertEqual(self.output("boundary-11")["effective"]["kind"], "expense")
        self.assertEqual(self.output("review-11")["transfer"]["status"], "review")
        self.assertEqual(self.output("review-11")["effective"]["kind"], "expense")
        hints = {hint["label"] for hint in self.store.recurring("owner")["hints"]}
        self.assertIn("RATA KREDYTU NR TESTFP0005", hints)
        self.assertIn("RATA KREDYTU NR TESTBD0006", hints)
        self.assertIn("RATA KREDYTU NR TESTRV0007", hints)
        self.assertCountEqual(
            [item["last4"] for item in self.store.mortgage_reference_candidates("owner")["candidates"]],
            ["0005", "0006", "0007"],
        )

    def test_forecast_dedupes_three_variable_loans_with_separate_insurance_before_and_after_rules_disabled(self):
        expected_audits = []
        schedules = []
        category = self.store.create_category("owner", "Synthetic loan instalments")["id"]
        specific = self.rule(category=category, value="RATA KREDYTU NR", priority=10)
        broad = self.rule(value="RATA KREDYTU", priority=20)
        exclusion = self.rule(value="BEZP KREDYT", kind="excluded", priority=10)
        loan_specs = (
            ("Mieszkanie", "1000", 888, "100"),
            ("Druga nieruchomość", "1300", 1074, "200"),
            ("Samochód", "1650", 1311, "300"),
        )
        for index, (name, amount, installment, insurance) in enumerate(loan_specs, start=1):
            schedule = self.add_schedule(f"{name} – rata + ubezpieczenie", amount=amount, start_date="2025-03-01")
            schedules.append(schedule["id"])
            expected_audits.extend((
                (schedule["id"], f"RATA KREDYTU NR ••••{index:04d}", str(installment - 55)),
                (schedule["id"], f"SKŁADKA MIESIĘCZNA BEZP KREDYT ••••{index:04d}", insurance),
            ))
            for occurrence in range(20):
                year, month = divmod(2025 * 12 + 2 + occurrence, 12)
                # The last debit is outside the 5% window. The other observations put the median inside it.
                variation = -55 if occurrence == 19 else (occurrence % 5 - 2) * 9
                observed_amount = str(installment + variation)
                installment_key = f"installment-{index}-{occurrence}"
                insurance_key = f"insurance-{index}-{occurrence}"
                self.add_transaction("a", installment_key, amount=observed_amount,
                                     booking_date=f"{year:04d}-{month + 1:02d}-15",
                                     remittance_information=[f"RATA KREDYTU NR {91000000 + index}"])
                self.add_transaction("a", insurance_key, amount=insurance,
                                     booking_date=f"{year:04d}-{month + 1:02d}-16",
                                     remittance_information=[f"SKŁADKA MIESIĘCZNA BEZP KREDYT {92000000 + index}"])
                self.metadata("a", installment_key, {"creditor_name": "Synthetic Bank"})
                self.metadata("a", insurance_key, {"creditor_name": "Synthetic Bank"})

        self.add_hint("SKŁADKA MIESIĘCZNA BEZP KREDYT 93000004", account="foreign", amount="100", day=16)
        foreign = self.store.forecast("other", months="1")
        self.assertEqual([(row["source"], row["label"]) for row in foreign["months"][0]["items"]],
                         [("recurring", "SKŁADKA MIESIĘCZNA BEZP KREDYT ••••0004")])
        self.assertEqual(self.output("installment-1-19")["effective"],
                         {"kind": "expense", "category_id": category, "source": "rule", "rule_id": specific})
        self.assertEqual(self.output("insurance-1-19")["effective"]["kind"], "excluded")
        snapshot_labels = [hint["label"] for hint in self.store.recurring("owner")["hints"]]
        self.assertTrue(any("RATA KREDYTU" in label for label in snapshot_labels))
        self.assertFalse(any("BEZP KREDYT" in label for label in snapshot_labels))
        categorized = self.store.forecast("owner", months="2", include_schedule_links=True)
        with mock.patch.object(views, "_recurring_hints", side_effect=AssertionError("forecast loan cache missed")):
            self.assertEqual(self.store.forecast("owner", months="2", include_schedule_links=True), categorized)
        with self.sessions.begin() as session:
            for rule_id in (specific, broad, exclusion):
                session.get(db.BudgetRule, rule_id).enabled = False
        self.assertEqual(self.output("installment-1-19")["effective"],
                         {"kind": "expense", "category_id": None, "source": "default", "rule_id": None})
        self.assertEqual(self.output("insurance-1-19")["effective"]["kind"], "expense")
        uncategorized = self.store.forecast("owner", months="2", include_schedule_links=True)

        for projected in (categorized, uncategorized):
            api_contract.BudgetAnalyticsForecast.model_validate(projected)
            self.assertEqual(projected["summary"]["deduped_recurring_count"], 6)
            self.assertCountEqual([(row["schedule_id"], row["recurring_label"], row["amount"])
                                   for row in projected["deduplications"]], expected_audits)
            self.assertTrue(all(row["reason"] == f"covered by schedule {row['schedule_id']}"
                                for row in projected["deduplications"]))
            for month in projected["months"]:
                self.assertCountEqual([(row["source"], row["schedule_id"]) for row in month["items"]],
                                      [("mortgage", schedule_id) for schedule_id in schedules])
        for field in ("deduplications", "months", "totals"):
            self.assertEqual(categorized[field], uncategorized[field])

    def test_forecast_dedupes_a_loan_identified_by_creditor_with_or_without_exclusion_rule(self):
        schedule = self.add_schedule("Synthetic leasing", amount="100")
        rule = self.rule(field="counterparty_name", value="LEASING", kind="excluded")
        for month in (8, 9, 10):
            reference = f"lease-{month}"
            self.add_transaction("a", reference, amount="95", booking_date=f"2026-{month:02d}-15",
                                 remittance_information=["Synthetic monthly debit"])
            self.metadata("a", reference, {"creditor_name": "SYNTHETIC LEASING"})

        self.assertEqual(self.output("lease-10")["effective"]["rule_id"], rule)
        self.assertEqual(self.store.recurring("owner")["total_hints"], 0)
        with_rule = self.store.forecast("owner", months="1")
        with mock.patch.object(views, "_recurring_hints", side_effect=AssertionError("forecast revival cache missed")):
            self.assertEqual(self.store.forecast("owner", months="1"), with_rule)
        with self.sessions.begin() as session:
            session.get(db.BudgetRule, rule).enabled = False
        self.assertEqual(self.output("lease-10")["effective"]["kind"], "expense")
        self.assertEqual(self.store.recurring("owner")["total_hints"], 1)
        without_rule = self.store.forecast("owner", months="1")

        self.assertEqual(with_rule["months"], without_rule["months"])
        self.assertEqual(with_rule["deduplications"], without_rule["deduplications"])
        self.assertEqual([(row["schedule_id"], row["recurring_label"], row["match_type"])
                          for row in with_rule["deduplications"]], [(schedule["id"], "SYNTHETIC LEASING", "inferred")])
        self.assertEqual([row["source"] for row in with_rule["months"][0]["items"]], ["mortgage"])

    def test_unmatched_rule_excluded_loan_neither_projects_nor_blocks_a_baseline(self):
        category = self._power_category(tuple((month, "60") for month in range(5, 11)))
        self.rule(field="counterparty_name", value="LEASING", kind="excluded", category=category["id"])
        for month in (8, 9, 10):
            reference = f"synthetic-lease-{month}"
            self.add_transaction("a", reference, amount="95", booking_date=f"2026-{month:02d}-15",
                                 remittance_information=["Synthetic monthly debit"])
            self.metadata("a", reference, {"creditor_name": "SYNTHETIC LEASING"})
        self.assertEqual(self.output("synthetic-lease-10")["effective"]["kind"], "excluded")

        config = json.dumps({"owner": {"category_ids": [category["id"]], "history_months": 6}})
        with mock.patch.dict(os.environ, {forecast.FORECAST_CONFIG_ENV: config}):
            result = self.store.forecast("owner", months="1")
        self.assertEqual(result["summary"]["baseline_conflicts"], [])
        self.assertEqual(result["deduplications"], [])
        self.assertEqual([(item["source"], item["amount"]) for item in result["months"][0]["items"]],
                         [("category_baseline", "60")])

    def test_one_rule_excluded_row_keeps_the_rest_of_a_loan_series_projected(self):
        self.rule(field="description", value="SYNTHETIC SKIP", kind="excluded")
        for month in range(5, 11):
            reference = f"synthetic-lease-{month}"
            title = "Synthetic monthly debit SYNTHETIC SKIP" if month == 5 else "Synthetic monthly debit"
            self.add_transaction("a", reference, amount="95", booking_date=f"2026-{month:02d}-15",
                                 remittance_information=[title])
            self.metadata("a", reference, {"creditor_name": "SYNTHETIC LEASING"})
        self.assertEqual(self.output("synthetic-lease-5")["effective"]["kind"], "excluded")
        self.assertEqual(self.output("synthetic-lease-6")["effective"]["kind"], "expense")

        result = self.store.forecast("owner", months="1")
        self.assertEqual(result["deduplications"], [])
        self.assertEqual([(item["source"], item["amount"]) for item in result["months"][0]["items"]],
                         [("recurring", "95")])

    def test_repeated_forecast_does_not_rescan_transactions_without_loan_rows(self):
        self.add_hint("Synthetic plan", amount="15")
        evaluate = forecast.evaluate_forecast

        def evaluate_without_lock(**params):
            self.assertFalse(views._read_lock.locked())
            return evaluate(**params)

        with mock.patch.object(forecast, "evaluate_forecast", side_effect=evaluate_without_lock):
            first = self.store.forecast("owner", months="1")
        with mock.patch.object(views, "_loan_remittance_preference", side_effect=AssertionError("loan scan repeated")):
            self.assertEqual(self.store.forecast("owner", months="1"), first)
        self.assertEqual(first["totals"][0]["total"], "15")

    def test_policy_renewal_retains_all_evidence_and_forecasts_only_the_latest_premium(self):
        for month in range(5, 11):
            amount, title = ("145.58", "Składka") if month <= 7 else ("143.40", "Odnowienie ubezpieczenia")
            self.add_transaction("a", f"premium-{month}", amount=amount, booking_date=f"2026-{month:02d}-10",
                                 remittance_information=[f"{title} 812345678"])

        recurring = self.store.recurring("owner")
        api_contract.BudgetAnalyticsRecurring.model_validate(recurring)
        self.assertEqual(recurring["total_hints"], 1)
        (hint,) = recurring["hints"]
        self.assertEqual((hint["amount"], hint["occurrence_count"], hint["first_date"], hint["last_date"]),
                         ("143.4", 6, "2026-05-10", "2026-10-10"))
        self.assertEqual([item["entry_reference"] for item in hint["evidence"]],
                         [f"premium-{month}" for month in range(5, 11)])
        ledger = self.store.transactions("owner", "2026")["transactions"]
        self.assertEqual({row["entry_reference"]: row["amount"] for row in ledger},
                         {f"premium-{month}": "145.58" if month <= 7 else "143.40" for month in range(5, 11)})

        projected = self.store.forecast("owner", months="2")
        api_contract.BudgetAnalyticsForecast.model_validate(projected)
        self.assertEqual([[(item["amount"], item["expected_date"]) for item in month["items"]]
                          for month in projected["months"]],
                         [[("143.4", "2026-11-10")], [("143.4", "2026-12-10")]])
        self.assertEqual(projected["totals"],
                         [{"currency": "PLN", "total": "286.8", "scheduled_total": "0", "estimated_total": "286.8"}])

    def test_foreign_one_off_with_policy_reference_preserves_the_amount_and_lapse(self):
        self.now = datetime(2026, 10, 22, tzinfo=timezone.utc).timestamp()
        for month in range(7, 10):
            self.add_transaction("a", f"premium-{month}", amount="145.58", booking_date=f"2026-{month:02d}-10",
                                 remittance_information=["Synthetic insurance POL-123456"])
        self.add_transaction("a", "foreign", amount="143.40", booking_date="2026-10-10",
                             remittance_information=["One-off reimbursement POL-123456"])

        projected = self.store.forecast("owner", months="1")
        self.assertEqual([(item["label"], item["amount"], item["expected_date"])
                          for item in projected["months"][0]["items"]],
                         [("Synthetic insurance ••••3456", "145.58", "2026-10-10")])

        self.now = datetime(2026, 11, 22, tzinfo=timezone.utc).timestamp()
        self.add_transaction("a", "fresh", amount="5", booking_date="2026-11-20",
                             remittance_information=["Unrelated purchase"])
        projected = self.store.forecast("owner", months="1")
        self.assertEqual(projected["months"][0]["items"], [])
        self.assertEqual(projected["summary"]["lapsed_recurring_count"], 1)

    def test_forecast_reuses_untruncated_projection_and_reads_one_sqlite_snapshot(self):
        self.add_hint("Synthetic plan A")
        self.add_hint("Synthetic plan B")
        with mock.patch.object(views, "MAX_RECURRING_HINTS", 1):
            recurring = self.store.recurring("owner")
        self.assertEqual((recurring["total_hints"], len(recurring["hints"]), recurring["truncated"]), (2, 1, True))
        statements = []

        def capture(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement.split()[0].upper())

        def read_clock():
            self.assertIn("BEGIN", statements)
            self.assertTrue(views._read_lock.locked())
            return self.now

        self.store.clock = mock.Mock(side_effect=read_clock)
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            with mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("projection cache missed")), \
                 mock.patch.object(views, "_recurring_hints", side_effect=AssertionError("recurring cache missed")):
                result = self.store.forecast("owner")
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)

        self.store.clock.assert_called_once_with()
        self.assertEqual(statements.count("BEGIN"), 1)
        self.assertEqual(set(statements), {"BEGIN", "SELECT"})
        self.assertEqual(result["snapshot_digest"], recurring["snapshot_digest"])
        self.assertEqual((result["evaluation_date"], result["evaluation_timezone"], result["horizon_months"]),
                         ("2026-11-22", "UTC", 3))
        self.assertEqual([row["month"] for row in result["months"]], ["2026-11", "2026-12", "2027-01"])
        self.assertEqual([item["label"] for item in result["months"][0]["items"]],
                         ["Synthetic plan A", "Synthetic plan B"])
        api_contract.BudgetAnalyticsForecast.model_validate(result)

    def test_forecast_currency_scopes_money_and_warnings_but_keeps_owner_versions(self):
        scheduled = self.add_schedule("Synthetic PLN mortgage")
        disabled = self.add_schedule("Synthetic inactive PLN mortgage", enabled=False)
        self.add_schedule("Synthetic EUR mortgage", currency="EUR", start_date="2026-11-01", amount="810")
        self.add_hint("Synthetic matching mortgage", amount="2000")
        self.add_hint("Synthetic lapsed subscription", amount="20", day=7)
        self.add_hint("Synthetic stale subscription", account="b", amount="30", day=7)
        self.add_hint("Synthetic EUR subscription", amount="9.99", currency="EUR", day=27)
        self.select_account("d", False)
        with self.sessions.begin() as session:
            session.query(db.BudgetTransaction).filter_by(account_id=self.accounts["b"]).update(
                {"observed_at": self.now - 8 * 86400})
        category = self.store.create_category("owner", "Synthetic limits")
        self.store.save_spending_limit("owner", category_id=category["id"], currency="EUR", monthly_limit="5000",
                                       warning_percent=80, enabled=True, expected_version=0)

        unfiltered = self.store.forecast("owner")
        eur_only = self.store.forecast("owner", months="1", currency="EUR")
        self.assertEqual(unfiltered["summary"], {
            "selected_accounts": 3, "excluded_accounts": 1, "stale_accounts": 2,
            "overdue_mortgage_schedule_count": 1, "lapsed_recurring_count": 1,
            "deduped_recurring_count": 1, "stale_recurring_count": 1, "baseline_conflicts": [],
        })
        self.assertEqual(eur_only["summary"], {
            "selected_accounts": 3, "excluded_accounts": 1, "stale_accounts": 2,
            "overdue_mortgage_schedule_count": 0, "lapsed_recurring_count": 0,
            "deduped_recurring_count": 0, "stale_recurring_count": 0, "baseline_conflicts": [],
        })
        for field in ("stale_account_ids", "stale_account_ids_truncated", "ledger_as_of", "freshness_stale",
                      "snapshot_digest", "schedules_version"):
            self.assertEqual(unfiltered[field], eur_only[field], field)
        self.assertEqual(eur_only["schedules_version"], self.store.mortgages("owner")["schedules_version"])
        self.assertEqual(unfiltered["deduplications"], [{"schedule_id": scheduled["id"],
            "schedule_label": scheduled["label"], "recurring_label": "Synthetic matching mortgage", "amount": "2000",
            "currency": "PLN", "matched_due_date": "2026-10-15", "last_observed_date": "2026-10-15",
            "day_distance": 0, "account_stale": False}])
        self.assertEqual(eur_only["deduplications"], [])
        self.assertEqual([item["currency"] for item in eur_only["months"][0]["items"]], ["EUR", "EUR"])
        self.assertEqual(eur_only["totals"], [{"currency": "EUR", "total": "819.99",
                                             "scheduled_total": "810", "estimated_total": "9.99"}])
        self.assertEqual(eur_only["months"][0]["currencies"], eur_only["totals"])

        self.store.set_mortgage_payment("owner", schedule_id=disabled["id"], month="2027-01", paid=True,
                                       expected_version=disabled["version"])
        after = self.store.forecast("owner", months="1", currency="EUR")
        self.assertNotEqual(after["schedules_version"], eur_only["schedules_version"])
        self.assertEqual(after, eur_only | {"schedules_version": after["schedules_version"]})

    def test_forecast_account_timestamps_use_only_selected_certain_tx_and_transaction_components(self):
        self.select_account("d", False)
        for account, reference in (("a", "older"), ("b", "latest"), ("c", "stale"), ("c", "uncertain"),
                                   ("d", "excluded"), ("foreign", "foreign")):
            self.add_transaction(account, reference)
        with self.sessions.begin() as session:
            for account, reference, age in (("a", "older", 10), ("b", "latest", 6), ("c", "stale", 8),
                                            ("c", "uncertain", -1), ("d", "excluded", -1), ("foreign", "foreign", -1)):
                transaction = session.get(db.BudgetTransaction, (self.accounts[account], reference))
                transaction.observed_at = self.now - age * 86400
                transaction.uncertain = reference == "uncertain"
            for account, operation, age in (("a", "transactions", 7), ("b", "transactions", 8), ("c", "balances", -1)):
                component = session.get(db.BudgetComponent, (self.accounts[account], operation))
                component.last_success = self.now - age * 86400
        result = self.store.forecast("owner")
        self.assertEqual(result["ledger_as_of"], "2026-11-16")
        self.assertEqual(result["stale_account_ids"], [self.accounts["c"]])
        self.assertTrue(result["freshness_stale"])
        with self.sessions.begin() as session:
            component = session.get(db.BudgetComponent, (self.accounts["a"], "transactions"))
            component.last_success = self.now + 86400
        after = self.store.forecast("owner")
        self.assertEqual(after["ledger_as_of"], after["evaluation_date"])
        self.assertEqual(after["stale_account_ids"], result["stale_account_ids"])
        self.assertEqual(after["snapshot_digest"], result["snapshot_digest"])

    def test_forecast_orphan_paid_mark_returns_stored_data_error(self):
        with self.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            try:
                connection.execute(db.BudgetMortgagePayment.__table__.insert(), {
                    "schedule_id": "absent", "month": "2026-11", "owner": "owner", "marked_at": self.now,
                })
                connection.commit()
            finally:
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        self.assert_invalid(lambda: self.store.forecast("owner"), code="budget_analytics_data_error", status=500)
        self.assert_invalid(lambda: self.store.forecast("owner", months="13"))

    def test_forecast_malformed_component_timestamp_returns_stored_data_error(self):
        self.add_transaction("a", "valid-observation")
        with self.sessions.begin() as session:
            session.execute(text("UPDATE budget_components SET last_success = 'bad timestamp' "
                                 "WHERE account_id = :account_id AND operation = 'transactions'"),
                            {"account_id": self.accounts["a"]})
        self.assert_invalid(lambda: self.store.forecast("owner"), code="budget_analytics_data_error", status=500)

    def _power_category(self, amounts, *, currency="PLN", prefix="power", category=None):
        if category is None:
            category = self.store.create_category("owner", f"Synthetic {prefix}")
        for month, amount in amounts:
            reference = f"{prefix}-{month}"
            self.add_transaction("a", reference, amount=amount, currency=currency,
                                 booking_date=f"2026-{month:02d}-04",
                                 remittance_information=[f"Synthetic {prefix} {month}"])
            self.annotation(account="a", reference=reference, category_id=category["id"], kind="expense")
        return category

    def test_forecast_category_baseline_is_added_from_one_snapshot(self):
        category = self._power_category(tuple((month, str(amount)) for month, amount in
                                              zip(range(5, 11), (10, 20, 30, 40, 50, 60))))
        config = json.dumps({"owner": {"category_ids": [category["id"]], "history_months": 6, "estimator": "median"}})
        statements = []

        def capture(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement.split()[0].upper())

        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            with mock.patch.dict(os.environ, {forecast.FORECAST_CONFIG_ENV: config}):
                result = self.store.forecast("owner", months="1")
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)
        self.assertEqual(statements.count("BEGIN"), 1)
        self.assertEqual(set(statements), {"BEGIN", "SELECT"})
        api_contract.BudgetAnalyticsForecast.model_validate(result)
        item = result["months"][0]["items"][0]
        self.assertEqual(item["source"], "category_baseline")
        self.assertEqual(item["amount"], "35")
        self.assertEqual(item["confidence"], "estimated")
        self.assertIsNone(item["schedule_id"])
        self.assertEqual(item["label"], "Synthetic power")
        self.assertFalse(item["account_stale"])
        self.assertEqual(result["deduplications"], [])
        self.assertEqual(result["summary"]["deduped_recurring_count"], 0)
        with self.sessions.begin() as session:
            session.query(db.BudgetTransaction).filter_by(account_id=self.accounts["a"]).update(
                {"observed_at": self.now - 60 * 86400})
            component = session.get(db.BudgetComponent, (self.accounts["a"], "transactions"))
            if component is not None:
                component.last_success = self.now - 60 * 86400
        with mock.patch.dict(os.environ, {forecast.FORECAST_CONFIG_ENV: config}):
            stale = self.store.forecast("owner", months="1")
        self.assertTrue(stale["months"][0]["items"][0]["account_stale"])

    def test_forecast_category_baseline_conflict_and_estimator_and_series_cap(self):
        category = self._power_category(tuple((month, str(amount)) for month, amount in
                                              zip(range(5, 11), (10, 20, 30, 40, 50, 60))))
        self._power_category(tuple((month, "8") for month in range(5, 11)), currency="EUR", prefix="euro",
                             category=category)
        bad = json.dumps({"owner": {"category_ids": [category["id"]], "estimator": ["median"]}})
        with mock.patch.dict(os.environ, {forecast.FORECAST_CONFIG_ENV: bad}):
            with self.assertRaises(BudgetConfigError) as unavailable:
                self.store.forecast("owner")
        self.assertEqual(type(unavailable.exception), BudgetConfigError)
        self.assertEqual(getattr(unavailable.exception, "code", "budget_unavailable"), "budget_unavailable")

        ready = json.dumps({"owner": {"category_ids": [category["id"]], "history_months": 6}})
        with mock.patch.dict(os.environ, {forecast.FORECAST_CONFIG_ENV: ready}), \
             mock.patch.object(forecast, "MAX_BASELINE_SERIES", 1):
            self.assert_invalid(lambda: self.store.forecast("owner", months="1"),
                                code="budget_analytics_limit", status=413)
            scoped = self.store.forecast("owner", months="1", currency="EUR")
        self.assertEqual([item["source"] for item in scoped["months"][0]["items"]], ["category_baseline"])
        self.assertEqual(scoped["months"][0]["items"][0]["currency"], "EUR")

        rent = self._power_category(tuple((month, "7") for month in range(5, 11)), prefix="rent")
        self.add_schedule("Synthetic power mortgage", amount="10", due_day=4, start_date="2026-01-01")
        mixed = json.dumps({"owner": {"category_ids": [category["id"], rent["id"]], "history_months": 6}})
        with mock.patch.dict(os.environ, {forecast.FORECAST_CONFIG_ENV: mixed}):
            degraded = self.store.forecast("owner", months="1")
        api_contract.BudgetAnalyticsForecast.model_validate(degraded)
        baselines = [item for item in degraded["months"][0]["items"] if item["source"] == "category_baseline"]
        self.assertEqual([item["label"] for item in baselines], ["Synthetic rent"])
        self.assertEqual(degraded["summary"]["baseline_conflicts"],
                         [{"category_id": category["id"], "reason": "mortgage"}])
        self.assertNotIn("amount", degraded["summary"]["baseline_conflicts"][0])
        self.assertTrue(any(item["source"] == "mortgage" for item in degraded["months"][0]["items"]))
        alone = json.dumps({"owner": {"category_ids": [category["id"]], "history_months": 6}})
        with mock.patch.dict(os.environ, {forecast.FORECAST_CONFIG_ENV: alone}):
            skipped = self.store.forecast("owner", months="1", currency="EUR")
        self.assertEqual(skipped["months"][0]["items"], [])
        self.assertEqual(skipped["summary"]["baseline_conflicts"],
                         [{"category_id": category["id"], "reason": "mortgage"}])


class MovedLoanTests(ProjectionCase):
    """A loan of 900 on the 14th, linked by its reference. Account a paid it from August to October."""

    LOAN, INSURANCE = "RATA KREDYTU NR TESTLN0001", "SKLADKA BEZP KREDYT NR TESTLN0002"

    def setUp(self):
        super().setUp()
        views.clear_projection_cache()
        self.addCleanup(views.clear_projection_cache)
        with self.sessions.begin() as session:
            for name in "cd":
                session.get(db.BudgetAccount, self.accounts[name]).enabled = False
        for month in ("2026-08", "2026-09", "2026-10"):
            self.pay("a", month)

    def pay(self, account, month, *, title=LOAN, amount="900"):
        self.add_transaction(account, f"{title}-{month}", amount=amount, booking_date=f"{month}-14",
                             transaction_date=f"{month}-14", remittance_information=[title])

    def link(self):
        """One schedule for everything that account a has paid so far."""
        candidates = self.store.mortgage_reference_candidates("owner")["candidates"]
        self.store.save_mortgage_schedule(
            "owner", label="Synthetic home loan", amount="900", currency="PLN", due_day=14, start_date="2026-08-01",
            remind_days_before=5, destination_kind="owner_inbox", enabled=True, expected_version=0,
            match_references=[{key: item[key] for key in ("hash", "last4")} for item in candidates])

    def assert_paid(self, *months, due, read_a=None):
        """On the 20th of the last month every view knows these months as paid and expects only the next instalment."""
        today = f"{months[-1]}-20"
        self.now = datetime.fromisoformat(f"{today}T12:00:00+00:00").timestamp()
        read = {"a": read_a or today, "b": today}
        with self.sessions.begin() as session:
            for name, day in read.items():
                session.merge(db.BudgetComponent(
                    account_id=self.accounts[name], operation="transactions",
                    last_success=datetime.fromisoformat(f"{day}T11:00:00+00:00").timestamp()))
        views.clear_projection_cache()
        with self.subTest(today=today):
            mortgages = self.store.mortgages("owner", include_auto_paid_months=True)
            self.assertEqual(mortgages["schedules"][0]["auto_paid_months"], list(months))
            self.assertEqual([(item["due_date"], item["status"]) for item in mortgages["reminders"]],
                             [(due, "upcoming")])
            loan, = self.store.loans("owner")["loans"]
            self.assertEqual((loan["auto_paid_months"], loan["next_due_date"]), (list(months), due))
            self.assertEqual(self.store.inbox("owner")["items"], [])
            expected = [("mortgage", due, "900")]
            projected = self.store.forecast("owner", months="2")
            self.assertEqual([(item["source"], item["expected_date"], item["amount"])
                              for month in projected["months"] for item in month["items"]], expected)
            cashflow = self.store.cashflow_projection("owner", currency="PLN", horizon_days=30)
            self.assertEqual([(event["source"], day["date"], event["amount"])
                              for day in cashflow["days"] for event in day["events"]], expected)

    def test_a_loan_that_moves_to_another_account_stays_paid(self):
        self.link()
        months = ["2026-08", "2026-09", "2026-10"]
        self.assert_paid(*months, due="2026-11-14")
        # The third payment gives account b a series of its own.
        for month, due in (("2026-11", "2026-12-14"), ("2026-12", "2027-01-14"), ("2027-01", "2027-02-14"),
                           ("2027-02", "2027-03-14")):
            self.pay("b", month)
            months.append(month)
            self.assert_paid(*months, due=due)

    def test_a_loan_that_moves_from_an_account_nobody_reads_any_more_stays_paid(self):
        self.link()
        months = ["2026-08", "2026-09", "2026-10"]
        for month, due in (("2026-11", "2026-12-14"), ("2026-12", "2027-01-14"), ("2027-01", "2027-02-14")):
            self.pay("b", month)
            months.append(month)
            self.assert_paid(*months, due=due, read_a="2026-10-20")

    def test_one_instalment_from_another_account_does_not_make_a_loan_overdue(self):
        self.link()
        self.pay("b", "2026-11")
        self.assert_paid("2026-08", "2026-09", "2026-10", "2026-11", due="2026-12-14")
        for month in ("2026-12", "2027-01", "2027-02"):
            self.pay("a", month)
        self.assert_paid("2026-08", "2026-09", "2026-10", "2026-11", "2026-12", "2027-01", "2027-02", due="2027-03-14")

    def test_the_instalment_or_its_insurance_can_move_alone(self):
        for month in ("2026-08", "2026-09", "2026-10"):
            self.pay("a", month, title=self.INSURANCE, amount="50")
        self.link()
        months = ["2026-08", "2026-09", "2026-10"]
        for month, due in (("2026-11", "2026-12-14"), ("2026-12", "2027-01-14"), ("2027-01", "2027-02-14")):
            self.pay("b", month)
            self.pay("a", month, title=self.INSURANCE, amount="50")
            months.append(month)
            self.assert_paid(*months, due=due)
        # Now the insurance follows, and the instalment goes back.
        self.pay("a", "2027-02")
        self.pay("b", "2027-02", title=self.INSURANCE, amount="50")
        self.assert_paid(*months, "2027-02", due="2027-03-14")

    def test_another_title_on_the_new_account_is_known_from_its_third_payment(self):
        self.link()
        for month in ("2026-11", "2026-12", "2027-01"):
            self.pay("b", month, title="SPLATA KREDYTU NR TESTLN0001")
        self.assert_paid("2026-08", "2026-09", "2026-10", "2026-11", "2026-12", "2027-01", due="2027-02-14")


class MonthlyBudgetProjectionTests(ProjectionCase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc).timestamp()

    def test_pass_through_projects_mortgage_debit_keys_from_the_filtered_recurring_page(self):
        salary, rent, mortgage, insurance = [self.store.create_category("owner", name)["id"] for name in (
            "Synthetic salary", "Synthetic rent", "Synthetic mortgage", "Synthetic insurance",
        )]
        settings = {"income_category_ids": [salary],
                    "pass_through": {"rent_category_id": rent, "mortgage_category_id": mortgage}}
        cfg = json.dumps({"owner": settings})
        for month in (9, 10, 11):
            day = f"2026-{month:02d}-10"
            for name, description, currency, category in (
                ("alpha", f"Payment Ref {month}", "PLN", mortgage),
                ("beta", "Beta synthetic policy", "PLN", insurance),
                ("zeta", "Zeta synthetic policy", "PLN", mortgage),
                ("eur", "Euro synthetic policy", "EUR", mortgage),
            ):
                ref = f"{name}-{month}"
                self.add_transaction("a", ref, amount="200", booking_date=day, currency=currency,
                                     remittance_information=[description])
                self.annotation(account="a", reference=ref, category_id=category, kind="expense")
        self.add_transaction("a", "rent-11", amount="400", booking_date="2026-11-12", credit_debit_indicator="CRDT")
        self.annotation(account="a", reference="rent-11", category_id=rent, kind="income")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            legacy = self.store.monthly_budget("owner")
            self.assertNotIn("mortgage_debit_keys", legacy["pass_through"])
            before = self.store.monthly_budget("owner", include_pass_through_evidence=True)
            self.assertEqual(len(before["pass_through"]["mortgage_debit_keys"]), 1)
            for month in (9, 10, 11):
                ref = f"alpha-{month}"
                fingerprint = self.fingerprint("a", ref)
                with self.sessions.begin() as session:
                    session.add(db.BudgetReceipt(
                        id=f"invoice-{ref}", owner="owner", raw_shop_name="Alpha synthetic policy", status="confirmed",
                        source_kind="attachment", document_kind="invoice", receipt_date=f"2026-{month:02d}-10",
                        total_amount="200", currency="PLN", payment_method="card", linked_account_id=self.accounts["a"],
                        linked_entry_ref=ref, linked_fingerprint=fingerprint, linked_evidence="{}", version=1,
                        created_at=self.now, updated_at=self.now,
                    ))
            current = self.store.monthly_budget("owner", include_pass_through_evidence=True)
            recurring = self.store.recurring("owner", currency="PLN", include_report_dates=True)["hints"]
            self.assertEqual([hint["label"] for hint in recurring],
                             ["Alpha synthetic policy", "Beta synthetic policy", "Zeta synthetic policy"])
            alpha, _, zeta = recurring
            expected = sorted([alpha["last_evidence_key"], zeta["last_evidence_key"]])
            self.assertEqual(current, {
                **legacy, "pass_through": {**legacy["pass_through"], "mortgage_debit_keys": expected},
            })
            charts = self.store.monthly_budget_charts("owner", include_pass_through_evidence=True)
            self.assertEqual(charts["budget"], current)
            with mock.patch.object(views, "MAX_RECURRING_HINTS", 1):
                capped = self.store.monthly_budget("owner", include_pass_through_evidence=True)
            self.assertEqual(capped["pass_through"]["mortgage_debit_keys"], [alpha["last_evidence_key"]])

        for raw in ("", json.dumps({"owner": {"income_category_ids": [salary]}})):
            with self.subTest(configured=bool(raw)), mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: raw}):
                with mock.patch.object(views, "_sync_receipt_merchants", side_effect=AssertionError("receipts queried")):
                    budget = self.store.monthly_budget("owner", include_pass_through_evidence=True)
                self.assertIsNone(budget["pass_through"])

    def test_mcp_ceiling_projects_recurring_and_forecast_without_receipt_merchants(self):
        """Review r1 #1: a connector call (ceiling budget.view) never sees receipt merchant labels, even
        after the enriched projection is cached, and its cache never leaks back into enriched reads."""
        for month in (8, 9, 10, 11):
            ref = f"alpha-{month}"
            self.add_transaction("a", ref, amount="200", booking_date=f"2026-{month:02d}-10", currency="PLN",
                                 remittance_information=[f"Payment Ref {month}"])
            with self.sessions.begin() as session:
                session.add(db.BudgetReceipt(
                    id=f"invoice-{ref}", owner="owner", raw_shop_name="Alpha synthetic policy", status="confirmed",
                    source_kind="attachment", document_kind="invoice", receipt_date=f"2026-{month:02d}-10",
                    total_amount="200", currency="PLN", payment_method="card", linked_account_id=self.accounts["a"],
                    linked_entry_ref=ref, linked_fingerprint=self.fingerprint("a", ref), linked_evidence="{}",
                    version=1, created_at=self.now, updated_at=self.now,
                ))
        connector = ingress_credential.IngressCredential(username="owner", generation=None,
                                                         mcp_ceiling=frozenset({"budget.view"}))

        def reads():
            return (json.dumps(self.store.recurring("owner", currency="PLN")),
                    json.dumps(self.store.forecast("owner", months="2", currency="PLN")))

        enriched = reads()
        self.assertTrue(all("Alpha synthetic policy" in text for text in enriched), enriched)
        with mock.patch.object(views.ingress_credential, "bound_credential", return_value=connector):
            self.assertFalse(views.receipts_in_ceiling())
            with mock.patch.object(views.device_token, "receipts_enabled", return_value=True):
                self.assertFalse(views._can_view_receipt_links(None, "owner"))  # no linked receipts either
            plain = reads()
            self.assertEqual(reads(), plain)
        self.assertFalse(any("Alpha synthetic policy" in text for text in plain), plain)
        # only the receipt merchant bridged the varying bank descriptions into one series
        self.assertEqual((json.loads(enriched[0])["total_hints"], json.loads(plain[0])["total_hints"]), (1, 0))
        self.assertEqual(reads(), enriched)
        with mock.patch.object(views.ingress_credential, "bound_credential",
                               return_value=replace(connector, mcp_ceiling=frozenset({"budget.view",
                                                                                      "budget.receipts.match"}))):
            self.assertEqual(reads(), enriched)

    def test_expected_rent_pass_through_is_opt_in_for_current_month(self):
        rent, mortgage = [self.store.create_category("owner", name)["id"] for name in (
            "Synthetic rent", "Synthetic mortgage",
        )]
        cfg = json.dumps({"owner": {"income_category_ids": [], "pass_through": {
            "rent_category_id": rent, "mortgage_category_id": mortgage,
        }}})
        self.add_transaction("a", "oct-rent", amount="2000", booking_date="2026-10-15",
                             credit_debit_indicator="CRDT")
        self.annotation(account="a", reference="oct-rent", category_id=rent, kind="income")
        self.add_transaction("a", "nov-mort", amount="2000", booking_date="2026-11-05", transaction_date="2026-11-05")
        self.annotation(account="a", reference="nov-mort", category_id=mortgage, kind="expense")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            legacy = self.store.monthly_budget("owner")
            current = self.store.monthly_budget("owner", include_expected_rent_pass_through=True)
            charts = self.store.monthly_budget_charts("owner", include_expected_rent_pass_through=True)
        self.assertNotIn("expected_rent", legacy["pass_through"])
        self.assertEqual(legacy["pass_through"]["uncovered_mortgage"], "2000")
        self.assertEqual(current["pass_through"]["expected_rent"], "2000")
        self.assertEqual(current["pass_through"]["uncovered_mortgage"], "0")
        self.assertEqual(current["expected_income"]["items"][0]["category_id"], rent)
        self.assertEqual(charts["budget"], current)
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(current)

    def test_monthly_budget_reuses_projection_cache_and_reads_one_sqlite_snapshot(self):
        salary = self.store.create_category("owner", "Wynagrodzenie")
        food = self.store.create_category("owner", "Zakupy")
        self.add_transaction("a", "sal-nov", amount="10000", credit_debit_indicator="CRDT", booking_date="2026-11-01")
        self.annotation(account="a", reference="sal-nov", category_id=salary["id"], kind="income")
        self.add_transaction("a", "exp-nov", amount="200", booking_date="2026-11-05", transaction_date="2026-11-05")
        self.annotation(account="a", reference="exp-nov", category_id=food["id"], kind="expense")
        cfg = json.dumps({"owner": {"income_category_ids": [salary["id"]]}})

        self.store.overview("owner", "2026-11")
        statements = []

        def capture(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement.split()[0].upper())

        def read_clock():
            self.assertIn("BEGIN", statements)
            self.assertTrue(views._read_lock.locked())
            return self.now

        self.store.clock = mock.Mock(side_effect=read_clock)
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}), \
                 mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("projection cache missed")):
                result = self.store.monthly_budget("owner")
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)

        self.store.clock.assert_called_once_with()
        self.assertEqual(statements.count("BEGIN"), 1)
        self.assertEqual(set(statements), {"BEGIN", "SELECT"})
        self.assertEqual(result["summary"], {"start_budget": "10000", "spent": "200", "remaining": "9800"})
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(result)

    def test_monthly_budget_income_window_from_owner_config(self):
        salary = self.store.create_category("owner", "Wynagrodzenie")
        self.add_transaction("a", "sal-oct", amount="5000", credit_debit_indicator="CRDT", booking_date="2026-10-30")
        self.annotation(account="a", reference="sal-oct", category_id=salary["id"], kind="income")
        self.add_transaction("a", "sal-nov", amount="5500", credit_debit_indicator="CRDT", booking_date="2026-11-26")
        self.annotation(account="a", reference="sal-nov", category_id=salary["id"], kind="income")
        self.now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc).timestamp()
        cfg = json.dumps({"owner": {"income_category_ids": [salary["id"]], "income_window_start_day": 20}})

        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            result = self.store.monthly_budget("owner")

        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(result)
        self.assertEqual(result["configuration"], {
            "status": "ready", "source": "bootstrap",
            "income_window": {"start": "2026-10-20", "end": "2026-11-19", "start_day": 20},
        })
        self.assertEqual(result["summary"]["start_budget"], "5000")

    def test_monthly_budget_purchase_is_usable_before_account_kind_confirmation(self):
        self.add_transaction("a", "card-purchase", amount="125.25", booking_date="2026-11-10",
                             transaction_date="2026-11-10")
        with self.sessions.begin() as session:
            account = session.get(db.BudgetAccount, self.accounts["a"])
            account.kind, account.kind_confirmed_at = "credit_card", None
        cfg = json.dumps({"owner": {"income_category_ids": []}})
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            unconfirmed = self.store.monthly_budget("owner")
            with self.sessions.begin() as session:
                session.get(db.BudgetAccount, self.accounts["a"]).kind_confirmed_at = self.now
            confirmed = self.store.monthly_budget("owner")

        self.assertEqual(unconfirmed["summary"]["spent"], "125.25")
        self.assertEqual(confirmed["summary"], unconfirmed["summary"])
        self.assertEqual((unconfirmed["coverage"]["pending_transfer_rows"], unconfirmed["coverage"]["provisional"]),
                         (0, False))
        self.assertEqual((confirmed["coverage"]["pending_transfer_rows"], confirmed["coverage"]["provisional"]),
                         (0, False))

    def test_ledger_as_of_offline_imports_empty_live_sync_and_stale_counts(self):
        # Empty/unresolved-only offline import leaves ledger_as_of None and all 4 selected accounts stale.
        with self.sessions.begin() as session:
            batch = db.BudgetImportBatch(
                id="b-empty", fingerprint="fp-empty", account_id=self.accounts["a"],
                fetched_at=self.now - 100, imported_at=self.now, report_json="{}",
            )
            session.add(batch)
            session.flush()
            session.add(db.BudgetImportUnresolved(batch_id="b-empty", ordinal=0, reason="non_canonical", payload_json="{}"))
        empty_res = self.store.monthly_budget("owner")
        self.assertIsNone(empty_res["coverage"]["ledger_as_of"])
        self.assertEqual(empty_res["coverage"]["stale_selected_accounts"], 4)

        # Usable offline row sets observed_at = fetched_at even when imported_at happened later.
        fetched_at = self.now - 3600
        with self.sessions.begin() as session:
            session.add(db.BudgetImportBatch(
                id="b-usable", fingerprint="fp-usable", account_id=self.accounts["a"],
                fetched_at=fetched_at, imported_at=self.now, report_json="{}",
            ))
            session.add(db.BudgetTransaction(
                account_id=self.accounts["a"], entry_reference="off-usable",
                payload_json=json.dumps({"amount": "12", "currency": "PLN", "credit_debit_indicator": "DBIT",
                                         "status": "BOOK", "booking_date": "2026-11-15", "value_date": None,
                                         "transaction_date": None, "remittance_information": ["Offline"]}),
                observed_at=fetched_at, source="offline_import", uncertain=False, api_observed_at=None,
            ))
        offline_res = self.store.monthly_budget("owner", period="2026-01", currency="EUR")
        self.assertEqual(offline_res["coverage"]["ledger_as_of"], fetched_at)
        self.assertEqual(offline_res["coverage"]["stale_selected_accounts"], 3)

        # Empty successful live fetch on account b sets component.last_success -> updates ledger_as_of and stale count.
        with self.sessions.begin() as session:
            comp = session.get(db.BudgetComponent, (self.accounts["b"], "transactions"))
            comp.last_success = self.now - 60
        live_empty = self.store.monthly_budget("owner")
        self.assertEqual(live_empty["coverage"]["ledger_as_of"], self.now - 60)
        self.assertEqual(live_empty["coverage"]["stale_selected_accounts"], 2)

    def test_closed_card_keeps_its_history_but_is_never_stale_and_owes_nothing(self):
        card = self.accounts["a"]
        open_card = self.accounts["b"]
        salary = self.store.create_category("owner", "Synthetic salary")["id"]
        config = mock.patch.dict(os.environ, {
            month_budget.MONTH_CONFIG_ENV: json.dumps({"owner": {"income_category_ids": [salary]}})})
        config.start()
        self.addCleanup(config.stop)
        self.add_transaction("a", "card-purchase", amount="40", booking_date="2026-11-10")
        with self.sessions.begin() as session:
            session.get(db.BudgetTransaction, (card, "card-purchase")).observed_at = self.now - 30 * 86400
            account = session.get(db.BudgetAccount, card)
            account.kind, account.kind_confirmed_at = "credit_card", self.now
            account.balances_json = json.dumps([{"name": "Avail", "balance_type": "ITAV", "reference_date": None,
                                                 "balance_amount": {"amount": "100", "currency": "PLN"}}])
            session.get(db.BudgetComponent, (card, "balances")).last_success = self.now
            session.get(db.BudgetComponent, (card, "transactions")).suspended = True
        self.store.set_account_credit_limit("owner", card, {"amount": "500", "currency": "PLN"}, actor="owner")
        before_overview = self.store.overview("owner", "2026-11")
        self.assertIn(card, [item["account_id"] for item in before_overview["scope"]["freshness"]])
        opened, forecast = self.store.monthly_budget("owner"), self.store.forecast("owner", months="1")
        self.assertEqual(opened["card_debt"]["amount"], "400")
        self.store.set_account_closed("owner", card, True, actor="owner")
        after_overview = self.store.overview("owner", "2026-11")
        self.assertNotIn(card, [item["account_id"] for item in after_overview["scope"]["freshness"]])
        self.assertFalse(any(item["transactions"]["suspended"] for item in after_overview["scope"]["freshness"]))
        self.assertEqual(after_overview["currencies"], before_overview["currencies"])
        closed, later = self.store.monthly_budget("owner"), self.store.forecast("owner", months="1")
        self.assertEqual(closed["card_debt"]["accounts"], [])
        self.assertEqual(closed["card_debt"]["status"], "unavailable")
        self.assertEqual(closed["coverage"]["stale_selected_accounts"],
                         opened["coverage"]["stale_selected_accounts"] - 1)
        self.assertEqual(later["summary"]["selected_accounts"], forecast["summary"]["selected_accounts"] - 1)
        for field in ("summary", "category_spend"):
            self.assertEqual(closed[field], opened[field])
        self.assertGreater(float(closed["summary"]["spent"]), 0)

        # Open confirmed card alongside the closed card (without transaction timestamps) keeps card_debt available
        # in both monthly_budget and monthly_budget_charts.
        with self.sessions.begin() as session:
            second = session.get(db.BudgetAccount, open_card)
            second.kind, second.kind_confirmed_at = "credit_card", self.now
            second.balances_json = json.dumps([{"name": "Avail", "balance_type": "ITAV", "reference_date": "2026-11-22",
                                                "balance_amount": {"amount": "750", "currency": "PLN"}}])
            session.get(db.BudgetComponent, (open_card, "balances")).last_success = self.now
        self.store.set_account_credit_limit("owner", open_card, {"amount": "1000", "currency": "PLN"}, actor="owner")
        both_month = self.store.monthly_budget("owner")
        both_charts = self.store.monthly_budget_charts("owner", history="6")
        for payload in (both_month, both_charts["budget"]):
            self.assertEqual((payload["card_debt"]["status"], payload["card_debt"]["amount"]), ("available", "250"))
            self.assertEqual([item["account_id"] for item in payload["card_debt"]["accounts"]], [open_card])

    def test_closed_account_import_does_not_mask_stale_open_accounts_in_mortgages_and_inbox(self):
        self.store.save_mortgage_schedule(
            "owner", label="Synthetic mortgage", amount="2000", currency="PLN", due_day=10,
            start_date="2026-11-01", remind_days_before=5, destination_kind="owner_inbox",
            enabled=True, expected_version=0,
        )
        self.add_transaction("a", "recent-closed", amount="15", booking_date="2026-11-20")
        self.add_transaction("b", "old-open", amount="25", booking_date="2026-11-01")
        with self.sessions.begin() as session:
            session.get(db.BudgetTransaction, (self.accounts["a"], "recent-closed")).observed_at = self.now - 60
            session.get(db.BudgetTransaction, (self.accounts["b"], "old-open")).observed_at = self.now - 10 * 86400
        self.assertFalse(self.store.mortgages("owner")["reminders"][0]["freshness_stale"])
        before_inbox = next(item for item in self.store.inbox("owner")["items"] if item["kind"] == "mortgage_due")
        self.assertFalse(before_inbox["params"]["freshness_stale"])

        self.store.set_account_closed("owner", self.accounts["a"], True, actor="owner")
        mortgages = self.store.mortgages("owner")
        self.assertEqual(mortgages["ledger_as_of"], "2026-11-12")
        self.assertTrue(mortgages["reminders"][0]["freshness_stale"])
        after_inbox = next(item for item in self.store.inbox("owner")["items"] if item["kind"] == "mortgage_due")
        self.assertTrue(after_inbox["params"]["freshness_stale"])

    def test_all_selected_accounts_closed_reports_last_read_day_without_stale_warning(self):
        self.store.save_mortgage_schedule(
            "owner", label="Synthetic mortgage", amount="2000", currency="PLN", due_day=10,
            start_date="2026-11-01", remind_days_before=5, destination_kind="owner_inbox",
            enabled=True, expected_version=0,
        )
        read_ts = self.now - 30 * 86400
        expected_day = datetime.fromtimestamp(read_ts, timezone.utc).date().isoformat()
        self.add_transaction("a", "closed-history", amount="45", booking_date="2026-10-20")
        with self.sessions.begin() as session:
            session.get(db.BudgetTransaction, (self.accounts["a"], "closed-history")).observed_at = read_ts
        for key in ("a", "b", "c", "d"):
            self.store.set_account_closed("owner", self.accounts[key], True, actor="owner")

        forecast = self.store.forecast("owner", months="1")
        loans = self.store.loans("owner", months="1")
        mortgages = self.store.mortgages("owner")
        inbox_item = next(item for item in self.store.inbox("owner")["items"] if item["kind"] == "mortgage_due")
        self.assertEqual((forecast["ledger_as_of"], forecast["freshness_stale"]), (expected_day, False))
        self.assertEqual((loans["ledger_as_of"], loans["freshness_stale"]), (expected_day, False))
        self.assertEqual((mortgages["ledger_as_of"], mortgages["reminders"][0]["freshness_stale"]),
                         (expected_day, False))
        self.assertFalse(inbox_item["params"]["freshness_stale"])

        # Reopening an unread account restores the stale warning instead of masking it with closed accounts.
        self.store.set_account_closed("owner", self.accounts["b"], False, actor="owner")
        self.assertEqual((self.store.forecast("owner", months="1")["ledger_as_of"],
                          self.store.forecast("owner", months="1")["freshness_stale"]), (None, True))
        self.assertEqual((self.store.loans("owner", months="1")["ledger_as_of"],
                          self.store.loans("owner", months="1")["freshness_stale"]), (None, True))
        self.assertEqual((self.store.mortgages("owner")["ledger_as_of"],
                          self.store.mortgages("owner")["reminders"][0]["freshness_stale"]), (None, True))
        reopened_inbox = next(item for item in self.store.inbox("owner")["items"] if item["kind"] == "mortgage_due")
        self.assertTrue(reopened_inbox["params"]["freshness_stale"])

        # If all selected accounts are closed and nothing was ever read, the stale warning remains.
        self.store.set_account_closed("owner", self.accounts["b"], True, actor="owner")
        with self.sessions.begin() as session:
            session.delete(session.get(db.BudgetTransaction, (self.accounts["a"], "closed-history")))
        self.assertEqual((self.store.forecast("owner", months="1")["ledger_as_of"],
                          self.store.forecast("owner", months="1")["freshness_stale"]), (None, True))
        self.assertEqual((self.store.loans("owner", months="1")["ledger_as_of"],
                          self.store.loans("owner", months="1")["freshness_stale"]), (None, True))
        self.assertEqual((self.store.mortgages("owner")["ledger_as_of"],
                          self.store.mortgages("owner")["reminders"][0]["freshness_stale"]), (None, True))
        unread_inbox = next(item for item in self.store.inbox("owner")["items"] if item["kind"] == "mortgage_due")
        self.assertTrue(unread_inbox["params"]["freshness_stale"])

    def test_end_to_end_rules_passthrough_moved_salary_category_rename_and_error_mappings(self):
        salary = self.store.create_category("owner", "Wynagrodzenie")
        zus = self.store.create_category("owner", "Świadczenia ZUS")
        rent = self.store.create_category("owner", "Najem")
        mortgage = self.store.create_category("owner", "Kredyt")
        groceries = self.store.create_category("owner", "Spożywcze")
        # Previous month salary on account a; current month moved to account b with changed amount!
        self.add_transaction("a", "sal-oct", amount="8000", credit_debit_indicator="CRDT", booking_date="2026-10-10")
        self.annotation(account="a", reference="sal-oct", category_id=salary["id"], kind="income")
        self.metadata("a", "sal-oct", {"debtor_name": "Pracodawca SA"})
        self.add_transaction("b", "sal-nov", amount="8500", credit_debit_indicator="CRDT", booking_date="2026-11-10")
        self.annotation(account="b", reference="sal-nov", category_id=salary["id"], kind="income")
        self.metadata("b", "sal-nov", {"debtor_name": "Pracodawca SA"})
        # ZUS last month (still expected on day 28).
        self.add_transaction("a", "zus-oct", amount="800", credit_debit_indicator="CRDT", booking_date="2026-10-28")
        self.annotation(account="a", reference="zus-oct", category_id=zus["id"], kind="income")
        self.metadata("a", "zus-oct", {"debtor_name": "ZUS"})
        # Mortgage + late rent + krypto excluded + stale excluded manual annotation + category rename/archive.
        self.add_transaction("a", "mort", amount="2500", booking_date="2026-11-05", transaction_date="2026-11-05")
        self.annotation(account="a", reference="mort", category_id=mortgage["id"], kind="expense")
        self.add_transaction("a", "rent", amount="2000", credit_debit_indicator="CRDT", booking_date="2026-11-20")
        self.annotation(account="a", reference="rent", category_id=rent["id"], kind="income")
        self.add_transaction("a", "krypto", amount="400", booking_date="2026-11-07", transaction_date="2026-11-07")
        self.annotation(account="a", reference="krypto", kind="excluded")
        self.add_transaction("a", "groc", amount="150", booking_date="2026-11-08", transaction_date="2026-11-08")
        self.annotation(account="a", reference="groc", category_id=groceries["id"], kind="excluded")
        self.change_transaction("a", "groc", amount="160")  # Stale manual excluded -> falls back to default and warns!
        self.add_transaction("a", "groc-2", amount="40", booking_date="2026-11-09", transaction_date="2026-11-09")
        self.annotation(account="a", reference="groc-2", category_id=groceries["id"], kind="expense")
        self.store.update_category("owner", groceries["id"], name="Jedzenie", archived=True, expected_version=1)
        self.store.save_spending_limit("owner", category_id=mortgage["id"], currency="PLN",
                                       monthly_limit="600", warning_percent=80, enabled=True, expected_version=0)

        cfg = json.dumps({
            "owner": {
                "income_category_ids": [salary["id"], zus["id"]],
                "pass_through": {"rent_category_id": rent["id"], "mortgage_category_id": mortgage["id"]},
            },
        })
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            res = self.store.monthly_budget("owner")
            api_contract.BudgetAnalyticsMonthlyBudget.model_validate(res)
            self.assertEqual(res["summary"], {"start_budget": "8500", "spent": "700", "remaining": "7800"})
            self.assertEqual(res["pass_through"]["uncovered_mortgage"], "500")
            self.assertEqual(res["expected_income"], {
                "status": "estimated", "total": "800",
                "items": [{"category_id": zus["id"], "amount": "800", "expected_date": "2026-11-28", "source": "previous_month"}],
            })
            self.assertEqual(res["coverage"]["pending_transfer_rows"], 1)
            self.assertTrue(res["coverage"]["provisional"])
            by_cat = {row["category_id"]: row for row in res["category_spend"]}
            self.assertEqual((by_cat[groceries["id"]]["name"], by_cat[groceries["id"]]["archived"],
                              by_cat[groceries["id"]]["net_spending"]), ("Jedzenie", True, "40"))
            self.assertEqual(by_cat[None]["net_spending"], "160")
            self.assertEqual(by_cat[mortgage["id"]]["limit"]["status"], "approaching")

            # Future period returns 400 even before projection.
            self.assert_invalid(lambda: self.store.monthly_budget("owner", period="2026-12"))

            # Aggregate bound violation returns 413.
            with mock.patch.object(month_budget, "MAX_AGGREGATE_CHARS", 2):
                self.assert_invalid(lambda: self.store.monthly_budget("owner"), code="budget_analytics_limit", status=413)

            # Corrupt limit amount -> 500 budget_analytics_data_error.
            with self.sessions.begin() as session:
                session.execute(text("UPDATE budget_category_limits SET monthly_limit = 'bad'"))
            self.assert_invalid(lambda: self.store.monthly_budget("owner"), code="budget_analytics_data_error", status=500)

            with self.sessions.begin() as session:
                session.execute(text("UPDATE budget_category_limits SET monthly_limit = '600'"))
                session.execute(text("UPDATE budget_components SET last_success = 'bad timestamp' "
                                     "WHERE account_id = :account_id AND operation = 'transactions'"),
                                {"account_id": self.accounts["a"]})
            self.assert_invalid(lambda: self.store.monthly_budget("owner"), code="budget_analytics_data_error", status=500)

            with mock.patch.object(self.store, "clock", return_value=float("nan")):
                self.assert_invalid(lambda: self.store.monthly_budget("owner"),
                                    code="budget_analytics_unavailable", status=503)

        # Foreign category in HESTIA_BUDGET_MONTH_CONFIG -> BudgetConfigError (503 budget_unavailable).
        foreign = self.store.create_category("other", "Foreign")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: json.dumps({"owner": {"income_category_ids": [foreign["id"]]}})}):
            with self.assertRaises(BudgetConfigError):
                self.store.monthly_budget("owner")

    def test_monthly_budget_card_exposure_conventions_cache_and_corrupt_errors(self):
        salary = self.store.create_category("owner", "Wynagrodzenie")
        cfg = json.dumps({"owner": {"income_category_ids": [salary["id"]]}})
        self.store.overview("owner", "2026-11")
        with self.sessions.begin() as session:
            acct_a = session.get(db.BudgetAccount, self.accounts["a"])
            acct_a.kind, acct_a.kind_confirmed_at = "credit_card", self.now
            acct_a.balances_json = json.dumps([
                {"name": "Limit", "balance_type": "ITBD", "balance_amount": {"amount": "10000", "currency": "PLN"}, "reference_date": None},
                {"name": "Avail", "balance_type": "ITAV", "balance_amount": {"amount": "9900", "currency": "PLN"}, "reference_date": None},
            ])
            acct_b = session.get(db.BudgetAccount, self.accounts["b"])
            acct_b.kind, acct_b.kind_confirmed_at = "credit_card", self.now
            acct_b.balances_json = json.dumps([
                {"name": "Booked", "balance_type": "ITBD", "balance_amount": {"amount": "450", "currency": "PLN"}, "reference_date": None},
                {"name": "Avail", "balance_type": "ITAV", "balance_amount": {"amount": "4200", "currency": "PLN"}, "reference_date": None},
            ])
            for account_id, stamp in (
                (self.accounts["a"], datetime(2026, 11, 21, 10, 0, tzinfo=timezone.utc).timestamp()),
                (self.accounts["b"], datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc).timestamp()),
            ):
                comp = session.get(db.BudgetComponent, (account_id, "balances"))
                if comp is None:
                    session.add(db.BudgetComponent(account_id=account_id, operation="balances", last_success=stamp))
                else:
                    comp.last_success = stamp
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            partial = self.store.monthly_budget("owner")
            self.assertEqual(partial["card_exposure"], {"status": "unavailable", "amount": None, "as_of_date": None})
            self.assertEqual(partial["card_debt"]["status"], "partial")
            self.assertIsNone(partial["card_debt"]["amount"])
            self.store.set_account_credit_limit("owner", self.accounts["a"], {"amount": "10000", "currency": "PLN"}, actor="owner")
            self.store.set_account_credit_limit("owner", self.accounts["b"], {"amount": "5000", "currency": "PLN"}, actor="owner")
            # At self.now (2026-11-22 12:00), a is 26h old and b is 50h old -> stale (>=86400) -> partial with debt sum & old date.
            stale = self.store.monthly_budget("owner")
            api_contract.BudgetAnalyticsMonthlyBudget.model_validate(stale)
            self.assertEqual(stale["card_debt"]["status"], "partial")
            self.assertEqual(stale["card_debt"]["amount"], "900")
            self.assertEqual(stale["card_debt"]["as_of_date"], "2026-11-20")
            # Refresh component timestamps within 86400s -> available!
            with self.sessions.begin() as session:
                session.get(db.BudgetComponent, (self.accounts["a"], "balances")).last_success = self.now - 3600
                session.get(db.BudgetComponent, (self.accounts["b"], "balances")).last_success = self.now - 7200
            full = self.store.monthly_budget("owner")
            api_contract.BudgetAnalyticsMonthlyBudget.model_validate(full)
            self.assertEqual(full["card_debt"]["status"], "available")
            self.assertEqual(full["card_debt"]["amount"], "900")
            self.assertEqual(full["card_debt"]["currency"], "PLN")
            self.assertEqual(full["card_debt"]["as_of_date"], "2026-11-22")
            self.assertEqual(len(full["card_debt"]["accounts"]), 2)
            # Updating balances_json works even without changing transactions (projection cache hit).
            with self.sessions.begin() as session:
                session.get(db.BudgetAccount, self.accounts["a"]).balances_json = json.dumps([
                    {"name": "Avail", "balance_type": "ITAV", "balance_amount": {"amount": "9800", "currency": "PLN"}, "reference_date": None},
                ])
            updated = self.store.monthly_budget("owner")
            self.assertEqual(updated["card_debt"]["amount"], "1000")
            # Corrupted balances_json or corrupted AppMeta credit limit -> 500 budget_analytics_data_error.
            for bad_balances in ("{bad-json", json.dumps({"not": "a-list"})):
                with self.sessions.begin() as session:
                    session.get(db.BudgetAccount, self.accounts["a"]).balances_json = bad_balances
                self.assert_invalid(lambda: self.store.monthly_budget("owner"), code="budget_analytics_data_error", status=500)
            with self.sessions.begin() as session:
                session.get(db.BudgetAccount, self.accounts["a"]).balances_json = "[]"
                session.get(db.AppMeta, f"budget_account_credit_limit:{self.accounts['a']}").value = json.dumps({"amount": "0", "currency": "PLN"})
            self.assert_invalid(lambda: self.store.monthly_budget("owner"), code="budget_analytics_data_error", status=500)

    def test_monthly_budget_charts_single_snapshot_cache_identity_and_income_window(self):
        salary = self.store.create_category("owner", "Wynagrodzenie")
        rent = self.store.create_category("owner", "Najem")
        mortgage = self.store.create_category("owner", "Kredyt")
        food = self.store.create_category("owner", "Zakupy")
        self.add_transaction("a", "sal-oct-late", amount="5000", credit_debit_indicator="CRDT", booking_date="2026-10-28")
        self.annotation(account="a", reference="sal-oct-late", category_id=salary["id"], kind="income")
        self.add_transaction("a", "sal-nov-late", amount="5500", credit_debit_indicator="CRDT", booking_date="2026-11-26")
        self.annotation(account="a", reference="sal-nov-late", category_id=salary["id"], kind="income")
        self.add_transaction("a", "mort-nov", amount="2200", booking_date="2026-11-05", transaction_date="2026-11-05")
        self.annotation(account="a", reference="mort-nov", category_id=mortgage["id"], kind="expense")
        self.add_transaction("a", "rent-nov", amount="1800", credit_debit_indicator="CRDT", booking_date="2026-11-20")
        self.annotation(account="a", reference="rent-nov", category_id=rent["id"], kind="income")
        self.add_transaction("a", "food-nov", amount="120.5", booking_date="2026-11-10", transaction_date="2026-11-10")
        self.annotation(account="a", reference="food-nov", category_id=food["id"], kind="expense")
        self.add_transaction("a", "food-sep", amount="90", booking_date="2026-09-08", transaction_date="2026-09-08")
        self.annotation(account="a", reference="food-sep", category_id=food["id"], kind="expense")
        self.now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc).timestamp()

        cfg = json.dumps({
            "owner": {
                "income_category_ids": [salary["id"]],
                "income_window_start_day": 20,
                "pass_through": {"rent_category_id": rent["id"], "mortgage_category_id": mortgage["id"]},
            },
        })
        self.store.overview("owner", "2026-11")
        statements = []

        def capture(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement.split()[0].upper())

        def read_clock():
            self.assertIn("BEGIN", statements)
            self.assertTrue(views._read_lock.locked())
            return self.now

        self.store.clock = mock.Mock(side_effect=read_clock)
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}), \
                 mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("projection cache missed")):
                charts = self.store.monthly_budget_charts("owner", history="12")
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)

        self.store.clock.assert_called_once_with()
        self.assertEqual(statements.count("BEGIN"), 1)
        self.assertEqual(set(statements), {"BEGIN", "SELECT"})
        api_contract.BudgetAnalyticsMonthlyBudgetCharts.model_validate(charts)

        budget = charts["budget"]
        series = charts["series"]
        self.assertEqual(budget["summary"], {"start_budget": "5000", "spent": "520.5", "remaining": "4479.5"})
        self.assertEqual(len(series["daily"]), 28)
        self.assertEqual(series["daily"][-1]["cumulative_spent"], "520.5")
        self.assertEqual(len(series["months"]), 12)
        nov_bucket = series["months"][-1]
        self.assertEqual(nov_bucket["period"], "2026-11")
        self.assertEqual(nov_bucket["start_budget"], "5000")
        self.assertEqual(nov_bucket["spent"], "520.5")
        self.assertEqual(month_budget.core.sum_money(c["net_spending"] for c in nov_bucket["categories"]), "520.5")
        self.assertEqual(series["months"][-3]["period"], "2026-09")
        self.assertEqual(series["months"][-3]["spent"], "90")
        self.assert_invalid(lambda: self.store.monthly_budget_charts("owner", history="3"))

    def test_monthly_budget_equals_charts_budget_on_same_snapshot_and_clock(self):
        salary = self.store.create_category("owner", "Wynagrodzenie")
        rent = self.store.create_category("owner", "Najem")
        mortgage = self.store.create_category("owner", "Kredyt")
        food = self.store.create_category("owner", "Zakupy")
        self.add_transaction("a", "sal-prior", amount="5000", credit_debit_indicator="CRDT", booking_date="2026-09-26")
        self.annotation(account="a", reference="sal-prior", category_id=salary["id"], kind="income")
        self.metadata("a", "sal-prior", {"debtor_name": "Pracodawca"})
        self.add_transaction("a", "sal-curr", amount="5200", credit_debit_indicator="CRDT", booking_date="2026-10-26")
        self.annotation(account="a", reference="sal-curr", category_id=salary["id"], kind="income")
        self.metadata("a", "sal-curr", {"debtor_name": "Pracodawca"})
        self.add_transaction("a", "mort-nov", amount="2100", booking_date="2026-11-05", transaction_date="2026-11-05")
        self.annotation(account="a", reference="mort-nov", category_id=mortgage["id"], kind="expense")
        self.add_transaction("a", "rent-nov", amount="1800", credit_debit_indicator="CRDT", booking_date="2026-11-15")
        self.annotation(account="a", reference="rent-nov", category_id=rent["id"], kind="income")
        self.add_transaction("a", "food-nov", amount="75", booking_date="2026-11-10", transaction_date="2026-11-10")
        self.annotation(account="a", reference="food-nov", category_id=food["id"], kind="expense")
        self.store.save_spending_limit("owner", category_id=food["id"], currency="PLN",
                                       monthly_limit="500", warning_percent=80, enabled=True, expected_version=0)

        self.store.clock = mock.Mock(return_value=self.now)
        unconfigured_budget = self.store.monthly_budget("owner")
        unconfigured_charts = self.store.monthly_budget_charts("owner", history="12")
        self.assertEqual(unconfigured_charts["budget"], unconfigured_budget)
        self.assertIsNone(unconfigured_charts["series"])

        cfg = json.dumps({
            "owner": {
                "income_category_ids": [salary["id"]],
                "income_window_start_day": 20,
                "pass_through": {"rent_category_id": rent["id"], "mortgage_category_id": mortgage["id"]},
            },
        })
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            single = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
            charts = self.store.monthly_budget_charts("owner", period="2026-11", currency="PLN", history="12")
        self.assertEqual(charts["budget"], single)
        self.assertEqual(charts["series"]["daily"][-1]["cumulative_spent"], single["summary"]["spent"])


class SpendingLimitsProjectionTests(ProjectionCase):
    def test_monthly_evaluation_limits_version_cache_independence_currency_and_archived(self):
        food = self.store.create_category("owner", "Food")
        old = self.store.create_category("owner", "Archived Cat")
        self.add_transaction("a", "f1", amount="85.50", currency="PLN", booking_date="2026-11-05")
        self.add_transaction("a", "f2", amount="5.50", currency="PLN", credit_debit_indicator="CRDT",
                             booking_date="2026-11-06")
        self.add_transaction("a", "e1", amount="60", currency="EUR", booking_date="2026-11-07")
        self.annotation(account="a", reference="f1", category_id=food["id"], kind="expense")
        self.annotation(account="a", reference="f2", category_id=food["id"], kind="refund")
        self.annotation(account="a", reference="e1", category_id=food["id"], kind="expense")

        lim_pln = self.store.save_spending_limit("owner", category_id=food["id"], currency="PLN",
                                                 monthly_limit="100", warning_percent=80, enabled=True, expected_version=0)
        self.store.save_spending_limit("owner", category_id=food["id"], currency="EUR",
                                       monthly_limit="50", warning_percent=80, enabled=False, expected_version=0)
        self.store.save_spending_limit("owner", category_id=old["id"], currency="PLN",
                                       monthly_limit="200", warning_percent=80, enabled=True, expected_version=0)
        # Archiving category leaves enabled limit active and visible with archived=True even at 0 spend.
        self.store.update_category("owner", old["id"], name="Archived Cat", archived=True, expected_version=1)

        first = self.store.spending_limits("owner", "2026-11")
        api_contract.BudgetAnalyticsSpendingLimits.model_validate(first)
        self.assertEqual((len(first["limits"]), len(first["statuses"])), (3, 2))
        by_cat = {row["category_id"]: row for row in first["statuses"]}
        self.assertEqual((by_cat[food["id"]]["net_spending"], by_cat[food["id"]]["remaining"],
                          by_cat[food["id"]]["status"], by_cat[food["id"]]["archived"], by_cat[food["id"]]["name"]),
                         ("80", "20", "approaching", False, "Food"))
        self.assertEqual((by_cat[old["id"]]["net_spending"], by_cat[old["id"]]["status"],
                          by_cat[old["id"]]["archived"], by_cat[old["id"]]["name"]),
                         ("0", "within", True, "Archived Cat"))

        # Currency filter filters limits & statuses while preserving owner-wide limits_version.
        eur_only = self.store.spending_limits("owner", "2026-11", currency="EUR")
        self.assertEqual((len(eur_only["limits"]), eur_only["statuses"], eur_only["limits_version"]),
                         (1, [], first["limits_version"]))

        # Updating a limit changes limits_version without changing snapshot_digest or recomputing projection.
        self.store.save_spending_limit("owner", category_id=food["id"], currency="PLN",
                                       monthly_limit="75", warning_percent=80, enabled=True,
                                       expected_version=lim_pln["version"])
        with mock.patch.object(views, "projection_snapshot", side_effect=AssertionError("projection cache should hold")):
            second = self.store.spending_limits("owner", "2026-11")
        self.assertEqual(second["snapshot_digest"], first["snapshot_digest"])
        self.assertNotEqual(second["limits_version"], first["limits_version"])
        self.assertEqual(next(r for r in second["statuses"] if r["category_id"] == food["id"])["status"], "exceeded")

        # Strict monthly period validation (rejects YYYY) and invalid currency.
        for bad_period in ("2026", "2026-13", 202611, None):
            self.assert_invalid(lambda: self.store.spending_limits("owner", bad_period))
        self.assert_invalid(lambda: self.store.spending_limits("owner", "2026-11", currency="pln"))

    def test_corrupt_limit_amount_or_foreign_category_fails_closed(self):
        cat = self.store.create_category("owner", "Food")
        saved = self.store.save_spending_limit("owner", category_id=cat["id"], currency="PLN",
                                               monthly_limit="100", warning_percent=80, enabled=True, expected_version=0)
        with self.sessions.begin() as session:
            session.get(db.BudgetCategoryLimit, saved["id"]).monthly_limit = "not-a-decimal"
        self.assert_invalid(lambda: self.store.spending_limits("owner", "2026-11"))
        other_cat = self.store.create_category("other", "Foreign")
        with self.sessions.begin() as session:
            row = session.get(db.BudgetCategoryLimit, saved["id"])
            row.monthly_limit = "100"
            row.category_id = other_cat["id"]
        self.assert_invalid(lambda: self.store.spending_limits("owner", "2026-11"))


class CardRepaymentProjectionTests(ProjectionCase):
    def confirm_kind(self, account, kind, *, confirmed=True):
        with self.sessions.begin() as session:
            acct = session.get(db.BudgetAccount, self.accounts[account])
            acct.kind = kind
            acct.kind_confirmed_at = self.now if confirmed else None

    def test_bank_evidenced_card_repayment_reports_limits_pairing_and_negative_cases(self):
        self.confirm_kind("a", "current")
        self.confirm_kind("b", "credit_card")
        self.confirm_kind("c", "savings")
        self.confirm_kind("d", "other")
        food = self.store.create_category("owner", "Shopping")
        self.store.save_spending_limit("owner", category_id=food["id"], currency="PLN",
                                       monthly_limit="1500", warning_percent=80, enabled=True, expected_version=0)
        self.add_transaction("b", "card-buy", amount="1000", booking_date="2026-11-05", transaction_date="2026-11-05",
                             remittance_information=["Zakup kartą - Sklep"])
        self.annotation(account="b", reference="card-buy", category_id=food["id"], kind="expense")
        self.add_transaction("a", "repay", amount="1000", booking_date="2026-11-10",
                             remittance_information=["Spłata karty kredytowej"])
        # Negative controls on selected accounts: ordinary MCC purchase, fee, and incoming CRDT refund wording.
        self.add_transaction("b", "mcc-buy", amount="100", booking_date="2026-11-07", transaction_date="2026-11-07",
                             remittance_information=["Spłata karty kredytowej - Sklep"])
        self.metadata("b", "mcc-buy", {"mcc": "5411", "creditor_name": "Retailer"})
        self.add_transaction("a", "fee", amount="20", booking_date="2026-11-08",
                             remittance_information=["Opłata za spłatę karty kredytowej"])
        self.add_transaction("a", "refund-in", amount="50", credit_debit_indicator="CRDT", booking_date="2026-11-09",
                             remittance_information=["Zwrot spłaty karty kredytowej"])

        self.store.clock = mock.Mock(return_value=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc).timestamp())
        cfg = json.dumps({"owner": {"income_category_ids": []}})
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            budget = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
            charts = self.store.monthly_budget_charts("owner", period="2026-11", currency="PLN", history="6")
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(budget)
        self.assertEqual(budget["summary"]["spent"], "1120")
        self.assertEqual(charts["budget"]["summary"]["spent"], "1120")
        self.assertEqual((budget["coverage"]["provisional"], budget["coverage"]["pending_transfer_rows"],
                          budget["coverage"]["pending_row_keys"]), (False, 0, []))

        overview = self.store.overview("owner", "2026-11")
        pln = next(item for item in overview["currencies"] if item["currency"] == "PLN")
        self.assertEqual((pln["expenses"], pln["transfer_debits"], pln["gross_debits"], pln["net_spending"]),
                         ("1120", "1000", "2120", "1120"))

        limits = self.store.spending_limits("owner", "2026-11")
        self.assertEqual(limits["statuses"][0]["expenses"], "1000")

        txs = {row["entry_reference"]: row for row in self.store.transactions("owner", "2026-11")["transactions"]}
        self.assertEqual(txs["repay"]["effective"],
                         {"kind": "transfer", "category_id": None, "source": "default", "rule_id": None})
        self.assertEqual(txs["mcc-buy"]["effective"]["kind"], "expense")
        self.assertEqual(txs["fee"]["effective"]["kind"], "expense")
        self.assertEqual(txs["refund-in"]["effective"]["kind"], "unclassified_credit")
        self.assertEqual(self.store.transfers("owner", "2026-11")["transfers"], [])

        # If the matching CRDT leg arrives later on the card account, pairing still works and preserves totals.
        self.add_transaction("b", "repay-crdt", amount="1000", credit_debit_indicator="CRDT", booking_date="2026-11-11",
                             remittance_information=["Spłata otrzymana"])
        suggested = self.store.transfers("owner", "2026-11")["transfers"]
        self.assertEqual(len(suggested), 1)
        self.assertEqual((suggested[0]["status"], suggested[0]["debit"]["entry_reference"],
                          suggested[0]["credit"]["entry_reference"]), ("suggested", "repay", "repay-crdt"))
        self.decide(debit=("a", "repay"), credit=("b", "repay-crdt"), source="heuristic")
        accepted = self.output("repay", period="2026-11")
        self.assertEqual(accepted["effective"], {"kind": "transfer", "category_id": None, "source": "transfer", "rule_id": None})

    def test_repro_checking_and_savings_with_deselected_card_and_ambiguous_or_external_targets(self):
        # Exact root review repro: checking ("a") + savings ("b") selected; credit card ("c") deselected;
        # no structured creditor ID; memo "Spłata karty kredytowej".
        self.confirm_kind("a", "current")
        self.confirm_kind("b", "savings")
        self.confirm_kind("c", "credit_card")
        self.confirm_kind("d", "savings")
        self.select_account("c", False)
        self.select_account("d", False)

        self.add_transaction("c", "card-buy", amount="1000", booking_date="2026-11-05", transaction_date="2026-11-05",
                             remittance_information=["Sklep AGD"])
        self.add_transaction("a", "ordinary-buy", amount="50", booking_date="2026-11-06", transaction_date="2026-11-06",
                             remittance_information=["Pieczywo"])
        self.add_transaction("a", "repay", amount="1000", booking_date="2026-11-10", transaction_date="2026-11-10",
                             remittance_information=["Spłata karty kredytowej"])

        self.store.clock = mock.Mock(return_value=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc).timestamp())
        cfg = json.dumps({"owner": {"income_category_ids": []}})

        self.assertEqual(self.output("repay", period="2026-11")["effective"],
                         {"kind": "expense", "category_id": None, "source": "default", "rule_id": None})
        self.assertEqual(self.output("ordinary-buy", period="2026-11")["effective"]["kind"], "expense")
        self.assertEqual(self.store.overview("owner", "2026-11")["currencies"][0]["expenses"], "1050")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            repro_budget = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
            repro_charts = self.store.monthly_budget_charts("owner", period="2026-11", currency="PLN", history="6")
        self.assertEqual(repro_budget["summary"]["spent"], "1050")
        self.assertEqual(repro_charts["budget"]["summary"]["spent"], "1050")
        self.assertTrue(repro_budget["coverage"]["provisional"])
        self.assertEqual(repro_budget["coverage"]["pending_row_keys"], [f"{self.accounts['a']}/repay"])

        # While card "c" is selected but unconfirmed (kind_confirmed_at=None), ordinary purchases remain usable
        # and repayment stays expense + provisional until the card kind is confirmed.
        self.select_account("c", True)
        self.confirm_kind("c", "credit_card", confirmed=False)
        self.assertEqual(self.output("card-buy", period="2026-11")["effective"]["kind"], "expense")
        self.assertEqual(self.output("repay", period="2026-11")["effective"]["kind"], "expense")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            unconfirmed_budget = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
        self.assertEqual((unconfirmed_budget["summary"]["spent"], unconfirmed_budget["coverage"]["provisional"]),
                         ("2050", True))

        # Confirming the selected owned credit card ("c") resolves counterpart card scope -> auto-transfer without double count.
        self.confirm_kind("c", "credit_card", confirmed=True)
        self.assertEqual(self.output("repay", period="2026-11")["effective"],
                         {"kind": "transfer", "category_id": None, "source": "default", "rule_id": None})
        self.assertEqual(self.store.overview("owner", "2026-11")["currencies"][0]["expenses"], "1050")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            selected_budget = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
        self.assertEqual((selected_budget["summary"]["spent"], selected_budget["coverage"]["provisional"],
                          selected_budget["coverage"]["pending_row_keys"]), ("1050", False, []))

        # Adding a second credit card ("d", deselected OR selected) without creditor identity makes target ambiguous -> expense + provisional.
        self.confirm_kind("d", "credit_card")
        self.assertEqual(self.output("repay", period="2026-11")["effective"]["kind"], "expense")
        self.select_account("d", True)
        self.assertEqual(self.output("repay", period="2026-11")["effective"]["kind"], "expense")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            ambig_budget = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
        self.assertEqual((ambig_budget["summary"]["spent"], ambig_budget["coverage"]["provisional"]), ("2050", True))

        # Structured creditor identity matching selected card "c" resolves ambiguity -> auto-transfer.
        self.identities("c", [identity("OWN-CARD-C")])
        self.identities("d", [identity("OWN-CARD-D")])
        self.metadata("a", "repay", {"creditor_accounts": [identity("OWN-CARD-C")]})
        self.assertEqual(self.output("repay", period="2026-11")["effective"]["kind"], "transfer")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            id_resolved_budget = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
        self.assertEqual((id_resolved_budget["summary"]["spent"], id_resolved_budget["coverage"]["provisional"]),
                         ("1050", False))

        # Explicit external creditor outside own portfolio -> stays expense + provisional, never auto-transfer.
        with self.sessions.begin() as session:
            session.get(db.BudgetTransactionMetadata, (self.accounts["a"], "repay")).payload_json = json.dumps(
                {"creditor_accounts": [identity("EXTERNAL-OTHER-CARD")]}
            )
        self.assertEqual(self.output("repay", period="2026-11")["effective"]["kind"], "expense")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            ext_budget = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
        self.assertEqual((ext_budget["summary"]["spent"], ext_budget["coverage"]["provisional"],
                          ext_budget["coverage"]["pending_row_keys"]),
                         ("2050", True, [f"{self.accounts['a']}/repay"]))

    def test_posthoc_manual_overrides_and_single_or_deselected_scope_guards(self):
        self.confirm_kind("a", "current")
        self.confirm_kind("b", "credit_card")
        self.confirm_kind("c", "savings")
        self.confirm_kind("d", "other")
        food = self.store.create_category("owner", "Unexpected Debit")
        self.add_transaction("a", "repay", amount="600", booking_date="2026-11-10", transaction_date="2026-11-10",
                             remittance_information=["Spłata karty kredytowej"])

        self.store.clock = mock.Mock(return_value=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc).timestamp())
        cfg = json.dumps({"owner": {"income_category_ids": []}})

        # Category assignment under kind="auto" resolves DBIT repayment to expense in that category.
        ann = self.annotation(account="a", reference="repay", category_id=food["id"], kind="auto")
        self.assertEqual(self.output("repay", period="2026-11")["effective"],
                         {"kind": "expense", "category_id": food["id"], "source": "manual", "rule_id": None})
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            manual_budget = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
        self.assertEqual((manual_budget["summary"]["spent"], manual_budget["coverage"]["provisional"]), ("600", False))

        # Clearing category with kind="auto" reverts back to auto-transfer default.
        ann2 = self.annotation(account="a", reference="repay", category_id=None, kind="auto",
                               expected_version=ann["version"])
        self.assertEqual(self.output("repay", period="2026-11")["effective"]["kind"], "transfer")
        self.annotation(account="a", reference="repay", mode="auto", category_id=None, kind="auto",
                        expected_version=ann2["version"])

        # Deselecting all other accounts falls back to expense + provisional=True.
        for name in ("b", "c", "d"):
            self.select_account(name, False)
        single_row = self.output("repay", period="2026-11")
        self.assertEqual(single_row["effective"]["kind"], "expense")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            single_budget = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
        self.assertEqual((single_budget["summary"]["spent"], single_budget["coverage"]["provisional"],
                          single_budget["coverage"]["pending_row_keys"]),
                         ("600", True, [f"{self.accounts['a']}/repay"]))

        # Re-enabling card "b" while creditor_accounts points to deselected "c" also keeps expense + provisional.
        self.select_account("b", True)
        self.identities("c", [identity("OFF-CARD-IBAN")])
        self.metadata("a", "repay", {"creditor_accounts": [identity("OFF-CARD-IBAN")]})
        desel_row = self.output("repay", period="2026-11")
        self.assertEqual(desel_row["effective"]["kind"], "expense")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: cfg}):
            desel_budget = self.store.monthly_budget("owner", period="2026-11", currency="PLN")
        self.assertEqual((desel_budget["summary"]["spent"], desel_budget["coverage"]["provisional"],
                          desel_budget["coverage"]["pending_row_keys"]),
                         ("600", True, [f"{self.accounts['a']}/repay"]))


if __name__ == "__main__":
    unittest.main()
