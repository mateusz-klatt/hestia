"""Tests for ``date_assumed`` on receipts with an unreadable date (#565)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest

from hestia import api_contract, db
from hestia.budget import receipt_api
from hestia.budget.receipt_store import BudgetReceiptStore
from tests import test_budget_receipts as receipts_tests
from tests.test_budget_receipts import PRIVATE_SHOP, confirm_values, reference_digest
from tests.test_budget_analytics_store import AnalyticsCase


class ReceiptDateAssumedTests(AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.receipts = BudgetReceiptStore(
            self.sessions, clock=lambda: self.now, cursor_secret=b"receipts-only", include_date_assumed=True,
        )
        self.default_receipts = BudgetReceiptStore(
            self.sessions, clock=lambda: self.now, cursor_secret=b"receipts-only",
        )

    def _no_date_text(self, amount="25,00"):
        return f"{PRIVATE_SHOP}\nMLEKO 1 x {amount} {amount} A\nSUMA PLN {amount}\nKARTA"

    def _dated_text(self, day="2026-12-17", amount="25,00"):
        return f"{PRIVATE_SHOP}\n{day} 12:00\nMLEKO 1 x {amount} {amount} A\nSUMA PLN {amount}\nKARTA"

    def test_parse_text_marks_assumed_date_and_confirm_clears_it(self):
        self.now = datetime(2026, 12, 18, 23, 30, tzinfo=timezone.utc).timestamp()  # 19 Dec in Warsaw
        self.add_transaction("a", "recent", amount="25.00", booking_date="2026-12-16",
                             remittance_information=[PRIVATE_SHOP])
        parsed = self.receipts.parse_text("owner", self._no_date_text())
        self.assertEqual(parsed["draft"]["receipt_date"], "2026-12-19")
        self.assertIs(parsed["draft"]["date_assumed"], True)
        self.assertEqual([item["entry_reference"] for item in parsed["candidates"]], [reference_digest("recent")])

        detail = self.receipts.detail("owner", parsed["receipt_id"])
        self.assertIs(detail["receipt"]["date_assumed"], True)

        # Confirming while keeping the filled-in date still clears date_assumed.
        saved = self.receipts.confirm("owner", confirm_values(parsed, link={
            key: parsed["candidates"][0][key] for key in ("account_id", "entry_reference", "candidate_token")
        }))
        self.assertIs(saved["receipt"]["date_assumed"], False)
        after = self.receipts.detail("owner", parsed["receipt_id"])
        self.assertIs(after["receipt"]["date_assumed"], False)

    def test_readable_date_and_changed_date_have_date_assumed_false(self):
        self.now = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc).timestamp()
        readable = self.receipts.parse_text("owner", self._dated_text("2026-12-17"))
        self.assertIs(readable["draft"]["date_assumed"], False)
        self.assertIs(self.receipts.detail("owner", readable["receipt_id"])["receipt"]["date_assumed"], False)

        assumed = self.receipts.parse_text("owner", self._no_date_text("30,00"))
        self.assertIs(assumed["draft"]["date_assumed"], True)
        saved = self.receipts.confirm("owner", confirm_values(assumed, receipt_date="2026-12-15"))
        self.assertEqual(saved["receipt"]["receipt_date"], "2026-12-15")
        self.assertIs(saved["receipt"]["date_assumed"], False)

    def test_mcp_add_draft_sets_date_assumed_false(self):
        self.now = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc).timestamp()
        with self.sessions.begin() as session:
            session.add(db.McpOAuthClient(
                client_id="client-1", name="Synthetic", secret_hash="h", auth_method="client_secret_basic",
                redirect_uris="[]", scopes="[]", created_by="owner", created_at=self.now, owner="owner",
            ))
        added = self.receipts.add_draft("owner", {
            "raw_shop_name": "SYNTHETIC SHOP",
            "raw_nip": None,
            "receipt_kind": "purchase",
            "receipt_date": "2026-12-18",
            "receipt_time": None,
            "total_amount": "15.00",
            "currency": "PLN",
            "payment_method": "card",
            "lines": [{
                "raw_name": "ITEM", "line_kind": "item",
                "quantity": "1", "raw_unit": None, "unit_price_raw": "15.00",
                "gross_line_total": "15.00", "discount_amount": "0",
                "net_line_total": "15.00", "ptu_code": "A",
            }],
        }, client_id="client-1")
        self.assertIs(self.receipts.detail("owner", added["receipt_id"])["receipt"]["date_assumed"], False)

    def test_date_assumed_does_not_affect_matching_or_draft_expiry(self):
        self.now = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc).timestamp()
        self.add_transaction("a", "tx", amount="25.00", booking_date="2026-12-19",
                             remittance_information=[PRIVATE_SHOP])
        dated = self.receipts.parse_text("owner", self._dated_text("2026-12-19"))
        assumed = self.receipts.parse_text("owner", self._no_date_text("25,00"))
        self.assertEqual(dated["draft"]["receipt_date"], assumed["draft"]["receipt_date"])
        self.assertEqual(
            [c["entry_reference"] for c in dated["candidates"]],
            [c["entry_reference"] for c in assumed["candidates"]],
        )
        self.assertEqual(dated["draft"]["total_amount"], assumed["draft"]["total_amount"])
        self.assertEqual(dated["draft"]["created_at"], assumed["draft"]["created_at"])
        with self.sessions() as session:
            expired = session.query(db.BudgetReceipt).filter(
                db.BudgetReceipt.id.in_((dated["receipt_id"], assumed["receipt_id"])),
                BudgetReceiptStore._expired_draft_clause(self.now + 14 * 86400),
            ).count()
        self.assertEqual(expired, 2)

    def test_store_omits_date_assumed_unless_requested(self):
        self.now = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc).timestamp()
        parsed_old = self.default_receipts.parse_text("owner", self._no_date_text())
        detail_old = self.default_receipts.detail("owner", parsed_old["receipt_id"])
        self.assertNotIn("date_assumed", parsed_old["draft"])
        self.assertNotIn("date_assumed", detail_old["receipt"])
        self.assertIs(self.receipts.detail("owner", parsed_old["receipt_id"])["receipt"]["date_assumed"], True)
        confirmed_old = self.default_receipts.confirm("owner", confirm_values(parsed_old))
        self.assertNotIn("date_assumed", confirmed_old["receipt"])
        self.assertIs(self.receipts.detail("owner", parsed_old["receipt_id"])["receipt"]["date_assumed"], False)

        parsed_new = self.receipts.parse_text("owner", self._no_date_text("31,00"))
        confirmed_new = self.receipts.confirm("owner", confirm_values(parsed_new))
        api_contract.BudgetReceiptParseResult.model_validate(json.loads(
            receipt_api._response("parse-text", parsed_new, (0, 130, 0)).text
        ))
        api_contract.BudgetReceiptDetailResult.model_validate(json.loads(
            receipt_api._response("detail", self.receipts.detail("owner", parsed_new["receipt_id"]), (0, 130, 0)).text
        ))
        api_contract.BudgetReceiptConfirmResult.model_validate(json.loads(
            receipt_api._response("confirm", confirmed_new, (0, 130, 0)).text
        ))


class ReceiptDateAssumedHTTPTests(unittest.IsolatedAsyncioTestCase):
    rows = receipts_tests.ReceiptHTTPTests.rows
    token = receipts_tests.ReceiptHTTPTests.token
    asyncSetUp = receipts_tests.ReceiptHTTPTests.asyncSetUp
    headers = receipts_tests.ReceiptHTTPTests.headers
    post = receipts_tests.ReceiptHTTPTests.post
    get = receipts_tests.ReceiptHTTPTests.get

    async def test_http_routes_emit_date_assumed_only_from_0_131_0(self):
        no_date = f"{PRIVATE_SHOP}\nMLEKO 1 x 25,00 25,00 A\nSUMA PLN 25,00\nKARTA"
        old_hdr = {**self.headers("alice", origin=True), "X-Hestia-Contract-Version": "0.130.0"}
        new_hdr = {**self.headers("alice", origin=True), "X-Hestia-Contract-Version": "0.131.0"}

        old_parsed = await (await self.post("parse-text", {"text": no_date}, headers=old_hdr)).json()
        self.assertNotIn("date_assumed", old_parsed["draft"])
        old_detail = await (await self.get("detail", old_parsed["receipt_id"], headers=old_hdr)).json()
        self.assertNotIn("date_assumed", old_detail["receipt"])

        new_parsed = await (await self.post("parse-text", {"text": no_date}, headers=new_hdr)).json()
        self.assertIs(new_parsed["draft"]["date_assumed"], True)
        api_contract.BudgetReceiptParseResult.model_validate(new_parsed)

        new_detail = await (await self.get("detail", new_parsed["receipt_id"], headers=new_hdr)).json()
        self.assertIs(new_detail["receipt"]["date_assumed"], True)
        api_contract.BudgetReceiptDetailResult.model_validate(new_detail)

        old_confirm = await (await self.post("confirm", confirm_values(old_parsed), headers=old_hdr)).json()
        self.assertNotIn("date_assumed", old_confirm["receipt"])

        new_confirm = await (await self.post("confirm", confirm_values(new_parsed), headers=new_hdr)).json()
        self.assertIs(new_confirm["receipt"]["date_assumed"], False)
        api_contract.BudgetReceiptConfirmResult.model_validate(new_confirm)


if __name__ == "__main__":
    unittest.main()
