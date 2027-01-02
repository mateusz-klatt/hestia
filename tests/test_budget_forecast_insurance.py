"""Synthetic loan and insurance pairing in the owner forecast."""

from dataclasses import replace
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from hestia.budget import forecast
from hestia.budget.loan_references import MAX_MATCH_REFERENCES
from hestia.budget.recurring import RecurringOccurrence
from tests.test_budget_forecast import _forecast, _hint, _match_reference, _schedule, _stamp


class ForecastLoanInsuranceTests(unittest.TestCase):
    def test_unpaired_insurance_schedule_infers_a_single_instalment(self):
        schedule = _schedule("loan", label="Rata + ubezpieczenie", amount="2000")
        installment = _hint("RATA KREDYTU", amount="1960")
        late_insurance = _hint("SKŁADKA BEZP KREDYT", amount="40", last_date="2026-10-28")
        for hints, total in (([installment], "2000"), ([installment, late_insurance], "2040")):
            with self.subTest(total=total):
                result = _forecast(schedules=[schedule], hints=hints, months=1)
                self.assertEqual(result["totals"][0]["total"], total)
                (match,) = result["deduplications"]
                self.assertEqual((match["recurring_label"], match["match_type"], match["amount_delta"]),
                                 ("RATA KREDYTU", "inferred", "-40"))

    def test_standalone_insurance_matches_a_schedule_by_exact_amount(self):
        schedule = _schedule("policy", label="Polisa na życie", amount="150")
        insurance = _hint("SKLADKA POLISA", amount="150")
        result = _forecast(schedules=[schedule], hints=[insurance], months=1)
        self.assertEqual(result["totals"][0]["total"], "150")
        (match,) = result["deduplications"]
        self.assertEqual((match["schedule_id"], match["recurring_label"]), ("policy", "SKLADKA POLISA"))
        self.assertNotIn("match_type", match)

    def test_non_insurance_installment_outside_legacy_tolerance_stays_visible(self):
        schedule = _schedule("loan", label="Rata kredytu")
        installment = _hint("RATA KREDYTU NR 91000001", amount="111")
        result = _forecast(schedules=[schedule], hints=[installment], months=1)
        self.assertEqual(result["deduplications"], [])
        self.assertEqual([item["source"] for item in result["months"][0]["items"]], ["mortgage", "recurring"])

    def test_pair_amount_window_is_five_percent(self):
        schedule = _schedule("loan", label="Rata + ubezpieczenie")
        installment = _hint("RATA KREDYTU NR 91000001", amount="80")
        for premium, absorbed in (("15", 2), ("14.99", 0), ("25", 2), ("25.01", 0)):
            with self.subTest(premium=premium):
                insurance = _hint("SKŁADKA BEZP KREDYT 92000001", amount=premium)
                result = _forecast(schedules=[schedule], hints=[installment, insurance], months=1)
                self.assertEqual(result["summary"]["deduped_recurring_count"], absorbed)
                self.assertEqual(len(result["months"][0]["items"]), 3 - absorbed)

    def test_pair_requires_loan_insurance_same_account_currency_and_cadence(self):
        schedule = _schedule("loan", label="Rata + ubezpieczenie")
        installment = _hint("RATA KREDYTU NR 91000001", amount="80")
        insurance = _hint("SKŁADKA BEZP KREDYT 92000001", amount="20")
        for unrelated in (
            _hint("SKŁADKA UBEZPIECZENIE DOMU 92000001", amount="20"),
            _hint("SKŁADKA OC SAMOCHODU 92000001", amount="20"),
            replace(insurance, account_ids=("other",)),
            replace(insurance, currency="EUR"),
            replace(insurance, cadence="yearly"),
            replace(insurance, last_date="2026-10-25"),
        ):
            with self.subTest(insurance=unrelated.label, account=unrelated.account_ids,
                              currency=unrelated.currency, cadence=unrelated.cadence, date=unrelated.last_date):
                result = _forecast(schedules=[schedule], hints=[installment, unrelated], months=1)
                self.assertEqual(result["deduplications"], [])
                self.assertEqual(len(result["months"][0]["items"]), 3)

    def test_components_must_be_close_to_each_other_as_well_as_the_due_date(self):
        schedule = _schedule("loan", label="Rata + ubezpieczenie", start_date="2026-09-01")
        installment = _hint("RATA KREDYTU NR 91000001", amount="80", last_date="2026-10-10")
        insurance = _hint("SKŁADKA BEZP KREDYT 92000001", amount="20", last_date="2026-10-20")
        cases = (
            (installment, insurance),
            (replace(installment, last_date="2026-09-15"), insurance),
            (replace(installment, last_date="2026-10-15", account_ids=("source", "other")),
             replace(insurance, last_date="2026-10-15", account_ids=("source", "other"))),
        )
        for debit, premium in cases:
            with self.subTest(debit_date=debit.last_date, premium_date=premium.last_date, accounts=debit.account_ids):
                result = _forecast(schedules=[schedule], hints=[debit, premium], months=1,
                                   account_timestamps={"source": (None, None), "other": (None, None)})
                self.assertEqual(result["deduplications"], [])
                self.assertEqual(len(result["months"][0]["items"]), 3)

    def test_tied_pairs_with_different_premiums_stay_visible(self):
        schedule = _schedule("loan", label="Rata + ubezpieczenie")
        installment = _hint("RATA KREDYTU NR 91000001", amount="90")
        insurance = _hint("SKŁADKA BEZP KREDYT 92000001", amount="9")
        competing_insurance = _hint("SKŁADKA BEZP KREDYT 92000002", amount="11")
        weaker_insurance = _hint("SKŁADKA BEZP KREDYT 92000003", amount="14")
        hints = [installment, insurance, competing_insurance, weaker_insurance]
        result = _forecast(schedules=[schedule], hints=hints, months=1)
        self.assertEqual(result["deduplications"], [])
        self.assertEqual(result["totals"][0]["total"], "224")
        self.assertEqual(result, _forecast(schedules=[schedule], hints=hints[::-1], months=1))

    def test_equivalent_premiums_and_tranches_use_distinct_series_in_key_order(self):
        for second_amount in (2000, 2100):
            with self.subTest(second_amount=second_amount):
                amounts = (2000, second_amount)
                schedules = [_schedule(f"loan-{index}", label="Rata + ubezpieczenie", amount=str(amount))
                             for index, amount in enumerate(amounts)]
                hints = [_hint(f"RATA KREDYTU NR {91000000 + index}", amount=str(amount - 40))
                         for index, amount in enumerate(amounts)]
                hints.extend(_hint(f"SKŁADKA BEZP KREDYT {92000100 + index}", amount="40.00")
                             for index in range(len(schedules)))
                result = _forecast(schedules=schedules, hints=hints, months=1)
                self.assertEqual(result["totals"][0]["total"], str(sum(amounts)))
                self.assertCountEqual([(row["schedule_id"], row["recurring_label"])
                                       for row in result["deduplications"]],
                                      [(f"loan-{index}", label) for index in range(len(schedules))
                                       for label in (f"RATA KREDYTU NR ••••000{index}",
                                                     f"SKŁADKA BEZP KREDYT ••••010{index}")])
                self.assertEqual(result, _forecast(schedules=schedules[::-1], hints=hints[::-1], months=1))

    def test_one_pair_that_fits_two_schedules_is_absorbed_once(self):
        first = _schedule("first", label="Rata + ubezpieczenie")
        hints = [_hint("RATA KREDYTU NR 91000001", amount="80"), _hint("SKŁADKA BEZP KREDYT", amount="20")]
        for amount, total in (("100", "200"), ("101", "201")):
            with self.subTest(amount=amount):
                second = replace(first, schedule_id="second", amount=amount)
                result = _forecast(schedules=[second, first], hints=hints, months=1)
                self.assertEqual(result["totals"][0]["total"], total)
                self.assertEqual([row["schedule_id"] for row in result["deduplications"]], ["first", "first"])

    def test_scarce_premium_tied_between_different_instalments_stays_visible(self):
        schedules = [_schedule("first", label="Rata + ubezpieczenie", amount="2000"),
                     _schedule("second", label="Rata + ubezpieczenie", amount="2100")]
        hints = [_hint("RATA KREDYTU NR 91000001", amount="1960"),
                 _hint("RATA KREDYTU NR 91000002", amount="2060"),
                 _hint("SKŁADKA BEZP KREDYT", amount="40")]
        result = _forecast(schedules=schedules, hints=hints, months=1)
        self.assertEqual(result["totals"][0]["total"], "8160")
        self.assertEqual(result["deduplications"], [])

    def test_equal_premiums_with_different_projection_eligibility_stay_visible(self):
        schedule = _schedule("loan", label="Rata + ubezpieczenie")
        installment = _hint("RATA KREDYTU", amount="80")
        insurance = _hint("SKŁADKA BEZP KREDYT 92000001", amount="20")
        excluded = _hint("SKŁADKA BEZP KREDYT 92000002", amount="20", matching_only=True)
        result = _forecast(schedules=[schedule], hints=[installment, insurance, excluded], months=1)
        self.assertEqual(result["totals"][0]["total"], "200")
        self.assertEqual(result["deduplications"], [])

    def test_rule_excluded_series_cannot_veto_a_projected_instalment(self):
        schedule = _schedule("loan", label="Rata kredytu", amount="2000")
        projected = _hint("RATA KREDYTU NR 91000001", amount="2000")
        excluded = _hint("RATA KREDYTU NR 91000002", amount="2000", account_ids=("other",), matching_only=True)
        timestamps = {"source": (_stamp("2026-11-22"), None), "other": (_stamp("2026-11-22"), None)}
        for hints in ([projected, excluded], [excluded, projected]):
            with self.subTest(first=hints[0].label):
                result = _forecast(schedules=[schedule], hints=hints, months=1, account_timestamps=timestamps)
                self.assertEqual(result["totals"][0]["total"], "2000")
                (match,) = result["deduplications"]
                self.assertEqual(match["recurring_label"], "RATA KREDYTU NR ••••0001")

    def test_rule_excluded_series_cannot_take_an_exact_match_from_a_projected_one(self):
        schedule = _schedule("policy", label="Polisa", amount="150")
        projected = _hint("SKLADKA POLISA A", amount="150", last_date="2026-10-17")
        excluded = _hint("SKLADKA POLISA B", amount="150", matching_only=True)
        for hints in ([projected, excluded], [excluded, projected]):
            with self.subTest(first=hints[0].label):
                result = _forecast(schedules=[schedule], hints=hints, months=1)
                self.assertEqual(result["totals"][0]["total"], "150")
                (match,) = result["deduplications"]
                self.assertEqual(match["recurring_label"], "SKLADKA POLISA A")

    def test_rule_excluded_instalment_cannot_take_a_schedule_from_a_projected_exact_match(self):
        schedule = _schedule("loan", label="Rata", amount="100")
        projected = _hint("SYNTHETIC MONTHLY DEBIT", amount="100")
        excluded = _hint("RATA KREDYTU", amount="95", matching_only=True)
        for hints in ([projected, excluded], [excluded, projected]):
            with self.subTest(first=hints[0].label):
                result = _forecast(schedules=[schedule], hints=hints, months=1)
                self.assertEqual(result["totals"][0]["total"], "100")
                (match,) = result["deduplications"]
                self.assertEqual(match["recurring_label"], "SYNTHETIC MONTHLY DEBIT")

    def test_owner_may_link_an_instalment_with_several_premiums_in_one_debit_window(self):
        references = ("TESTLN1234", "INSURE5678", "LIFECOVER9012")
        schedule = _schedule("loan", label="Rata", amount="130",
                             match_references=[_match_reference(reference) for reference in references])
        hints = [_hint(f"RATA KREDYTU NR {references[0]}", amount="100"),
                 _hint(f"SKŁADKA BEZP KREDYT {references[1]}", amount="20"),
                 _hint(f"SKŁADKA OCHR ŻYCIA {references[2]}", amount="10")]
        result = _forecast(schedules=[schedule], hints=hints, months=1)
        self.assertEqual(result["totals"][0]["total"], "130")
        self.assertEqual(len(result["deduplications"]), 3)
        # Several links cover the schedule; an unlinked premium in the same window stays projected in any order.
        unlinked = _hint("SKŁADKA BEZP KREDYT NR 92000009", amount="6")
        for order in (hints + [unlinked], [unlinked] + hints[::-1]):
            result = _forecast(schedules=[schedule], hints=order, months=1)
            self.assertEqual(result["totals"][0]["total"], "136")
        for blocked in ([hints[0], _hint(f"RATA KREDYTU NR {references[1]}", amount="20")],
                        [hints[0], replace(hints[1], account_ids=("other",))]):
            with self.subTest(blocked=blocked[1].label):
                result = _forecast(schedules=[schedule], hints=blocked, months=1)
                self.assertEqual(result["deduplications"], [])

    def test_rule_excluded_premium_completes_a_pair_with_a_projected_instalment(self):
        schedule = _schedule("loan", label="Rata + ubezpieczenie", amount="100")
        installment = _hint("RATA KREDYTU NR 91000001", amount="80")
        excluded = _hint("SKŁADKA BEZP KREDYT 92000001", amount="20", matching_only=True)
        result = _forecast(schedules=[schedule], hints=[installment, excluded], months=1)
        self.assertEqual(result["totals"][0]["total"], "100")
        self.assertCountEqual([row["amount"] for row in result["deduplications"]], ["80", "20"])
        self.assertEqual([item["source"] for item in result["months"][0]["items"]], ["mortgage"])

    def test_pairing_prunes_out_of_range_premiums_before_comparing_windows(self):
        schedules = [_schedule(f"loan-{index:03}", label="Rata + ubezpieczenie", amount="2000")
                     for index in range(100)]
        hints = [_hint("RATA KREDYTU NR 91000000", amount="1960"),
                 _hint("SKŁADKA BEZP KREDYT 92000000", amount="40")]
        for index in range(1, 100):
            hints.extend((_hint(f"RATA KREDYTU NR {91000000 + index}", amount=str(1000 + index)),
                          _hint(f"SKŁADKA BEZP KREDYT {92000000 + index}", amount=str(2000 + index))))
        with patch.object(forecast, "_same_debit_window", wraps=forecast._same_debit_window) as compare_window:
            result = _forecast(schedules=schedules, hints=hints, months=1)
        self.assertEqual(compare_window.call_count, len(schedules))
        self.assertEqual([row["schedule_id"] for row in result["deduplications"]], ["loan-000", "loan-000"])

    def test_assigns_distinct_pairs_by_relative_error_when_all_candidates_fit(self):
        schedules = [_schedule("first", label="Rata + ubezpieczenie", amount="100"),
                     _schedule("second", label="Rata + ubezpieczenie", amount="101")]
        hints = [_hint("RATA KREDYTU NR 91000001", amount="80"),
                 _hint("SKŁADKA BEZP KREDYT 92000001", amount="20"),
                 _hint("RATA KREDYTU NR 91000002", amount="83"),
                 _hint("SKŁADKA BEZP KREDYT 92000002", amount="18")]
        result = _forecast(schedules=schedules, hints=hints, months=1)
        self.assertCountEqual([(row["schedule_id"], row["amount"]) for row in result["deduplications"]],
                              [("first", "80"), ("first", "20"), ("second", "83"), ("second", "18")])
        self.assertEqual(result, _forecast(schedules=schedules[::-1], hints=hints[::-1], months=1))

    def test_used_premium_is_unavailable_to_later_pair_candidates(self):
        schedules = [_schedule("first", label="Rata + ubezpieczenie", amount="1000"),
                     _schedule("second", label="Rata + ubezpieczenie", amount="1111")]
        hints = [_hint("RATA KREDYTU NR 91000001", amount="800"),
                 _hint("SKŁADKA BEZP KREDYT 92000001", amount="200"),
                 _hint("RATA KREDYTU NR 91000002", amount="900"),
                 _hint("SKŁADKA BEZP KREDYT 92000002", amount="210")]
        result = _forecast(schedules=schedules, hints=hints, months=1)
        self.assertCountEqual([(row["schedule_id"], row["amount"]) for row in result["deduplications"]],
                              [("first", "800"), ("first", "200"), ("second", "900"), ("second", "210")])

    def test_exact_pair_reference_beats_closer_unlinked_schedule(self):
        reference = "91000001"
        linked = _schedule("linked", label="Rata + ubezpieczenie", amount="1000",
                           match_references=[_match_reference(reference)])
        closer = _schedule("closer", label="Rata + ubezpieczenie", amount="1200")
        installment = _hint(f"RATA KREDYTU NR {reference}", amount="1050")
        insurance = _hint(f"SKŁADKA BEZP KREDYT {reference}", amount="150")
        extra_insurance = _hint("SKŁADKA BEZP KREDYT 92000001", amount="140")
        result = _forecast(schedules=[closer, linked], hints=[insurance, installment, extra_insurance], months=1)
        self.assertCountEqual([(row["schedule_id"], row["match_type"], row["amount"])
                               for row in result["deduplications"]],
                              [("linked", "linked", "1050"), ("linked", "linked", "150")])
        self.assertEqual([row["source"] for row in result["months"][0]["items"]], ["mortgage", "mortgage", "recurring"])
        self.assertNotIn(reference, json.dumps(result))

    def test_linked_installment_can_still_find_an_insurance_companion(self):
        reference = "91000001"
        linked = _schedule("linked", label="Rata + ubezpieczenie",
                           match_references=[_match_reference(reference)])
        installment = _hint(f"RATA KREDYTU NR {reference}", amount="80")
        insurance = _hint("SKŁADKA BEZP KREDYT 92000001", amount="20")
        unanchored = _hint("RATA KREDYTU NR 91000002", amount="80")
        result = _forecast(schedules=[linked], hints=[insurance, installment, unanchored], months=1)
        self.assertCountEqual([(row["schedule_id"], row["amount"]) for row in result["deduplications"]],
                              [("linked", "80"), ("linked", "20")])
        self.assertEqual([row["source"] for row in result["months"][0]["items"]], ["mortgage", "recurring"])
        self.assertEqual(result["months"][0]["items"][1]["label"], "RATA KREDYTU NR ••••0002")

    def test_linked_premium_pairs_only_when_it_is_identified_as_loan_insurance(self):
        reference = "92000001"
        schedule = _schedule("linked", label="Rata + ubezpieczenie",
                             match_references=[_match_reference(reference)])
        installment = _hint("RATA KREDYTU", amount="80")
        for label, total in (("SKŁADKA BEZP KREDYT", "100"), ("SKŁADKA POLISA", "180")):
            with self.subTest(label=label):
                premium = _hint(f"{label} NR {reference}", amount="20")
                result = _forecast(schedules=[schedule], hints=[installment, premium], months=1)
                self.assertEqual(result["totals"][0]["total"], total)
                self.assertIn(("20", "linked"), [(row["amount"], row["match_type"]) for row in result["deduplications"]])

    def test_conflicting_known_loan_reference_does_not_fall_back_to_amount(self):
        schedule = _schedule("linked", label="Rata + ubezpieczenie",
                             match_references=[_match_reference("91000009")])
        installment = _hint("RATA KREDYTU NR 91000001", amount="80")
        insurance = _hint("SKŁADKA BEZP KREDYT 92000001", amount="20")
        result = _forecast(schedules=[schedule], hints=[installment, insurance], months=1)
        self.assertEqual(result["deduplications"], [])

    def test_saved_reference_allows_amount_fallback_for_debits_without_bank_references(self):
        schedule = _schedule("linked", label="Rata kredytu", match_references=[_match_reference("91000009")])
        installment = _hint("RATA KREDYTU", amount="95")
        insurance = _hint("SKŁADKA BEZP KREDYT", amount="20")
        cases = (
            (schedule, [installment], ["95"]),
            (replace(schedule, label="Rata + ubezpieczenie"),
             [replace(installment, amount="80"), insurance], ["80", "20"]),
        )
        for candidate, hints, amounts in cases:
            with self.subTest(schedule=candidate.label):
                result = _forecast(schedules=[candidate], hints=hints, months=1)
                self.assertCountEqual([(row["match_type"], row["amount"]) for row in result["deduplications"]],
                                      [("inferred", amount) for amount in amounts])
                self.assertEqual([row["source"] for row in result["months"][0]["items"]], ["mortgage"])

    def test_explicitly_linked_components_on_different_accounts_stay_visible(self):
        reference = "91000001"
        schedule = _schedule("linked", label="Rata + ubezpieczenie", match_references=[_match_reference(reference)])
        installment = _hint(f"RATA KREDYTU NR {reference}", amount="80")
        insurance = _hint(f"SKŁADKA BEZP KREDYT {reference}", amount="20", account_ids=("other",))
        result = _forecast(schedules=[schedule], hints=[installment, insurance], months=1,
                           account_timestamps={"source": (None, None), "other": (None, None)})
        self.assertEqual(result["deduplications"], [])
        self.assertCountEqual([(row["source"], row["amount"]) for row in result["months"][0]["items"]],
                              [("mortgage", "100"), ("recurring", "80"), ("recurring", "20")])

    def test_an_instalment_and_its_insurance_belong_together_after_one_of_them_has_moved(self):
        references = ("91000001", "92000001", "92000002")
        linked = _schedule("loan", label="Rata", amount="100",
                           match_references=[_match_reference(reference) for reference in references])
        paired = _schedule("loan", label="Rata + ubezpieczenie", amount="100")

        def paid_from(label, amount, *accounts):
            return _hint(label, amount=amount, account_ids=accounts[-1:], evidence=tuple(
                RecurringOccurrence(account, f"{label}-{index}", f"2026-{index + 8:02d}-15", "f" * 64)
                for index, account in enumerate(accounts)))

        def sources(schedule, *hints):
            result = _forecast(schedules=[schedule], hints=hints, months=1,
                               account_timestamps={name: (_stamp("2026-11-22"), None)
                                                   for name in ("old", "new", "other")})
            return [item["source"] for item in result["months"][0]["items"]]

        instalment = paid_from(f"RATA KREDYTU NR {references[0]}", "80", "old", "old", "new")
        old, new, other = (paid_from(f"SKŁADKA BEZP KREDYT {references[index]}", "20", account)
                           for index, account in ((1, "old"), (2, "new"), (1, "other")))
        for schedule in (linked, paired):
            with self.subTest(schedule=schedule.label):
                self.assertEqual(sources(schedule, instalment, old), ["mortgage"])
                self.assertEqual(sources(schedule, instalment, new), ["mortgage"])
                self.assertIn("recurring", sources(schedule, instalment, other))
        # Two insurances on two accounts have only the instalment in common.
        for hints in ((old, instalment, new), (new, old, instalment)):
            self.assertEqual(sources(linked, *hints), ["mortgage"])
        self.assertIn("recurring", sources(linked, old, new))

    def test_swapping_insurance_labels_preserves_total_with_moved_payer(self):
        r1, r2 = "91000001", "91000002"
        ts = {"a": (_stamp("2026-11-22"), None), "b": (_stamp("2026-11-22"), None)}

        def paid_from(label, amount, *accounts):
            return _hint(label, amount=amount, account_ids=accounts[-1:], evidence=tuple(
                RecurringOccurrence(account, f"{label}-{index}", f"2026-{index + 8:02d}-15", "f" * 64)
                for index, account in enumerate(accounts)))

        loan_a = paid_from(f"RATA KREDYTU NR {r1}", "80", "a", "a", "a")
        loan_b = paid_from(f"RATA KREDYTU NR {r2}", "80", "b", "b", "b")
        for id_a, id_b in (("l1", "l2"), ("z1", "a2")):
            s_a = _schedule(id_a, label="Loan A + ubezpieczenie", amount="100",
                            match_references=[_match_reference(r1)])
            s_b = _schedule(id_b, label="Loan B + ubezpieczenie", amount="100",
                            match_references=[_match_reference(r2)])
            for moved_label, fixed_label in (("SKŁADKA BEZP KREDYT A", "SKŁADKA BEZP KREDYT B"),
                                             ("SKŁADKA BEZP KREDYT B", "SKŁADKA BEZP KREDYT A")):
                with self.subTest(ids=(id_a, id_b), labels=(moved_label, fixed_label)):
                    moved = paid_from(moved_label, "20", "a", "a", "b")
                    fixed = paid_from(fixed_label, "20", "b", "b", "b")
                    result = _forecast(schedules=[s_a, s_b], hints=[loan_a, loan_b, moved, fixed], months=1,
                                       account_timestamps=ts)
                    self.assertEqual([(item["source"], item["amount"]) for item in result["months"][0]["items"]],
                                     [("mortgage", "100"), ("mortgage", "100")])

    def test_exact_reference_does_not_absorb_multiple_installments(self):
        reference = "91000001"
        linked = _schedule("linked", label="Rata + ubezpieczenie",
                           match_references=[_match_reference(reference)])
        hints = [_hint(f"RATA KREDYTU NR {reference}", amount="80"),
                 _hint(f"SPŁATA KREDYTU NR {reference}", amount="81"),
                 _hint(f"SKŁADKA BEZP KREDYT {reference}", amount="20"),
                 _hint("SKŁADKA BEZP KREDYT 92000002", amount="20")]
        result = _forecast(schedules=[linked], hints=hints, months=1)
        self.assertEqual(result["deduplications"], [])
        self.assertEqual(len(result["months"][0]["items"]), 5)

    def test_linkable_reference_fields_are_opt_in_and_respect_reference_cap(self):
        for count in (0, MAX_MATCH_REFERENCES, MAX_MATCH_REFERENCES + 1):
            tokens = [f"TESTLN{index:04d}" for index in range(count)]
            hint = _hint(f"RATA KREDYTU NR {', '.join(tokens)}", amount="80")
            for enabled in (False, True):
                with self.subTest(count=count, enabled=enabled):
                    result = _forecast(hints=[hint], months=1, include_schedule_links=enabled)
                    (item,) = result["months"][0]["items"]
                    if enabled and count == MAX_MATCH_REFERENCES:
                        self.assertEqual(item["match_references"], [_match_reference(token) for token in tokens])
                    else:
                        self.assertNotIn("match_references", item)
                    self.assertTrue(all(token not in json.dumps(result) for token in tokens))

    def test_reference_links_need_the_owner_key_used_for_the_schedule(self):
        reference = "91000003"
        hint = _hint(f"RATA KREDYTU NR {reference}", amount="80")
        linked = _schedule("linked", label="Rata kredytu", match_references=[_match_reference(reference)])
        (audit,) = _forecast(schedules=[linked], hints=[hint], months=1, include_schedule_links=True)["deduplications"]
        self.assertEqual((audit["match_type"], audit["match_references"]), ("linked", [_match_reference(reference)]))
        self.assertNotEqual(audit["match_references"][0]["hash"], sha256(reference.encode()).hexdigest())

        foreign = replace(linked, match_references=[_match_reference(reference, owner="owner-b")])
        for overrides in ({"schedules": [foreign]}, {"schedules": [linked], "reference_secret": b"other-synthetic-key"},
                          {"schedules": [linked], "reference_secret": None}):
            with self.subTest(overrides=sorted(overrides)):
                result = _forecast(hints=[hint], months=1, include_schedule_links=True, **overrides)
                self.assertNotIn("linked", [row.get("match_type") for row in result["deduplications"]])
        (item,) = _forecast(hints=[hint], months=1, include_schedule_links=True,
                            reference_secret=None)["months"][0]["items"]
        self.assertNotIn("match_references", item)

    def test_direct_call_without_a_reference_secret_matches_the_keyless_api_path(self):
        reference = "91000004"
        hint = _hint(f"RATA KREDYTU NR {reference}", amount="80")
        linked = _schedule("linked", label="Rata kredytu", match_references=[_match_reference(reference)])
        for include_schedule_links in (False, True):
            with self.subTest(include_schedule_links=include_schedule_links):
                result = _forecast(schedules=[linked], hints=[hint], months=2, reference_secret=None,
                                   include_schedule_links=include_schedule_links)
                rows = [*result["deduplications"], *(item for month in result["months"] for item in month["items"])]
                self.assertNotIn("linked", [row.get("match_type") for row in rows])
                self.assertTrue(all("match_references" not in row for row in rows))
                self.assertNotIn(reference, json.dumps(result))
        self.assertEqual(forecast.evaluate_forecast(
            owner="test-owner", evaluation_date="2026-11-22", months=1, currency=None,
            account_timestamps={"source": (_stamp("2026-11-22"), None)}, excluded_accounts=0, schedules=[linked],
            hints=[hint], snapshot_digest="d" * 64, schedules_version="a" * 64),
            _forecast(schedules=[linked], hints=[hint], months=1, reference_secret=None))

    def test_keyless_direct_call_matches_like_a_schedule_without_references(self):
        # #426: without the rule key the API path reads schedules without references. A direct
        # call must match the same way, so stored references cannot block exact or inferred matches.
        references = (_match_reference("LOAN998877"),)
        for schedule, hint in ((_schedule("exact", label="Abonament", amount="95"), _hint("SYNTHETIC GYM", amount="95")),
                               (_schedule("inferred", label="Rata kredytu"), _hint("RATA KREDYTU", amount="97"))):
            with self.subTest(schedule=schedule.schedule_id):
                keyless = _forecast(schedules=[replace(schedule, match_references=references)], hints=[hint],
                                    months=1, reference_secret=None, include_schedule_links=True)
                plain = _forecast(schedules=[schedule], hints=[hint], months=1, reference_secret=None,
                                  include_schedule_links=True)
                self.assertEqual(keyless, plain)
                self.assertEqual([row["reason"] for row in keyless["deduplications"]],
                                 [f"covered by schedule {schedule.schedule_id}"])

    def test_generic_recurring_references_are_not_offered_for_schedule_links(self):
        hint = _hint("Synthetic monthly debit REF 91000001", amount="100")
        upcoming = _forecast(hints=[hint], months=1, include_schedule_links=True)
        (item,) = upcoming["months"][0]["items"]
        self.assertNotIn("match_references", item)

        covered = _forecast(schedules=[_schedule("loan")], hints=[hint], months=1, include_schedule_links=True)
        (audit,) = covered["deduplications"]
        self.assertEqual(audit["reason"], "covered by schedule loan")
        self.assertNotIn("match_references", audit)

    def test_link_metadata_appears_only_on_the_first_projected_occurrence(self):
        reference = "91000001"
        for last_date, projected_months in (("2026-10-15", 3), ("2026-11-15", 2)):
            with self.subTest(last_date=last_date):
                hint = _hint(f"RATA KREDYTU NR {reference}", amount="80", last_date=last_date)
                result = _forecast(hints=[hint], months=3, include_schedule_links=True)
                rows = [item for month in result["months"] for item in month["items"]]
                self.assertEqual(len(rows), projected_months)
                self.assertEqual(rows[0]["match_references"], [_match_reference(reference)])
                self.assertTrue(all("match_references" not in item for item in rows[1:]))
