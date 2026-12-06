"""Tests for 0.60.0 receipt↔transaction link indicators (Miesiąc & Paragony)."""
from __future__ import annotations

import json
import os
import time
import unittest
from unittest import mock

from sqlalchemy import event

from hestia import api_contract, authz, db, store_sql
from hestia.budget import analytics_api, device_token, receipt_api
from hestia.budget.analytics_views import BudgetAnalyticsViews, clear_projection_cache
from hestia.budget.receipt_store import BudgetReceiptStore
from hestia.budget.views import BudgetAccessDenied
from tests import test_budget_api as fixture
from tests.test_budget_analytics_store import AnalyticsCase

_HEADER = "X-Hestia-Contract-Version"
_V60 = "0.60.0"
_V59 = "0.59.0"
_MAJOR, _MINOR, _ = (int(part) for part in api_contract.CONTRACT_VERSION.split("."))
_FUTURE_VERSION = f"{_MAJOR}.{_MINOR + 1}.0"

_R_1TO1 = "30000000-0000-4000-8000-000000000001"
_R_SHOP_ONLY = "30000000-0000-4000-8000-000000000002"
_R_DOMAIN_ONLY = "30000000-0000-4000-8000-000000000003"
_R_GRP_1 = "30000000-0000-4000-8000-000000000011"
_R_GRP_2 = "30000000-0000-4000-8000-000000000012"
_R_GRP_3 = "30000000-0000-4000-8000-000000000013"
_R_GRP_EV = "30000000-0000-4000-8000-000000000014"
_R_GRP_NONAME_1 = "30000000-0000-4000-8000-000000000021"
_R_GRP_NONAME_2 = "30000000-0000-4000-8000-000000000022"
_R_GRP_SOLO = "30000000-0000-4000-8000-000000000031"
_R_UNLINKED = "30000000-0000-4000-8000-000000000099"
_GRP_APPLE = "40000000-0000-4000-8000-000000000001"
_GRP_NONAME = "40000000-0000-4000-8000-000000000002"
_GRP_SOLO = "40000000-0000-4000-8000-000000000003"
_SHOP_ID = "50000000-0000-4000-8000-000000000001"

_SECRET_CREDITOR = "PRIVATE-CREDITOR-NAME-DO-NOT-LEAK"
_SECRET_REMITTANCE = "PRIVATE-REMITTANCE-TEXT-DO-NOT-LEAK"


def _tx_payload(amount, booking_date, *, value_date=None):
    return json.dumps({
        "amount": amount,
        "currency": "PLN",
        "credit_debit_indicator": "DBIT",
        "status": "BOOK",
        "booking_date": booking_date,
        "value_date": value_date,
        "transaction_date": None,
        "remittance_information": [_SECRET_REMITTANCE],
    })


def _seed_links(session, owner, account_a, account_b, now):
    session.add(db.BudgetAccountDisplay(
        account_id=account_a, product="eKonto", currency="PLN", masked_suffix="1234",
        observed_at=now, imported_at=now, digest="disp-a",
    ))
    session.add(db.BudgetAccountDisplay(
        account_id=account_b, product="Bank B Pro", currency="PLN", masked_suffix=None,
        observed_at=now, imported_at=now, digest="disp-b",
    ))
    session.add(db.BudgetShop(
        id=_SHOP_ID, owner=owner, name="Apteka Centralna", version=1, created_at=now, updated_at=now,
    ))
    txs = (
        (account_a, "tx-1to1", "42.50", "2026-11-10", None),
        (account_b, "tx-shop", "19.99", None, "2026-11-08"),
        (account_a, "tx-domain", "25.00", "2026-11-07", None),
        (account_a, "tx-grp-apple", "60.00", "2026-11-11", None),
        (account_a, "tx-grp-noname", "30.00", "2026-11-06", None),
        (account_a, "tx-grp-solo", "12.00", "2026-11-05", None),
        (account_a, "tx-unlinked", "15.00", "2026-11-12", None),
    )
    for acct, ref, amt, bdate, vdate in txs:
        session.add(db.BudgetTransaction(
            account_id=acct, entry_reference=ref,
            payload_json=_tx_payload(amt, bdate, value_date=vdate),
            observed_at=now, uncertain=False,
        ))
    session.flush()
    for acct, ref, *_ in txs:
        session.add(db.BudgetTransactionMetadata(
            account_id=acct, entry_reference=ref, owner=owner,
            ledger_fingerprint="fp-" + ref,
            payload_json=json.dumps({"creditor_name": _SECRET_CREDITOR}),
            source="api", observed_at=now, version=1,
        ))
    session.add_all((
        db.BudgetReceipt(
            id=_R_1TO1, owner=owner, raw_shop_name="Biedronka",
            receipt_date="2026-11-10", total_amount="42.50", currency="PLN", payment_method="card",
            status="confirmed", source_kind="email",
            linked_account_id=account_a, linked_entry_ref="tx-1to1",
            linked_fingerprint="fp1", linked_evidence="{}", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceipt(
            id=_R_SHOP_ONLY, owner=owner, shop_id=_SHOP_ID, raw_shop_name=None,
            receipt_date="2026-11-08", total_amount="19.99", currency="PLN", payment_method="card",
            status="confirmed", source_kind="email",
            linked_account_id=account_b, linked_entry_ref="tx-shop",
            linked_fingerprint="fp2", linked_evidence="{}", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceipt(
            id=_R_DOMAIN_ONLY, owner=owner, raw_shop_name=None,
            forwarded_manually=1, forwarded_sender_domain="shop.example",
            receipt_date="2026-11-07", total_amount="25.00", currency="PLN", payment_method="card",
            status="needs_review", source_kind="email",
            linked_account_id=account_a, linked_entry_ref="tx-domain",
            linked_fingerprint="fp3", linked_evidence="{}", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceipt(
            id=_R_GRP_1, owner=owner, raw_shop_name="Apple",
            receipt_date="2026-11-11", total_amount="10.00", currency="PLN", payment_method="card",
            status="confirmed", source_kind="email", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceipt(
            id=_R_GRP_2, owner=owner, raw_shop_name="Apple",
            receipt_date="2026-11-10", total_amount="20.00", currency="PLN", payment_method="card",
            status="confirmed", source_kind="email", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceipt(
            id=_R_GRP_3, owner=owner, raw_shop_name="Apple",
            receipt_date="2026-11-09", total_amount="30.00", currency="PLN", payment_method="card",
            status="confirmed", source_kind="email", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceipt(
            id=_R_GRP_EV, owner=owner, raw_shop_name="PayU",
            receipt_date="2026-11-11", total_amount="60.00", currency="PLN", payment_method="card",
            status="confirmed", source_kind="email", document_kind="payment_confirmation",
            gateway="PayU", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceipt(
            id=_R_GRP_NONAME_1, owner=owner, raw_shop_name=None,
            receipt_date="2026-11-06", total_amount="15.00", currency="PLN", payment_method="card",
            status="confirmed", source_kind="email", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceipt(
            id=_R_GRP_NONAME_2, owner=owner, raw_shop_name=None,
            receipt_date="2026-11-05", total_amount="15.00", currency="PLN", payment_method="card",
            status="confirmed", source_kind="email", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceipt(
            id=_R_GRP_SOLO, owner=owner, raw_shop_name="SoloShop",
            receipt_date="2026-11-05", total_amount="12.00", currency="PLN", payment_method="card",
            status="confirmed", source_kind="email", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceipt(
            id=_R_UNLINKED, owner=owner, raw_shop_name="Lidl",
            receipt_date="2026-11-12", total_amount="15.00", currency="PLN", payment_method="cash",
            status="confirmed", source_kind="paste", version=1, created_at=now, updated_at=now,
        ),
    ))
    session.flush()
    session.add_all((
        db.BudgetReceiptLinkGroup(
            id=_GRP_APPLE, owner=owner, account_id=account_a, entry_reference="tx-grp-apple",
            currency="PLN", tx_amount="60.00", credit_debit_indicator="DBIT", status="confirmed",
            evidence_receipt_id=_R_GRP_EV,
            linked_fingerprint="fpg1", linked_evidence="{}", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceiptLinkGroup(
            id=_GRP_NONAME, owner=owner, account_id=account_a, entry_reference="tx-grp-noname",
            currency="PLN", tx_amount="30.00", credit_debit_indicator="DBIT", status="needs_review",
            linked_fingerprint="fpg2", linked_evidence="{}", version=1, created_at=now, updated_at=now,
        ),
        db.BudgetReceiptLinkGroup(
            id=_GRP_SOLO, owner=owner, account_id=account_a, entry_reference="tx-grp-solo",
            currency="PLN", tx_amount="12.00", credit_debit_indicator="DBIT", status="confirmed",
            linked_fingerprint="fpg3", linked_evidence="{}", version=1, created_at=now, updated_at=now,
        ),
    ))
    session.flush()
    session.add_all((
        db.BudgetReceiptLinkMember(group_id=_GRP_APPLE, receipt_id=_R_GRP_1, owner=owner),
        db.BudgetReceiptLinkMember(group_id=_GRP_APPLE, receipt_id=_R_GRP_2, owner=owner),
        db.BudgetReceiptLinkMember(group_id=_GRP_APPLE, receipt_id=_R_GRP_3, owner=owner),
        db.BudgetReceiptLinkMember(group_id=_GRP_NONAME, receipt_id=_R_GRP_NONAME_1, owner=owner),
        db.BudgetReceiptLinkMember(group_id=_GRP_NONAME, receipt_id=_R_GRP_NONAME_2, owner=owner),
        db.BudgetReceiptLinkMember(group_id=_GRP_SOLO, receipt_id=_R_GRP_SOLO, owner=owner),
    ))


class LinkIndicatorsStoreTests(AnalyticsCase):
    def setUp(self):
        super().setUp()
        flag_patch = mock.patch.dict(os.environ, {receipt_api.FLAG: "1"})
        flag_patch.start()
        self.addCleanup(flag_patch.stop)
        self.views = BudgetAnalyticsViews(self.sessions, cursor_secret=b"synthetic-secret")
        self.receipts = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-secret")
        with self.sessions.begin() as session:
            acct_a = session.get(db.BudgetAccount, self.accounts["a"])
            conn_a = session.get(db.BudgetConnection, acct_a.connection_id)
            conn_a.bank_name = "Bank A"
            session.add(db.BudgetConnection(
                id="bank-b", owner="owner", application_id="app", bank_name="Bank B",
                country="PL", enabled=True, next_attempt=0, failures=0,
            ))
            session.flush()
            session.get(db.BudgetAccount, self.accounts["b"]).connection_id = "bank-b"
            session.flush()
            _seed_links(session, "owner", self.accounts["a"], self.accounts["b"], self.now)
        clear_projection_cache()

    def test_transactions_include_receipts_1to1_group_unlinked_and_single_join(self):
        old_resp = self.views.transactions("owner", "2026-11")
        self.assertGreaterEqual(len(old_resp["transactions"]), 7)
        for row in old_resp["transactions"]:
            self.assertNotIn("receipt", row)

        queries = []

        def on_sql(_conn, _cursor, statement, _params, *_args):
            if "budget_receipts" in statement:
                queries.append(statement)

        event.listen(self.engine, "before_cursor_execute", on_sql)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", on_sql)

        new_resp = self.views.transactions("owner", "2026-11", include_receipts=True)
        api_contract.BudgetAnalyticsTransactions.model_validate(new_resp)
        self.assertEqual(len(queries), 1)
        by_ref = {row["entry_reference"]: row["receipt"] for row in new_resp["transactions"]}
        self.assertEqual(by_ref["tx-1to1"], {
            "receipt_id": _R_1TO1, "shop_name": "Biedronka", "total": "42.50",
            "currency": "PLN", "status": "confirmed",
        })
        self.assertEqual(by_ref["tx-shop"], {
            "receipt_id": _R_SHOP_ONLY, "shop_name": "Apteka Centralna", "total": "19.99",
            "currency": "PLN", "status": "confirmed",
        })
        self.assertEqual(by_ref["tx-domain"], {
            "receipt_id": _R_DOMAIN_ONLY, "shop_name": "shop.example", "total": "25.00",
            "currency": "PLN", "status": "needs_review",
        })
        self.assertEqual(by_ref["tx-grp-apple"], {
            "receipt_id": _R_GRP_1, "shop_name": "Apple +2", "total": "60.00",
            "currency": "PLN", "status": "confirmed",
        })
        self.assertEqual(by_ref["tx-grp-noname"], {
            "receipt_id": _R_GRP_NONAME_1, "shop_name": "+1", "total": "30.00",
            "currency": "PLN", "status": "needs_review",
        })
        self.assertEqual(by_ref["tx-grp-solo"], {
            "receipt_id": _R_GRP_SOLO, "shop_name": "SoloShop", "total": "12.00",
            "currency": "PLN", "status": "confirmed",
        })
        self.assertIsNone(by_ref["tx-unlinked"])

        # Empty page skips receipt join cleanly.
        empty = self.views.transactions("owner", "2026-11", currency="EUR", include_receipts=True)
        self.assertEqual(empty["transactions"], [])
        self.assertEqual(len(queries), 1)

        # transactions_by_keys honours include_receipts too.
        key = f"{self.accounts['a']}/tx-grp-apple"
        by_keys_old = self.views.transactions_by_keys("owner", row_keys=[key])
        self.assertNotIn("receipt", by_keys_old["transactions"][0])
        by_keys_new = self.views.transactions_by_keys("owner", row_keys=[key], include_receipts=True)
        self.assertEqual(by_keys_new["transactions"][0]["receipt"]["shop_name"], "Apple +2")

    def test_receipts_list_and_search_linked_transaction_1to1_group_unlinked_and_privacy(self):
        tx_queries = []

        def on_sql(_conn, _cursor, statement, _params, *_args):
            if "budget_transactions" in statement:
                tx_queries.append(statement)

        event.listen(self.engine, "before_cursor_execute", on_sql)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", on_sql)

        # Default (pre-0.60): skips budget_transactions join entirely and omits linked_transaction.
        pre60 = self.receipts.list("owner", {"evidence": "include"})
        self.assertEqual(tx_queries, [])
        self.assertTrue(pre60["receipts"])
        for row in pre60["receipts"]:
            self.assertNotIn("linked_transaction", row)

        listed = self.receipts.list("owner", {"evidence": "include"}, include_linked_transaction=True)
        api_contract.BudgetReceiptListResult.model_validate(listed)
        self.assertEqual(len(tx_queries), 1)
        by_id = {row["receipt_id"]: row["linked_transaction"] for row in listed["receipts"]}
        self.assertEqual(by_id[_R_1TO1], {
            "account_label": "Bank A · eKonto ••1234",
            "booking_date": "2026-11-10",
            "amount": "42.50",
            "currency": "PLN",
        })
        # Product containing bank_name does not duplicate bank_name; null booking_date falls back to value_date.
        self.assertEqual(by_id[_R_SHOP_ONLY], {
            "account_label": "Bank B Pro",
            "booking_date": "2026-11-08",
            "amount": "19.99",
            "currency": "PLN",
        })
        for rid in (_R_GRP_1, _R_GRP_2, _R_GRP_3, _R_GRP_EV):
            self.assertEqual(by_id[rid], {
                "account_label": "Bank A · eKonto ••1234",
                "booking_date": "2026-11-11",
                "amount": "60.00",
                "currency": "PLN",
            })
        self.assertIsNone(by_id[_R_UNLINKED])

        # Account with no BudgetAccountDisplay falls back to bank_name alone; missing JSON fields fall back to group metadata.
        with self.sessions.begin() as session:
            session.delete(session.get(db.BudgetAccountDisplay, self.accounts["b"]))
            session.get(db.BudgetTransaction, (self.accounts["a"], "tx-grp-solo")).payload_json = "{}"
        searched = self.receipts.search("owner", {"query": "Apteka"}, include_linked_transaction=True)
        # Search matches raw_shop_name/raw_nip/lines; verify search returns linked_transaction on Biedronka.
        searched_b = self.receipts.search("owner", {"query": "Biedronka"}, include_linked_transaction=True)
        api_contract.BudgetReceiptListResult.model_validate(searched_b)
        self.assertEqual(searched_b["receipts"][0]["linked_transaction"]["account_label"], "Bank A · eKonto ••1234")
        listed_no_disp = self.receipts.list("owner", {}, include_linked_transaction=True)
        by_id2 = {row["receipt_id"]: row["linked_transaction"] for row in listed_no_disp["receipts"]}
        self.assertEqual(by_id2[_R_SHOP_ONLY]["account_label"], "Bank B")
        self.assertEqual(by_id2[_R_GRP_SOLO], {
            "account_label": "Bank A · eKonto ••1234",
            "booking_date": None,
            "amount": "12.00",
            "currency": "PLN",
        })
        self.assertEqual(searched["receipts"], [])

        wire = json.dumps(listed) + json.dumps(searched_b)
        self.assertNotIn(_SECRET_CREDITOR, wire)
        self.assertNotIn(_SECRET_REMITTANCE, wire)

    def test_receipts_malformed_tx_json_defensive_and_pre060_skips_join(self):
        with self.sessions.begin() as session:
            session.get(db.BudgetTransaction, (self.accounts["a"], "tx-1to1")).payload_json = "{not-valid-json"
            session.get(db.BudgetTransaction, (self.accounts["a"], "tx-domain")).payload_json = "[]"

        tx_queries = []

        def on_sql(_conn, _cursor, statement, _params, *_args):
            if "budget_transactions" in statement:
                tx_queries.append(statement)

        event.listen(self.engine, "before_cursor_execute", on_sql)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", on_sql)

        # Pre-0.60 skips the transaction join and parse completely: zero queries, zero logs, keys omitted.
        with self.assertNoLogs("hestia.budget.receipt_store", level="WARNING"):
            pre_list = self.receipts.list("owner", {})
            pre_search = self.receipts.search("owner", {"query": "Biedronka"})
        self.assertEqual(tx_queries, [])
        self.assertTrue(pre_list["receipts"])
        self.assertTrue(pre_search["receipts"])
        for row in pre_list["receipts"] + pre_search["receipts"]:
            self.assertNotIn("linked_transaction", row)

        # 0.60 parses defensively: malformed/non-object JSON yields linked_transaction=None and logs code only.
        with self.assertLogs("hestia.budget.receipt_store", level="WARNING") as logs:
            listed = self.receipts.list("owner", {}, include_linked_transaction=True)
            searched = self.receipts.search("owner", {"query": "Biedronka"}, include_linked_transaction=True)
        api_contract.BudgetReceiptListResult.model_validate(listed)
        api_contract.BudgetReceiptListResult.model_validate(searched)
        by_id = {row["receipt_id"]: row["linked_transaction"] for row in listed["receipts"]}
        self.assertIsNone(by_id[_R_1TO1])
        self.assertIsNone(by_id[_R_DOMAIN_ONLY])
        self.assertEqual(by_id[_R_SHOP_ONLY]["booking_date"], "2026-11-08")
        self.assertEqual(by_id[_R_GRP_1]["booking_date"], "2026-11-11")
        self.assertIsNone(searched["receipts"][0]["linked_transaction"])
        joined_logs = "\n".join(logs.output)
        self.assertIn("budget_receipt_linked_tx_json_invalid", joined_logs)
        for forbidden in ("{not-valid-json", _R_1TO1, "tx-1to1", self.accounts["a"], _SECRET_CREDITOR, _SECRET_REMITTANCE):
            self.assertNotIn(forbidden, joined_logs)

    def test_explain_query_plan_uses_indexes_on_both_sides(self):
        captured = {"tx": None, "rcpt_page": None, "rcpt_tx": None}

        def listener(_conn, _cursor, statement, params, *_args):
            if "LEFT OUTER JOIN budget_receipts" in statement:
                captured["tx"] = (statement, params)
            elif "LEFT OUTER JOIN budget_transactions" in statement:
                captured["rcpt_tx"] = (statement, params)
            elif "FROM budget_receipts" in statement and "LIMIT ?" in statement:
                captured["rcpt_page"] = (statement, params)

        event.listen(self.engine, "before_cursor_execute", listener)
        try:
            self.views.transactions("owner", "2026-11", include_receipts=True)
            self.receipts.list("owner", {}, include_linked_transaction=True)
        finally:
            event.remove(self.engine, "before_cursor_execute", listener)

        self.assertIsNotNone(captured["tx"])
        self.assertIsNotNone(captured["rcpt_page"])
        self.assertIsNotNone(captured["rcpt_tx"])
        with self.engine.connect() as conn:
            tx_plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + captured["tx"][0], captured["tx"][1]).fetchall()
            page_plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + captured["rcpt_page"][0], captured["rcpt_page"][1]).fetchall()
            rcpt_plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + captured["rcpt_tx"][0], captured["rcpt_tx"][1]).fetchall()
        tx_details = "\n".join(row[3] for row in tx_plan)
        page_details = "\n".join(row[3] for row in page_plan)
        rcpt_details = "\n".join(row[3] for row in rcpt_plan)
        self.assertIn("uq_budget_receipts_tx_link (linked_account_id=? AND linked_entry_ref=?)", tx_details)
        self.assertNotIn("ix_budget_receipts_owner_date", tx_details)
        self.assertIn("ix_budget_receipt_link_members_group", tx_details)
        self.assertNotIn("SCAN budget_", tx_details)
        self.assertIn("ix_budget_receipts_owner_date", page_details)
        self.assertNotIn("SCAN budget_", page_details)
        self.assertIn("uq_budget_receipt_link_groups_evidence", rcpt_details)
        self.assertIn("sqlite_autoindex_budget_transactions_1", rcpt_details)
        self.assertNotIn("SCAN budget_", rcpt_details)

    def test_receipts_list_applies_cursor_and_limit_in_sql_and_loads_tx_only_for_page(self):
        draft_a = "30000000-0000-4000-8000-0000000000d1"
        draft_b = "30000000-0000-4000-8000-0000000000d2"
        with self.sessions.begin() as session:
            session.get(db.BudgetTransaction, (self.accounts["a"], "tx-domain")).payload_json = "{corrupt-off-page"
            session.add_all((
                db.BudgetReceipt(
                    id=draft_a, owner="owner", raw_shop_name="Draft A",
                    receipt_date=None, total_amount="5.00", currency="PLN", payment_method="card",
                    status="draft", source_kind="paste", version=1,
                    created_at=self.now, updated_at=self.now,
                ),
                db.BudgetReceipt(
                    id=draft_b, owner="owner", raw_shop_name="Draft B",
                    receipt_date=None, total_amount="6.00", currency="PLN", payment_method="card",
                    status="draft", source_kind="paste", version=1,
                    created_at=self.now, updated_at=self.now,
                ),
            ))

        recorded = []

        def on_sql(_conn, _cursor, statement, params, *_args):
            if "budget_receipts" in statement:
                recorded.append((statement, params))

        event.listen(self.engine, "before_cursor_execute", on_sql)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", on_sql)

        # Page 1 (limit=1 -> _R_UNLINKED, 2026-11-12): LIMIT in SQL, tx query only for 1 id, off-page corrupt JSON untouched.
        with self.assertNoLogs("hestia.budget.receipt_store", level="WARNING"):
            p1 = self.receipts.list("owner", {"limit": 1}, include_linked_transaction=True)
        self.assertEqual([r["receipt_id"] for r in p1["receipts"]], [_R_UNLINKED])
        self.assertIsNotNone(p1["next_cursor"])
        page_sql = [item for item in recorded if "ORDER BY budget_receipts.receipt_date DESC" in item[0]]
        tx_sql = [item for item in recorded if "LEFT OUTER JOIN budget_transactions" in item[0]]
        self.assertEqual(len(page_sql), 1)
        self.assertIn("LIMIT ?", page_sql[0][0])
        self.assertNotIn("budget_transactions", page_sql[0][0])
        self.assertEqual(len(tx_sql), 1)
        self.assertEqual(list(tx_sql[0][1]), ["owner", _R_UNLINKED])

        # Page 2 (cursor on dated row -> _R_GRP_1, 2026-11-11): cursor applied in SQL, still zero warnings for off-page corrupt row.
        recorded.clear()
        with self.assertNoLogs("hestia.budget.receipt_store", level="WARNING"):
            p2 = self.receipts.list("owner", {"limit": 1, "cursor": p1["next_cursor"]}, include_linked_transaction=True)
        self.assertEqual([r["receipt_id"] for r in p2["receipts"]], [_R_GRP_1])
        self.assertEqual(p2["receipts"][0]["linked_transaction"]["booking_date"], "2026-11-11")
        page_sql2 = [item for item in recorded if "ORDER BY budget_receipts.receipt_date DESC" in item[0]]
        tx_sql2 = [item for item in recorded if "LEFT OUTER JOIN budget_transactions" in item[0]]
        self.assertIn("LIMIT ?", page_sql2[0][0])
        self.assertIn("budget_receipts.receipt_date < ?", page_sql2[0][0])
        self.assertEqual(list(tx_sql2[0][1]), ["owner", _R_GRP_1])

        # Search with limit=1 also loads linked_transaction only for the single page receipt.
        recorded.clear()
        with self.assertNoLogs("hestia.budget.receipt_store", level="WARNING"):
            sp1 = self.receipts.search("owner", {"query": "Apple", "limit": 1}, include_linked_transaction=True)
        self.assertEqual([r["receipt_id"] for r in sp1["receipts"]], [_R_GRP_1])
        self.assertIsNotNone(sp1["next_cursor"])
        search_tx_sql = [item for item in recorded if "LEFT OUTER JOIN budget_transactions" in item[0]]
        self.assertEqual(len(search_tx_sql), 1)
        self.assertEqual(list(search_tx_sql[0][1]), ["owner", _R_GRP_1])

        # Walk all pages with limit=1 (including NULL-date cursor transition draft_a -> draft_b) and verify exact full order.
        expected_ids = [r["receipt_id"] for r in self.receipts.list("owner", {"limit": 50})["receipts"]]
        walked = []
        cursor = None
        while True:
            req = {"limit": 1} if cursor is None else {"limit": 1, "cursor": cursor}
            page = self.receipts.list("owner", req, include_linked_transaction=True)
            walked.extend(r["receipt_id"] for r in page["receipts"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(walked, expected_ids)
        self.assertEqual(walked[-2:], [draft_a, draft_b])

    def test_capability_device_token_and_flag_gating_in_stores(self):
        store_sql.activate_catalog_compat(path=self.path)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add(db.User(username="delegate", password_hash="x", role="viewer"))
            session.flush()
            session.add(db.PermissionGrant(username="delegate", permission_id="budget.receipts.view", target_owner="owner"))
            session.add_all((
                db.BudgetReceiptDeviceToken(
                    id="dev-view-only", owner="owner", actor="owner", device_name="ViewOnly",
                    token_hmac="1" * 64, issued_permissions=json.dumps(["budget.view"]),
                    created_at=self.now, expires_at=self.now + 60, hard_expires_at=self.now + 120,
                    sliding_written_at=self.now,
                ),
                db.BudgetReceiptDeviceToken(
                    id="dev-view-rcpt-no-match", owner="owner", actor="owner", device_name="ViewRcptOnly",
                    token_hmac="4" * 64, issued_permissions=json.dumps(["budget.view", "budget.receipts.view"]),
                    created_at=self.now, expires_at=self.now + 60, hard_expires_at=self.now + 120,
                    sliding_written_at=self.now,
                ),
                db.BudgetReceiptDeviceToken(
                    id="dev-revoked", owner="owner", actor="owner", device_name="Revoked",
                    token_hmac="5" * 64,
                    issued_permissions=json.dumps(["budget.view", "budget.receipts.view", "budget.receipts.match"]),
                    created_at=self.now, expires_at=self.now + 60, hard_expires_at=self.now + 120,
                    sliding_written_at=self.now, revoked_at=self.now,
                ),
                db.BudgetReceiptDeviceToken(
                    id="dev-full", owner="owner", actor="owner", device_name="Full",
                    token_hmac="2" * 64,
                    issued_permissions=json.dumps(["budget.view", "budget.receipts.view", "budget.receipts.match"]),
                    created_at=self.now, expires_at=self.now + 60, hard_expires_at=self.now + 120,
                    sliding_written_at=self.now,
                ),
                db.BudgetReceiptDeviceToken(
                    id="dev-legacy", owner="owner", actor="owner", device_name="Legacy",
                    token_hmac="3" * 64, issued_permissions=None,
                    created_at=self.now, expires_at=self.now + 60, hard_expires_at=self.now + 120,
                    sliding_written_at=self.now,
                ),
            ))

        # Device tokens without budget.receipts.match (or revoked/missing) omit `receipt`; full token & owner include it.
        def device_read(dev_id):
            # The native reader is bound to the store (#413); unbound, the owner's own browser reads.
            self.views._viewer, self.views._viewer_device = ("owner", dev_id) if dev_id else (None, None)
            try:
                with mock.patch.object(self.views, "clock", lambda: self.now):  # the tokens' own clock
                    return self.views.transactions("owner", "2026-11", include_receipts=True)
            finally:
                self.views._viewer, self.views._viewer_device = None, None

        for dev_id in ("dev-view-only", "dev-view-rcpt-no-match"):
            resp = device_read(dev_id)
            self.assertTrue(resp["transactions"])
            for row in resp["transactions"]:
                self.assertNotIn("receipt", row)
        for dev_id in ("dev-revoked", "dev-missing"):  # a dead token reads nothing at all
            with self.assertRaises(BudgetAccessDenied):
                device_read(dev_id)
        for dev_id in ("dev-full", None):
            resp = device_read(dev_id)
            by_ref = {row["entry_reference"]: row["receipt"] for row in resp["transactions"]}
            self.assertEqual(by_ref["tx-1to1"]["shop_name"], "Biedronka")
            self.assertIsNone(by_ref["tx-unlinked"])

        # Receipts disabled via feature flag -> omit `receipt` on both transactions and transactions_by_keys, no receipt query.
        rcpt_queries = []

        def on_rcpt_sql(_conn, _cursor, statement, _params, *_args):
            if "budget_receipts" in statement:
                rcpt_queries.append(statement)

        event.listen(self.engine, "before_cursor_execute", on_rcpt_sql)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", on_rcpt_sql)
        with mock.patch.dict(os.environ, {receipt_api.FLAG: "0"}):
            disabled_tx = self.views.transactions("owner", "2026-11", include_receipts=True)
            disabled_keys = self.views.transactions_by_keys(
                "owner", row_keys=[f"{self.accounts['a']}/tx-1to1"], include_receipts=True,
            )
        self.assertEqual(rcpt_queries, [])
        for row in disabled_tx["transactions"] + disabled_keys["transactions"]:
            self.assertNotIn("receipt", row)

        # Receipt store: delegate and any device token (legacy or modern) skip tx join and receive linked_transaction=None.
        tx_queries = []

        def on_tx_sql(_conn, _cursor, statement, _params, *_args):
            if "budget_transactions" in statement:
                tx_queries.append(statement)

        event.listen(self.engine, "before_cursor_execute", on_tx_sql)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", on_tx_sql)
        for actor, dev_id in (("delegate", None), ("owner", "dev-legacy"), ("owner", "dev-full")):
            store = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-secret",
                                       device_id=dev_id, actor=actor)
            rows = store.list("owner", {}, include_linked_transaction=True)["receipts"]
            self.assertTrue(rows)
            for row in rows:
                self.assertIsNone(row["linked_transaction"])
        self.assertEqual(tx_queries, [])

        # An unbound store (internal caller, no ingress credential) still refuses dead device rows itself.
        for dev_id, clock, code in (("dev-missing", self.now, "device_token_invalid"),
                                    ("dev-revoked", self.now, "device_token_revoked"),
                                    ("dev-full", self.now + 121, "device_token_expired")):
            store = BudgetReceiptStore(self.sessions, clock=lambda clock=clock: clock,
                                       cursor_secret=b"synthetic-secret", device_id=dev_id, actor="owner")
            with self.assertRaises(device_token.DeviceTokenError) as refused:
                store.list("owner", {})
            self.assertEqual((refused.exception.status, refused.exception.code), (401, code))

        # Owner in custom phase with budget.receipts.view but WITHOUT budget.receipts.match -> analytics omits `receipt`.
        with self.sessions.begin() as session:
            session.execute(db.PermissionGrant.__table__.delete().where(
                db.PermissionGrant.username == "owner",
                db.PermissionGrant.permission_id == "budget.receipts.match",
            ))
        no_match_perm = self.views.transactions("owner", "2026-11", include_receipts=True)
        self.assertTrue(no_match_perm["transactions"])
        for row in no_match_perm["transactions"]:
            self.assertNotIn("receipt", row)

        # Owner with budget.receipts.match but WITHOUT budget.view -> receipts list returns linked_transaction=None.
        with self.sessions.begin() as session:
            session.execute(db.PermissionGrant.__table__.delete().where(
                db.PermissionGrant.username == "owner",
                db.PermissionGrant.permission_id.in_(("budget.view", "budget.edit")),
            ))
            session.add(db.PermissionGrant(username="owner", permission_id="budget.receipts.match", target_owner="owner"))
        no_view_rows = self.receipts.list("owner", {}, include_linked_transaction=True)["receipts"]
        self.assertTrue(all(row["linked_transaction"] is None for row in no_view_rows))


class LinkIndicatorsHTTPTests(unittest.IsolatedAsyncioTestCase):
    rows = fixture.BudgetAPITests.rows
    token = fixture.BudgetAPITests.token
    headers = fixture.BudgetAPITests.headers
    assert_private_headers = fixture.BudgetAPITests.assert_private_headers

    async def asyncSetUp(self):
        patch = mock.patch.dict(os.environ, {
            analytics_api.FLAG: "1",
            receipt_api.FLAG: "1",
            "HESTIA_BUDGET_JOBS_ENABLED": "0",
            "HESTIA_BUDGET_POLLER_ENABLED": "0",
            "HESTIA_BUDGET_CONSENT_ENABLED": "0",
        })
        patch.start()
        self.addCleanup(patch.stop)
        await fixture.BudgetAPITests.asyncSetUp(self)
        rule_key = self.path.parent / "device.key"
        rule_key.write_bytes(b"0123456789abcdef0123456789abcdef")
        rule_key.chmod(0o400)
        key_patch = mock.patch.dict(os.environ, {"HESTIA_BUDGET_RULE_KEY_FILE": str(rule_key)})
        key_patch.start()
        self.addCleanup(key_patch.stop)
        with self.sessions.begin() as session:
            conn_b = db.BudgetConnection(
                id="alice-bank-b", owner="alice", application_id="app", bank_name="Bank B",
                country="PL", enabled=True, next_attempt=0, failures=0,
            )
            session.add(conn_b)
            session.flush()
            acct_b = db.BudgetAccount(
                id="alice-acct-b", connection_id="alice-bank-b", owner="alice",
                identification_hash="ALICE-SYNTHETIC-B", enabled=True, balances_json="[]",
            )
            session.add(acct_b)
            session.flush()
            session.get(db.BudgetAccount, self.alice_id).enabled = True
            _seed_links(session, "alice", self.alice_id, "alice-acct-b", 1.0)
        clear_projection_cache()

    async def test_analytics_transactions_contract_gating_and_values(self):
        # Old or absent header omits `receipt` entirely (never null).
        for version in (None, "0.58.0", _V59):
            hdrs = self.headers() | ({} if version is None else {_HEADER: version})
            resp = await self.client.get(analytics_api.PREFIX + "/transactions",
                                         params={"period": "2026-11"}, headers=hdrs)
            self.assertEqual(resp.status, 200, await resp.text())
            body = await resp.json()
            self.assertTrue(body["transactions"])
            for row in body["transactions"]:
                self.assertNotIn("receipt", row)

            key = f"{self.alice_id}/tx-1to1"
            post_hdrs = self.headers(origin=True) | ({} if version is None else {_HEADER: version})
            post_resp = await self.client.post(analytics_api.PREFIX + "/transactions-by-keys",
                                               json={"row_keys": [key]}, headers=post_hdrs)
            self.assertEqual(post_resp.status, 200, await post_resp.text())
            self.assertNotIn("receipt", (await post_resp.json())["transactions"][0])

        # Invalid or future contract version returns 400.
        for bad in (_FUTURE_VERSION, "bad"):
            resp = await self.client.get(analytics_api.PREFIX + "/transactions",
                                         params={"period": "2026-11"},
                                         headers=self.headers() | {_HEADER: bad})
            self.assertEqual(resp.status, 400)
            self.assertEqual((await resp.json())["error"], "budget_analytics_contract_version_invalid")

        # 0.60.0 returns `receipt` on GET transactions and POST transactions-by-keys.
        resp = await self.client.get(analytics_api.PREFIX + "/transactions",
                                     params={"period": "2026-11"},
                                     headers=self.headers() | {_HEADER: _V60})
        self.assertEqual(resp.status, 200, await resp.text())
        body = await resp.json()
        api_contract.BudgetAnalyticsTransactions.model_validate(body)
        by_ref = {row["entry_reference"]: row["receipt"] for row in body["transactions"]}
        self.assertEqual(by_ref["tx-1to1"]["shop_name"], "Biedronka")
        self.assertEqual(by_ref["tx-grp-apple"]["shop_name"], "Apple +2")
        self.assertIsNone(by_ref["tx-unlinked"])

        post_resp = await self.client.post(analytics_api.PREFIX + "/transactions-by-keys",
                                           json={"row_keys": [f"{self.alice_id}/tx-grp-apple"]},
                                           headers=self.headers(origin=True) | {_HEADER: _V60})
        self.assertEqual(post_resp.status, 200, await post_resp.text())
        post_body = await post_resp.json()
        api_contract.BudgetAnalyticsTransactions.model_validate(post_body)
        self.assertEqual(post_body["transactions"][0]["receipt"]["shop_name"], "Apple +2")

    async def test_receipts_list_search_detail_contract_gating_and_device_scope(self):
        expected_allowed = {
            ("POST", receipt_api.PREFIX + "/parse-text"),
            ("POST", receipt_api.PREFIX + "/confirm"),
            ("POST", receipt_api.PREFIX + "/list"),
            ("POST", receipt_api.PREFIX + "/search"),
            ("GET", receipt_api.PREFIX + "/detail"),
            ("POST", receipt_api.PREFIX + "/group/candidates"),
            ("GET", receipt_api.PREFIX + "/image"),
            ("POST", receipt_api.PREFIX + "/delete"),
            ("POST", receipt_api.PREFIX + "/device-token/revoke"),
            ("POST", receipt_api.PREFIX + "/device-token/transaction-search"),
            ("POST", receipt_api.PREFIX + "/attach-evidence"),
        }
        self.assertEqual(device_token.ALLOWED, expected_allowed)

        # Old or absent header omits `linked_transaction` entirely on list, search, and detail.
        for version in (None, "0.57.0", _V59):
            extra = {} if version is None else {_HEADER: version}
            for path, payload in (("/list", {}), ("/search", {"query": "Biedronka"})):
                resp = await self.client.post(receipt_api.PREFIX + path, json=payload,
                                              headers=self.headers(origin=True) | extra)
                self.assertEqual(resp.status, 200, await resp.text())
                rows = (await resp.json())["receipts"]
                self.assertTrue(rows)
                for row in rows:
                    self.assertNotIn("linked_transaction", row)
            detail = await self.client.get(receipt_api.PREFIX + "/detail", params={"receipt_id": _R_1TO1},
                                           headers=self.headers() | extra)
            self.assertEqual(detail.status, 200, await detail.text())
            self.assertNotIn("linked_transaction", (await detail.json())["receipt"])

        # 0.60.0 includes `linked_transaction` on list and search (and no creditor/remittance leaks).
        resp = await self.client.post(receipt_api.PREFIX + "/list", json={},
                                      headers=self.headers(origin=True) | {_HEADER: _V60})
        self.assertEqual(resp.status, 200, await resp.text())
        body = await resp.json()
        api_contract.BudgetReceiptListResult.model_validate(body)
        by_id = {row["receipt_id"]: row["linked_transaction"] for row in body["receipts"]}
        self.assertEqual(by_id[_R_1TO1]["booking_date"], "2026-11-10")
        self.assertEqual(by_id[_R_1TO1]["amount"], "42.50")
        self.assertEqual(by_id[_R_1TO1]["currency"], "PLN")
        self.assertIn("eKonto", by_id[_R_1TO1]["account_label"])
        self.assertEqual(by_id[_R_GRP_1]["booking_date"], "2026-11-11")
        self.assertIsNone(by_id[_R_UNLINKED])
        wire = json.dumps(body)
        self.assertNotIn(_SECRET_CREDITOR, wire)
        self.assertNotIn(_SECRET_REMITTANCE, wire)

        # Legacy receipts device token: blocked on analytics/transactions, and linked_transaction=None on receipts/list.
        pair = await self.client.post(receipt_api.PREFIX + "/device-token/pair-code", json={},
                                      headers=self.headers(origin=True))
        self.assertEqual(pair.status, 200, await pair.text())
        redeem = await self.client.post(device_token.REDEEM_PATH,
                                        json={"code": (await pair.json())["code"], "device_name": "Phone"})
        self.assertEqual(redeem.status, 200, await redeem.text())
        bearer = {"Authorization": "Bearer " + (await redeem.json())["token"]}

        blocked_tx = await self.client.get(analytics_api.PREFIX + "/transactions",
                                           params={"period": "2026-11"}, headers=bearer | {_HEADER: _V60})
        self.assertEqual(blocked_tx.status, 403)

        dev_list_60 = await self.client.post(receipt_api.PREFIX + "/list", json={},
                                             headers=bearer | {_HEADER: _V60})
        self.assertEqual(dev_list_60.status, 200, await dev_list_60.text())
        dev_body = await dev_list_60.json()
        api_contract.BudgetReceiptListResult.model_validate(dev_body)
        for row in dev_body["receipts"]:
            self.assertIsNone(row["linked_transaction"])
        self.assertNotIn("eKonto", json.dumps(dev_body))
        self.assertNotIn(_SECRET_CREDITOR, json.dumps(dev_body))

        dev_list_59 = await self.client.post(receipt_api.PREFIX + "/list", json={},
                                             headers=bearer | {_HEADER: _V59})
        self.assertEqual(dev_list_59.status, 200, await dev_list_59.text())
        for row in (await dev_list_59.json())["receipts"]:
            self.assertNotIn("linked_transaction", row)

    async def test_receipts_disabled_omits_receipt_on_060_analytics(self):
        with mock.patch.dict(os.environ, {receipt_api.FLAG: "0"}):
            resp = await self.client.get(analytics_api.PREFIX + "/transactions",
                                         params={"period": "2026-11"},
                                         headers=self.headers() | {_HEADER: _V60})
            self.assertEqual(resp.status, 200, await resp.text())
            body = await resp.json()
            api_contract.BudgetAnalyticsTransactions.model_validate(body)
            self.assertTrue(body["transactions"])
            for row in body["transactions"]:
                self.assertNotIn("receipt", row)
            wire = json.dumps(body)
            self.assertNotIn(_R_1TO1, wire)
            self.assertNotIn("Biedronka", wire)

            post_resp = await self.client.post(analytics_api.PREFIX + "/transactions-by-keys",
                                               json={"row_keys": [f"{self.alice_id}/tx-1to1"]},
                                               headers=self.headers(origin=True) | {_HEADER: _V60})
            self.assertEqual(post_resp.status, 200, await post_resp.text())
            post_body = await post_resp.json()
            api_contract.BudgetAnalyticsTransactions.model_validate(post_body)
            self.assertNotIn("receipt", post_body["transactions"][0])

    async def test_analytics_device_token_requires_match_permission_for_receipt_links(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        token_store = device_token.DeviceTokenStore(
            self.sessions, clock=time.time, session_secret=fixture.SECRET,
        )
        full = token_store.exchange("alice", "VestaFull", generation=0)
        view_only = token_store.exchange("alice", "VestaViewOnly", generation=0)
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, view_only["token_id"]).issued_permissions = json.dumps([
                "budget.view", "budget.receipts.view",
            ])

        no_match_hdrs = {"Authorization": "Bearer " + view_only["token"], _HEADER: _V60}
        # Receipts API masks links for view-only device token.
        rcpt_resp = await self.client.post(receipt_api.PREFIX + "/list", json={}, headers=no_match_hdrs)
        self.assertEqual(rcpt_resp.status, 200, await rcpt_resp.text())
        for row in (await rcpt_resp.json())["receipts"]:
            self.assertIsNone(row["linked_account_id"])
            self.assertIsNone(row["linked_entry_ref"])
            self.assertIsNone(row["linked_transaction"])

        # Analytics API applies the same authorization and omits `receipt`.
        tx_no_match = await self.client.get(analytics_api.PREFIX + "/transactions",
                                            params={"period": "2026-11"}, headers=no_match_hdrs)
        self.assertEqual(tx_no_match.status, 200, await tx_no_match.text())
        no_match_body = await tx_no_match.json()
        api_contract.BudgetAnalyticsTransactions.model_validate(no_match_body)
        self.assertTrue(no_match_body["transactions"])
        for row in no_match_body["transactions"]:
            self.assertNotIn("receipt", row)

        # Device token granted budget.receipts.match receives `receipt` on 0.60 analytics.
        full_hdrs = {"Authorization": "Bearer " + full["token"], _HEADER: _V60}
        tx_full = await self.client.get(analytics_api.PREFIX + "/transactions",
                                        params={"period": "2026-11"}, headers=full_hdrs)
        self.assertEqual(tx_full.status, 200, await tx_full.text())
        full_body = await tx_full.json()
        api_contract.BudgetAnalyticsTransactions.model_validate(full_body)
        by_ref = {row["entry_reference"]: row["receipt"] for row in full_body["transactions"]}
        self.assertEqual(by_ref["tx-1to1"]["shop_name"], "Biedronka")
        self.assertIsNone(by_ref["tx-unlinked"])

    async def test_receipts_http_malformed_tx_json_never_500_and_pre060_skips_parse(self):
        with self.sessions.begin() as session:
            session.get(db.BudgetTransaction, (self.alice_id, "tx-1to1")).payload_json = "{corrupt-json"

        # Pre-0.60 clients succeed without touching or logging malformed transaction JSON.
        with self.assertNoLogs("hestia.budget.receipt_store", level="WARNING"):
            for version in (None, _V59):
                extra = {} if version is None else {_HEADER: version}
                for path, payload in (("/list", {}), ("/search", {"query": "Biedronka"})):
                    resp = await self.client.post(receipt_api.PREFIX + path, json=payload,
                                                  headers=self.headers(origin=True) | extra)
                    self.assertEqual(resp.status, 200, await resp.text())
                    for row in (await resp.json())["receipts"]:
                        self.assertNotIn("linked_transaction", row)

        # 0.60 clients never 500: malformed entry yields linked_transaction=None and logs code without data.
        with self.assertLogs("hestia.budget.receipt_store", level="WARNING") as logs:
            list_60 = await self.client.post(receipt_api.PREFIX + "/list", json={},
                                             headers=self.headers(origin=True) | {_HEADER: _V60})
            search_60 = await self.client.post(receipt_api.PREFIX + "/search", json={"query": "Biedronka"},
                                               headers=self.headers(origin=True) | {_HEADER: _V60})
        self.assertEqual(list_60.status, 200, await list_60.text())
        self.assertEqual(search_60.status, 200, await search_60.text())
        list_body = await list_60.json()
        search_body = await search_60.json()
        api_contract.BudgetReceiptListResult.model_validate(list_body)
        api_contract.BudgetReceiptListResult.model_validate(search_body)
        by_id = {row["receipt_id"]: row["linked_transaction"] for row in list_body["receipts"]}
        self.assertIsNone(by_id[_R_1TO1])
        self.assertEqual(by_id[_R_GRP_1]["booking_date"], "2026-11-11")
        self.assertIsNone(search_body["receipts"][0]["linked_transaction"])
        joined_logs = "\n".join(logs.output)
        self.assertIn("budget_receipt_linked_tx_json_invalid", joined_logs)
        self.assertNotIn("{corrupt-json", joined_logs)
        self.assertNotIn(_SECRET_CREDITOR, joined_logs)

    async def test_parse_text_keeps_positional_run_signature_for_stale_token_recheck(self):
        pair = await self.client.post(receipt_api.PREFIX + "/device-token/pair-code", json={},
                                      headers=self.headers(origin=True))
        self.assertEqual(pair.status, 200, await pair.text())
        redeem = await self.client.post(device_token.REDEEM_PATH,
                                        json={"code": (await pair.json())["code"], "device_name": "Phone"})
        self.assertEqual(redeem.status, 200, await redeem.text())
        device = await redeem.json()
        orig_run = receipt_api._run

        def revoke_before_run(*args):
            with self.sessions.begin() as session:
                session.get(db.BudgetReceiptDeviceToken, device["token_id"]).revoked_at = 1.0
            return orig_run(*args)

        with mock.patch.object(receipt_api, "_run", side_effect=revoke_before_run):
            resp = await self.client.post(
                device_token.PARSE_PATH,
                json={"text": "Biedronka\n2026-11-10\nChleb 5,00\nSUMA PLN 5,00"},
                headers={"Authorization": "Bearer " + device["token"]},
            )
        self.assertEqual(resp.status, 401, await resp.text())
        self.assertEqual((await resp.json())["error"], "device_token_revoked")
