"""What the bank calls the transactions suggested for a receipt (#568), from contract 0.114.0. Synthetic data only.

Who may read these texts is tested in ``test_budget_delegated_access`` and ``test_mcp_receipt_status``.
"""
from __future__ import annotations

import json
import unittest

from hestia import api_contract, db
from hestia.budget.receipt_bank_text import private_text
from hestia.budget.receipt_store import BudgetReceiptStore
from tests import test_budget_receipts as fixtures
from tests.test_budget_analytics_core import payload
from tests.test_budget_receipt_account_label import _OLD_CANDIDATE_KEYS
from tests.test_budget_receipt_match_rules import _SHOP, ReceiptMatchCase

_NEW = api_contract.RECEIPT_CANDIDATE_TEXT_VERSION_LABEL
_TITLE = "Płatność kartą, zakup 4711"


class SuggestionTextTests(ReceiptMatchCase):
    def setUp(self):
        super().setUp()
        self.receipts = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only",
                                           similar_amount_matching=True, candidate_texts=True)

    def suggestion(self, receipt):
        candidate, = self.candidates(receipt)
        return candidate.get("match_rule"), candidate.get("counterparty"), candidate.get("title")

    def test_every_kind_of_suggestion_says_what_the_payment_is(self):
        receipt = self.add_receipt()
        self.add_card(creditor_name=f"{_SHOP} Centre", title=_TITLE)
        for amount, rule in (("42.91", None), ("43.00", "rounded_up"), ("43.50", "similar_amount")):
            with self.subTest(rule=rule):
                self.change_transaction("a", "card-charge", amount=amount)
                self.assertEqual(self.suggestion(receipt), (rule, f"{_SHOP} Centre", _TITLE))
        # The details that the bank sends later know the name better than the transaction itself.
        self.metadata("a", "card-charge", {"creditor_name": f"{_SHOP} Depot"})
        self.assertEqual(self.suggestion(receipt), ("similar_amount", f"{_SHOP} Depot", _TITLE))

    def test_a_refund_names_the_shop_that_paid_and_not_the_account_holder(self):
        receipt = self.add_receipt(receipt_kind="refund")
        self.add_card(amount="42.91", credit_debit_indicator="CRDT", debtor_name=_SHOP,
                      creditor_name="Synthetic Holder", title="Zwrot 4711")
        self.assertEqual(self.suggestion(receipt), (None, _SHOP, "Zwrot 4711"))
        self.change_transaction("a", "card-charge", debtor_name=None)
        self.assertEqual(self.suggestion(receipt), (None, None, "Zwrot 4711"))

    def test_long_numbers_are_masked_and_a_missing_text_is_left_out(self):
        receipt = self.add_receipt()
        self.add_card(amount="42.91", creditor_name=f"{_SHOP} 12345678",
                      remittance_information=["Zakup", "karta 123456789"])
        self.assertEqual(self.suggestion(receipt), (None, f"{_SHOP} ••••", "Zakup\nkarta ••••"))
        self.change_transaction("a", "card-charge", creditor_name=None, remittance_information=[" "])
        candidate, = self.candidates(receipt)
        self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS)

    def test_a_text_is_hidden_as_a_whole_for_many_digits_and_never_too_long(self):
        for value, shown in (("Zakup 2026-12-23 12:34", "[usunięto]"), ("x" * 241, "x" * 240), (" \u200b ", None),
                             ("\u200b" + _SHOP, _SHOP)):
            with self.subTest(value=value):
                self.assertEqual(private_text(value), shown)

    def test_a_store_gives_the_texts_only_on_request(self):
        receipt = self.add_receipt()
        self.add_card(amount="42.91", creditor_name=_SHOP)
        plain = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only")
        candidate, = plain.detail("owner", receipt)["candidates"]
        self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS)


class ContractVersionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ReceiptHTTPTests.asyncSetUp
    rows = fixtures.ReceiptHTTPTests.rows
    token = fixtures.ReceiptHTTPTests.token
    headers = fixtures.ReceiptHTTPTests.headers
    post = fixtures.ReceiptHTTPTests.post
    get = fixtures.ReceiptHTTPTests.get

    async def answer(self, operation, argument, version, model):
        contract = {} if version is None else {"X-Hestia-Contract-Version": version}
        response = await (self.get if operation == "detail" else self.post)(
            operation, argument, headers={**self.headers(origin=True), **contract})
        self.assertEqual(response.status, 200, await response.text())
        result = await response.json()
        model.model_validate(result)
        return result

    async def test_only_clients_that_name_this_version_get_the_texts(self):
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=self.alice_id, entry_reference="suggested", observed_at=123, uncertain=False,
                payload_json=json.dumps(payload(amount="100", creditor_name="BIEDRONKA Centre",
                                                remittance_information=[_TITLE])),
            ))

        def check(version, candidate):
            texts = {name: candidate.pop(name) for name in ("counterparty", "title") if name in candidate}
            self.assertEqual(texts, {"counterparty": "BIEDRONKA Centre", "title": _TITLE} if version == _NEW else {})
            self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS)

        text = {"text": fixtures.receipt_text()}
        first = await self.answer("parse-text", text, None, api_contract.BudgetReceiptParseResult)
        # The preview needs a debit that no other receipt wants, so the other drafts come after it.
        for version in ("0.73.0", "0.82.0", "0.113.0", _NEW):
            with self.subTest(operation="bulk-preview", version=version):
                preview = await self.answer("bulk-preview", {}, version, api_contract.BudgetReceiptBulkPreviewResult)
                row, = preview["rows"]
                check(version, row["candidate"])
        for version in (None, "0.68.0", "0.110.0", "0.113.0", _NEW):
            with self.subTest(operation="detail", version=version):
                detail = await self.answer("detail", first["receipt_id"], version, api_contract.BudgetReceiptDetailResult)
                check(version, *detail["candidates"])
            with self.subTest(operation="parse-text", version=version):
                parsed = await self.answer("parse-text", text, version, api_contract.BudgetReceiptParseResult)
                check(version, *parsed["candidates"])


if __name__ == "__main__":
    unittest.main()
