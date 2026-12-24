"""Masked account labels on receipt bank-transaction candidates (contract 0.82.0)."""
import json
import time
import unittest
from unittest import mock

from hestia import api_contract, db
from hestia.budget import account_label, receipt_api, receipt_store
from hestia.budget.account_metadata import apply_account_metadata, parse_account_metadata
from hestia.budget.bank_metadata import apply_account_identity, normalize_account_identity
from tests import test_budget_receipts as fixtures
from tests.test_budget_analytics_core import payload

_HEADER = "X-Hestia-Contract-Version"
_CURRENT = {_HEADER: "0.82.0"}
# Synthetic numbers with valid mod-97 check digits.
_SYNTHETIC_IBAN = "PL16 1111 2222 3333 4444 5555 6789"
_SYNTHETIC_IBAN_COMPACT = _SYNTHETIC_IBAN.replace(" ", "")
_LETTER_IBAN = "GB25 ABCD 0000 1111 2222 33"
_OLD_CANDIDATE_KEYS = {
    "account_id", "entry_reference", "amount", "currency", "credit_debit_indicator", "transaction_date",
    "booking_date", "value_date", "merchant_token_hit", "match_strength", "date_distance", "candidate_token",
}


def _identities(*identifiers):
    return json.dumps([{"scheme": "IBAN", "identification": value} for value in identifiers])


def _iban_account(value):
    return {"account_id": {"iban": value}}


def _bban_account(value):
    return {"account_id": {"other": {"scheme_name": "BBAN", "identification": value}}}


class MaskedLabelTests(unittest.TestCase):
    def test_checksummed_digit_iban_yields_masked_suffix_never_the_full_identifier(self):
        for value in (_SYNTHETIC_IBAN, _SYNTHETIC_IBAN_COMPACT, _SYNTHETIC_IBAN.lower()):
            label = account_label.masked_identifier_label(value)
            self.assertEqual(label, account_label.MASK_PREFIX + "6789")
            self.assertNotIn(_SYNTHETIC_IBAN_COMPACT, label)

    def test_digits_only_numbers_need_eight_digits(self):
        self.assertEqual(account_label.masked_identifier_label("1111-2222 3333"), account_label.MASK_PREFIX + "3333")
        self.assertEqual(account_label.masked_identifier_label("12345678"), account_label.MASK_PREFIX + "5678")
        for identifier in (None, 12345678, "", "1234", "1234567", "12-34-567", "١٢٣٤٥٦٧٨٩"):
            self.assertIsNone(account_label.masked_identifier_label(identifier), identifier)

    def test_letters_outside_iban_country_code_mean_no_label(self):
        bad_checksum = _SYNTHETIC_IBAN_COMPACT.replace("PL16", "PL17")
        for identifier in ("Fictional Jane", "FICTIONALJANE1234", _LETTER_IBAN, bad_checksum, "AB12345678"):
            self.assertIsNone(account_label.masked_identifier_label(identifier), identifier)

    def test_imported_masked_suffix_must_be_four_digits(self):
        identities = _identities(_SYNTHETIC_IBAN_COMPACT)
        self.assertEqual(account_label.account_label("0042", identities), account_label.MASK_PREFIX + "0042")
        for suffix in (None, "", "12", "12345", "12 4", "JANE", "AB12", "١٢٣٤"):
            self.assertEqual(account_label.account_label(suffix, identities), account_label.MASK_PREFIX + "6789")
            self.assertIsNone(account_label.account_label(suffix, None))

    def test_identity_json_falls_back_through_unusable_entries(self):
        for raw in ("not json", "{}", json.dumps({"identification": _SYNTHETIC_IBAN}), "[]",
                    json.dumps(["PL00", {"scheme": "BBAN"}, {"identification": "Fictional Jane"}])):
            self.assertIsNone(account_label.account_label(None, raw), raw)
        mixed = json.dumps(["PL00", {"identification": "Fictional Jane"}, {"identification": "9999 0000 4321"}])
        self.assertEqual(account_label.account_label(None, mixed), account_label.MASK_PREFIX + "4321")

    def test_empty_account_set_skips_the_query(self):
        session = mock.Mock()
        self.assertEqual(account_label.account_labels(session, set()), {})
        session.execute.assert_not_called()


class _FakeStore:
    def __init__(self, sessions, result):
        self.sessions, self._result = sessions, result
        self.bound_owner = "alice"

    def note_bank_text_read(self, operation):
        """The fake has no owner to tell."""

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
        self.assertEqual(session.execute.call_count, 2)  # the snapshot BEGIN (#410) and one label query


class AccountLabelContractTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ReceiptHTTPTests.asyncSetUp
    rows = fixtures.ReceiptHTTPTests.rows
    token = fixtures.ReceiptHTTPTests.token
    headers = fixtures.ReceiptHTTPTests.headers
    post = fixtures.ReceiptHTTPTests.post
    get = fixtures.ReceiptHTTPTests.get

    def _seed(self, *, account=None, display=None):
        day = "2026-11-19"
        shop = "Fikcjusz Bistro"
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=self.alice_id, entry_reference="synthetic-label", observed_at=123, uncertain=False,
                payload_json=json.dumps(payload(amount="50.30", booking_date=day, remittance_information=[shop])),
            ))
            if account is not None:
                # Provider normalization and persistence, as the consent poller applies them.
                patch = normalize_account_identity(account, country="PL")
                self.assertEqual(apply_account_identity(session, self.alice_id, patch, "api", 1), "updated")
            if display is not None:
                now = time.time()
                metadata = parse_account_metadata(
                    {"currency": "PLN", "observed_at": "2026-11-01T00:00:00+00:00", **display},
                    now=now, context={"account_id": self.alice_id},
                )
                self.assertEqual(apply_account_metadata(session, self.alice_id, metadata, now=now), "updated")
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
        text = self._seed(account=_iban_account(_SYNTHETIC_IBAN))
        for contract in ({}, {_HEADER: "0.68.0"}, {_HEADER: "0.81.0"}):
            parsed = await self._parse(text, contract)
            candidate, = parsed["candidates"]
            self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS)
            detail = await self._detail(parsed["receipt_id"], contract)
            self.assertEqual([set(item) for item in detail["candidates"]], [_OLD_CANDIDATE_KEYS])

    async def test_current_clients_receive_the_masked_identity_suffix(self):
        text = self._seed(account=_iban_account(_SYNTHETIC_IBAN))
        current = _CURRENT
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

    async def test_imported_digit_suffix_wins_and_bank_names_are_never_used(self):
        holder = "Synthetic Holder Name"
        text = self._seed(account=_iban_account(_SYNTHETIC_IBAN), display={"product": holder, "masked_suffix": "0042"})
        candidate, = (await self._parse(text, _CURRENT))["candidates"]
        self.assertEqual(candidate["account_label"], account_label.MASK_PREFIX + "0042")

    async def test_name_like_bban_gets_no_label(self):
        text = self._seed(account=_bban_account("Fictional Jane"))
        candidate, = (await self._parse(text, _CURRENT))["candidates"]
        self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS)

    async def test_letters_only_imported_suffix_gets_no_label(self):
        text = self._seed(display={"product": None, "masked_suffix": "JANE"})
        candidate, = (await self._parse(text, _CURRENT))["candidates"]
        self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS)

    async def test_iban_with_letters_in_its_body_gets_no_label(self):
        text = self._seed(account=_iban_account(_LETTER_IBAN))
        candidate, = (await self._parse(text, _CURRENT))["candidates"]
        self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS)
        empty = await self._parse("Fikcjusz Bistro\nPARAGON FISKALNY\n2026-11-19\nSUMA PLN 1,00\nGOTÓWKA", _CURRENT)
        self.assertEqual(empty["candidates"], [])

    async def test_bulk_preview_labels_negotiated_rows(self):
        self._seed(account=_iban_account(_SYNTHETIC_IBAN))
        response = await self.post("bulk-preview", {}, headers={**self.headers(origin=True), **_CURRENT})
        self.assertEqual(response.status, 200, await response.text())
        result = await response.json()
        api_contract.BudgetReceiptBulkPreviewResult.model_validate(result)
        self.assertEqual(result, {"rows": [], "truncated": False})

    async def test_label_lookup_failure_persists_no_draft(self):
        text = self._seed(account=_iban_account(_SYNTHETIC_IBAN))
        with mock.patch.object(receipt_store, "label_candidates", side_effect=RuntimeError("synthetic failure")):
            response = await self.post("parse-text", {"text": text}, headers={**self.headers(origin=True), **_CURRENT})
        self.assertEqual(response.status, 500, await response.text())
        self.assertNotIn("receipt_id", await response.json())
        self.assertEqual(self.rows(db.BudgetReceipt), [])


if __name__ == "__main__":
    unittest.main()
