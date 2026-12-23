"""Synthetic reference extraction, owner-keyed hashing and masking shared by the picker and forecast."""
from hashlib import sha256
import hmac
import unittest

from hestia.budget.loan_references import (
    LoanReferenceKeyError, convert_legacy_references, extract_reference_hashes, keyed_reference_hash,
    loan_debit_kind, loan_reference_candidates, mask_loan_references, normalized_loan_label, schedule_label_kind,
)

_OWNER = "owner-a"
_SECRET = b"synthetic-loan-reference-key"


def _keyed(token, owner=_OWNER, secret=_SECRET):
    return keyed_reference_hash(sha256(token).hexdigest(), owner=owner, secret=secret)


class LoanReferenceTests(unittest.TestCase):
    def test_reference_forms_share_a_hash_and_leave_only_the_last_four_visible(self):
        digest = _keyed(b"SYNTH123456")
        for label, masked in (
            ("Rata kredytu nr: Synth/1234-56", "Rata kredytu nr: ••••3456"),
            ("Ubezpieczenie synth123456", "Ubezpieczenie ••••3456"),
            ("Polisa REF. ＳＹＮＴＨ123456", "Polisa REF. ••••3456"),
        ):
            with self.subTest(label=label):
                self.assertEqual(extract_reference_hashes(label, owner=_OWNER, secret=_SECRET), {digest})
                self.assertEqual(mask_loan_references(label), masked)
                self.assertEqual(loan_reference_candidates(label, owner=_OWNER, secret=_SECRET), [
                    {"hash": digest, "last4": "3456", "label": masked},
                ])
        self.assertEqual(normalized_loan_label("Pożyczka, współfinansowanie"), "POZYCZKA, WSPOLFINANSOWANIE")

    def test_a_word_glued_to_a_number_stays_readable(self):
        label = "1234567890SKŁADKA Synthetic Cover 001234567891"
        self.assertEqual(mask_loan_references(label), "••••7890 SKŁADKA Synthetic Cover ••••7891")
        # The reference stays the whole token, so links that are already saved still match.
        candidates = loan_reference_candidates(label, owner=_OWNER, secret=_SECRET)
        self.assertEqual([(item["hash"], item["last4"]) for item in candidates],
                         [(_keyed(b"1234567890SKLADKA"), "ADKA"), (_keyed(b"001234567891"), "7891")])
        for code, masked in (("123456ABC", "••••6ABC"), ("SYNTH123456ABCD", "••••ABCD"), ("123456/ABCD", "••••ABCD")):
            self.assertEqual(mask_loan_references(code), masked)

    def test_grouped_number_and_explicit_letter_reference_are_independent_tokens(self):
        label = "Polisa nr 12 3456 7890, reference SYNTHETIC"
        masked = "Polisa nr ••••7890, reference ••••ETIC"
        candidates = loan_reference_candidates(label, owner=_OWNER, secret=_SECRET)
        self.assertEqual(candidates, [
            {"hash": _keyed(b"1234567890"), "last4": "7890", "label": masked},
            {"hash": _keyed(b"SYNTHETIC"), "last4": "ETIC", "label": masked},
        ])
        self.assertNotIn(_keyed(b"34567890"), extract_reference_hashes(label, owner=_OWNER, secret=_SECRET))

    def test_a_fee_listed_next_to_the_instalment_does_not_turn_it_into_a_fee(self):
        for title, kind in (
            ("SPŁATA KREDYTU NR 1234567890 PROWIZJA 0,00", "instalment"),
            ("SPŁATA KREDYTU 1234567890 KAPITAŁ 890,00 ODSETKI 100,00 PROWIZJA 10,00", "instalment"),
            ("SPŁATA KREDYTU NR 1234567890\nPROWIZJA 10,00", "instalment"),
            ("SPŁATA KREDYTU 1234567890 OPŁATA ZA OBSŁUGĘ 5,00", "instalment"),
            ("RATA KREDYTU 1234567890, OPŁATA BANKOWA 0,00", "instalment"),
            ("KREDYT HIPOTECZNY 1234567890\nPROWIZJA", "instalment"),
            ("LEASING 1234567890 RATA 5/48 OPŁATA MANIPULACYJNA 12,00", "instalment"),
            ("PROWIZJA 10,00 KAPITAŁ 890,00 SPŁATA KREDYTU 1234567890", "instalment"),
            ("PROWIZJA PLN 0,00 SPŁATA KREDYTU 1234567890", "instalment"),
            ("LOAN REPAYMENT REF 1234567890 CHARGES: 0.00", "instalment"),
            ("LOAN REPAYMENT REF 1234567890 CHARGES: EUR0.00", "instalment"),
            ("SKŁADKA UBEZPIECZENIE KREDYTU 1234567890 PROWIZJA 0,00", "insurance"),
            # Unknown titles stay unknown, so an equal amount can still match a schedule.
            ("SPŁATA RATY KREDYTU NR 1234567890 PROWIZJA 0,00", None),
            ("LOAN 1234567890 PRINCIPAL 900.00 INTEREST 100.00 FEE 5.00", None),
            # A title that names the fee as the thing charged is a fee, wherever the loan stands.
            ("PROWIZJA ZA KREDYT NR 1234567890", "fee"),
            ("KREDYT 1234567890\nPROWIZJA ZA PRZEWALUTOWANIE", "fee"),
            ("KREDYT 1234567890 PROWIZJA OD NADPŁATY", "fee"),
            ("KREDYT 1234567890 OPŁATA ZA OBSŁUGĘ", "fee"),
            ("PROWIZJA 10,00 ZA SPŁATĘ KREDYTU 1234567890", "fee"),
            ("LOAN SERVICING FEE 0.50", "fee"),
            ("LOAN SERVICING FEE 05", "fee"),
        ):
            with self.subTest(title=title):
                self.assertEqual(loan_debit_kind(normalized_loan_label(title)), kind)

    def test_a_schedule_label_names_a_fee_a_loan_or_neither(self):
        for label, kind in (
            ("Opłata za obsługę kredytu", "fee"), ("Mortgage servicing fee", "fee"), ("Service charge", "fee"),
            ("Kredyt na dom", "loan"), ("Kredyt hipoteczny (rata + prowizja)", "loan"), ("Leasing", "loan"),
            ("Mortgage and servicing fee", "loan"), ("Monthly repayment", "loan"), ("Polisa na życie", "loan"),
            ("Dom", None), ("Wspólnota mieszkaniowa", None),
        ):
            with self.subTest(label=label):
                self.assertEqual(schedule_label_kind(normalized_loan_label(label)), kind)

    def test_short_tokens_plain_words_and_dates_are_not_references(self):
        label = "November rent on 2026-11-05, reference 2026-11, nr 1234, m0-only, 12345"
        self.assertEqual(extract_reference_hashes(label, owner=_OWNER, secret=_SECRET), set())
        self.assertEqual(loan_reference_candidates(label, owner=_OWNER, secret=_SECRET), [])
        self.assertEqual(mask_loan_references(label), label)


class KeyedReferenceHashTests(unittest.TestCase):
    def test_keyed_hash_is_a_deterministic_owner_and_secret_bound_hmac_of_the_legacy_digest(self):
        legacy = sha256(b"1234567890").hexdigest()
        keyed = keyed_reference_hash(legacy, owner=_OWNER, secret=_SECRET)
        self.assertRegex(keyed, r"\A[0-9a-f]{64}\Z")
        self.assertNotEqual(keyed, legacy)
        self.assertEqual(keyed_reference_hash(legacy, owner=_OWNER, secret=_SECRET), keyed)
        key = sha256(b"hestia/budget/loan-reference/key/v1\0" + _SECRET).digest()
        message = b"hestia/budget/loan-reference/v1\n" + (7).to_bytes(4, "big") + b"owner-a" + legacy.encode()
        self.assertEqual(keyed, hmac.new(key, message, "sha256").hexdigest())
        self.assertEqual(len({keyed, keyed_reference_hash(legacy, owner="owner-b", secret=_SECRET),
                              keyed_reference_hash(legacy, owner=_OWNER, secret=b"other-synthetic-key"),
                              keyed_reference_hash(sha256(b"1234567891").hexdigest(), owner=_OWNER, secret=_SECRET)}),
                         4)

    def test_missing_secret_owner_or_malformed_digest_fails_closed(self):
        legacy = sha256(b"1234567890").hexdigest()
        for owner, secret, digest in (
            (_OWNER, b"", legacy), (_OWNER, None, legacy), (_OWNER, "text-secret", legacy),
            ("", _SECRET, legacy), (None, _SECRET, legacy),
            (_OWNER, _SECRET, legacy.upper()), (_OWNER, _SECRET, legacy[:-1]), (_OWNER, _SECRET, None),
        ):
            with self.subTest(owner=owner, secret=secret, digest=digest), self.assertRaises(LoanReferenceKeyError):
                keyed_reference_hash(digest, owner=owner, secret=secret)
        with self.assertRaises(LoanReferenceKeyError):
            extract_reference_hashes("Rata kredytu nr 12 3456 7890", owner=_OWNER, secret=b"")

    def test_legacy_references_convert_without_raw_numbers_and_sort_by_the_keyed_hash(self):
        tokens = (b"1234567890", b"SYNTHETIC")
        legacy = [{"hash": sha256(token).hexdigest(), "last4": token[-4:].decode()} for token in tokens]
        converted = convert_legacy_references(legacy, owner=_OWNER, secret=_SECRET)
        self.assertCountEqual(converted, [{"hash": _keyed(token), "last4": token[-4:].decode()} for token in tokens])
        self.assertEqual(converted, sorted(converted, key=lambda item: item["hash"]))
        self.assertEqual(convert_legacy_references([], owner=_OWNER, secret=_SECRET), [])
