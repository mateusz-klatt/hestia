"""Keep imported receipt detail equivalent and indexed as the ledger grows."""
from datetime import date, timedelta
import json
from pathlib import Path
import re
import tempfile
import unittest

from sqlalchemy import event, insert, update

from hestia import db
from hestia.budget.analytics_core import financial_fingerprint
from hestia.budget.receipt_store import BudgetReceiptStore
from tests.test_budget_analytics_core import payload


_DATE = "2026-11-19"
_SHOP = "Synthetica Transit"
_ACCOUNTS = ("card", "bank-disabled", "foreign", *(f"bank-{i}" for i in range(7)))
# Captured from the unmodified 4c48100 store on the fixture below.
_BASELINE = Path(__file__).parent / "fixtures" / "receipt-detail-4c48100.json"


def _receipt_id(number):
    return f"10000000-0000-4000-8000-{number:012d}"


def _receipt(number, **changes):
    return dict(
        id=_receipt_id(number), owner="owner", version=1, created_at=1.0, updated_at=1.0,
        raw_shop_name=_SHOP, receipt_date=_DATE, total_amount="12.95", currency="PLN",
        payment_method="card", status="imported", source_kind="email",
    ) | changes


def _transaction(account, reference, raw):
    return dict(account_id=account, entry_reference=reference, payload_json=raw, observed_at=1.0, uncertain=False)


class ImportedDetailPerformanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.engine, self.sessions = db.init_db(Path(directory.name) / "detail.db")
        self.store = BudgetReceiptStore(
            self.sessions, clock=lambda: 1.0, cursor_secret=b"synthetic-detail",
            card_accounts={"4321": ["card"], "5678": ["bank-0"]},
        )
        with self.sessions.begin() as session:
            session.add_all([db.User(username=owner, password_hash="unused", role="admin")
                             for owner in ("owner", "other")])
            session.add(db.AppMeta(key="users_authoritative", value="1"))
            session.flush()
            for bank, owner, enabled in (("active", "owner", True), ("disabled", "owner", False),
                                         ("foreign", "other", True)):
                session.add(db.BudgetConnection(
                    id=bank, owner=owner, application_id="synthetic-app", bank_name="Synthetic Bank",
                    country="PL", enabled=enabled, next_attempt=0, failures=0,
                ))
            session.flush()
            for account in _ACCOUNTS:
                bank = {"bank-disabled": "disabled", "foreign": "foreign"}.get(account, "active")
                session.add(db.BudgetAccount(
                    id=account, connection_id=bank, owner="other" if bank == "foreign" else "owner",
                    identification_hash=account, enabled=True, configured=True, balances_json="[]",
                    kind="credit_card" if account == "card" else "unknown",
                ))
            session.flush()
            session.execute(insert(db.BudgetReceipt), [
                _receipt(1),
                _receipt(2, status="confirmed", total_amount="17.05", card_last4="4321"),
                _receipt(3, status="confirmed", total_amount="17.05", card_last4="5678"),
                _receipt(4, receipt_date="2024-01-01"),
                _receipt(5, total_amount=None),
            ])
            regular = payload(amount="12.95", transaction_date=_DATE, booking_date=None, value_date=None,
                              remittance_information=[])
            group = payload(amount="30", transaction_date=_DATE, booking_date=_DATE, value_date=_DATE,
                            remittance_information=[_SHOP])
            disabled = payload(amount="12.95", transaction_date=None, booking_date=None, value_date=_DATE,
                               remittance_information=[_SHOP])
            # The two exact matches tie on rank and reference, with rowids in reverse account order.
            session.execute(insert(db.BudgetTransaction), [
                _transaction("card", "shared-ref", json.dumps(regular)),
                _transaction("card", "group-debit", json.dumps(group)),
                _transaction("bank-disabled", "shared-ref", json.dumps(disabled)),
                _transaction("bank-disabled", "disabled-group", json.dumps(group)),
                _transaction("foreign", "shared-ref", json.dumps(regular)),
                _transaction("foreign", "foreign-group", json.dumps(group)),
                _transaction("card", "malformed", "{"),
                _transaction("card", "duplicate-key", json.dumps(regular)[:-1] + ', "amount":"12.95"}'),
                _transaction("card", "reserved-group", json.dumps(group)),
            ])
            session.add(db.BudgetReceipt(**_receipt(
                6, status="needs_review", total_amount="30", linked_account_id="card",
                linked_entry_ref="reserved-group", linked_fingerprint=financial_fingerprint(group),
                linked_evidence="{}",
            )))
            session.add(db.BudgetTransactionMetadata(
                owner="owner", account_id="card", entry_reference="shared-ref", source="api", version=1,
                ledger_fingerprint=financial_fingerprint(regular), observed_at=1.0,
                payload_json=json.dumps({"creditor_name": _SHOP}),
            ))

    def _detail(self, number):
        result = self.store.detail(
            "owner", _receipt_id(number), include_display_shop_name=True, include_evidence_target=True, include_fx=True,
        )
        for key in ("candidates", "group_candidates"):
            for candidate in result.get(key, ()):
                # Compare the authenticated payload. The sealed token uses a fresh nonce.
                account, row_id, mac, id_match, rule, fx = self.store._open_candidate_token(
                    candidate["candidate_token"], expect_group=key == "group_candidates",
                )
                candidate["candidate_token"] = [account, row_id, mac.hex(), id_match, rule, fx]
        return result

    def test_matches_baseline_detail_responses(self):
        expected = json.loads(_BASELINE.read_text(encoding="utf-8"))
        for number in (1, 4, 5):
            with self.subTest(receipt=_receipt_id(number)):
                self.assertEqual(self._detail(number), expected[str(number)])

    def _grow_ledger(self):
        start = date(2025, 10, 1)
        with self.sessions.begin() as session:
            session.execute(insert(db.BudgetTransaction), [
                _transaction(
                    "card" if i < 5200 else _ACCOUNTS[1 + i % 9], f"historical-{i}",
                    json.dumps(payload(
                        amount="2.50", transaction_date=(start + timedelta(days=i % 430)).isoformat(),
                        booking_date=(start + timedelta(days=i % 430 + 1)).isoformat(), value_date=None,
                        remittance_information=["Synthetic historical entry"], bank_notes="x" * 2400,
                    )),
                ) for i in range(8000)
            ])
            session.execute(insert(db.BudgetReceipt), [
                _receipt(i + 10, raw_shop_name="Synthetic unrelated shop", total_amount="31.50",
                         receipt_date=_DATE if i < 45 else (start + timedelta(days=i % 390)).isoformat())
                for i in range(544)
            ])

    def _record_detail(self, number):
        statements = []

        def record(_connection, _cursor, statement, parameters, _context, _executemany):
            statements.append((statement, parameters))

        event.listen(self.engine, "before_cursor_execute", record)
        try:
            result = self._detail(number)
        finally:
            event.remove(self.engine, "before_cursor_execute", record)
        return result, statements

    def test_detail_statement_count_and_index_plans_at_production_size(self):
        expected, small_statements = self._record_detail(1)
        self.assertEqual(len(expected["candidates"]), 2)
        self.assertEqual(len(expected["group_candidates"]), 1)
        self._grow_ledger()
        for analyze in (False, True):
            with self.subTest(analyze=analyze):
                if analyze:
                    with self.engine.begin() as connection:
                        connection.exec_driver_sql("ANALYZE")
                    self.engine.dispose()
                result, statements = self._record_detail(1)
                self.assertEqual(result, expected)
                self.assertEqual(len(statements), len(small_statements))
                self.assertLessEqual(len(statements), 45)
                outside, outside_statements = self._record_detail(4)
                self.assertEqual(outside["candidates"], [])
                self.assertEqual(outside["group_candidates"], [])
                self.assertTrue(outside["no_bank_data"])
                self._assert_transaction_plans(statements + outside_statements)

    def test_round_up_probes_dates_with_one_enabled_account(self):
        self._grow_ledger()
        day = "2026-08-19"
        with self.sessions.begin() as session:
            session.execute(update(db.BudgetAccount).where(
                db.BudgetAccount.owner == "owner", db.BudgetAccount.id != "card",
            ).values(enabled=False))
            session.add(db.BudgetReceipt(**_receipt(7, receipt_date=day, payment_method=None)))
            session.execute(insert(db.BudgetTransaction), _transaction("card", "round-up", json.dumps(payload(
                amount="13.00", transaction_date=day, booking_date="2026-08-20", value_date=None,
                remittance_information=[_SHOP],
            ))))

        result, statements = self._record_detail(7)
        candidate, = result["candidates"]
        self.assertEqual((candidate["account_id"], candidate["match_rule"], candidate["match_strength"]),
                         ("card", "rounded_up", "strong"))
        self._assert_transaction_plans(statements)

    def _assert_transaction_plans(self, statements):
        probes = 0
        reservation_checks = 0
        with self.engine.connect() as connection:
            for statement, parameters in statements:
                if "budget_transactions" not in statement:
                    continue
                rows = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
                plan = "\n".join(row[3] for row in rows)
                self.assertNotRegex(plan, r"\bSCAN (?:TABLE )?budget_transactions\b")
                date_fields = re.findall(
                    r"json_extract\(budget_transactions\.payload_json, "
                    r"'\$\.(transaction_date|booking_date|value_date)'\) END\) BETWEEN", statement,
                )
                if date_fields:
                    probes += 1
                    if "budget_receipts" in statement:
                        reservation_checks += 1
                        self.assertNotRegex(plan, r"(?m)^SEARCH budget_transactions .*\(account_id=\?\)$")
                        self.assertIn("SEARCH budget_transactions USING INTEGER PRIMARY KEY (rowid=?)", plan)
                        self.assertIn("uq_budget_receipts_tx_link (linked_account_id=? AND linked_entry_ref=?)", plan)
                    searches = re.findall(
                        r"SEARCH budget_transactions USING (?:COVERING )?INDEX "
                        r"ix_budget_transactions_(transaction_date|booking_date|value_date)"
                        r" \(account_id=\? AND <expr>>\? AND <expr><\?\)", plan,
                    )
                    self.assertCountEqual(searches, date_fields, plan)
        self.assertGreaterEqual(probes, 3)
        self.assertGreaterEqual(reservation_checks, 2)
