"""Version negotiation and confirmation of similar-amount receipt candidates."""
import json
import unittest

from hestia import api_contract, db
from tests import test_budget_receipts as fixtures
from tests.test_budget_analytics_core import payload


class SimilarAmountContractTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ReceiptHTTPTests.asyncSetUp
    rows = fixtures.ReceiptHTTPTests.rows
    token = fixtures.ReceiptHTTPTests.token
    headers = fixtures.ReceiptHTTPTests.headers
    post = fixtures.ReceiptHTTPTests.post
    get = fixtures.ReceiptHTTPTests.get

    async def test_parse_detail_and_confirmation_negotiate_similar_amount(self):
        day = "2026-11-19"
        shop = "Fikcjusz Bistro"
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=self.alice_id, entry_reference="synthetic-tip", observed_at=123, uncertain=False,
                payload_json=json.dumps(payload(amount="50.90", booking_date=day, remittance_information=[shop])),
            ))
        text = f"{shop}\nPARAGON FISKALNY\n{day}\nDanie 1 x 50,30 50,30 A\nSUMA PLN 50,30\nKARTA PŁATNICZA"
        header = "X-Hestia-Contract-Version"
        legacy = {header: "0.73.0"}
        previous = {header: "0.74.0"}
        current = {header: "0.75.0"}
        for headers in ({}, legacy, previous):
            older = await self.post("parse-text", {"text": text}, headers={**self.headers(origin=True), **headers})
            self.assertEqual(older.status, 200, await older.text())
            self.assertEqual((await older.json())["candidates"], [])
        parsed = await self.post("parse-text", {"text": text}, headers={**self.headers(origin=True), **current})
        self.assertEqual(parsed.status, 200, await parsed.text())
        draft = await parsed.json()
        self.assertFalse(draft["draft"]["linked"])
        api_contract.BudgetReceiptParseResult.model_validate(draft)
        candidate, = draft["candidates"]
        self.assertEqual((candidate["match_rule"], candidate["match_strength"], candidate["amount_delta"]),
                         ("similar_amount", "weak", "0.6"))

        identifier = draft["receipt_id"]
        for contract, expected in (({}, []), (legacy, []), (previous, []), (current, ["0.6"])):
            response = await self.get("detail", identifier, headers={**self.headers(), **contract})
            self.assertEqual(response.status, 200, await response.text())
            detail = await response.json()
            api_contract.BudgetReceiptDetailResult.model_validate(detail)
            self.assertEqual([item["amount_delta"] for item in detail["candidates"]], expected)

        link = {key: candidate[key] for key in ("account_id", "entry_reference", "candidate_token")}
        values = fixtures.confirm_values(draft, link=link)
        for contract in (legacy, previous):
            old_confirm = await self.post("confirm", values, headers={**self.headers(origin=True), **contract})
            self.assertEqual(old_confirm.status, 400, await old_confirm.text())
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=self.alice_id, entry_reference="synthetic-second-tip", observed_at=123, uncertain=False,
                payload_json=json.dumps(payload(amount="50.95", booking_date=day, remittance_information=[shop])),
            ))
        response = await self.post("confirm", values, headers={**self.headers(origin=True), **current})
        self.assertEqual(response.status, 409, await response.text())
        self.assertEqual((await response.json())["error"], "budget_receipt_stale_source")
        with self.sessions.begin() as session:
            session.delete(session.get(db.BudgetTransaction, (self.alice_id, "synthetic-second-tip")))
        response = await self.post("confirm", values, headers={**self.headers(origin=True), **current})
        self.assertEqual(response.status, 200, await response.text())
        self.assertTrue((await response.json())["receipt"]["linked"])
