"""Owner-only payslip store: validation, privacy guard, owner isolation and cascade."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from sqlalchemy import func, select

from hestia import db
from hestia.budget import payslip_store as store
from hestia.budget.receipt_parser import DRAFT_TTL_SECONDS, ReceiptError

_EMPLOYER = "Example Employer sp. z o.o."
_NIP = "1234563218"  # Synthetic; it passes the NIP checksum.
_NOW = 1_800_000_000.0
_HEADLINE = {"employer_name": _EMPLOYER, "employer_nip": _NIP, "pay_period": "2026-11",
             "payment_date": "2026-11-28", "gross_amount": "5000.00", "net_amount": "1234.56",
             "pit_advance": "123.00", "social_employee": "685.50", "health": "388.26"}


def _synthetic_pesel():
    """A checksum-valid national-ID shape for a 1900 placeholder date, built at runtime."""
    body = "000101" + "1234"
    weights = (1, 3, 7, 9, 1, 3, 7, 9, 1, 3)
    return body + str((10 - sum(int(digit) * weight for digit, weight in zip(body, weights)) % 10) % 10)


def _synthetic_digits(count):
    return "".join(str((index * 7 + 3) % 10) for index in range(count))


def _synthetic_iban():
    bban = "10901014" + "0000071219812874"
    check = 98 - int(bban + "252100") % 97  # PL = 25 21
    return f"PL{check:02d} {bban[:4]} {bban[4:8]} {bban[8:12]} {bban[12:16]} {bban[16:20]} {bban[20:]}"


def _synthetic_pan():
    body = "400000000000123"
    total = 0
    for index, digit in enumerate(reversed(body)):
        value = int(digit) * (2 if index % 2 == 0 else 1)
        total += value - 9 if value > 9 else value
    pan = body + str((10 - total % 10) % 10)
    return " ".join(pan[index:index + 4] for index in range(0, 16, 4))


class PayslipStoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        engine, self.sessions = db.init_db(Path(directory.name) / "payslips.db")
        self.addCleanup(engine.dispose)
        with self.sessions.begin() as session:
            session.add_all(db.User(username=owner, password_hash="synthetic") for owner in ("alice", "bob"))

    def _create(self, owner="alice", **kwargs):
        options = dict(source_kind="paste", now=_NOW) | kwargs
        with self.sessions.begin() as session:
            return store.create_payslip(session, owner, **options)

    def _code(self, *, owner="alice", **kwargs):
        with self.assertRaises(store.PayslipError) as caught:
            self._create(owner, **kwargs)
        return caught.exception.code

    def test_confirmed_payslip_round_trip_with_ordered_components(self):
        created = self._create(fields=_HEADLINE, status="confirmed",
                               components={"other_deduction": "5.00", "ppk_employee": "100.00"})
        self.assertEqual(created["status"], "confirmed")
        self.assertIsNone(self._row(created["id"]).draft_expires_at)
        self.assertEqual(created["gross_amount"], "5000.00")
        self.assertEqual(created["net_amount"], "1234.56")
        self.assertEqual(created["social_employee"], "685.50")
        self.assertEqual(created["employer_nip"], _NIP)
        self.assertEqual(created["currency"], "PLN")
        self.assertFalse(created["linked"])
        self.assertEqual(created["version"], 1)
        self.assertEqual(created["components"], [{"code": "ppk_employee", "amount": "100.00"},
                                                 {"code": "other_deduction", "amount": "5.00"}])
        self.assertNotIn("owner", created)
        with self.sessions() as session:
            self.assertEqual(store.get_payslip(session, "alice", created["id"]), created)

    def test_draft_defaults_expire_and_allow_missing_fields(self):
        created = self._create(source_kind="pdf", fields={"employer_name": None})
        self.assertEqual(created["status"], "draft")
        self.assertIsNone(created["employer_name"])
        self.assertEqual(created["components"], [])
        self.assertEqual(self._row(created["id"]).draft_expires_at, _NOW + DRAFT_TTL_SECONDS)

    def _row(self, payslip_id):
        with self.sessions() as session:
            return session.get(db.BudgetPayslip, payslip_id)

    def test_owner_isolation(self):
        mine = self._create(fields={"pay_period": "2026-10"})
        theirs = self._create("bob", fields={"pay_period": "2026-11"})
        with self.sessions() as session:
            self.assertIsNone(store.get_payslip(session, "bob", mine["id"]))
            self.assertIsNone(store.get_payslip(session, "alice", theirs["id"]))
            self.assertEqual([row["id"] for row in store.list_payslips(session, "bob")], [theirs["id"]])
            self.assertEqual([row["id"] for row in store.list_payslips(session, "alice")], [mine["id"]])
        with self.assertRaises(store.PayslipError) as caught, self.sessions.begin() as session:
            store.delete_payslip(session, "bob", mine["id"])
        self.assertEqual((caught.exception.code, caught.exception.status), (store.NOT_FOUND, 404))
        with self.sessions() as session:
            self.assertIsNotNone(store.get_payslip(session, "alice", mine["id"]))

    def test_list_orders_newest_period_first_and_limits(self):
        older = self._create(fields={"pay_period": "2026-09"})
        undated = self._create()
        newer = self._create(fields={"pay_period": "2026-11"})
        with self.sessions() as session:
            listed = store.list_payslips(session, "alice")
            self.assertEqual([row["id"] for row in listed], [newer["id"], older["id"], undated["id"]])
            self.assertNotIn("components", listed[0])
            self.assertEqual(len(store.list_payslips(session, "alice", limit=1)), 1)
            for limit in (0, store.MAX_PAGE + 1, True, "5"):
                with self.subTest(limit=limit), self.assertRaises(store.PayslipError):
                    store.list_payslips(session, "alice", limit=limit)

    def test_delete_cascades_components(self):
        created = self._create(components={"union_fee": "10.00"})
        with self.sessions.begin() as session:
            store.delete_payslip(session, "alice", created["id"])
        with self.sessions() as session:
            self.assertIsNone(store.get_payslip(session, "alice", created["id"]))
            self.assertEqual(session.scalar(select(func.count()).select_from(db.BudgetPayslipComponent)), 0)

    def test_guard_rejects_personal_data_in_employer_name(self):
        for label, value in {
            "pesel": f"{_EMPLOYER} {_synthetic_pesel()}",
            "pesel_split": f"{_EMPLOYER} {_synthetic_pesel()[:6]}-{_synthetic_pesel()[6:]}",
            "pesel_grouped": f"{_EMPLOYER} {_synthetic_pesel()[:4]} {_synthetic_pesel()[4:8]} {_synthetic_pesel()[8:]}",
            "iban": f"{_EMPLOYER} {_synthetic_iban()}",
            "pan": f"{_EMPLOYER} {_synthetic_pan()}",
            "email": "payroll@example.test",
            "digit_run": f"{_EMPLOYER} {_synthetic_digits(5)}",
            "employee_number": f"{_EMPLOYER} {_synthetic_digits(8)}",
            "fullwidth_digit_run": f"{_EMPLOYER} " + "".join(chr(0xFF10 + int(d)) for d in _synthetic_digits(6)),
        }.items():
            with self.subTest(label):
                self.assertEqual(self._code(fields={"employer_name": value}), store.SENSITIVE_FIELD)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(db.BudgetPayslip)), 0)

    def test_guard_accepts_plain_names_and_rejects_bad_shapes(self):
        self.assertEqual(store._payslip_safe(_EMPLOYER), _EMPLOYER)
        self.assertEqual(store._money("0.50"), "0.50")
        self.assertEqual(store._money("9999999.99"), "9999999.99")
        self.assertEqual(store._payslip_safe("Example 1234 sp. z o.o."), "Example 1234 sp. z o.o.")
        for value in ("", "E" * (store.MAX_TEXT_CHARS + 1), 12345, None, b"Example", "1234 - 56.78",
                      f"{_EMPLOYER}\nul. Testowa 1", f"{_EMPLOYER}\u2028Example", f"{_EMPLOYER}\tExample",
                      f"{_EMPLOYER}\u200b"):
            with self.subTest(value=value), self.assertRaises(store.PayslipError) as caught:
                store._payslip_safe(value)
            self.assertEqual(caught.exception.code, store.INVALID_REQUEST)
        with mock.patch.object(store, "_safe_field", side_effect=ReceiptError()):
            with self.assertRaises(store.PayslipError) as caught:
                store._payslip_safe(_EMPLOYER)
        self.assertEqual(caught.exception.code, store.SENSITIVE_FIELD)

    def test_year_bounds_are_inclusive(self):
        created = self._create(fields={"pay_period": "2000-01", "payment_date": "2100-12-31"})
        self.assertEqual((created["pay_period"], created["payment_date"]), ("2000-01", "2100-12-31"))

    def test_employer_name_with_any_at_sign_is_refused(self):
        for value in ("\u00e9@example.test", "Example \uff20 Works", "Example\ufe6bWorks", "Example @ Works"):
            with self.subTest(value=value):
                self.assertEqual(self._code(fields={"employer_name": value}), store.SENSITIVE_FIELD)

    def test_employer_name_must_not_contain_the_owner_username(self):
        for value in ("alice", "Example ALICE Consulting", "Payroll for Alice"):
            with self.subTest(value=value):
                self.assertEqual(self._code(fields={"employer_name": value}), store.SENSITIVE_FIELD)
        self.assertEqual(self._create("bob", fields={"employer_name": "Example Alice Consulting"})["employer_name"],
                         "Example Alice Consulting")

    def test_owner_username_only_matches_whole_words(self):
        for value in ("Malice Studio", "Alicetown Works", "Example Alices Bakery"):
            with self.subTest(value=value):
                self.assertEqual(self._create(fields={"employer_name": value})["employer_name"], value)
        self.assertEqual(self._code(fields={"employer_name": "Example (alice) Works"}), store.SENSITIVE_FIELD)

    def test_word_tokens_split_on_non_alphanumerics(self):
        self.assertEqual(store._word_tokens("A.b  c-1"), ["a", "b", "c", "1"])
        self.assertEqual(store._word_tokens("..."), [])
        store._reject_owner_name("Example Works", "...")
        store._reject_owner_name(None, "alice")

    def test_tokenless_and_non_ascii_usernames_keep_the_substring_check(self):
        for owner, name in (("...", "Payroll for ..."), ("\u5f20\u4f1f", "\u5458\u5de5\u5f20\u4f1f"),
                            ("Zo\u00eb", "ExampleZO\u00cbWorks")):
            with self.subTest(owner=owner):
                with self.assertRaises(store.PayslipError) as raised:
                    store._reject_owner_name(name, owner)
                self.assertEqual(raised.exception.code, store.SENSITIVE_FIELD)
        store._reject_owner_name("Example Works", "\u5f20\u4f1f")

    def test_rejects_invalid_input(self):
        cases = {
            "source": dict(source_kind="email"),
            "status": dict(status="needs_review"),
            "fields_type": dict(fields=[("pay_period", "2026-11")]),
            "unknown_field": dict(fields={"employee_name": "Jan Przykladowy"}),
            "nip_checksum": dict(fields={"employer_nip": "1234563219"}),
            "nip_shape": dict(fields={"employer_nip": "123-456-32-18"}),
            "period_shape": dict(fields={"pay_period": "11/2026"}),
            "period_month": dict(fields={"pay_period": "2026-13"}),
            "period_type": dict(fields={"pay_period": 202611}),
            "date_shape": dict(fields={"payment_date": "2026-11-2"}),
            "date_day": dict(fields={"payment_date": "2026-02-30"}),
            "date_week": dict(fields={"payment_date": "2026-W48-1"}),
            "money_negative": dict(fields={"net_amount": "-1234.56"}),
            "money_comma": dict(fields={"net_amount": "1234,56"}),
            "money_type": dict(fields={"gross_amount": 5000}),
            "money_integer": dict(fields={"gross_amount": "5000"}),
            "money_one_decimal": dict(fields={"gross_amount": "5000.5"}),
            "money_three_decimals": dict(fields={"gross_amount": "5000.500"}),
            "money_leading_zero": dict(fields={"gross_amount": "05000.00"}),
            "money_no_integer": dict(fields={"gross_amount": ".50"}),
            "money_two_dots": dict(fields={"gross_amount": "1.234.56"}),
            "money_exponent": dict(fields={"gross_amount": "1e3.00"}),
            "money_non_ascii": dict(fields={"gross_amount": "\uff15000.00"}),
            "money_over_max": dict(fields={"health": "10000000.00"}),
            "money_pesel": dict(fields={"net_amount": _synthetic_pesel()}),
            "money_pesel_decimal": dict(fields={"net_amount": _synthetic_pesel() + ".00"}),
            "money_nip": dict(fields={"net_amount": _NIP}),
            "components_type": dict(components=["ppk_employee"]),
            "component_employer": dict(components={"employer_social": "10"}),
            "component_amount": dict(components={"ppk_employee": "-10.00"}),
            "component_pesel": dict(components={"other_deduction": _synthetic_pesel()}),
            "confirmed_missing": dict(status="confirmed", fields={"pay_period": "2026-11", "gross_amount": "5000.00"}),
            "name_multiline": dict(fields={"employer_name": f"{_EMPLOYER}\nNetto do wyplaty 1234.56"}),
            "name_no_letter": dict(fields={"employer_name": "1234 - 56.78"}),
            "name_nul": dict(fields={"employer_name": f"{_EMPLOYER}\x00{_synthetic_digits(11)}"}),
            "nip_nul": dict(fields={"employer_nip": _NIP + "\x00"}),
            "period_nul": dict(fields={"pay_period": "2026-11\x00"}),
            "date_nul": dict(fields={"payment_date": "2026-11-2\x00"}),
            "money_nul": dict(fields={"net_amount": "1234.56\x00"}),
            "period_before_2000": dict(fields={"pay_period": "1999-12"}),
            "period_after_2100": dict(fields={"pay_period": "2101-01"}),
            "date_before_2000": dict(fields={"payment_date": "1999-12-31"}),
            "date_after_2100": dict(fields={"payment_date": "2101-01-01"}),
            "date_year_zero": dict(fields={"payment_date": "0000-01-01"}),
        }
        for label, kwargs in cases.items():
            with self.subTest(label):
                self.assertEqual(self._code(**kwargs), store.INVALID_REQUEST)

    def test_error_codes_are_fixed(self):
        error = store.PayslipError("free text", 500)
        self.assertEqual((error.code, error.status, str(error)), (store.INVALID_REQUEST, 400, store.INVALID_REQUEST))


if __name__ == "__main__":
    unittest.main()
