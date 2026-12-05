"""Alembic 0040: owner-only payslip tables, CHECK constraints, cascade and downgrade."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from hestia import db
from tests.migration_head import HEAD

_PAYSLIPS = db.BudgetPayslip.__table__
_COMPONENTS = db.BudgetPayslipComponent.__table__
_FINGERPRINT = "0123456789abcdef" * 4
_LINK = {"linked_account_id": "account", "linked_entry_ref": "salary", "linked_fingerprint": _FINGERPRINT}
_SYNTHETIC_NIP = "1234563218"


def _synthetic_pesel():
    """A checksum-valid national-ID shape for a 1900 placeholder date, built at runtime."""
    body = "000101" + "1234"
    weights = (1, 3, 7, 9, 1, 3, 7, 9, 1, 3)
    return body + str((10 - sum(int(digit) * weight for digit, weight in zip(body, weights)) % 10) % 10)


def _payslip(payslip_id="p1", **changes):
    values = dict(id=payslip_id, owner="alice", status="confirmed", source_kind="paste",
                  employer_name="Example Employer sp. z o.o.", employer_nip=_SYNTHETIC_NIP,
                  pay_period="2026-11", payment_date="2026-11-28", gross_amount="5000.00",
                  net_amount="1234.56", pit_advance="123.00", social_employee="685.50", health="388.26",
                  version=1, created_at=1, updated_at=1)
    return values | changes


def _tables(conn):
    return {row[0] for row in conn.exec_driver_sql("SELECT name FROM sqlite_schema WHERE type = 'table'")}


class Payslips0040MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "payslips.db"
        prior = db.make_engine(self.path)
        try:
            db._run_sqlite_migration(prior, lambda conn: command.upgrade(db._alembic_config(conn), "0039"))
            with prior.begin() as conn:
                self.assertNotIn(_PAYSLIPS.name, _tables(conn))
                conn.execute(db.User.__table__.insert(), [
                    dict(username=owner, password_hash="synthetic") for owner in ("alice", "bob")
                ])
                conn.execute(db.BudgetConnection.__table__.insert(), [
                    dict(id=owner, owner=owner, application_id="app", bank_name="Bank", country="PL",
                         enabled=True, next_attempt=0, failures=0) for owner in ("alice", "bob")
                ])
                conn.execute(db.BudgetAccount.__table__.insert(), [
                    dict(id=account, owner=owner, connection_id=owner, identification_hash=account, enabled=True,
                         balances_json="[]") for account, owner in (("account", "alice"), ("other", "bob"))
                ])
                conn.execute(db.BudgetTransaction.__table__.insert(), [
                    dict(account_id=account, entry_reference=entry, payload_json="{}", observed_at=1, uncertain=False)
                    for account, entry in (("account", "salary"), ("account", "bonus"), ("other", "salary"))
                ])
        finally:
            prior.dispose()
        self.engine, _ = db.init_db(self.path)
        self.addCleanup(self.engine.dispose)

    def _rejects(self, table, values):
        with self.assertRaises(IntegrityError):
            with self.engine.begin() as conn:
                conn.execute(table.insert().values(**values))

    def test_upgrade_matches_models_and_downgrade_drops_tables(self):
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD)
            self.assertTrue({_PAYSLIPS.name, _COMPONENTS.name}.issubset(_tables(conn)))
            self.assertEqual(compare_metadata(MigrationContext.configure(conn), db.metadata), [])
            columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(budget_payslips)")}
        for forbidden in ("pesel", "employee_name", "employee_id", "raw_text", "raw_ocr_text", "pdf", "linked_evidence",
                          "employer_social", "submitted_by"):
            self.assertNotIn(forbidden, columns)
        self.engine.dispose()

        db.downgrade_db(self.path, "0039")
        prior = db.make_engine(self.path)
        try:
            with prior.connect() as conn:
                self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0039")
                self.assertFalse({_PAYSLIPS.name, _COMPONENTS.name} & _tables(conn))
        finally:
            prior.dispose()

    def test_migration_ddl_matches_the_models(self):
        fresh = create_engine("sqlite://")
        db.metadata.create_all(fresh, tables=[db.User.__table__, db.BudgetConnection.__table__,
                                              db.BudgetAccount.__table__, db.BudgetTransaction.__table__,
                                              _PAYSLIPS, _COMPONENTS])
        query = ("SELECT name, sql FROM sqlite_schema WHERE tbl_name IN ('budget_payslips', "
                 "'budget_payslip_components') ORDER BY name")
        with fresh.connect() as conn:
            expected = conn.exec_driver_sql(query).all()
        fresh.dispose()
        with self.engine.connect() as conn:
            migrated = conn.exec_driver_sql(query).all()
        normalize = " ".join
        self.assertEqual([(name, normalize((sql or "").split())) for name, sql in migrated],
                         [(name, normalize((sql or "").split())) for name, sql in expected])

    def test_valid_rows_and_cascade(self):
        with self.engine.begin() as conn:
            conn.execute(_PAYSLIPS.insert().values(**_payslip(**_LINK)))
            conn.execute(_PAYSLIPS.insert().values(**_payslip(
                "draft", status="draft", source_kind="pdf", employer_name=None, employer_nip=None,
                pay_period=None, payment_date=None, gross_amount=None, net_amount=None, pit_advance=None,
                social_employee=None, health=None, draft_expires_at=2.0)))
            conn.execute(_PAYSLIPS.insert().values(**_payslip(
                "bounds", gross_amount="9999999.99", net_amount="0.50", pit_advance="0.00",
                employer_name="Example 1234 sp. z o.o.", payment_date="2028-02-29")))
            conn.execute(_COMPONENTS.insert(), [
                dict(payslip_id="p1", owner="alice", code=code, amount="12.50") for code in db.PAYSLIP_COMPONENT_CODES
            ])
            self.assertEqual(conn.exec_driver_sql("SELECT currency FROM budget_payslips WHERE id = 'p1'").scalar_one(),
                             "PLN")
        with self.engine.begin() as conn:
            conn.execute(_PAYSLIPS.delete().where(_PAYSLIPS.c.id == "p1"))
            self.assertEqual(conn.exec_driver_sql("SELECT count(*) FROM budget_payslip_components").scalar_one(), 0)

    def test_payslip_check_and_foreign_key_violations(self):
        bad = {
            "status": dict(status="needs_review"),
            "source": dict(source_kind="email"),
            "name_empty": dict(employer_name=""),
            "name_long": dict(employer_name="E" * 129),
            "nip_short": dict(employer_nip="123456321"),
            "nip_letters": dict(employer_nip="12345632AB"),
            "nip_blob": dict(employer_nip=_SYNTHETIC_NIP.encode()),
            "name_blob": dict(employer_name=b"Example Employer"),
            "name_multiline": dict(employer_name="Example Employer\nul. Testowa 1"),
            "name_tab": dict(employer_name="Example\tEmployer"),
            "name_digit_run": dict(employer_name=f"Example {_synthetic_pesel()}"),
            "period_month": dict(pay_period="2026-13"),
            "period_blob": dict(pay_period=b"2026-11"),
            "impossible_date": dict(payment_date="2026-02-30"),
            "date_blob": dict(payment_date=b"2026-11-28"),
            "date_with_time": dict(payment_date="2026-11-28 10:00"),
            "net_integer": dict(net_amount="1234"),
            "net_one_decimal": dict(net_amount="1234.5"),
            "net_three_decimals": dict(net_amount="1234.560"),
            "net_two_dots": dict(net_amount="1.234.56"),
            "net_leading_zero": dict(net_amount="01234.56"),
            "net_over_max": dict(net_amount="10000000.00"),
            "net_pesel": dict(net_amount=_synthetic_pesel()),
            "net_pesel_decimal": dict(net_amount=_synthetic_pesel() + ".00"),
            "net_blob": dict(net_amount=b"1234.56"),
            "id_blob": dict(id=b"blob-id"),
            "fingerprint_short": _LINK | dict(linked_fingerprint="fp"),
            "fingerprint_upper": _LINK | dict(linked_fingerprint=_FINGERPRINT.upper()),
            "fingerprint_blob": _LINK | dict(linked_fingerprint=_FINGERPRINT.encode()),
            "period": dict(pay_period="2026-1"),
            "period_text": dict(pay_period="11/2026"),
            "payment_date": dict(payment_date="28.11.2026"),
            "currency": dict(currency="EUR"),
            "gross_negative": dict(gross_amount="-1"),
            "net_comma": dict(net_amount="1234,56"),
            "pit_empty": dict(pit_advance=""),
            "social_leading_dot": dict(social_employee=".5"),
            "health_long": dict(health="1" * 81),
            "confirmed_without_net": dict(net_amount=None),
            "confirmed_without_period": dict(pay_period=None),
            "partial_link": dict(linked_account_id="account", linked_entry_ref="salary"),
            "draft_link": dict(status="draft", **_LINK),
            "draft_expiry": dict(draft_expires_at=-1.0),
            "version": dict(version=0),
            "owner_unknown": dict(owner="mallory"),
            "account_of_other_owner": _LINK | dict(linked_account_id="other"),
            "missing_transaction": _LINK | dict(linked_entry_ref="missing"),
        }
        for label, changes in bad.items():
            with self.subTest(label):
                self._rejects(_PAYSLIPS, _payslip(f"bad-{label}", **changes))

    def test_component_and_link_uniqueness_violations(self):
        with self.engine.begin() as conn:
            conn.execute(_PAYSLIPS.insert().values(**_payslip(**_LINK)))
            conn.execute(_COMPONENTS.insert().values(payslip_id="p1", owner="alice", code="union_fee", amount="10.00"))
        self._rejects(_PAYSLIPS, _payslip("p2", **_LINK))
        bad = {
            "employer_code": dict(code="employer_social"),
            "ppk_employer_code": dict(code="ppk_employer"),
            "negative": dict(amount="-10.00"),
            "integer": dict(amount="10"),
            "pesel": dict(amount=_synthetic_pesel()),
            "blob": dict(amount=b"10.00"),
            "empty": dict(amount=""),
            "duplicate_code": dict(code="union_fee"),
            "other_owner": dict(owner="bob"),
            "missing_payslip": dict(payslip_id="missing"),
        }
        for label, changes in bad.items():
            with self.subTest(label):
                values = dict(payslip_id="p1", owner="alice", code="other_deduction", amount="10.00") | changes
                self._rejects(_COMPONENTS, values)


if __name__ == "__main__":
    unittest.main()
