"""Payslip text parser: labels, number formats, rejections and privacy. Synthetic data only."""
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from hestia import db
from hestia.budget import payslip_parser as parser
from hestia.budget import payslip_store as store

_EMPLOYER = "Example Employer sp. z o.o."
_EMPLOYEE = "Jan Przykladowy"
_ADDRESS = "ul. Testowa 1, 00-000 Example"
_EMAIL = "jan.przykladowy@example.test"
_EMPLOYEE_ID = "Nr ewidencyjny: 004217"


def _synthetic_nip(body="123456321"):
    """A checksum-valid synthetic NIP built at runtime."""
    checksum = sum(int(digit) * weight for digit, weight in zip(body, (6, 5, 7, 2, 3, 4, 5, 6, 7))) % 11
    return body + str(checksum)


def _synthetic_pesel():
    """A checksum-valid national-ID shape for a 1900 placeholder date, built at runtime."""
    body = "000101" + "1234"
    weights = (1, 3, 7, 9, 1, 3, 7, 9, 1, 3)
    return body + str((10 - sum(int(digit) * weight for digit, weight in zip(body, weights)) % 10) % 10)


def _synthetic_iban():
    bban = "10901014" + "0000071219812874"
    check = 98 - int(bban + "252100") % 97  # PL = 25 21
    return f"PL{check:02d} {bban[:4]} {bban[4:8]} {bban[8:12]} {bban[12:16]} {bban[16:20]} {bban[20:]}"


_NIP = _synthetic_nip()
_EMPLOYEE_NIP = _synthetic_nip("987654321")
_PESEL = _synthetic_pesel()
_IBAN = _synthetic_iban()

_EXPECTED = {"employer_name": None, "employer_nip": None, "pay_period": "2026-11",
             "payment_date": "2026-11-28", "gross_amount": "5000.00", "net_amount": "3624.12",
             "pit_advance": "202.07", "social_employee": "685.50", "health": "388.31"}
_EXPECTED_COMPONENTS = {"ppk_employee": "50.00", "benefit_package": "50.00"}


def _polish():
    return f"""Lista płac nr 11/2026
Pracodawca: {_EMPLOYER}
NIP pracodawcy: {_NIP[:3]}-{_NIP[3:6]}-{_NIP[6:8]}-{_NIP[8:]}
ul. Firmowa 2, 00-001 Example
Pracownik: {_EMPLOYEE}
PESEL: {_PESEL}
Adres: {_ADDRESS}
{_EMPLOYEE_ID}
NIP: {_EMPLOYEE_NIP}
Nr konta: {_IBAN}
E-mail: {_EMAIL}
Okres rozliczeniowy: 11/2026
Data wypłaty: 28.11.2026
Wynagrodzenie zasadnicze 5 000,00 zł
Wynagrodzenie brutto: 5 000,00 zł
Składka emerytalna (pracownik) 488,00
Składka rentowa (pracownik) 75,00
Składka chorobowa (pracownik) 122,50
Składki ZUS pracownika: 685,50 zł
Składka emerytalna pracodawca 488,00
Składki ZUS pracodawcy 1 024,50
Podstawa opodatkowania 4 064,00
Składka zdrowotna 9% 388,31
Zaliczka na podatek: 202,07 zł
PPK pracownik 50,00
Karta sportowa 50,00
PPK pracodawca 75,00
Netto 3 674,12
Do wypłaty: 3 624,12 zł
"""


def _english():
    return f"""PAYSLIP
Employer: {_EMPLOYER}, NIP PL{_NIP}
Employee: {_EMPLOYEE}
Employee ID: 004217
Bank account: {_IBAN}
Pay period: November 2026
Payment date: 2026-11-28
Gross pay 5,000.00 PLN
Pension contribution 488.00
Disability contribution 75.00
Sickness contribution 122.50
Employee social security 685.50
Health insurance 388.31
Income tax advance 202.07
Employee PPK 50.00
Sports card 50.00
Employer PPK 75.00
Net pay PLN 3,624.12
"""


class ParserTests(unittest.TestCase):
    def assert_private(self, parsed):
        dumped = repr(parsed)
        compact = dumped.replace(" ", "")
        for secret in (_EMPLOYEE, "Przykladowy", _ADDRESS, "Testowa", _EMAIL, _PESEL, _EMPLOYEE_NIP, "004217", _NIP,
                       "Example Employer", "Example Co",
                       _IBAN, _IBAN.replace(" ", "")):
            self.assertNotIn(secret, dumped)
            self.assertNotIn(secret.replace(" ", ""), compact)

    def parse(self, text):
        return parser.parse_payslip_text(text)

    def code(self, text):
        with self.assertRaises(parser.PayslipParseError) as caught:
            self.parse(text)
        return caught.exception.code

    def test_polish_layout(self):
        parsed = self.parse(_polish())
        self.assertEqual(dict(parsed.fields), _EXPECTED)
        self.assertEqual(dict(parsed.components), _EXPECTED_COMPONENTS)
        self.assertEqual(parsed.missing, ())
        self.assertEqual(parsed.flags, ())
        self.assert_private(parsed)

    def test_english_layout(self):
        parsed = self.parse(_english())
        self.assertEqual(dict(parsed.fields), _EXPECTED)
        self.assertEqual(dict(parsed.components), _EXPECTED_COMPONENTS)
        self.assertEqual(parsed.flags, ())
        self.assert_private(parsed)

    def test_bilingual_two_column_layout_with_values_on_the_next_line(self):
        text = (f"Pasek wynagrodzeń / Payslip\n"
                f"Pracodawca / Employer:\n{_EMPLOYER}\n"
                f"NIP\n{_NIP}\n"
                f"Dane pracownika:   {_EMPLOYEE}   PESEL {_PESEL}\n"
                f"Za miesiąc / Month:   listopad 2026 r.\n"
                f"Wynagrodzenie brutto / Gross pay\t5.000,00 zł\n"
                f"Razem brutto / Total gross:\n5 000,00\n"
                f"Składki ZUS / Social security   685,50\n"
                f"Ubezpieczenie zdrowotne / Health insurance   388,31\n"
                f"Zaliczka PIT / PIT advance   202,07\n"
                f"Pakiet medyczny / Medical package   30,00\n"
                f"Karta sportowa/Sports card   20,00\n"
                f"Do wypłaty / Net pay:\n"
                f"3 674,12 zł\n")
        parsed = self.parse(text)
        expected = _EXPECTED | {"payment_date": None, "net_amount": "3674.12"}
        self.assertEqual(dict(parsed.fields), expected)
        self.assertEqual(dict(parsed.components), {"benefit_package": "50.00"})
        self.assertEqual(parsed.flags, ())
        self.assert_private(parsed)

    def test_mismatched_bilingual_labels_spoil_their_fields(self):
        parsed = self.parse("Payslip\nRazem brutto 5000,00\nBrutto / 5000\nNet pay 1000\n"
                            "Netto / Nowhere 2000\nNetto /Net 1 000\n")
        self.assertEqual((parsed.fields["gross_amount"], parsed.fields["net_amount"]), ("5000.00", "1000.00"))
        self.assertEqual(parsed.flags, ())
        crossed = self.parse("Payslip\nRazem brutto 5000,00\nNet pay 1000,00\nDo wypłaty / Gross pay 9 999,00\n")
        self.assertEqual((crossed.fields["gross_amount"], crossed.fields["net_amount"]), ("5000.00", None))
        self.assertEqual(crossed.flags, ("net_amount_invalid",))

    def test_number_formats(self):
        cases = {"1 234,56": "1234.56", "1234,56 zł": "1234.56", "1.234,56": "1234.56", "1,234.56": "1234.56",
                 "1234.56": "1234.56", "1\u00a0234,56\u00a0zł": "1234.56", "1\u202f234,56": "1234.56",
                 "5000": "5000.00", "5000,00zł": "5000.00", "PLN 12,30": "12.30", "0,50": "0.50",
                 "1.000.000,00": "1000000.00", "1 000 000,00": "1000000.00", "0,05 ZŁ": "0.05"}
        for value, expected in cases.items():
            with self.subTest(value=value):
                parsed = self.parse(f"Payslip\nGross pay: {value}\n")
                self.assertEqual(parsed.fields["gross_amount"], expected)
                self.assertEqual(parsed.missing, ("pay_period", "net_amount"))

    def test_malformed_numbers_are_not_amounts(self):
        for value in ("1234,5", "1.234", "12 34,56", "1234 567,00", "1,2,3", "abc", "5000 sztuk", ",56",
                      "1234567890", "12345,678", "x5", "004217",
                      "05,00", "1 234.567,89", "2,²²", "1²", "²,00", "1..234,56"):
            with self.subTest(value=value):
                self.assertEqual(self.code(f"Payslip\nGross pay {value}\n"), parser.NO_TOTALS)

    def test_number_helper_rejects_non_ascii_digits(self):
        self.assertIsNone(parser._number("١٢٣"))
        self.assertEqual(parser._number("12"), Decimal("12.00"))

    def test_foreign_currency_and_out_of_range_amounts_fail_closed(self):
        for value in ("5 000,00 EUR", "USD 10.00", "€100", "100 $"):
            with self.subTest(value=value):
                self.assertEqual(self.code(f"Payslip\nNet pay {value}\n"), parser.UNSUPPORTED_CURRENCY)
        self.assertEqual(self.code("Payslip\nWaluta: EUR\nNet pay 10,00\n"), parser.UNSUPPORTED_CURRENCY)
        self.assertEqual(self.code("Payslip\nWaluta: dolary\nNet pay 10,00\n"), parser.UNSUPPORTED_CURRENCY)
        self.assertEqual(self.parse("Payslip\nNet pay = 10,00\n").fields["net_amount"], "10.00")
        self.assertEqual(self.parse("Payslip\nWaluta: PLN\nNet pay 10,00\n").fields["net_amount"], "10.00")
        self.assertEqual(self.parse("Payslip\nCurrency: złoty\nNet pay 10,00\n").fields["net_amount"], "10.00")
        self.assertEqual(self.code("Payslip\nNet pay 1 000 000,01\n"), parser.AMOUNT_OUT_OF_RANGE)

    def test_summed_amounts_stay_in_range(self):
        self.assertEqual(self.code("Payslip\nNet pay 10\nKarta sportowa 600 000,00\nPakiet medyczny 600 000,00\n"),
                         parser.AMOUNT_OUT_OF_RANGE)
        self.assertEqual(self.code("Payslip\nNet pay 10\nSkładki ZUS 1,00\nPension contribution 600 000,00\n"
                                   "Sickness contribution 600 000,00\n"), parser.AMOUNT_OUT_OF_RANGE)

    def test_long_words_in_an_amount_position_are_not_a_currency(self):
        self.assertEqual(self.code("Payslip\nNet pay 10,00 euros\n"), parser.UNSUPPORTED_CURRENCY)
        self.assertEqual(self.code("Payslip\nNet pay 10,00 dollars\n"), parser.NO_TOTALS)
        self.assertEqual(self.code("Payslip\nNet pay ZL\n"), parser.NO_TOTALS)
        self.assertEqual(self.code("Payslip\nNet pay 10,00GBP\n"), parser.UNSUPPORTED_CURRENCY)

    def test_detached_foreign_currency_anywhere_fails_closed(self):
        amount = f"{len(_NIP)} 624,12"
        for text in (f"Net pay {amount}   EUR", f"Net pay {amount} CHF", f"Net pay {amount}\nKwoty w USD",
                     f"EUR\nNet pay {amount}", f"Net pay {amount}\t£"):
            with self.subTest(text=text):
                self.assertEqual(self.code(f"Payslip\n{text}\n"), parser.UNSUPPORTED_CURRENCY)

    def test_split_numbers_drop_the_row(self):
        head, tail = str(len(_NIP) - 7), "624,12"
        for gap in ("   ", "  ", "\t", "\u2003", " \u00a0"):
            with self.subTest(gap=repr(gap)):
                self.assertEqual(self.code(f"Payslip\nNet pay {head}{gap}{tail}\n"), parser.NO_TOTALS)
        for gap in (" ", "\u00a0", "\u2009", "\u202f"):
            with self.subTest(gap=repr(gap)):
                self.assertEqual(self.parse(f"Payslip\nNet pay {head}{gap}{tail}\n").fields["net_amount"], "3624.12")

    def test_unreadable_row_with_a_foreign_currency_is_refused(self):
        gross = f"{len(_NIP) - 6}  000,00"
        self.assertEqual(self.code(f"Payslip\nGross {gross} USD\nNet pay 3 624,12\n"), parser.UNSUPPORTED_CURRENCY)

    def test_unreadable_net_label_blocks_a_lower_priority_subtotal(self):
        net = f"{len(_NIP) - 7}  624,12"
        parsed = self.parse(f"Payslip\nGross pay 5 000,00\nDo wypłaty: {net}\nNetto 3 674,12\n")
        self.assertIsNone(parsed.fields["net_amount"])
        self.assertIn("net_amount", parsed.missing)
        self.assertEqual(parsed.flags, ("net_amount_invalid",))

    def test_unreadable_rows_never_fall_back(self):
        carried = self.parse("Payslip\nGross pay 5 000,00\nDo wypłaty:\n3  624,12\nNetto 3 674,12\n")
        self.assertEqual(carried.flags, ("net_amount_invalid",))
        for value in ("Do wypłaty 3 624,1", f"Do wypłaty:\n00{len(_PESEL)}", "Składki ZUS 685,5"):
            with self.subTest(value=value):
                parsed = self.parse(f"Payslip\nGross pay 5 000,00\n{value}\nNetto 3 674,12\n"
                                    "Składka rentowa 75,00\n")
                self.assertIsNone(parsed.fields["net_amount" if "wyp" in value else "social_employee"])
                self.assertEqual(len(parsed.flags), 1)
        part = self.parse("Payslip\nNet pay 1,00\nSkładka emerytalna 4  88,00\nSkładki ZUS 685,50\n")
        self.assertEqual((part.fields["social_employee"], part.flags), ("685.50", ()))
        total = self.parse("Payslip\nNet pay 1,00\nSkładki ZUS 6  85,50\nSkładka rentowa 75,00\n")
        self.assertEqual((total.fields["social_employee"], total.flags), (None, ("social_employee_invalid",)))
        component = self.parse("Payslip\nNet pay 1,00\nKarta sportowa 1  0,00\nPakiet medyczny 5,00\nPPK 2,00\n")
        self.assertEqual(dict(component.components), {"ppk_employee": "2.00"})
        self.assertEqual(component.flags, ("benefit_package_invalid",))
        other = self.parse("Payslip\nNet pay 1,00\nWaluta: PLN 1  2\nPodstawa opodatkowania 1  2\n")
        self.assertEqual(other.flags, ())
        employer = self.parse("Payslip\nNet pay 1,00\nEmployer: x 1  2\nSkładki ZUS 685,50\nPPK 5,00\n")
        self.assertEqual((employer.fields["social_employee"], dict(employer.components)), (None, {}))
        hidden = self.parse("Payslip\nNet pay 1,00\nEmployer contributions:\nSkładki ZUS 6  85,50\n")
        self.assertEqual((hidden.fields["social_employee"], hidden.flags), (None, ()))

    def test_bilingual_aliases_of_one_field_agree(self):
        for text in ("Netto / Net pay 3 624,12", "Netto 3 674,12\nNetto / Net pay 3 624,12",
                     "Do wypłaty / Net 3 624,12"):
            with self.subTest(text=text):
                parsed = self.parse(f"Payslip\n{text}\n")
                self.assertEqual((parsed.fields["net_amount"], parsed.flags), ("3624.12", ()))

    def test_employer_qualified_lines_never_spoil_employee_fields(self):
        for line in ("Składki ZUS (pracodawca) 1 024,50", "Składki ZUS pracodawcy 1  024,50",
                     "Social security (employer) 1,024.50", "Składki ZUS płatnika 1 024,50",
                     "Do wypłaty przez pracodawcę"):
            with self.subTest(line=line):
                parsed = self.parse(f"Payslip\nNet pay 1,00\nSkładki ZUS 685,50\n{line}\n")
                self.assertEqual((parsed.fields["social_employee"], parsed.fields["net_amount"], parsed.flags),
                                 ("685.50", "1.00", ()))

    def test_edge_case_classes_fail_closed(self):
        cases = {
            "mixed_role": (f"Pracownik: {_EMPLOYEE}   Pracodawca: {_EMPLOYER}\nNIP: {_EMPLOYEE_NIP}", "employer_nip"),
            "mixed_role_name": (f"Pracodawca: {_EMPLOYER} Pracownik {_EMPLOYEE}", "employer_name"),
            "carried_id": (f"Do wypłaty:\n00{len(_PESEL)}\nNetto 3 674,12", "net_amount"),
            "carried_nip": (f"Pracodawca: {_EMPLOYER}\nNIP:\n{_NIP} {_PESEL}", "employer_nip"),
            "grouping_gap": ("Do wypłaty 3  624,12\nNetto 3 674,12", "net_amount"),
            "grouping_mixed": ("Do wypłaty 1.234 567,00\nNetto 3 674,12", "net_amount"),
            "detached_currency": ("Do wypłaty 3 624,12   EUR", "net_amount"),
            "currency_elsewhere": ("Do wypłaty 3 624,12\nKwoty w USD", "net_amount"),
            "unreadable_total": ("Do wypłaty 3 624,1\nNetto 3 674,12", "net_amount"),
            "unreadable_zus": ("Składki ZUS 6  85,50\nSkładka rentowa 75,00", "social_employee"),
            "bilingual_mismatch": ("Do wypłaty / Gross pay 9 999,00\nNetto 1 000,00", "net_amount"),
            "employer_qualified": ("Składki ZUS (pracodawca) 1 024,50", "social_employee"),
        }
        for name, (body, field) in cases.items():
            with self.subTest(case=name):
                try:
                    parsed = self.parse(f"Payslip\nGross pay 5 000,00\n{body}\n")
                except parser.PayslipParseError:
                    continue
                self.assertIsNone(parsed.fields[field])
                self.assert_private(parsed)

    def test_identifiers_in_every_position_never_reach_output(self):
        employee_id = "00" + str(len(_PESEL) * 389)
        allowed_flags = {parser.FLAG_SOCIAL_PARTS_MISMATCH, parser.FLAG_NET_MISMATCH,
                         *(f"{name}_invalid" for name in (*_EXPECTED, *_EXPECTED_COMPONENTS))}
        for secret in (_PESEL, _IBAN, employee_id, f"{_PESEL[:4]} {_PESEL[4:8]} {_PESEL[8:]}", _EMPLOYEE,
                       _EMAIL, _EMPLOYER):
            positions = (f"Pracodawca: {secret}", f"Pracodawca:\n{secret}", f"Employer: Example {secret}",
                         f"Pracodawca: {_EMPLOYER}\nNIP: {secret}", f"NIP pracodawcy: {secret}",
                         f"Pracownik: {_EMPLOYEE}\n{secret}", f"Employee ID: {secret}", f"Ubezpieczony: {secret}",
                         f"Do wypłaty: {secret}", f"Do wypłaty:\n{secret}", f"Okres: {secret}",
                         f"Data wypłaty: {secret}", f"PPK {secret}", f"{secret}", f"Składki ZUS\n{secret}")
            for position in positions:
                with self.subTest(secret=secret, position=position):
                    try:
                        parsed = self.parse(f"Payslip\nGross pay 5 000,00\n{position}\n")
                    except parser.PayslipParseError:
                        continue
                    self.assertTrue(set(parsed.flags) <= allowed_flags)
                    self.assertEqual((parsed.fields["employer_name"], parsed.fields["employer_nip"]), (None, None))
                    for value in (*parsed.fields.values(), *parsed.components.values(), *parsed.flags):
                        if value is not None:
                            compact = value.replace(" ", "")
                            self.assertNotEqual(value, secret)
                            self.assertNotIn(secret.replace(" ", ""), compact)
                            self.assertNotIn(secret[-6:], compact)
                    self.assert_private(parsed)

    def test_no_identity_is_extracted(self):
        for text in (f"Pracodawca: Example Co Ubezpieczony: {_EMPLOYEE}", f"Pracodawca: {_EMPLOYER}, NIP {_NIP}",
                     f"NIP pracodawcy: {_NIP}", f"Employer: {_EMPLOYER}\nEmployer NIP: {_NIP}"):
            with self.subTest(text=text):
                parsed = self.parse(f"Payslip\nNet pay 1,00\n{text}\n")
                self.assertEqual((parsed.fields["employer_name"], parsed.fields["employer_nip"]), (None, None))
                self.assertEqual(parsed.flags, ())
                self.assert_private(parsed)

    def test_employer_heading_opens_an_employer_only_section(self):
        details = "Pension contribution 488,00\nSkładki ZUS 685,50\nSocial security 1 024,50\nPPK 5,00\n"
        for heading in ("Employer:", "Pracodawca:", "Employer contributions:", "Social security (employer):",
                        "Składki – pracodawcy", "Ubezpieczenia (płatnik)", f"Pracodawca: {_EMPLOYER}"):
            with self.subTest(heading=heading):
                parsed = self.parse(f"Payslip\nNet pay 1,00\n{heading}\nPay period: 11/2026\n"
                                    f"Gross pay (employer) 9 000,00\n{details}")
                self.assertEqual((parsed.fields["social_employee"], parsed.fields["gross_amount"]), (None, None))
                self.assertEqual(dict(parsed.components), {})
                self.assertEqual(parsed.fields["pay_period"], "2026-11")

    def test_employee_section_after_an_employer_section_works(self):
        details = "Pension contribution 488,00\nSkładki ZUS 685,50\nPPK 5,00\n"
        for boundary in ("", "Employee contributions:", "Składki pracownika", "Gross pay 5 000,00"):
            with self.subTest(boundary=boundary):
                parsed = self.parse(f"Payslip\nNet pay 1,00\nEmployer contributions:\nSocial security 9,00\n"
                                    f"{boundary}\n{details}")
                self.assertEqual(parsed.fields["social_employee"], "685.50")
                self.assertEqual(dict(parsed.components), {"ppk_employee": "5.00"})
                self.assertEqual(parsed.flags, (parser.FLAG_SOCIAL_PARTS_MISMATCH,))
                self.assert_private(parsed)

    def test_two_column_header_rows_never_carry_a_label(self):
        dob = f"{_PESEL[4:6]}.{_PESEL[2:4]}.19{_PESEL[:2]}"
        for header, values, field in (("Date of birth   Payment date", f"{dob}   ", "payment_date"),
                                      ("Data urodzenia\tData wypłaty", dob, "payment_date"),
                                      ("Okres   Data wypłaty", "11/2026   28.11.2026", "payment_date"),
                                      ("Brutto   Do wypłaty", "5 000,00   3 624,12", "net_amount")):
            with self.subTest(header=header):
                parsed = self.parse(f"Payslip\nGross pay 5 000,00\n{header}\n{values}\nNetto 3 674,12\n")
                self.assertIsNone(parsed.fields[field])
                self.assertEqual(parsed.fields["gross_amount"], "5000.00")
                self.assertIn(f"{field}_invalid", parsed.flags)
                self.assert_private(parsed)

    def test_carried_labels_need_clean_single_column_rows(self):
        for text in ("Data wypłaty (pracownik):\n28.11.2026", "Do wypłaty:\n3 624,12   PESEL",
                     f"Do wypłaty:\n3 624,12 {_PESEL}", "Do wypłaty:\nData urodzenia 3 624,12",
                     "Do wypłaty:\nEmployer 3 624,12", "Do wypłaty:   Name:\n3 624,12"):
            with self.subTest(text=text):
                parsed = self.parse(f"Payslip\nGross pay 5 000,00\n{text}\nNetto 3 674,12\n")
                self.assertIsNone(parsed.fields["net_amount" if "Do" in text else "payment_date"])
                self.assert_private(parsed)
        for text in ("Do wypłaty:\n3 624,12", "Do wypłaty:\n\n3 624,12", "Do wypłaty:   3 624,12"):
            with self.subTest(text=text):
                self.assertEqual(self.parse(f"Payslip\n{text}\n").fields["net_amount"], "3624.12")

    def test_any_identity_token_outside_labels_blanks_the_row(self):
        dob = f"{_PESEL[4:6]}.{_PESEL[2:4]}.19{_PESEL[:2]}"
        for row, field in ((f"Payment date   2026-11-28   DOB", "payment_date"),
                           (f"Payment date 2026-11-28 DOB {dob}", "payment_date"),
                           ("Gross pay   4217,00   ID", "gross_amount"), ("Gross pay 4217,00 ID", "gross_amount"),
                           ("Gross pay 4217,00 nr", "gross_amount"), ("Gross pay 4217,00 (konto)", "gross_amount"),
                           ("Gross pay 4217,00   IBAN", "gross_amount"), ("Gross pay 4217,00 Name", "gross_amount"),
                           ("Gross pay 4217,00 employee", "gross_amount"), ("Gross pay 4217,00 NIP", "gross_amount"),
                           (f"Gross pay 4217,00 x{_PESEL}", "gross_amount")):
            with self.subTest(row=row):
                parsed = self.parse(f"Payslip\nOkres: 11/2026\nNet pay 1,00\n{row}\nBrutto 4 000,00\n")
                self.assertIsNone(parsed.fields[field])
                self.assertIn(f"{field}_invalid", parsed.flags)
                self.assert_private(parsed)

    def test_field_labels_containing_identity_tokens_still_parse(self):
        for row in ("Do wypłaty na konto: 3 000,00", "Kwota do wypłaty na konto 3 000,00 zł",
                    "Przelew na konto: 3 000,00", "Składki ZUS pracownika / Employee social security 3 000,00"):
            with self.subTest(row=row):
                parsed = self.parse(f"Payslip\nGross pay 5 000,00\n{row}\n")
                self.assertEqual(parsed.fields["social_employee" if "ZUS" in row else "net_amount"], "3000.00")

    def test_rejected_rows_never_end_an_employer_section(self):
        after = "Składki ZUS 1 024,50\nPension contribution 488,00\nPPK 75,00\n"
        for row in ("Gross pay   ID", "Gross pay 4217,00 ID", f"Pracownik: {_EMPLOYEE}", "Ubezpieczony:",
                    "Ubezpieczony nr 7", "Gross pay 4  217,00", f"Employee ID: {_PESEL}",
                    " " * (parser.MAX_LINE_CHARS + 1)):
            with self.subTest(row=row):
                parsed = self.parse(f"Payslip\nNet pay 1,00\nEmployer contributions:\n{row}\n{after}")
                self.assertEqual((parsed.fields["social_employee"], parsed.fields["gross_amount"]), (None, None))
                self.assertEqual(dict(parsed.components), {})
                self.assert_private(parsed)

    def test_zus_parts_never_fill_the_employee_total(self):
        parsed = self.parse("Payslip\nNet pay 1,00\nSkładka emerytalna 488,00\nSkładka rentowa 75,00\n")
        self.assertIsNone(parsed.fields["social_employee"])
        self.assertEqual(parsed.flags, ())

    def test_valid_employee_total_ignores_part_sums(self):
        parsed = self.parse("Payslip\nNet pay 1,00\nSkładki ZUS 685,50\nSkładka emerytalna 900,00\n")
        self.assertEqual(parsed.fields["social_employee"], "685.50")
        self.assertEqual(parsed.flags, (parser.FLAG_SOCIAL_PARTS_MISMATCH,))

    def test_employer_token_anywhere_on_a_row_skips_its_amounts(self):
        for row in ("Pension contribution 488,00   (employer)", "Składki ZUS 685,50   Płatnik składek",
                    "Do wypłaty 3 624,12\tpracodawca", "PPK 5,00   Employer share"):
            with self.subTest(row=row):
                parsed = self.parse(f"Payslip\nGross pay 5 000,00\n{row}\n")
                self.assertEqual((parsed.fields["social_employee"], parsed.fields["net_amount"]), (None, None))
                self.assertEqual(dict(parsed.components), {})

    def test_negative_amounts_are_refused(self):
        for value in ("-3 624,12", "- 3 624,12", "−3624,12", "-0,00"):
            with self.subTest(value=value):
                self.assertEqual(self.code(f"Payslip\nNet pay {value}\n"), parser.NEGATIVE_AMOUNT)
        for label in ("Gross pay", "Zaliczka na podatek", "Składki ZUS", "Składka emerytalna", "Health insurance"):
            with self.subTest(label=label):
                self.assertEqual(self.code(f"Payslip\nNet pay 1,00\n{label} -5,00\n"), parser.NEGATIVE_AMOUNT)

    def test_negative_components_are_stored_as_magnitudes(self):
        parsed = self.parse("Payslip\nNet pay 1,00\nPPK pracownik -50,00\nKarta sportowa - 20,00 zł\n"
                            "Union fee −3,00\nPożyczka --4,00\n")
        self.assertEqual(dict(parsed.components),
                         {"ppk_employee": "50.00", "benefit_package": "20.00", "union_fee": "3.00"})

    def test_decimal_errors_map_to_a_code(self):
        with mock.patch.object(parser, "Decimal", side_effect=ArithmeticError):
            with self.assertRaises(parser.PayslipParseError) as caught:
                parser._number("12,34")
        self.assertEqual(caught.exception.code, parser.AMOUNT_INVALID)

    def test_pending_label_only_takes_a_value_of_its_type(self):
        employee_id = "00" + str(len(_PESEL) * 389)
        for value in (employee_id, employee_id.lstrip("0"), _EMPLOYEE, f"{_PESEL[:3]} {_PESEL[3:6]}"):
            with self.subTest(value=value):
                parsed = self.parse(f"Payslip\nGross pay 5000,00\nDo wypłaty:\n{value}\n")
                self.assertIsNone(parsed.fields["net_amount"])
                self.assert_private(parsed)
        nip = self.parse(f"Payslip\nNet pay 1,00\nPracodawca: {_EMPLOYER}\nNIP:\n{_NIP} PESEL {_PESEL}\n")
        self.assertIsNone(nip.fields["employer_nip"])
        self.assert_private(nip)

    def test_component_mapping_and_summing(self):
        text = ("Payslip\nNet pay 100\nPPK 10,00\nKarta sportowa 1,00\nMultisport 1,00\nPakiet medyczny 2,00\n"
                "Składka związkowa 3,00\nPożyczka 4,00\nŚwiadczenia niepieniężne 5,00\nInne potrącenia 6,00\n"
                "Karta sportowa 1,00\n")
        self.assertEqual(dict(self.parse(text).components),
                         {"ppk_employee": "10.00", "benefit_package": "3.00", "union_fee": "3.00",
                          "employee_loan": "4.00", "non_cash_benefit": "5.00", "other_deduction": "6.00"})

    def test_priorities_and_ambiguous_duplicates(self):
        parsed = self.parse("Payslip\nNetto 4000\nDo wypłaty 3624,12\nNetto 4000\nBrutto 5000\nRazem brutto 5000\n"
                            "Gross 4800\nDo wypłaty 3 624,12 zł\n")
        self.assertEqual((parsed.fields["gross_amount"], parsed.fields["net_amount"]), ("5000.00", "3624.12"))
        self.assertEqual(self.code("Payslip\nDo wypłaty 3624,12\nNet pay 3600,00\n"), parser.AMBIGUOUS)
        self.assertEqual(self.code("Payslip\nNet pay 1\nData wypłaty 28.11.2026\nPayment date 27.11.2026\n"),
                         parser.AMBIGUOUS)

    def test_net_mismatch_flag(self):
        parsed = self.parse(_polish().replace("Do wypłaty: 3 624,12", "Do wypłaty: 3 600,00"))
        self.assertEqual(parsed.flags, (parser.FLAG_NET_MISMATCH,))

    def test_period_formats(self):
        cases = {"11/2026": "2026-11", "11.2026": "2026-11", "2026-11": "2026-11", "1/2026": "2026-01",
                 "listopad 2026": "2026-11", "listopada 2026 r.": "2026-11", "Grudzień 2026": "2026-12",
                 "Październik 2026": "2026-10", "Sept 2026": "2026-09", "2026 May": "2026-05",
                 "01.11.2026 - 30.11.2026": "2026-11", "2026-11-01 – 2026-11-30": "2026-11",
                 "15.11.2026": "2026-11"}
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(self.parse(f"Payslip\nNet pay 1\nPay period: {value}\n").fields["pay_period"],
                                 expected)

    def test_unreadable_or_out_of_range_periods_are_dropped(self):
        for value in ("13/2026", "11/26", "11 2026 extra", "11 2026 two more", "smarch 2026", "31.02.2026",
                      "01.11.2026 - 31.02.2026",
                      "11/1999", "aa.bb.cccc", "1.11.20260", "123.11.2026", "01.123.2026", "x1 x2 x3 x4 x5 x6",
                      "١١/2026"):
            with self.subTest(value=value):
                parsed = self.parse(f"Payslip\nNet pay 1\nPay period: {value}\n")
                self.assertIsNone(parsed.fields["pay_period"])
                self.assertIn("pay_period", parsed.missing)

    def test_multi_period_lists_are_refused(self):
        self.assertEqual(self.code("Payslip\nNet pay 1\nOkres: 01.10.2026 - 30.11.2026\n"), parser.MULTI_PERIOD)
        self.assertEqual(self.code("Payslip\nNet pay 1\nOkres: 10/2026\nOkres: 11/2026\n"), parser.MULTI_PERIOD)
        same = self.parse("Payslip\nNet pay 1\nOkres: 11/2026\nPay period: November 2026\n")
        self.assertEqual(same.fields["pay_period"], "2026-11")

    def test_payment_dates(self):
        cases = {"28.11.2026": "2026-11-28", "2026-11-28": "2026-11-28", "28/11/2026": "2026-11-28",
                 "28-11-2026 r.": "2026-11-28", "31.11.2026": None, "28.11.2201": None, "November 2026": None}
        for value, expected in cases.items():
            with self.subTest(value=value):
                parsed = self.parse(f"Payslip\nNet pay 1\nOkres: 11/2026\nData wypłaty: {value}\n")
                self.assertEqual(parsed.fields["payment_date"], expected)

    def test_payment_date_must_sit_near_the_pay_period(self):
        window = {"2026-10-01": "2026-10-01", "2026-09-30": None, "2027-01-31": "2027-01-31", "2027-02-01": None,
                  "2026-11-28": "2026-11-28", "1900-01-01": None, "2008-11-15": None, "1990-11-28": None}
        for value, expected in window.items():
            with self.subTest(value=value):
                parsed = self.parse(f"Payslip\nNet pay 1\nOkres: 11/2026\nPayment date: {value}\n")
                self.assertEqual(parsed.fields["payment_date"], expected)
                # Years before 2000 are already refused by the store's validator, without a flag.
                flagged = expected is None and value >= "2000"
                self.assertEqual(parsed.flags, (parser.FLAG_PAYMENT_DATE_UNVERIFIED,) if flagged else ())
        december = self.parse("Payslip\nNet pay 1\nOkres: 12/2026\nPayment date: 2027-03-02\n")
        self.assertEqual(december.fields["payment_date"], "2027-03-02")
        no_period = self.parse("Payslip\nNet pay 1\nPayment date: 2026-11-28\n")
        self.assertEqual((no_period.fields["payment_date"], no_period.flags),
                         (None, (parser.FLAG_PAYMENT_DATE_UNVERIFIED,)))

    def test_birth_dates_never_become_payment_dates(self):
        dob = f"{_PESEL[4:6]}.{_PESEL[2:4]}.19{_PESEL[:2]}"
        layouts = (f"Payment date\t\tDate of birth\n\t{dob}\t", f"Payment date\t\t\n{dob}",
                   f"Payment date   \n{dob}", f"Payment date   {dob}   DOB", f"Payment date: {dob}",
                   f"Data wypłaty   {dob}   Data ur.", f"Data wypłaty   {dob}   D.O.B.",
                   f"Data wypłaty   {dob}   urodzony", "Data wypłaty: 28.11.2008")
        for layout in layouts:
            with self.subTest(layout=layout):
                parsed = self.parse(f"Payslip\nOkres: 11/2026\nNet pay 1,00\n{layout}\n")
                self.assertIsNone(parsed.fields["payment_date"])
                self.assert_private(parsed)

    def test_document_markers(self):
        self.assertEqual(self.code("Net pay 1\n"), parser.NOT_A_PAYSLIP)
        for marker in ("PIT-11", "RMUA", "Korekta listy płac", "Zaświadczenie o zarobkach", "Wyciąg bankowy",
                       "Bank statement", "PIT-40A"):
            with self.subTest(marker=marker):
                self.assertEqual(self.code(f"Lista płac\n{marker}\nNet pay 1\n"), parser.UNSUPPORTED_DOCUMENT)
        for marker in ("Pay statement", "Pasek płacowy", "Odcinek wypłaty", "Pay slip 11/2026", "Salary slip"):
            with self.subTest(marker=marker):
                self.assertEqual(self.parse(f"{marker}\nNet pay 1\n").fields["net_amount"], "1.00")

    def test_missing_totals_and_partial_parse(self):
        self.assertEqual(self.code("Payslip\nPay period: 11/2026\nHealth insurance 388,31\n"), parser.NO_TOTALS)
        partial = self.parse("Payslip\nGross pay 5000\n")
        self.assertEqual(partial.missing, ("pay_period", "net_amount"))
        self.assertEqual({name for name, value in partial.fields.items() if value is not None}, {"gross_amount"})
        self.assertEqual(set(partial.fields), set(_EXPECTED))

    def test_input_limits(self):
        for value in (None, b"Payslip", "", "  \n "):
            with self.subTest(value=value):
                self.assertEqual(self.code(value), parser.TEXT_INVALID)
        self.assertEqual(self.code("Payslip\nNet pay 1\n" + "x" * parser.MAX_TEXT_BYTES), parser.TEXT_TOO_LARGE)
        multibyte = "Payslip\nNet pay 1\n" + "ż" * (parser.MAX_TEXT_BYTES // 2)
        self.assertEqual(self.code(multibyte), parser.TEXT_TOO_LARGE)
        self.assertEqual(self.code("Payslip\nNet pay 1\n" + "\n" * parser.MAX_TEXT_LINES), parser.TEXT_TOO_LARGE)
        long_line = "Net pay " + "1" * parser.MAX_LINE_CHARS
        too_long = self.parse(f"Payslip\nGross pay 5,00\n{long_line}\nNet pay 2\n")
        self.assertIsNone(too_long.fields["net_amount"])
        self.assertEqual(too_long.flags, ("net_amount_invalid",))
        self.assertEqual(self.code(f"Payslip\nNet pay 2\n{long_line} EUR\n"), parser.UNSUPPORTED_CURRENCY)

    def test_error_codes_are_fixed(self):
        self.assertEqual(parser.PayslipParseError("free text").code, parser.TEXT_INVALID)
        self.assertEqual(str(parser.PayslipParseError(parser.AMBIGUOUS)), parser.AMBIGUOUS)

    def test_employee_block_never_leaks(self):
        text = (f"Payslip\nPracownik:\n{_EMPLOYEE}\n{_ADDRESS}\nPESEL {_PESEL}\nNIP {_EMPLOYEE_NIP}\n"
                f"{_IBAN}\n{_EMAIL}\nNet pay 1\n{_EMPLOYEE}\n")
        parsed = self.parse(text)
        self.assertIsNone(parsed.fields["employer_nip"])
        self.assertIsNone(parsed.fields["employer_name"])
        self.assert_private(parsed)

    def test_pending_value_at_end_and_separator_only_lines(self):
        parsed = self.parse("Payslip\nNet pay 1\nPodstawa opodatkowania 100\n:\nGross pay\n")
        self.assertIsNone(parsed.fields["gross_amount"])

    def test_output_round_trips_through_the_store(self):
        parsed = self.parse(_polish())
        with TemporaryDirectory() as directory:
            engine, sessions = db.init_db(Path(directory) / "payslips.db")
            try:
                with sessions.begin() as session:
                    session.add(db.User(username="alice", password_hash="synthetic"))
                with sessions.begin() as session:
                    created = store.create_payslip(session, "alice", source_kind="paste", now=1_800_000_000.0,
                                                   fields=dict(parsed.fields), components=dict(parsed.components),
                                                   status=store.STATUS_CONFIRMED)
            finally:
                engine.dispose()
                db.reset_engine_cache()
        self.assertEqual(created["net_amount"], "3624.12")
        self.assertEqual(len(created["components"]), 2)


if __name__ == "__main__":
    unittest.main()
