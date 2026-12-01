"""Synthetic receipt-detail regressions for imported payment confirmations."""
from datetime import date, timedelta
import json
from uuid import uuid4

from hestia import api_contract, db
from hestia.budget import gmail_store, receipt_api, receipt_store
from hestia.budget.analytics_core import canonical_money
from hestia.budget.receipt_parser import ReceiptError
from tests.test_budget_analytics_store import AnalyticsCase
from tests.test_budget_receipts import reference_digest


_DAY = date(2026, 11, 19)
_SHOP = "Pracownia Zefiru"
_AMOUNT = "42.91"
_REFERENCE_KEY = b"synthetic-reference-only"


class GatewayConfirmationExactTests(AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.receipts = receipt_store.BudgetReceiptStore(
            self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only",
            ref_hmac_secret=_REFERENCE_KEY, similar_amount_matching=True,
        )
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts["a"]).kind = "credit_card"
            session.get(db.BudgetAccount, self.accounts["b"]).kind = "current"

    def add_receipt(self, *, amount=_AMOUNT, shop=_SHOP, gateway=None, day=_DAY,
                    document_kind="payment_confirmation", owner="owner", payee_host=None,
                    forwarded_sender_domain=None):
        identifier = str(uuid4())
        with self.sessions.begin() as session:
            session.add(db.BudgetReceipt(
                id=identifier, owner=owner, status="imported", source_kind="email",
                document_kind=document_kind, raw_shop_name=shop, receipt_date=day.isoformat(),
                total_amount=amount, currency="PLN", payment_method=None, gateway=gateway,
                payee_host=payee_host, forwarded_sender_domain=forwarded_sender_domain,
                gateway_status="paid" if gateway else None, version=1, created_at=self.now, updated_at=self.now,
            ))
            session.add(db.BudgetReceiptLine(
                receipt_id=identifier, owner=owner, line_no=1, line_kind="other", raw_name="Dokument",
                raw_name_key="dokument", quantity="1", gross_line_total=amount, net_line_total=amount,
            ))
        return identifier

    def add_debit(self, reference, *, account="a", amount=_AMOUNT, lag=0, description="Rozliczenie transakcji"):
        self.add_transaction(
            account, reference, amount=amount, transaction_date=_DAY.isoformat(),
            booking_date=(_DAY + timedelta(days=lag)).isoformat(), value_date=None,
            remittance_information=[description],
        )

    def detail(self, identifier):
        detail = self.receipts.detail(
            "owner", identifier, include_evidence_target=True, include_display_shop_name=True, include_fx=True,
        )
        return json.loads(receipt_api._response("detail", detail, (0, 76, 0)).body)

    def explain_missing_exact(self, identifier, account, reference):
        """Locate the account, ledger, or reverse receipt gate for a known exact debit."""
        account_id = self.accounts[account]
        with self.sessions() as session:
            receipt = session.get(db.BudgetReceipt, identifier)
            scope, _ = self.receipts._scope_accounts(session, receipt.owner, receipt)
            if account_id not in scope:
                return "debit account is outside the receipt scope"
            bounds = receipt_store._match_date_bounds(
                date.fromisoformat(receipt.receipt_date), document_kind=receipt.document_kind,
                due_date=receipt.due_date,
            )
            rows = self.receipts._candidate_rows(
                session, receipt.owner, include_receipt_id=identifier, include_occupied=True,
                date_probe=receipt_store._indexed_date_probe(scope, [bounds]),
            )
            key = account_id, reference
            probed = {(tx.account_id, tx.entry_reference): (json.loads(tx.payload_json), occupied)
                      for tx, _, occupied in rows}
            if key not in probed:
                return "debit is absent from the eligible indexed ledger probe"
            bank, occupied = probed[key]
            if occupied:
                return "debit is already reserved"
            total = canonical_money(receipt.total_amount)
            free_exact = [
                payload for payload, held in probed.values()
                if not held and payload["status"] == "BOOK" and payload["credit_debit_indicator"] == "DBIT"
                and payload["currency"] == receipt.currency and canonical_money(payload["amount"]) == total
                and receipt_store._in_exact_suggestion_window(
                    receipt, receipt_store._receipt_bank_distance(payload, receipt),
                )
            ]
            if bank not in free_exact:
                return "debit is outside the booked same-currency exact amount and date window"
            if len(free_exact) > 1:
                return f"{len(free_exact)} free exact debits are in the suggestion window"
            if self.receipts._sole_debit_for_another_receipt(
                session, receipt.owner, receipt, total, key, bank, identifier,
            ):
                return "another unlinked receipt has this as its sole free exact debit"
        return "the scoped free exact debit passed the date and competing-receipt checks"

    def assert_exact(self, identifier, reference, *, account="a", strength="none"):
        detail = self.detail(identifier)
        if not detail["candidates"]:
            self.fail(self.explain_missing_exact(identifier, account, reference))
        api_contract.BudgetReceiptDetailResult.model_validate(detail)
        candidate, = detail["candidates"]
        self.assertEqual((candidate["account_id"], candidate["entry_reference"], candidate["match_strength"],
                          candidate["date_distance"]),
                         (self.accounts[account], reference_digest(reference), strength, 0))
        self.assertEqual(candidate["credit_debit_indicator"], "DBIT")
        self.assertEqual(candidate["amount"], detail["receipt"]["total_amount"])
        self.assertNotIn("match_rule", candidate)
        self.assertNotIn("fx", candidate)
        self.assertNotIn("evidence_target", detail)
        self.assertEqual((detail["receipt"]["status"], detail["receipt"]["linked"]), ("imported", False))
        return candidate

    def confirm(self, identifier, candidate):
        receipt = self.detail(identifier)["receipt"]
        fields = ("receipt_kind", "receipt_date", "receipt_time", "total_amount", "currency")
        return self.receipts.confirm("owner", {
            **{key: receipt[key] for key in fields},
            "receipt_id": identifier, "expected_version": receipt["version"], "payment_method": "unknown",
            "link": {key: candidate[key] for key in ("account_id", "entry_reference", "candidate_token")},
        })["receipt"]

    def test_imported_payment_confirmations_with_related_merchant_emails(self):
        for index, (gateway, account, lag, description) in enumerate((
            ("PayU", "a", 1, "Płatność kartą"),
            ("P24", "a", 1, "Rozliczenie transakcji"),
            (None, "a", 1, "Transakcja kartą"),
            ("Autopay", "a", 0, "Operacja kartowa"),
            ("PayU", "b", 0, "Przelew"),
            ("P24", "b", 0, "Polecenie zapłaty; Płatność kartą"),
        )):
            with self.subTest(gateway=gateway, account=account, booking_lag=lag, description=description):
                amount, reference = f"{50 + index}.91", f"exact-{index}"
                confirmation = self.add_receipt(amount=amount, gateway=gateway)
                self.add_debit(reference, account=account, amount=amount, lag=lag, description=description)
                self.assert_exact(confirmation, reference, account=account)
                merchant = self.add_receipt(amount=amount, document_kind="receipt")
                self.assert_exact(confirmation, reference, account=account)
                merchant_detail = self.detail(merchant)
                self.assertEqual(merchant_detail["candidates"], [])
                self.assertNotIn("evidence_target", merchant_detail)

    def test_payment_confirmation_only_wins_over_one_related_merchant_receipt(self):
        confirmation = self.add_receipt(gateway="PayU")
        merchant = self.add_receipt(document_kind="receipt")
        self.add_debit("same-shop-debit")

        self.assert_exact(confirmation, "same-shop-debit")
        self.assertEqual(self.detail(merchant)["candidates"], [])

        second_purchase = self.add_receipt(document_kind="receipt", day=_DAY + timedelta(days=1))
        for identifier in (confirmation, merchant, second_purchase):
            self.assertEqual(self.detail(identifier)["candidates"], [])

    def test_same_shop_invoice_blocks_payment_confirmation_exact_debit(self):
        confirmation = self.add_receipt(gateway="PayU")
        invoice = self.add_receipt(document_kind="invoice")
        self.add_debit("invoice-debit")

        self.assertEqual(self.detail(confirmation)["candidates"], [])
        self.assertEqual(self.detail(invoice)["candidates"], [])

    def test_gateway_confirmation_wins_over_merchant_confirmation_and_merchant_can_be_evidence(self):
        gateway = self.add_receipt(gateway="PayU")
        merchant = self.add_receipt()
        self.add_debit("twin-debit")
        candidate = self.assert_exact(gateway, "twin-debit")
        self.assertEqual(self.detail(merchant)["candidates"], [])
        self.assertTrue(self.confirm(gateway, candidate)["linked"])
        merchant_detail = self.detail(merchant)
        self.assertEqual(merchant_detail["candidates"], [])
        self.assertEqual(merchant_detail["evidence_target"]["receipt_id"], gateway)
        self.assertFalse(merchant_detail["receipt"]["linked"])

    def test_gateway_and_merchant_can_share_an_order_without_a_bank_reference(self):
        confirmation = self.add_receipt(gateway="PayU", shop="PayU")
        merchant = self.add_receipt(document_kind="receipt")
        self.add_debit("opaque-debit")
        self.assertEqual(self.detail(confirmation)["candidates"], [])

        order_digest = gmail_store.digest(_REFERENCE_KEY, gmail_store.ORDER_REFERENCE_DOMAIN, "synthetic-order")
        with self.sessions.begin() as session:
            for identifier in (confirmation, merchant):
                session.add(db.AppMeta(key=gmail_store._payment_order_key(identifier), value=order_digest))

        self.assert_exact(confirmation, "opaque-debit")
        self.assertEqual(self.detail(merchant)["candidates"], [])

    def test_platform_payee_host_prefers_a_gateway_when_the_order_is_unique(self):
        confirmation = self.add_receipt(gateway="PayU", shop="Fikcyjne Płatności", payee_host="www.pyszne.pl")
        merchant = self.add_receipt(shop="Bar Zefir", forwarded_sender_domain="bar-zefir.pyszne.pl")
        self.add_debit("platform-debit")

        self.assert_exact(confirmation, "platform-debit")
        self.assertEqual(self.detail(merchant)["candidates"], [])

        # This order is outside the ordinary exact window but competes under the platform evidence rule.
        self.add_receipt(shop="Bistro Marta", forwarded_sender_domain="bistro-marta.pyszne.pl",
                         day=_DAY + timedelta(days=3))
        self.assertEqual(self.detail(confirmation)["candidates"], [])

    def test_merchant_payee_host_can_identify_a_related_document(self):
        confirmation = self.add_receipt(gateway="PayU", shop="Fikcyjne Płatności", payee_host="www.quenvale.pl")
        self.add_receipt(shop="Quenvale", document_kind="receipt")
        self.add_debit("merchant-debit")

        self.assert_exact(confirmation, "merchant-debit")

    def test_linked_same_amount_does_not_block_free_exact_and_reservation_rechecks_on_confirm(self):
        occupied = self.add_receipt(shop="Bursztynowa Antykwarnia")
        self.add_debit("already-linked", description="Bursztynowa Antykwarnia")
        candidate = self.assert_exact(occupied, "already-linked", strength="distinctive")
        self.assertTrue(self.confirm(occupied, candidate)["linked"])

        confirmation = self.add_receipt(gateway="PayU")
        self.add_debit("free", account="b", description="Koralowa Księgarnia")
        token = self.assert_exact(confirmation, "free", account="b")

        later = self.add_receipt(shop="Koralowa Księgarnia")
        candidate = self.assert_exact(later, "free", account="b", strength="distinctive")
        self.assertTrue(self.confirm(later, candidate)["linked"])
        with self.assertRaises(ReceiptError) as raised:
            self.confirm(confirmation, token)
        self.assertEqual((raised.exception.code, raised.exception.status), ("budget_receipt_tx_already_linked", 409))

    def test_two_free_exact_debits_stay_hidden_even_with_a_merchant_twin(self):
        confirmation = self.add_receipt(gateway="P24")
        self.add_receipt(document_kind="receipt")
        self.add_debit("first")
        self.add_debit("second", account="b")
        self.add_debit("round-up", amount="43", description="Płatność kartą")
        self.add_debit("near", amount="42.92", description=_SHOP)

        self.assertEqual(self.detail(confirmation)["candidates"], [])
        self.assertEqual(self.explain_missing_exact(confirmation, "a", "first"),
                         "2 free exact debits are in the suggestion window")

    def test_unrelated_or_equal_priority_unlinked_peers_still_block(self):
        for gateway, document_kind, shop, amount in (
            (None, "receipt", "Koralowa Księgarnia", "47.91"),
            ("Autopay", "payment_confirmation", _SHOP, "48.91"),
        ):
            with self.subTest(gateway=gateway, document_kind=document_kind, shop=shop):
                confirmation = self.add_receipt(amount=amount, gateway="PayU")
                peer = self.add_receipt(amount=amount, shop=shop, gateway=gateway, document_kind=document_kind)
                self.add_debit(amount, amount=amount)
                self.assertEqual(self.detail(confirmation)["candidates"], [])
                self.assertEqual(self.detail(peer)["candidates"], [])
                self.assertEqual(self.explain_missing_exact(confirmation, "a", amount),
                                 "another unlinked receipt has this as its sole free exact debit")

    def test_bank_merchant_text_alone_does_not_make_an_unlinked_gateway_a_twin(self):
        confirmation = self.add_receipt(gateway="PayU", shop="PayU")
        merchant = self.add_receipt(document_kind="receipt")
        self.add_debit("merchant-debit", description=_SHOP)

        self.assertEqual(self.detail(confirmation)["candidates"], [])
        self.assert_exact(merchant, "merchant-debit", strength="distinctive")

    def test_related_receipts_outside_each_others_date_window_still_block(self):
        confirmation = self.add_receipt(gateway="PayU", day=_DAY - timedelta(days=2))
        peer = self.add_receipt(document_kind="receipt", day=_DAY + timedelta(days=2))
        self.add_debit("between")

        self.assertEqual(self.detail(confirmation)["candidates"], [])
        self.assertEqual(self.detail(peer)["candidates"], [])

    def test_exact_beats_round_up_and_near_with_foreign_receipt_and_debit(self):
        confirmation = self.add_receipt(gateway="P24")
        self.add_receipt(owner="other", gateway="P24")
        self.add_debit("foreign-exact", account="foreign", description="P24")
        self.add_debit("local", description="P24")
        self.add_debit("round-up", amount="43", description="Płatność kartą")
        self.add_debit("near", amount="42.92", description=_SHOP)
        self.assert_exact(confirmation, "local", strength="generic")
