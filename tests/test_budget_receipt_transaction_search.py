"""Synthetic ledger, privacy, query-plan and HTTP tests for the receipt picker."""
from __future__ import annotations

from datetime import UTC, date, datetime
from functools import partial
from itertools import product
import json
import os
from unittest import IsolatedAsyncioTestCase, mock
from uuid import uuid4

from sqlalchemy import delete, select

from hestia import api_contract, authz, db, store_sql, web
from hestia.budget import device_token, gmail_config, receipt_api, receipt_transaction_search as picker
from hestia.budget.receipt_fx_rates import _key as nbp_quote_key
from hestia.budget.receipt_parser import ReceiptError
from tests import test_budget_api as api_fixture
from tests.test_budget_analytics_store import AnalyticsCase
from tests.test_budget_receipts import confirm_values, receipt_text


def _receipt(store, owner):
    return store.parse_text(owner, receipt_text())


def _cache_eur(session, *, mid="4.0000"):
    day = date(2026, 11, 30)
    quote = {"no": "225/A/NBP/2026", "effectiveDate": day.isoformat(), "mid": mid}
    session.merge(db.AppMeta(key=nbp_quote_key("EUR", day), value=json.dumps({"quote": quote})))


class ReceiptTransactionSearchTests(AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.picker = picker.ReceiptTransactionSearch(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic")
        self.anchor = _receipt(self.picker, "owner")
        self.change_transaction("a", "debit", remittance_information=["Biedronka"])
        self.change_transaction("d", "debit-2", remittance_information=["Biedronka"])

    def _search(self, *, picker_details=False, picker_fx=False, **filters):
        return self.picker.search_transactions(
            "owner", {"receipt_id": self.anchor["receipt_id"], **filters}, include_picker_details=picker_details,
            include_picker_fx=picker_fx,
        )

    def _confirm(self, receipt, item, **changes):
        values = confirm_values(receipt, link={"transaction_id": item["id"]}, **changes)
        return self.picker.confirm_manual("owner", values)

    def _reserve(self, account, reference, member, evidence=None):
        group_id = str(uuid4())
        with self.sessions.begin() as session:
            session.add(db.BudgetReceiptLinkGroup(
                id=group_id, owner="owner", account_id=self.accounts[account], entry_reference=reference,
                currency="PLN", tx_amount="100", credit_debit_indicator="DBIT", evidence_receipt_id=evidence,
                status="needs_review", linked_fingerprint="synthetic", linked_evidence="{}",
                version=1, created_at=self.now, updated_at=self.now,
            ))
            session.flush()
            session.add(db.BudgetReceiptLinkMember(group_id=group_id, owner="owner", receipt_id=member))

    def test_filters_and_private_display(self):
        def search(**filters):
            return self._search(**({"wide": True, "amount_min": "0"} | filters))["items"]

        self.add_transaction("a", "lookup", amount="120.000000000000000001", booking_date="2026-12-30",
                             creditor={"name": "Fallback Shop"}, description="Synthetic title",
                             remittance_information=["Ordered Łyżki", "", 42])
        self.metadata("a", "lookup", {"creditor_name": "Łódź Market", "creditor_accounts": [
            {"scheme": "IBAN", "identification": "PL61109010140000071219812874"},
        ]})
        self.add_transaction("a", "early", amount="125", booking_date="2026-10-30")
        self.add_transaction("a", "late", amount="130", booking_date="2027-01-30")
        self.add_transaction("a", "euro", amount="120", currency="EUR", booking_date="2026-12-01")
        self.add_transaction("a", "pending", amount="120", status="PDNG", booking_date="2026-12-01")
        self.add_transaction("a", "masked", amount="115", booking_date="2026-11-28",
                             creditor_name="PL61109010140000071219812874",
                             remittance_information=["Sensitive 123456789012345678", "Domestic 87654321"])
        self.add_transaction("a", "uncertain", amount="110", booking_date="2026-12-01")
        self.change_transaction("a", "uncertain", uncertain=True)
        with self.sessions.begin() as session:
            session.add(db.BudgetAccountDisplay(
                account_id=self.accounts["a"], product="Synthetic debit card", masked_suffix="1234",
                observed_at=self.now, imported_at=self.now, digest="synthetic"
            ))
        exact, masked, lookup = search(account_id=self.accounts["a"])
        self.assertEqual([item["amount"] for item in (exact, masked, lookup)], ["100", "115", "120.000000000000000001"])
        self.assertEqual(lookup["counterparty"], "Łódź Market")
        self.assertTrue(lookup["account_label"].endswith("••1234"))
        self.assertNotIn("61109010140000071219812874", json.dumps(masked))
        self.assertNotIn("123456789012345678", json.dumps(masked))
        self.assertNotIn("87654321", json.dumps(masked))
        self.assertNotIn("61109010140000071219812874", json.dumps(lookup))
        self.assertEqual(search(query="  LODZ  "), [lookup])
        self.assertEqual(search(query="lyzki"), [lookup])
        self.assertEqual(search(query="synthetic title"), [lookup])
        self.assertEqual(search(query="' OR 1=1 --"), [])
        self.assertEqual(search(query="%"), [])
        self.assertEqual(search(query="87654321"), [])
        self.assertEqual(search(account_id=self.accounts["foreign"]), [])
        self.assertEqual(search(amount_min="120.000000000000000002"), [])
        self.assertEqual(search(amount_min=None, amount_max="120")[0]["amount"], "100")
        self.assertEqual(search(amount_min="110", date_from="2026-11-27", date_to="2026-11-29"), [masked])
        self.assertEqual(search(date_from=None, date_to=None, amount_min="121"), [])

    def test_date_defaults_are_bound_sql_parameters(self):
        today = date(2026, 12, 3)
        with self.sessions.begin() as session:
            receipt = session.get(db.BudgetReceipt, self.anchor["receipt_id"])

            def bounds(values):
                filters = picker._filters(values, receipt, today)
                params = picker._query("owner", receipt.id, filters, None, 25).compile().params
                return params["picker_start"], params["picker_end"]

            self.assertEqual(bounds({}), ("2026-10-31", "2027-01-29"))
            self.assertEqual(bounds({"date_from": None, "date_to": None}), ("2026-10-31", "2027-01-29"))
            self.assertEqual(bounds({"date_from": "2026-11-01"}), ("2026-11-01", "2027-01-29"))
            self.assertEqual(bounds({"date_from": "2025-01-01", "date_to": "2026-02-05"}), ("2025-01-01", "2026-02-05"))
            receipt.receipt_date = None
            self.assertEqual(bounds({}), ("2026-09-04", "2026-12-03"))
            self.assertEqual(bounds({"receipt_date": "2026-08-20"}), ("2026-07-21", "2026-10-19"))

    def test_merchant_and_amount_tolerance_with_wide_toggle(self):
        for reference, amount, shop in (
            ("minus", "95", "Biedronka"),
            ("plus", "105", "Biedronka"),
            ("medium", "106", "Biedronka"),
            ("different", "100.50", "Biedronkarnia"),
            ("wide-limit", "120", "Other merchant"),
            ("above-limit", "120.01", "Biedronka"),
        ):
            self.add_transaction("a", reference, amount=amount, creditor_name=shop)
        self.assertEqual([item["amount_delta"] for item in self._search()["items"]], ["0", "0", "-5", "5"])
        self.assertEqual([item["amount_delta"] for item in self._search(wide=True)["items"]],
                         ["0", "0", "0.5", "-5", "5", "6", "20"])
        self.assertEqual([item["amount"] for item in self._search(query="biedronka", amount_min="106")["items"]],
                         ["106", "120.01"])

    def test_gateway_total_plus_fee_is_included_and_labeled(self):
        with self.sessions.begin() as session:
            receipt = session.get(db.BudgetReceipt, self.anchor["receipt_id"])
            receipt.raw_shop_name, receipt.raw_nip, receipt.gateway = "Example Utilities", None, "Autopay"
            receipt.fee_amount = "6.89"
        self.add_transaction("a", "base", amount="100", creditor_name="Example Utilities")
        self.add_transaction("a", "fee", amount="106.89", creditor_name="Autopay")
        base, fee = self._search()["items"]
        self.assertEqual((base["amount_delta"], base["includes_fee"]), ("0", False))
        self.assertEqual((fee["amount_delta"], fee["includes_fee"]), ("6.89", True))
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, self.anchor["receipt_id"]).fee_amount = "0"
        self.assertEqual(self._search()["items"], [base])

    def test_partial_forward_uses_draft_fields_and_existing_confirm(self):
        receipt_id = str(uuid4())
        with self.sessions.begin() as session:
            session.add(db.BudgetReceipt(id=receipt_id, owner="owner", status="needs_review", source_kind="email",
                                         document_kind="invoice", forwarded_manually=1, raw_shop_name="przekazane ręcznie",
                                         created_at=self.now, updated_at=self.now, version=1))
        self.now = datetime(2026, 12, 3, tzinfo=UTC).timestamp()
        broad = self.picker.search_transactions("owner", {"receipt_id": receipt_id})["items"]
        self.assertEqual(len(broad), 2)
        self.assertIsNone(broad[0]["amount_delta"])

        self.add_transaction("a", "forwarded", amount="28", currency="EUR", booking_date="2026-08-25")
        self.add_transaction("a", "wrong-date", amount="28.77", currency="EUR", booking_date="2026-10-20")
        self.add_transaction("a", "wrong-amount", amount="32", currency="EUR", booking_date="2026-08-20")
        draft = {"receipt_id": receipt_id, "receipt_date": "2026-08-20", "total_amount": "28.77", "currency": "EUR"}
        item, = self.picker.search_transactions("owner", draft)["items"]
        self.assertEqual((item["date"], item["amount_delta"], item["currency"]), ("2026-08-25", "-0.77", "EUR"))
        dated, = self.picker.search_transactions("owner", draft, include_picker_details=True)["items"]
        self.assertEqual(dated["date_delta_days"], 5)
        confirm = {
            **draft, "expected_version": 1, "receipt_kind": "purchase", "receipt_time": None,
            "payment_method": "unknown", "link": {"transaction_id": item["id"]},
            "lines": [{"line_kind": "other", "raw_name": "Synthetic invoice", "ptu_code": None, "quantity": "1",
                       "raw_unit": None, "unit_price_raw": None, "gross_line_total": "28.77", "discount_amount": "0",
                       "net_line_total": "28.77"}],
        }
        with self.assertRaises(ReceiptError) as mismatch:
            self.picker.confirm_manual("owner", {**confirm, "currency": "PLN"})
        self.assertEqual(mismatch.exception.status, 409)
        saved = self.picker.confirm_manual("owner", confirm)["receipt"]
        self.assertTrue(saved["linked"])
        self.assertEqual((saved["receipt_date"], saved["total_amount"], saved["currency"]), ("2026-08-20", "28.77", "EUR"))

    def test_fx_uses_independent_currency_windows_and_accounts(self):
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, self.anchor["receipt_id"]).currency = "EUR"
            _cache_eur(session)
        for account, reference, amount, currency in (
            ("a", "lower-bound", "380", "PLN"),
            ("a", "exact", "400", "PLN"),
            ("a", "inside", "444", "PLN"),
            ("a", "upper-bound", "460", "PLN"),
            ("a", "above", "460.01", "PLN"),
            ("a", "below", "379.99", "PLN"),
            ("a", "eur-in", "102", "EUR"),
            ("a", "eur-only-wide", "110", "EUR"),
            ("foreign", "foreign-pln", "445", "PLN"),
        ):
            self.add_transaction(account, reference, amount=amount, currency=currency,
                                 remittance_information=["Biedronka"], booking_date="2026-11-30")

        def search(**changes):
            return self._search(picker_fx=True, sort="amount", **changes)

        rows = search()["items"]
        self.assertEqual([(item["currency"], item["amount"]) for item in rows],
                         [("PLN", "400"), ("EUR", "102"), ("PLN", "380"), ("PLN", "444"), ("PLN", "460")])
        self.assertEqual([item.get("delta_pct") for item in rows], ["0", None, "-5", "11", "15"])
        self.assertEqual(rows[1]["amount_delta"], "2")
        for row in (rows[0], *rows[2:]):
            self.assertEqual((row["pln_estimate"], row["amount_delta"], row["includes_fee"]), ("400", None, False))
        self.assertEqual([item["amount"] for item in search(amount_min="460.01", amount_max="461")["items"]], ["460.01"])
        self.assertEqual(search(amount_min="461")["items"], [])
        self.assertEqual([item["amount"] for item in search(amount_max="380")["items"]],
                         ["102", "380", "379.99", "110", "100", "100"])
        self.assertEqual([item["amount"] for item in search(amount_min="109", amount_max="380")["items"]],
                         ["380", "379.99", "110"])
        self.assertEqual({item["amount"] for item in search(wide=True)["items"]},
                         {"379.99", "380", "400", "444", "460", "460.01", "102", "110"})
        self.assertEqual(search(account_id=self.accounts["foreign"])["items"], [])
        self.assertEqual(search(fx=False)["items"], [rows[1]])
        self.assertEqual(search(total_amount="0")["items"], [])
        first = search(limit=2)
        self.assertEqual(first["items"], rows[:2])
        self.assertEqual(search(limit=3, cursor=first["next_cursor"])["items"], rows[2:])
        with self.assertRaises(ReceiptError):
            search(limit=3, cursor=first["next_cursor"], amount_min="381")
        self.assertEqual(search(receipt_date="2026-11-29")["items"], [rows[1]])
        with self.sessions.begin() as session:
            _cache_eur(session, mid="4.01")
        with self.assertRaises(ReceiptError):
            search(limit=3, cursor=first["next_cursor"])

    def test_pagination_and_cursor_scope(self):
        self.add_transaction("a", "same-day-a", amount="101", creditor_name="Biedronka")
        self.add_transaction("d", "same-day-d", amount="99", creditor_name="Biedronka")
        self.add_transaction("a", "later-date", amount="99", booking_date="2026-12-03", creditor_name="Biedronka")
        self.add_transaction("a", "decimal-first", amount="100.999999999999999999", booking_date="2026-12-07",
                             creditor_name="Biedronka")
        expected = self._search()["items"]
        self.assertEqual([(item["date"], item["amount"]) for item in expected], [
            ("2026-11-30", "100"), ("2026-11-29", "100"), ("2026-12-07", "100.999999999999999999"),
            ("2026-11-30", "101"), ("2026-11-30", "99"), ("2026-12-03", "99"),
        ])
        cursor, collected = None, []
        for _ in expected:
            page = self._search(limit=1, cursor=cursor)
            collected.extend(page["items"])
            cursor = page["next_cursor"]
        self.assertEqual(collected, expected)
        self.assertIsNone(cursor)
        first_cursor = self._search(limit=1)["next_cursor"]
        for invalid in ({"cursor": first_cursor, "query": "different"}, {"cursor": "broken"},
                        {"date_from": "2026-11-31"}, {"date_from": "2027-02-01"},
                        {"receipt_date": "2026-04-31"}, {"date_from": "2020-01-01"},
                        {"amount_min": "3", "amount_max": "2"}):
            with self.subTest(invalid=invalid), self.assertRaises(ReceiptError) as error:
                self._search(**invalid)
            self.assertEqual(error.exception.status, 400)

    def test_signed_day_deltas_and_keyset_order_for_each_sort(self):
        for reference, amount, booking_date in (
            ("same-day-a", "101", "2026-11-30"),
            ("same-day-b", "99", "2026-11-30"),
            ("plus-one", "100", "2026-12-01"),
            ("farther", "100.5", "2026-12-03"),
        ):
            self.add_transaction("a", reference, amount=amount, booking_date=booking_date, creditor_name="Biedronka")
        in_date_order = [(0, "100"), (0, "101"), (0, "99"), (-1, "100"), (1, "100"), (3, "100.5")]
        in_amount_order = [(0, "100"), (-1, "100"), (1, "100"), (3, "100.5"), (0, "101"), (0, "99")]
        self.assertEqual(self._search(picker_details=True), self._search(picker_details=True, sort="date"))
        for sort, expected, other_sort in (("date", in_date_order, "amount"), ("amount", in_amount_order, "date")):
            with self.subTest(sort=sort):
                full = self._search(picker_details=True, sort=sort)["items"]
                self.assertEqual([(item["date_delta_days"], item["amount"]) for item in full], expected)
                first = self._search(picker_details=True, sort=sort, limit=1)
                with self.assertRaises(ReceiptError) as error:
                    self._search(picker_details=True, sort=other_sort, cursor=first["next_cursor"], limit=1)
                self.assertEqual(error.exception.status, 400)
                with self.assertRaises(ReceiptError) as error:
                    self._search(picker_details=True, sort=sort, include_linked=True, cursor=first["next_cursor"], limit=1)
                self.assertEqual(error.exception.status, 400)
                cursor, collected = None, []
                for _ in expected:
                    page = self._search(picker_details=True, sort=sort, limit=1, cursor=cursor)
                    collected.extend(page["items"])
                    cursor = page["next_cursor"]
                self.assertEqual(collected, full)
                self.assertIsNone(cursor)

    def test_direct_and_group_reservations_rechecked_by_confirmation(self):
        other = self.picker.parse_text("owner", receipt_text(item="SYNTHETIC PRIVATE RECEIPT LINE"))
        member = _receipt(self.picker, "owner")
        self.picker.confirm("owner", confirm_values(member))
        evidence = _receipt(self.picker, "owner")
        self.picker.confirm("owner", confirm_values(evidence))
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, evidence["receipt_id"]).gateway = "synthetic"
        first, second = self._search()["items"]
        same_first = self.picker.search_transactions("owner", {"receipt_id": other["receipt_id"]})["items"][0]
        saved = self._confirm(other, same_first)["receipt"]
        self.assertTrue(saved["linked"])
        self.assertEqual(self._search()["items"], [second])
        self.assertEqual(self.picker.search_transactions("owner", {"receipt_id": other["receipt_id"]})["items"][0], same_first)
        default = self._search(picker_details=True)
        self.assertEqual(default, self._search(picker_details=True, include_linked=False))
        self.assertEqual([item["id"] for item in default["items"]], [second["id"]])
        self.assertIsNone(default["items"][0].get("linked_to"))
        self._reserve("d", "debit-2", member["receipt_id"], evidence["receipt_id"])
        self.assertEqual(self._search()["items"], [])
        self.assertEqual(self._search(picker_details=True)["items"], [])
        with self.sessions.begin() as session:
            owner_receipt = session.get(db.BudgetReceipt, other["receipt_id"])
            owner_receipt.raw_shop_name = "SYNTHETIC SHOP 001122334455"
            owner_receipt.total_amount = "123.45"
            owner_receipt.receipt_date = "2026-11-28"
        occupied_rows = self._search(picker_details=True, include_linked=True)["items"]
        self.assertEqual([item["id"] for item in occupied_rows], [first["id"], second["id"]])
        self.assertEqual([item["linked_to"] for item in occupied_rows], [
            {"kind": "receipt", "raw_shop_name": "[usunięto]", "receipt_date": "2026-11-28"}, {"kind": "group"},
        ])
        encoded = json.dumps(occupied_rows)
        for private in ("001122334455", "123.45", "SYNTHETIC PRIVATE RECEIPT LINE", other["receipt_id"]):
            self.assertNotIn(private, encoded)
        for own in (member, evidence):
            rows = self.picker.search_transactions("owner", {"receipt_id": own["receipt_id"]})["items"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["date"], second["date"])
        for occupied in occupied_rows:
            with self.assertRaises(ReceiptError) as error:
                self._confirm(self.anchor, occupied)
            self.assertEqual((error.exception.status, error.exception.code), (409, "budget_receipt_tx_already_linked"))

    def test_manual_selection_outside_suggestion_amount_and_date_then_reuses_own_link(self):
        self.add_transaction("b", "outside", amount="101.01", booking_date="2026-09-25", creditor_name="Biedronka")
        item, = self._search(account_id=self.accounts["b"], date_from="2026-09-01")["items"]
        result = self._confirm(self.anchor, item)
        self.assertEqual(result["receipt"]["linked_account_id"], self.accounts["b"])
        self.assertEqual(result["receipt"]["version"], 2)
        self.assertTrue(self._confirm(self.anchor, item, expected_version=2)["receipt"]["linked"])

    def test_transfer_leg_is_excluded_and_rejected_on_link(self):
        first, second = self._search()["items"]
        self.decide()
        self.assertEqual(self._search()["items"], [second])
        occupied, available = self._search(picker_details=True, include_linked=True)["items"]
        self.assertEqual(occupied["id"], first["id"])
        self.assertEqual(occupied["linked_to"], {"kind": "transfer"})
        self.assertEqual(available["id"], second["id"])
        self.assertIsNone(available.get("linked_to"))
        with self.assertRaises(ReceiptError) as error:
            self._confirm(self.anchor, occupied)
        self.assertEqual((error.exception.status, error.exception.code), (409, "budget_receipt_tx_already_linked"))

    def test_changed_or_invalid_transaction_returns_conflict(self):
        first, second = self._search()["items"]
        self.change_transaction("a", amount="101")
        self.change_transaction("d", reference="debit-2", status="PDNG")
        for item, changes in (
            (first, {}), (second, {}), (first, {"receipt_kind": "refund"}), (first, {"currency": "EUR"}),
            ({"id": "9999999999999999999." + "0" * 64}, {}),
            ({"id": "987654321." + "0" * 64}, {}),
        ):
            with self.subTest(item=item, changes=changes), self.assertRaises(ReceiptError) as error:
                self._confirm(self.anchor, item, **changes)
            self.assertEqual((error.exception.status, error.exception.code), (409, "budget_receipt_stale_source"))
        for changed in ({"currency": "USD"}, {"credit_debit_indicator": "CRDT"}):
            self.change_transaction("a", currency="PLN", credit_debit_indicator="DBIT")
            self.change_transaction("a", **changed)
            with self.assertRaises(ReceiptError) as error:
                self._confirm(self.anchor, first)
            self.assertEqual(error.exception.status, 409)
        with self.sessions.begin() as session:
            session.get(db.BudgetTransaction, (self.accounts["a"], "debit")).payload_json = "{"
        with self.assertRaises(ReceiptError) as error:
            self._confirm(self.anchor, first)
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self._search()["items"], [])

    def test_fallback_date_null_anchor_metadata_and_safe_labels(self):
        self.add_transaction("a", "fallback", amount="100", booking_date=None, value_date="2026-12-02",
                             creditor="not a party object", remittance_information=None)
        self.add_transaction("a", "overlong-title", amount="100", booking_date=None, value_date=None, transaction_date="2026-11-28",
                             creditor_name="   ", title="X" * 40000)
        self.add_transaction("a", "undated", amount="100", booking_date=None, value_date=None, transaction_date=None)
        self.add_transaction("a", "invalid-fallback", amount="100", booking_date=None, value_date=None,
                             transaction_date="2026-11-31")
        self.add_transaction("a", "invalid-amount", booking_date="2026-12-02", amount="bad")
        self.change_transaction("a", "debit", creditor_name="Original Name")
        fingerprint = self.fingerprint("a", "debit")
        self.metadata("a", "debit", {"creditor_name": "Untrusted stale override"}, fingerprint="stale")
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, self.anchor["receipt_id"]).receipt_date = None
            session.get(db.BudgetTransactionMetadata, (self.accounts["a"], "debit")).ledger_fingerprint = fingerprint
            session.get(db.BudgetTransactionMetadata, (self.accounts["a"], "debit")).payload_json = "{"
            session.add(db.BudgetAccountDisplay(
                account_id=self.accounts["a"], product="", masked_suffix="12345678",
                observed_at=self.now, imported_at=self.now, digest="synthetic"
            ))
        self.now = datetime(2026, 12, 3, tzinfo=UTC).timestamp()
        fallback, named, overlong = self._search(account_id=self.accounts["a"], wide=True)["items"]
        self.assertEqual((fallback["date"], fallback["counterparty"]), ("2026-12-02", None))
        self.assertEqual(named["counterparty"], "Original Name")
        self.assertEqual(overlong["date"], "2026-11-28")
        self.assertIsNone(overlong["title"])
        self.assertEqual(self._search(date_from="0001-01-01", date_to="0001-01-01", wide=True)["items"], [])
        self.assertNotIn("12345678", json.dumps(named))

    def test_search_plan_bounds_ledger_and_reservation_index_lookups(self):
        fixture_payload = self.transaction().payload_json
        with self.engine.begin() as connection:
            connection.exec_driver_sql("""
                WITH RECURSIVE synthetic(i) AS (VALUES (1) UNION ALL SELECT i + 1 FROM synthetic WHERE i < 12000)
                INSERT INTO budget_transactions(account_id, entry_reference, payload_json, observed_at, uncertain)
                SELECT ?, 'synthetic-' || i,
                       json_set(?, '$.booking_date', date('1980-01-01', '+' || i || ' days')), 1, 0
                FROM synthetic
            """, (self.accounts["a"], fixture_payload))
            connection.execute(db.BudgetReceipt.__table__.insert(), [
                dict(id=str(uuid4()), owner="owner", receipt_kind="purchase", receipt_date="2000-01-01",
                     total_amount="100", currency="PLN", payment_method="card", status="confirmed", source_kind="paste",
                     linked_account_id=self.accounts["a"], linked_entry_ref=f"synthetic-{number}",
                     linked_fingerprint="synthetic", linked_evidence="{}", version=1, created_at=1, updated_at=1)
                for number in range(1, 81)
            ])
            connection.exec_driver_sql("ANALYZE")
        with self.sessions() as session:
            receipt = session.get(db.BudgetReceipt, self.anchor["receipt_id"])
            filters = picker._filters({"amount_min": "100"}, receipt, date(2026, 11, 30))
            fx = picker.FxSearchFilters(picker.FxBasis("2026-11-30", "EUR", "4", "400"), ("380", "460"))
            for mode, account_id, cursor, include_linked in product(
                (None, fx), (None, self.accounts["a"]), (None, ("0010", 0, 123)), (False, True),
            ):
                scope = filters._replace(account_id=account_id, currency="PLN" if mode is None else "EUR")
                statement = picker._query("owner", receipt.id, scope, cursor, 10, fx=mode, include_linked=include_linked)
                compiled = statement.compile(self.engine, compile_kwargs={"render_postcompile": True})
                connection = session.connection()
                connection.connection.driver_connection.create_function(
                    "hestia_receipt_tx_rank", 3, partial(picker._rank, filters=scope, fx=mode),
                )
                plan = connection.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + compiled.string,
                    tuple(compiled.params[key] for key in compiled.positiontup),
                ).all()
                details = "\n".join(row[3] for row in plan)
                self.assertIn("SEARCH budget_transactions USING INDEX ix_budget_transactions_account_booking_date", details)
                self.assertIn("account_id=? AND <expr>>? AND <expr><?", details)
                self.assertIn("SEARCH budget_receipts USING INDEX uq_budget_receipts_tx_link", details)
                self.assertNotIn("SCAN budget_transactions", details)


class ReceiptTransactionSearchHTTPTests(IsolatedAsyncioTestCase):
    rows = api_fixture.BudgetAPITests.rows
    token = api_fixture.BudgetAPITests.token
    headers = api_fixture.BudgetAPITests.headers
    get = api_fixture.BudgetAPITests.get
    post = api_fixture.BudgetAPITests.post

    async def asyncSetUp(self):
        flags = mock.patch.dict(os.environ, {receipt_api.FLAG: "1", "HESTIA_BUDGET_JOBS_ENABLED": "0",
                                            "HESTIA_BUDGET_POLLER_ENABLED": "0",
                                            "HESTIA_BUDGET_CONSENT_ENABLED": "0"})
        flags.start()
        self.addCleanup(flags.stop)
        self.addCleanup(device_token.reset_limits)
        await api_fixture.BudgetAPITests.asyncSetUp(self)
        key_file = self.path.parent / "synthetic-rule.key"
        key_file.touch(mode=0o600)
        key_file.write_bytes(b"k" * 32)
        key = mock.patch.dict(os.environ, {"HESTIA_BUDGET_RULE_KEY_FILE": str(key_file)})
        key.start()
        self.addCleanup(key.stop)
        self.anchor = await self._draft()

    async def _draft(self, user="alice", text=None):
        response = await self.post("receipts/parse-text", {"text": text or receipt_text()}, user=user)
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def _post(self, endpoint, body, *, user="alice", version="0.67.0", origin=True):
        headers = self.headers(user, origin=origin)
        if version is not None:
            headers["X-Hestia-Contract-Version"] = version
        return await self.post("receipts/" + endpoint, body, headers=headers)

    async def _device(self, user="alice", name="Synthetic picker"):
        response = await self.client.post(device_token.PAIR_PATH, json={}, headers=self.headers(user, origin=True))
        self.assertEqual(response.status, 200, await response.text())
        code = (await response.json())["code"]
        response = await self.client.post(device_token.REDEEM_PATH, json={"code": code, "device_name": name})
        self.assertEqual(response.status, 200, await response.text())
        token = await response.json()
        self.assertEqual(token["scope"], "receipts")
        return token

    def _device_headers(self, device, version=api_contract.CONTRACT_VERSION):
        return {"Authorization": "Bearer " + device["token"],
                "X-Hestia-Contract-Version": version}

    def _filters(self, **changes):
        return {"receipt_id": self.anchor["receipt_id"], "wide": True, "amount_min": "0", **changes}

    async def _device_search(self, device, *, version=api_contract.CONTRACT_VERSION, **changes):
        return await self.client.post(device_token.TRANSACTION_SEARCH_PATH, json=self._filters(**changes),
                                      headers=self._device_headers(device, version))

    @staticmethod
    def _add_transaction(session, account, reference, **changes):
        payload = api_fixture.transaction(reference, **({"amount": "100", "booking_date": "2026-11-30"} | changes))
        session.add(db.BudgetTransaction(account_id=account, entry_reference=reference,
                                         payload_json=json.dumps(payload), observed_at=web._now(), uncertain=False))

    async def test_contract_owner_privacy_framing_and_advertisement(self):
        body = {"receipt_id": self.anchor["receipt_id"], "wide": True, "amount_min": "0"}
        for version in (None, "0.66.0"):
            response = await self._post("transaction-search", body, version=version)
            self.assertEqual((response.status, (await response.json())["error"]), (404, "budget_receipt_not_found"))
        major, minor, _patch = map(int, api_contract.CONTRACT_VERSION.split("."))
        for version in (f"{major}.{minor + 1}.0", "garbage"):
            response = await self._post("transaction-search", body, version=version)
            self.assertEqual((response.status, (await response.json())["error"]),
                             (400, "budget_receipt_contract_version_invalid"))
        self.assertEqual((await self._post("transaction-search", body, user="bob")).status, 404)
        self.assertEqual((await self._post("transaction-search", body, origin=False)).status, 403)
        self.assertEqual((await self._post("transaction-search", {**body, "limit": 51})).status, 400)
        too_wide = await self._post("transaction-search", {**body, "date_from": "2025-01-01", "date_to": "2026-02-06"})
        self.assertEqual(too_wide.status, 400)
        self.assertEqual((await self.client.post(receipt_api.PREFIX + "/transaction-search", data="{}", headers={
            **self.headers(origin=True), "X-Hestia-Contract-Version": "0.67.0",
        })).status, 415)
        response = await self._post("transaction-search", body)
        self.assertEqual(response.status, 200, await response.text())
        api_fixture.BudgetAPITests.assert_private_headers(self, response)
        result = api_contract.BudgetReceiptTransactionSearchResult.model_validate(await response.json())
        self.assertEqual([item.title for item in result.items], ["Alice private description"])
        current = await self._post("transaction-search", body, version="0.68.0")
        self.assertEqual(current.status, 200, await current.text())
        self.assertEqual(await current.json(), result.model_dump(exclude_unset=True))
        result = await self.get("connections")
        self.assertTrue((await result.json())["capabilities"]["receipt_transaction_search"])
        with mock.patch.dict(os.environ, {receipt_api.FLAG: "0"}):
            self.assertEqual((await self._post("transaction-search", body)).status, 404)

    async def test_picker_contract_gates_requests_fields_and_preserves_legacy_order(self):
        with self.sessions.begin() as session:
            self._add_transaction(session, self.alice_id, "exact-but-farther", booking_date="2026-12-03")
            self._add_transaction(session, self.alice_id, "closer", amount="102")
        body = self._filters(amount_max="102")
        original = await self._post("transaction-search", body)
        legacy = await self._post("transaction-search", body, version="0.75.0")
        self.assertEqual(legacy.status, 200, await legacy.text())
        self.assertEqual(await legacy.read(), await original.read())
        legacy_items = (await legacy.json())["items"]
        self.assertEqual([item["amount"] for item in legacy_items], ["100", "102"])
        for item in legacy_items:
            self.assertNotIn("date_delta_days", item)
            self.assertNotIn("linked_to", item)
        for extra in ({"sort": "date"}, {"include_linked": True}):
            rejected = await self._post("transaction-search", {**body, **extra}, version="0.75.0")
            self.assertEqual((rejected.status, (await rejected.json())["error"]), (400, "budget_receipt_invalid_request"))

        current = await self._post("transaction-search", body, version="0.76.0")
        self.assertEqual(current.status, 200, await current.text())
        result = await current.json()
        api_contract.BudgetReceiptTransactionSearchResult.model_validate(result)
        self.assertEqual([(item["amount"], item["date_delta_days"]) for item in result["items"]], [("102", 0), ("100", 3)])
        amount = await self._post("transaction-search", {**body, "sort": "amount"}, version="0.76.0")
        self.assertEqual(amount.status, 200, await amount.text())
        self.assertEqual([item["id"] for item in (await amount.json())["items"]], [item["id"] for item in legacy_items])
        malformed = await self._post("transaction-search", {**body, "sort": "invalid"}, version="0.76.0")
        self.assertEqual((malformed.status, (await malformed.json())["error"]), (400, "budget_receipt_invalid_request"))

        device = await self._device()
        legacy_device = await self._device_search(device, version="0.75.0", amount_max="102")
        self.assertEqual(legacy_device.status, 200, await legacy_device.text())
        self.assertEqual(await legacy_device.read(), await legacy.read())
        current_device = await self._device_search(device, version="0.76.0", amount_max="102")
        self.assertEqual(current_device.status, 200, await current_device.text())
        self.assertEqual(await current_device.json(), result)

    async def test_fx_picker_contract_and_stale_manual_confirmation(self):
        first, second = await self._draft(), await self._draft()
        with self.sessions.begin() as session:
            for draft in (first, second):
                draft["draft"]["currency"] = "EUR"
                session.get(db.BudgetReceipt, draft["receipt_id"]).currency = "EUR"
            _cache_eur(session)
            for account, ref, amount, currency in (
                (self.alice_id, "pln-fx", "444", "PLN"),
                (self.alice_id, "pln-override", "490", "PLN"),
                (self.alice_id, "euro", "99", "EUR"),
                (self.alice_id, "euro-override", "110", "EUR"),
                (self.bob_id, "foreign-pln", "445", "PLN"),
            ):
                self._add_transaction(session, account, ref, amount=amount, currency=currency,
                                      remittance_information=["Biedronka"])

        device = await self._device()
        body = {"receipt_id": first["receipt_id"], "sort": "amount"}
        legacy = await self._post("transaction-search", body, version="0.76.0")
        self.assertEqual(legacy.status, 200, await legacy.text())
        same, = (await legacy.json())["items"]
        self.assertEqual(same["currency"], "EUR")
        self.assertNotIn("pln_estimate", same)
        self.assertNotIn("delta_pct", same)
        rejected = await self._post("transaction-search", {**body, "fx": True}, version="0.76.0")
        self.assertEqual((rejected.status, (await rejected.json())["error"]), (400, "budget_receipt_invalid_request"))
        legacy_device = await self._device_search(device, version="0.76.0", wide=False, amount_min=None, **body)
        self.assertEqual(legacy_device.status, 200, await legacy_device.text())
        self.assertEqual(await legacy_device.json(), await legacy.json())

        current = await self._post("transaction-search", body, version="0.77.0")
        self.assertEqual(current.status, 200, await current.text())
        result = await current.json()
        api_contract.BudgetReceiptTransactionSearchResult.model_validate(result)
        self.assertNotIn("fx_unavailable", result)
        euro, pln = result["items"]
        self.assertEqual(euro, same)
        self.assertEqual((pln["currency"], pln["amount"], pln["pln_estimate"], pln["delta_pct"]),
                         ("PLN", "444", "400", "11"))

        async def device_search(**extra):
            return await self.client.post(
                device_token.TRANSACTION_SEARCH_PATH, json={**body, "receipt_id": second["receipt_id"], **extra},
                headers=self._device_headers(device, "0.77.0"),
            )

        same_owner = await device_search(fx=True)
        self.assertEqual(same_owner.status, 200, await same_owner.text())
        _, peer_pln = (await same_owner.json())["items"]
        self.assertEqual(peer_pln, {**pln, "id": peer_pln["id"]})
        opted_out = await self._post("transaction-search", {**body, "fx": False}, version="0.77.0")
        self.assertEqual(await opted_out.json(), await legacy.json())
        overrides = {"amount_min": "489.5", "amount_max": "490"}
        legacy_range = await self._post("transaction-search", {**body, **overrides}, version="0.76.0")
        self.assertEqual(await legacy_range.json(), {"items": [], "next_cursor": None})
        widened = await self._post("transaction-search", {**body, **overrides}, version="0.77.0")
        self.assertEqual(widened.status, 200, await widened.text())
        override, = (await widened.json())["items"]
        self.assertEqual((override["amount"], override["delta_pct"]), ("490", "22.5"))

        confirm = confirm_values(first, link={"transaction_id": pln["id"]})
        legacy_confirm = await self._post("confirm", confirm, version="0.76.0")
        self.assertEqual((legacy_confirm.status, (await legacy_confirm.json())["error"]),
                         (409, "budget_receipt_stale_source"))
        with self.sessions.begin() as session:
            session.delete(session.get(db.AppMeta, nbp_quote_key("EUR", date(2026, 11, 30))))
        no_quote_bounds = {"amount_min": "109", "amount_max": "110"}
        fallback = await self._post("transaction-search", {**body, **no_quote_bounds}, version="0.77.0")
        self.assertEqual(fallback.status, 200, await fallback.text())
        fallback_result = await fallback.json()
        self.assertTrue(api_contract.BudgetReceiptTransactionSearchResult.model_validate(fallback_result).fx_unavailable)
        fallback_row, = fallback_result["items"]
        self.assertEqual((fallback_row["currency"], fallback_row["amount"]), ("EUR", "110"))
        legacy_fallback = await self._post("transaction-search", {**body, **no_quote_bounds}, version="0.76.0")
        self.assertEqual(await legacy_fallback.json(), {"items": [fallback_row], "next_cursor": None})
        device_fallback = await device_search(**no_quote_bounds)
        self.assertEqual(device_fallback.status, 200, await device_fallback.text())
        device_result = await device_fallback.json()
        device_row, = device_result["items"]
        self.assertEqual(device_result, {**fallback_result, "items": [{**fallback_row, "id": device_row["id"]}]})
        unavailable = await self._post("confirm", confirm, version="0.77.0")
        self.assertEqual((unavailable.status, (await unavailable.json())["error"]),
                         (409, "budget_receipt_stale_source"))
        with self.sessions.begin() as session:
            _cache_eur(session, mid="4.01")
        stale = await self._post("confirm", confirm, version="0.77.0")
        self.assertEqual((stale.status, (await stale.json())["error"]), (409, "budget_receipt_stale_source"))
        with self.sessions.begin() as session:
            _cache_eur(session)
        successful = await self._post("confirm", confirm, version="0.77.0")
        self.assertEqual(successful.status, 200, await successful.text())
        linked = (await successful.json())["receipt"]
        self.assertEqual((linked["currency"], linked["linked_account_id"]), ("EUR", self.alice_id))

        peer_confirm = confirm_values(second, link={"transaction_id": peer_pln["id"]})
        already_linked = await self.client.post(device_token.CONFIRM_PATH, json=peer_confirm,
                                               headers=self._device_headers(device, "0.77.0"))
        self.assertEqual((already_linked.status, (await already_linked.json())["error"]),
                         (409, "budget_receipt_tx_already_linked"))
        now_available = await device_search()
        self.assertEqual([(row["currency"], row["amount"]) for row in (await now_available.json())["items"]],
                         [("EUR", "99")])
        wider_device = await device_search(**overrides)
        peer_override, = (await wider_device.json())["items"]
        device_confirm = await self.client.post(
            device_token.CONFIRM_PATH, json=confirm_values(second, link={"transaction_id": peer_override["id"]}),
            headers=self._device_headers(device, "0.77.0"),
        )
        self.assertEqual(device_confirm.status, 200, await device_confirm.text())
        self.assertEqual((await device_confirm.json())["receipt"]["linked_account_id"], self.alice_id)

    async def test_linked_picker_offers_evidence_only_when_attachment_would_be_eligible(self):
        target = await self._draft(text=receipt_text(item="SYNTHETIC PRIVATE RECEIPT LINE"))
        foreign = await self._draft("bob")
        with self.sessions.begin() as session:
            self._add_transaction(session, self.alice_id, "target-row",
                                  remittance_information=["Synthetic bank 112233445566778899"])
            self._add_transaction(session, self.bob_id, "foreign-target-row")
        for owner, draft in (("alice", target), ("bob", foreign)):
            response = await self._post("transaction-search", self._filters(
                receipt_id=draft["receipt_id"], amount_max="101",
            ), user=owner)
            row, = (await response.json())["items"]
            response = await self._post("confirm", confirm_values(draft, link={"transaction_id": row["id"]}), user=owner)
            self.assertEqual(response.status, 200, await response.text())
        with self.sessions.begin() as session:
            owner_receipt = session.get(db.BudgetReceipt, target["receipt_id"])
            owner_receipt.raw_shop_name = "BIEDRONKA 001122334455"
            owner_receipt.total_amount = "123.45"
            session.get(db.BudgetReceipt, foreign["receipt_id"]).raw_shop_name = "PRIVATE FOREIGN STALL"

        filters = self._filters(amount_max="101", include_linked=True)
        minimal = {"kind": "receipt", "raw_shop_name": "[usunięto]", "receipt_date": "2026-11-30"}

        async def linked_item():
            response = await self._post("transaction-search", filters, version="0.76.0")
            self.assertEqual(response.status, 200, await response.text())
            result = await response.json()
            api_contract.BudgetReceiptTransactionSearchResult.model_validate(result)
            encoded = await response.text()
            for value in ("001122334455", "112233445566778899", "123.45", "SYNTHETIC PRIVATE RECEIPT LINE",
                          "PRIVATE FOREIGN STALL", foreign["receipt_id"]):
                self.assertNotIn(value, encoded)
            row, = result["items"]
            return row

        occupied = await linked_item()
        self.assertEqual(occupied["linked_to"], minimal)
        denied = await self._post("confirm", confirm_values(self.anchor, link={"transaction_id": occupied["id"]}),
                                  version="0.76.0")
        self.assertEqual((denied.status, (await denied.json())["error"]), (409, "budget_receipt_tx_already_linked"))

        with self.sessions.begin() as session:
            source = session.get(db.BudgetReceipt, self.anchor["receipt_id"])
            source.status, source.source_kind, source.import_expires_at = "imported", "email", 2_900_000_000
        offer = {"target_receipt_id": target["receipt_id"], "target_expected_version": 2}
        self.assertEqual((await linked_item())["linked_to"], {**minimal, "evidence": offer})

        device = await self._device()
        old_device = await self._device_search(device, version="0.75.0", amount_max="101")
        self.assertEqual(old_device.status, 200, await old_device.text())
        self.assertEqual((await old_device.json())["items"], [])
        denied = await self._device_search(device, version="0.75.0", include_linked=True)
        self.assertEqual((denied.status, (await denied.json())["error"]), (400, "budget_receipt_invalid_request"))
        current_device = await self._device_search(device, version="0.76.0", amount_max="101", include_linked=True)
        self.assertEqual(current_device.status, 200, await current_device.text())
        device_row, = (await current_device.json())["items"]
        self.assertEqual(device_row, {**occupied, "linked_to": {**minimal, "evidence": offer}})

        body = {"receipt_id": self.anchor["receipt_id"], "expected_version": self.anchor["version"], **offer}
        with self.sessions.begin() as session:
            owner_receipt = session.get(db.BudgetReceipt, target["receipt_id"])
            owner_receipt.version = 3
            owner_receipt.raw_shop_name, owner_receipt.raw_nip = "Unrelated Synthetic Stall", None
        denied = await self._post("attach-evidence", body, version="0.76.0")
        self.assertEqual((denied.status, (await denied.json())["error"]), (409, "budget_receipt_stale_source"))
        self.assertEqual((await linked_item())["linked_to"], {**minimal, "raw_shop_name": "Unrelated Synthetic Stall"})
        body["target_expected_version"] = 3
        self.assertEqual((await self._post("attach-evidence", body, version="0.76.0")).status, 409)
        with self.sessions.begin() as session:
            session.get(db.BudgetReceipt, target["receipt_id"]).raw_shop_name = "BIEDRONKA 001122334455"
        result = await self._post("attach-evidence", body, version="0.76.0")
        self.assertEqual(result.status, 200, await result.text())
        self.assertEqual((await result.json())["receipt"]["evidence_for_receipt_id"], target["receipt_id"])

    async def test_existing_confirm_route_with_manual_choice_and_standard_candidate_shape(self):
        body = {"receipt_id": self.anchor["receipt_id"], "wide": True, "amount_min": "0"}
        response = await self._post("transaction-search", body)
        item, = (await response.json())["items"]
        confirm = confirm_values(self.anchor, link={"transaction_id": item["id"]})
        self.assertEqual((await self._post("confirm", confirm, version="0.66.0")).status, 400)
        self.assertEqual((await self._post("confirm", confirm, version="invalid")).status, 400)
        response = await self._post("confirm", confirm)
        self.assertEqual(response.status, 200, await response.text())
        saved = (await response.json())["receipt"]
        self.assertTrue(saved["linked"])
        response = await self._post("confirm", confirm_values(self.anchor, expected_version=saved["version"]))
        self.assertEqual(response.status, 200, await response.text())
        self.assertFalse((await response.json())["receipt"]["linked"])

    async def test_confirm_conflict_when_ledger_is_claimed_after_search(self):
        response = await self.post("receipts/parse-text", {"text": receipt_text()})
        other = await response.json()
        selections = []
        for receipt in (other, self.anchor):
            response = await self._post("transaction-search", {"receipt_id": receipt["receipt_id"],
                                                               "wide": True, "amount_min": "0"})
            item, = (await response.json())["items"]
            selections.append(confirm_values(receipt, link={"transaction_id": item["id"]}))
        self.assertEqual((await self._post("confirm", selections[0])).status, 200)
        response = await self._post("confirm", selections[1])
        self.assertEqual((response.status, (await response.json())["error"]), (409, "budget_receipt_tx_already_linked"))

    async def test_browser_picker_still_requires_browser(self):
        device = await self._device()
        response = await self.post("receipts/transaction-search", self._filters(), headers=self._device_headers(device))
        self.assertEqual(response.status, 403)

    async def test_device_picker_and_manual_confirm_require_contract_0_71(self):
        device = await self._device()
        path = device_token.TRANSACTION_SEARCH_PATH
        bearer = {"Authorization": "Bearer " + device["token"]}
        header = "X-Hestia-Contract-Version"
        old_headers = {**bearer, header: "0.70.0"}
        picker_headers = {**bearer, header: "0.71.0"}

        for headers in (bearer, old_headers):
            response = await self.client.post(path, json=self._filters(), headers=headers)
            self.assertEqual((response.status, (await response.json())["error"]), (404, "budget_receipt_not_found"))

        with mock.patch.object(device_token, "DETAIL_LIMIT", 1):
            response = await self.client.post(path, json=self._filters(), headers=picker_headers)
            self.assertEqual(response.status, 200, await response.text())
            item, = (await response.json())["items"]
            params = {"receipt_id": self.anchor["receipt_id"]}
            for headers, status in ((picker_headers, 429), (old_headers, 200), (bearer, 200)):
                response = await self.client.get(device_token.DETAIL_PATH, params=params, headers=headers)
                self.assertEqual(response.status, status, await response.text())

        confirm = confirm_values(self.anchor, link={"transaction_id": item["id"]})
        response = await self.client.post(device_token.CONFIRM_PATH, json=confirm, headers=old_headers)
        self.assertEqual((response.status, (await response.json())["error"]), (403, "budget_browser_session_required"))
        response = await self.client.post(device_token.CONFIRM_PATH, json=confirm, headers=picker_headers)
        self.assertEqual(response.status, 200, await response.text())
        self.assertTrue((await response.json())["receipt"]["linked"])

    async def test_device_picker_requires_token_and_rejects_browser_credentials(self):
        path = device_token.TRANSACTION_SEARCH_PATH
        for headers, status in (({}, 401), ({"Authorization": "Bearer invalid"}, 401),
                                ({"Authorization": "Bearer " + "A" * 43}, 401),
                                (self.headers(origin=True), 403)):
            with self.subTest(headers=tuple(headers)):
                response = await self.client.post(path, json=self._filters(), headers={
                    **headers, "X-Hestia-Contract-Version": api_contract.CONTRACT_VERSION,
                })
                self.assertEqual(response.status, status, await response.text())

    async def test_device_picker_requires_live_owner_match_grant_and_issued_permission(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.execute(delete(db.PermissionGrant).where(
                db.PermissionGrant.username == "alice", db.PermissionGrant.target_owner == "alice",
                db.PermissionGrant.permission_id.in_(("budget.view", "budget.edit")),
            ))
        tokens = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=api_fixture.SECRET)
        allowed = tokens.exchange("alice", "Synthetic review", generation=0)
        view_only = tokens.exchange("alice", "Synthetic receipt viewer", generation=0)
        self.assertEqual(allowed["scope"], "receipts")
        self.assertIn("budget.receipts.match", allowed["issued_permissions"])
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="alice", permission_id="budget.view", target_owner="alice"))
            session.get(db.BudgetReceiptDeviceToken, view_only["token_id"]).issued_permissions = json.dumps([
                "budget.receipts.view", "budget.receipts.add",
            ])
        wrong_scope = tokens.exchange("alice", "Synthetic budget viewer", generation=0)
        self.assertEqual(wrong_scope["scope"], "device")
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, wrong_scope["token_id"]).issued_permissions = json.dumps([
                "budget.view",
            ])
        picker_filters = {"version": "0.77.0", "sort": "date", "include_linked": True, "fx": True}
        response = await self._device_search(allowed, **picker_filters)
        self.assertEqual(response.status, 200, await response.text())
        item, = (await response.json())["items"]
        self.assertEqual(item["date_delta_days"], -10)
        self.assertIsNone(item.get("linked_to"))
        confirm = confirm_values(self.anchor, link={"transaction_id": item["id"]})
        for unauthorized in (view_only, wrong_scope):
            with self.subTest(device=unauthorized["token_id"]):
                denied = await self._device_search(unauthorized, **picker_filters)
                self.assertEqual((denied.status, (await denied.json())["error"]), (403, "budget_forbidden"))
                denied = await self.client.post(device_token.CONFIRM_PATH, json=confirm,
                                                headers=self._device_headers(unauthorized))
                self.assertEqual((denied.status, (await denied.json())["error"]), (403, "budget_forbidden"))
        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(
                db.PermissionGrant.username == "alice", db.PermissionGrant.target_owner == "alice",
                db.PermissionGrant.permission_id == "budget.receipts.match",
            ))
            session.add(db.PermissionGrant(username="alice", permission_id="budget.receipts.match", target_owner="bob"))
        denied = await self._device_search(allowed, **picker_filters)
        self.assertEqual((denied.status, (await denied.json())["error"]), (403, "budget_forbidden"))
        denied = await self.client.post(device_token.CONFIRM_PATH, json=confirm, headers=self._device_headers(allowed))
        self.assertEqual((denied.status, (await denied.json())["error"]), (403, "budget_forbidden"))

    async def test_device_picker_rejects_foreign_receipt_cursor_and_manual_link(self):
        alice, bob = await self._device(), await self._device("bob")
        bob_draft = await self._draft("bob")
        with self.sessions.begin() as session:
            self._add_transaction(session, self.bob_id, "bob-picker-row")
        response = await self._device_search(bob, receipt_id=bob_draft["receipt_id"], limit=1)
        self.assertEqual(response.status, 200, await response.text())
        bob_page = await response.json()
        bob_item, = bob_page["items"]
        self.assertIsNotNone(bob_page["next_cursor"])
        response = await self._device_search(alice)
        self.assertEqual(response.status, 200, await response.text())
        item, = (await response.json())["items"]
        self.assertEqual(item["title"], "Alice private description")
        response = await self._device_search(alice, account_id=self.bob_id)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(await response.json(), {"items": [], "next_cursor": None})
        self.assertEqual((await self._device_search(alice, receipt_id=bob_draft["receipt_id"])).status, 404)
        self.assertEqual((await self._device_search(alice, limit=1, cursor=bob_page["next_cursor"])).status, 400)
        for draft in (self.anchor, bob_draft):
            values = confirm_values(draft, link={"transaction_id": bob_item["id"]})
            response = await self.client.post(device_token.CONFIRM_PATH, json=values, headers=self._device_headers(alice))
            self.assertEqual(response.status, 404, await response.text())
        self.assertEqual([(row.version, row.linked_account_id) for row in self.rows(db.BudgetReceipt)],
                         [(1, None), (1, None)])

    async def test_device_picker_matches_browser_account_scope_cap_order_and_keyset(self):
        device = await self._device()
        extra, disabled = (str(uuid4()) for _ in range(2))
        mapping = mock.patch.dict(os.environ, {gmail_config.CARD_ACCOUNTS_ENV: json.dumps({"5555": [self.alice_id]})})
        mapping.start()
        self.addCleanup(mapping.stop)
        with self.sessions.begin() as session:
            alice = session.get(db.BudgetAccount, self.alice_id)
            session.get(db.BudgetReceipt, self.anchor["receipt_id"]).card_last4 = "5555"
            session.add_all(db.BudgetAccount(id=account, connection_id=alice.connection_id, owner="alice",
                                             identification_hash=account, enabled=enabled, balances_json="[]")
                            for account, enabled in ((extra, True), (disabled, False)))
            session.flush()
            self._add_transaction(session, extra, "extra", amount="99", remittance_information=["Extra owned account"])
            self._add_transaction(session, disabled, "disabled", remittance_information=["Disabled owned account"])
            for index in range(51):
                self._add_transaction(session, self.alice_id, f"page-row-{index}", amount=str(100 + index))

        response = await self._post("transaction-search", self._filters(limit=50))
        self.assertEqual(response.status, 200, await response.text())
        browser = await response.json()
        response = await self._device_search(device, version="0.71.0", limit=50)
        self.assertEqual(response.status, 200, await response.text())
        api_fixture.BudgetAPITests.assert_private_headers(self, response)
        page = await response.json()
        self.assertEqual(page["items"], browser["items"])
        self.assertEqual(len(page["items"]), 50)
        self.assertEqual([item["amount_delta"] for item in page["items"]], ["0", "-1", *map(str, range(1, 49))])
        self.assertEqual(page["items"][1]["title"], "Extra owned account")
        self.assertNotIn("Disabled owned account", json.dumps(page))
        for account, items in ((extra, [page["items"][1]]), (disabled, [])):
            response = await self._device_search(device, version="0.71.0", account_id=account)
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual(await response.json(), {"items": items, "next_cursor": None})
        cursor = page["next_cursor"]
        self.assertIsNotNone(cursor)
        response = await self._device_search(device, version="0.71.0", limit=50, cursor=cursor)
        self.assertEqual(response.status, 200, await response.text())
        final = await response.json()
        self.assertEqual([item["amount_delta"] for item in final["items"]], ["49", "50", "12345678901234567790.12345"])
        self.assertIsNone(final["next_cursor"])
        self.assertEqual(len({item["id"] for item in page["items"] + final["items"]}), 53)
        tampered = ("A" if cursor[0] != "A" else "B") + cursor[1:]
        for invalid in ({"limit": 51}, {"cursor": tampered}, {"cursor": cursor, "query": "changed filter"}):
            with self.subTest(changes=tuple(invalid)):
                self.assertEqual((await self._device_search(device, version="0.71.0", **invalid)).status, 400)

    async def test_device_picker_shares_per_device_detail_quota(self):
        device, second = await self._device(), await self._device(name="Synthetic second picker")
        params = {"receipt_id": self.anchor["receipt_id"]}
        with mock.patch.object(device_token, "DETAIL_LIMIT", 2):
            detail = await self.client.get(device_token.DETAIL_PATH, params=params, headers=self._device_headers(device))
            self.assertEqual(detail.status, 200, await detail.text())
            result = await self._device_search(device)
            self.assertEqual(result.status, 200, await result.text())
            for denied in (await self._device_search(device), await self.client.get(
                device_token.DETAIL_PATH, params=params, headers=self._device_headers(device),
            )):
                self.assertEqual((denied.status, (await denied.json())["error"]), (429, "device_token_rate_limited"))
                self.assertGreater(int(denied.headers["Retry-After"]), 0)
            self.assertEqual((await self._device_search(second)).status, 200)
            self.assertEqual((await self._post("transaction-search", self._filters())).status, 200)

    async def test_device_manual_confirm_revalidates_without_fx_and_audits_actor(self):
        draft = await self._draft(text=receipt_text() + "\nCharged amount: EUR 25.00")
        device = await self._device()
        reference = "synthetic-manual-link"
        with self.sessions.begin() as session:
            self._add_transaction(session, self.alice_id, reference, amount="100",
                                  remittance_information=["Biedronka synthetic purchase"])
        response = await self._device_search(device, receipt_id=draft["receipt_id"], amount_max="120")
        self.assertEqual(response.status, 200, await response.text())
        item, = (await response.json())["items"]
        confirm = confirm_values(draft, link={"transaction_id": item["id"]})
        headers = self._device_headers(device)
        with self.sessions.begin() as session:
            row = session.get(db.BudgetTransaction, (self.alice_id, reference))
            row.uncertain = True
        denied = await self.client.post(device_token.CONFIRM_PATH, json=confirm, headers=headers)
        self.assertEqual((denied.status, (await denied.json())["error"]), (409, "budget_receipt_stale_source"))
        with self.sessions.begin() as session:
            row = session.get(db.BudgetTransaction, (self.alice_id, reference))
            row.uncertain = False
            original = row.payload_json
            row.payload_json = json.dumps({**json.loads(original), "amount": "101"})
        denied = await self.client.post(device_token.CONFIRM_PATH, json=confirm, headers=headers)
        self.assertEqual((denied.status, (await denied.json())["error"]), (409, "budget_receipt_stale_source"))
        with self.sessions.begin() as session:
            row = session.get(db.BudgetTransaction, (self.alice_id, reference))
            row.payload_json = json.dumps({**json.loads(original), "currency": "EUR", "amount": "25"})
        detail = await self.client.get(device_token.DETAIL_PATH, params={"receipt_id": draft["receipt_id"]},
                                       headers=headers)
        self.assertEqual(detail.status, 200, await detail.text())
        fx, = (await detail.json())["candidates"]
        self.assertEqual(fx["fx"]["source"], "receipt_charged")
        denied = await self.client.post(device_token.CONFIRM_PATH, json=confirm, headers=headers)
        self.assertEqual((denied.status, (await denied.json())["error"]), (409, "budget_receipt_stale_source"))
        with self.sessions.begin() as session:
            row = session.get(db.BudgetTransaction, (self.alice_id, reference))
            row.payload_json = original
        response = await self.client.post(device_token.CONFIRM_PATH, json=confirm, headers=headers)
        self.assertEqual(response.status, 200, await response.text())
        saved = (await response.json())["receipt"]
        self.assertEqual((saved["linked"], saved["linked_account_id"], saved["version"]), (True, self.alice_id, 2))
        self.assertNotIn("fx_link", saved)
        with self.sessions() as session:
            receipt = session.get(db.BudgetReceipt, draft["receipt_id"])
            self.assertEqual(receipt.linked_entry_ref, reference)
            self.assertNotIn("fx", json.loads(receipt.linked_evidence))

        actor = {"actor": "alice", "device_name": None, "token_id": device["token_id"]}
        audits = self.rows(db.BudgetAnalyticsAudit)
        search_audit, = (row for row in audits if row.action == "receipt_transaction_search")
        self.assertEqual((search_audit.owner, search_audit.subject_type, search_audit.subject_id),
                         ("alice", "receipt_device_token", device["token_id"]))
        self.assertEqual(json.loads(search_audit.after_json), actor)
        confirm_audit, = (row for row in audits if row.action == "confirm")
        self.assertEqual((confirm_audit.owner, confirm_audit.subject_type, confirm_audit.subject_id),
                         ("alice", "receipt", draft["receipt_id"]))
        self.assertEqual(json.loads(confirm_audit.after_json)["actor"], actor["actor"])
