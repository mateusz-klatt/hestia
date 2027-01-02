"""Exact arithmetic and material evidence use only synthetic values."""
from copy import deepcopy
from types import SimpleNamespace
import unicodedata
import unittest
from unittest.mock import patch

from hestia.budget.analytics_core import (AnalyticsError, CLASSIFICATION_VERSION, bank_card_transfer_allowed,
    canonical_money, compare_money, compatible_kind, compile_rules, default_effective_kind, effective_date,
    financial_fingerprint, first_matching_rule, identity_pair_set, is_bank_card_repayment, match_rule, match_texts,
    negate_money, owned_identities, pair_fingerprint, parse_period, projection_digest, rule_matches, rules_are_safe,
    sum_money)


def payload(**changes):
    return {"amount": "12.30", "currency": "PLN", "credit_debit_indicator": "DBIT", "status": "BOOK",
            "booking_date": "2026-11-30", "value_date": "2026-12-01", "transaction_date": None,
            "remittance_information": ["Synthetic SHOP"], **changes}


def identity(value):
    return {"scheme": "BBAN", "identification": value}


class MoneyTests(unittest.TestCase):
    def test_canonical_exact_signed_math_preserves_large_values_and_scales(self):
        for raw, expected in (("0001.2300", "1.23"), ("-0.00", "0"), ("-001.200", "-1.2"), ("12", "12")):
            self.assertEqual(canonical_money(raw), expected)
        self.assertEqual(sum_money(["1.2", "0.003", "-0.203"]), "1")
        self.assertEqual(sum_money([]), "0")
        self.assertEqual(sum_money(["-1.20", "0.001"]), "-1.199")
        self.assertEqual(negate_money("-1.20"), "1.2")
        self.assertEqual(negate_money("0.00"), "0")
        self.assertEqual([compare_money(a, b) for a, b in (("1.0", "1"), ("0.1", "0.02"), ("-1", "0"))], [0, 1, -1])
        enormous = "9" * 80
        self.assertEqual(sum_money(enormous for _ in range(100_000)), str(int(enormous) * 100_000))
        tiny = "0." + "0" * 77 + "1"
        derived = sum_money([enormous, tiny])
        self.assertEqual(derived, enormous + "." + "0" * 77 + "1")
        self.assertEqual(sum_money([derived, negate_money("0")]), derived)
        self.assertEqual(sum_money([derived, negate_money(derived)]), "0")
        self.assertEqual(compare_money(derived, enormous), 1)

    def test_no_float_exponent_or_unbounded_projection(self):
        for value in (None, 1, True, 1.1, "", "1e2", ".1", "1.", "NaN", "1" * 257):
            with self.subTest(value=value), self.assertRaises(AnalyticsError):
                canonical_money(value)
        with self.assertRaises(AnalyticsError) as raised:
            sum_money("1" for _ in range(100_001))
        self.assertEqual((raised.exception.code, raised.exception.status), ("budget_analytics_limit", 413))


class FingerprintTests(unittest.TestCase):
    def test_financial_materiality_uses_effective_date_not_text_or_observation_time(self):
        first = payload()
        fingerprint = financial_fingerprint(first)
        self.assertEqual(len(fingerprint), 64)
        for changes in ({"amount": "12.3000"}, {"value_date": "2027-01-01"}, {"remittance_information": ["Corrected text"]},
                        {"transaction_date": "2026-11-29", "observed_at": 999}):
            self.assertEqual(financial_fingerprint(first | changes), fingerprint)
        for changes in ({"amount": "12.31"}, {"currency": "EUR"}, {"credit_debit_indicator": "CRDT"},
                        {"status": "PDNG"}, {"booking_date": "2026-12-01"}):
            self.assertNotEqual(financial_fingerprint(first | changes), fingerprint)
        self.assertEqual(effective_date(payload(booking_date=None)), "2026-12-01")
        self.assertIsNone(effective_date(payload(booking_date=None, value_date=None)))
        self.assertNotEqual(financial_fingerprint(payload(booking_date=None)), fingerprint)

    def test_invalid_financial_shape_is_fixed_and_value_free(self):
        for value in (None, payload(amount=None), payload(amount="-1"), payload(amount="1" * 81),
                      payload(currency="private"), payload(currency=None), payload(credit_debit_indicator="bad"),
                      payload(status="bad"), payload(booking_date="2026-02-30"), payload(booking_date=3)):
            with self.subTest(value=value), self.assertRaises(AnalyticsError) as raised:
                financial_fingerprint(value)
            self.assertEqual(str(raised.exception), "budget_analytics_invalid_request")

    def test_pair_binds_structured_relevant_evidence_without_names_or_timestamps(self):
        own = {"a": [identity("own-a")], "b": [identity("own-b")], "unrelated": [identity("own-x")]}
        metadata = {"creditor_accounts": [identity("own-b")], "creditor_name": "Synthetic name", "mcc": "1234"}
        first = pair_fingerprint("a", "ref", payload(), metadata, own)
        self.assertEqual(pair_fingerprint("a", "ref", payload(), metadata | {"creditor_name": "Changed", "mcc": "9999"}, own), first)
        changed = deepcopy(own)
        changed["unrelated"] = [identity("changed-unrelated")]
        self.assertEqual(pair_fingerprint("a", "ref", payload(), metadata, changed), first)
        changed["unrelated"] = [identity("own-b")]
        self.assertNotEqual(pair_fingerprint("a", "ref", payload(), metadata, changed), first)
        self.assertNotEqual(pair_fingerprint("a", "another-ref", payload(), metadata, own), first)
        self.assertNotEqual(pair_fingerprint("a", "ref", payload(), metadata | {"creditor_accounts": [identity("other")]}, own), first)
        self.assertEqual(pair_fingerprint("a", "ref", payload()), pair_fingerprint("a", "ref", payload(), {}, {}))
        # Values precomputed once per projection give exactly the per-entry result.
        self.assertEqual(pair_fingerprint("a", "ref", payload(), metadata, own, financial=financial_fingerprint(payload()),
                                          owned_ids=owned_identities(own)), first)
        with self.assertRaises(AnalyticsError):
            owned_identities([identity("own-a")])
        self.assertEqual(pair_fingerprint("a", "ref", payload(), {"creditor_accounts": [identity("own-b"), identity("own-b")]}, own),
                         pair_fingerprint("a", "ref", payload(), {"creditor_accounts": [identity("own-b")]}, own))
        for account, reference, meta, ids in ((None, "ref", {}, {}), ("a", "", {}, {}), ("a", "ref", [], {}),
                 ("a", "ref", {}, []), ("a", "ref", {"creditor_accounts": "bad"}, {}),
                 ("a", "ref", {"creditor_accounts": [None]}, {}),
                 ("a", "ref", {"creditor_accounts": [{"scheme": "BBAN"}]}, {}),
                 ("a", "ref", {"creditor_accounts": [{"scheme": "", "identification": "x"}]}, {}),
                 ("a", "ref", {"creditor_accounts": [{"scheme": "BBAN", "identification": "x" * 1025}]}, {})):
            with self.subTest(account=account, meta=meta), self.assertRaises(AnalyticsError):
                pair_fingerprint(account, reference, payload(), meta, ids)

    def test_digest_and_diagnostics_are_deterministic_and_do_not_echo_invalid_data(self):
        self.assertEqual(projection_digest({"b": 2, "a": 1}), projection_digest({"a": 1, "b": 2}))
        with self.assertRaises(AnalyticsError):
            projection_digest({"value": float("nan")})
        with self.assertRaises(AnalyticsError):
            projection_digest({"value": object()})
        error = AnalyticsError("SECRET-NOT-A-CODE", 200)
        self.assertEqual((error.code, error.status, str(error)),
                         ("budget_analytics_invalid_request", 400, "budget_analytics_invalid_request"))
        self.assertEqual(AnalyticsError("budget_analytics_stale_cursor", 409).status, 409)


class PeriodAndRuleTests(unittest.TestCase):
    def test_inclusive_month_and_year_bounds_handle_leap_year_and_last_supported_year(self):
        self.assertEqual(parse_period("2024-02"), ("2024-02-01", "2024-02-29"))
        self.assertEqual(parse_period("1900-02"), ("1900-02-01", "1900-02-28"))
        self.assertEqual(parse_period("9999-12"), ("9999-12-01", "9999-12-31"))
        self.assertEqual(parse_period("2026"), ("2026-01-01", "2026-12-31"))
        for value in (None, 2026, "1899", "10000", "2026-00", "2026-13", "2026-1", "2026-11-01"):
            with self.subTest(value=value), self.assertRaises(AnalyticsError):
                parse_period(value)

    def test_literal_unicode_rules_and_direction_constraints(self):
        rule = {"enabled": True, "kind": "auto", "field": "description", "operator": "contains", "value": "shop"}
        self.assertTrue(rule_matches(rule, payload()))
        self.assertFalse(rule_matches(rule | {"value": ".*"}, payload()))
        self.assertFalse(rule_matches(rule | {"enabled": False}, payload()))
        self.assertFalse(rule_matches(rule | {"kind": "refund"}, payload()))
        self.assertTrue(rule_matches(rule | {"field": "counterparty_name", "operator": "equals", "value": "ŻÓŁĆ"},
                                     payload(), {"creditor_name": "żółć"}))
        self.assertTrue(rule_matches(SimpleNamespace(**(rule | {"field": "counterparty_name", "value": "sender"})),
                                     payload(credit_debit_indicator="CRDT"), {"debtor_name": "Synthetic SENDER"}))
        self.assertTrue(rule_matches(rule | {"field": "mcc", "operator": "equals", "value": "1234"}, payload(), {"mcc": "1234"}))
        self.assertFalse(rule_matches(rule | {"field": "mcc", "operator": "equals", "value": "1234"}, payload()))
        for changes in ({"field": "execute"}, {"operator": "regex"}):
            with self.assertRaises(AnalyticsError):
                rule_matches(rule | changes, payload())
        for kind, direction, expected in (("auto", "DBIT", True), ("excluded", "CRDT", True),
                     ("expense", "DBIT", True), ("income", "CRDT", True), ("refund", "CRDT", True),
                     ("income", "DBIT", False), ("expense", "CRDT", False), ("bad", "DBIT", False)):
            self.assertEqual(compatible_kind(kind, payload(credit_debit_indicator=direction)), expected)
        self.assertTrue(compatible_kind("expense", payload(credit_debit_indicator="CRDT"), for_rule=True))
        self.assertFalse(compatible_kind("income", payload(credit_debit_indicator="DBIT"), for_rule=True))
        self.assertEqual(default_effective_kind(payload()), "expense")
        self.assertEqual(default_effective_kind(payload(credit_debit_indicator="CRDT")), "unclassified_credit")

    def test_compiled_rules_match_the_same_first_rule_without_refolding(self):
        rules = [
            {"id": "later", "enabled": True, "kind": "expense", "field": "description", "operator": "contains",
             "value": "shop", "priority": 2},
            {"id": "first", "enabled": True, "kind": "auto", "field": "description", "operator": "equals",
             "value": "Synthetic SHOP", "priority": 1},
            {"id": "off", "enabled": False, "kind": "expense", "field": "execute", "operator": "regex",
             "value": "shop", "priority": 0},
        ]
        ordered = sorted(rules, key=lambda row: (row["priority"], row["id"]))
        compiled, safe = compile_rules(ordered)
        self.assertTrue(safe)
        texts = match_texts(payload(), None)
        found = first_matching_rule(compiled, payload(), texts)
        self.assertEqual(found["id"], "first")
        self.assertTrue(rule_matches(ordered[1], payload()))
        # Sort order is (priority, id), so the disabled rule is ordered[0], not the last input.
        self.assertEqual(ordered[0]["id"], "off")
        disabled, disabled_safe = compile_rules([ordered[0]])
        self.assertTrue(disabled_safe)
        self.assertIsNone(first_matching_rule(disabled, payload(), texts))
        self.assertFalse(rule_matches(ordered[0], payload()))
        broken, broken_safe = compile_rules([ordered[1] | {"field": "execute"}])
        self.assertFalse(broken_safe)
        self.assertFalse(rules_are_safe([ordered[1] | {"field": "execute"}]))
        self.assertTrue(rules_are_safe([ordered[1] | {"enabled": False, "field": "execute"}]))
        self.assertTrue(rules_are_safe(ordered))
        with self.assertRaises(AnalyticsError):
            first_matching_rule(broken, payload(), texts)

    def test_compiled_matcher_agrees_with_rule_matches(self):
        base = {"enabled": True, "kind": "auto", "field": "description", "operator": "contains", "priority": 1}
        literal = ".*+?[]()"
        nfc, nfd = "ŻÓŁĆ", unicodedata.normalize("NFD", "ŻÓŁĆ")
        self.assertNotEqual(nfc, nfd)
        text = {**base, "id": "u", "field": "counterparty_name", "operator": "equals"}
        expense = {"id": "later", "enabled": True, "kind": "expense", "field": "description",
                   "operator": "contains", "value": "shop", "priority": 2}
        cases = (
            ("empty contains", [{**base, "id": "e", "value": ""}], payload(), None),
            ("empty equals miss", [{**base, "id": "e", "operator": "equals", "value": ""}], payload(), None),
            ("empty equals hit", [{**base, "id": "e", "operator": "equals", "value": ""}],
             payload(remittance_information=[""]), None),
            ("regex literal miss", [{**base, "id": "r", "value": literal}], payload(), None),
            ("regex literal hit", [{**base, "id": "r", "value": literal}],
             payload(remittance_information=[f"before {literal} after"]), None),
            ("nfc needle nfd text", [{**text, "value": nfc}], payload(), {"creditor_name": nfd}),
            ("nfd needle nfc text", [{**text, "value": nfd}], payload(), {"creditor_name": nfc}),
            ("sharp s", [{**text, "value": "ß"}], payload(), {"creditor_name": "SS"}),
            ("sharp s lower", [{**text, "value": "ß"}], payload(), {"creditor_name": "ss"}),
            ("priority tie", [{**base, "id": "b", "priority": 4, "value": "shop"},
                              {**base, "id": "a", "priority": 4, "value": "shop"}], payload(), None),
            ("disabled isolation", [{"id": "off", "enabled": False, "kind": "expense", "field": "execute",
                                     "operator": "regex", "value": "shop", "priority": 0}], payload(), None),
            ("expense debit", [expense], payload(), None),
            ("expense credit", [expense], payload(credit_debit_indicator="CRDT"), None),
            ("income credit", [{**base, "id": "inc", "kind": "income", "value": "shop"}],
             payload(credit_debit_indicator="CRDT"), None),
            ("income debit", [{**base, "id": "inc", "kind": "income", "value": "shop"}],
             payload(credit_debit_indicator="DBIT"), None),
            ("refund credit", [{**base, "id": "ref", "kind": "refund", "value": "shop"}],
             payload(credit_debit_indicator="CRDT"), None),
            ("excluded credit", [{**base, "id": "exc", "kind": "excluded", "value": "shop"}],
             payload(credit_debit_indicator="CRDT"), None),
            ("unknown kind", [{**base, "id": "bad", "kind": "bad", "value": "shop"}], payload(), None),
        )
        for name, rules, body, metadata in cases:
            with self.subTest(name=name):
                ordered = sorted(rules, key=lambda row: (row["priority"], row["id"]))
                compiled, safe = compile_rules(ordered)
                self.assertTrue(safe)
                found = first_matching_rule(compiled, body, match_texts(body, metadata))
                expected = next((rule for rule in ordered if rule_matches(rule, body, metadata)), None)
                self.assertEqual(found["id"] if found is not None else None,
                                 expected["id"] if expected is not None else None)
                if name == "priority tie":
                    self.assertEqual(found["id"], "a")
                if name == "disabled isolation":
                    self.assertIsNone(found)
                    self.assertFalse(rule_matches(ordered[0], body, metadata))

    def test_crdt_expense_rule_fallback_returns_refund_and_yields_to_primary_rules(self):
        crdt = payload(credit_debit_indicator="CRDT", remittance_information=["MOONSHOT AI refund"])
        dbit = payload(credit_debit_indicator="DBIT", remittance_information=["MOONSHOT AI charge"])
        exp_high = {"id": "exp-1", "enabled": True, "kind": "expense", "field": "description",
                    "operator": "contains", "value": "moonshot", "category_id": "cat-ai", "priority": 1}
        exp_disabled = {**exp_high, "id": "exp-0", "enabled": False, "priority": 0}
        exp_low = {**exp_high, "id": "exp-2", "category_id": "cat-other", "priority": 20}
        inc_low = {"id": "inc-1", "enabled": True, "kind": "income", "field": "description",
                   "operator": "contains", "value": "refund", "category_id": "cat-inc", "priority": 100}
        ref_low = {**inc_low, "id": "ref-1", "kind": "refund", "category_id": "cat-ref"}
        auto_low = {**inc_low, "id": "auto-1", "kind": "auto", "category_id": "cat-auto"}
        excl_low = {**inc_low, "id": "excl-1", "kind": "excluded", "category_id": None}

        # Expense fallback applies on CRDT in priority order when enabled, skipping disabled rules.
        compiled, safe = compile_rules([exp_disabled, exp_high, exp_low])
        self.assertTrue(safe)
        self.assertEqual(match_rule(compiled, crdt, match_texts(crdt)), (exp_high, "refund"))
        self.assertEqual(match_rule(compiled, dbit, match_texts(dbit)), (exp_high, "expense"))
        self.assertTrue(rule_matches(exp_high, crdt))
        self.assertFalse(rule_matches(exp_disabled, crdt))

        # Disabled-only expense rule does not match CRDT.
        disabled_only, _ = compile_rules([exp_disabled])
        self.assertEqual(match_rule(disabled_only, crdt, match_texts(crdt)), (None, "unclassified_credit"))
        self.assertEqual(match_rule(disabled_only, dbit, match_texts(dbit)), (None, "expense"))

        self.assertEqual(CLASSIFICATION_VERSION, 4)
        # Any primary CRDT rule (income/refund/auto/excluded) beats expense fallback regardless of priority.
        for primary, expected_kind in ((inc_low, "income"), (ref_low, "refund"),
                                       (auto_low, "unclassified_credit"), (excl_low, "excluded")):
            with self.subTest(primary=primary["id"]):
                mixed, mixed_safe = compile_rules([exp_high, primary])
                self.assertTrue(mixed_safe)
                self.assertEqual(match_rule(mixed, crdt, match_texts(crdt)), (primary, expected_kind))
                self.assertEqual(match_rule(mixed, dbit, match_texts(dbit)), (exp_high, "expense"))

    def test_rule_scan_reuses_direction_and_needle_preparation(self):
        expense = {"enabled": True, "kind": "expense", "field": "description", "operator": "contains",
                   "value": "shop"}
        misses = [expense | {"value": f"synthetic-miss-{i}"} for i in range(300)]
        auto = expense | {"kind": "auto"}
        passes = (
            ([*misses, expense, auto], "DBIT", expense, "expense"),
            ([*misses, expense, auto], "CRDT", auto, "unclassified_credit"),
            ([*misses, expense], "CRDT", expense, "refund"),
            ([*misses, expense, auto], None, auto, "unclassified_credit"),
        )
        for rules, indicator, expected, kind in passes:
            with self.subTest(indicator=indicator, kind=kind):
                body = payload(credit_debit_indicator=indicator)
                compiled, _ = compile_rules(rules)
                texts = match_texts(body)
                with (patch("hestia.budget.analytics_core._resolved_kind") as resolve,
                      patch("hestia.budget.analytics_core.fold_text") as fold):
                    self.assertEqual(match_rule(compiled, body, texts), (expected, kind))
                    resolve.assert_not_called()
                    fold.assert_not_called()

    def test_invalid_expense_matcher_raises_only_when_reached(self):
        expense = {"enabled": True, "kind": "expense", "field": "description", "operator": "regex",
                   "value": "shop"}
        income = expense | {"kind": "income", "operator": "contains"}
        compiled, safe = compile_rules([expense, income])
        self.assertFalse(safe)
        credit = payload(credit_debit_indicator="CRDT")
        self.assertEqual(match_rule(compiled, credit, match_texts(credit)), (income, "income"))
        unknown = payload(credit_debit_indicator=None)
        self.assertEqual(match_rule(compiled, unknown, match_texts(unknown)), (None, "unclassified_credit"))
        for body in (payload(), credit | {"remittance_information": ["No match"]}):
            with self.assertRaises(AnalyticsError):
                match_rule(compiled, body, match_texts(body))

    def test_indexed_exact_hits_keep_order_with_contains_and_malformed_rules(self):
        contains = {"enabled": True, "kind": "expense", "field": "description", "operator": "contains",
                    "value": "shop"}
        description = contains | {"operator": "equals", "value": "Synthetic SHOP"}
        counterparty = description | {"field": "counterparty_name"}
        miss = description | {"value": "Other"}
        invalid = description | {"operator": "regex"}
        body = payload()
        texts = match_texts(body, {"creditor_name": "Synthetic SHOP"})
        passes = (
            ([contains, description, counterparty], contains),
            ([description, contains, counterparty], description),
            ([miss, counterparty, description], counterparty),
            ([description, description | {"id": "duplicate"}, invalid], description),
        )
        for rules, expected in passes:
            with self.subTest(rules=rules):
                compiled, _ = compile_rules(rules)
                self.assertIs(match_rule(compiled, body, texts)[0], expected)
        compiled, safe = compile_rules([invalid, description])
        self.assertFalse(safe)
        with self.assertRaises(AnalyticsError):
            match_rule(compiled, body, texts)

    def test_indexed_contains_rules_keep_order_across_prefixes_fields_and_malformed_rules(self):
        base = {"enabled": True, "kind": "expense", "field": "description", "operator": "contains"}
        # Superstring rule has higher priority than its shorter prefix/substring rule.
        longer = base | {"id": "r1", "value": "shopping"}
        shorter = base | {"id": "r2", "value": "shop"}
        duplicate_shorter = base | {"id": "r3", "value": "shop"}
        branch_a = base | {"id": "r4", "value": "alpha-1"}
        branch_b = base | {"id": "r5", "value": "alpha-2"}
        single_char = base | {"id": "r6", "value": "!"}
        compiled, safe = compile_rules([longer, shorter, duplicate_shorter, branch_a, branch_b, single_char])
        self.assertTrue(safe)
        for text, expected in (
            ("Went shopping downtown", longer),
            ("Local shop corner", shorter),
            ("Order alpha-2 settled", branch_b),
            ("Alert ! notice", single_char),
            ("Unmatched grocery", None),
        ):
            body = payload(remittance_information=[text])
            self.assertIs(match_rule(compiled, body, match_texts(body))[0], expected)

        # Cross-field ordering: an earlier match on one field stops a later match on another field,
        # even when the other field opened at an earlier non-matching position.
        desc_miss = base | {"id": "f0", "field": "description", "value": "absent-prefix"}
        cp_early = base | {"id": "f1", "field": "counterparty_name", "value": "early-merchant"}
        desc_late = base | {"id": "f2", "field": "description", "value": "late-note"}
        mcc_after = base | {"id": "f3", "field": "mcc", "value": "5411"}
        cross_compiled, cross_safe = compile_rules([desc_miss, cp_early, desc_late, mcc_after])
        self.assertTrue(cross_safe)
        cross_body = payload(remittance_information=["Purchase late-note"])
        cross_texts = match_texts(cross_body, {"creditor_name": "Early-Merchant Ltd", "mcc": "5411"})
        self.assertIs(match_rule(cross_compiled, cross_body, cross_texts)[0], cp_early)

        # Empty contains needle alongside later needles still matches at its own position.
        empty_rule = base | {"id": "e0", "value": ""}
        empty_compiled, empty_safe = compile_rules([desc_miss, empty_rule, desc_late])
        self.assertTrue(empty_safe)
        self.assertIs(match_rule(empty_compiled, cross_body, cross_texts)[0], empty_rule)

        # Malformed rule stops later contains/equals hits unless an earlier contains rule matched.
        invalid = base | {"id": "bad", "operator": "regex", "value": "shop"}
        guarded, guarded_safe = compile_rules([longer, invalid, shorter])
        self.assertFalse(guarded_safe)
        shopping_body = payload(remittance_information=["Went shopping"])
        self.assertIs(match_rule(guarded, shopping_body, match_texts(shopping_body))[0], longer)
        shop_only_body = payload(remittance_information=["Local shop"])
        with self.assertRaises(AnalyticsError):
            match_rule(guarded, shop_only_body, match_texts(shop_only_body))

    def test_contains_guard_bounds_deep_casefold_prefixes_and_max_rule_sets(self):
        base = {"enabled": True, "kind": "expense", "field": "description", "operator": "contains"}
        # U+FB03 expands 3x under casefold(); deep shared prefixes stay bounded without RecursionError
        # while still verifying the full needle beyond the 16-char guard prefix.
        deep_rules = [
            base | {"id": f"d-{i}-{suffix}", "value": "ﬃ" * i + suffix + "z" * (255 - i - len(suffix) + 1)}
            for i in range(253)
            for suffix in ("g", "fh", "ffk")
        ]
        compiled, safe = compile_rules(deep_rules)
        self.assertTrue(safe)
        target = deep_rules[-1]
        hit_body = payload(remittance_information=[target["value"]])
        self.assertIs(match_rule(compiled, hit_body, match_texts(hit_body))[0], target)
        # Matching only the 16-char guard prefix without the full 256-char needle must not false-match.
        near_miss = payload(remittance_information=["ffi" * 8 + "unmatched"])
        self.assertIsNone(match_rule(compiled, near_miss, match_texts(near_miss))[0])

        large_rules = [base | {"id": f"m-{i:04d}", "value": f"rule-{i:04d}-" + ("x" * 246)} for i in range(5000)]
        large_compiled, large_safe = compile_rules(large_rules)
        self.assertTrue(large_safe)
        last_hit = payload(remittance_information=[large_rules[-1]["value"]])
        self.assertIs(match_rule(large_compiled, last_hit, match_texts(last_hit))[0], large_rules[-1])

    def test_bank_card_repayment_detection_and_scope_guards(self):
        positives = (
            ("standard", payload(remittance_information=["Spłata karty kredytowej"]), None),
            ("nfd", payload(remittance_information=[unicodedata.normalize("NFD", "Spłata karty kredytowej")]), None),
            ("abbrev caps", payload(remittance_information=["SPŁATA KARTY KRED."]), None),
            ("multiline auto", payload(remittance_information=["Auto-spłata", "KARTY KREDYTOWEJ"]), None),
            ("automatyczna", payload(remittance_information=["Automatyczna spłata karty"]), None),
            ("autosplata", payload(remittance_information=["Autospłata zadłużenia karty"]), None),
            ("na karcie", payload(remittance_information=["Spłata zadłużenia na karcie kredytowej"]), None),
            ("minimal visa", payload(remittance_information=["Spłata minimalna karty Visa"]), None),
            ("partial mc", payload(remittance_information=["Spłata częściowa karty Mastercard"]), None),
            ("english", payload(remittance_information=["Credit card repayment"]), None),
            ("english of", payload(remittance_information=["Repayment of the credit card"]), None),
            ("creditor name", payload(remittance_information=["Przelew własny"]),
             {"creditor_name": "Konto spłaty karty kredytowej"}),
            ("omitted amount", {"credit_debit_indicator": "DBIT", "remittance_information": ["Spłata karty kredytowej"]}, None),
        )
        for name, body, metadata in positives:
            with self.subTest(positive=name):
                self.assertTrue(is_bank_card_repayment(body, metadata))
                # Fail-closed unless counterpart card scope is explicitly enabled.
                self.assertEqual(default_effective_kind(body, metadata), "expense")
                self.assertEqual(default_effective_kind(body, metadata, allow_bank_transfer=True), "transfer")

        negatives = (
            ("non dict", None, None),
            ("credit refund", payload(credit_debit_indicator="CRDT", remittance_information=["Spłata karty kredytowej"]), None),
            ("pending status", payload(status="PDNG", remittance_information=["Spłata karty kredytowej"]), None),
            ("zero amount", payload(amount="0", remittance_information=["Spłata karty kredytowej"]), None),
            ("bad amount", payload(amount="invalid", remittance_information=["Spłata karty kredytowej"]), None),
            ("mcc present", payload(remittance_information=["Spłata karty kredytowej"]), {"mcc": "5411"}),
            ("empty texts", payload(remittance_information=[]), {"creditor_name": ""}),
            ("purchase platnosc", payload(remittance_information=["Płatność kartą kredytową - Sklep"]), None),
            ("purchase zakup", payload(remittance_information=["Sklep zakupy kartą kredytową"]), None),
            ("ordinary transakcja", payload(remittance_information=["Transakcja kartą kredytową"]), None),
            ("annual fee", payload(remittance_information=["Opłata za spłatę karty kredytowej"]), None),
            ("commission", payload(remittance_information=["Prowizja za autospłatę karty"]), None),
            ("interest", payload(remittance_information=["Odsetki od karty kredytowej"]), None),
            ("insurance", payload(remittance_information=["Ubezpieczenie spłaty karty kredytowej"]), None),
            ("refund wording", payload(remittance_information=["Zwrot na kartę kredytową"]), None),
            ("cancelled", payload(remittance_information=["Anulowanie spłaty karty kredytowej"]), None),
            ("cash withdrawal", payload(remittance_information=["Wypłata z karty kredytowej"]), None),
            ("loan from card", payload(remittance_information=["Spłata pożyczki z karty kredytowej"]), None),
            ("debit card auto", payload(remittance_information=["Autospłata karty debetowej"]), None),
            ("gift card auto", payload(remittance_information=["Autospłata karty podarunkowej"]), None),
            ("city card auto", payload(remittance_information=["Autospłata karty miejskiej"]), None),
            ("english fee", payload(remittance_information=["Credit card repayment fee"]), None),
            ("english payment", payload(remittance_information=["Credit card payment - Coffee"]), None),
        )
        for name, body, metadata in negatives:
            with self.subTest(negative=name):
                self.assertFalse(is_bank_card_repayment(body, metadata))
                if isinstance(body, dict):
                    self.assertNotEqual(default_effective_kind(body, metadata, allow_bank_transfer=True), "transfer")

        repay = payload(remittance_information=["Spłata karty kredytowej"])
        self.assertEqual(default_effective_kind(repay, None, allow_bank_transfer=False), "expense")

        id_card = identity("CARD-1")
        id_card_2 = identity("CARD-2")
        id_sav = identity("SAV-1")
        id_off = identity("OFF-1")
        id_ext = identity("EXT-9")
        acct_ids = {
            "main": identity_pair_set(()),
            "sav": identity_pair_set((id_sav,)),
            "card": identity_pair_set((id_card,)),
            "card2": identity_pair_set((id_card_2,)),
            "off": identity_pair_set((id_off,)),
        }
        # Checking only or checking + savings without a selected credit card -> refused.
        self.assertFalse(bank_card_transfer_allowed(
            "main", None, selected_accounts=frozenset({"main"}), account_identities=acct_ids,
            selected_card_accounts=frozenset(),
        ))
        self.assertFalse(bank_card_transfer_allowed(
            "main", None, selected_accounts=frozenset({"main", "sav"}), account_identities=acct_ids,
            selected_card_accounts=frozenset(), deselected_card_accounts=frozenset({"off"}),
        ))
        # Checking paying from card itself without another card -> refused.
        self.assertFalse(bank_card_transfer_allowed(
            "card", None, selected_accounts=frozenset({"main", "card"}), account_identities=acct_ids,
            selected_card_accounts=frozenset({"card"}),
        ))
        # Single unambiguous selected credit card (with or without explicit matching creditor identity) -> allowed.
        self.assertTrue(bank_card_transfer_allowed(
            "main", None, selected_accounts=frozenset({"main", "card"}), account_identities=acct_ids,
            selected_card_accounts=frozenset({"card"}),
        ))
        self.assertTrue(bank_card_transfer_allowed(
            "main", {"creditor_accounts": [id_card]}, selected_accounts=frozenset({"main", "card"}),
            account_identities=acct_ids, selected_card_accounts=frozenset({"card"}),
        ))
        # Multiple selected or selected + deselected cards without creditor identity -> refused (no guessing).
        self.assertFalse(bank_card_transfer_allowed(
            "main", None, selected_accounts=frozenset({"main", "card", "card2"}), account_identities=acct_ids,
            selected_card_accounts=frozenset({"card", "card2"}),
        ))
        self.assertFalse(bank_card_transfer_allowed(
            "main", None, selected_accounts=frozenset({"main", "card"}), account_identities=acct_ids,
            selected_card_accounts=frozenset({"card"}), deselected_card_accounts=frozenset({"off"}),
        ))
        # Structured creditor identity disambiguates selected card even with another selected or deselected card.
        self.assertTrue(bank_card_transfer_allowed(
            "main", {"creditor_accounts": [id_card]}, selected_accounts=frozenset({"main", "card", "card2"}),
            account_identities=acct_ids, selected_card_accounts=frozenset({"card", "card2"}),
        ))
        self.assertTrue(bank_card_transfer_allowed(
            "main", {"creditor_accounts": [id_card]}, selected_accounts=frozenset({"main", "card"}),
            account_identities=acct_ids, selected_card_accounts=frozenset({"card"}),
            deselected_card_accounts=frozenset({"off"}),
        ))
        # Deselected card identity, selected savings identity, external unknown creditor, or conflicting selected+deselected -> refused.
        for wrong_target in ([id_off], [id_sav], [id_ext], [id_card, id_off]):
            self.assertFalse(bank_card_transfer_allowed(
                "main", {"creditor_accounts": wrong_target}, selected_accounts=frozenset({"main", "sav", "card"}),
                account_identities=acct_ids, selected_card_accounts=frozenset({"card"}),
            ))

        exp_rule = {"id": "r1", "enabled": True, "kind": "expense", "field": "description",
                    "operator": "contains", "value": "spłata", "category_id": "cat-1", "priority": 1}
        compiled_exp, _ = compile_rules([exp_rule])
        texts = match_texts(repay)
        self.assertEqual(match_rule(compiled_exp, repay, texts, default_kind="transfer"), (exp_rule, "expense"))
        self.assertEqual(match_rule([], repay, texts, default_kind="transfer"), (None, "transfer"))
