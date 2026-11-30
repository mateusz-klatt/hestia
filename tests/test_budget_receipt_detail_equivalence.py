"""Compare receipt detail with pre-#354 code on the same synthetic ledger."""
from datetime import date, timedelta
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest

from sqlalchemy import insert

from hestia import db
from hestia.budget.analytics_core import financial_fingerprint
from hestia.budget.gmail_store import GATEWAY_REF_DOMAIN, digest
from hestia.budget.receipt_store import BudgetReceiptStore


_PARENT = "4c48100829b3d6018434288d618126e410ad3c3b"
_CAPTURE = "HESTIA_TEST_RECEIPT_DETAIL_BASELINE"
_REFERENCE_KEY = b"synthetic-equivalence-reference"
_GATEWAY_ID = "P24-SYN-654-321"
_CASES = ("exact", "generic", "none", "invoice-id", "gateway", "gateway-id", "fx", "round-up",
          "booking-round-up", "evidence", "group", "no-bank-data")


def _receipt_id(case):
    return f"10000000-0000-4000-8000-{_CASES.index(case) + 1:012d}"


def _receipt(identifier, day, amount, merchant, **changes):
    return dict(id=identifier, owner="owner", receipt_date=day, total_amount=amount, raw_shop_name=merchant,
                currency="PLN", status="imported", source_kind="email", document_kind="receipt",
                payment_method=None, version=1, created_at=1.0, updated_at=1.0) | changes


def _bank(account, reference, day, amount, merchant, **changes):
    payload = dict(amount=amount, currency="PLN", status="BOOK", credit_debit_indicator="DBIT",
                   booking_date=day, transaction_date=None, value_date=None, remittance_information=[merchant]) | changes
    return dict(account_id=account, entry_reference=reference, payload_json=json.dumps(payload),
                observed_at=1.0, uncertain=False)


def _seed(sessions):
    evidence_bank = _bank("checking", "evidence-debit", "2026-10-15", "37.42", "Fikcjusz Bistro")
    receipts = [
        _receipt(_receipt_id("exact"), "2026-07-08", "58.40", "Amber Bicycle Works"),
        _receipt(_receipt_id("generic"), "2026-07-18", "20.50", "Clover Sklep"),
        _receipt(_receipt_id("none"), "2026-08-10", "71.90", "Mistberry Studio"),
        _receipt(_receipt_id("invoice-id"), "2026-08-04", "156.82", "Synthetica Hosting",
                 document_kind="invoice", invoice_number="Sy/482-A", due_date="2026-08-20"),
        _receipt(_receipt_id("gateway"), "2026-08-20", "35.34", "Mistberry Press",
                 gateway="PayU", document_kind="payment_confirmation"),
        _receipt(_receipt_id("gateway-id"), "2026-08-05", "69.78", "Clover Hosting", document_kind="invoice",
                 invoice_number="SYN-X15-020", due_date="2026-08-20", gateway="p24",
                 gateway_ref_hmac=digest(_REFERENCE_KEY, GATEWAY_REF_DOMAIN, _GATEWAY_ID)),
        _receipt(_receipt_id("fx"), "2026-09-03", "100", "Fikcyjna Hosting", currency="EUR"),
        _receipt(_receipt_id("round-up"), "2026-09-15", "12.95", "Fikcyjna Przejazd"),
        _receipt(_receipt_id("booking-round-up"), "2026-09-16", "32.49", "Fikcyjna Przejazd"),
        _receipt(_receipt_id("evidence"), "2026-10-15", "37.42", "Fikcjusz Bistro"),
        _receipt(_receipt_id("group"), "2026-11-19", "12.95", "Synthetica Transit",
                 payment_method="card", card_last4="4321"),
        _receipt(_receipt_id("no-bank-data"), "2024-07-08", "58.40", "Amber Bicycle Works"),
        _receipt("10000000-0000-4000-8000-000000000201", "2026-10-15", "37.42", "Fikcjusz",
                 status="confirmed", payment_method="card", linked_account_id="checking", linked_entry_ref="evidence-debit",
                 linked_fingerprint=financial_fingerprint(json.loads(evidence_bank["payload_json"])),
                 linked_evidence="{}"),
        _receipt("10000000-0000-4000-8000-000000000202", "2026-11-19", "17.05", "Synthetica Transit",
                 status="confirmed", payment_method="card", card_last4="4321"),
    ]
    bank_rows = [
        _bank("card", "exact", "2026-07-09", "58.40", "Amber Bicycle Works", transaction_date="2026-07-08"),
        _bank("checking", "generic", "2026-07-18", "20.50", "Sklep"),
        _bank("checking", "opaque", "2026-08-10", "71.90", "Direct Debit"),
        _bank("checking", "invoice", "2026-12-18", "156.82", "Payment: s y.482 / a"),
        _bank("checking", "invoice-too-late", "2026-12-19", "156.82", "Payment: s y.482 / a"),
        _bank("checking", "gateway", "2026-08-20", "35.34", "PAYU PLATNOSC"),
        _bank("checking", "gateway-id", "2026-12-17", "69.78", _GATEWAY_ID),
        _bank("card", "fx", "2026-09-04", "408", "Fikcyjna Hosting Original amount: 100 EUR"),
        _bank("card", "ride", "2026-09-16", "13.00", "Płatność kartą Fikcyjna Przejazd",
              transaction_date="2026-09-15"),
        _bank("card", "booking-only-ride", "2026-09-19", "33.00", "Fikcyjna Przejazd"),
        _bank("checking", "non-card-ride", "2026-09-16", "13.00", "Fikcyjna Przejazd"),
        evidence_bank,
        _bank("card", "group-debit", "2026-11-20", "30", "Synthetica Transit", transaction_date="2026-11-19"),
    ]
    for index in range(720):
        day = (date(2025, 10, 1) + timedelta(days=index % 430)).isoformat()
        bank_rows.append(_bank("checking" if index % 3 else "card", f"historical-{index}", day,
                               f"{100 + index % 80}.27", f"Synthetic merchant {index % 40}"))

    with sessions.begin() as session:
        session.add(db.User(username="owner", password_hash="unused", role="admin"))
        session.add(db.AppMeta(key="users_authoritative", value="1"))
        session.flush()
        session.add(db.BudgetConnection(id="bank", owner="owner", application_id="synthetic-app",
                                       bank_name="Synthetic Bank", country="PL", enabled=True,
                                       next_attempt=0, failures=0))
        session.flush()
        session.add_all(db.BudgetAccount(id=account, connection_id="bank", owner="owner",
                                         identification_hash=account, enabled=True, configured=True,
                                         balances_json="[]", kind=kind)
                        for account, kind in (("card", "credit_card"), ("checking", "checking")))
        session.flush()
        session.execute(insert(db.BudgetTransaction), bank_rows)
        session.execute(insert(db.BudgetReceipt), receipts)
        session.execute(insert(db.BudgetReceiptLine), [
            dict(receipt_id=row["id"], owner="owner", line_no=1, line_kind="other", raw_name="Synthetic document",
                 raw_name_key="synthetic document", quantity="1", gross_line_total=row["total_amount"],
                 net_line_total=row["total_amount"])
            for row in receipts
        ])


def _detail(store, case):
    result = store.detail("owner", _receipt_id(case), include_display_shop_name=True,
                          include_evidence_target=True, include_fx=True)
    for key in ("candidates", "group_candidates"):
        for candidate in result.get(key, ()):
            # Compare the authenticated token contents, which are sealed with a random nonce.
            account, row_id, mac, id_match, rule, fx = store._open_candidate_token(
                candidate["candidate_token"], expect_group=key == "group_candidates",
            )
            candidate["candidate_token"] = [account, row_id, mac.hex(), id_match, rule, fx]
    return result


def _read_baseline(directory):
    root = Path(__file__).resolve().parents[1]
    archive = subprocess.run(["git", "archive", _PARENT, "hestia"], cwd=root, check=True,
                             capture_output=True, timeout=15).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        source.extractall(directory, filter="data")
    tests = directory / "tests"
    tests.mkdir()
    (tests / "__init__.py").touch()
    (tests / Path(__file__).name).write_bytes(Path(__file__).read_bytes())
    capture = directory / "baseline.json"
    run = subprocess.run([sys.executable, "-m", "unittest", "tests." + Path(__file__).stem], cwd=directory,
                         env=os.environ | {_CAPTURE: str(capture)}, capture_output=True, text=True, timeout=30)
    if run.returncode:
        raise AssertionError(run.stderr)
    return json.loads(capture.read_text(encoding="utf-8"))


class ReceiptDetailEquivalenceTests(unittest.TestCase):
    def test_matches_pre_354_receipt_detail(self):
        with TemporaryDirectory() as directory:
            _, sessions = db.init_db(Path(directory) / "ledger.db")
            try:
                _seed(sessions)
                store = BudgetReceiptStore(sessions, clock=lambda: 1.0, cursor_secret=b"synthetic-equivalence",
                                           ref_hmac_secret=_REFERENCE_KEY, card_accounts={"4321": ["card"]})
                actual = {case: _detail(store, case) for case in _CASES}
            finally:
                db.reset_engine_cache()
        if capture := os.environ.get(_CAPTURE):
            Path(capture).write_text(json.dumps(actual), encoding="utf-8")
            return
        with TemporaryDirectory() as directory:
            baseline = _read_baseline(Path(directory))
        self.maxDiff = None
        for case in _CASES:
            with self.subTest(case=case):
                self.assertEqual(baseline[case], actual[case])

        # Assert that equality cannot pass with a fixture missing a requested candidate kind.
        for case, strength in (("exact", "distinctive"), ("generic", "generic"), ("none", "none"),
                               ("invoice-id", "id"), ("gateway", "generic"), ("gateway-id", "id"), ("fx", "id"),
                               ("round-up", "strong"), ("booking-round-up", "medium")):
            with self.subTest(case=case):
                self.assertEqual([item["match_strength"] for item in baseline[case]["candidates"]], [strength])
        self.assertEqual(baseline["invoice-id"]["candidates"][0]["candidate_token"][4], "invoice_id")
        self.assertEqual(baseline["fx"]["candidates"][0]["fx"]["source"], "bank_remittance")
        for case in ("round-up", "booking-round-up"):
            self.assertEqual(baseline[case]["candidates"][0]["match_rule"], "rounded_up")
        self.assertEqual(baseline["evidence"]["candidates"], [])
        self.assertEqual(baseline["evidence"]["evidence_target"]["raw_shop_name"], "Fikcjusz")
        self.assertEqual(len(baseline["group"]["group_candidates"]), 1)
        self.assertIs(baseline["no-bank-data"]["no_bank_data"], True)
