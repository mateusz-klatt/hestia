"""Suggestions for a receipt when a debit elsewhere has the same amount (#568). Synthetic data only."""
import unittest
from datetime import UTC, datetime

from hestia import db
from hestia.budget.receipt_bulk import ReceiptBulkPreview
from hestia.budget.receipt_match_rules import withdraws_cash
from hestia.budget.receipt_store import BudgetReceiptStore
from hestia.budget.receipt_transaction_search import ReceiptTransactionSearch
from tests import test_budget_receipts as fixtures
from tests.test_budget_receipt_match_rules import ReceiptMatchCase

_DAY = "2026-11-19"
_LATER = "2026-11-21"
_TAXI = "Synthetica Transit"
_BAKERY = "Płatność kartą Fikcyjna Piekarnia"
_CASH = ["Fikcyjny Szpital", "BLIK WYPŁATA ATM KRAJOWY"]


class CashTextTests(unittest.TestCase):
    def test_cash_is_recognised_by_code_or_text(self):
        for lines, code, expected in (
            (["BLIK WYPŁATA ATM KRAJOWY"], None, True),
            (["Fikcyjny Szpital", "BLIK PROW. WYPŁATA ATM KRAJOWY"], None, True),
            (["Wypłata gotówki BLIK 19.11.2026"], None, True),
            (["Wypłata w bankomacie - kod mobilny"], None, True),
            (["WYPŁATA", "KARTA 0123"], None, True),
            (["ATM withdrawal"], None, True),
            (["Cash advance"], None, True),
            (["Płatność BLIK Fikcyjny Szpital"], None, False),
            (["Zakup z wypłatą gotówki"], None, False),
            (["Płatność kartą", "Sklep Wypłata"], None, False),
            (["Wypłata wynagrodzenia"], None, False),
            (["Bankomat Bistro"], None, False),
            ([None], None, False),
            (None, None, False),
            (["Fikcyjny Szpital"], "6011", True),
            (["Fikcyjny Bank"], "6010", True),
            (["BLIK WYPŁATA ATM KRAJOWY"], "5411", False),
        ):
            with self.subTest(lines=lines, code=code):
                self.assertEqual(withdraws_cash(lines, code), expected)


class WrongShopCase(ReceiptMatchCase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 11, 23, tzinfo=UTC).timestamp()

    def summary(self, identifier):
        return [(item["entry_reference"], item["match_strength"], item["merchant_token_hit"], item.get("match_rule"))
                for item in self.candidates(identifier)]

    def confirm(self, identifier, candidate):
        return self.receipts.confirm("owner", self.confirmation(identifier, candidate))["receipt"]


class SameAmountElsewhereTests(WrongShopCase):
    """A receipt of 23.40, the taxi's own debit of 24.00, and a bakery that took 23.40 two days later."""

    def setUp(self):
        super().setUp()
        self.receipt = self.add_receipt(total_amount="23.40", receipt_date=_DAY)
        self.add_card("bakery", day=_LATER, amount="23.40", title=_BAKERY)
        self.add_card("taxi", day=_DAY, amount="24.00")

    def test_the_debit_in_the_right_shop_comes_first(self):
        self.assertEqual(self.summary(self.receipt), [
            (fixtures.reference_digest("taxi"), "medium", True, "rounded_up"),
            (fixtures.reference_digest("bakery"), "none", False, None),
        ])

    def test_a_person_can_confirm_the_round_up(self):
        saved = self.confirm(self.receipt, self.candidates(self.receipt)[0])
        self.assertEqual((saved["linked"], saved["rounding_delta"]), (True, "0.6"))

    def test_a_person_can_confirm_the_exact_amount(self):
        saved = self.confirm(self.receipt, self.candidates(self.receipt)[1])
        self.assertTrue(saved["linked"])
        self.assertNotIn("rounding_delta", saved)

    def test_a_round_up_elsewhere_stays_hidden(self):
        self.change_transaction("a", "taxi", remittance_information=["Płatność kartą Fikcyjna Stacja"])
        self.assertEqual(self.summary(self.receipt), [(fixtures.reference_digest("bakery"), "none", False, None)])

    def test_the_exact_amount_in_the_right_shop_still_wins(self):
        self.change_transaction("a", "bakery", remittance_information=[f"Płatność kartą {_TAXI}"])
        self.assertEqual(self.summary(self.receipt), [(fixtures.reference_digest("bakery"), "distinctive", True, None)])

    def test_the_list_of_certain_matches_leaves_the_receipt_out(self):
        preview = ReceiptBulkPreview(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only", actor="owner")
        self.assertEqual(preview.bulk_preview("owner")["rows"], [])
        # Two such purchases hide each other, so the round-up is the only suggestion. A person still has to decide.
        self.add_card("newsstand", day=_DAY, amount="23.40", title="Płatność kartą Fikcyjny Kiosk")
        self.assertEqual(len(self.candidates(self.receipt)), 1)
        self.assertEqual(preview.bulk_preview("owner")["rows"], [])
        for reference in ("bakery", "newsstand"):
            self.change_transaction("a", reference, amount="99")
        self.assertEqual(len(preview.bulk_preview("owner")["rows"]), 1)


class CashWithdrawalTests(WrongShopCase):
    def add_cash(self, amount, reference="cash", **changes):
        self.add_card(reference, day=_DAY, amount=amount, **({"remittance_information": _CASH} | changes))

    def test_cash_is_never_suggested(self):
        for amount, purchase, strength, receipt in (
            ("200", [_BAKERY], "none", {}),
            ("300", ["PŁATNOŚĆ BLIK"], "generic", {"gateway": "BLIK", "payment_method": None}),
            ("400", ["Płatność kartą Fikcyjny Szpital"], "distinctive", {"raw_shop_name": "Fikcyjny Szpital"}),
        ):
            with self.subTest(amount=amount):
                identifier = self.add_receipt(total_amount=amount, **receipt)
                self.add_cash(amount, amount)
                self.assertEqual(self.candidates(identifier), [])
                self.change_transaction("a", amount, remittance_information=purchase)
                self.assertEqual([item["match_strength"] for item in self.candidates(identifier)], [strength])

    def test_the_banks_category_code_decides_before_its_text(self):
        identifier = self.add_receipt(total_amount="200")
        self.add_cash("200", remittance_information=["Fikcyjny Szpital"])
        self.assertEqual(self.summary(identifier), [(fixtures.reference_digest("cash"), "none", False, None)])
        self.metadata("a", "cash", {"mcc": "6011"})
        self.assertEqual(self.candidates(identifier), [])
        for payload_json, fingerprint, shown in (
            ('{"mcc": "5411"}', self.fingerprint("a", "cash"), 1),
            ('{"mcc": "6011"}', "0" * 64, 1),  # It belongs to an older version of the transaction.
            ("[]", self.fingerprint("a", "cash"), 1),
        ):
            with self.subTest(payload_json=payload_json, fingerprint=fingerprint):
                with self.sessions.begin() as session:
                    row = session.get(db.BudgetTransactionMetadata, (self.accounts["a"], "cash"))
                    row.payload_json, row.ledger_fingerprint = payload_json, fingerprint
                self.assertEqual(len(self.candidates(identifier)), shown)

    def test_cash_does_not_hide_the_right_debit(self):
        identifier = self.add_receipt(total_amount="23.40", receipt_date=_DAY)
        self.add_card("taxi", day=_DAY, amount="24.00")
        self.add_cash("23.40")
        taxi = (fixtures.reference_digest("taxi"), "strong", True, "rounded_up")
        self.assertEqual(self.summary(identifier), [taxi])
        # The bank's code is the only sign that this rounded debit is cash.
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts["b"]).kind = "credit_card"
        self.add_cash("24.00", "machine", account="b", remittance_information=[_TAXI])
        self.assertEqual(self.candidates(identifier), [])
        self.metadata("b", "machine", {"mcc": "6011"})
        self.assertEqual(self.summary(identifier), [taxi])

    def test_cash_does_not_hide_a_similar_amount(self):
        store = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only",
                                   similar_amount_matching=True)
        identifier = self.add_receipt(total_amount="125", receipt_date=_DAY)
        self.add_card("taxi", day=_DAY, amount="126.25")
        self.add_cash("125")
        candidate, = store.detail("owner", identifier)["candidates"]
        self.assertEqual((candidate["match_rule"], candidate["amount"]), ("similar_amount", "126.25"))

    def test_cash_does_not_count_as_another_receipts_own_debit(self):
        first = self.add_receipt(total_amount="18.75", receipt_date="2026-11-13")
        self.add_receipt(total_amount="18.75", receipt_date="2026-11-17")
        self.add_card("shared", day="2026-11-15", amount="18.75", title=_BAKERY)
        self.add_cash("18.75", transaction_date=_DAY)
        self.assertEqual(self.candidates(first), [])
        self.change_transaction("a", "cash", remittance_information=[_BAKERY])
        self.assertEqual(self.summary(first), [(fixtures.reference_digest("shared"), "none", False, None)])

    def test_cash_is_not_split_between_receipts(self):
        first, _ = (self.add_receipt(total_amount=amount, status="confirmed") for amount in ("120", "80"))
        self.add_cash("200")
        self.assertEqual(self.receipts.group_candidates("owner", {"receipt_id": first})["proposals"], [])
        self.change_transaction("a", "cash", remittance_information=[_BAKERY])
        self.assertEqual(len(self.receipts.group_candidates("owner", {"receipt_id": first})["proposals"]), 1)

    def test_cash_can_be_linked_by_hand_and_stays_linked(self):
        identifier = self.add_receipt(total_amount="200")
        self.add_cash("200")
        search = ReceiptTransactionSearch(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only")
        found, = search.search_transactions("owner", {"receipt_id": identifier, "wide": True})["items"]
        detail = self.receipts.detail("owner", identifier)["receipt"]
        saved = search.confirm_manual("owner", fixtures.confirm_values(
            {"draft": detail, "receipt_id": identifier, "version": detail["version"]}, link={"transaction_id": found["id"]},
        ))
        self.assertTrue(saved["receipt"]["linked"])
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, identifier).status = "needs_review"
        self.assertEqual([item["entry_reference"] for item in self.candidates(identifier)],
                         [fixtures.reference_digest("cash")])


if __name__ == "__main__":
    unittest.main()
