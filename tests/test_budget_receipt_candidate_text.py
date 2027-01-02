"""What the bank calls the transactions suggested for a receipt (#568), from contract 0.114.0. Synthetic data only.

Who may read these texts is tested in ``test_budget_delegated_access`` and ``test_mcp_receipt_status``.
"""
from __future__ import annotations

import json
import unittest

from hestia import api_contract, db
from hestia.budget.receipt_bank_text import payment_titles, private_text
from hestia.budget.receipt_store import BudgetReceiptStore
from hestia.budget.receipt_transaction_search import ReceiptTransactionSearch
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
        self.add_card(amount="42.91", creditor_name=f"{_SHOP} 1234 5678",
                      remittance_information=["Zakup 2026-12-23 12:34", "karta 4111 1111 1111 1234 Sklep"])
        self.assertEqual(
            self.suggestion(receipt),
            (None, f"{_SHOP} ••••", "Zakup 2026-12-23 12:34\nkarta •••• Sklep"),
        )
        self.change_transaction("a", "card-charge", creditor_name=None, remittance_information=[" "])
        candidate, = self.candidates(receipt)
        self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS)

    def test_grouped_numbers_dates_invoices_and_adversarial_boundaries(self):
        cases = (
            # Grouped 8-11 digit account numbers, PESELs, and masked cards are replaced inline with ••••.
            ("A/C 1234 5678", "A/C ••••"),
            ("NRB 12 3456 7890", "NRB ••••"),
            ("Ref 1234-5678, Sklep", "Ref ••••, Sklep"),
            ("Ref 1234.5678", "Ref ••••"),
            ("A/C ١٢٣٤ ٥٦٧٨", "A/C ••••"),
            ("Sklep Max 1234 5678", "Sklep Max ••••"),
            ("PESEL 440514 01359 Sklep", "PESEL •••• Sklep"),
            ("Płatność kartą 4111 1111 1111 1234 Sklep ABC", "Płatność kartą •••• Sklep ABC"),
            ("Sklep ABC karta 411111******1234 DATA 2026-12-23", "Sklep ABC karta •••• DATA 2026-12-23"),
            ("Sklep ABC karta 4111 xxxx xxxx 1234", "Sklep ABC karta ••••"),
            # Masked cards stay masked across non-standard separators, Unicode mask symbols, and line breaks (#707).
            ("Synthetic card 4111_XXXX_XXXX_1111 note", "Synthetic card •••• note"),
            ("Synthetic card 4111/xxxx/xxxx/1111 note", "Synthetic card •••• note"),
            ("Synthetic 4111·XXXX·XXXX·1111 note", "Synthetic •••• note"),
            ("Synthetic 4111|XXXX|XXXX|1111 note", "Synthetic •••• note"),
            ("Synthetic 4111+XXXX+XXXX+1111 note", "Synthetic •••• note"),
            ("Synthetic 4111~XXXX~XXXX~1111 note", "Synthetic •••• note"),
            ("Synthetic 4111=XXXX=XXXX=1111 note", "Synthetic •••• note"),
            ("Synthetic 4111;XXXX;XXXX;1111 note", "Synthetic •••• note"),
            ("Synthetic 4111\\XXXX\\XXXX\\1111 note", "Synthetic •••• note"),
            ("Synthetic 4111 (XXXX) (XXXX) 1111 note", "Synthetic •••• note"),
            ("Synthetic 4111/****/****/1111 note", "Synthetic •••• note"),
            ("Synthetic 4111∙XXXX∙XXXX∙1111 note", "Synthetic •••• note"),
            ("Synthetic 4111‧XXXX‧XXXX‧1111 note", "Synthetic •••• note"),
            ("Synthetic 4111・XXXX・XXXX・1111 note", "Synthetic •••• note"),
            ("Synthetic 4111／XXXX／XXXX／1111 note", "Synthetic •••• note"),
            ("Synthetic 4111＿XXXX＿XXXX＿1111 note", "Synthetic •••• note"),
            ("Synthetic 4111/11XX/XXXX/1111 note", "Synthetic •••• note"),
            ("Synthetic 4111_11XX_XXXX_1111 note", "Synthetic •••• note"),
            ("Synthetic 4111-XXXX/xxxx_1111 note", "Synthetic •••• note"),
            ("Synthetic 5257,∗∗∗∗ ●●●●;7784 note", "Synthetic •••• note"),
            ("Synthetic 4111 1111;XXXX 1111 note", "Synthetic •••• note"),
            ("Synthetic 4111_XXXX_1111 note", "Synthetic •••• note"),
            ("Synthetic 4111 ×××× ×××× 1111 note", "Synthetic •••• note"),
            ("Synthetic 4111 ∗∗∗∗ ∗∗∗∗ 1111 note", "Synthetic •••• note"),
            ("Synthetic 4111 ●●●● ●●●● 1111 note", "Synthetic •••• note"),
            ("Synthetic 411111######1111 note", "Synthetic •••• note"),
            ("Synthetic 411111______1111 note", "Synthetic •••• note"),
            ("Synthetic 4111 #### #### 1111 note", "Synthetic •••• note"),
            ("Synthetic 4111 ____ ____ 1111 note", "Synthetic •••• note"),
            ("Order # 2026-12-23", "Order # 2026-12-23"),
            ("Ref #1234", "Ref #1234"),
            ("Synthetic 4111\n####\n####\n1111 note", "[usunięto]\n[usunięto]\n[usunięto]\n[usunięto]"),
            ("Synthetic 4111\nXXXX\nXXXX\n1111 note", "[usunięto]\n[usunięto]\n[usunięto]\n[usunięto]"),
            ("Synthetic 4111_XXXX\nXXXX_1111 note", "[usunięto]\n[usunięto]"),
            ("Synthetic 1234-foo-4111_XXXX_XXXX_1111 note", "[usunięto]"),
            ("Synthetic 12-foo-4111_XXXX_XXXX_1111 note", "Synthetic 12-foo-•••• note"),
            ("Przelew PL61 1090 1014 0000 0712 1981 2874 Czynsz", "Przelew •••• Czynsz"),
            ("Przelew GB82 WEST 1234 5698 7654 32 Czynsz", "Przelew •••• Czynsz"),
            ("Przelew GB82/WEST/1234/5698/7654/32 Czynsz", "Przelew •••• Czynsz"),
            # Malformed / non-IBAN prefixes fall through cleanly to digit masking or fail closed on 12+ digits.
            ("Kod PL12 krótki i ZZ12345678", "Kod PL12 krótki i ZZ••••"),
            ("Kod XX12345678", "Kod ••••"),
            ("Glued PL00109010140000071219812874Z", "Glued PL••••Z"),
            ("Glued valid PL61109010140000071219812874Z", "Glued valid ••••Z"),
            ("Bad IBAN GB00 WEST 1234 5698", "Bad IBAN GB00 WEST ••••"),
            ("Bad IBAN GB00 WEST 1234 5698 7654 32", "[usunięto]"),
            ("Bad char GB82 WES! 1234 5698", "Bad char GB82 WES! ••••"),
            ("Bad char GB82 WES! 1234 5698 7654 32", "[usunięto]"),
            ("Bad mask GB82 1234 1234 5698 7654 32", "Bad mask GB••••"),
            ("PL61 1090 1014 0000 0712 1981 2874 ref 1234", "[usunięto]"),
            ("WordPL61 1090 1014 0000 0712 1981 2874", "WordPL••••"),
            ("End P", "End P"),
            # Standalone dates (2000-2099, 2-digit year, Polish r.), times, <=6-digit amounts, NIPs, and invoices stay readable.
            ("Zakup 2026-12-23 12:34", "Zakup 2026-12-23 12:34"),
            ("Zakup 23.12.26 12:34", "Zakup 23.12.26 12:34"),
            ("23.12.2026r.", "23.12.2026r."),
            ("Zakup dnia 23.12.2026 r. 12:34", "Zakup dnia 23.12.2026 r. 12:34"),
            ("(2026-12-23)", "(2026-12-23)"),
            ("Zakup 2026-12-23\n12:34 Sklep", "Zakup 2026-12-23\n12:34 Sklep"),
            ("Zakup 2026-12-23T12:34:56, 42,91 PLN", "Zakup 2026-12-23T12:34:56, 42,91 PLN"),
            ("Zakup dnia 23.12.2026 kwota EUR 19.99", "Zakup dnia 23.12.2026 kwota EUR 19.99"),
            ("Waluta PLN 12.12.2026", "Waluta PLN 12.12.2026"),
            ("Faktura FV/2026/12/0045 z dnia 23/12/2026", "Faktura FV/2026/12/0045 z dnia 23/12/2026"),
            ("FV 1234/2026 Sklep Max 2026-12-23", "FV 1234/2026 Sklep Max 2026-12-23"),
            ("Okres 2026-12-01 do 2026-12-31", "Okres 2026-12-01 do 2026-12-31"),
            ("Sprzedawca NIP: 779-10-11-327 z dnia 23-12-2026", "Sprzedawca NIP: 779-10-11-327 z dnia 23-12-2026"),
            # Invalid or overlapping calendar dates, out-of-range years, and >6-digit amounts are not exempt.
            ("Ref 2026-02-29 i 29.02.2026", "Ref •••• i ••••"),
            ("Ref 1999-12-23 i 2100-12-23", "Ref •••• i ••••"),
            ("Ref 2026-12-2026", "Ref ••••"),
            ("ref PLN 600700800.12", "ref PLN ••••"),
            ("ref 600700800,12 PLN", "ref •••• PLN"),
            # Dates, times, amounts, and NIPs are NOT exempt when adjacent to digits or card-mask tokens across any separator.
            ("Karta 4111 2026-12-23 1234 Sklep", "Karta •••• Sklep"),
            ("Karta 2026-12-23 1234 Sklep", "Karta •••• Sklep"),
            ("Karta 4111****2026-12-23 Sklep", "Karta •••• Sklep"),
            ("Karta 2026-12-23*1234 Sklep", "Karta •••• Sklep"),
            ("Karta xxxx 2026-12-23 Sklep", "Karta •••• Sklep"),
            ("Karta 2026-12-23 xxxx Sklep", "Karta •••• Sklep"),
            ("Karta 4111x2026-12-23 Sklep", "Karta •••• Sklep"),
            ("Karta 2026-12-23x1234 Sklep", "Karta •••• Sklep"),
            ("4111_2026-12-23_1234", "[usunięto]"),
            ("4111;23.12.2026;1234", "[usunięto]"),
            ("Karta 4111 (2026-12-23) 1234", "[usunięto]"),
            ("NIP: 779-10-11-327;4111", "[usunięto]"),
            ("4111+2026-12-23", "[usunięto]"),
            ("23.12.2026r. 1234", "[usunięto]"),
            ("23.12.2026 r. 1234", "[usunięto]"),
            ("Karta 2026-12-23 2026-12-24 Sklep", "Karta •••• Sklep"),
            ("Karta 2026-12-23 12:34 5678 Sklep", "Karta •••• Sklep"),
            ("4111 1111 1111 1111,00 PLN", "•••• PLN"),
            ("NIP: 779-10-11-327 1234", "NIP: ••••"),
            # Ambiguous 12+ original-digit lines/texts and cross-line wrapped numbers fail closed to [usunięto].
            ("4111 abc 1111 def 1111", "[usunięto]"),
            ("4111 abc 1111 1111 def 1234", "[usunięto]"),
            ("١٢٣٤ abc ٥٦٧٨ def ٩٠١٢", "[usunięto]"),
            ("Ref 4405/1401/359", "[usunięto]"),
            ("4111/1111/1111/1234", "[usunięto]"),
            ("4111/1111/1111 1234", "[usunięto]"),
            ("1234 5678 / 9012", "[usunięto]"),
            ("23/12/2026 5678", "[usunięto]"),
            ("Zakup\n4111 abc 1111 def 1111\nDziękujemy", "Zakup\n[usunięto]\nDziękujemy"),
            ("Zakup 4711\n4111 abc 1111 def 1111\nDziękujemy", "[usunięto]"),
            ("4111 abc\n1111 def\n1111", "[usunięto]"),
            ("Karta 4111 abc\n1111 1111\ndef 1234", "[usunięto]"),
            ("Karta 4111 1111 11\n11 1234", "[usunięto]\n[usunięto]"),
            ("12 3456 78\n90 1234 5\n67 8901 2", "[usunięto]\n[usunięto]\n[usunięto]"),
            ("Karta 2026-12-23\n1234", "[usunięto]\n[usunięto]"),
            ("4111\n1111\n1111\n1234", "[usunięto]\n[usunięto]\n[usunięto]\n[usunięto]"),
            ("PL61 10\n90 1014\n0000 07\n12 1981\n2874", "\n".join(["[usunięto]"] * 5)),
            # Length cap, oversized inputs (including linear-time long x-runs), and invisible-only inputs.
            ("x" * 241, "x" * 240),
            ("\n".join(["x" * 500] * 10), ("\n".join(["x" * 500] * 10))[:240]),
            ("a" * 236 + "\n4111 abc 1111 def 1111", "a" * 236),
            ("a" * 229 + "\n4111 abc 1111 def 1111", "a" * 229 + "\n[usunięto]"),
            ("x" * 600, None),
            ("a\n" * 505, None),
            (" \u200b ", None),
            ("\u200b" + _SHOP, _SHOP),
        )
        for value, shown in cases:
            with self.subTest(value=value):
                self.assertEqual(private_text(value), shown)

    def test_a_store_gives_the_texts_only_on_request(self):
        receipt = self.add_receipt()
        self.add_card(amount="42.91", creditor_name=_SHOP)
        plain = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only")
        candidate, = plain.detail("owner", receipt)["candidates"]
        self.assertEqual(set(candidate), _OLD_CANDIDATE_KEYS)
        self.assertEqual(payment_titles({"title": "Zakup 4711"}), ["Zakup 4711"])

    def test_manual_transaction_search_uses_same_grouped_redaction_and_date_rules(self):
        receipt = self.add_receipt()
        self.add_card(
            amount="42.91",
            creditor_name=f"{_SHOP} A/C 1234 5678",
            remittance_information=["Zakup 2026-12-23 12:34", "FV/2026/12/0045"],
        )
        picker = ReceiptTransactionSearch(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only")
        found = picker.search_transactions("owner", {"receipt_id": receipt, "query": "2026-12-23"},
                                           include_picker_details=True)
        item, = found["items"]
        self.assertEqual(item["counterparty"], f"{_SHOP} A/C ••••")
        self.assertEqual(item["title"], "Zakup 2026-12-23 12:34\nFV/2026/12/0045")
        not_leaked = picker.search_transactions("owner", {"receipt_id": receipt, "query": "5678"},
                                                include_picker_details=True)
        self.assertEqual(not_leaked["items"], [])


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
