"""Read-only remote MCP ``list_receipts`` and ``get_receipt_status`` tests (#597). Synthetic data only."""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from unittest import mock

from sqlalchemy import select

from hestia import alarm, db, mcp_oauth, mcp_rpc, mcp_tools, store_sql, web
from hestia.budget import ingress_credential, receipt_api, receipt_mcp, receipt_store
from hestia.budget.analytics_core import financial_fingerprint
from hestia.budget.receipt_parser import ReceiptError
from tests import test_budget_analytics_api as analytics_fixture
from tests.mcp_fixture import McpServiceBase, env
from tests.test_budget_store import transaction
from tests.test_mcp_receipt_add import NIP, line, receipt
from tests.test_mcp_rpc import _Rpc


class ReceiptMcpUnitTests(unittest.TestCase):
    def test_argument_parsers_validate_and_reject_bad_inputs(self):
        mode, list_vals = receipt_mcp.parse_list_receipts_arguments(None)
        self.assertEqual(mode, "list")
        self.assertEqual(list_vals["limit"], receipt_mcp.DEFAULT_RECEIPT_LIMIT)
        self.assertIsNone(list_vals["linked"])

        mode_pairs, pair_vals = receipt_mcp.parse_list_receipts_arguments([
            ("month", "2026-11"),
            ("status", "confirmed"),
            ("document_kind", "receipt"),
            ("linked", "linked"),
            ("limit", "5"),
        ])
        self.assertEqual(mode_pairs, "list")
        self.assertEqual(pair_vals["limit"], 5)
        self.assertTrue(pair_vals["linked"])

        mode_search, search_vals = receipt_mcp.parse_list_receipts_arguments({"query": "Synthetic", "limit": 10})
        self.assertEqual(mode_search, "search")
        self.assertEqual(search_vals["query"], "Synthetic")
        self.assertEqual(search_vals["limit"], 10)

        for bad in (
            "not-a-mapping",
            {"unknown": "1"},
            {"limit": True},
            {"limit": 1.5},
            {"limit": 0},
            {"limit": 51},
            {"linked": "maybe"},
            {"linked": 1},
            {"month": "2026-13"},
            {"status": "not_a_status"},
            {"query": ""},
            {"query": "bread", "status": "draft"},
            {"query": "bread", "month": "2026-11"},
            {"query": "bread", "linked": "unlinked"},
            {"query": "bread", "document_kind": "invoice"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ReceiptError):
                receipt_mcp.parse_list_receipts_arguments(bad)

        valid_uuid = "11111111-2222-4333-8444-555555555555"
        self.assertEqual(
            receipt_mcp.parse_receipt_status_arguments([("receipt_id", valid_uuid)]),
            valid_uuid,
        )
        for bad_id in (
            None,
            "not-a-dict",
            {},
            {"receipt_id": valid_uuid, "extra": "1"},
            {"receipt_id": 123},
            {"receipt_id": "NOT-A-LOWERCASE-UUID"},
        ):
            with self.subTest(bad_id=bad_id), self.assertRaises(ReceiptError):
                receipt_mcp.parse_receipt_status_arguments(bad_id)


class ReceiptStatusMcpRpcTests(_Rpc, unittest.IsolatedAsyncioTestCase):
    rows = analytics_fixture.BudgetAnalyticsAPITests.rows
    new_client = McpServiceBase.new_client
    pending = McpServiceBase.pending
    code = McpServiceBase.code
    tokens = McpServiceBase.tokens

    async def asyncSetUp(self):
        patch = mock.patch.dict(os.environ, env(**{receipt_api.FLAG: "1"}))
        patch.start()
        self.addCleanup(patch.stop)
        await analytics_fixture.BudgetAnalyticsAPITests.asyncSetUp(self)
        self.addCleanup(alarm.reset_limits)
        self.addCleanup(mcp_rpc.reset_limits)
        self.client_id, self.secret = self.new_client(allow_receipts=True)
        self.read_token = self.sign_in("alice", mcp_oauth.SCOPE_BUDGET)
        self.write_token = self.sign_in("alice", mcp_oauth.SCOPE_RECEIPTS)
        self.access_token = self.read_token
        self.wire_audit()

    def sign_in(self, user, scope=mcp_oauth.SCOPE_BUDGET):
        return self.tokens(self.client_id, self.secret, user=user, scope=scope)[0]["access_token"]

    def assert_error(self, result, code):
        self.assertTrue(result["isError"], result)
        self.assertEqual(result["structuredContent"]["error"]["code"], code)

    async def _seed_receipts(self):
        r1 = await self.call(
            "receipt_add",
            receipt(
                raw_shop_name="Alpha Bakery",
                receipt_date="2026-11-20",
                total_amount="10.00",
                idempotency_key="seed-1",
            ),
            token=self.write_token,
        )
        self.assertFalse(r1["isError"], r1)
        draft_id = r1["structuredContent"]["receipt_id"]

        r2 = await self.call(
            "receipt_add",
            receipt(
                raw_shop_name="Beta Market",
                receipt_date="2026-11-21",
                total_amount="25.00",
                lines=[line("Synthetic milk", "25.00")],
                idempotency_key="seed-2",
            ),
            token=self.write_token,
        )
        self.assertFalse(r2["isError"], r2)
        confirmed_id = r2["structuredContent"]["receipt_id"]

        now_ts = web._now()
        tx_payload = transaction(
            "beta-card-debit",
            amount="25.00",
            currency="PLN",
            booking_date="2026-11-21",
            remittance_information=["Beta Market Card"],
        )
        bob_id = "99999999-8888-4777-8666-555555555555"
        review_id = "77777777-6666-4555-8444-333333333333"
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=self.alice_id,
                entry_reference="beta-card-debit",
                payload_json=json.dumps(tx_payload),
                observed_at=now_ts,
                source="api",
                uncertain=False,
            ))
            session.flush()
            draft_row = session.get(db.BudgetReceipt, draft_id)
            draft_row.raw_ocr_text = "SECRET RAW OCR TEXT 4111-2222"
            draft_row.raw_text_expires_at = now_ts + 3600

            conf_row = session.get(db.BudgetReceipt, confirmed_id)
            conf_row.status = "confirmed"
            conf_row.linked_account_id = self.alice_id
            conf_row.linked_entry_ref = "beta-card-debit"
            conf_row.linked_fingerprint = financial_fingerprint(tx_payload)
            conf_row.linked_evidence = "{}"

            session.add(db.BudgetReceipt(
                id=review_id,
                owner="alice",
                raw_shop_name="Gamma Utility",
                status="needs_review",
                source_kind="email",
                document_kind="invoice",
                receipt_date="2026-10-15",
                total_amount="99.00",
                currency="PLN",
                payment_method="unknown",
                gmail_review_reason="encrypted_pdf",
                raw_ocr_text="SECRET INVOICE OCR",
                raw_text_expires_at=now_ts + 3600,
                version=1,
                created_at=now_ts,
                updated_at=now_ts,
            ))
            session.add(db.BudgetReceipt(
                id=bob_id,
                owner="bob",
                raw_shop_name="Bob Private Pharmacy",
                status="confirmed",
                source_kind="photo",
                document_kind="receipt",
                receipt_date="2026-11-21",
                total_amount="42.00",
                currency="PLN",
                payment_method="card",
                version=1,
                created_at=now_ts,
                updated_at=now_ts,
            ))
        return draft_id, confirmed_id, review_id, bob_id

    async def test_list_receipts_and_get_receipt_status_filtering_pagination_and_redaction(self):
        draft_id, confirmed_id, review_id, bob_id = await self._seed_receipts()

        tools = (await (await self.rpc("tools/list")).json())["result"]["tools"]
        names = [item["name"] for item in tools]
        self.assertIn("list_receipts", names)
        self.assertIn("get_receipt_status", names)
        self.assertNotIn("receipt_add", names)
        self.assertIn("receipt status", mcp_oauth.SCOPE_DESCRIPTIONS[mcp_oauth.SCOPE_BUDGET])

        # 1. Cursor pagination + owner isolation:
        page1 = await self.call("list_receipts", {"limit": 2})
        self.assertFalse(page1["isError"], page1)
        p1 = page1["structuredContent"]
        self.assertEqual(len(p1["receipts"]), 2)
        self.assertIsNotNone(p1["next_cursor"])
        self.assertNotIn("Bob Private Pharmacy", json.dumps(p1))
        self.assertNotIn("SECRET RAW OCR TEXT", json.dumps(p1))

        page2 = await self.call("list_receipts", {"limit": 2, "cursor": p1["next_cursor"]})
        self.assertFalse(page2["isError"], page2)
        p2 = page2["structuredContent"]
        self.assertEqual(len(p2["receipts"]), 1)
        self.assertIsNone(p2["next_cursor"])

        # 2. Month, status, document_kind, linked, and text query filtering:
        nov_linked = await self.call(
            "list_receipts",
            {"month": "2026-11", "status": "confirmed", "linked": "linked"},
        )
        self.assertFalse(nov_linked["isError"], nov_linked)
        linked_rows = nov_linked["structuredContent"]["receipts"]
        self.assertEqual([row["receipt_id"] for row in linked_rows], [confirmed_id])
        self.assertTrue(linked_rows[0]["linked"])
        # Default SCOPE_BUDGET ceiling excludes budget.receipts.match, so bank link details stay None:
        self.assertIsNone(linked_rows[0]["linked_account_id"])
        self.assertIsNone(linked_rows[0]["linked_entry_ref"])
        self.assertIsNone(linked_rows[0]["linked_transaction"])

        searched = await self.call("list_receipts", {"query": "milk"})
        self.assertFalse(searched["isError"], searched)
        self.assertEqual(
            [row["receipt_id"] for row in searched["structuredContent"]["receipts"]],
            [confirmed_id],
        )

        # Combining query with list-only filters fails closed with invalid_arguments:
        bad_combo = await self.call("list_receipts", {"query": "milk", "status": "confirmed"})
        self.assert_error(bad_combo, "invalid_arguments")

        # 3. get_receipt_status on draft, confirmed/linked, and needs_review receipts:
        draft_status = await self.call("get_receipt_status", {"receipt_id": draft_id})
        self.assertFalse(draft_status["isError"], draft_status)
        d_payload = draft_status["structuredContent"]
        self.assertEqual(d_payload["receipt"]["status"], "draft")
        self.assertEqual(d_payload["receipt"]["line_count"], 2)
        self.assertEqual(d_payload["receipt"]["lines_total"], "10")
        self.assertEqual(d_payload["receipt"]["math_delta"], "0")
        self.assertIsNone(d_payload["candidate_count"])
        self.assertNotIn("SECRET RAW OCR TEXT", json.dumps(d_payload))
        self.assertNotIn("token", json.dumps(d_payload))

        conf_status = await self.call("get_receipt_status", {"receipt_id": confirmed_id})
        self.assertFalse(conf_status["isError"], conf_status)
        c_payload = conf_status["structuredContent"]["receipt"]
        self.assertEqual(c_payload["status"], "confirmed")
        self.assertTrue(c_payload["linked"])
        self.assertIsNone(c_payload["linked_account_id"])

        rev_status = await self.call("get_receipt_status", {"receipt_id": review_id})
        self.assertFalse(rev_status["isError"], rev_status)
        r_payload = rev_status["structuredContent"]["receipt"]
        self.assertEqual(r_payload["status"], "needs_review")
        self.assertEqual(r_payload["review_reason"], "encrypted_pdf")

        # Unknown and other-owner receipt_id map cleanly to not_found (no cross-owner oracle):
        for missing_id in ("00000000-0000-4000-8000-000000000000", bob_id):
            with self.subTest(missing_id=missing_id):
                not_found = await self.call("get_receipt_status", {"receipt_id": missing_id})
                self.assert_error(not_found, "not_found")

        # Direct unit check with match permission in bound ceiling exposes candidate_count without tokens:
        store = receipt_store.BudgetReceiptStore(
            self.sessions, clock=web._now, cursor_secret=b"unit-secret", actor="alice",
        )
        wide_cred = ingress_credential.IngressCredential(
            username="alice",
            generation=None,
            owner="alice",
            mcp_ceiling=frozenset({"budget.view", "budget.receipts.view", "budget.receipts.match"}),
        )
        with ingress_credential.bound(wide_cred):
            with_match = receipt_mcp.read_receipt_status(store, "alice", {"receipt_id": draft_id})
        self.assertIsNotNone(with_match["candidate_count"])
        self.assertNotIn("candidates", with_match)
        # Unbound and browser-session (mcp_ceiling=None) credentials leave non-MCP receipt reads untouched:
        self.assertEqual(
            receipt_mcp.read_receipt_status(store, "alice", {"receipt_id": draft_id})["receipt"]["receipt_id"],
            draft_id,
        )
        browser_cred = ingress_credential.IngressCredential(username="alice", generation=None, owner="alice")
        with ingress_credential.bound(browser_cred):
            self.assertEqual(
                receipt_mcp.read_receipt_status(store, "alice", {"receipt_id": draft_id})["receipt"]["receipt_id"],
                draft_id,
            )

    async def test_rbac_scope_feature_flag_revocation_and_concurrent_writer_lock(self):
        draft_id, _, _, _ = await self._seed_receipts()

        # 1. Insufficient scope (hestia.home.read or hestia.receipts.write only):
        for wrong_scope in (mcp_oauth.SCOPE_HOME, mcp_oauth.SCOPE_RECEIPTS):
            tok = self.sign_in("alice", wrong_scope)
            self.assert_error(await self.call("list_receipts", token=tok), "insufficient_scope")
            self.assert_error(
                await self.call("get_receipt_status", {"receipt_id": draft_id}, token=tok),
                "insufficient_scope",
            )

        # 2. Delegate holding budget.view ONLY (without budget.receipts.view) never lists or invokes either tool:
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.provision_budget_owner("alice", path=self.path)
        with self.sessions.begin() as session:
            session.add(db.User(username="budget_only", password_hash="unused", role="viewer"))
            session.add(db.User(username="receipt_viewer", password_hash="unused", role="viewer"))
            session.flush()
            session.add(db.PermissionGrant(
                username="budget_only", permission_id="budget.view", target_owner="alice",
            ))
            session.add(db.PermissionGrant(
                username="receipt_viewer", permission_id="budget.receipts.view", target_owner="alice",
            ))

        budget_only_tok = self.sign_in("budget_only", mcp_oauth.SCOPE_BUDGET)
        b_tools = (await (await self.rpc("tools/list", token=budget_only_tok)).json())["result"]["tools"]
        b_names = [t["name"] for t in b_tools]
        self.assertNotIn("list_receipts", b_names)
        self.assertNotIn("get_receipt_status", b_names)
        self.assert_error(await self.call("list_receipts", token=budget_only_tok), "forbidden")
        self.assert_error(
            await self.call("get_receipt_status", {"receipt_id": draft_id}, token=budget_only_tok),
            "forbidden",
        )
        # Even if outer pre-gate were bypassed, in-snapshot BudgetReceiptStore._owner refuses with forbidden:
        with mock.patch.object(mcp_tools, "live_permissions", return_value=frozenset({mcp_tools.RECEIPTS_VIEW})):
            self.assert_error(await self.call("list_receipts", token=budget_only_tok), "forbidden")

        # Delegate WITH budget.receipts.view succeeds on both tools:
        viewer_tok = self.sign_in("receipt_viewer", mcp_oauth.SCOPE_BUDGET)
        v_tools = (await (await self.rpc("tools/list", token=viewer_tok)).json())["result"]["tools"]
        self.assertEqual([t["name"] for t in v_tools], ["list_receipts", "get_receipt_status"])
        v_list = await self.call("list_receipts", token=viewer_tok)
        self.assertFalse(v_list["isError"], v_list)
        v_detail = await self.call("get_receipt_status", {"receipt_id": draft_id}, token=viewer_tok)
        self.assertFalse(v_detail["isError"], v_detail)

        # 3. Receipts feature flag disabled -> tools hidden and return unavailable:
        with mock.patch.dict(os.environ, {receipt_api.FLAG: "0"}):
            off_tools = (await (await self.rpc("tools/list")).json())["result"]["tools"]
            off_names = [t["name"] for t in off_tools]
            self.assertNotIn("list_receipts", off_names)
            self.assertNotIn("get_receipt_status", off_names)
            self.assert_error(await self.call("list_receipts"), "unavailable")
            self.assert_error(await self.call("get_receipt_status", {"receipt_id": draft_id}), "unavailable")

        # 4. Live grant revocation inside snapshot returns unauthorized:
        with mock.patch.object(mcp_oauth, "is_live", return_value=False):
            self.assert_error(await self.call("list_receipts"), "unauthorized")
            self.assert_error(await self.call("get_receipt_status", {"receipt_id": draft_id}), "unauthorized")

        # 5. Pure read-only snapshot: expired drafts and expired raw OCR text are hidden from MCP responses
        # yet remain physically untouched in SQLite (no opportunistic purge writes on MCP read tools):
        expired_draft_id = "11111111-2222-4333-8444-555555555555"
        expired_ocr_id = "22222222-3333-4444-8555-666666666666"
        now_ts = web._now()
        with self.sessions.begin() as session:
            session.add(db.BudgetReceipt(
                id=expired_draft_id,
                owner="alice",
                status="draft",
                source_kind="photo",
                document_kind="receipt",
                receipt_date="2026-12-01",
                total_amount="19.99",
                currency="PLN",
                payment_method="card",
                raw_shop_name="Expired Synthetic Draft",
                created_at=now_ts - receipt_store.RECEIPT_DRAFT_TTL_SECONDS - 3600,
                updated_at=now_ts - receipt_store.RECEIPT_DRAFT_TTL_SECONDS - 3600,
                raw_text_expires_at=now_ts - 60,
                version=1,
            ))
            session.add(db.BudgetReceipt(
                id=expired_ocr_id,
                owner="alice",
                status="confirmed",
                source_kind="photo",
                document_kind="receipt",
                receipt_date="2026-12-02",
                total_amount="29.99",
                currency="PLN",
                payment_method="card",
                raw_shop_name="Expired OCR Synthetic Shop",
                raw_ocr_text="EXPIRED OCR TEXT STILL IN DB",
                raw_text_expires_at=now_ts - 60,
                created_at=now_ts - 7200,
                updated_at=now_ts - 7200,
                version=1,
            ))

        listed_after_expiry = (await self.call("list_receipts"))["structuredContent"]["receipts"]
        listed_ids = {item["receipt_id"] for item in listed_after_expiry}
        self.assertNotIn(expired_draft_id, listed_ids)
        self.assertIn(expired_ocr_id, listed_ids)
        self.assert_error(await self.call("get_receipt_status", {"receipt_id": expired_draft_id}), "not_found")
        ocr_status = await self.call("get_receipt_status", {"receipt_id": expired_ocr_id})
        self.assertFalse(ocr_status["isError"], ocr_status)
        self.assertIsNone(ocr_status["structuredContent"]["receipt"]["raw_text_expires_at"])
        self.assertNotIn("EXPIRED OCR TEXT STILL IN DB", json.dumps(ocr_status["structuredContent"]))

        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.BudgetReceipt, expired_draft_id))
            self.assertEqual(
                session.get(db.BudgetReceipt, expired_ocr_id).raw_ocr_text,
                "EXPIRED OCR TEXT STILL IN DB",
            )

        # 6. Concurrent BEGIN IMMEDIATE writer lock (#598) on the receipts DB never stalls or fails MCP read tools:
        separate_audit_engine = db.make_engine(self.path.parent / "separate_audit.db")
        db.Base.metadata.create_all(separate_audit_engine)
        self.addCleanup(separate_audit_engine.dispose)
        writer = sqlite3.connect(str(self.path), timeout=0.1, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("BEGIN IMMEDIATE")
        try:
            with mock.patch.dict(
                self.client.server.app[web._RT_KEY].__dict__,
                {"audit_engine": separate_audit_engine},
            ), mock.patch.object(mcp_oauth, "_LAST_USED_RESOLUTION", 86400.0):
                under_lock_list = await self.call("list_receipts", {"limit": 5})
                self.assertFalse(under_lock_list["isError"], under_lock_list)
                self.assertGreaterEqual(len(under_lock_list["structuredContent"]["receipts"]), 1)

                under_lock_status = await self.call("get_receipt_status", {"receipt_id": draft_id})
                self.assertFalse(under_lock_status["isError"], under_lock_status)
                self.assertEqual(under_lock_status["structuredContent"]["receipt"]["receipt_id"], draft_id)
        finally:
            writer.execute("ROLLBACK")


if __name__ == "__main__":
    unittest.main()
