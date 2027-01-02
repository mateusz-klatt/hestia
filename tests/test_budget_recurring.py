"""Synthetic tests for pure monthly recurring-charge hint detection."""
from __future__ import annotations

import hashlib
import random
import unittest

from fractions import Fraction

from hestia.budget.recurring import (
    MAX_DESCRIPTION,
    MAX_ENTRIES,
    MAX_GAP_DAYS,
    MAX_TEXT,
    MIN_GAP_DAYS,
    MIN_OCCURRENCES,
    RULE_VERSION,
    RecurringEntry,
    RecurringHint,
    RecurringInputError,
    RecurringLimitError,
    RecurringOccurrence,
    _reference_tokens,
    _remittance_tokens,
    detect_recurring_charges,
)


def _fp(label):
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _entry(ref, stamp, *, owner="owner", account_id="acc-1", amount="49.99", currency="PLN",
           direction="DBIT", effective_kind="expense", counterparty_name="Synthetic Stream",
           description="", eligible=True, fingerprint=None, receipt_merchant=False):
    return RecurringEntry(
        owner=owner,
        account_id=account_id,
        entry_reference=ref,
        amount=amount,
        currency=currency,
        direction=direction,
        effective_kind=effective_kind,
        date=stamp,
        fingerprint=_fp(f"{account_id}:{ref}") if fingerprint is None else fingerprint,
        counterparty_name=counterparty_name,
        description=description,
        eligible=eligible,
        receipt_merchant=receipt_merchant,
    )


def _premium_run(months, title, *, amount, day=10, account="acc-1", currency="PLN", counterparty=None):
    return [
        _entry(f"premium-{month}", f"2026-{month:02d}-{day:02d}", amount=amount, account_id=account,
               currency=currency, counterparty_name=counterparty, description=title.format(month=month))
        for month in months
    ]


def _rata(account):
    return f"RATA KREDYTU NR  {account} Zlec na ra.  50/{account}/000/00"


def _loan_series_entries():
    # Synthetic 26-digit NRBs. Insurance titles glue C's last ten digits to a premium word.
    acct_a, acct_b, acct_c = "11112222333344445555666677", "22223333444455556666777788", "33334444555566667777888899"
    tail = acct_c[-10:]
    amounts = {
        acct_a: ("5810.11", "5790.22", "5820.33", "5785.44", "5801.55", "5799.66", "5805.77"),
        acct_b: ("1410.11", "1390.22", "1420.33", "1385.44", "1401.55", "1399.66", "1405.77"),
        acct_c: ("2290.33", "2283.85", "2270.75", "2285.51", "2277.79", "2283.97", "2274.71"),
    }
    insurance = ("148.11", "151.22", "149.33", "152.44", "147.55", "150.66", "153.77")
    ins_title = f"{tail}SKŁADKA Twój Bezp Kredyt SYNTHNAME 444455556666"
    entries = []
    for index, month in enumerate(range(6, 13)):
        day = f"2026-{month:02d}-05"
        for acct, series in amounts.items():
            prefix = {acct_a: "a", acct_b: "b", acct_c: "c"}[acct]
            entries.append(_entry(f"{prefix}-{month}", day, amount=series[index],
                                  counterparty_name=None, description=_rata(acct)))
        entries.append(_entry(f"ins-{month}", day, amount=insurance[index],
                              counterparty_name=None, description=ins_title))
    return acct_a, acct_b, acct_c, entries


def _regime_instalment_entries():
    # One label, 14 older day-15 debits (outliers on the 18th and 25th), then 7
    # day-5 debits at about 90% of the earlier amount, plus one CRDT refund.
    account = "11112222333344445555666677"
    title = _rata(account)
    older_days = {
        (2025, 8): 18,
        (2026, 3): 25,
    }
    older = []
    year, month = 2025, 4
    for index in range(14):
        day = older_days.get((year, month), 15)
        amount = f"{2500 + (index % 5) * 3.11:.2f}"
        older.append(_entry(f"old-{year}-{month:02d}", f"{year}-{month:02d}-{day:02d}",
                            amount=amount, counterparty_name=None, description=title))
        month += 1
        if month == 13:
            year, month = year + 1, 1
    recent_amounts = ("2232.75", "2258.40", "2241.18", "2266.05", "2247.90", "2272.11", "2254.62")
    recent = [
        _entry(f"new-{month}", f"2026-{month:02d}-05", amount=amount, counterparty_name=None, description=title)
        for month, amount in zip(range(6, 13), recent_amounts)
    ]
    refund = _entry("refund", "2026-09-20", amount="2250.00", direction="CRDT", effective_kind="refund",
                    counterparty_name=None, description=title)
    return account, title, older + recent + [refund], recent_amounts


def _shared_creditor_two_loan_regime():
    current = "RATA KREDYTU NR TESTLN0001"
    other = "RATA KREDYTU NR TESTLN0002"
    older_days = {(2025, 8): 18, (2026, 3): 25}
    entries = []
    year, month = 2025, 4
    for index in range(14):
        day = older_days.get((year, month), 15)
        amount = f"{2500 + (index % 5) * 3.11:.2f}"
        entries.append(_entry(f"other-{year}-{month:02d}", f"{year}-{month:02d}-{day:02d}",
                              amount=amount, counterparty_name=current, description=other))
        month += 1
        if month == 13:
            year, month = year + 1, 1
    recent_amounts = ("2232.75", "2258.40", "2241.18", "2266.05", "2247.90", "2272.11", "2254.62")
    entries.extend(
        _entry(f"current-{month}", f"2026-{month:02d}-05", amount=amount,
               counterparty_name=current, description=current)
        for month, amount in zip(range(6, 13), recent_amounts)
    )
    return current, entries, recent_amounts


def _omitted_reference_regime(*, current_label, latest_description, older_description, february_description):
    older_days = {(2025, 8): 18, (2026, 3): 25}
    entries = []
    year, month = 2025, 4
    for index in range(14):
        day = older_days.get((year, month), 15)
        amount = f"{2500 + (index % 5) * 3.11:.2f}"
        description = february_description if (year, month) == (2026, 2) else older_description
        entries.append(_entry(f"old-{year}-{month:02d}", f"{year}-{month:02d}-{day:02d}",
                              amount=amount, counterparty_name=current_label, description=description))
        month += 1
        if month == 13:
            year, month = year + 1, 1
    recent_amounts = ("2232.75", "2258.40", "2241.18", "2266.05", "2247.90", "2272.11", "2254.62")
    entries.extend(
        _entry(f"new-{month}", f"2026-{month:02d}-05", amount=amount,
               counterparty_name=current_label, description=latest_description)
        for month, amount in zip(range(6, 13), recent_amounts)
    )
    return entries, recent_amounts


def _recovered_regime_with_renamed_other_loan():
    # A recovered day-15 -> day-5 regime for one full account, then a different
    # full account whose title shares a reference with it.
    _account, title, instalment, _recent = _regime_instalment_entries()
    recovered_title = f"{title} POL-123456"
    recovered = [
        _entry(item.entry_reference, item.date, amount=item.amount, direction=item.direction,
               effective_kind=item.effective_kind, counterparty_name=None, description=recovered_title)
        for item in instalment
    ]
    rename = [
        _entry(f"rename-{month}", f"2027-{month:02d}-05", amount="2254.62", counterparty_name=None,
               description="Spłata pożyczki POL-123456 NR 22223333444455556666777788")
        for month in (1, 2, 3)
    ]
    return detect_recurring_charges("owner", recovered + rename, {"acc-1"}), recovered, rename


class RecurringChargeDetectionTests(unittest.TestCase):
    def test_requires_at_least_three_monthly_occurrences_and_returns_exact_evidence(self):
        two = [_entry("r1", "2026-01-15"), _entry("r2", "2026-02-15")]
        self.assertEqual(detect_recurring_charges("owner", two, {"acc-1"}), ())

        three = [
            _entry("r3", "2026-03-15", amount="49.990", counterparty_name="  SYNTHETIC   STREAM  "),
            _entry("r1", "2026-01-15", amount="0049.99", counterparty_name="Synthetic Stream"),
            _entry("r2", "2026-02-15", amount="49.9900", counterparty_name="Synthetic\tStream"),
        ]
        hints = detect_recurring_charges("owner", three, {"acc-1"})
        self.assertEqual(len(hints), 1)
        hint = hints[0]
        self.assertIsInstance(hint, RecurringHint)
        self.assertEqual(hint.rule_version, RULE_VERSION)
        self.assertEqual(hint.cadence, "monthly")
        self.assertEqual(hint.label, "SYNTHETIC STREAM")
        self.assertEqual(hint.normalized_label, "synthetic stream")
        self.assertEqual(hint.label_source, "counterparty_name")
        self.assertEqual((hint.amount, hint.currency), ("49.99", "PLN"))
        self.assertEqual((hint.occurrence_count, hint.distinct_months), (MIN_OCCURRENCES, MIN_OCCURRENCES))
        self.assertEqual((hint.first_date, hint.last_date), ("2026-01-15", "2026-03-15"))
        self.assertEqual((hint.min_gap_days, hint.max_gap_days), (28, 31))
        self.assertEqual(hint.account_ids, ("acc-1",))
        self.assertEqual(
            hint.evidence,
            (
                RecurringOccurrence("acc-1", "r1", "2026-01-15", _fp("acc-1:r1")),
                RecurringOccurrence("acc-1", "r2", "2026-02-15", _fp("acc-1:r2")),
                RecurringOccurrence("acc-1", "r3", "2026-03-15", _fp("acc-1:r3")),
            ),
        )

    def test_handles_month_end_clamping_leap_year_and_weekend_shifts_at_exact_boundaries(self):
        # Month-end clamping across leap year Feb 29 and non-leap year Feb 28.
        leap = [
            _entry("l1", "2024-01-31"),
            _entry("l2", "2024-02-29"),
            _entry("l3", "2024-03-31"),
            _entry("l4", "2024-04-30"),
        ]
        hints = detect_recurring_charges("owner", leap, {"acc-1"})
        self.assertEqual(len(hints), 1)
        self.assertEqual((hints[0].occurrence_count, hints[0].min_gap_days, hints[0].max_gap_days), (4, 29, 31))

        # Exact gap boundaries: 23 days and 38 days pass; 22 days and 39 days reject/split.
        exact_bounds = [
            _entry("b1", "2026-01-20"),
            _entry("b2", "2026-02-12"),  # +23 days
            _entry("b3", "2026-03-22"),  # +38 days
        ]
        bounded = detect_recurring_charges("owner", exact_bounds, {"acc-1"})
        self.assertEqual(len(bounded), 1)
        self.assertEqual((bounded[0].min_gap_days, bounded[0].max_gap_days), (MIN_GAP_DAYS, MAX_GAP_DAYS))

        too_close = [_entry("c1", "2026-01-20"), _entry("c2", "2026-02-11"), _entry("c3", "2026-03-15")]
        self.assertEqual(detect_recurring_charges("owner", too_close, {"acc-1"}), ())

        too_far = [_entry("f1", "2026-01-10"), _entry("f2", "2026-02-18"), _entry("f3", "2026-03-20")]
        self.assertEqual(detect_recurring_charges("owner", too_far, {"acc-1"}), ())

    def test_rejects_two_calendar_month_cluster_even_when_day_gaps_meet_minimum(self):
        # Jan 1 -> Jan 24 (+23d) -> Feb 16 (+23d) spans only 2 distinct calendar months.
        two_months = [
            _entry("m1", "2026-01-01"),
            _entry("m2", "2026-01-24"),
            _entry("m3", "2026-02-16"),
        ]
        self.assertEqual(detect_recurring_charges("owner", two_months, {"acc-1"}), ())

    def test_rejects_weekly_biweekly_quarterly_and_noisy_frequent_purchases(self):
        weekly = [_entry(f"w{i}", f"2026-01-{1 + i * 7:02d}") for i in range(4)]
        weekly_long = [_entry(f"wl{i}", stamp) for i, stamp in enumerate(
            ("2026-01-01", "2026-01-08", "2026-01-15", "2026-01-22", "2026-01-29", "2026-02-05"))]
        biweekly = [_entry("bw1", "2026-01-01"), _entry("bw2", "2026-01-15"),
                    _entry("bw3", "2026-01-29"), _entry("bw4", "2026-02-12")]
        quarterly = [_entry("q1", "2026-01-15"), _entry("q2", "2026-04-15"), _entry("q3", "2026-07-15")]
        noisy = [
            _entry("n1", "2026-01-02"), _entry("n2", "2026-01-05"),
            _entry("n3", "2026-02-03"), _entry("n4", "2026-03-04"),
        ]
        for case in (weekly, weekly_long, biweekly, quarterly, noisy):
            self.assertEqual(detect_recurring_charges("owner", case, {"acc-1"}), ())

    def test_splits_paused_and_restarted_subscription_into_separate_runs(self):
        entries = [
            _entry("a1", "2026-01-10"), _entry("a2", "2026-02-10"), _entry("a3", "2026-03-10"),
            # 3-month pause (> 38 days), then 2-month short run (ignored), then 3-month run (detected)
            _entry("b1", "2026-06-10"), _entry("b2", "2026-07-10"),
            _entry("c1", "2026-09-10"), _entry("c2", "2026-10-10"), _entry("c3", "2026-11-10"),
        ]
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual(len(hints), 2)
        self.assertEqual([(h.first_date, h.last_date) for h in hints],
                         [("2026-01-10", "2026-03-10"), ("2026-09-10", "2026-11-10")])

    def test_monthly_price_change_keeps_one_history_with_latest_amount(self):
        entries = [
            _entry(f"p{month}", f"2026-{month:02d}-10", amount="93" if month <= 3 else "107")
            for month in range(1, 7)
        ]
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual(len(hints), 1)
        self.assertEqual((hints[0].amount, hints[0].occurrence_count), ("107", 6))
        self.assertEqual([item.entry_reference for item in hints[0].evidence], [f"p{month}" for month in range(1, 7)])
        self.assertEqual(detect_recurring_charges("owner", reversed(entries), {"acc-1"}), hints)

    def test_reference_joins_changed_remittance_and_keeps_chronological_evidence(self):
        for reference in ("POL-123456", "TEST/ZX-123456", "Polisa 812345678"):
            with self.subTest(reference=reference):
                old = _premium_run(range(1, 4), f"Składka {reference},fv-2026", amount="145.58")
                new = _premium_run(range(4, 7), f"Odnowienie ubezpieczenia {reference.lower()},fv-2026", amount="143.40")
                hints = detect_recurring_charges("owner", reversed(old + new), {"acc-1"})
                self.assertEqual(len(hints), 1)
                hint = hints[0]
                self.assertEqual((hint.label, hint.label_source, hint.amount, hint.cadence, hint.distinct_months),
                                 (new[-1].description, "description", "143.4", "monthly", 6))
                history = {entry.key: entry.amount for entry in old + new}
                self.assertEqual([(item.date, history[item.account_id, item.entry_reference]) for item in hint.evidence],
                                 [(entry.date, entry.amount) for entry in old + new])

    def test_bare_policy_number_joins_the_original_renewal(self):
        old = _premium_run(range(1, 4), "Składka 812345678", amount="145.58")
        new = _premium_run(range(4, 7), "Odnowienie ubezpieczenia 812345678", amount="143.40")
        (hint,) = detect_recurring_charges("owner", old + new, {"acc-1"})
        self.assertEqual((hint.label, hint.amount, hint.occurrence_count), (new[-1].description, "143.4", 6))
        self.assertEqual([item.entry_reference for item in hint.evidence], [entry.entry_reference for entry in old + new])

    def test_bare_number_bridge_requires_insurance_context_on_both_labels(self):
        for old_label, new_label, merged in (
            ("Ubezpieczenie", "Składka", True),
            ("Ubezpieczenie", "Polisa odnowiona", True),
            ("Składka klubu", "Składka stowarzyszenia", False),
            ("Ubezpieczenie", "Gaz", False),
            ("Składka", "nr", False),
        ):
            with self.subTest(old_label=old_label, new_label=new_label):
                old = _premium_run(range(1, 4), f"{old_label} 812345678", amount="100")
                new = _premium_run(range(4, 7), f"{new_label} 812345678", amount="105")
                hints = detect_recurring_charges("owner", old + new, {"acc-1"})
                self.assertCountEqual([(h.amount, h.occurrence_count) for h in hints],
                                      [("105", 6)] if merged else [("100", 3), ("105", 3)])

    def test_adjacent_whole_word_insurance_codes_qualify_premium_and_renewal_labels(self):
        for old_label, new_label, merged in (
            ("Składka OC", "Odnowienie OC", True),
            ("Składka AC", "Odnowienia AC", True),
            ("NNW składka", "Odnowienie NNW", True),
            ("Polisa NNW", "Odnowienie NNW", True),
            ("Zmiana w polisie", "Odnowienia", True),
            ("AC", "AC bank", False),
            ("Składka MOC", "Odnowienie NNWX", False),
            ("Składka umowy OC", "Odnowienie umowy OC", False),
            ("Rata kredytu", "Rata pożyczki", False),
            ("Rata OC", "Rata AC", False),
        ):
            with self.subTest(old_label=old_label, new_label=new_label):
                old = _premium_run(range(1, 4), f"{old_label} 812345678", amount="100")
                new = _premium_run(range(4, 7), f"{new_label} 812345678", amount="105")
                hints = detect_recurring_charges("owner", old + new, {"acc-1"})
                self.assertCountEqual([(h.amount, h.occurrence_count) for h in hints],
                                      [("105", 6)] if merged else [("100", 3), ("105", 3)])

    def test_unrelated_service_does_not_prevent_a_renewal_on_either_side(self):
        renewal = [("Składka 812345678", "145.58"), ("Odnowienie ubezpieczenia 812345678", "143.40")]
        gas = [("Gaz 812345678", "145")]
        for runs in (gas + renewal, renewal + gas):
            with self.subTest(first=runs[0][0]):
                entries = []
                for index, (label, amount) in enumerate(runs):
                    first_month = 1 + 3 * index
                    entries += _premium_run(range(first_month, first_month + 3), label, amount=amount)
                hints = detect_recurring_charges("owner", reversed(entries), {"acc-1"})
                self.assertCountEqual([(h.label, h.amount, h.occurrence_count) for h in hints],
                                      [("Odnowienie ubezpieczenia 812345678", "143.4", 6),
                                       ("Gaz 812345678", "145", 3)])

    def test_reference_bridge_drift_is_at_most_ten_percent_of_the_previous_runs_last_amount(self):
        # The 10% limit applies at the label change and includes its exact endpoints.
        for current, merged in (("110", True), ("90", True), ("110.00000000000000000000000000001", False),
                                ("89.99", False), ("190", False)):
            with self.subTest(current=current):
                old = _premium_run(range(1, 3), "Składka POL-123456", amount="170")
                old += _premium_run([3], "Składka POL-123456", amount="100")
                new = _premium_run(range(4, 7), "Odnowienie POL-123456", amount=current)
                hints = detect_recurring_charges("owner", old + new, {"acc-1"})
                self.assertEqual([(h.amount, h.occurrence_count) for h in sorted(hints, key=lambda h: h.first_date)],
                                 [(current, 6)] if merged else [("100", 3), (current, 3)])

    def test_reference_bridge_waits_for_three_installments_under_the_new_label(self):
        old = _premium_run(range(1, 4), "Invoice INV-94300{month}", amount="145.58",
                           counterparty="Test Services ID-4321")
        new = _premium_run(range(4, 7), "Renewal ID-4321", amount="143.40")
        for pending in (new[:1], new[:2]):
            (hint,) = detect_recurring_charges("owner", old + pending, {"acc-1"})
            self.assertEqual((hint.label, hint.amount, hint.occurrence_count), ("Test Services ID-4321", "145.58", 3))
        (hint,) = detect_recurring_charges("owner", old + new, {"acc-1"})
        self.assertEqual((hint.label, hint.label_source, hint.amount, hint.occurrence_count),
                         ("Renewal ID-4321", "description", "143.4", 6))

    def test_renewal_without_reference_requires_its_own_history(self):
        old = _premium_run(range(1, 4), "Składka POL-123456", amount="145.58")
        new = _premium_run(range(4, 7), "Odnowienie ubezpieczenia", amount="143.40")
        baseline = detect_recurring_charges("owner", old, {"acc-1"})
        for pending in (new[:1], new[:2]):
            self.assertEqual(detect_recurring_charges("owner", old + pending, {"acc-1"}), baseline)
        hints = detect_recurring_charges("owner", old + new, {"acc-1"})
        self.assertCountEqual([(h.label, h.occurrence_count) for h in hints],
                              [("Składka POL-123456", 3), ("Odnowienie ubezpieczenia", 3)])

    def test_customer_numbers_dates_and_amounts_cannot_join_sequential_service_contracts(self):
        for reference, amount, replacement in (
            ("123456", "100", "105"),
            ("1234567", "100", "105"),
            ("81234567", "100", "105"),
            ("812345678", "100", "105"),
            ("8123456789", "100", "105"),
            ("Customer 812345678", "100", "105"),
            ("Customer REF-123456", "100", "105"),
            ("Polisa 20200115", "100", "105"),
            ("Polisa 123456", "123456.00", "123457"),
        ):
            with self.subTest(reference=reference):
                old = _premium_run(range(1, 4), f"Electricity {reference}", amount=amount)
                new = _premium_run(range(4, 7), f"Gas {reference}", amount=replacement)
                hints = detect_recurring_charges("owner", old + new, {"acc-1"})
                self.assertCountEqual([(h.label, h.amount) for h in hints],
                                      [(old[0].description, amount.removesuffix(".00")),
                                       (new[0].description, replacement)])

    def test_remittance_word_spans_preserve_reference_offsets_and_decimal_separators(self):
        for value, expected in (
            (" # \t ", []),
            ("!ABC-123/XYZ ", [(1, "ABC-123/XYZ")]),
            ("1,2.٣ /A.B _9.٨", [(0, "1,2.٣"), (7, "A"), (9, "B"), (11, "_9.٨")]),
            ("1.x y.٢", [(0, "1"), (2, "x"), (4, "y"), (6, "٢")]),
            ("a--b c//d", [(0, "a"), (3, "b"), (5, "c"), (8, "d")]),
            ("!猫_𐐀e\u0301💡Ⅷ.٣ ²/٤", [(1, "猫_𐐀e"), (7, "Ⅷ"), (9, "٣"), (11, "²/٤")]),
        ):
            with self.subTest(value=value):
                self.assertEqual(list(_remittance_tokens(value)), expected)

    def test_reference_token_disregards_dates_amounts_accounts_phones_and_years(self):
        self.assertEqual(
            _reference_tokens("123456.01", "\n".join((
                "Polisa 20200115", "REF-20200115", "Polisa 01234567890123456789012345",
                "20200115", "01234567890123456789012345", "PL01234567890123456789012345",
                "Tel. 999000999", "+48999000999",
                "tel: 48999000999", "tel +48 999000999", "tel-48999000999",
                "tel. \t= \t+999000999", "+48 - 999000999",
                "Polisa 000123456", "000123456", "Polisa 724589,17", "Polisa 2026", "fv-2026", "nr-2026",
                "POL/2026/987654", "Umowa nr: 812345678",
            ))),
            {"pol/2026/987654": True, "812345678": True},
        )

    def test_reference_tokens_distinguish_bare_and_explicitly_marked_numbers(self):
        for title in ("812345678", "Składka 812345678", "Odnowienie ubezpieczenia 812345678", "nr 812345678"):
            with self.subTest(title=title):
                self.assertEqual(_reference_tokens("100", title), {"812345678": False})
        self.assertEqual(_reference_tokens("100", "812345678 Polisa 812345678"), {"812345678": True})
        self.assertEqual(_reference_tokens("100", "81234567"), {"81234567": False})
        self.assertEqual(_reference_tokens("100", "Polisa 654321", "Policy no. 7654321"),
                         {"654321": True, "7654321": True})
        self.assertEqual(_reference_tokens("100", "654321 7654321 Customer 812345678"), {})
        self.assertEqual(_reference_tokens("100", "Polisa ١٢٣٤٥٦", "Polisa １２３４５６",
                                          "REF-1234²5678", "REF-2026/876543"),
                         {"ref-2026/876543": True})

    def test_reference_tokens_are_capped_across_charge_texts(self):
        earlier = " ".join(f"POL-{800000 + index}" for index in range(7))
        expected = {token.lower(): True for token in earlier.split()}
        expected["ref-987654"] = True
        self.assertEqual(
            _reference_tokens("100", earlier, "ref-987654 REF-876543"),
            expected,
        )

    def test_one_off_in_an_occupied_month_does_not_veto_the_bridge(self):
        old = _premium_run(range(1, 4), "Old POL-123456", amount="100")
        new = _premium_run(range(4, 7), "Renewal POL-123456", amount="105")
        other = _entry("one-off", "2026-03-22", counterparty_name=None, description="Other POL-123456")
        (hint,) = detect_recurring_charges("owner", old + new + [other], {"acc-1"})
        self.assertEqual((hint.label, hint.amount, hint.occurrence_count), ("Renewal POL-123456", "105", 6))
        self.assertEqual([item.entry_reference for item in hint.evidence], [entry.entry_reference for entry in old + new])

    def test_only_bank_reference_can_bridge_receipt_merchant_labels(self):
        for bank_title, expected_count in (("Synthetic debit", 2), ("Policy POL-123456", 1)):
            with self.subTest(bank_title=bank_title):
                entries = [
                    _entry(str(month), f"2026-{month:02d}-10", amount="100", receipt_merchant=True,
                           counterparty_name=("Synthetic First" if month <= 3 else "Synthetic Second") + " POL-123456",
                           description=bank_title)
                    for month in range(1, 7)
                ]
                hints = detect_recurring_charges("owner", entries, {"acc-1"})
                self.assertEqual(len(hints), expected_count)
                self.assertTrue(all(hint.receipt_label for hint in hints))

    def test_established_lanes_with_different_labels_in_one_month_veto_the_bridge(self):
        old = _premium_run(range(1, 4), "Old POL-123456", amount="100")
        new = _premium_run(range(4, 7), "Renewal POL-123456", amount="105")
        other = [_entry(f"other-{month}", f"2026-{month:02d}-22", amount="104", counterparty_name=None,
                        description="Other POL-123456") for month in range(2, 5)]
        hints = detect_recurring_charges("owner", old + new + other, {"acc-1"})
        self.assertCountEqual([(h.label, h.occurrence_count) for h in hints],
                              [("Old POL-123456", 3), ("Renewal POL-123456", 3), ("Other POL-123456", 3)])

    def test_reference_bridge_keeps_the_in_band_prefix_before_a_large_increase(self):
        old = _premium_run(range(1, 4), "Old POL-123456", amount="100")
        new = _premium_run(range(4, 7), "Renewal POL-123456", amount="110")
        other = _premium_run(range(7, 10), "Next term POL-123456", amount="200")
        hints = detect_recurring_charges("owner", old + new + other, {"acc-1"})
        self.assertCountEqual([(h.amount, h.occurrence_count) for h in hints], [("110", 6), ("200", 3)])

    def test_reference_drift_starts_a_fresh_anchor_after_the_previous_band_ends(self):
        entries = []
        for index, amount in enumerate(("100", "110", "121", "133.10")):
            first_month = 1 + index * 3
            entries += _premium_run(range(first_month, first_month + 3), f"Phase {index} POL-123456", amount=amount)
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual([(h.amount, h.occurrence_count) for h in hints],
                         [("110", 6), ("133.1", 6)])

    def test_cadence_and_same_label_boundaries_keep_bridges_on_both_sides(self):
        for later_day, later_counterparty in ((17, None), (10, "Renewal POL-123456")):
            with self.subTest(later_day=later_day, later_counterparty=later_counterparty):
                entries = (
                    _premium_run(range(1, 4), "Original POL-123456", amount="100")
                    + _premium_run(range(4, 7), "Renewal POL-123456", amount="105")
                    + _premium_run(range(7, 10), "Following POL-123456", amount="106", day=later_day,
                                   counterparty=later_counterparty)
                    + _premium_run(range(10, 13), "Next term POL-123456", amount="108", day=later_day)
                )
                hints = detect_recurring_charges("owner", entries, {"acc-1"})
                self.assertCountEqual([(h.amount, h.occurrence_count) for h in hints], [("105", 6), ("108", 6)])

    def test_reference_round_trip_returns_to_the_original_amount(self):
        for adjusted in ("90", "110"):
            with self.subTest(adjusted=adjusted):
                entries = (
                    _premium_run(range(1, 4), "Original POL-123456", amount="100")
                    + _premium_run(range(4, 7), "Adjusted POL-123456", amount=adjusted)
                    + _premium_run(range(7, 10), "Restored POL-123456", amount="100")
                )
                (hint,) = detect_recurring_charges("owner", entries, {"acc-1"})
                self.assertEqual((hint.amount, hint.occurrence_count), ("100", 9))

    def test_reference_bridge_still_checks_the_previous_runs_last_amount(self):
        for previous, following in (("90", "101"), ("60", "100")):
            with self.subTest(previous=previous, following=following):
                entries = (
                    _premium_run(range(1, 4), "Original POL-123456", amount="100")
                    + _premium_run(range(4, 6), "Adjusted POL-123456", amount="90")
                    + _premium_run([6], "Adjusted POL-123456", amount=previous)
                    + _premium_run(range(7, 10), "Following POL-123456", amount=following)
                )
                hints = detect_recurring_charges("owner", entries, {"acc-1"})
                self.assertEqual([(h.amount, h.occurrence_count) for h in sorted(hints, key=lambda h: h.first_date)],
                                 [(previous, 6), (following, 3)])

    def test_reference_in_anchor_band_keeps_the_prefix_before_a_twenty_point_drop(self):
        entries = (
            _premium_run(range(1, 4), "Old POL-123456", amount="100")
            + _premium_run(range(4, 7), "Renewal POL-123456", amount="110")
            + _premium_run(range(7, 10), "Next term POL-123456", amount="90")
        )
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertCountEqual([(h.amount, h.occurrence_count) for h in hints], [("110", 6), ("90", 3)])

    def test_unbridgeable_reference_group_keeps_the_whole_variable_label_run(self):
        variable = (
            _premium_run(range(1, 4), "Monthly energy Customer REF-123456", amount="100")
            + _premium_run(range(4, 7), "Monthly energy Customer REF-123456", amount="160")
        )
        (hint,) = detect_recurring_charges("owner", variable, {"acc-1"})
        self.assertEqual((hint.amount, hint.occurrence_count), ("160", 6))

        # A qualifying reference also leaves the full variable lane intact
        # when a later label exceeds the cross-label tolerance.
        variable = (
            _premium_run(range(1, 4), "Monthly energy REF-123456", amount="100")
            + _premium_run(range(4, 7), "Monthly energy REF-123456", amount="160")
        )
        other = _premium_run(range(7, 10), "New service REF-123456", amount="190")
        hints = detect_recurring_charges("owner", variable + other, {"acc-1"})
        self.assertEqual([(h.amount, h.occurrence_count) for h in hints], [("160", 6), ("190", 3)])

    def test_reference_keeps_overlapping_cadences_separate(self):
        early = _premium_run(range(1, 4), "Primary POL-123456", amount="145.58")
        late = [_entry(f"late-{month}", f"2026-{month:02d}-15", amount="143.40",
                       counterparty_name=None, description="Secondary POL-123456") for month in range(1, 4)]
        hints = detect_recurring_charges("owner", early + late, {"acc-1"})
        self.assertEqual([(h.amount, h.occurrence_count) for h in hints], [("145.58", 3), ("143.4", 3)])

    def test_distinct_references_keep_identical_counterparty_and_amount_lanes_separate_in_any_order(self):
        entries = [_entry(f"{policy}-{month}", f"2026-{month:02d}-10", description=f"Policy {policy}")
                   for policy in ("TEST-123456", "TEST-654321") for month in range(1, 4)]
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual(len(hints), 2)
        self.assertEqual(detect_recurring_charges("owner", reversed(entries), {"acc-1"}), hints)
        self.assertEqual([[item.entry_reference for item in hint.evidence] for hint in hints],
                         [[entry.entry_reference for entry in entries[:3]],
                          [entry.entry_reference for entry in entries[3:]]])

    def test_bare_customer_numbers_do_not_create_parallel_lanes_under_an_ambiguous_label(self):
        entries = [_entry(f"{customer}-{month}", f"2026-{month:02d}-10", description=f"Subscription {customer}")
                   for customer in ("812345678", "876543218") for month in range(1, 4)]
        self.assertEqual(detect_recurring_charges("owner", entries, {"acc-1"}), ())

    def test_incomplete_reference_runs_preserve_an_existing_variable_bill(self):
        entries = [_entry(f"bill-{month}", f"2026-{month:02d}-10", amount=amount,
                          description="Customer REF-123456") for month, amount in
                   enumerate(("100", "100", "100", "160", "103"), 1)]
        (hint,) = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual((hint.amount, hint.occurrence_count), ("103", 5))

    def test_intermittent_reference_preserves_the_latest_amount_in_an_existing_lane(self):
        old = _premium_run(range(1, 4), "Policy POL-123456", amount="145.58", counterparty="Test Insurance")
        new = _premium_run([4], "", amount="143.40", counterparty="Test Insurance")
        other = [_entry(f"other-{month}", f"2026-{month:02d}-20", amount="75", counterparty_name="Test Insurance",
                        description="Policy POL-654321") for month in range(1, 5)]
        hints = detect_recurring_charges("owner", old + new + other, {"acc-1"})
        self.assertEqual([(h.amount, h.occurrence_count, h.last_date) for h in hints],
                         [("143.4", 4, "2026-04-10"), ("75", 4, "2026-04-20")])

    def test_reference_does_not_join_different_accounts_currencies_or_cadences(self):
        options = (
            {"account": "acc-2"}, {"currency": "EUR"}, {"day": 17},
        )
        for changes in options:
            with self.subTest(changes=changes):
                # The 37-day transition for the shifted due date alone is within the monthly gap window.
                old = _premium_run(range(1, 4), "Składka POL-123456", amount="145.58")
                new = _premium_run(range(4, 7), "Odnowienie POL-123456", amount="143.40", **changes)
                hints = detect_recurring_charges("owner", old + new, {"acc-1", "acc-2"})
                self.assertCountEqual([(h.amount, h.occurrence_count) for h in hints], [("143.4", 3), ("145.58", 3)])

    def test_recurring_descriptions_need_an_unambiguous_identifier(self):
        for old_ref, new_ref in (
            ("skladka ubezpieczenie", "skladka ubezpieczenie"),
            ("POL-123456", "INV-123456"),
            ("2026-01-10 123456.78", "2026-01-10 123456.78"),
            ("POL-123456 REF-876543", "POL-123456 REF-876543"),
        ):
            with self.subTest(old_ref=old_ref, new_ref=new_ref):
                old = _premium_run(range(1, 4), f"First {old_ref}", amount="145.58")
                new = _premium_run(range(4, 7), f"Renewal {new_ref}", amount="143.40")
                hints = detect_recurring_charges("owner", old + new, {"acc-1"})
                self.assertCountEqual([(h.amount, h.occurrence_count) for h in hints], [("143.4", 3), ("145.58", 3)])

    def test_monthly_variable_bills_keep_exact_latest_amount_and_all_occurrences(self):
        amounts = ("100.01", "127.19", "99.07", "103.21", "120", "89.9900")
        entries = [_entry(f"e{month}", f"2026-{month:02d}-07", amount=amount,
                          counterparty_name="Synthetic Energy")
                   for month, amount in enumerate(amounts, 1)]
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual(len(hints), 1)
        self.assertEqual((hints[0].amount, hints[0].occurrence_count), ("89.99", 6))
        self.assertEqual((hints[0].first_date, hints[0].last_date), ("2026-01-07", "2026-06-07"))
        self.assertEqual([item.entry_reference for item in hints[0].evidence], [f"e{month}" for month in range(1, 7)])

    def test_parallel_fixed_contracts_remain_separate_with_disjoint_evidence(self):
        entries = [_entry(f"{day}-{month}", f"2026-{month:02d}-{day:02d}", amount=amount)
                   for day, amount in ((5, "10"), (20, "20")) for month in range(1, 4)]
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual([(hint.amount, hint.occurrence_count) for hint in hints], [("10", 3), ("20", 3)])
        evidence = [item.entry_reference for hint in hints for item in hint.evidence]
        self.assertEqual(len(evidence), len(set(evidence)))
        self.assertCountEqual(evidence, [entry.entry_reference for entry in entries])

    def test_overlapping_variable_contracts_are_not_arbitrarily_combined(self):
        separated = [_entry(f"{day}-{month}", f"2026-{month:02d}-{day:02d}", amount=str(base + month))
                     for day, base in ((5, 10), (20, 100)) for month in range(1, 4)]
        hints = detect_recurring_charges("owner", separated, {"acc-1"})
        self.assertEqual([(hint.amount, hint.occurrence_count) for hint in hints], [("103", 3), ("13", 3)])
        evidence = [item.entry_reference for hint in hints for item in hint.evidence]
        self.assertEqual(len(evidence), len(set(evidence)))
        self.assertCountEqual(evidence, [entry.entry_reference for entry in separated])

        for second_day in (14, 15):
            with self.subTest(second_day=second_day):
                ambiguous = [_entry(f"{day}-{month}", f"2026-{month:02d}-{day:02d}", amount=str(base + month))
                             for day, base in ((10, 10), (second_day, 100)) for month in range(1, 4)]
                self.assertEqual(detect_recurring_charges("owner", ambiguous, {"acc-1"}), ())

    def test_same_account_price_change_lane_stays_merged_alongside_separate_lane(self):
        # Report (1): day 10 shifts 93->107 while day 20 remains 50 on the same account.
        for split_after, count in ((3, 6), (2, 4)):
            with self.subTest(split_after=split_after):
                entries = []
                for month in range(1, count + 1):
                    entries.append(_entry(f"a-{month}", f"2026-{month:02d}-10",
                                          amount="93" if month <= split_after else "107"))
                    entries.append(_entry(f"b-{month}", f"2026-{month:02d}-20", amount="50"))
                hints = detect_recurring_charges("owner", entries, {"acc-1"})
                self.assertEqual([(h.amount, h.occurrence_count, h.first_date, h.last_date) for h in hints],
                                 [("107", count, "2026-01-10", f"2026-{count:02d}-10"),
                                  ("50", count, "2026-01-20", f"2026-{count:02d}-20")])
                self.assertEqual(detect_recurring_charges("owner", reversed(entries), {"acc-1"}), hints)

        # Close cadence lanes (day 10 and day 15) fall back safely without double-counting 93 + 107.
        for split_after, count in ((3, 6), (2, 4)):
            with self.subTest(close_split=split_after):
                entries = []
                for month in range(1, count + 1):
                    entries.append(_entry(f"c1-{month}", f"2026-{month:02d}-10",
                                          amount="93" if month <= split_after else "107"))
                    entries.append(_entry(f"c2-{month}", f"2026-{month:02d}-15", amount="50"))
                hints = detect_recurring_charges("owner", entries, {"acc-1"})
                self.assertEqual([(h.amount, h.occurrence_count) for h in hints], [("107", count), ("50", count)])

        # Variable utility bill on day 10 alongside another contract (or changing second lane) on day 20.
        utility_and_fixed = [
            _entry("u1", "2026-01-10", amount="773.42", counterparty_name="Synthetic Energy"),
            _entry("u2", "2026-02-10", amount="829.68", counterparty_name="Synthetic Energy"),
            _entry("u3", "2026-03-10", amount="801.10", counterparty_name="Synthetic Energy"),
            _entry("f1", "2026-01-20", amount="50", counterparty_name="Synthetic Energy"),
            _entry("f2", "2026-02-20", amount="50", counterparty_name="Synthetic Energy"),
            _entry("f3", "2026-03-20", amount="50", counterparty_name="Synthetic Energy"),
        ]
        hints = detect_recurring_charges("owner", utility_and_fixed, {"acc-1"})
        self.assertEqual([(h.amount, h.occurrence_count) for h in hints], [("50", 3), ("801.1", 3)])

        both_changed = [
            _entry(f"p1-{m}", f"2026-{m:02d}-10", amount="93" if m <= 3 else "107") for m in range(1, 7)
        ] + [
            _entry(f"p2-{m}", f"2026-{m:02d}-20", amount="50" if m <= 3 else "55") for m in range(1, 7)
        ]
        self.assertEqual([(h.amount, h.occurrence_count) for h in detect_recurring_charges("owner", both_changed, {"acc-1"})],
                         [("107", 6), ("55", 6)])

    def test_cadence_lanes_handle_staggered_starts_weekend_shifts_and_three_lanes(self):
        # Staggered start in non-leap March (Feb 10 -> Mar 20 is 38 days, disambiguated by day alignment).
        staggered = [
            _entry("s0", "2025-12-10", amount="93"),
            _entry("s1", "2026-01-10", amount="93"),
            _entry("s2", "2026-02-10", amount="93"),
            _entry("s3", "2026-03-10", amount="107"),
            _entry("s4", "2026-04-10", amount="107"),
            _entry("s5", "2026-05-10", amount="107"),
            _entry("t3", "2026-03-20", amount="50"),
            _entry("t4", "2026-04-20", amount="50"),
            _entry("t5", "2026-05-20", amount="50"),
        ]
        self.assertEqual([(h.amount, h.occurrence_count) for h in detect_recurring_charges("owner", staggered, {"acc-1"})],
                         [("107", 6), ("50", 3)])

        # Weekend shift (Feb 12) + leap-year month-end clamping alongside mid-month lane.
        weekend = [
            _entry("w1", "2026-01-10", amount="93"),
            _entry("w2", "2026-02-12", amount="93"),
            _entry("w3", "2026-03-10", amount="107"),
            _entry("w4", "2026-04-10", amount="107"),
        ] + [_entry(f"m{m}", f"2026-{m:02d}-20", amount="50") for m in range(1, 5)]
        self.assertEqual([(h.amount, h.occurrence_count) for h in detect_recurring_charges("owner", weekend, {"acc-1"})],
                         [("107", 4), ("50", 4)])

        leap_parallel = [
            _entry("e1", "2024-01-31", amount="93"),
            _entry("e2", "2024-02-29", amount="93"),
            _entry("e3", "2024-03-31", amount="107"),
            _entry("e4", "2024-04-30", amount="107"),
        ] + [_entry(f"p{m}", f"2024-{m:02d}-15", amount="50") for m in range(1, 5)]
        self.assertEqual([(h.amount, h.occurrence_count) for h in detect_recurring_charges("owner", leap_parallel, {"acc-1"})],
                         [("107", 4), ("50", 4)])

        # Three parallel lanes on days 1, 11, 21 across leap Feb-Mar-Apr (raw gaps <= 11, but monthly 31-day span).
        three_lanes = [
            _entry(f"{day}-{m}", f"2024-{m:02d}-{day:02d}", amount=str(day + m))
            for day in (1, 11, 21) for m in (2, 3, 4)
        ]
        self.assertEqual([(h.amount, h.occurrence_count) for h in detect_recurring_charges("owner", three_lanes, {"acc-1"})],
                         [("15", 3), ("25", 3), ("5", 3)])

        # Three contracts where peeling a close fixed lane (day 10) uncovers two variable lanes (day 5 and day 20).
        three_mixed = (
            [_entry(f"a-{m}", f"2026-{m:02d}-05", amount=str(10 + m)) for m in range(1, 4)]
            + [_entry(f"b-{m}", f"2026-{m:02d}-10", amount="50") for m in range(1, 4)]
            + [_entry(f"c-{m}", f"2026-{m:02d}-20", amount=str(100 + m)) for m in range(1, 4)]
        )
        self.assertEqual([(h.amount, h.occurrence_count) for h in detect_recurring_charges("owner", three_mixed, {"acc-1"})],
                         [("103", 3), ("13", 3), ("50", 3)])

    def test_rejects_submonthly_rhythms_daily_noise_and_ambiguous_fallback_chains(self):
        # Biweekly 14-day traps (fixed, alternating amounts, variable amounts) and 3-month weekly trap.
        biweekly_dates = ("2026-01-10", "2026-01-24", "2026-02-07", "2026-02-21", "2026-03-07", "2026-03-21")
        biweekly_cases = [
            [_entry(f"bf{i}", d, amount="49.99") for i, d in enumerate(biweekly_dates)],
            [_entry(f"ba{i}", d, amount="10" if i % 2 == 0 else "20") for i, d in enumerate(biweekly_dates)],
            [_entry(f"bv{i}", d, amount=str(10 + i)) for i, d in enumerate(biweekly_dates)],
        ]
        weekly_dates = (
            "2026-02-07", "2026-02-14", "2026-02-21", "2026-02-28",
            "2026-03-07", "2026-03-14", "2026-03-21", "2026-03-28",
            "2026-04-04", "2026-04-11", "2026-04-18", "2026-04-25",
        )
        weekly_var = [_entry(f"wv{i}", d, amount=str(10 + i)) for i, d in enumerate(weekly_dates)]
        daily = (
            [_entry(f"d1-{d}", f"2026-01-{d:02d}", amount=str(10 + d)) for d in range(1, 32)]
            + [_entry(f"d2-{d}", f"2026-02-{d:02d}", amount=str(10 + d)) for d in range(1, 29)]
            + [_entry(f"d3-{d}", f"2026-03-{d:02d}", amount=str(10 + d)) for d in range(1, 32)]
        )
        # Stray duplicate inside one lane (Jan 10..Mar 10 + Feb 15 + Jan 20..Mar 20): lane with Feb 15 is < 3 items.
        stray_mixed = [
            _entry("s1", "2026-01-10", amount="11"), _entry("s2", "2026-02-10", amount="12"),
            _entry("s-extra", "2026-02-15", amount="13"), _entry("s3", "2026-03-10", amount="14"),
            _entry("p1", "2026-01-20", amount="101"), _entry("p2", "2026-02-20", amount="102"),
            _entry("p3", "2026-03-20", amount="103"),
        ]
        stray_isolated = [
            _entry("i0", "2026-04-01", amount="75"),
            _entry("i1", "2026-04-10", amount="11"), _entry("i2", "2026-05-10", amount="12"),
            _entry("i3", "2026-06-10", amount="13"),
            _entry("j1", "2026-04-20", amount="101"), _entry("j2", "2026-05-20", amount="102"),
            _entry("j3", "2026-06-20", amount="103"),
        ]
        for case in (*biweekly_cases, weekly_var, daily, stray_mixed, stray_isolated):
            with self.subTest(first=case[0].entry_reference):
                self.assertEqual(detect_recurring_charges("owner", case, {"acc-1"}), ())

        # Established fixed contract preserved alongside a 2-month new contract; stray leftover fails recovery.
        with_new_second = (
            [_entry(f"f1-{m}", f"2026-{m:02d}-10", amount="10") for m in range(1, 4)]
            + [_entry(f"f2-{m}", f"2026-{m:02d}-20", amount="20") for m in (2, 3)]
        )
        self.assertEqual([(h.amount, h.occurrence_count) for h in detect_recurring_charges("owner", with_new_second, {"acc-1"})],
                         [("10", 3)])

        with_stray_noise = (
            [_entry(f"n1-{m}", f"2026-{m:02d}-10", amount="93") for m in range(1, 3)]
            + [_entry(f"n2-{m}", f"2026-{m:02d}-10", amount="107") for m in range(3, 5)]
            + [_entry(f"n3-{m}", f"2026-{m:02d}-15", amount="50") for m in range(1, 5)]
            + [_entry("noise", "2026-03-25", amount="75")]
        )
        self.assertEqual([(h.amount, h.occurrence_count) for h in detect_recurring_charges("owner", with_stray_noise, {"acc-1"})],
                         [("50", 4)])

        # Ambiguous sequential merge candidates (1 ending lane could match 2 starting lanes, or 2 ending lanes match 1 starting).
        ambig_one_to_two = (
            [_entry(f"a-{m}", f"2026-{m:02d}-12", amount="93") for m in range(1, 4)]
            + [_entry(f"b-{m}", f"2026-{m:02d}-10", amount="107") for m in range(4, 7)]
            + [_entry(f"c-{m}", f"2026-{m:02d}-14", amount="120") for m in range(4, 7)]
        )
        self.assertEqual([(h.amount, h.occurrence_count) for h in detect_recurring_charges("owner", ambig_one_to_two, {"acc-1"})],
                         [("107", 3), ("120", 3), ("93", 3)])

        ambig_two_to_one = (
            [_entry(f"x-{m}", f"2026-{m:02d}-10", amount="80") for m in range(1, 4)]
            + [_entry(f"y-{m}", f"2026-{m:02d}-14", amount="93") for m in range(1, 4)]
            + [_entry(f"z-{m}", f"2026-{m:02d}-12", amount="107") for m in range(4, 7)]
        )
        self.assertEqual([(h.amount, h.occurrence_count) for h in detect_recurring_charges("owner", ambig_two_to_one, {"acc-1"})],
                         [("107", 3), ("80", 3), ("93", 3)])

    def test_separates_multi_account_alternating_and_parallel_same_merchant_lanes(self):
        # Report (2): alternating observed months across two accounts must never merge into a monthly cycle.
        for amounts in (
            ("93", "93", "107", "107", "107", "107"),
            ("107", "107", "107", "107", "107", "107"),
        ):
            with self.subTest(amounts=amounts):
                alternating = [
                    _entry(f"alt-{month}", f"2026-{month:02d}-10",
                           account_id="acc-1" if month % 2 == 1 else "acc-2", amount=amount)
                    for month, amount in enumerate(amounts, 1)
                ]
                self.assertEqual(detect_recurring_charges("owner", alternating, {"acc-1", "acc-2"}), ())

        # Two separate accounts both monthly with the same merchant stay separate even on the same day/amount.
        separate_accounts = (
            [_entry(f"a1-{m}", f"2026-{m:02d}-10", account_id="acc-1", amount="93" if m <= 3 else "107")
             for m in range(1, 7)]
            + [_entry(f"a2-{m}", f"2026-{m:02d}-10", account_id="acc-2", amount="50") for m in range(1, 7)]
            + [_entry(f"a3-{m}", f"2026-{m:02d}-10", account_id="acc-3", amount="107") for m in range(1, 7)]
        )
        hints = detect_recurring_charges("owner", separate_accounts, {"acc-1", "acc-2", "acc-3"})
        self.assertEqual([(h.account_ids, h.amount, h.occurrence_count) for h in hints], [
            (("acc-1",), "107", 6),
            (("acc-3",), "107", 6),
            (("acc-2",), "50", 6),
        ])

    def test_separates_currencies_exact_large_small_amounts_and_label_sources(self):
        large = "123456789012345678901234567890.00000001"
        entries = [
            # PLN counterparty
            _entry("p1", "2026-01-05", amount=large, currency="PLN", counterparty_name="Cafe\u0301 Cloud"),
            _entry("p2", "2026-02-05", amount=large + "00", currency="PLN", counterparty_name="Caf\u00e9 Cloud"),
            _entry("p3", "2026-03-05", amount=large, currency="PLN", counterparty_name="CAF\u00c9 CLOUD"),
            # Same merchant in EUR with only 2 occurrences -> must NOT merge with PLN
            _entry("e1", "2026-01-05", amount=large, currency="EUR", counterparty_name="Caf\u00e9 Cloud"),
            _entry("e2", "2026-02-05", amount=large, currency="EUR", counterparty_name="Caf\u00e9 Cloud"),
            # Description fallback with control chars/newlines kept separate from counterparty_name
            _entry("d1", "2026-01-05", amount="12", currency="EUR", counterparty_name=None,
                   description="Line 1\nLine 2\x00"),
            _entry("d2", "2026-02-05", amount="12.00", currency="EUR", counterparty_name="   ",
                   description="  line 1  line 2 "),
            _entry("d3", "2026-03-05", amount="012.0", currency="EUR", counterparty_name=None,
                   description="LINE 1\r\nLINE 2"),
            # Only 2 description entries matching counterparty name text -> separate label_source, not merged
            _entry("s1", "2026-04-05", amount="12", currency="EUR", counterparty_name="Line 1 Line 2"),
            _entry("s2", "2026-05-05", amount="12", currency="EUR", counterparty_name="Line 1 Line 2"),
        ]
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual(len(hints), 2)
        self.assertEqual((hints[0].currency, hints[0].label_source, hints[0].amount, hints[0].label),
                         ("EUR", "description", "12", "LINE 1 LINE 2"))
        self.assertEqual((hints[1].currency, hints[1].label_source, hints[1].amount, hints[1].label),
                         ("PLN", "counterparty_name", large, "CAF\u00c9 CLOUD"))

    def test_tracks_multiple_selected_accounts_and_ignores_non_expense_zero_ineligible_and_unlabelled(self):
        entries = [
            # Independent valid recurring series on acc-1 and acc-2; 2 occurrences on acc-2 do not merge with acc-1
            _entry("ok1", "2026-01-12", account_id="acc-1"),
            _entry("ok2", "2026-02-12", account_id="acc-1"),
            _entry("ok3", "2026-03-12", account_id="acc-1"),
            _entry("other1", "2026-01-20", account_id="acc-2", amount="25"),
            _entry("other2", "2026-02-20", account_id="acc-2", amount="25"),
            _entry("other3", "2026-03-20", account_id="acc-2", amount="25"),
            # Two extra entries with the same merchant on acc-3 must not merge into acc-1 or acc-2
            _entry("non-monthly-1", "2026-01-15", account_id="acc-3"),
            _entry("non-monthly-2", "2026-02-15", account_id="acc-3"),
            # Excluded, transfer, credit/refund/income, zero amount, ineligible, empty labels -> all ignored
            _entry("ex1", "2026-01-12", effective_kind="excluded", counterparty_name="Excluded"),
            _entry("ex2", "2026-02-12", effective_kind="excluded", counterparty_name="Excluded"),
            _entry("ex3", "2026-03-12", effective_kind="excluded", counterparty_name="Excluded"),
            _entry("tr1", "2026-01-12", effective_kind="transfer", counterparty_name="Own Transfer"),
            _entry("tr2", "2026-02-12", effective_kind="transfer", counterparty_name="Own Transfer"),
            _entry("tr3", "2026-03-12", effective_kind="transfer", counterparty_name="Own Transfer"),
            _entry("cr1", "2026-01-12", direction="CRDT", effective_kind="income", counterparty_name="Salary"),
            _entry("cr2", "2026-02-12", direction="CRDT", effective_kind="income", counterparty_name="Salary"),
            _entry("cr3", "2026-03-12", direction="CRDT", effective_kind="income", counterparty_name="Salary"),
            _entry("z1", "2026-01-12", amount="0.00", counterparty_name="Zero"),
            _entry("z2", "2026-02-12", amount="0", counterparty_name="Zero"),
            _entry("z3", "2026-03-12", amount="0.0", counterparty_name="Zero"),
            _entry("in1", "2026-01-12", eligible=False, counterparty_name="Pending"),
            _entry("in2", "2026-02-12", eligible=False, counterparty_name="Pending"),
            _entry("in3", "2026-03-12", eligible=False, counterparty_name="Pending"),
            _entry("nl1", "2026-01-12", counterparty_name=None, description="   \x00\n "),
            _entry("nl2", "2026-02-12", counterparty_name="", description=""),
            _entry("nl3", "2026-03-12", counterparty_name=None, description=""),
            # Opaque entry reference with control char is accepted cleanly
            _entry("ref\x00opaque", "2026-04-12", account_id="acc-1"),
        ]
        hints = detect_recurring_charges("owner", entries, frozenset({"acc-1", "acc-2", "acc-3"}))
        self.assertEqual(len(hints), 2)
        self.assertEqual([(h.account_ids, h.amount, h.occurrence_count) for h in hints],
                         [(("acc-2",), "25", 3), (("acc-1",), "49.99", 4)])
        self.assertEqual(hints[1].evidence[-1].entry_reference, "ref\x00opaque")

    def test_rejects_same_day_duplicate_skipped_month_and_two_charges_in_one_month(self):
        same_day_duplicate = [
            _entry("d1", "2026-01-15"),
            _entry("d2a", "2026-02-15"),
            _entry("d2b", "2026-02-15"),
            _entry("d3", "2026-03-15"),
        ]
        skipped_month = [
            _entry("s1", "2026-01-15"),
            _entry("s2", "2026-02-15"),
            _entry("s3", "2026-04-15"),
        ]
        two_in_one_month = [
            _entry("t1", "2026-01-15"),
            _entry("t2", "2026-01-25"),
            _entry("t3", "2026-02-15"),
            _entry("t4", "2026-03-15"),
        ]
        for case in (same_day_duplicate, skipped_month, two_in_one_month):
            self.assertEqual(detect_recurring_charges("owner", case, {"acc-1"}), ())

    def test_output_is_invariant_across_input_permutations(self):
        base = [
            _entry("a1", "2026-01-10", account_id="acc-1", amount="29.99", counterparty_name="Alpha Sub"),
            _entry("a2", "2026-02-10", account_id="acc-1", amount="29.990", counterparty_name="alpha sub"),
            _entry("a3", "2026-03-10", account_id="acc-1", amount="029.99", counterparty_name="ALPHA SUB"),
            _entry("a4", "2026-01-10", account_id="acc-2", amount="29.99", counterparty_name="Alpha Sub"),
            _entry("a5", "2026-02-10", account_id="acc-2", amount="29.990", counterparty_name="alpha sub"),
            _entry("a6", "2026-03-10", account_id="acc-2", amount="029.99", counterparty_name="ALPHA SUB"),
            _entry("b1", "2026-01-20", account_id="acc-2", amount="12", currency="EUR", counterparty_name=None, description="Beta Plan"),
            _entry("b2", "2026-02-20", account_id="acc-2", amount="12.00", currency="EUR", counterparty_name=None, description="beta plan"),
            _entry("b3", "2026-03-20", account_id="acc-2", amount="12.0", currency="EUR", counterparty_name=None, description="BETA PLAN"),
        ]
        expected = detect_recurring_charges("owner", base, {"acc-1", "acc-2"})
        self.assertEqual(len(expected), 3)
        rng = random.Random(20261121)
        for _ in range(25):
            shuffled = list(base)
            rng.shuffle(shuffled)
            self.assertEqual(detect_recurring_charges("owner", shuffled, {"acc-1", "acc-2"}), expected)

    def test_enforces_entry_limit_without_partial_results(self):
        entries = [_entry(f"r{i}", "2026-01-15") for i in range(4)]
        with self.assertRaises(RecurringLimitError) as raised:
            detect_recurring_charges("owner", entries, {"acc-1"}, max_entries=3)
        self.assertEqual(str(raised.exception), "Recurring charge detection limit exceeded")

        # Exact default MAX_ENTRIES (100,000) succeeds; MAX_ENTRIES + 1 raises RecurringLimitError.
        fp = _fp("limit")
        def make(count):
            return (
                RecurringEntry("owner", "acc-1", f"k{i}", "1", "PLN", "DBIT", "expense",
                               "2026-01-15", fp, eligible=False)
                for i in range(count)
            )

        self.assertEqual(detect_recurring_charges("owner", make(MAX_ENTRIES), {"acc-1"}), ())
        with self.assertRaises(RecurringLimitError):
            detect_recurring_charges("owner", make(MAX_ENTRIES + 1), {"acc-1"})

    def test_validation_rejects_malformed_and_out_of_scope_inputs_without_echoing_secrets(self):
        secret_account = "SECRET-ACCOUNT-ID-999"
        secret_ref = "SECRET-ENTRY-REF-999"
        secret_fp = _fp("secret-fingerprint-seed")
        secret_merchant = "SECRET-MERCHANT-999"
        secret_description = "SECRET-DESCRIPTION-999"
        secret_amount = "777777.88"
        valid = _entry(secret_ref, "2026-01-15", account_id=secret_account, amount=secret_amount,
                       counterparty_name=secret_merchant, description=secret_description, fingerprint=secret_fp)
        occurrence = RecurringOccurrence(secret_account, secret_ref, "2026-01-15", secret_fp)
        hint = detect_recurring_charges(
            "owner",
            [
                _entry(f"{secret_ref}-{i}", f"2026-0{i}-15", account_id=secret_account, amount=secret_amount,
                       counterparty_name=secret_merchant, description=secret_description, fingerprint=secret_fp)
                for i in (1, 2, 3)
            ],
            {secret_account},
        )[0]
        # repr=False prevents leaking accounts, references, fingerprints, amounts or text in logs/tracebacks
        for obj in (valid, occurrence, hint):
            rendered = repr(obj)
            for secret in (secret_account, secret_ref, secret_fp, secret_merchant, secret_description, secret_amount):
                self.assertNotIn(secret, rendered)

        bad_calls = [
            lambda: detect_recurring_charges("", [], {"acc-1"}),
            lambda: detect_recurring_charges("bad\x00owner", [], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [], ["acc-1"]),
            lambda: detect_recurring_charges("owner", [], {""}),
            lambda: detect_recurring_charges("owner", [], {"acc-1"}, max_entries=True),
            lambda: detect_recurring_charges("owner", [], {"acc-1"}, max_entries=-1),
            lambda: detect_recurring_charges("owner", "not-entries", {"acc-1"}),
            lambda: detect_recurring_charges("owner", b"bytes", {"acc-1"}),
            lambda: detect_recurring_charges("owner", {}, {"acc-1"}),
            lambda: detect_recurring_charges("owner", ["not-a-dataclass"], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", owner="other")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("", "2026-01-15")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("x" * (MAX_TEXT + 1), "2026-01-15")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [valid, valid], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", eligible="yes")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", account_id="unselected")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", direction="BOTH")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", effective_kind="bogus")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", currency="pln")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", fingerprint="short")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", amount="-10")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", amount="1e5")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", amount="1" * 81)], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-13-01")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "bad-date")], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", counterparty_name=123)], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", counterparty_name="x" * (MAX_TEXT + 1))], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", counterparty_name=None, description=123)], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", counterparty_name="Valid", description=123)], {"acc-1"}),
            lambda: detect_recurring_charges("owner", [_entry("r1", "2026-01-15", counterparty_name=None, description="x" * (MAX_DESCRIPTION + 1))], {"acc-1"}),
        ]
        for index, call in enumerate(bad_calls):
            with self.subTest(index=index), self.assertRaises(RecurringInputError) as raised:
                call()
            self.assertEqual(str(raised.exception), "Invalid recurring charge input")
            self.assertNotIn(secret_merchant, str(raised.exception))
            self.assertNotIn(secret_amount, str(raised.exception))

        # Direct internal _key guard coverage for non-tuple key
        from hestia.budget.recurring import _key
        with self.assertRaises(RecurringInputError):
            _key(("only-one",))

    def test_variable_monthly_utility_series_and_frequent_retail_rejection(self):
        utility = [
            _entry("u1", "2026-07-12", amount="412.50", counterparty_name="GridPower Utility",
                   description="Invoice 2026/07/001"),
            _entry("u2", "2026-08-14", amount="478.90", counterparty_name="GridPower Utility",
                   description="Invoice 2026/08/002"),
            _entry("u3", "2026-09-12", amount="395.20", counterparty_name="GridPower Utility",
                   description="Invoice 2026/09/003"),
            _entry("u4", "2026-10-13", amount="449.10", counterparty_name="GridPower Utility",
                   description="Invoice 2026/10/004"),
        ]
        hints = detect_recurring_charges("owner", utility, {"acc-1"})
        self.assertEqual(len(hints), 1)
        self.assertEqual((hints[0].label, hints[0].label_source, hints[0].amount,
                          hints[0].occurrence_count, hints[0].distinct_months),
                         ("GridPower Utility", "counterparty_name", "449.1", 4, 4))
        self.assertLessEqual(hints[0].max_gap_days - hints[0].min_gap_days, 7)

        retail_clusters = (
            [
                _entry("r1", "2026-07-04", amount="82.10", counterparty_name="Northside Market"),
                _entry("r2", "2026-07-18", amount="45.30", counterparty_name="Northside Market"),
                _entry("r3", "2026-08-03", amount="91.20", counterparty_name="Northside Market"),
                _entry("r4", "2026-09-04", amount="77.40", counterparty_name="Northside Market"),
            ],
            [
                _entry("w1", "2026-07-02", amount="61.00", counterparty_name="Northside Market"),
                _entry("w2", "2026-07-09", amount="74.50", counterparty_name="Northside Market"),
                _entry("w3", "2026-07-17", amount="53.20", counterparty_name="Northside Market"),
                _entry("w4", "2026-07-25", amount="88.40", counterparty_name="Northside Market"),
                _entry("w5", "2026-08-03", amount="69.10", counterparty_name="Northside Market"),
                _entry("w6", "2026-08-12", amount="92.00", counterparty_name="Northside Market"),
                _entry("w7", "2026-08-21", amount="58.70", counterparty_name="Northside Market"),
                _entry("w8", "2026-09-01", amount="81.30", counterparty_name="Northside Market"),
            ],
        )
        for cluster in retail_clusters:
            with self.subTest(size=len(cluster)):
                self.assertEqual(detect_recurring_charges("owner", cluster, {"acc-1"}), ())

    def test_variable_instalment_keeps_its_lane_when_insurance_embeds_its_account_digits(self):
        acct_a, acct_b, acct_c, entries = _loan_series_entries()
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        instalment_c = next(hint for hint in hints
                            if all(2270 <= Fraction(amount) <= 2291 for amount in hint.observed_amounts))
        insurance = next(hint for hint in hints
                         if hint.observed_amounts and all(Fraction(amount) < 200
                                                          for amount in hint.observed_amounts))
        self.assertEqual(instalment_c.occurrence_count, 7)
        self.assertEqual(instalment_c.amount, "2274.71")
        self.assertEqual(instalment_c.label_source, "description")
        self.assertIn(acct_c, instalment_c.label)
        self.assertNotEqual(instalment_c.label, insurance.label)
        self.assertNotEqual(instalment_c.evidence, insurance.evidence)
        self.assertTrue(any(acct_a in hint.label for hint in hints))
        self.assertTrue(any(acct_b in hint.label for hint in hints))

    def test_cadence_regime_change_keeps_the_recent_monthly_instalment_run(self):
        account, title, entries, recent_amounts = _regime_instalment_entries()
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        recent = next(hint for hint in hints if hint.last_date == "2026-12-05")
        self.assertEqual(recent.label_source, "description")
        self.assertIn(account, recent.label)
        self.assertEqual(recent.label, " ".join(title.split()))
        self.assertEqual((recent.occurrence_count, recent.distinct_months, recent.first_date, recent.amount),
                         (7, 7, "2026-06-05", recent_amounts[-1]))
        self.assertEqual([item.date for item in recent.evidence],
                         [f"2026-{month:02d}-05" for month in range(6, 13)])
        self.assertNotIn("refund", [item.entry_reference for hint in hints for item in hint.evidence])
        self.assertEqual([hint.last_date for hint in hints], ["2026-12-05"])
        self.assertIn("2026-02-15", [item.date for item in recent.match_evidence])
        self.assertNotIn("2026-02-15", [item.date for item in recent.evidence])
        self.assertNotIn("2026-03-25", [item.date for item in recent.match_evidence])
        self.assertNotIn("2026-04-15", [item.date for item in recent.match_evidence])
        self.assertNotIn("2026-05-15", [item.date for item in recent.match_evidence])
        shuffled = list(entries)
        random.Random(20261208).shuffle(shuffled)
        self.assertEqual(detect_recurring_charges("owner", shuffled, {"acc-1"}), hints)

    def test_intervening_parallel_lane_keeps_two_title_change_chains_separate(self):
        entries = []
        for month in range(1, 4):
            entries.append(_entry(f"orig-{month}", f"2026-{month:02d}-10", amount="100",
                                  counterparty_name=None, description="Original POL-123456"))
        for month in range(4, 7):
            entries.append(_entry(f"renew-{month}", f"2026-{month:02d}-10", amount="105",
                                  counterparty_name=None, description="Renewal POL-123456"))
            entries.append(_entry(f"parallel-{month}", f"2026-{month:02d}-20", amount="200",
                                  counterparty_name=None, description="Renewal POL-123456"))
        for month in range(7, 10):
            entries.append(_entry(f"follow-{month}", f"2026-{month:02d}-10", amount="106",
                                  counterparty_name=None, description="Following POL-123456"))
        for month in range(10, 13):
            entries.append(_entry(f"next-{month}", f"2026-{month:02d}-10", amount="108",
                                  counterparty_name=None, description="Next term POL-123456"))
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertCountEqual(
            [(hint.amount, hint.occurrence_count, hint.last_date) for hint in hints],
            [("105", 6, "2026-06-10"), ("200", 3, "2026-06-20"), ("108", 6, "2026-12-10")],
        )
        shuffled = list(entries)
        random.Random(20261208).shuffle(shuffled)
        self.assertEqual(detect_recurring_charges("owner", shuffled, {"acc-1"}), hints)

    def test_regime_recovery_does_not_split_a_cadence_compatible_title_change_in_another_group(self):
        rename_old = [
            _entry(f"rename-old-{month}", f"2024-{month:02d}-10", amount="100",
                   counterparty_name=None, description="Rata kredytu POL-123456 REF-876543")
            for month in (10, 11, 12)
        ]
        rename_new = [
            _entry(f"rename-new-{month}", f"2025-{month:02d}-10", amount="105",
                   counterparty_name=None, description="Spłata pożyczki POL-123456")
            for month in (1, 2, 3)
        ]
        master = detect_recurring_charges("owner", rename_old + rename_new, {"acc-1"})
        self.assertEqual([(hint.label, hint.occurrence_count, hint.first_date, hint.last_date) for hint in master],
                         [("Spłata pożyczki POL-123456", 6, "2024-10-10", "2025-03-10")])

        _account, title, instalment, _recent = _regime_instalment_entries()
        recovered_title = f"{title} POL-123456 REF-876543"
        recovered = [
            _entry(item.entry_reference, item.date, amount=item.amount, direction=item.direction,
                   effective_kind=item.effective_kind, counterparty_name=None, description=recovered_title)
            for item in instalment
        ]
        hints = detect_recurring_charges("owner", rename_old + rename_new + recovered, {"acc-1"})
        rename = next(hint for hint in hints if hint.last_date == "2025-03-10")
        self.assertEqual((rename.label, rename.occurrence_count, rename.first_date, rename.amount),
                         ("Spłata pożyczki POL-123456", 6, "2024-10-10", "105"))
        recent = next(hint for hint in hints if hint.last_date == "2026-12-05")
        self.assertEqual((recent.occurrence_count, recent.first_date), (7, "2026-06-05"))
        self.assertIn("2026-02-15", [item.date for item in recent.match_evidence])
        self.assertNotIn("2026-03-25", [item.date for item in recent.match_evidence])
        self.assertEqual(len(hints), 2)
        shuffled = list(rename_old + rename_new + recovered)
        random.Random(20261208).shuffle(shuffled)
        self.assertEqual(detect_recurring_charges("owner", shuffled, {"acc-1"}), hints)

    def test_isolated_debit_is_not_regime_match_evidence(self):
        _account, title, entries, _recent = _regime_instalment_entries()
        isolated = _entry("isolated-mar", "2026-03-05", amount="2250.00",
                          counterparty_name=None, description=title)
        hints = detect_recurring_charges("owner", entries + [isolated], {"acc-1"})
        (hint,) = hints
        self.assertEqual([item.date for item in hint.evidence],
                         [f"2026-{month:02d}-05" for month in range(6, 13)])
        self.assertIn("2026-02-15", [item.date for item in hint.match_evidence])
        self.assertNotIn("isolated-mar", [item.entry_reference for item in hint.match_evidence])
        self.assertNotIn("isolated-mar", [item.entry_reference for item in hint.evidence])

    def test_older_run_of_a_different_loan_is_not_match_evidence_for_the_current_loan(self):
        current, entries, recent_amounts = _shared_creditor_two_loan_regime()
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        (hint,) = hints
        self.assertEqual(hint.label, current)
        self.assertEqual((hint.occurrence_count, hint.amount), (7, recent_amounts[-1]))
        self.assertEqual([item.date for item in hint.evidence],
                         [f"2026-{month:02d}-05" for month in range(6, 13)])
        self.assertEqual(hint.match_evidence, ())

    def test_february_debit_naming_the_other_loan_is_not_match_evidence(self):
        current = "RATA KREDYTU NR TESTLN0001"
        entries, recent_amounts = _omitted_reference_regime(
            current_label=current, latest_description=current, older_description="RATA KREDYTU",
            february_description="RATA KREDYTU NR TESTLN0002",
        )
        (hint,) = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual((hint.label, hint.occurrence_count, hint.amount), (current, 7, recent_amounts[-1]))
        self.assertNotIn("2026-02-15", [item.date for item in hint.match_evidence])
        self.assertNotIn("old-2026-02", [item.entry_reference for item in hint.match_evidence])

    def test_february_debit_naming_the_other_loan_account_is_not_match_evidence(self):
        current = _rata("11112222333344445555666677")
        entries, _recent = _omitted_reference_regime(
            current_label=current, latest_description=current, older_description="RATA KREDYTU",
            february_description=_rata("22223333444455556666777788"),
        )
        (hint,) = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertNotIn("2026-02-15", [item.date for item in hint.match_evidence])
        self.assertNotIn("old-2026-02", [item.entry_reference for item in hint.match_evidence])

    def test_historical_debit_without_a_remittance_reference_is_not_match_evidence(self):
        current = "RATA KREDYTU NR TESTLN0001"
        entries, _recent = _omitted_reference_regime(
            current_label=current, latest_description=current, older_description="RATA KREDYTU",
            february_description="RATA KREDYTU",
        )
        (hint,) = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual(hint.match_evidence, ())
        self.assertNotIn("2026-02-15", [item.date for item in hint.match_evidence])

    def test_february_debit_naming_only_a_shared_account_suffix_is_not_match_evidence(self):
        account = "11112222333344445555666677"
        current = _rata(account)
        entries, _recent = _omitted_reference_regime(
            current_label=current, latest_description=current, older_description=current,
            february_description=f"RATA KREDYTU NR {account[-10:]}",
        )
        (hint,) = detect_recurring_charges("owner", entries, {"acc-1"})
        dates = [item.date for item in hint.match_evidence]
        self.assertNotIn("2026-02-15", dates)
        self.assertIn("2026-01-15", dates)

    def test_recovered_regime_never_bridges_to_another_title(self):
        hints, recovered, rename = _recovered_regime_with_renamed_other_loan()
        self.assertEqual(len(hints), 2)
        regime, renamed = sorted(hints, key=lambda hint: hint.first_date)
        self.assertEqual([item.date for item in renamed.evidence], ["2027-01-05", "2027-02-05", "2027-03-05"])
        self.assertEqual(renamed.match_evidence, ())
        self.assertEqual([item.date for item in regime.evidence], [f"2026-{month:02d}-05" for month in range(6, 13)])
        shuffled = list(recovered + rename)
        random.Random(20261208).shuffle(shuffled)
        self.assertEqual(detect_recurring_charges("owner", shuffled, {"acc-1"}), hints)

    def test_recovered_regime_does_not_block_a_bridge_between_other_runs(self):
        _hints, recovered, rename = _recovered_regime_with_renamed_other_loan()
        retitle = [
            _entry(f"retitle-{month}", f"2027-{month:02d}-05", amount="2254.62", counterparty_name=None,
                   description="Rata pożyczki POL-123456 NR 22223333444455556666777788")
            for month in (4, 5, 6)
        ]
        hints = detect_recurring_charges("owner", recovered + rename + retitle, {"acc-1"})
        regime, bridged = sorted(hints, key=lambda hint: hint.first_date)
        self.assertEqual((regime.first_date, regime.last_date), ("2026-06-05", "2026-12-05"))
        self.assertEqual((bridged.occurrence_count, bridged.first_date, bridged.last_date),
                         (6, "2027-01-05", "2027-06-05"))
        self.assertEqual(bridged.match_evidence, ())

    def test_distinct_contract_references_keep_overlapping_amount_bands_separate(self):
        entries = []
        for policy, amounts in (
            ("POL-111111", ("100.10", "105.20", "98.30")),
            ("POL-222222", ("1200.10", "1250.20", "1180.30")),
            ("POL-333333", ("1300.10", "1280.20", "1320.30")),
        ):
            for month, amount in enumerate(amounts, 1):
                entries.append(_entry(f"{policy}-{month}", f"2026-{month:02d}-10", amount=amount,
                                      counterparty_name="Synthetic Insurer", description=f"Policy {policy}"))
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual([(hint.amount, hint.occurrence_count, hint.label_source) for hint in hints],
                         [("1180.3", 3, "counterparty_name"), ("1320.3", 3, "counterparty_name"),
                          ("98.3", 3, "counterparty_name")])
        self.assertEqual(detect_recurring_charges("owner", reversed(entries), {"acc-1"}), hints)

    def test_seasonal_tenfold_utility_drop_stays_one_history(self):
        entries = [
            _entry(f"winter-{month}", f"2025-{month:02d}-10", amount="450", counterparty_name="GridPower Utility")
            for month in (10, 11, 12)
        ] + [
            _entry(f"summer-{month}", f"2026-{month:02d}-10", amount="40", counterparty_name="GridPower Utility")
            for month in (1, 2, 3)
        ]
        (hint,) = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual((hint.label, hint.amount, hint.occurrence_count, hint.first_date, hint.last_date),
                         ("GridPower Utility", "40", 6, "2025-10-10", "2026-03-10"))

    def test_reference_still_bridges_a_loan_title_rename(self):
        for new_label in ("Spłata pożyczki POL-123456", "Odnowienie kredytu POL-123456"):
            with self.subTest(new_label=new_label):
                old = _premium_run(range(1, 4), "Rata kredytu POL-123456", amount="100")
                new = _premium_run(range(4, 7), new_label, amount="105")
                (hint,) = detect_recurring_charges("owner", old + new, {"acc-1"})
                self.assertEqual((hint.label, hint.amount, hint.occurrence_count, hint.last_date),
                                 (new_label, "105", 6, "2026-06-10"))

    def test_single_late_payment_does_not_permanently_suppress_resumed_monthly_series(self):
        # Regression test for #767 finding 1: one payment delayed by 10 days splits the cluster,
        # and the 21-day gap to the next on-time payment must not hide the resumed monthly run forever.
        dates = ("2026-07-10", "2026-08-10", "2026-09-10", "2026-10-20",
                 "2026-11-10", "2026-12-10", "2027-01-10", "2027-02-10")
        entries = [_entry(f"bill-{day}", day, amount="2500", counterparty_name="Synthetic Bill") for day in dates]
        hints = detect_recurring_charges("owner", entries, {"acc-1"})
        self.assertEqual(
            [(hint.first_date, hint.last_date, hint.occurrence_count) for hint in hints],
            [("2026-07-10", "2026-09-10", 3), ("2026-11-10", "2027-02-10", 4)],
        )
        shuffled = list(entries)
        random.Random(20270102).shuffle(shuffled)
        self.assertEqual(detect_recurring_charges("owner", shuffled, {"acc-1"}), hints)
        # Before the third resumed on-time payment, the second cluster is not yet a monthly run.
        early = detect_recurring_charges("owner", entries[:6], {"acc-1"})
        self.assertEqual([(hint.first_date, hint.last_date, hint.occurrence_count) for hint in early],
                         [("2026-07-10", "2026-09-10", 3)])
        # A recovered resumed run stays non-bridgeable and never merges into a following title with the same reference.
        late_ref = [
            _entry(f"ref-{day}", day, amount="2500", counterparty_name=None,
                   description="Synthetic Bill POL-999111")
            for day in dates
        ]
        next_title = [
            _entry(f"next-{month}", f"2027-0{month}-10", amount="2500", counterparty_name=None,
                   description="Renamed Bill POL-999111")
            for month in (3, 4, 5)
        ]
        ref_hints = detect_recurring_charges("owner", late_ref + next_title, {"acc-1"})
        self.assertEqual(
            [(hint.label, hint.first_date, hint.last_date, hint.occurrence_count) for hint in ref_hints],
            [("Renamed Bill POL-999111", "2027-03-10", "2027-05-10", 3),
             ("Synthetic Bill POL-999111", "2026-07-10", "2026-09-10", 3),
             ("Synthetic Bill POL-999111", "2026-11-10", "2027-02-10", 4)],
        )


if __name__ == "__main__":
    unittest.main()
