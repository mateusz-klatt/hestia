"""Masked account labels on receipt bank-transaction candidates (contract 0.82.0)."""
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from hestia import api_contract, db
from hestia.budget import account_label, receipt_api
from tests import test_budget_receipts as fixtures
from tests.test_budget_analytics_core import payload

_HEADER = "X-Hestia-Contract-Version"
_SYNTHETIC_IBAN = "PL00 1111 2222 3333 4444 5555 6789"
_SYNTHETIC_IBAN_COMPACT = _SYNTHETIC_IBAN.replace(" ", "")
_OLD_CANDIDATE_KEYS = {
    "account_id", "entry_reference", "amount", "currency", "credit_debit_indicator", "transaction_date",
    "booking_date", "value_date", "merchant_token_hit", "match_strength", "date_distance", "candidate_token",
}


def _identities(*identifiers):
    return json.dumps([{"scheme": "IBAN", "identification": value} for value in identifiers])


class MaskedLabelTests(unittest.TestCase):
    def test_identifier_suffix_is_masked_and_never_the_full_identifier(self):
        label = account_label.masked_identifier_label(_SYNTHETIC_IBAN)
        self.assertEqual(label, account_label.MASK_PREFIX + "6789")
        self.assertNotIn(_SYNTHETIC_IBAN_COMPACT, label)
        self.assertNotIn(_SYNTHETIC_IBAN, label)
        self.assertEqual(account_label.masked_identifier_label("se00-0000-ab12cd"), account_label.MASK_PREFIX + "12CD")

    def test_short_missing_or_invalid_identifiers_have_no_label(self):
        for identifier in (None, 12345678, "", "1234", "12-34-567", "ŁÓDŹ ŻÓŁW ĘĄ 1"):
            self.assertIsNone(account_label.masked_identifier_label(identifier), identifier)
        self.assertEqual(account_label.masked_identifier_label("12345678"), account_label.MASK_PREFIX + "5678")

    def test_imported_masked_suffix_is_preferred_over_identity(self):
        identities = _identities(_SYNTHETIC_IBAN)
        self.assertEqual(account_label.account_label("ab12", identities), account_label.MASK_PREFIX + "AB12")
        for suffix in (None, "", "12", "12345", "12 4", "١٢٣٤"):
            self.assertEqual(account_label.account_label(suffix, identities), account_label.MASK_PREFIX + "6789")
        self.assertIsNone(account_label.account_label(None, None))

    def test_identity_json_falls_back_through_unusable_entries(self):
        for raw in ("not json", "{}", json.dumps({"identification": _SYNTHETIC_IBAN}), "[]",
                    json.dumps(["PL00", {"scheme": "BBAN"}, {"identification": "123"}])):
            self.assertIsNone(account_label.account_label(None, raw), raw)
        mixed = json.dumps(["PL00", {"identification": "123"}, {"identification": "PL00 9999 0000 4321"}])
        self.assertEqual(account_label.account_label(None, mixed), account_label.MASK_PREFIX + "4321")

    def test_empty_account_set_skips_the_query(self):
        session = mock.Mock()
        self.assertEqual(account_label.account_labels(session, set()), {})
        session.execute.assert_not_called()


class _FakeStore:
    def __init__(self, sessions, result):
        self.sessions, self._result = sessions, result

    def bulk_preview(self, owner):
        return self._result


class BulkPreviewLabelTests(unittest.TestCase):
    def test_bulk_preview_rows_are_labelled_only_when_negotiated(self):
        session = mock.MagicMock()
        sessions = mock.MagicMock(return_value=session)
        session.__enter__.return_value = session
        session.execute.return_value = [("account-a", "0042", None), ("account-b", None, None)]

        def rows():
            return {"rows": [{"candidate": {"account_id": "account-a"}}, {"candidate": {"account_id": "account-b"}}],
                    "truncated": False}

        for include, expected in ((False, [None, None]), (True, [account_label.MASK_PREFIX + "0042", None])):
            with mock.patch.object(receipt_api, "_store", return_value=_FakeStore(sessions, rows())):
                result = receipt_api._run("alice", "bulk-preview", {}, b"secret", None,
                                          include_account_label=include)
            self.assertEqual([row["candidate"].get("account_label") for row in result["rows"]], expected)
        with mock.patch.object(receipt_api, "_store", return_value=_FakeStore(sessions, {"rows": [], "truncated": False})):
            empty = receipt_api._run("alice", "bulk-preview", {}, b"secret", None, include_account_label=True)
        self.assertEqual(empty, {"rows": [], "truncated": False})
        self.assertEqual(session.execute.call_count, 1)


class AccountLabelContractTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ReceiptHTTPTests.asyncSetUp
    rows = fixtures.ReceiptHTTPTests.rows
    token = fixtures.ReceiptHTTPTests.token
    headers = fixtures.ReceiptHTTPTests.headers
    post = fixtures.ReceiptHTTPTests.post
    get = fixtures.ReceiptHTTPTests.get

    def _seed(self, *, identities=None, display=None):
        day = "2026-11-19"
        shop = "Fikcjusz Bistro"
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=self.alice_id, entry_reference="synthetic-label", observed_at=123, uncertain=False,
                payload_json=json.dumps(payload(amount="50.30", booking_date=day, remittance_information=[shop])),
            ))
            if identities is not None:
                session.add(db.BudgetAccountIdentity(account_id=self.alice_id, owner="alice",
                                                     identities_json=identities, source="api",
                                                     observed_at=1, version=1))
            if display is not None:
                session.add(db.BudgetAccountDisplay(account_id=self.alice_id, observed_at=1, imported_at=1,
                                                    digest="synthetic-digest", **display))
        return f"{shop}\nPARAGON FISKALNY\n{day}\nDanie 1 x 50,30 50,30 A\nSUMA PLN 50,30\nKARTA PŁATNICZA"

    async def _parse(self, text, contract):
        response = await self.post("parse-text", {"text": text}, headers={**self.headers(origin=True), **contract})
        self.assertEqual(response.status, 200, await response.text())
        result = await response.json()
        api_contract.BudgetReceiptParseResult.model_validate(result)
        return result

    async def _detail(self, identifier, contract):
        response = await self.get("detail", identifier, headers={**self.headers(), **contract})
        self.assertEqual(response.status, 200, await response.text())
        result = await response.json()
        api_contract.BudgetReceiptDetailResult.model_validate(result)
        return result

    async def test_older_clients_keep_the_exact_candidate_shape(self):
        text = self._seed(identities=_identities(_SYNTHETIC_IBAN))
        for contract in ({}, {_HEADER: "0.68.0"}, {_HEADER: "0.81.0"}):
            parsed = await self._parse(text, contract)
            candidate, = parsed["candidates"]
            self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS)
            detail = await self._detail(parsed["receipt_id"], contract)
            self.assertEqual([set(item) for item in detail["candidates"]], [_OLD_CANDIDATE_KEYS])
            self.assertNotIn("6789", json.dumps(detail))

    async def test_current_clients_receive_the_masked_identity_suffix(self):
        text = self._seed(identities=_identities(_SYNTHETIC_IBAN))
        current = {_HEADER: "0.82.0"}
        parsed = await self._parse(text, current)
        candidate, = parsed["candidates"]
        self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS | {"account_label"})
        self.assertEqual(candidate["account_label"], account_label.MASK_PREFIX + "6789")
        self.assertNotIn(_SYNTHETIC_IBAN_COMPACT, json.dumps(parsed))
        detail = await self._detail(parsed["receipt_id"], current)
        self.assertEqual([item["account_label"] for item in detail["candidates"]], [candidate["account_label"]])

        link = {key: candidate[key] for key in ("account_id", "entry_reference", "candidate_token")}
        confirmed = await self.post("confirm", fixtures.confirm_values(parsed, link=link),
                                    headers={**self.headers(origin=True), **current})
        self.assertEqual(confirmed.status, 200, await confirmed.text())
        self.assertNotIn("candidates", await self._detail(parsed["receipt_id"], current))

    async def test_imported_suffix_wins_and_bank_names_are_never_used(self):
        holder = "Synthetic Holder Name"
        text = self._seed(identities=_identities(_SYNTHETIC_IBAN),
                          display={"product": holder, "masked_suffix": "0042"})
        candidate, = (await self._parse(text, {_HEADER: "0.82.0"}))["candidates"]
        self.assertEqual(candidate["account_label"], account_label.MASK_PREFIX + "0042")
        self.assertNotIn(holder, candidate["account_label"])

    async def test_accounts_without_a_safe_identifier_omit_the_label(self):
        text = self._seed(identities=_identities("PL0012"))
        parsed = await self._parse(text, {_HEADER: "0.82.0"})
        candidate, = parsed["candidates"]
        self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS)
        empty = await self._parse("Fikcjusz Bistro\nPARAGON FISKALNY\n2026-11-19\nSUMA PLN 1,00\nGOTÓWKA",
                                  {_HEADER: "0.82.0"})
        self.assertEqual(empty["candidates"], [])


if __name__ == "__main__":
    unittest.main()
