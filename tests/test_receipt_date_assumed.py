"""Tests for ``date_assumed`` on receipts with an unreadable date (#565)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest

from hestia import api_contract, db
from hestia.budget import receipt_api
from hestia.budget.receipt_store import BudgetReceiptStore
from tests.test_budget_receipts import PRIVATE_SHOP, confirm_values, reference_digest
from tests.test_budget_analytics_store import AnalyticsCase


class ReceiptDateAssumedTests(AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.receipts = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"receipts-only")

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

    def test_response_emits_date_assumed_only_from_0_130_0(self):
        self.now = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc).timestamp()
        parsed = self.receipts.parse_text("owner", self._no_date_text())
        detail = self.receipts.detail("owner", parsed["receipt_id"])
        confirmed = self.receipts.confirm("owner", confirm_values(parsed))
        older = (0, 129, 0)
        current = (0, 130, 0)
        for operation, payload, key in (
            ("parse-text", parsed, "draft"),
            ("detail", detail, "receipt"),
            ("confirm", confirmed, "receipt"),
        ):
            with self.subTest(operation=operation):
                old_resp = receipt_api._response(operation, {**payload, key: dict(payload[key])}, older)
                old_body = json.loads(old_resp.text)
                self.assertNotIn("date_assumed", old_body[key])
                new_resp = receipt_api._response(operation, {**payload, key: dict(payload[key])}, current)
                new_body = json.loads(new_resp.text)
                self.assertIs(new_body[key]["date_assumed"], operation != "confirm")
                if operation == "parse-text":
                    api_contract.BudgetReceiptParseResult.model_validate(new_body)
                else:
                    api_contract.BudgetReceiptDetailResult.model_validate(new_body) if operation == "detail" else (
                        api_contract.BudgetReceiptConfirmResult.model_validate(new_body)
                    )


if __name__ == "__main__":
    unittest.main()
