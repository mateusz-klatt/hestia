"""Synthetic ledger coverage for weak similar-amount receipt suggestions."""
from unittest import mock
from uuid import uuid4

from hestia import db
from hestia.budget.analytics_core import AnalyticsError
from hestia.budget.receipt_parser import ReceiptError
from hestia.budget.receipt_store import BudgetReceiptStore
from tests import test_budget_receipts as fixtures


_DAY = "2026-11-19"
_MERCHANT = "Synthetica Bistro"


class SimilarAmountTests(fixtures.AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.receipts = BudgetReceiptStore(
            self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-near", similar_amount_matching=True,
        )

    def add_receipt(self, total="125", **changes):
        identifier = str(uuid4())
        values = {
            "owner": "owner", "raw_shop_name": _MERCHANT, "document_kind": "receipt", "receipt_kind": "purchase",
            "receipt_date": _DAY, "total_amount": total, "currency": "PLN", "payment_method": None,
            "status": "imported", "source_kind": "email", "version": 1, "created_at": self.now, "updated_at": self.now,
        }
        with self.sessions.begin() as session:
            session.add(db.BudgetReceipt(id=identifier, **(values | changes)))
            session.flush()
            session.add(db.BudgetReceiptLine(
                receipt_id=identifier, owner=changes.get("owner", "owner"), line_no=1, line_kind="other",
                raw_name="Synthetic purchase", raw_name_key="synthetic purchase", quantity="1",
                gross_line_total=total, net_line_total=total,
            ))
        return identifier

    def add_debit(self, reference="near", amount="126.25", *, account="a", day=_DAY, **changes):
        defaults = {
            "amount": amount, "transaction_date": day, "booking_date": day, "value_date": None,
            "remittance_information": [_MERCHANT],
        }
        return self.add_transaction(account, reference, **(defaults | changes))

    def candidates(self, identifier):
        return self.receipts.detail("owner", identifier)["candidates"]

    def confirmation(self, identifier, candidate, **changes):
        detail = self.receipts.detail("owner", identifier)["receipt"]
        link = {key: candidate[key] for key in ("account_id", "entry_reference", "candidate_token")}
        return fixtures.confirm_values(
            {"draft": detail, "receipt_id": identifier, "version": detail["version"]}, link=link, **changes,
        )

    def assert_stale(self, request):
        with self.assertRaises(ReceiptError) as stale:
            self.receipts.confirm("owner", request)
        self.assertEqual((stale.exception.status, stale.exception.code), (409, "budget_receipt_stale_source"))

    def test_distinctive_counterparty_yields_weak_candidate_and_explicit_confirmation(self):
        receipt = self.add_receipt()
        self.add_debit(amount="123.01", remittance_information=["Bistro"], debtor_name=_MERCHANT)
        self.assertEqual(self.candidates(receipt), [])
        self.change_transaction("a", "near", creditor_name=_MERCHANT)
        detail = self.receipts.detail("owner", receipt)
        self.assertFalse(detail["receipt"]["linked"])
        candidate, = detail["candidates"]
        self.assertEqual((candidate["match_rule"], candidate["match_strength"], candidate["amount_delta"]),
                         ("similar_amount", "weak", "-1.99"))
        self.assertTrue(candidate["merchant_token_hit"])

        request = self.confirmation(receipt, candidate)
        self.assertIsNone(request["payment_method"])
        saved = self.receipts.confirm("owner", request)["receipt"]
        self.assertEqual((saved["linked"], saved["payment_method"], saved["total_amount"], saved["linked_entry_ref"]),
                         (True, "unknown", "125", fixtures.reference_digest("near")))

    def test_amount_delta_bounds_are_inclusive_for_both_signs(self):
        for day, total, cases in (
            (_DAY, "125", (("127.50", "2.5"), ("122.50", "-2.5"), ("127.51", None), ("122.49", None))),
            ("2026-09-10", "500", (("505", "5"), ("495", "-5"), ("505.01", None), ("494.99", None))),
            ("2026-10-10", "0", (("0.01", None),)),
        ):
            receipt = self.add_receipt(total, receipt_date=day)
            self.add_debit(day, day=day)
            for amount, expected in cases:
                with self.subTest(total=total, amount=amount):
                    self.change_transaction("a", day, amount=amount)
                    self.assertEqual([item["amount_delta"] for item in self.candidates(receipt)],
                                     [] if expected is None else [expected])

    def test_unrelated_merchant_and_two_matching_near_debits_are_excluded(self):
        receipt = self.add_receipt()
        self.add_debit(remittance_information=["Unrelated Bistro"])
        self.assertEqual(self.candidates(receipt), [])
        self.add_debit("matched", amount="124", account="b")
        candidate, = self.candidates(receipt)
        self.assertEqual(candidate["entry_reference"], fixtures.reference_digest("matched"))
        self.change_transaction("a", "near", remittance_information=[_MERCHANT])
        self.assertEqual(self.candidates(receipt), [])

    def test_invalid_ledger_rows_do_not_hide_a_valid_suggestion(self):
        day = "2026-11-29"
        receipt = self.add_receipt(receipt_date=day)
        self.add_debit(day=day)
        self.add_debit("invalid-day", day="2026-11-31")
        self.add_debit("invalid-amount", day=day, amount="bad")
        self.add_debit("invalid-exact", day=day, amount="125", booking_date="2026-11-31")
        candidate, = self.candidates(receipt)
        self.assertEqual(candidate["entry_reference"], fixtures.reference_digest("near"))
        with mock.patch.object(self.receipts, "_candidate_token", side_effect=AnalyticsError):
            self.assertEqual(self.candidates(receipt), [])

    def test_fx_candidate_keeps_priority(self):
        receipt = self.add_receipt()
        self.add_debit()
        self.add_debit("fx", amount="29.4", currency="EUR",
                       remittance_information=[_MERCHANT, "Original amount: 125.00 PLN"])
        similar, = self.candidates(receipt)
        self.assertEqual(similar["match_rule"], "similar_amount")
        fx, = self.receipts.detail("owner", receipt, include_fx=True)["candidates"]
        self.assertEqual(fx["fx"]["source"], "bank_remittance")
        self.assertNotIn("match_rule", fx)

    def test_near_matches_use_regular_purchase_and_invoice_date_windows(self):
        invoice = self.add_receipt("225", document_kind="invoice", receipt_date="2026-08-04", due_date="2026-08-18")
        purchase = self.add_receipt("225", receipt_date="2026-08-04")
        self.add_debit("invoice-due-plus-10", amount="226", day="2026-08-28")
        self.assertEqual(self.candidates(purchase), [])
        candidate, = self.candidates(invoice)
        self.assertEqual(candidate["entry_reference"], fixtures.reference_digest("invoice-due-plus-10"))
        self.change_transaction("a", "invoice-due-plus-10", transaction_date=None, booking_date="2026-09-02")
        self.assertEqual(self.candidates(invoice), [])

    def test_near_matches_require_a_booked_reliable_pln_debit(self):
        pln = self.add_receipt()
        eur = self.add_receipt(currency="EUR")
        refund = self.add_receipt(receipt_kind="refund")
        self.add_debit()
        for changes in ({"currency": "EUR"}, {"status": "PDNG"}, {"credit_debit_indicator": "CRDT"},
                        {"uncertain": True}):
            with self.subTest(changes=changes):
                defaults = {"currency": "PLN", "status": "BOOK", "credit_debit_indicator": "DBIT", "uncertain": False}
                self.change_transaction("a", "near", **(defaults | changes))
                self.assertEqual(self.candidates(pln), [])
                self.assertEqual(self.candidates(eur), [])
                self.assertEqual(self.candidates(refund), [])

    def test_an_unrelated_owner_cannot_supply_a_candidate_or_compete_with_one(self):
        receipt = self.add_receipt()
        self.add_debit("foreign-near", account="foreign")
        self.assertEqual(self.candidates(receipt), [])
        self.add_debit()
        self.add_receipt("126.25", owner="other")
        candidate, = self.candidates(receipt)
        self.assertEqual(candidate["entry_reference"], fixtures.reference_digest("near"))

    def test_exact_and_round_up_candidates_take_priority_over_similar_amount(self):
        receipt = self.add_receipt("42.95")
        self.add_debit(amount="42.50")
        candidate, = self.candidates(receipt)
        self.assertEqual(candidate["match_rule"], "similar_amount")
        self.add_debit("ceil", amount="43", remittance_information=[f"Card purchase {_MERCHANT}"])
        rounded, = self.candidates(receipt)
        self.assertEqual(rounded["match_rule"], "rounded_up")
        self.add_debit("exact", amount="42.95")
        exact, = self.candidates(receipt)
        self.assertEqual(exact["entry_reference"], fixtures.reference_digest("exact"))
        self.assertNotIn("match_rule", exact)

    def test_undisplayed_exact_claims_still_take_priority(self):
        receipt = self.add_receipt()
        self.add_debit()
        candidate, = self.candidates(receipt)
        request = self.confirmation(receipt, candidate)
        exact = self.add_receipt("126.25", receipt_date="2026-11-16", raw_shop_name="Unrelated Merchant")
        self.assertEqual(self.candidates(exact), [])
        self.assertEqual(self.candidates(receipt), [])
        self.assert_stale(request)

    def test_undisplayed_exact_debit_in_same_receipt_window_blocks_near(self):
        receipt = self.add_receipt()
        self.add_debit()
        candidate, = self.candidates(receipt)
        self.assertEqual(candidate["match_rule"], "similar_amount")
        self.add_debit("hidden-exact", amount="125", day="2026-11-23", remittance_information=["Unrelated Merchant"])
        self.assertEqual(self.candidates(receipt), [])

    def test_competing_round_up_claim_blocks_similar_amount(self):
        receipt = self.add_receipt("50.50")
        self.add_debit(amount="50", remittance_information=[f"Card purchase {_MERCHANT}"])
        candidate, = self.candidates(receipt)
        self.assertEqual(candidate["match_rule"], "similar_amount")
        peer = self.add_receipt("49.75")
        rounded, = self.candidates(peer)
        self.assertEqual(rounded["match_rule"], "rounded_up")
        self.assertEqual(self.candidates(receipt), [])

    def test_blocked_round_up_does_not_reappear_as_similar_amount(self):
        receipt = self.add_receipt("42.95")
        self.add_debit(amount="43", remittance_information=[f"Card purchase {_MERCHANT}"])
        candidate, = self.candidates(receipt)
        self.assertEqual(candidate["match_rule"], "rounded_up")
        self.add_receipt("42.80")
        self.assertEqual(self.candidates(receipt), [])

    def test_new_near_or_exact_debit_makes_confirmation_stale(self):
        receipt = self.add_receipt()
        self.add_debit()
        candidate, = self.candidates(receipt)
        request = self.confirmation(receipt, candidate)
        self.add_debit("second", amount="124")
        self.assertEqual(self.candidates(receipt), [])
        self.assert_stale(request)
        self.change_transaction("a", "second", amount="125")
        exact, = self.candidates(receipt)
        self.assertNotIn("match_rule", exact)
        self.assert_stale(request)
        self.assertFalse(self.receipts.detail("owner", receipt)["receipt"]["linked"])

    def test_confirmation_rechecks_changed_amount_and_date(self):
        receipt = self.add_receipt()
        self.add_debit()
        candidate, = self.candidates(receipt)
        line, = self.confirmation(receipt, candidate)["lines"]
        revised_line = {**line, "gross_line_total": "125.01", "net_line_total": "125.01"}
        for changes in ({"total_amount": "125.01", "lines": [revised_line]}, {"receipt_date": "2026-11-20"}):
            with self.subTest(changes=changes):
                self.assert_stale(self.confirmation(receipt, candidate, **changes))
        saved = self.receipts.confirm("owner", self.confirmation(receipt, candidate, payment_method="card"))["receipt"]
        self.assertTrue(saved["linked"])

    def test_reservation_makes_a_previously_offered_near_debit_unavailable(self):
        receipt = self.add_receipt()
        self.add_debit()
        candidate, = self.candidates(receipt)
        request = self.confirmation(receipt, candidate)
        exact = self.add_receipt("126.25", payment_method="unknown")
        exact_candidate, = self.candidates(exact)
        self.receipts.confirm("owner", self.confirmation(exact, exact_candidate))
        self.assertEqual(self.candidates(receipt), [])
        self.assert_stale(request)
        self.add_debit("another-near", amount="124")
        replacement, = self.candidates(receipt)
        self.assertEqual(replacement["entry_reference"], fixtures.reference_digest("another-near"))
        self.assert_stale(request)
