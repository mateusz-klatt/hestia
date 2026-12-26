"""Synthetic one-to-one receipt preview and existing confirmation integration."""
import json
import os
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import uuid4

from sqlalchemy import delete, event

from hestia import api_contract, authz, db, store_sql
from hestia.budget import receipt_api, receipt_bulk
from hestia.budget.device_token import DeviceTokenError
from hestia.budget.receipt_parser import RECEIPT_DRAFT_TTL_SECONDS
from hestia.budget.receipt_bulk import MAX_PREVIEW_RECEIPTS, MAX_PREVIEW_ROWS, ReceiptBulkPreview, _strong_debit
from hestia.budget.receipt_fx import write_receipt_conversion
from hestia.budget.receipt_parser import ReceiptError
from hestia.budget.receipt_store import MAX_CANDIDATES, BudgetReceiptStore
from tests import test_budget_api as http_fixture
from tests import test_budget_receipt_fx as fx_fixture
from tests import test_budget_receipts as fixture

_DAY = "2026-11-19"
_MERCHANT = "Synthetica Transit"
_VERSION_HEADER = "X-Hestia-Contract-Version"


class ReceiptBulkTests(fixture.AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.now = fx_fixture._NOW
        self.single_store = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"bulk-test")

    def receipt(self, **fields):
        with self.sessions.begin() as session:
            return fx_fixture._receipt(session, **({"currency": "PLN", "amount": "42.91", "day": _DAY,
                                                   "merchant": _MERCHANT} | fields))

    def bank(self, reference="match", *, account="a", amount="42.91", day=_DAY, **fields):
        return self.add_transaction(account, reference, **({
            "amount": amount, "booking_date": day, "value_date": day,
            "remittance_information": [f"Płatność kartą {_MERCHANT}"], "creditor_name": _MERCHANT,
        } | fields))

    def preview_payload(self, owner="owner"):
        store = ReceiptBulkPreview(self.sessions, clock=lambda: self.now, cursor_secret=b"bulk-test", actor=owner)
        payload = store.bulk_preview(owner)
        api_contract.BudgetReceiptBulkPreviewResult.model_validate(payload)
        return payload

    def preview(self, owner="owner"):
        return {row["receipt"]["receipt_id"]: row for row in self.preview_payload(owner)["rows"]}

    def add_pending_rows(self, count=1, **fields):
        defaults = dict(owner="owner", raw_shop_name=_MERCHANT, currency="PLN", total_amount="42",
                        receipt_date=_DAY, status="imported", source_kind="email", version=1,
                        created_at=self.now, updated_at=self.now)
        identifiers = [str(uuid4()) for _ in range(count)]
        with self.sessions.begin() as session:
            session.add_all(db.BudgetReceipt(id=receipt_id, **(defaults | fields)) for receipt_id in identifiers)
        return identifiers

    def candidates(self, receipt_id):
        return self.single_store.detail("owner", receipt_id, include_fx=True)["candidates"]

    def test_preview_is_read_only_and_requires_a_single_candidate(self):
        receipt_id = self.receipt()
        self.assertEqual(self.preview(), {})
        self.bank()
        row = self.preview()[receipt_id]
        self.assertEqual((row["receipt"]["status"], row["counterparty"], row["amount_delta"]),
                         ("imported", _MERCHANT, "0"))
        self.assertEqual(row["candidate"]["match_strength"], "distinctive")
        self.assertFalse(row["receipt"]["linked"])
        self.assertEqual(self.rows(db.BudgetAnalyticsAudit), [])

        self.bank("also-strong", account="d")
        self.assertEqual([row["match_strength"] for row in self.candidates(receipt_id)],
                         ["distinctive", "distinctive"])
        self.assertEqual(self.preview(), {})

        self.change_transaction("d", "also-strong", creditor_name="Synthetica", remittance_information=[])
        self.assertEqual(len(self.candidates(receipt_id)), 2)
        self.assertNotEqual(self.candidates(receipt_id)[1]["match_strength"], "distinctive")
        self.assertEqual(self.preview(), {})

    def test_preview_leaves_out_a_filled_in_date_but_still_counts_its_claim(self):
        guessed = self.receipt()
        self.bank()
        self.assertEqual(set(self.preview()), {guessed})
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, guessed).date_assumed = True
        self.assertEqual(self.preview(), {})
        self.assertEqual(len(self.candidates(guessed)), 1)
        # Another receipt must not take the payment as if nobody else could have it.
        self.receipt()
        self.assertEqual(self.preview(), {})

    def test_preview_excludes_shared_candidates_even_if_the_peer_has_other_choices(self):
        first = self.receipt(day="2026-11-16")
        self.bank()
        self.assertEqual(set(self.preview()), {first})
        second = self.receipt(day="2026-11-22")
        self.assertEqual(self.preview(), {})
        self.bank("peer-alternative", day="2026-11-25")
        self.assertEqual(len(self.candidates(first)), 1)
        self.assertEqual(len(self.candidates(second)), 2)
        self.assertEqual(self.preview(), {})

    def test_preview_respects_a_peers_generic_candidate(self):
        first = self.receipt()
        self.bank(creditor_name=f"{_MERCHANT} Market")
        self.assertEqual(set(self.preview()), {first})

        peer = self.receipt(merchant="Market")
        candidate, = self.candidates(peer)
        self.assertEqual(candidate["match_strength"], "generic")
        self.assertEqual(self.preview(), {})

    def test_preview_respects_a_peers_medium_round_up(self):
        peer = self.receipt(day="2026-11-24")
        self.bank(amount="43", day="2026-11-27", transaction_date=None)
        medium, = self.candidates(peer)
        self.assertEqual((medium["match_strength"], medium["match_rule"], medium["date_distance"]),
                         ("medium", "rounded_up", 3))
        self.assertEqual(self.preview(), {})

        first = self.receipt(amount="43", day="2026-11-24")
        # The matcher now suppresses a round-up if a same-currency receipt
        # has an exact claim. Exercise the preview's reservation independently.
        self.assertEqual(self.candidates(peer), [])
        self.assertEqual(set(self.preview()), {first})

        def candidates(store, session, owner, row, parsed, **options):
            if row.id == peer:
                return [medium]
            return BudgetReceiptStore._candidates(store, session, owner, row, parsed, **options)

        with mock.patch.object(ReceiptBulkPreview, "_candidates", candidates):
            self.assertEqual(self.preview(), {})

    def test_preview_offers_late_booked_strong_round_up_until_lagged_peer_reserves_it(self):
        # Tomorrow is the last receipt day in the preview. The debit's booking
        # date is three days past it, but its purchase date matches the receipt.
        rounded = self.receipt(day="2026-11-24")
        self.bank(amount="43", day="2026-11-27", transaction_date="2026-11-24", value_date=None,
                  remittance_information=[f"Płatność kartą {_MERCHANT}", "Original amount: EUR 10"])
        row = self.preview()[rounded]
        candidate = row["candidate"]
        self.assertEqual(
            (candidate["match_strength"], candidate["match_rule"], candidate["date_distance"], row["amount_delta"]),
            ("strong", "rounded_up", 0, "0.09"),
        )
        self.assertEqual((candidate["transaction_date"], candidate["booking_date"]), ("2026-11-24", "2026-11-27"))

        # A cross-currency receipt can claim the same debit without triggering
        # the round-up matcher's own same-currency peer suppression.
        peer = self.receipt(day="2026-11-23", currency="EUR", amount="10")
        competing, = self.candidates(peer)
        self.assertEqual(competing["fx"]["source"], "bank_remittance")
        self.assertEqual(competing["date_distance"], 1)
        self.assertEqual(competing["entry_reference"], candidate["entry_reference"])
        self.assertEqual(self.candidates(rounded)[0]["match_strength"], "strong")
        self.assertEqual(self.preview(), {})

    def test_preview_respects_a_peers_strength_none_suggestion(self):
        first = self.receipt()
        self.bank()
        self.assertEqual(set(self.preview()), {first})

        # Partial merchant evidence keeps the suggestion visible with strength "none".
        peer = self.receipt(merchant="Synthetica Unrelated")
        candidate, = self.candidates(peer)
        self.assertEqual(candidate["match_strength"], "none")
        self.assertEqual(self.preview(), {})

    def test_preview_respects_fx_evidence_even_when_exact_wins_in_details(self):
        first = self.receipt(amount="285.60", day=fx_fixture._DAY, merchant=fx_fixture._MERCHANT)
        fx_fixture.FXReceiptTests.bank(self, original=("EUR", "70"), rate="4.08", unit="EUR", amount="285.60")
        self.assertEqual(set(self.preview()), {first})

        peer = self.receipt(currency="EUR", amount="70", day=fx_fixture._DAY, merchant=fx_fixture._MERCHANT)
        self.assertEqual(self.candidates(peer), [])
        self.assertEqual(self.preview(), {})

    def test_preview_respects_ambiguous_fx_peers_omitted_from_receipt_details(self):
        self.bank(amount="444", day=fx_fixture._DAY)
        exact = self.receipt(amount="444", day=fx_fixture._DAY)
        self.assertEqual(set(self.preview()), {exact})

        with self.sessions.begin() as session:
            fx_fixture._cache(session)
        first = self.receipt(currency="EUR", amount="100", day=fx_fixture._DAY)
        second = self.receipt(currency="EUR", amount="100", day=fx_fixture._DAY)
        self.assertEqual(self.candidates(first), [])
        self.assertEqual(self.candidates(second), [])
        self.assertEqual(self.preview(), {})

    def test_preview_checks_strong_peer_candidates_beyond_the_detail_limit(self):
        first = self.receipt(day="2026-11-16")
        second = self.receipt(day="2026-11-22")
        self.bank("shared")
        for offset in range(MAX_CANDIDATES):
            self.bank(f"alternative-{offset}", day="2026-11-24")
        self.assertEqual(len(self.candidates(first)), 1)
        peer_references = {candidate["entry_reference"] for candidate in self.candidates(second)}
        self.assertEqual(len(peer_references), MAX_CANDIDATES)
        self.assertNotIn(fixture.reference_digest("shared"), peer_references)
        self.assertEqual(self.preview(), {})

    def test_preview_excludes_debits_already_linked_to_another_receipt(self):
        first = self.receipt()
        self.bank()
        row = self.preview()[first]
        self.single_store.confirm("owner", fx_fixture._values(row, row["candidate"]))
        self.receipt()
        self.assertEqual(self.preview(), {})

    def test_preview_can_reconfirm_existing_link_and_counts_linked_peer_without_replacement(self):
        first = self.receipt()
        self.bank()
        row = self.preview()[first]
        self.single_store.confirm("owner", fx_fixture._values(row, row["candidate"]))
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, first).status = "needs_review"
        row = self.preview()[first]
        self.assertEqual(row["receipt"]["linked_entry_ref"], row["candidate"]["entry_reference"])

        self.change_transaction("a", "match", amount="44")
        self.bank("replacement")
        self.assertEqual(len(self.candidates(first)), 1)
        self.assertEqual(self.preview(), {})
        self.receipt()
        self.assertEqual(self.preview(), {})

    def test_preview_accepts_late_invoice_id_matches_and_strong_round_ups(self):
        invoice = self.receipt(amount="82.28", day="2026-08-04", merchant="Synthetic Publisher")
        with self.sessions.begin() as session:
            document = session.get(db.BudgetReceipt, invoice)
            document.document_kind = "invoice"
            document.invoice_number = "Sy/482-A"
        self.bank("late-id", amount="82.28", day="2026-09-20", remittance_information=["SY 482.A"])

        rounded = self.receipt()
        self.bank(amount="43", day="2026-11-20")
        self.assertEqual(self.candidates(rounded)[0]["match_strength"], "medium")
        self.assertEqual(set(self.preview()), {invoice})
        self.change_transaction("a", "match", transaction_date=_DAY)
        rows = self.preview()
        self.assertEqual(rows[invoice]["candidate"]["match_strength"], "id")
        self.assertEqual(rows[rounded]["candidate"]["match_strength"], "strong")
        self.assertEqual(rows[rounded]["amount_delta"], "0.09")

        self.change_transaction("a", "match", creditor_name="Synthetic Other",
                                remittance_information=["Płatność kartą Synthetic Other"])
        self.assertEqual(self.candidates(rounded)[0]["match_strength"], "weak")
        self.assertEqual(set(self.preview()), {invoice})

    def test_preview_excludes_fx_refund_and_weak_or_manual_candidates(self):
        fx_fixture.FXReceiptTests.bank(self, original=("EUR", "70"), rate="4.08", unit="EUR", amount="285.60")
        fx = self.receipt(currency="EUR", amount="70", day=fx_fixture._DAY, merchant=fx_fixture._MERCHANT)
        self.assertEqual(self.candidates(fx)[0]["match_strength"], "id")
        self.assertIn("fx", self.candidates(fx)[0])

        weak = self.receipt()
        self.bank(creditor_name="Synthetic Other", remittance_information=[])
        self.assertEqual(self.candidates(weak)[0]["match_strength"], "none")

        self.bank("credit", amount="71", credit_debit_indicator="CRDT", debtor_name=_MERCHANT)
        refund = self.receipt(amount="71", kind="refund")
        self.assertEqual(self.candidates(refund)[0]["match_strength"], "distinctive")
        self.assertEqual(self.preview(), {})

    def test_strength_requires_an_exact_merchant_hit_except_for_top_tier_candidates(self):
        receipt = SimpleNamespace(total_amount="42.9100")
        exact_merchant = {"credit_debit_indicator": "DBIT", "amount": "42.91", "merchant_token_hit": True}
        for match_strength in ("generic", "none", "weak", "medium", "ambiguous"):
            with self.subTest(match_strength=match_strength):
                self.assertFalse(_strong_debit(receipt, {**exact_merchant, "match_strength": match_strength}))
        for match_strength in ("nip", "distinctive"):
            with self.subTest(match_strength=match_strength):
                candidate = {**exact_merchant, "match_strength": match_strength}
                self.assertTrue(_strong_debit(receipt, candidate))
                self.assertFalse(_strong_debit(receipt, {**candidate, "merchant_token_hit": False}))
                self.assertFalse(_strong_debit(receipt, {**candidate, "amount": "43"}))

    def test_preview_excludes_other_owner_and_uses_single_confirm_permissions(self):
        owner_receipt = self.receipt()
        other_receipt = self.receipt(owner="other")
        self.bank()
        self.bank(account="foreign")
        row = self.preview()[owner_receipt]
        self.assertEqual(set(self.preview("other")), {other_receipt})
        self.assertEqual(row["candidate"]["account_id"], self.accounts["a"])

        store_sql.activate_catalog_compat(path=self.path)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add(db.User(username="delegate", password_hash="unused", role="viewer"))
            session.flush()
            session.add_all(db.PermissionGrant(username="delegate", target_owner="owner", permission_id=permission)
                            for permission in ("budget.receipts.add", "budget.receipts.edit"))
        with self.assertRaisesRegex(DeviceTokenError, "budget_forbidden"):
            self.preview("delegate")

        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(db.PermissionGrant.username == "owner",
                            db.PermissionGrant.permission_id == "budget.receipts.match"))
        with self.assertRaisesRegex(DeviceTokenError, "budget_forbidden"):
            self.preview()
        with self.assertRaisesRegex(DeviceTokenError, "budget_forbidden"):
            self.single_store.confirm("owner", fx_fixture._values(row, row["candidate"]))

    def test_stale_confirmation_skips_only_that_row_and_never_changes_the_target(self):
        first = self.receipt()
        second = self.receipt(amount="73.58")
        self.bank()
        self.bank("independent", amount="73.58")
        rows = self.preview()
        old_request = fx_fixture._values(rows[first], rows[first]["candidate"])
        second_request = fx_fixture._values(rows[second], rows[second]["candidate"])
        self.change_transaction("a", "match", amount="42.92")
        self.bank("replacement")
        self.assertEqual(self.preview()[first]["candidate"]["entry_reference"], fixture.reference_digest("replacement"))
        with self.assertRaisesRegex(ReceiptError, "budget_receipt_stale_source"):
            self.single_store.confirm("owner", old_request)
        confirmed = self.single_store.confirm("owner", second_request)["receipt"]
        self.assertEqual(confirmed["linked_entry_ref"], fixture.reference_digest("independent"))
        with self.assertRaisesRegex(ReceiptError, "budget_receipt_conflict"):
            self.single_store.confirm("owner", second_request)
        self.assertEqual(self.single_store.detail("owner", first)["receipt"]["status"], "imported")
        self.assertEqual([(audit.subject_id, audit.action) for audit in self.rows(db.BudgetAnalyticsAudit)],
                         [(second, "confirm")])

    def test_preview_caps_display_rows_after_checking_the_considered_set(self):
        anchor = self.receipt(day="2026-11-20")
        self.bank()
        for offset in range(MAX_PREVIEW_ROWS):
            amount = str(200 + offset)
            self.receipt(amount=amount)
            self.bank(f"preview-{offset}", amount=amount)
        payload = self.preview_payload()
        self.assertTrue(payload["truncated"])
        self.assertEqual(len(payload["rows"]), MAX_PREVIEW_ROWS)
        self.assertEqual(payload["rows"][0]["receipt"]["receipt_id"], anchor)

        # The older peer sorts after all 101 other receipts, yet still reserves the anchor's sole debit.
        self.receipt(day="2026-11-16")
        payload = self.preview_payload()
        self.assertFalse(payload["truncated"])
        self.assertEqual(len(payload["rows"]), MAX_PREVIEW_ROWS)
        self.assertNotIn(anchor, {row["receipt"]["receipt_id"] for row in payload["rows"]})

    def test_preview_prefilters_before_matching_and_reports_an_exact_input_limit_as_complete(self):
        lower, = self.add_pending_rows(receipt_date="2025-10-19")
        upper, = self.add_pending_rows(receipt_date="2026-11-24")
        for fields in (
            {"receipt_date": None}, {"receipt_date": "2025-10-18"}, {"receipt_date": "2026-11-25"},
            {"total_amount": None}, {"total_amount": "0.00"}, {"total_amount": "-1"}, {"currency": None},
            {"payment_method": "cash"}, {"payment_method": "mixed"},
            {"status": "confirmed", "payment_method": "card"},
            {"status": "draft", "created_at": self.now - RECEIPT_DRAFT_TTL_SECONDS},
            {"status": "draft", "raw_text_expires_at": self.now - 1},
            {"owner": "other"}, {"evidence_for_receipt_id": upper},
        ):
            self.add_pending_rows(**fields)

        with (mock.patch.object(receipt_bulk, "MAX_PREVIEW_RECEIPTS", 2),
              mock.patch.object(ReceiptBulkPreview, "_candidates", autospec=True,
                                side_effect=BudgetReceiptStore._candidates) as match):
            self.assertEqual(self.preview_payload(), {"rows": [], "truncated": False})
        self.assertEqual([call.args[3].id for call in match.call_args_list], [upper, lower])

    def test_preview_match_work_and_sql_statement_count_plateau_above_the_input_limit(self):
        def measure():
            statements = []

            def record(_connection, _cursor, statement, parameters, _context, _executemany):
                statements.append((statement, parameters))

            event.listen(self.engine, "before_cursor_execute", record)
            try:
                with mock.patch.object(ReceiptBulkPreview, "_candidates", autospec=True,
                                       side_effect=BudgetReceiptStore._candidates) as match:
                    payload = self.preview_payload()
            finally:
                event.remove(self.engine, "before_cursor_execute", record)
            self.assertEqual(payload, {"rows": [], "truncated": True})
            self.assertEqual(match.call_count, MAX_PREVIEW_RECEIPTS)
            selection, = [(statement, parameters) for statement, parameters in statements
                          if "ORDER BY budget_receipts.receipt_date DESC" in statement]
            self.assertIn("LIMIT ? OFFSET ?", selection[0])
            self.assertEqual(selection[1][-2:], (MAX_PREVIEW_RECEIPTS + 1, 0))
            return len(statements)

        self.add_pending_rows(300)
        initial_statements = measure()
        self.add_pending_rows(300)
        self.assertEqual(measure(), initial_statements)

    def test_preview_reverse_reserves_the_251st_peer_in_one_batch(self):
        first = self.receipt(day="2026-11-20")
        unrelated = self.receipt(amount="71.51", day="2026-11-20")
        self.bank()
        self.bank("unrelated", amount="71.51")
        self.add_pending_rows(MAX_PREVIEW_RECEIPTS - 2, receipt_date="2026-11-21", total_amount="17")
        self.assertEqual(set(self.preview()), {first, unrelated})

        peer = self.receipt(day="2026-11-16", merchant="Synthetica Unrelated")
        candidate, = self.candidates(peer)
        self.assertEqual(candidate["match_strength"], "none")

        reverse_queries = []

        def record(_connection, _cursor, statement, _parameters, _context, _executemany):
            if statement.startswith("WITH bulk_preview_debits"):
                reverse_queries.append(statement)

        event.listen(self.engine, "before_cursor_execute", record)
        try:
            payload = self.preview_payload()
        finally:
            event.remove(self.engine, "before_cursor_execute", record)
        self.assertTrue(payload["truncated"])
        self.assertEqual([row["receipt"]["receipt_id"] for row in payload["rows"]], [unrelated])
        self.assertEqual(len(reverse_queries), 1)

    def test_preview_reverse_reserves_an_old_invoices_late_due_date_match(self):
        first = self.receipt()
        self.bank(remittance_information=[f"Płatność kartą {_MERCHANT}", "Sy 482.A"])
        self.assertEqual(set(self.preview()), {first})

        peer, = self.add_pending_rows(receipt_date="2025-09-16", total_amount="42.91", document_kind="invoice",
                                      due_date="2026-09-15", invoice_number="Sy/482-A")
        candidate, = self.candidates(peer)
        self.assertEqual(candidate["match_strength"], "id")
        self.assertEqual(self.preview_payload(), {"rows": [], "truncated": False})

    def test_preview_reverse_reserves_a_future_peer(self):
        first = self.receipt(day="2026-11-23")
        self.bank(day="2026-11-22")
        self.assertEqual(set(self.preview()), {first})

        peer = self.receipt(day="2026-11-25")
        candidate, = self.candidates(peer)
        self.assertEqual(candidate["match_strength"], "distinctive")
        self.assertEqual(self.preview_payload(), {"rows": [], "truncated": False})

    def test_preview_reverse_checks_lagged_round_up_compatibility(self):
        first = self.receipt(amount="43", day="2026-11-24")
        self.bank(amount="43", day="2026-11-27", transaction_date=None)
        self.assertEqual(set(self.preview()), {first})

        self.receipt(day="2026-11-25", amount="42.01")
        self.assertEqual(self.preview(), {})

    def test_preview_reverse_preserves_round_up_bounds_for_large_amounts(self):
        booked = "9007199254740995"
        self.bank(amount=booked, day="2026-11-27", transaction_date=None)
        peer = self.receipt(day="2026-11-25", amount="9007199254740994.01")
        candidate, = self.candidates(peer)
        self.assertEqual((candidate["match_rule"], candidate["rounding_delta"]), ("rounded_up", "0.99"))

        self.receipt(amount=booked, day="2026-11-24")
        self.assertEqual(self.preview(), {})

    def test_preview_reverse_checks_fx_tolerance_for_a_future_peer(self):
        first = self.receipt(amount="444", day="2026-11-23")
        self.bank(amount="444", day="2026-11-24")
        with self.sessions.begin() as session:
            fx_fixture._cache(session, day="2026-11-25")
        self.receipt(amount="10", currency="EUR", day="2026-11-25")
        self.assertEqual(set(self.preview()), {first})

        peer = self.receipt(amount="100", currency="EUR", day="2026-11-25")
        self.assertEqual(self.candidates(peer), [])
        self.assertEqual(self.preview(), {})

    def test_preview_reverse_reserves_explicit_cross_currency_matches(self):
        bank_offer = self.receipt(amount="285.60", day="2026-11-23", merchant=fx_fixture._MERCHANT)
        fx_fixture.FXReceiptTests.bank(self, original=("EUR", "70"), amount="285.60", day="2026-11-22")
        receipt_offer = self.receipt(amount="287", day="2026-11-23")
        self.bank(amount="287", day="2026-11-22")
        text_offer = self.receipt(amount="288", day="2026-11-23")
        self.bank("remittance", amount="288", day="2026-11-22",
                  remittance_information=[_MERCHANT, "Original amount: USD 190"])
        self.receipt(amount="10", currency="JPY", day="2026-11-25")
        self.assertEqual(set(self.preview()), {bank_offer, receipt_offer, text_offer})

        bank_claim = self.receipt(amount="70", currency="EUR", day="2026-11-25")
        self.assertEqual(self.candidates(bank_claim), [])
        self.assertEqual(set(self.preview()), {receipt_offer, text_offer})

        receipt_claim = self.receipt(amount="87", currency="GBP", day="2026-11-25")
        with self.sessions.begin() as session:
            write_receipt_conversion(session, "owner", receipt_claim, {"charged": [{"amount": "287", "currency": "PLN"}]})
        self.assertEqual(self.candidates(receipt_claim), [])
        self.assertEqual(set(self.preview()), {text_offer})

        text_claim = self.receipt(amount="190", currency="USD", day="2026-11-25")
        self.assertEqual(self.candidates(text_claim), [])
        self.assertEqual(self.preview(), {})


class ReceiptBulkHTTPTests(unittest.IsolatedAsyncioTestCase):
    rows = http_fixture.BudgetAPITests.rows
    headers = http_fixture.BudgetAPITests.headers
    token = http_fixture.BudgetAPITests.token
    assert_private_headers = http_fixture.BudgetAPITests.assert_private_headers
    post = fixture.ReceiptHTTPTests.post

    async def asyncSetUp(self):
        self.enterContext(mock.patch.dict(os.environ, {receipt_api.FLAG: "1", "HESTIA_BUDGET_JOBS_ENABLED": "0",
                                                       "HESTIA_BUDGET_POLLER_ENABLED": "0"}))
        await http_fixture.BudgetAPITests.asyncSetUp(self)

    async def test_preview_requires_supported_contract_private_browser_and_strict_body(self):
        for version in (None, "0.70.0", "0.72.0"):
            headers = self.headers("alice", origin=True)
            if version is not None:
                headers[_VERSION_HEADER] = version
            old = await self.post("bulk-preview", {}, headers=headers)
            self.assertEqual(old.status, 404, await old.text())

        headers = {**self.headers("alice", origin=True), _VERSION_HEADER: "0.73.0"}
        result = await self.post("bulk-preview", {}, headers=headers)
        self.assertEqual(result.status, 200, await result.text())
        self.assertEqual(await result.json(), {"rows": [], "truncated": False})
        self.assert_private_headers(result)
        for body in ({"owner": "bob"}, {"unknown": "a" * 1100}):
            invalid = await self.post("bulk-preview", body, headers=headers)
            self.assertIn(invalid.status, (400, 413))

        for user in ("viewer", "operator"):
            denied = await self.post("bulk-preview", {}, headers={**self.headers(user, origin=True),
                                                                  _VERSION_HEADER: "0.73.0"})
            self.assertEqual(denied.status, 403, await denied.text())
