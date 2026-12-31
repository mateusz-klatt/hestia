"""Balances, card debt and incomes by account (#559). Synthetic data only."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import unittest
from unittest import mock

from sqlalchemy import text

from hestia import api_contract, db
from hestia.budget import money, month_budget
from hestia.budget.config import BudgetConfigError
from tests.test_budget_analytics_views import ProjectionCase, identity

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc).timestamp()
PASS_THROUGH = month_budget.PassThroughSettings(rent_category_id="rent", mortgage_category_id="mortgage")
SETTINGS = month_budget.MonthBudgetSettings(income_category_ids=("salary", "benefit"), pass_through=PASS_THROUGH,
                                            income_window_start_day=18)
CATEGORIES = [{"id": name, "name": name.title()} for name in ("salary", "benefit", "rent", "mortgage", "gift")]


def balance(kind, amount, currency="PLN", reference_date=None):
    return {"name": kind, "balance_type": kind, "balance_amount": {"amount": amount, "currency": currency},
            "reference_date": reference_date}


def account(identifier="a", kind="current", balances=(), **changes):
    fetched_at = changes.get("fetched_at", NOW - 3600)
    tx_fetched_at = changes.get("transactions_fetched_at", fetched_at)
    default_coverage = (
        {"balances_at": float(fetched_at), "transactions_at": float(tx_fetched_at),
         "date_from": "2026-09-21", "date_to": "2026-12-19"}
        if (isinstance(fetched_at, (int, float)) and not isinstance(fetched_at, bool)
            and isinstance(tx_fetched_at, (int, float)) and not isinstance(tx_fetched_at, bool)
            and tx_fetched_at >= fetched_at)
        else None
    )
    return {"id": identifier, "kind": kind, "balances": list(balances), "bank_name": "Example Bank", "product": None,
            "currency": "PLN", "masked_suffix": "0001", "fetched_at": fetched_at,
            "transactions_fetched_at": tx_fetched_at, "ledger_coverage": default_coverage,
            "credit_limit": None, "holder": None, **changes}


def credit(amount, category, posted, *, account_id="a", currency="PLN", kind="income", direction="CRDT"):
    return {"account_id": account_id, "effective": {"kind": kind, "category_id": category},
            "payload": {"amount": amount, "currency": currency, "credit_debit_indicator": direction,
                        "booking_date": posted, "value_date": None, "transaction_date": posted}}


def evaluate(accounts, transactions=(), settings=SETTINGS):
    result = money.evaluate_money(evaluated_at=NOW, accounts=accounts, transactions=transactions,
                                  categories=CATEGORIES, settings=settings)
    api_contract.BudgetAnalyticsMoney.model_validate(result)
    return result


class AccountTests(unittest.TestCase):
    def one(self, *args, **changes):
        return evaluate([account(*args, **changes)])["accounts"][0]

    def test_a_current_account_shows_what_is_available_and_what_is_held(self):
        row = self.one(balances=[balance("ITBD", "100.00"), balance("ITAV", "90.5")])
        self.assertEqual((row["status"], row["available"], row["booked"], row["held"]), ("available", "90.5", "100", "9.5"))
        self.assertEqual((row["credit_limit"], row["debt"]), (None, None))

    def test_more_available_than_booked_is_an_overdraft_limit_and_not_a_block(self):
        self.assertIsNone(self.one(balances=[balance("ITBD", "-50"), balance("ITAV", "950")])["held"])

    def test_the_booked_balance_is_unknown_when_it_is_missing_or_in_another_currency(self):
        for extra in ([], [balance("ITBD", "1", "EUR")]):
            row = self.one(balances=[balance("ITAV", "5"), *extra])
            self.assertEqual((row["available"], row["booked"], row["held"]), ("5", None, None))
        matched = self.one(balances=[balance("ITAV", "90", "PLN"), balance("ITBD", "100", "PLN"),
                                     balance("ITBD", "5", "EUR")], currency=None)
        self.assertEqual((matched["available"], matched["booked"], matched["held"]), ("90", "100", "10"))

    def test_card_debt_is_the_limit_minus_what_is_available_whatever_is_booked(self):
        for booked in ("0", "1000"):
            row = self.one(kind="credit_card", credit_limit={"amount": "1000", "currency": "PLN"},
                           balances=[balance("ITBD", booked), balance("ITAV", "750")])
            self.assertEqual((row["debt"], row["credit_limit"], row["booked"], row["held"]), ("250", "1000", None, None))
        multi = self.one(kind="credit_card", credit_limit={"amount": "1000", "currency": "PLN"}, currency=None,
                         balances=[balance("ITAV", "750", "PLN"), balance("ITAV", "0", "EUR")])
        self.assertEqual((multi["debt"], multi["credit_limit"], multi["currency"]), ("250", "1000", "PLN"))
        overpaid = self.one(kind="credit_card", credit_limit={"amount": "1000", "currency": "PLN"},
                            balances=[balance("ITAV", "1010")])
        self.assertEqual(overpaid["debt"], "0")

    def test_card_debt_is_unknown_without_a_usable_limit_or_balance(self):
        limit = {"amount": "1000", "currency": "PLN"}
        for changes in ({"balances": [balance("ITAV", "750")]},
                        {"balances": [], "credit_limit": limit},
                        {"balances": [balance("ITAV", "750", "EUR")], "credit_limit": limit}):
            row = self.one(kind="credit_card", **changes)
            self.assertEqual((row["debt"], row["credit_limit"]), (None, None))
        unfetched = self.one(kind="credit_card", balances=[], credit_limit=limit, currency=None)
        self.assertEqual((unfetched["currency"], unfetched["debt"]), ("PLN", None))

    def test_a_missing_ambiguous_or_future_balance_is_unavailable(self):
        for balances in ([], [balance("ITAV", "1"), balance("ITAV", "2")], [balance("ITAV", "1", "PLN", "2026-12-20")]):
            row = self.one(balances=balances)
            self.assertEqual((row["status"], row["available"], row["currency"]), ("unavailable", None, "PLN"))
        for currency in (None, "PLN"):
            inferred = self.one(balances=[balance("ITBD", "10", "EUR", "2026-12-19")], currency=currency)
            self.assertEqual((inferred["status"], inferred["available"], inferred["booked"], inferred["currency"]),
                             ("unavailable", None, "10", "EUR"))
        eur_ready = account("eur", balances=[balance("ITAV", "200", "EUR")], currency="EUR")
        for extra_balances in (
            [balance("ITBD", "10", "EUR", "2026-12-19")],
            [balance("ITAV", "50", "PLN"), balance("ITBD", "10", "EUR", "2026-12-19")],
        ):
            conflicting = account("conflict", balances=extra_balances, currency="PLN")
            conflict_totals = {row["currency"]: row for row in evaluate([eur_ready, conflicting])["totals"]}
            self.assertEqual((conflict_totals["EUR"]["status"], conflict_totals["EUR"]["after_cards"],
                              conflict_totals["EUR"]["left_now"]), ("partial", None, None))
        only_itbd_totals = {row["currency"]: row for row in evaluate(
            [eur_ready, account("conflict", balances=[balance("ITBD", "10", "EUR", "2026-12-19")], currency="PLN")]
        )["totals"]}
        self.assertNotIn("PLN", only_itbd_totals)
        ambiguous_booked = self.one(balances=[balance("ITAV", "1", "PLN"), balance("ITAV", "2", "EUR"),
                                              balance("ITBD", "10", "EUR")], currency=None)
        self.assertEqual((ambiguous_booked["available"], ambiguous_booked["booked"], ambiguous_booked["currency"]),
                         (None, "10", "EUR"))
        ambiguous = self.one(balances=[balance("ITAV", "1", "PLN"), balance("ITAV", "2", "EUR")], currency=None)
        self.assertEqual((ambiguous["status"], ambiguous["available"], ambiguous["currency"]), ("unavailable", None, None))

    def test_an_old_or_never_dated_fetch_is_stale(self):
        for changes in ({"fetched_at": NOW - 86400}, {"fetched_at": None}):
            self.assertEqual(self.one(balances=[balance("ITAV", "1")], **changes)["status"], "stale")
        self.assertEqual(self.one(balances=[balance("ITAV", "1", "PLN", "2026-12-17")])["status"], "stale")
        self.assertEqual(self.one(balances=[balance("ITAV", "1")], fetched_at=NOW + 60)["fetched_at"], NOW)

    def test_corrupt_stored_data_is_refused(self):
        bad = ("text", ["text"], [{}], [{"balance_type": "ITAV"}], [{"balance_type": "ITAV"}, {"balance_type": "ITAV"}],
               [balance("ITAV", "1", "pln")], [balance("ITAV", "x")], [balance("ITAV", "1", "PLN", "19.12.2026")])
        for balances in bad:
            with self.subTest(balances=balances), self.assertRaises(month_budget.MonthDataError):
                evaluate([{**account(), "balances": balances}])
        for balances in ([], [balance("ITAV", "1")]):
            with self.subTest(card_balances=balances), self.assertRaises(month_budget.MonthDataError):
                self.one(kind="credit_card", credit_limit={"amount": "x", "currency": "PLN"}, balances=balances)
        for bad_tx in (credit("x", "salary", "2026-12-01"), credit("10", "salary", "bad-date"),
                       credit("10", "salary", None), credit("10", "salary", "2026-12-01", currency="pln")):
            with self.subTest(bad_tx=bad_tx), self.assertRaises(month_budget.MonthDataError):
                evaluate([account(balances=[balance("ITAV", "1")])], [bad_tx])
        for bad_currency in ("pln", "", 123):
            with self.subTest(bad_currency=bad_currency), self.assertRaises(month_budget.MonthDataError):
                evaluate([{**account(), "currency": bad_currency}])
        for bad_coverage in (
            "bad", {}, {"balances_at": True, "transactions_at": 1.0, "date_from": "2026-12-01", "date_to": "2026-12-19"},
            {"balances_at": 1.0, "transactions_at": 1.0, "date_from": "2026-12-20", "date_to": "2026-12-19"},
        ):
            with self.subTest(bad_coverage=bad_coverage), self.assertRaises(month_budget.MonthDataError):
                evaluate([{**account(), "ledger_coverage": bad_coverage}])
        for bad_unresolved in (
            "bad", ["bad"], [{"credit_debit_indicator": "BAD"}],
            [{"credit_debit_indicator": "CRDT", "booking_date": "bad-date"}],
        ):
            with self.subTest(bad_unresolved=bad_unresolved), self.assertRaises(month_budget.MonthDataError):
                evaluate([{**account(), "unresolved": bad_unresolved}])
        with self.assertRaises(month_budget.MonthLimitError):
            self.one(balances=[balance("ITAV", "9" * 193)])

    def test_mismatched_card_limit_and_multi_currency_itav_mark_all_affected_currency_totals_partial(self):
        eur = account("eur", balances=[balance("ITAV", "200", "EUR")], currency="EUR")
        pln = account("pln", balances=[balance("ITAV", "100", "PLN")], currency="PLN")
        limit = {"amount": "5000", "currency": "PLN"}
        for bad_card in (account("card", "credit_card", balances=[balance("ITAV", "750", "EUR")],
                                 currency="EUR", credit_limit=limit),
                         account("card", "credit_card", balances=[], currency="EUR", credit_limit=limit)):
            totals = {row["currency"]: row for row in evaluate([eur, pln, bad_card])["totals"]}
            self.assertEqual((totals["EUR"]["status"], totals["EUR"]["after_cards"], totals["EUR"]["left_now"]),
                             ("partial", None, None))
            self.assertEqual((totals["PLN"]["status"], totals["PLN"]["after_cards"], totals["PLN"]["left_now"]),
                             ("partial", None, None))
        multi_current = account("multi", "current",
                                balances=[balance("ITAV", "10", "PLN"), balance("ITAV", "20", "EUR")],
                                currency="PLN")
        multi_totals = {row["currency"]: row for row in evaluate([eur, pln, multi_current])["totals"]}
        self.assertEqual((multi_totals["EUR"]["status"], multi_totals["EUR"]["after_cards"]), ("partial", None))
        self.assertEqual((multi_totals["PLN"]["status"], multi_totals["PLN"]["after_cards"]), ("partial", None))

    def test_api_only_savings_or_card_without_itav_does_not_wipe_unrelated_after_cards(self):
        eur = account("eur", balances=[balance("ITAV", "200", "EUR")], currency=None)
        pln = account("pln", balances=[balance("ITAV", "100", "PLN")], currency=None)
        savings = account("sav", "savings", balances=[], currency=None)
        other = account("oth", "other", balances=[], currency=None)
        totals = {row["currency"]: row for row in evaluate([eur, pln, savings, other])["totals"]}
        self.assertEqual((totals["EUR"]["status"], totals["EUR"]["after_cards"], totals["EUR"]["left_now"]),
                         ("partial", "200", "200"))
        self.assertEqual((totals["PLN"]["status"], totals["PLN"]["after_cards"], totals["PLN"]["left_now"]),
                         ("partial", "100", "100"))
        pln_card = account("card", "credit_card", balances=[], currency=None,
                           credit_limit={"amount": "5000", "currency": "PLN"})
        with_card = {row["currency"]: row for row in evaluate([eur, pln, pln_card])["totals"]}
        self.assertEqual((with_card["EUR"]["status"], with_card["EUR"]["after_cards"]), ("available", "200"))
        self.assertEqual((with_card["PLN"]["status"], with_card["PLN"]["after_cards"]), ("partial", None))


class TotalTests(unittest.TestCase):
    LIMIT = {"amount": "1000", "currency": "PLN"}

    def test_sums_by_kind_and_currency(self):
        totals = evaluate([
            account("a", balances=[balance("ITAV", "100.10")]), account("b", balances=[balance("ITAV", "0.90")]),
            account("c", "savings", [balance("ITAV", "500")]), account("d", "other", [balance("ITAV", "7")]),
            account("e", "unknown", [balance("ITAV", "3")]),
            account("f", "credit_card", [balance("ITAV", "960")], credit_limit=self.LIMIT),
            account("g", balances=[balance("ITAV", "20", "EUR")], currency="EUR"),
        ])["totals"]
        self.assertEqual(totals, [
            {"currency": "EUR", "status": "available", "current": "20", "savings": "0", "other": "0", "card_debt": "0",
             "in_transit": "0", "for_later": "0", "after_cards": "20", "left_now": "20"},
            {"currency": "PLN", "status": "available", "current": "101", "savings": "500", "other": "10",
             "card_debt": "40", "in_transit": "0", "for_later": "0", "after_cards": "61", "left_now": "61"}])

    def test_an_unknown_card_or_current_account_withholds_after_cards(self):
        known = account("a", balances=[balance("ITAV", "100")])
        for missing in (account("b"), account("b", "credit_card", [balance("ITAV", "1")])):
            total = evaluate([known, missing])["totals"][0]
            self.assertEqual((total["status"], total["current"], total["after_cards"], total["left_now"]),
                             ("partial", "100", None, None))

    def test_an_unknown_savings_account_or_stale_balance_is_partial_but_keeps_after_cards(self):
        known = account("a", balances=[balance("ITAV", "100")])
        for other in (account("b", "savings"), account("b", "savings", [balance("ITAV", "1")], fetched_at=None)):
            total = evaluate([known, other])["totals"][0]
            self.assertEqual((total["status"], total["after_cards"]), ("partial", "100"))

    def test_an_account_without_any_currency_makes_every_total_partial(self):
        result = evaluate([account("a", balances=[balance("ITAV", "100")]), account("b", currency=None)])
        self.assertEqual([(row["currency"], row["status"], row["after_cards"]) for row in result["totals"]],
                         [("PLN", "partial", None)])


class IncomeTests(unittest.TestCase):
    def incomes(self, *transactions, settings=SETTINGS, accounts=("a", "b")):
        result = evaluate([account(name, balances=[balance("ITAV", "1")]) for name in accounts], transactions, settings)
        return {row["account_id"]: [(item["category_id"], item["source"], item["budget_period"], item["currency"],
                                     item["amount"]) for item in row["incomes"]] for row in result["accounts"]}

    def test_incomes_are_kept_by_account_source_and_budget_month(self):
        self.assertEqual(self.incomes(
            credit("100", "salary", "2026-11-18"), credit("50", "salary", "2026-12-17"),
            credit("200", "salary", "2026-12-18"), credit("16", "benefit", "2026-12-17", account_id="b"),
            credit("30", "rent", "2026-12-18")),
            {"a": [("rent", "rent", "2026-12", "PLN", "30"), ("salary", "income", "2026-12", "PLN", "150"),
                   ("salary", "income", "2027-01", "PLN", "200")],
             "b": [("benefit", "income", "2026-12", "PLN", "16")]})

    def test_income_for_a_later_month_is_not_left_for_this_one(self):
        result = evaluate([
            account("a", balances=[balance("ITAV", "500")]), account("b", balances=[balance("ITAV", "100")]),
            account("c", "savings", [balance("ITAV", "900")]), account("d"),
            account("e", "credit_card", [balance("ITAV", "970")], credit_limit={"amount": "1000", "currency": "PLN"}),
        ], [credit("200", "salary", "2026-12-18"), credit("50", "salary", "2026-12-17"),
            credit("7", "salary", "2026-12-18", currency="EUR"), credit("40", "rent", "2026-12-18"),
            credit("9", "salary", "2026-12-18", account_id="c"), credit("8", "salary", "2026-12-18", account_id="d")])
        self.assertEqual([(row["for_later"], row["left_now"]) for row in result["accounts"]],
                         [("200", "300"), ("0", "100"), (None, None), (None, None), (None, None)])
        known = evaluate([account("a", balances=[balance("ITAV", "500")]),
                          account("e", "credit_card", [balance("ITAV", "970")],
                                  credit_limit={"amount": "1000", "currency": "PLN"})],
                         [credit("200", "salary", "2026-12-18")])["totals"][0]
        self.assertEqual((known["after_cards"], known["for_later"], known["left_now"]), ("470", "200", "270"))

    def test_left_now_is_withheld_when_transactions_are_missing_stale_or_behind_the_balance(self):
        card = account("e", "credit_card", [balance("ITAV", "970")],
                       credit_limit={"amount": "1000", "currency": "PLN"})
        late_yesterday = datetime(2026, 12, 18, 22, 30, tzinfo=timezone.utc).timestamp()
        for bad_tx_fetch in (
            {"transactions_fetched_at": None},
            {"fetched_at": NOW - 60, "transactions_fetched_at": NOW - 3600},
            {"fetched_at": NOW - 130000, "transactions_fetched_at": NOW - 130000},
            {"fetched_at": None, "transactions_fetched_at": NOW - 60},
            {"ledger_coverage": None},
            {"ledger_coverage": {"balances_at": NOW - 3600, "transactions_at": NOW - 3600,
                                 "date_from": "2026-12-19", "date_to": "2026-12-19"}},
            {"fetched_at": late_yesterday, "transactions_fetched_at": late_yesterday,
             "balances": [balance("ITAV", "500", "PLN", "2026-12-19")],
             "ledger_coverage": {"balances_at": late_yesterday, "transactions_at": late_yesterday,
                                 "date_from": "2026-09-21", "date_to": "2026-12-18"}},
            {"balances": [balance("ITAV", "500", "PLN", "2026-12-17")],
             "fetched_at": datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc).timestamp(),
             "transactions_fetched_at": datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc).timestamp()},
            {"balances": [balance("ITAV", "500", "PLN", None)],
             "fetched_at": datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc).timestamp(),
             "transactions_fetched_at": datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc).timestamp()},
            {"unresolved": [{"credit_debit_indicator": "CRDT", "booking_date": "2026-12-19", "value_date": None}]},
            {"unresolved": [{"credit_debit_indicator": "CRDT", "booking_date": None, "value_date": None}]},
        ):
            with self.subTest(bad_tx_fetch=bad_tx_fetch):
                base_balances = bad_tx_fetch.get("balances", [balance("ITAV", "500")])
                changes = {k: v for k, v in bad_tx_fetch.items() if k != "balances"}
                result = evaluate([account("a", balances=base_balances, **changes), card],
                                  [credit("200", "salary", "2026-12-18")])
                first = result["accounts"][0]
                self.assertEqual((first["available"], first["for_later"], first["left_now"]), ("500", None, None))
                total = result["totals"][0]
                self.assertEqual((total["status"], total["after_cards"], total["for_later"], total["left_now"]),
                                 ("partial", "470", "0", None))
        for non_reserving_settings in (
            None,
            month_budget.MonthBudgetSettings(income_category_ids=(), income_window_start_day=18),
            month_budget.MonthBudgetSettings(income_category_ids=("salary",), income_window_start_day=1),
            month_budget.MonthBudgetSettings(income_category_ids=("salary",), income_window_start_day=20),
        ):
            with self.subTest(settings=non_reserving_settings):
                unreserved = evaluate(
                    [account("a", balances=[balance("ITAV", "500")], transactions_fetched_at=None)],
                    settings=non_reserving_settings,
                )
                self.assertEqual((unreserved["accounts"][0]["for_later"], unreserved["accounts"][0]["left_now"],
                                  unreserved["totals"][0]["left_now"]), ("0", "500", "500"))
        # Quarantined debits, old quarantined credits, or later credits in another currency do not block PLN left_now.
        harmless = evaluate(
            [account("a", balances=[balance("ITAV", "500", "PLN", "2026-12-18")], unresolved=[
                {"credit_debit_indicator": "DBIT", "booking_date": "2026-12-19", "value_date": None},
                {"credit_debit_indicator": "CRDT", "booking_date": "2026-12-10", "value_date": None},
                {"credit_debit_indicator": "CRDT", "currency": "EUR", "booking_date": "2026-12-19", "value_date": None},
            ])],
            [credit("200", "salary", "2026-12-18"), credit("50", "salary", "2026-12-18"),
             credit("90", "salary", "2026-12-19", currency="EUR")],
        )
        self.assertEqual((harmless["accounts"][0]["for_later"], harmless["accounts"][0]["left_now"]), ("250", "250"))

    def test_other_rows_are_left_out(self):
        self.assertEqual(self.incomes(
            credit("1", "salary", "2026-11-17"), credit("2", "rent", "2026-11-30"), credit("3", "salary", "2026-12-20"),
            credit("4", "gift", "2026-12-01"), credit("5", "salary", "2026-12-01", direction="DBIT"),
            credit("6", "salary", "2026-12-01", kind="transfer")), {"a": [], "b": []})

    def test_settings_without_rent_or_without_anything(self):
        rent = credit("30", "rent", "2026-12-01")
        plain = month_budget.MonthBudgetSettings(income_category_ids=("salary",))
        self.assertEqual(self.incomes(rent, settings=plain, accounts=("a",)), {"a": []})
        self.assertEqual(self.incomes(rent, settings=None, accounts=("a",)), {"a": []})
        self.assertIsNone(evaluate([], settings=None)["income_window"])
        self.assertEqual(evaluate([])["income_window"], {"start": "2026-11-18", "end": "2026-12-17", "start_day": 18})

    def test_an_unknown_configured_category_is_a_configuration_error(self):
        with self.assertRaises(BudgetConfigError):
            evaluate([], settings=month_budget.MonthBudgetSettings(income_category_ids=("gone",)))


class HolderTests(unittest.TestCase):
    JOINT, ANNA, JAN = ({"kind": "joint", "name": None}, {"kind": "person", "name": "Anna"},
                        {"kind": "person", "name": "Jan"})

    def test_totals_by_holder_keep_joint_accounts_apart_and_add_up(self):
        rows = [
            account("a", balances=[balance("ITAV", "1")], holder=self.JAN),
            account("b", balances=[balance("ITAV", "20")]),
            account("c", balances=[balance("ITAV", "300")], holder=self.ANNA),
            account("d", "savings", [balance("ITAV", "4000")], holder={"kind": "person", "name": "anna"}),
            account("e", balances=[balance("ITAV", "50000")], holder=self.JOINT),
            account("f", "credit_card", [balance("ITAV", "960")],
                    credit_limit={"amount": "1000", "currency": "PLN"}, holder=self.ANNA),
            account("g", balances=[balance("ITAV", "75", "EUR")], currency="EUR", holder=self.JAN),
        ]
        result = evaluate(rows, [credit("100", "salary", "2026-12-18", account_id="c")])
        self.assertEqual(
            [(group["holder"], [(t["currency"], t["current"], t["savings"], t["card_debt"], t["for_later"], t["left_now"])
                                for t in group["totals"]])
             for group in result["holders"]],
            [
                (self.JOINT, [("PLN", "50000", "0", "0", "0", "50000")]),
                (self.ANNA, [("PLN", "300", "4000", "40", "100", "160")]),
                (self.JAN, [("EUR", "75", "0", "0", "0", "75"), ("PLN", "1", "0", "0", "0", "1")]),
                (None, [("PLN", "20", "0", "0", "0", "20")]),
            ],
        )
        self.assertEqual(result["totals"][1]["current"], "50321")
        self.assertEqual(result["accounts"][0]["holder"], self.JAN)
        self.assertEqual(evaluate([account("a", balances=[balance("ITAV", "10")])])["holders"], [])
        for bad_holder in ("bad", {"kind": "person", "name": "Jo\u0301zef"}, {"kind": "person", "name": "A  B"}):
            with self.subTest(bad_holder=bad_holder), self.assertRaises(month_budget.MonthDataError):
                evaluate([account("a", balances=[balance("ITAV", "10")], holder=bad_holder)])

    def test_no_groups_until_an_account_has_a_holder(self):
        self.assertEqual(evaluate([account(balances=[balance("ITAV", "1")])])["holders"], [])


class StoreTests(ProjectionCase):
    def setUp(self):
        super().setUp()
        self.now = NOW

    def test_reads_selected_accounts_labels_limits_and_incomes_from_one_snapshot(self):
        salary = self.store.create_category("owner", "Synthetic salary")["id"]
        self.add_transaction("a", "pay", amount="300", booking_date="2026-12-02", credit_debit_indicator="CRDT")
        self.annotation(account="a", reference="pay", category_id=salary, kind="income")
        with self.sessions.begin() as session:
            for name, kind, amount in (("a", "current", "250"), ("b", "credit_card", "900"), ("c", "savings", "70")):
                row = session.get(db.BudgetAccount, self.accounts[name])
                row.kind, row.kind_confirmed_at = kind, None if name == "c" else self.now
                row.balances_json = json.dumps([balance("ITAV", amount)])
                for operation in ("balances", "transactions"):
                    session.merge(db.BudgetComponent(account_id=row.id, operation=operation,
                                                     last_success=self.now - 60))
            session.get(db.BudgetAccount, self.accounts["d"]).enabled = False
            session.add(db.BudgetAccountDisplay(account_id=self.accounts["a"], product="Example", currency="PLN",
                        masked_suffix="0001", observed_at=self.now, imported_at=self.now, digest="synthetic"))
            session.add(db.BudgetAccountDisplay(account_id=self.accounts["b"], product="Card", currency="PLN",
                        masked_suffix="bad", observed_at=self.now, imported_at=self.now, digest="synthetic-b"))
        self.identities("b", [identity("123456789012")])
        self.store.set_account_credit_limit("owner", self.accounts["b"], {"amount": "1000", "currency": "PLN"}, actor="owner")
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(
                key=f"budget_account_ledger_coverage:{self.accounts['a']}",
                value=json.dumps({"balances_at": self.now - 60, "transactions_at": self.now - 60,
                                  "date_from": "2026-09-21", "date_to": "2026-12-19"}),
            ))
        self.store.set_account_holder("owner", self.accounts["a"], {"kind": "joint", "name": None}, actor="owner")
        config = {month_budget.MONTH_CONFIG_ENV: json.dumps(
            {"owner": {"income_category_ids": [salary], "income_window_start_day": 18}})}
        with mock.patch.dict(os.environ, config):
            result = self.store.money("owner")
            api_contract.BudgetAnalyticsMoney.model_validate(result)
            rows = {row["account_id"]: row for row in result["accounts"]}
            self.assertEqual(set(rows), {self.accounts[name] for name in "abc"})
            first = rows[self.accounts["a"]]
            self.assertEqual((first["product"], first["masked_suffix"], first["fetched_at"]), ("Example", "0001", NOW - 60))
            self.assertEqual(rows[self.accounts["b"]]["masked_suffix"], "9012")
            self.assertIsNone(rows[self.accounts["c"]]["masked_suffix"])
            self.assertEqual([(item["name"], item["amount"]) for item in first["incomes"]], [("Synthetic salary", "300")])
            self.assertEqual(rows[self.accounts["c"]]["kind"], "unknown")
            self.assertEqual((first["holder"], rows[self.accounts["b"]]["holder"]), ({"kind": "joint", "name": None}, None))
            self.assertEqual([(t["current"], t["other"], t["card_debt"], t["after_cards"], t["left_now"])
                              for t in result["totals"]], [("250", "70", "100", "150", "150")])
            with self.sessions.begin() as session:
                session.merge(db.BudgetComponent(account_id=self.accounts["a"], operation="balances",
                                                 last_success=self.now - 10))
            lagging = self.store.money("owner")
            lagging_a = {row["account_id"]: row for row in lagging["accounts"]}[self.accounts["a"]]
            self.assertEqual((lagging_a["available"], lagging_a["for_later"], lagging_a["left_now"]),
                             ("250", None, None))
            self.assertEqual((lagging["totals"][0]["status"], lagging["totals"][0]["after_cards"],
                              lagging["totals"][0]["left_now"]), ("partial", "150", None))
            with self.sessions.begin() as session:
                session.merge(db.BudgetComponent(account_id=self.accounts["a"], operation="transactions",
                                                 last_success=self.now - 10))
                session.merge(db.AppMeta(
                    key=f"budget_account_ledger_coverage:{self.accounts['a']}",
                    value=json.dumps({"balances_at": self.now - 10, "transactions_at": self.now - 10,
                                      "date_from": "2026-09-21", "date_to": "2026-12-19"}),
                ))
            self.store.set_account_closed("owner", self.accounts["c"], True, actor="owner")
            without_closed = self.store.money("owner")
            self.assertEqual({row["account_id"] for row in without_closed["accounts"]},
                             {self.accounts["a"], self.accounts["b"]})
            self.assertEqual(without_closed["totals"][0]["other"], "0")
            with self.sessions.begin() as session:
                session.merge(db.AppMeta(key=f"budget_account_holder:{self.accounts['a']}", value='{"kind":"joint"}'))
            self.assert_invalid(lambda: self.store.money("owner"), code="budget_analytics_data_error", status=500)
            with self.sessions.begin() as session:
                session.delete(session.get(db.AppMeta, f"budget_account_holder:{self.accounts['a']}"))
            for stored, code, status in (("{", "budget_analytics_data_error", 500), ('["x"]', "budget_analytics_data_error", 500),
                                         (json.dumps([balance("ITAV", "9" * 193)]), "budget_analytics_limit", 413)):
                with self.sessions.begin() as session:
                    session.execute(text("UPDATE budget_accounts SET balances_json = :value WHERE id = :id"),
                                    {"value": stored, "id": self.accounts["a"]})
                self.assert_invalid(lambda: self.store.money("owner"), code=code, status=status)
            with self.sessions.begin() as session:
                session.execute(text("UPDATE budget_accounts SET balances_json = '[]' WHERE id = :id"),
                                {"id": self.accounts["a"]})
                session.execute(text("UPDATE budget_transactions SET payload_json = '{' WHERE account_id = :id"),
                                {"id": self.accounts["a"]})
            self.assert_invalid(lambda: self.store.money("owner"), code="budget_analytics_data_error", status=500)
        self.assertIsNone(self.store.money("other")["income_window"])
        with mock.patch.object(self.store, "_projection",
                               side_effect=self.store._projection.__func__.__globals__["AnalyticsError"](
                                   "budget_analytics_limit", 413)):
            self.assert_invalid(lambda: self.store.money("owner"), code="budget_analytics_limit", status=413)

    def test_joint_acquisition_fetches_balances_before_transactions_and_tracks_ledger_coverage(self):
        from datetime import date as dt_date
        from hestia.budget import config as cfg_mod, normalize as norm_mod
        from hestia.budget.store import LEDGER_COVERAGE_META_PREFIX, prune_orphan_credit_limits

        salary = self.store.create_category("owner", "Synthetic salary")["id"]
        with self.sessions.begin() as session:
            for name in ("b", "c", "d"):
                session.get(db.BudgetAccount, self.accounts[name]).enabled = False
            row_a = session.get(db.BudgetAccount, self.accounts["a"])
            row_a.kind, row_a.kind_confirmed_at = "current", self.now
            primary = row_a.identification_hash
            conn_row = session.get(db.BudgetConnection, row_a.connection_id)
            conn_id, bank_name, country = conn_row.id, conn_row.bank_name, conn_row.country

        conn_cfg = cfg_mod.ConnectionConfig(conn_id, "owner", bank_name, country, "/unused/s.json", (primary,))
        uid = "00000000-0000-4000-8000-000000000055"

        class SyntheticSalaryClient:
            def __init__(self, *, balance_amount="160.00", balance_ref="2026-12-19", tx_ref="jan-pay"):
                self.balance_amount = balance_amount
                self.balance_ref = balance_ref
                self.tx_ref = tx_ref
                self.calls = []

            def get(self, path, query=None):
                self.calls.append(path.rsplit("/", 1)[-1])
                if path.startswith("/sessions/"):
                    return {
                        "status": "AUTHORIZED",
                        "aspsp": {"name": bank_name, "country": country},
                        "access": {"valid_until": "2027-01-01T00:00:00Z"},
                        "accounts": [uid],
                        "accounts_data": [{"uid": uid, "identification_hash": primary, "identification_hashes": [primary]}],
                    }
                if path.endswith("/balances"):
                    return {"balances": [{"name": "ITAV", "balance_type": "ITAV",
                                          "balance_amount": {"amount": self.balance_amount, "currency": "PLN"},
                                          "reference_date": self.balance_ref}]}
                return {"transactions": [{
                    "entry_reference": self.tx_ref, "status": "BOOK", "credit_debit_indicator": "CRDT",
                    "transaction_amount": {"amount": "60.00", "currency": "PLN"},
                    "booking_date": "2026-12-19", "remittance_information": ["Synthetic salary"],
                }]}

        env = {month_budget.MONTH_CONFIG_ENV: json.dumps(
            {"owner": {"income_category_ids": [salary], "income_window_start_day": 18}})}
        with mock.patch.dict(os.environ, env):
            # Transaction-only commit before any balance exists leaves coverage unset.
            tx_only_early = norm_mod.Snapshot(
                self.now + 86400, (norm_mod.AccountSnapshot(primary, None, ()),), "2026-09-21", "2026-12-19")
            self.store.commit_snapshot(conn_id, tx_only_early)
            # Both components skipped/empty leaves coverage unset.
            empty_snap = norm_mod.Snapshot(
                self.now + 86400, (norm_mod.AccountSnapshot(primary, None, None),), "2026-09-21", "2026-12-19")
            self.store.commit_snapshot(conn_id, empty_snap)
            # Balance-only commit when no coverage existed yet keeps left_now withheld.
            bal_only = norm_mod.Snapshot(
                self.now + 86400,
                (norm_mod.AccountSnapshot(primary, (balance("ITAV", "100"),), None, None, "provider_error"),),
                "2026-09-21", "2026-12-19",
            )
            self.store.commit_snapshot(conn_id, bal_only)
            self.assertIsNone(self.store.money("owner")["totals"][0]["left_now"])

            # A standalone transaction pull after an older balance must NOT subtract the newer credit from old balance.
            self.now += 10
            tx_after_old_balance = norm_mod.fetch_snapshot(
                SyntheticSalaryClient(balance_amount="100.00"), "00000000-0000-4000-8000-000000000001", conn_cfg,
                today=dt_date(2026, 12, 19), now=self.now,
                wanted=lambda _, op: op == "transactions",
            )
            self.store.commit_snapshot(conn_id, tx_after_old_balance)
            self.annotation(account="a", reference="jan-pay", category_id=salary, kind="income")
            self.assertIsNone(self.store.money("owner")["totals"][0]["left_now"])

            # A joint pull whose balance reference_date (2026-12-18) predates the 2026-12-19 credit withholds left_now.
            self.now += 10
            stale_ref_client = SyntheticSalaryClient(balance_amount="100.00", balance_ref="2026-12-18")
            stale_ref_joint = norm_mod.fetch_snapshot(
                stale_ref_client, "00000000-0000-4000-8000-000000000001", conn_cfg,
                today=dt_date(2026, 12, 19), now=self.now,
            )
            self.assertEqual(stale_ref_client.calls[1:], ["balances", "transactions"])
            self.store.commit_snapshot(conn_id, stale_ref_joint)
            self.assertIsNone(self.store.money("owner")["totals"][0]["left_now"])

            # A joint pull with a quarantined credit (missing entry_reference) withholds left_now instead of overstating.
            self.now += 10
            quarantined_joint = norm_mod.fetch_snapshot(
                SyntheticSalaryClient(balance_amount="220.00", tx_ref=None),
                "00000000-0000-4000-8000-000000000001", conn_cfg,
                today=dt_date(2026, 12, 19), now=self.now,
            )
            self.store.commit_snapshot(conn_id, quarantined_joint)
            self.assertIsNone(self.store.money("owner")["totals"][0]["left_now"])

            # Once the credit arrives with a stable reference in a joint pull, coverage and left_now align cleanly.
            self.now += 10
            aligned_joint = norm_mod.fetch_snapshot(
                SyntheticSalaryClient(balance_amount="160.00", balance_ref=None, tx_ref="jan-pay"),
                "00000000-0000-4000-8000-000000000001", conn_cfg,
                today=dt_date(2026, 12, 19), now=self.now,
            )
            self.store.commit_snapshot(conn_id, aligned_joint)
            aligned = self.store.money("owner")["totals"][0]
            self.assertEqual((aligned["status"], aligned["current"], aligned["for_later"], aligned["left_now"]),
                             ("available", "160", "60", "100"))

            # An offline import that adds a later credit without refreshing the balance invalidates coverage and
            # withholds left_now instead of subtracting the offline credit from the earlier balance.
            from hestia.budget.import_file import parse_import
            full_cfg = cfg_mod.BudgetConfig(
                "00000000-0000-4000-8000-000000000001", "/unused/k.pem", (conn_cfg,),
            )
            offline_doc = {
                "version": 1, "connection_id": conn_id, "aspsp": {"name": bank_name, "country": country},
                "identification_hash": primary,
                "fetched_at": datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                "complete": True,
                "transactions": {"transactions": [{
                    "entry_reference": "offline-bonus", "status": "BOOK", "credit_debit_indicator": "CRDT",
                    "transaction_amount": {"amount": "40.00", "currency": "PLN"},
                    "booking_date": "2026-12-20", "remittance_information": ["Synthetic bonus"],
                }]},
            }
            self.assertEqual(self.store.import_snapshot(full_cfg, parse_import(offline_doc, full_cfg, now=self.now + 86400))["inserted"], 1)
            self.annotation(account="a", reference="offline-bonus", category_id=salary, kind="income")
            self.assertIsNone(self.store.money("owner")["totals"][0]["left_now"])

            # Re-establish joint coverage, then verify balance-only partial refresh also deletes it.
            self.now += 10
            self.store.commit_snapshot(conn_id, norm_mod.fetch_snapshot(
                SyntheticSalaryClient(balance_amount="200.00", balance_ref="2026-12-20", tx_ref="jan-pay"),
                "00000000-0000-4000-8000-000000000001", conn_cfg,
                today=dt_date(2026, 12, 20), now=self.now + 86400,
            ))
            # Subsequent balance-only partial refresh deletes existing coverage and withholds left_now.
            self.now += 10
            self.store.commit_snapshot(conn_id, bal_only)
            self.assertIsNone(self.store.money("owner")["totals"][0]["left_now"])

            # Orphan pruning and corrupt AppMeta ledger coverage handling.
            orphan = f"{LEDGER_COVERAGE_META_PREFIX}00000000-0000-4000-8000-000000000099"
            with self.sessions.begin() as session:
                session.add(db.AppMeta(key=orphan, value='{"balances_at":1,"transactions_at":1,"date_from":"2026-12-01","date_to":"2026-12-19"}'))
                session.flush()
                self.assertEqual(prune_orphan_credit_limits(session, LEDGER_COVERAGE_META_PREFIX), 1)
                session.flush()
                self.assertIsNone(session.get(db.AppMeta, orphan))
            for corrupt in ("{", '{"balances_at":-1,"transactions_at":1,"date_from":"2026-12-01","date_to":"2026-12-19"}'):
                with self.sessions.begin() as session:
                    session.merge(db.AppMeta(key=f"{LEDGER_COVERAGE_META_PREFIX}{self.accounts['a']}", value=corrupt))
                self.assert_invalid(lambda: self.store.money("owner"), code="budget_analytics_data_error", status=500)


if __name__ == "__main__":
    unittest.main()
