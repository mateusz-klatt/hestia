"""Late document IDs and card round-ups against a synthetic ledger."""
from __future__ import annotations

import json
import re
import unittest
from datetime import date, timedelta
from unittest import mock
from uuid import uuid4

from sqlalchemy import event

from hestia import api_contract, db
from hestia.budget import receipt_api, receipt_match_rules
from hestia.budget.analytics_core import AnalyticsError, financial_fingerprint
from hestia.budget.gmail_card_match import _payment_matches
from hestia.budget.gmail_store import GATEWAY_REF_DOMAIN, digest
from hestia.budget.receipt_match_rules import (
    invoice_number_pattern, remittance_has_invoice_number, rounding_delta, stored_rounding_delta,
)
from hestia.budget.receipt_parser import ReceiptError
from hestia.budget.receipt_reconcile import reconcile_receipt_links
from hestia.budget.receipt_store import BudgetReceiptStore
from hestia.budget.receipt_transaction_search import ReceiptTransactionSearch
from tests import test_budget_receipts as fixtures
from tests.test_budget_analytics_core import payload

_SHOP = "Synthetica Transit"
_REFERENCE_KEY = b"synthetic-reference-only"
_INVOICE_NUMBER = "Sy/482-A"
_INVOICE_DATE = "2026-08-04"
_DUE_DATE = "2026-08-20"
_LATE_DATE = "2026-09-20"
_CARD_DATE = "2026-11-19"
_RIDE_DATE = "2026-11-19"
_RIDE_TEXT = "Fikcyjna Przejazd"


class RuleTests(unittest.TestCase):
    def test_invoice_number_uses_alphanumeric_boundaries(self):
        self.assertIsNone(invoice_number_pattern(None))
        self.assertIsNone(invoice_number_pattern("48-21"))
        pattern = invoice_number_pattern(_INVOICE_NUMBER)
        for remittance, expected in (
            (["SY482A"], True),
            (["Payment: s y.482 / a"], True),
            (["XSY482A9"], False),
            (["SY482A9"], False),
            ([""], False),
            ([None], False),
            ("SY482A", False),
        ):
            with self.subTest(remittance=remittance):
                self.assertEqual(remittance_has_invoice_number(pattern, {
                    "remittance_information": remittance,
                }), expected)

    def test_decimal_rounding_bounds(self):
        for total, bank, expected in (
            ("42.91", "43", "0.09"), ("42.01", "43", "0.99"), ("42.009", "43", None),
            ("43", "43", None), ("42", "43", None), ("43.03", "43", None),
            ("42.91", "43.01", None), ("0", "1", None),
        ):
            with self.subTest(total=total, bank=bank):
                self.assertEqual(rounding_delta(total, bank), expected)

    def test_round_up_card_debit_vetoes_non_card_phrases_anywhere_in_remittance(self):
        for description, expected in (
            ("Sklep Przelew - Płatność kartą", False),
            ("Jan BLIK | Transakcja kartą", False),
            ("Sklep Polecenie zapłaty; Płatność kartą", False),
            ("Sklep Zlecenie stałe - Płatność kartą", False),
            ("Sklep Wpłata | Transakcja kartą", False),
            ("Sklep Cash advance; Płatność kartą", False),
            ("MERCHANT - Płatność kartą", True),
        ):
            with self.subTest(description=description):
                self.assertEqual(receipt_match_rules.round_up_card_debit(None, "current", [description]), expected)

    def test_stored_rounding_delta_is_optional_and_requires_valid_evidence(self):
        for evidence in (None, "{", "[]", "{}", '{"rounding_delta": 0.09}'):
            with self.subTest(evidence=evidence):
                self.assertIsNone(stored_rounding_delta(evidence))
        self.assertEqual(stored_rounding_delta('{"rounding_delta": "0.09"}'), "0.09")

    def test_old_confirm_contract_omits_rounding_delta(self):
        response = receipt_api._response("confirm", {
            "receipt": {"rounding_delta": "0.09", "total_amount": "42.91"},
        }, (0, 67, 0))
        self.assertEqual(json.loads(response.body), {"receipt": {"total_amount": "42.91"}})


class ReceiptMatchCase(fixtures.AnalyticsCase):
    """Receipts and card debits for tests of the suggestions."""

    def setUp(self):
        super().setUp()
        self.receipts = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only",
                                           ref_hmac_secret=_REFERENCE_KEY)

    def add_receipt(self, **overrides):
        identifier = str(uuid4())
        values = dict(
            id=identifier, owner="owner", raw_shop_name=_SHOP, document_kind="receipt", receipt_kind="purchase",
            receipt_date=_CARD_DATE, total_amount="42.91", currency="PLN", payment_method="card", status="imported",
            source_kind="email", version=1, created_at=self.now, updated_at=self.now,
        )
        values.update(overrides)
        with self.sessions.begin() as session:
            session.add(db.BudgetReceipt(**values))
            session.flush()
            session.add(db.BudgetReceiptLine(
                receipt_id=identifier, owner="owner", line_no=1, line_kind="other", raw_name="Synthetic document",
                raw_name_key="synthetic document", quantity="1", gross_line_total=values["total_amount"],
                net_line_total=values["total_amount"],
            ))
        return identifier

    def add_card(self, reference="card-charge", *, day="2026-11-20", account="a", title=None, **changes):
        self.add_transaction(account, reference, **dict(
            amount="43.00", transaction_date=day, booking_date=day, value_date=day,
            remittance_information=[title or f"Płatność kartą {_SHOP}"],
        ) | changes)

    def candidates(self, identifier):
        return self.receipts.detail("owner", identifier)["candidates"]

    def confirmation(self, identifier, candidate):
        detail = self.receipts.detail("owner", identifier)["receipt"]
        link = {key: candidate[key] for key in ("account_id", "entry_reference", "candidate_token")}
        return fixtures.confirm_values({"draft": detail, "receipt_id": identifier, "version": detail["version"]}, link=link)


class ReceiptMatchTests(ReceiptMatchCase):
    def test_fx_candidate_uses_the_regular_invoice_window(self):
        identifier = self.add_receipt(
            document_kind="invoice", invoice_number=_INVOICE_NUMBER, receipt_date=_INVOICE_DATE, due_date=_DUE_DATE,
        )
        remittance = [_SHOP, _INVOICE_NUMBER, "Original amount: 42.91 PLN"]
        self.add_transaction(
            "a", "fx-regular", amount="9.35", currency="EUR", booking_date=None,
            transaction_date=None, value_date="2026-09-03", remittance_information=remittance,
        )
        self.add_transaction(
            "a", "fx-late", amount="9.35", currency="EUR", booking_date=_LATE_DATE,
            transaction_date=None, value_date=None, remittance_information=remittance,
        )
        self.assertEqual(self.candidates(identifier), [])
        candidate, = self.receipts.detail("owner", identifier, include_fx=True)["candidates"]
        self.assertEqual(candidate["entry_reference"], fixtures.reference_digest("fx-regular"))
        self.assertEqual((candidate["match_strength"], candidate["fx"]["source"]), ("id", "bank_remittance"))

    def test_late_invoice_id_requires_exact_amount(self):
        identifier = self.add_receipt(document_kind="invoice", payment_method="unknown", invoice_number=_INVOICE_NUMBER,
                                      receipt_date=_INVOICE_DATE, due_date=_DUE_DATE, total_amount="156.82")
        self.add_transaction("a", "late-transfer", amount="156.82", booking_date=None, value_date=None,
                             transaction_date="2026-12-18", remittance_information=["sY 482.a"])
        candidate, = self.candidates(identifier)
        self.assertEqual(candidate["match_strength"], "id")
        self.assertEqual(candidate["entry_reference"], fixtures.reference_digest("late-transfer"))
        old_store = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"legacy-synthetic",
                                       extended_matching=False)
        self.assertEqual(old_store.detail("owner", identifier)["candidates"], [])
        request = self.confirmation(identifier, candidate)

        for remit, amount in ((["Synthetic transfer"], "156.82"), (["SY482A"], "156.81")):
            with self.subTest(remit=remit, amount=amount):
                self.change_transaction("a", "late-transfer", remittance_information=remit, amount=amount)
                self.assertEqual(self.candidates(identifier), [])

        self.change_transaction("a", "late-transfer", remittance_information=["4821"], amount="156.82")
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, identifier).invoice_number = "4821"
        self.assertEqual(self.candidates(identifier), [])
        self.change_transaction("a", "late-transfer", remittance_information=["sY 482.a"])
        with self.assertRaises(ReceiptError) as stale:
            self.receipts.confirm("owner", request)
        self.assertEqual(stale.exception.code, "budget_receipt_stale_source")

        self.change_transaction("a", "late-transfer", remittance_information=["SY482A"])
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, identifier).invoice_number = _INVOICE_NUMBER
        candidate, = self.candidates(identifier)
        saved = self.receipts.confirm("owner", self.confirmation(identifier, candidate))["receipt"]
        self.assertTrue(saved["linked"])
        self.assertEqual(saved["total_amount"], "156.82")

    def test_invoice_id_window_boundaries(self):
        identifier = self.add_receipt(document_kind="invoice", invoice_number=_INVOICE_NUMBER,
                                      receipt_date=_INVOICE_DATE, due_date=_DUE_DATE)
        self.add_transaction("a", "receipt-ref", amount="42.91", remittance_information=[_INVOICE_NUMBER])
        for day, present in (("2026-08-01", True), ("2026-07-31", False),
                             ("2026-12-18", True), ("2026-12-19", False)):
            with self.subTest(day=day):
                self.change_transaction("a", "receipt-ref", booking_date=day, value_date=day)
                self.assertEqual([c["match_strength"] for c in self.candidates(identifier)], ["id"] if present else [])

    def test_late_existing_gateway_reference(self):
        provider_ref = "P24-SYN-654-321"
        identifier = self.add_receipt(
            document_kind="invoice", receipt_date=_INVOICE_DATE, due_date=_DUE_DATE, gateway="p24",
            gateway_ref_hmac=digest(_REFERENCE_KEY, GATEWAY_REF_DOMAIN, provider_ref), fee_amount="1",
        )
        self.add_transaction("a", "late-gateway", amount="41.91", booking_date=_LATE_DATE, value_date=_LATE_DATE,
                             remittance_information=[provider_ref])
        self.assertEqual(self.candidates(identifier), [])
        self.change_transaction("a", "late-gateway", amount="42.91")
        self.assertEqual(self.candidates(identifier), [])
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, identifier).invoice_number = _INVOICE_NUMBER
        candidate, = self.candidates(identifier)
        self.assertEqual(candidate["match_strength"], "id")
        self.assertTrue(self.receipts.confirm("owner", self.confirmation(identifier, candidate))["receipt"]["linked"])

    def test_short_gateway_reference_does_not_widen_window(self):
        short_ref = "54321"
        identifier = self.add_receipt(
            document_kind="invoice", invoice_number=_INVOICE_NUMBER, receipt_date=_INVOICE_DATE,
            due_date=_DUE_DATE, gateway="payu",
            gateway_ref_hmac=digest(_REFERENCE_KEY, GATEWAY_REF_DOMAIN, short_ref),
        )
        self.add_transaction("a", "short-gateway", amount="42.91", booking_date=_LATE_DATE, value_date=_LATE_DATE,
                             remittance_information=[f"PayU {short_ref}"])
        self.assertEqual(self.candidates(identifier), [])
        self.change_transaction("a", "short-gateway", booking_date=_DUE_DATE, value_date=_DUE_DATE)
        candidate, = self.candidates(identifier)
        self.assertEqual(candidate["match_strength"], "id")

    def test_invoice_date_filters_and_party_name_query_count(self):
        provider_ref = "P24-SYN-654-321"
        identifier = self.add_receipt(
            document_kind="invoice", invoice_number=_INVOICE_NUMBER, receipt_date=_INVOICE_DATE, due_date=_DUE_DATE,
            gateway="p24", gateway_ref_hmac=digest(_REFERENCE_KEY, GATEWAY_REF_DOMAIN, provider_ref),
        )
        late = self.add_transaction("a", "late-with-metadata", amount="42.91", booking_date="2027-01-02",
                                    value_date=_LATE_DATE, remittance_information=["Synthetic transfer"])
        with self.sessions.begin() as session:
            session.add(db.BudgetTransactionMetadata(
                account_id=self.accounts["a"], entry_reference="late-with-metadata", owner="owner",
                ledger_fingerprint=financial_fingerprint(late), payload_json=json.dumps({"creditor_name": provider_ref}),
                source="api", observed_at=self.now, version=1,
            ))
        statements = []

        def record(_conn, _cursor, statement, parameters, _context, _executemany):
            if statement.startswith("SELECT") and (
                "FROM budget_transactions" in statement or "budget_transaction_metadata" in statement
            ):
                statements.append((statement, parameters))

        event.listen(self.engine, "before_cursor_execute", record)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", record)

        def match_and_check_sql(*, wide):
            statements.clear()
            candidates = self.candidates(identifier)
            self.assertEqual(len(statements), 3 if wide else 2)
            for sql, _ in statements:
                self.assertIn("LEFT OUTER JOIN budget_transaction_metadata", sql)
                self.assertIn(" BETWEEN ", sql)
            self.assertEqual(sum("2026-12-18" in parameters for _, parameters in statements), 2 if wide else 0)
            return [candidate["entry_reference"] for candidate in candidates if candidate["match_strength"] == "id"]

        self.assertEqual(match_and_check_sql(wide=True), [fixtures.reference_digest("late-with-metadata")])
        for index in range(12):
            self.add_transaction("a", f"near-{index}", amount="42.91", booking_date=_INVOICE_DATE,
                                 value_date=None, remittance_information=[_SHOP])
            self.add_transaction("a", f"far-{index}", amount="42.91", booking_date="2027-01-02",
                                 value_date=None, remittance_information=[provider_ref])
        self.add_transaction("a", "invalid-date", amount="42.91", transaction_date=f"{_INVOICE_DATE}T12:00",
                             booking_date=None, value_date=None, remittance_information=[_INVOICE_NUMBER])
        self.add_transaction("a", "invalid-amount", amount="bogus", booking_date=_INVOICE_DATE, value_date=None)
        self.add_transaction("a", "pending", status="PDNG", booking_date=_INVOICE_DATE, value_date=None)
        with self.sessions.begin() as session:
            session.add(db.BudgetTransactionMetadata(
                account_id=self.accounts["a"], entry_reference="near-0", owner="owner",
                ledger_fingerprint="0" * 64, payload_json=json.dumps({"creditor_name": provider_ref}),
                source="api", observed_at=self.now, version=1,
            ))
        self.assertEqual(match_and_check_sql(wide=True), [fixtures.reference_digest("late-with-metadata")])
        for number in (None, "AB-123"):
            with self.subTest(invoice_number=number):
                with self.sessions.begin() as session:
                    session.get(db.BudgetReceipt, identifier).invoice_number = number
                self.assertEqual(match_and_check_sql(wide=False), [])

    def test_peer_exact_debits_can_be_outside_the_receipt_match_window(self):
        self.receipts = BudgetReceiptStore(
            self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only",
            ref_hmac_secret=_REFERENCE_KEY, card_accounts={"1234": [self.accounts["a"]]},
        )
        identifier = self.add_receipt(receipt_date=_INVOICE_DATE)
        peers = [self.add_receipt(receipt_date=_LATE_DATE, card_last4="1234") for _ in range(2)]
        self.add_transaction("a", "shared-debit", amount="42.91", booking_date=_INVOICE_DATE,
                             value_date=None, transaction_date=_LATE_DATE)
        self.assertEqual(self.candidates(identifier), [])

        self.add_transaction("a", "invalid-peer-debit", amount="bogus", booking_date=_LATE_DATE, value_date=None)
        self.add_transaction("a", "different-amount", amount="42.90", booking_date=_LATE_DATE, value_date=None)
        self.add_transaction("a", "outside-peer-window", amount="42.91", booking_date="2026-09-23", value_date=None)
        self.assertEqual(self.candidates(identifier), [])
        self.add_transaction("b", "peer-only", amount="42.91", booking_date=_LATE_DATE, value_date=None)
        self.assertEqual(self.candidates(identifier), [])
        with self.sessions.begin() as session:
            for peer in peers:
                session.get(db.BudgetReceipt, peer).card_last4 = None
        candidate, = self.candidates(identifier)
        self.assertEqual(candidate["entry_reference"], fixtures.reference_digest("shared-debit"))

    def test_round_up_without_distinctive_merchant_is_weak_even_on_the_same_day(self):
        identifier = self.add_receipt()
        self.add_card(day=_CARD_DATE, title="Płatność kartą Fikcyjny Targ")
        candidate, = self.candidates(identifier)
        self.assertEqual((candidate["match_rule"], candidate["match_strength"], candidate["rounding_delta"]),
                         ("rounded_up", "weak", "0.09"))
        self.assertEqual(candidate["date_distance"], 0)
        self.assertFalse(candidate["merchant_token_hit"])
        self.assertFalse(self.receipts.detail("owner", identifier)["receipt"]["linked"])

        saved = self.receipts.confirm("owner", self.confirmation(identifier, candidate))["receipt"]
        self.assertEqual(saved["rounding_delta"], "0.09")
        self.change_transaction("a", "card-charge", remittance_information=["Płatność kartą Fikcyjna Apteka"])
        with self.sessions.begin() as session:
            self.assertEqual(reconcile_receipt_links(session, "owner", self.now), 1)
        self.assertEqual(self.receipts.detail("owner", identifier)["receipt"]["status"], "needs_review")

    def test_round_up_strength_confirm_and_reconciliation(self):
        identifier = self.add_receipt()
        self.add_card()
        candidate, = self.candidates(identifier)
        self.assertEqual((candidate["match_rule"], candidate["match_strength"], candidate["rounding_delta"]),
                         ("rounded_up", "medium", "0.09"))
        self.assertTrue(candidate["merchant_token_hit"])
        self.change_transaction("a", "card-charge", transaction_date=_CARD_DATE)
        candidate, = self.candidates(identifier)
        self.assertEqual((candidate["match_strength"], candidate["date_distance"]), ("strong", 0))
        self.assertTrue(candidate["merchant_token_hit"])

        saved = self.receipts.confirm("owner", self.confirmation(identifier, candidate))["receipt"]
        self.assertEqual((saved["total_amount"], saved["rounding_delta"], saved["linked_entry_ref"]),
                         ("42.91", "0.09", fixtures.reference_digest("card-charge")))
        with self.sessions.begin() as session:
            self.assertEqual(reconcile_receipt_links(session, "owner", self.now), 0)
        self.assertEqual(self.receipts.detail("owner", identifier)["receipt"]["rounding_delta"], "0.09")
        self.change_transaction("a", "card-charge", amount="44")
        with self.sessions.begin() as session:
            self.assertEqual(reconcile_receipt_links(session, "owner", self.now), 1)
        self.assertNotIn("rounding_delta", self.receipts.detail("owner", identifier)["receipt"])

    def test_exact_candidate_beats_round_up_and_amounts_must_meet_bounds(self):
        identifier = self.add_receipt()
        self.add_card()
        self.add_card("exact-charge", amount="42.9100")
        exact, = self.candidates(identifier)
        self.assertEqual(exact["entry_reference"], fixtures.reference_digest("exact-charge"))
        self.assertNotIn("rounding_delta", exact)
        self.change_transaction("a", "exact-charge", amount="43.05")
        self.change_transaction("a", "card-charge", amount="43.01")
        self.assertEqual(self.candidates(identifier), [])
        self.change_transaction("a", "card-charge", amount="44")
        integer = self.add_receipt(total_amount="43")
        self.assertEqual(self.candidates(integer), [])
        self.change_transaction("a", "card-charge", amount="43.00")
        exact, = self.candidates(integer)
        self.assertNotIn("match_rule", exact)

    def test_equal_amounts_in_other_shops_leave_only_a_round_up_in_the_right_shop(self):
        identifier = self.add_receipt()
        self.add_card(day=_CARD_DATE)
        self.assertEqual([item["match_strength"] for item in self.candidates(identifier)], ["strong"])
        self.add_card("exact-a", day=_CARD_DATE, title="Płatność kartą Fikcyjny Targ", amount="42.91")
        self.add_card("exact-b", account="b", day="2026-11-21", title="Płatność kartą Fikcyjna Apteka", amount="42.91")
        rounded, = self.candidates(identifier)
        self.assertEqual((rounded["match_rule"], rounded["match_strength"]), ("rounded_up", "medium"))
        self.change_transaction("a", "card-charge", remittance_information=["Płatność kartą Fikcyjna Stacja"])
        self.assertEqual(self.candidates(identifier), [])

    def test_round_up_requires_card_and_date_and_currency(self):
        identifier = self.add_receipt()
        self.add_card()
        for changes in (
            {"remittance_information": [f"Bank transfer {_SHOP}"]},
            {"transaction_date": "2026-11-22"},
            {"currency": "EUR"},
        ):
            with self.subTest(changes=changes):
                defaults = {
                    "transaction_date": "2026-11-20", "currency": "PLN",
                    "remittance_information": [f"Card purchase {_SHOP}"],
                }
                self.change_transaction("a", "card-charge", **(defaults | changes))
                self.assertEqual(self.candidates(identifier), [])

    def test_round_up_rejects_both_directions_of_ambiguity_even_at_confirm(self):
        identifier = self.add_receipt()
        self.add_card()
        candidate, = self.candidates(identifier)
        request = self.confirmation(identifier, candidate)
        self.add_card("additional-charge", account="b", title="Płatność kartą Fikcyjny Targ")
        self.assertEqual(self.candidates(identifier), [])
        with self.assertRaises(ReceiptError) as error:
            self.receipts.confirm("owner", request)
        self.assertEqual(error.exception.code, "budget_receipt_stale_source")
        self.change_transaction("b", "additional-charge", status="PDNG")
        peer = self.add_receipt(total_amount="42.51", raw_shop_name="Fikcyjny Targ")
        self.assertEqual(self.candidates(identifier), [])
        self.assertEqual(self.candidates(peer), [])

    def test_exact_candidate_for_another_receipt_beats_round_up(self):
        rounded_receipt = self.add_receipt()
        exact_receipt = self.add_receipt(total_amount="43", raw_shop_name="Fikcyjny Targ")
        self.add_card()
        self.assertEqual(self.candidates(rounded_receipt), [])
        exact, = self.candidates(exact_receipt)
        self.assertNotIn("match_rule", exact)

    def test_round_up_link_rejects_an_edited_receipt_date(self):
        identifier = self.add_receipt()
        self.add_card()
        candidate, = self.candidates(identifier)
        request = self.confirmation(identifier, candidate)
        with self.assertRaises(ReceiptError) as error:
            self.receipts.confirm("owner", {**request, "receipt_date": "2026-11-20"})
        self.assertEqual(error.exception.code, "budget_receipt_stale_source")

    def test_round_up_link_rechecks_exact_priority_at_confirm(self):
        identifier = self.add_receipt()
        self.add_card()
        candidate, = self.candidates(identifier)
        request = self.confirmation(identifier, candidate)
        self.add_card("exact-charge", amount="42.91")
        with self.assertRaises(ReceiptError) as error:
            self.receipts.confirm("owner", request)
        self.assertEqual(error.exception.code, "budget_receipt_stale_source")

    def test_an_occupied_card_charge_counts_toward_round_up_ambiguity(self):
        rounded_receipt = self.add_receipt()
        exact_receipt = self.add_receipt(total_amount="43")
        self.add_card()
        candidate, = self.candidates(exact_receipt)
        self.receipts.confirm("owner", self.confirmation(exact_receipt, candidate))
        self.add_card("second-charge", day=_CARD_DATE)
        self.assertEqual(self.candidates(rounded_receipt), [])

    def test_round_up_skips_a_corrupt_competing_receipt_amount(self):
        identifier = self.add_receipt()
        peer = self.add_receipt()
        self.add_receipt(total_amount="41")
        self.add_receipt(card_last4="1234")
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, peer).total_amount = "invalid"
        self.add_card()
        candidate, = self.candidates(identifier)
        self.assertEqual(candidate["match_rule"], "rounded_up")

    def test_round_up_rechecks_draft_parse_after_concurrent_receipt(self):
        self.add_card()
        initial_read = self.receipts._read_candidates

        def insert_competitor(owner, parsed):
            candidates, no_bank_data = initial_read(owner, parsed)
            self.assertEqual([c["match_rule"] for c in candidates], ["rounded_up"])
            self.add_receipt()
            return candidates, no_bank_data

        with mock.patch.object(self.receipts, "_read_candidates", side_effect=insert_competitor):
            draft = self.receipts.parse_text("owner", self.draft_text())
        self.assertEqual(draft["candidates"], [])

    @staticmethod
    def draft_text():
        return f"{_SHOP}\nPARAGON FISKALNY\n{_CARD_DATE}\nPrzejazd 1 x 42,91 42,91 A\nSUMA PLN 42,91\nKARTA PŁATNICZA"

    def test_round_up_skips_bad_candidate_evidence_and_token_failures(self):
        identifier = self.add_receipt()
        self.add_card()
        for changes in (
            {"amount": "bogus"},
            {"transaction_date": "2026-11-20T12", "booking_date": None, "value_date": None},
            {"remittance_information": "synthetic card"},
            {"remittance_information": [None]},
        ):
            with self.subTest(changes=changes):
                defaults = {
                    "amount": "43", "transaction_date": _CARD_DATE, "booking_date": _CARD_DATE, "value_date": _CARD_DATE,
                    "remittance_information": [f"Płatność kartą {_SHOP}"],
                }
                self.change_transaction("a", "card-charge", **(defaults | changes))
                self.assertEqual(self.candidates(identifier), [])
        self.change_transaction("a", "card-charge", remittance_information=[f"Płatność kartą {_SHOP}"])
        with mock.patch.object(self.receipts, "_candidate_token", side_effect=AnalyticsError):
            self.assertEqual(self.candidates(identifier), [])

    def use_card_account(self, *names):
        with self.sessions.begin() as session:
            for name in names or ("a",):
                session.get(db.BudgetAccount, self.accounts[name]).kind = "credit_card"

    def add_ride(self, total="12.95", day=_RIDE_DATE, **overrides):
        return self.add_receipt(
            total_amount=total, receipt_date=day, payment_method=None, card_last4=None, **overrides,
        )

    def add_ride_debit(self, reference, amount, *, transaction_date, booking_date, account="a", value_date=None,
                       **changes):
        values = dict(
            amount=amount, transaction_date=transaction_date, booking_date=booking_date, value_date=value_date,
            remittance_information=[_RIDE_TEXT],
        )
        values.update(changes)
        self.add_transaction(account, reference, **values)

    def explain_round_up(self, identifier, reference, account="a"):
        """Explain why a known synthetic ceil debit was accepted or excluded."""
        candidates = self.candidates(identifier)
        account_id = self.accounts[account]
        if any(item.get("match_rule") == "rounded_up" and item["account_id"] == account_id
               and item["entry_reference"] == fixtures.reference_digest(reference) for item in candidates):
            return "eligible"
        with self.sessions() as session:
            receipt = session.get(db.BudgetReceipt, identifier)
            scope, _ = self.receipts._scope_accounts(session, "owner", receipt)
            if account_id not in scope:
                return "outside the receipt's account scope"
            rows = self.receipts._candidate_rows(
                session, "owner", include_receipt_id=identifier,
                filters=(db.BudgetTransaction.account_id == account_id,
                         db.BudgetTransaction.entry_reference == reference),
                include_occupied=True,
            )
            if not rows:
                return "outside the eligible ledger rows"
            (transaction, kind, occupied), = rows
            if occupied:
                return "debit is already reserved"
            bank_payload = json.loads(transaction.payload_json)
            target = date.fromisoformat(receipt.receipt_date)
            if receipt_match_rules._accepted_round_up(bank_payload, target) is None:
                if bank_payload["value_date"] and not (bank_payload["transaction_date"] or bank_payload["booking_date"]):
                    return "only the value date is available"
                return "outside the purchase or fallback booking window"
            if not receipt_match_rules._uses_card(
                self.receipts, receipt, transaction, kind, bank_payload["remittance_information"],
            ):
                return "missing card purchase evidence"
            match = receipt_match_rules._rounded_up_match(
                self.receipts, receipt, receipt.total_amount, target, transaction, kind,
            )
            if match is None:
                return "not a booked same-currency ceil debit"
            if receipt_match_rules._other_receipt_matches(self.receipts, session, "owner", receipt,
                                                          transaction, kind, bank_payload, match[1]):
                return "another receipt can claim this debit"
        if any(item.get("match_rule") is None and item.get("fx") is None for item in candidates):
            return "an exact debit has priority"
        return "ambiguous ceil debits or a hidden exact debit for this receipt"

    def test_imported_ride_without_payment_method_gets_strong_round_up(self):
        self.use_card_account()
        identifier = self.add_ride(day="2026-08-19", raw_shop_name=_RIDE_TEXT)
        self.add_ride_debit("ride-ceil", "13.00", transaction_date="2026-08-19", booking_date="2026-08-20")

        detail = self.receipts.detail("owner", identifier)
        self.assertIsNone(detail["receipt"]["payment_method"])
        candidate, = detail["candidates"]
        self.assertEqual(candidate["entry_reference"], fixtures.reference_digest("ride-ceil"))
        self.assertEqual((candidate["match_rule"], candidate["match_strength"], candidate["rounding_delta"]),
                         ("rounded_up", "strong", "0.05"))
        self.assertEqual(candidate["date_distance"], 0)

    def test_ride_round_up_follows_transaction_date_then_booking_date(self):
        self.use_card_account()
        self.add_transaction(
            "a", "noise-credit", amount="13.00", credit_debit_indicator="CRDT", transaction_date=_RIDE_DATE,
            booking_date=_RIDE_DATE, value_date=None, remittance_information=[_RIDE_TEXT],
        )
        self.add_transaction(
            "a", "noise-euro", amount="13.00", currency="EUR", transaction_date=_RIDE_DATE,
            booking_date=_RIDE_DATE, value_date=None, remittance_information=[_RIDE_TEXT],
        )
        self.add_transaction(
            "a", "noise-odd-date", amount="40.00", transaction_date="2026-11-1a", booking_date=None, value_date=None,
            remittance_information=[_RIDE_TEXT],
        )
        self.add_transaction(
            "a", "noise-small", amount="1.00", transaction_date=_RIDE_DATE, booking_date=_RIDE_DATE, value_date=None,
            remittance_information=[_RIDE_TEXT],
        )
        identifier = self.add_ride()
        self.add_ride_debit("ride-ceil", "13.00", transaction_date=_RIDE_DATE, booking_date=_RIDE_DATE)
        cases = (
            ("tx d-1", {"transaction_date": "2026-11-18", "booking_date": "2026-10-01"}, 1),
            ("tx d and booking d+1", {"transaction_date": _RIDE_DATE, "booking_date": "2026-11-20"}, 0),
            ("tx d and booking d", {"transaction_date": _RIDE_DATE, "booking_date": _RIDE_DATE}, 0),
            ("tx d and booking d-1", {"transaction_date": _RIDE_DATE, "booking_date": "2026-11-18"}, 0),
            ("tx d+1", {"transaction_date": "2026-11-20", "booking_date": "2026-12-15"}, 1),
            ("booking only on d", {"transaction_date": None, "booking_date": _RIDE_DATE}, 0),
            ("booking only on d+3", {"transaction_date": None, "booking_date": "2026-11-22"}, 3),
        )
        for name, dates, distance in cases:
            with self.subTest(name=name):
                self.change_transaction(
                    "a", "ride-ceil", amount="13.00", value_date=None, currency="PLN", status="BOOK",
                    credit_debit_indicator="DBIT", remittance_information=[_RIDE_TEXT], **dates,
                )
                candidate, = self.candidates(identifier)
                self.assertEqual(candidate["match_rule"], "rounded_up")
                self.assertEqual(
                    (candidate["match_strength"], candidate["date_distance"], candidate["rounding_delta"]),
                    ("weak", distance, "0.05"),
                )
                self.assertFalse(candidate["merchant_token_hit"])
                self.assertFalse(self.receipts.detail("owner", identifier)["receipt"]["linked"])

    def test_ride_round_up_rejects_dates_just_outside_the_lag_window(self):
        self.use_card_account()
        identifier = self.add_ride()
        self.add_ride_debit("ride-ceil", "13.00", transaction_date=_RIDE_DATE, booking_date=_RIDE_DATE)
        cases = (
            ("tx d-2", {"transaction_date": "2026-11-17", "booking_date": _RIDE_DATE, "value_date": None}),
            ("tx d+2", {"transaction_date": "2026-11-21", "booking_date": "2026-11-20", "value_date": None}),
            ("booking only d-1", {"transaction_date": None, "booking_date": "2026-11-18", "value_date": None}),
            ("booking only d+4", {"transaction_date": None, "booking_date": "2026-11-23", "value_date": None}),
            ("value date only", {"transaction_date": None, "booking_date": None, "value_date": _RIDE_DATE}),
        )
        for name, dates in cases:
            with self.subTest(name=name):
                self.change_transaction(
                    "a", "ride-ceil", amount="13.00", currency="PLN", status="BOOK",
                    credit_debit_indicator="DBIT", remittance_information=[_RIDE_TEXT], **dates,
                )
                self.assertEqual(self.candidates(identifier), [])
                self.assertEqual(
                    self.explain_round_up(identifier, "ride-ceil"),
                    "only the value date is available" if name == "value date only"
                    else "outside the purchase or fallback booking window",
                )

    def test_dense_ride_cluster_keeps_each_unique_ceil_debit(self):
        self.use_card_account()
        rides = (
            ("2026-11-18", "12.95", "13.00", "2026-11-18", "2026-11-18", "ceil-13"),
            ("2026-11-19", "15.10", "16.00", "2026-11-19", "2026-11-20", "ceil-16"),
            ("2026-11-20", "8.40", "9.00", "2026-11-20", "2026-11-19", "ceil-9"),
            ("2026-11-21", "21.05", "22.00", None, "2026-11-21", "ceil-22"),
            ("2026-11-10", "30.95", "31.00", "2026-11-10", "2026-11-10", "ceil-31-early"),
            ("2026-11-12", "30.40", "31.00", "2026-11-12", "2026-11-12", "ceil-31-later"),
        )
        created = []
        for day, total, amount, tx_day, book_day, reference in rides:
            created.append((self.add_ride(total=total, day=day), reference))
            self.add_ride_debit(reference, amount, transaction_date=tx_day, booking_date=book_day)
        for identifier, reference in created:
            with self.subTest(reference=reference):
                candidate, = self.candidates(identifier)
                self.assertEqual(candidate["match_rule"], "rounded_up")
                self.assertEqual(candidate["entry_reference"], fixtures.reference_digest(reference))
        ambiguous = []
        for day, total, reference in (
            ("2026-11-15", "30.95", "shared-15"), ("2026-11-16", "30.40", "shared-16"),
        ):
            ambiguous.append(self.add_ride(total=total, day=day))
            self.add_ride_debit(reference, "31.00", transaction_date=day, booking_date=day)
        for identifier in ambiguous:
            self.assertEqual(self.candidates(identifier), [])

    def test_exact_debit_beats_a_ride_round_up(self):
        self.use_card_account()
        identifier = self.add_ride()
        self.add_ride_debit("ceil-charge", "13.00", transaction_date=_RIDE_DATE, booking_date="2026-11-20")
        self.add_ride_debit("exact-charge", "12.95", transaction_date=_RIDE_DATE, booking_date=_RIDE_DATE)
        exact, = self.candidates(identifier)
        self.assertEqual(exact["entry_reference"], fixtures.reference_digest("exact-charge"))
        self.assertNotIn("match_rule", exact)
        self.add_ride_debit("exact-other", "12.95", transaction_date="2026-11-20", booking_date="2026-11-20",
                            account="b")
        self.assertEqual(self.candidates(identifier), [])

    def test_linked_ceil_debit_is_not_a_round_up_candidate(self):
        self.use_card_account()
        ride = self.add_ride()
        self.add_ride_debit("ceil-charge", "13.00", transaction_date=_RIDE_DATE, booking_date="2026-11-20")
        rounded, = self.candidates(ride)
        self.assertEqual(rounded["match_rule"], "rounded_up")
        exact = self.add_receipt(total_amount="13", receipt_date=_RIDE_DATE)
        exact_candidate, = self.candidates(exact)
        self.assertNotIn("match_rule", exact_candidate)
        saved = self.receipts.confirm("owner", self.confirmation(exact, exact_candidate))["receipt"]
        self.assertTrue(saved["linked"])
        self.assertEqual(self.candidates(ride), [])

    def test_ride_round_up_uses_the_card_account(self):
        identifier = self.add_ride()
        self.add_ride_debit("merchant-only", "13.00", transaction_date=_RIDE_DATE, booking_date=_RIDE_DATE)
        self.assertEqual(self.candidates(identifier), [])
        self.use_card_account()
        candidate, = self.candidates(identifier)
        self.assertEqual((candidate["account_id"], candidate["match_rule"]), (self.accounts["a"], "rounded_up"))
        self.add_ride_debit(
            "plain-duplicate", "13.00", transaction_date=_RIDE_DATE, booking_date=_RIDE_DATE, account="b",
        )
        candidate, = self.candidates(identifier)
        self.assertEqual(candidate["account_id"], self.accounts["a"])
        self.change_transaction("a", "merchant-only", remittance_information=["Bank transfer Fikcyjna"])
        self.assertEqual(self.candidates(identifier), [])

    def test_ride_round_up_recognizes_card_marker_after_merchant_on_current_account(self):
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts["a"]).kind = "current"
        identifier = self.add_ride()
        reference = "merchant-then-card"
        self.add_ride_debit(reference, "13.00", transaction_date=_RIDE_DATE, booking_date="2026-11-20")
        self.assertEqual(self.explain_round_up(identifier, reference), "missing card purchase evidence")
        final_marker = "; Transakcja kartą"
        for book_day, suffix in (
            ("2026-11-20", " - Płatność kartą"),
            (_RIDE_DATE, " | Debit card purchase"),
            ("2026-11-18", final_marker),
        ):
            with self.subTest(booking=book_day, card_marker=suffix):
                self.change_transaction(
                    "a", reference, booking_date=book_day, remittance_information=[f"{_RIDE_TEXT}{suffix}"],
                )
                self.assertEqual(self.explain_round_up(identifier, reference), "eligible")
                candidate, = self.candidates(identifier)
                self.assertEqual((candidate["match_strength"], candidate["date_distance"]), ("weak", 0))
                self.assertFalse(self.receipts.detail("owner", identifier)["receipt"]["linked"])

        candidate, = self.candidates(identifier)
        request = self.confirmation(identifier, candidate)
        for description in (f"{_RIDE_TEXT} | Bank transfer | Card purchase", f"{_RIDE_TEXT} BLIK{final_marker}"):
            with self.subTest(description=description):
                self.change_transaction("a", reference, remittance_information=[description])
                self.assertEqual(self.explain_round_up(identifier, reference), "missing card purchase evidence")
                self.assertEqual(self.candidates(identifier), [])
                with self.assertRaises(ReceiptError) as stale:
                    self.receipts.confirm("owner", request)
                self.assertEqual(stale.exception.status, 409)

        self.change_transaction("a", reference, remittance_information=[_RIDE_TEXT + final_marker])
        saved = self.receipts.confirm("owner", request)["receipt"]
        self.assertEqual((saved["linked"], saved["rounding_delta"]), (True, "0.05"))

    def test_invalid_peer_receipt_date_does_not_cancel_a_unique_round_up(self):
        self.use_card_account()
        ride = self.add_ride(day="2026-02-28")
        self.add_ride_debit("feb-ceil", "13.00", transaction_date="2026-02-28", booking_date="2026-02-28")
        self.add_receipt(total_amount="12.50", receipt_date="2026-02-29", payment_method=None)
        self.add_receipt(total_amount="13", receipt_date="2026-02-29", payment_method=None)
        candidate, = self.candidates(ride)
        self.assertEqual(candidate["match_rule"], "rounded_up")

    def test_exact_booking_peer_is_not_offered_as_a_round_up(self):
        self.use_card_account()
        # Booked d+2 from the round-up and d+3 from the exact receipt. Either confirm
        # order must leave the exact link possible.
        for book, reference, first in (
            ("2026-11-21", "shared-round-first", "round"),
            ("2026-12-10", "shared-exact-first", "exact"),
        ):
            with self.subTest(first=first):
                booked = date.fromisoformat(book)
                rounded = self.add_ride(
                    total="12.95", day=(booked - timedelta(days=2)).isoformat(),
                    raw_shop_name="Inny Sklep",
                )
                self.add_ride_debit(
                    reference, "13.00", transaction_date=None, booking_date=book,
                    remittance_information=["Płatność kartą Synthetica Transit"],
                )
                rounded_candidate, = self.candidates(rounded)
                rounded_request = self.confirmation(rounded, rounded_candidate)
                exact = self.add_receipt(
                    total_amount="13", receipt_date=(booked - timedelta(days=3)).isoformat(),
                    raw_shop_name="Synthetica Transit",
                )
                self.assertEqual(self.candidates(rounded), [])
                exact_candidate, = self.candidates(exact)
                self.assertNotIn("match_rule", exact_candidate)
                exact_request = self.confirmation(exact, exact_candidate)
                if first == "round":
                    with self.assertRaises(ReceiptError) as error:
                        self.receipts.confirm("owner", rounded_request)
                    self.assertEqual((error.exception.status, error.exception.code),
                                     (409, "budget_receipt_stale_source"))
                    saved = self.receipts.confirm("owner", exact_request)["receipt"]
                    self.assertTrue(saved["linked"])
                else:
                    saved = self.receipts.confirm("owner", exact_request)["receipt"]
                    self.assertTrue(saved["linked"])
                    with self.assertRaises(ReceiptError) as error:
                        self.receipts.confirm("owner", rounded_request)
                    self.assertEqual((error.exception.status, error.exception.code),
                                     (409, "budget_receipt_tx_already_linked"))
                self.assertEqual(self.candidates(rounded), [])

    def test_undisplayed_exact_peer_blocks_round_up_in_both_confirmation_orders(self):
        self.use_card_account()
        picker = ReceiptTransactionSearch(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-picker")
        for document_kind, distance, month in (("receipt", 3, 9), ("receipt", 4, 10), ("invoice", 31, 11)):
            for first, day in (("round-up", 7), ("exact", 21)):
                with self.subTest(document_kind=document_kind, distance=distance, first=first):
                    bank_day = date(2026, month, day)
                    booked = bank_day.isoformat()
                    ride = self.add_ride(day=booked)
                    reference = f"undisplayed-exact-{booked}"
                    self.add_ride_debit(reference, "13.00", transaction_date=None, booking_date=booked,
                                        remittance_information=["Płatność kartą Obcy Sprzedawca"])
                    rounded, = self.candidates(ride)
                    self.assertEqual(rounded["match_rule"], "rounded_up")
                    round_request = self.confirmation(ride, rounded)

                    exact = self.add_receipt(
                        total_amount="13", document_kind=document_kind,
                        receipt_date=(bank_day - timedelta(days=distance)).isoformat(),
                        due_date=(bank_day - timedelta(days=14)).isoformat() if document_kind == "invoice" else None,
                    )
                    if document_kind == "invoice":
                        # A second invoice-only exact debit keeps both amount-only suggestions hidden.
                        self.add_ride_debit(
                            f"other-invoice-exact-{booked}", "13.00", transaction_date=None,
                            booking_date=(bank_day - timedelta(days=distance)).isoformat(),
                        )
                    self.assertEqual(self.candidates(exact), [])
                    self.assertEqual(self.candidates(ride), [])
                    self.assertEqual(self.explain_round_up(ride, reference), "another receipt can claim this debit")
                    detail = self.receipts.detail("owner", exact)["receipt"]
                    debit, = picker.search_transactions("owner", {
                        "receipt_id": exact, "date_from": booked, "date_to": booked, "wide": True,
                    })["items"]
                    exact_request = fixtures.confirm_values(
                        {"draft": detail, "receipt_id": exact, "version": detail["version"]},
                        link={"transaction_id": debit["id"]},
                    )
                    if first == "exact":
                        self.assertTrue(picker.confirm_manual("owner", exact_request)["receipt"]["linked"])
                    with self.assertRaises(ReceiptError) as rejected:
                        self.receipts.confirm("owner", round_request)
                    error_code = ("budget_receipt_tx_already_linked" if first == "exact"
                                  else "budget_receipt_stale_source")
                    self.assertEqual((rejected.exception.status, rejected.exception.code), (409, error_code))
                    if first == "round-up":
                        self.assertTrue(picker.confirm_manual("owner", exact_request)["receipt"]["linked"])
                    self.assertFalse(self.receipts.detail("owner", ride)["receipt"]["linked"])

    def test_exact_peer_cannot_claim_a_debit_already_linked_to_the_round_up(self):
        self.use_card_account()
        ride = self.add_ride()
        self.add_ride_debit("held-ceil", "13.00", transaction_date=_RIDE_DATE, booking_date=_RIDE_DATE)
        rounded, = self.candidates(ride)
        self.assertTrue(self.receipts.confirm("owner", self.confirmation(ride, rounded))["receipt"]["linked"])
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, ride).status = "needs_review"
        exact = self.add_receipt(total_amount="13", receipt_date=_RIDE_DATE)
        self.assertEqual(self.candidates(exact), [])
        refreshed, = self.candidates(ride)
        self.assertEqual((refreshed["match_rule"], refreshed["entry_reference"]),
                         ("rounded_up", rounded["entry_reference"]))

    def test_null_payment_round_up_confirms_and_cash_is_rejected(self):
        self.use_card_account()
        ride = self.add_ride()
        self.add_ride_debit("null-ceil", "13.00", transaction_date=_RIDE_DATE, booking_date=_RIDE_DATE)
        candidate, = self.candidates(ride)
        self.assertEqual(candidate["match_rule"], "rounded_up")
        saved = self.receipts.confirm("owner", self.confirmation(ride, candidate))["receipt"]
        self.assertEqual((saved["linked"], saved["payment_method"], saved["rounding_delta"]), (True, "unknown", "0.05"))

        cash = self.add_ride(day="2026-10-01")
        self.add_ride_debit("cash-ceil", "13.00", transaction_date="2026-10-01", booking_date="2026-10-01")
        cash_candidate, = self.candidates(cash)
        cash_request = self.confirmation(cash, cash_candidate)
        cash_request["payment_method"] = "cash"
        with self.assertRaises(ReceiptError) as cash_error:
            self.receipts.confirm("owner", cash_request)
        self.assertEqual((cash_error.exception.status, cash_error.exception.code),
                         (400, "budget_receipt_invalid_request"))

        transfer = self.add_ride(day="2026-09-01")
        self.add_ride_debit("transfer-ceil", "13.00", transaction_date="2026-09-01", booking_date="2026-09-01")
        transfer_request = self.confirmation(transfer, self.candidates(transfer)[0])
        transfer_request["payment_method"] = "transfer"
        with self.assertRaises(ReceiptError) as transfer_error:
            self.receipts.confirm("owner", transfer_request)
        self.assertEqual(transfer_error.exception.status, 400)

        blik = self.add_ride(day="2026-08-01")
        self.add_ride_debit("blik-ceil", "13.00", transaction_date="2026-08-01", booking_date="2026-08-01")
        blik_request = self.confirmation(blik, self.candidates(blik)[0])
        blik_request["payment_method"] = "blik"
        with self.assertRaises(ReceiptError) as blik_error:
            self.receipts.confirm("owner", blik_request)
        self.assertEqual((blik_error.exception.status, blik_error.exception.code),
                         (400, "budget_receipt_invalid_request"))

        exact = self.add_ride(total="13.00", day="2026-07-01")
        self.add_ride_debit("exact-null", "13.00", transaction_date="2026-07-01", booking_date="2026-07-01")
        exact_candidate, = self.candidates(exact)
        self.assertNotIn("match_rule", exact_candidate)
        with self.assertRaises(ReceiptError) as exact_error:
            self.receipts.confirm("owner", self.confirmation(exact, exact_candidate))
        self.assertEqual(exact_error.exception.status, 400)

        unlinked = self.add_ride(day="2026-06-01")
        detail = self.receipts.detail("owner", unlinked)
        unlinked_request = fixtures.confirm_values(
            {"draft": detail["receipt"], "receipt_id": unlinked, "version": detail["receipt"]["version"]},
        )
        unlinked_request["link"] = None
        unlinked_request["payment_method"] = "card"
        saved_unlinked = self.receipts.confirm("owner", unlinked_request)["receipt"]
        self.assertEqual((saved_unlinked["linked"], saved_unlinked["payment_method"]), (False, "card"))
        missing = self.add_ride(day="2026-05-01")
        missing_detail = self.receipts.detail("owner", missing)
        missing_request = fixtures.confirm_values(
            {"draft": missing_detail["receipt"], "receipt_id": missing, "version": missing_detail["receipt"]["version"]},
        )
        missing_request["link"] = None
        missing_request["payment_method"] = None
        with self.assertRaises(ReceiptError) as missing_error:
            self.receipts.confirm("owner", missing_request)
        self.assertEqual(missing_error.exception.status, 400)

    def test_blik_round_up_token_cannot_confirm_as_card_or_unknown(self):
        def match_stored_method(store, row, transaction, account_kind, lines):
            return _payment_matches(row, transaction, account_kind, lines, store._card_accounts.get(row.card_last4))

        for submitted, day in ((None, _CARD_DATE), ("card", "2026-12-19")):
            with self.subTest(payment_method=submitted):
                identifier = self.add_receipt(payment_method="blik", receipt_date=day)
                self.add_card(f"blik-{day}", day=day, title=f"Płatność BLIK {_SHOP}")
                self.assertEqual(self.candidates(identifier), [])
                # Exercise confirmation if discovery used the stored BLIK method and issued a token.
                with mock.patch.object(receipt_match_rules, "_uses_card", side_effect=match_stored_method):
                    candidate, = self.candidates(identifier)
                    self.assertEqual(candidate["match_rule"], "rounded_up")
                    request = self.confirmation(identifier, candidate)
                    request["payment_method"] = submitted
                    with self.assertRaises(ReceiptError) as error:
                        self.receipts.confirm("owner", request)
                    self.assertEqual((error.exception.code, error.exception.status),
                                     ("budget_receipt_stale_source", 409))
                    receipt = self.receipts.detail("owner", identifier)["receipt"]
                    self.assertEqual((receipt["version"], receipt["payment_method"], receipt["linked"]),
                                     (1, "blik", False))

    def test_round_up_confirmation_checks_current_card_remittance(self):
        self.use_card_account()
        identifier = self.add_receipt()
        self.add_card(day=_CARD_DATE)
        for descriptor in ("Bank transfer", "Direct debit"):
            with self.subTest(descriptor=descriptor):
                self.change_transaction("a", "card-charge", remittance_information=[descriptor])
                with mock.patch.object(receipt_match_rules, "_uses_card", return_value=True):
                    candidate, = self.candidates(identifier)
                    with self.assertRaises(ReceiptError) as error:
                        self.receipts.confirm("owner", self.confirmation(identifier, candidate))
                    self.assertEqual(error.exception.code, "budget_receipt_stale_source")

        with self.sessions.begin() as session:
            transaction = session.get(db.BudgetTransaction, (self.accounts["a"], "card-charge"))
            bank_payload = json.loads(transaction.payload_json)
            del bank_payload["remittance_information"]
            transaction.payload_json = json.dumps(bank_payload)
        candidate, = self.candidates(identifier)
        request = self.confirmation(identifier, candidate)
        # Absent and malformed remittance have the same evidence digest.
        self.change_transaction("a", "card-charge", remittance_information="invalid")
        with self.assertRaises(ReceiptError) as error:
            self.receipts.confirm("owner", request)
        self.assertEqual(error.exception.code, "budget_receipt_stale_source")

    def test_invoice_id_peer_blocks_a_round_up(self):
        self.use_card_account()
        ride = self.add_ride(total="18.40", day="2027-03-10")
        self.add_ride_debit("invoice-ceil", "19.00", transaction_date=None, booking_date="2027-03-12")
        outside = self.add_receipt(
            total_amount="19", receipt_date="2027-03-16", document_kind="invoice", invoice_number="AB",
            due_date="2027-03-16", payment_method=None,
        )
        self.assertEqual([item["match_rule"] for item in self.candidates(ride)], ["rounded_up"])
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, outside).invoice_number = _INVOICE_NUMBER
        self.assertEqual([item["match_rule"] for item in self.candidates(ride)], ["rounded_up"])
        self.change_transaction("a", "invoice-ceil", remittance_information=[_INVOICE_NUMBER])
        self.assertEqual([item["match_rule"] for item in self.candidates(ride)], ["rounded_up"])
        invoice = self.add_receipt(
            total_amount="19", receipt_date="2027-01-01", document_kind="invoice",
            invoice_number=_INVOICE_NUMBER, due_date="2027-01-15", payment_method=None,
        )
        self.assertEqual(self.candidates(ride), [])
        identified, = self.candidates(invoice)
        self.assertEqual(identified["match_strength"], "id")

    def test_late_gateway_id_peer_blocks_round_up_in_both_confirmation_orders(self):
        self.use_card_account()
        for first, day, provider_ref in (
            ("round-up", "2026-11-21", "P24-SYN-654-321"),
            ("gateway", "2026-12-18", "P24-SYN-654-322"),
        ):
            with self.subTest(first=first):
                ride = self.add_ride(day=day)
                reference = f"gateway-debit-{day}"
                self.add_ride_debit(reference, "13.00", transaction_date=None, booking_date=day,
                                    remittance_information=[provider_ref])
                rounded, = self.candidates(ride)
                round_request = self.confirmation(ride, rounded)
                peer = self.add_receipt(
                    total_amount="13", document_kind="invoice", invoice_number=_INVOICE_NUMBER,
                    receipt_date=_INVOICE_DATE, due_date=_DUE_DATE, gateway="p24",
                    gateway_ref_hmac=digest(_REFERENCE_KEY, GATEWAY_REF_DOMAIN, provider_ref),
                )
                self.assertEqual(self.candidates(ride), [])
                gateway, = self.candidates(peer)
                self.assertEqual((gateway["match_strength"], gateway["entry_reference"]),
                                 ("id", fixtures.reference_digest(reference)))
                gateway_request = self.confirmation(peer, gateway)
                if first == "gateway":
                    self.assertTrue(self.receipts.confirm("owner", gateway_request)["receipt"]["linked"])
                with self.assertRaises(ReceiptError) as stale:
                    self.receipts.confirm("owner", round_request)
                self.assertEqual(stale.exception.code, "budget_receipt_stale_source" if first == "round-up"
                                 else "budget_receipt_tx_already_linked")
                if first == "round-up":
                    self.assertTrue(self.receipts.confirm("owner", gateway_request)["receipt"]["linked"])
                self.assertEqual(self.candidates(ride), [])

    def test_mapped_exact_peer_allows_round_up_in_both_confirmation_orders(self):
        self.use_card_account()
        self.receipts = BudgetReceiptStore(
            self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only",
            ref_hmac_secret=_REFERENCE_KEY, card_accounts={"1234": [self.accounts["b"]]},
        )
        for first, day in (("round-up", "2026-11-21"), ("exact", "2026-12-10")):
            with self.subTest(first=first):
                ride = self.add_ride(day=day)
                peer = self.add_receipt(total_amount="13", receipt_date=day, card_last4="1234")
                self.add_ride_debit(f"ride-{day}", "13.00", transaction_date=day, booking_date=day,
                                    remittance_information=[_SHOP])
                self.add_ride_debit(f"peer-{day}", "13.00", transaction_date=day, booking_date=day, account="b",
                                    remittance_information=[_SHOP])

                rounded, = self.candidates(ride)
                self.assertEqual((rounded["match_rule"], rounded["account_id"]), ("rounded_up", self.accounts["a"]))
                exact, = self.candidates(peer)
                self.assertNotIn("match_rule", exact)
                self.assertEqual(exact["account_id"], self.accounts["b"])
                requests = {"round-up": self.confirmation(ride, rounded), "exact": self.confirmation(peer, exact)}
                second = "exact" if first == "round-up" else "round-up"
                for rule in (first, second):
                    saved = self.receipts.confirm("owner", requests[rule])["receipt"]
                    self.assertEqual(saved["linked_account_id"], self.accounts["a" if rule == "round-up" else "b"])

    def test_gateway_fee_adjusted_peer_blocks_round_up(self):
        self.use_card_account()
        provider_ref = "P24-SYN-654-321"
        ride = self.add_ride()
        peer = self.add_receipt(
            total_amount="13.25", fee_amount="0.25", gateway="p24",
            gateway_ref_hmac=digest(_REFERENCE_KEY, GATEWAY_REF_DOMAIN, provider_ref),
        )
        self.add_ride_debit("gateway-debit", "13.00", transaction_date=_RIDE_DATE, booking_date=_RIDE_DATE,
                            remittance_information=[provider_ref])
        self.assertEqual(self.candidates(ride), [])
        gateway, = self.candidates(peer)
        self.assertEqual((gateway["match_strength"], gateway["amount"]), ("id", "13"))
        self.change_transaction("a", "gateway-debit", remittance_information=[_RIDE_TEXT])
        rounded, = self.candidates(ride)
        self.assertEqual(rounded["match_rule"], "rounded_up")

    def test_exact_debit_in_the_round_up_window_suppresses_the_ceil(self):
        self.use_card_account()
        booked = self.add_ride()
        self.add_ride_debit("ceil-booked", "13.00", transaction_date=None, booking_date="2026-11-22")
        self.add_ride_debit("exact-booked", "12.95", transaction_date=None, booking_date="2026-11-22")
        self.assertEqual(self.candidates(booked), [])

        later = self.add_ride(day="2026-12-10")
        self.add_ride_debit("ceil-later", "13.00", transaction_date=None, booking_date="2026-12-13")
        self.add_ride_debit(
            "exact-later", "12.95", transaction_date="2026-12-15", booking_date="2026-12-13",
        )
        self.assertEqual(self.candidates(later), [])

    def test_imported_detail_lookups_stay_indexed_as_the_ledger_grows(self):
        self.use_card_account()
        identifier = self.add_ride()
        outside_ledger = self.add_ride(total="52.50", day="2018-12-01")
        self.add_ride_debit("ride-ceil", "13.00", transaction_date=_RIDE_DATE, booking_date="2026-11-20")
        baseline = self.detail_transaction_plans(identifier, outside_ledger)
        self.assertGreaterEqual(baseline, 2)
        self.assertLessEqual(baseline, 8)
        # Statistics can prefer a scan on a nearly empty table.
        start = 0
        for far_rows in (80, 8000):
            self.insert_far_ledger(far_rows - start, start=start)
            for analyze in (False, True):
                with self.subTest(far_rows=far_rows, analyze=analyze):
                    self.assertEqual(
                        self.detail_transaction_plans(identifier, outside_ledger, analyze=analyze), baseline,
                    )
            self.drop_planner_stats()
            start = far_rows

    def drop_planner_stats(self):
        with self.engine.begin() as connection:
            names = [row[0] for row in connection.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'sqlite_stat%'",
            )]
            for name in names:
                connection.exec_driver_sql(f"DELETE FROM {name}")

    def assert_expression_ranges(self, statement, plan):
        expected = re.findall(
            r"json_extract\(budget_transactions\.payload_json, "
            r"'\$\.(transaction_date|booking_date|value_date)'\) END\) BETWEEN",
            statement,
        )
        searches = re.findall(
            r"SEARCH budget_transactions USING (?:COVERING )?INDEX "
            r"ix_budget_transactions_(transaction_date|booking_date|value_date)"
            r" \(account_id=\? AND <expr>>\? AND <expr><\?\)",
            plan,
        )
        self.assertTrue(expected, statement)
        self.assertNotIn("SCAN budget_transactions", plan)
        self.assertCountEqual(searches, expected, plan)

    def insert_far_ledger(self, count, *, start=0):
        fixture = json.dumps(payload(
            amount="13.00", transaction_date="2019-01-01", booking_date="2019-01-02", value_date="2019-01-03",
            remittance_information=[_RIDE_TEXT],
        ))
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                """
                WITH RECURSIVE synthetic(i) AS (
                    VALUES (?) UNION ALL SELECT i + 1 FROM synthetic WHERE i < ?
                )
                INSERT INTO budget_transactions(account_id, entry_reference, payload_json, observed_at, uncertain)
                SELECT ?, 'far-' || i, ?, 1, 0 FROM synthetic
                """,
                (start + 1, start + count, self.accounts["a"], fixture),
            )

    def detail_transaction_plans(self, identifier, outside_ledger, *, analyze=False):
        # SQLite retains loaded planner statistics in the connection after the
        # corresponding on-disk rows have been deleted.
        self.engine.dispose()
        if analyze:
            with self.engine.begin() as connection:
                connection.exec_driver_sql("ANALYZE")
        statements = []
        metadata_reads = []

        def record(_conn, _cursor, statement, parameters, _context, _executemany):
            if not statement.lstrip().upper().startswith("SELECT"):
                return
            folded = statement.lower()
            if "budget_transaction_metadata" in folded and "budget_transactions" not in folded:
                metadata_reads.append(statement)
            elif "budget_transactions" in folded:
                statements.append((statement, parameters))

        event.listen(self.engine, "before_cursor_execute", record)
        try:
            candidate, = self.candidates(identifier)
            missing = self.receipts.detail("owner", outside_ledger)
        finally:
            event.remove(self.engine, "before_cursor_execute", record)
        self.assertEqual(candidate["match_rule"], "rounded_up")
        self.assertEqual(missing["candidates"], [])
        self.assertTrue(missing["no_bank_data"])
        self.assertEqual(metadata_reads, [])
        self.assertEqual(sum(statement.startswith("SELECT EXISTS") for statement, _ in statements), 2)
        with self.engine.connect() as connection:
            for statement, parameters in statements:
                rows = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters or ()).all()
                self.assert_expression_ranges(statement, "\n".join(row[3] for row in rows))
        return len(statements)


class ReceiptMatchContractTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ReceiptHTTPTests.asyncSetUp
    rows = fixtures.ReceiptHTTPTests.rows
    token = fixtures.ReceiptHTTPTests.token
    headers = fixtures.ReceiptHTTPTests.headers
    post = fixtures.ReceiptHTTPTests.post
    get = fixtures.ReceiptHTTPTests.get

    async def test_version_gates_parse_detail_and_confirm_fields(self):
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=self.alice_id, entry_reference="synthetic-card", observed_at=123, uncertain=False,
                payload_json=json.dumps(payload(
                    amount="43", booking_date=_CARD_DATE, transaction_date=_CARD_DATE,
                    remittance_information=[f"Card purchase {_SHOP}"],
                )),
            ))
        text = f"{_SHOP}\nPARAGON FISKALNY\n{_CARD_DATE}\nPrzejazd 1 x 42,91 42,91 A\nSUMA PLN 42,91\nKARTA PŁATNICZA"
        version = "X-Hestia-Contract-Version"
        for minor, expected in (("0.67.0", []), ("0.68.0", ["rounded_up"])):
            response = await self.post("parse-text", {"text": text}, headers={**self.headers(origin=True), version: minor})
            self.assertEqual(response.status, 200, await response.text())
            draft = await response.json()
            self.assertEqual([c["match_rule"] for c in draft["candidates"]], expected)
            if not expected:
                await self.post("delete", {"receipt_id": draft["receipt_id"], "expected_version": 1})
        api_contract.BudgetReceiptParseResult.model_validate(draft)
        identifier = draft["receipt_id"]
        for minor, expected in (("0.67.0", []), ("0.68.0", ["strong"])):
            response = await self.get("detail", identifier, headers={**self.headers(), version: minor})
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual([c["match_strength"] for c in (await response.json())["candidates"]], expected)
        candidate, = draft["candidates"]
        link = {key: candidate[key] for key in ("account_id", "entry_reference", "candidate_token")}
        values = fixtures.confirm_values(draft, link=link)
        confirmed = await self.post("confirm", values, headers={**self.headers(origin=True), version: "0.68.0"})
        self.assertEqual(confirmed.status, 200, await confirmed.text())
        saved = (await confirmed.json())["receipt"]
        self.assertEqual(saved["rounding_delta"], "0.09")
        older = await self.get("detail", identifier, headers={**self.headers(), version: "0.67.0"})
        self.assertNotIn("rounding_delta", (await older.json())["receipt"])
