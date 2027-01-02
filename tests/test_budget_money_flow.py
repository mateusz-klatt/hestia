"""Where the money of each account came from and went in a month (#563). Synthetic data only."""
from __future__ import annotations

from datetime import date, timedelta
from fractions import Fraction
import json
import unittest
from unittest import mock

from hestia import api_contract, db
from hestia.budget import analytics_core as core
from hestia.budget import analytics_views as views
from hestia.budget import money_flow, month_budget, own_transfers
from hestia.budget import store as budget_store
from hestia.budget.transfer_match import TransferInputError, TransferMatchLimitError
from tests.test_budget_month_result import (CATEGORIES, KINDS, SETTINGS, StoredCase, at, came, left, number, pair, row,
                                            salary, spend)

ANN, BOB, JOINT = ({"kind": "person", "name": "Ann"}, {"kind": "person", "name": "Bob"}, {"kind": "joint", "name": None})


def told(day, amount, account="daily", *, currency="PLN", reference_date=None):
    """The booked balance that the bank told on a day."""
    return {"account_id": account, "day": day, "currency": currency, "amount": amount,
            "reference_date": reference_date}


def cover(date_from, date_to, stamp=10.0):
    """The window of the last clean read."""
    return {"balances_at": stamp, "transactions_at": stamp, "date_from": date_from, "date_to": date_to}


def line(direction, kind, amount, count=1, *, category=None, account=None, account_kind=None):
    return direction, kind, category, account, account_kind, amount, count


def lines(part):
    return [tuple(item[field] for field in ("direction", "kind", "category_id", "account_id", "account_kind", "amount",
                                            "count")) for item in part["lines"]]


class FlowCase(unittest.TestCase):
    def flow(self, *rows, period="2026-12", today="2027-01-03", balances=(), transfers=(), kinds=KINDS, selected=None,
             closed=(), holders=None, currency="PLN", coverages=None, fetched=None, unresolved=None):
        """The money flow. The accounts in ``kinds`` that aren't in ``selected`` are known, but not selected."""
        holders = holders or {}
        coverages = coverages or {}
        fetched = fetched or {}
        unresolved = unresolved or {}
        flow = money_flow.MoneyFlow(
            owner="owner", period=period, evaluated_at=at(today), settings=SETTINGS,
            accounts=[{"id": name, "kind": kind or "unknown", "kind_confirmed_at": kind and 1.0}
                      for name, kind in kinds.items()],
            selected=[{"id": name, "bank_name": "Example Bank", "product": None, "masked_suffix": "0001",
                       "currency": currency, "holder": holders.get(name), "closed": name in closed,
                       "ledger_coverage": coverages.get(name), "transactions_fetched_at": fetched.get(name),
                       "unresolved": unresolved.get(name, [])}
                      for name in kinds if selected is None or name in selected],
            identities={name: [number(name)] for name in kinds}, transfers=transfers, categories=CATEGORIES)
        result = flow.evaluate(rows, balances)
        api_contract.BudgetAnalyticsMoneyFlow.model_validate(json.loads(json.dumps(result)))
        for account in result["accounts"]:
            self.assert_adds_up(account)
        return result

    def assert_adds_up(self, account):
        """Nothing gets lost: the lines are the money in and out, and they lead from one balance to the other."""
        for direction in ("in", "out"):
            self.assertEqual(sum(Fraction(item["amount"]) for item in account["lines"]
                                 if item["direction"] == direction), Fraction(account["money_" + direction]))
        if account["opening"] is not None and account["closing"] is not None:
            self.assertEqual(Fraction(account["opening"]) + Fraction(account["money_in"])
                             - Fraction(account["money_out"]) + Fraction(account["unexplained"] or "0"),
                             Fraction(account["closing"]))

    def account(self, result, name="daily", currency="PLN"):
        return next(item for item in result["accounts"] if (item["account_id"], item["currency"]) == (name, currency))

    def daily(self, *rows, **options):
        return self.account(self.flow(*rows, **options))

    def assert_part(self, part, **expected):
        self.assertEqual({field: part[field] for field in expected}, expected)


class BalanceTests(FlowCase):
    ROWS = (spend("40", "2026-11-28"), salary("5000", "2026-12-01"), spend("1200.50", "2026-12-05"),
            spend("99.50", "2026-12-31"), spend("10", "2027-01-02"))

    def test_the_payments_lead_from_one_balance_of_the_bank_to_the_other(self):
        account = self.daily(*self.ROWS, balances=[told("2026-11-30", "1000"), told("2026-12-31", "4700")])
        self.assert_part(account, opening="1000", money_in="5000", money_out="1300", closing="4700", check="matches",
                         unexplained="0", known_from=None)
        self.assertEqual(lines(account), [line("in", "income", "5000", category="cat-salary"),
                                          line("out", "spending", "1300", 2, category="cat-food")])
        self.assertEqual([item["name"] for item in account["lines"]], ["Salary", "Food"])

    def test_what_the_payments_do_not_explain_is_shown(self):
        for closing, missing in (("4670", "-30"), ("4712.5", "12.5")):
            with self.subTest(closing):
                account = self.daily(*self.ROWS, balances=[told("2026-11-30", "1000"), told("2026-12-31", closing)])
                self.assert_part(account, opening="1000", closing=closing, check="differs", unexplained=missing,
                                 known_from=None)

    def test_a_balance_counts_with_or_without_the_payments_of_its_day(self):
        # In the evening it has them, in the morning it doesn't. Some banks name an earlier day than that of the read.
        for label, balance in (("evening", told("2026-12-31", "4700")), ("morning", told("2026-12-31", "4799.5")),
                               ("after the weekend", told("2027-01-04", "4690")),
                               ("of an earlier day", told("2027-01-02", "4799.5", reference_date="2026-12-30")),
                               ("of a day to come", told("2026-12-31", "4700", reference_date="2027-01-04"))):
            with self.subTest(label):
                account = self.daily(*self.ROWS, today="2027-01-10", balances=[told("2026-11-30", "1000"), balance])
                self.assert_part(account, opening="1000", closing="4700", check="matches", unexplained="0")

    def test_the_reads_of_several_days_decide_together(self):
        # The balance of 30 November fits nothing. The others agree with the payments.
        account = self.daily(*self.ROWS, balances=[
            told("2026-11-29", "1000"), told("2026-11-30", "985"), told("2026-12-31", "4700"), told("2027-01-02", "4690")])
        self.assert_part(account, opening="1000", closing="4700", check="matches")

    def test_only_a_balance_from_the_last_day_on_checks_an_ended_month(self):
        # Between 27 and 31 December a payment can be missing, and nobody would see it.
        account = self.daily(*self.ROWS, balances=[told("2026-11-30", "1000"), told("2026-12-27", "4799.5")])
        self.assert_part(account, opening="1000", closing="4700", check="not_possible", unexplained=None)

    def test_the_running_month_is_checked_with_the_last_balance(self):
        # A payment can show up later than the balance that already has it, and one from tomorrow isn't there yet.
        rows = (*self.ROWS[:3], spend("60", "2026-12-14"), spend("5", "2026-12-16"))
        for day, amount, missing in (("2026-12-15", "4739.5", "0"), ("2026-12-13", "4799.5", "0"),
                                     ("2026-12-15", "4700", "-39.5")):
            with self.subTest(day=day, amount=amount):
                result = self.flow(*rows, period=None, today="2026-12-15",
                                   balances=[told("2026-11-30", "1000"), told(day, amount)])
                self.assert_part(result, period="2026-12", start="2026-12-01", end="2026-12-31", cutoff="2026-12-15")
                self.assert_part(self.account(result), money_out="1260.5", unexplained=missing)

    def test_in_the_first_days_of_a_month_only_its_own_balances_check_it(self):
        rows = spend("40", "2026-11-28"), salary("5000", "2026-12-01")
        for label, reads, closing, check, missing in (
                ("no balance of this month yet", (), "6000", "not_possible", None),
                ("a payment of 2 December is missing", (told("2026-12-03", "5877"),), "5877", "differs", "-123"),
                ("nothing is missing", (told("2026-12-01", "6000"),), "6000", "matches", "0")):
            with self.subTest(label):
                account = self.daily(*rows, period=None, today="2026-12-03",
                                     balances=[told("2026-11-30", "1000"), *reads])
                self.assert_part(account, opening="1000", closing=closing, check=check, unexplained=missing)

    def test_the_other_balances_say_which_payments_one_contains(self):
        # A standing order of 40 was paid on 28 November. The one of December is missing.
        rows = spend("40", "2026-11-28"), salary("5000", "2026-12-01"), spend("1300", "2026-12-05")
        account = self.daily(*rows, balances=[
            *(told(day, "1000") for day in ("2026-11-28", "2026-11-29", "2026-11-30")),
            *(told(day, "4660") for day in ("2026-12-31", "2027-01-01", "2027-01-02"))])
        self.assert_part(account, opening="1000", closing="4660", check="differs", unexplained="-40")

    def test_a_payment_that_is_missing_outside_the_month_does_not_count(self):
        before = told("2026-11-30", "1000"), told("2026-11-29", "1000"), told("2026-11-28", "1007")
        after = told("2026-12-31", "4700"), told("2027-01-01", "4693"), told("2027-01-02", "4683")
        for label, balances in (("29 November", (*before, told("2027-01-02", "4690"))),
                                ("1 January", (before[0], *after))):
            with self.subTest(label):
                self.assert_part(self.daily(*self.ROWS, balances=balances), opening="1000", closing="4700",
                                 check="matches", unexplained="0")

    def test_without_a_balance_close_by_the_payments_give_it(self):
        account = self.daily(*self.ROWS, balances=[told("2026-12-15", "4799.5")])
        self.assert_part(account, opening="1000", closing="4700", check="not_possible", unexplained=None,
                         known_from=None)
        account = self.daily(*self.ROWS)
        self.assert_part(account, opening=None, closing=None, check="not_possible", known_from=None)

    def test_an_account_without_payments_from_before_the_month(self):
        rows = (salary("5000", "2026-12-10"), spend("100", "2026-12-20"))
        # It was empty before the first payment, so it is new. Then nothing is missing.
        account = self.daily(*rows, balances=[told("2026-12-31", "4900")])
        self.assert_part(account, opening="0", closing="4900", check="not_possible", known_from=None)
        # It wasn't empty, so earlier payments can be missing, and nobody knows the balance at the start.
        account = self.daily(*rows, balances=[told("2026-12-31", "5400")])
        self.assert_part(account, opening=None, closing="5400", check="not_possible", known_from="2026-12-10")
        # Clean coverage lets a told boundary fill the missing one when payments exist (#714 finding 7).
        covered = self.flow(spend("200", "2026-12-10"), balances=[told("2026-12-31", "1500")],
                            coverages={"daily": cover("2026-12-01", "2027-01-01")}, fetched={"daily": 10.0})
        self.assert_part(self.account(covered), opening="1700", closing="1500", check="not_possible", known_from=None)
        jan_only = self.flow(spend("50", "2027-01-02"), balances=[told("2026-11-30", "1000")],
                             coverages={"daily": cover("2026-12-01", "2027-01-01")}, fetched={"daily": 10.0})
        self.assert_part(self.account(jan_only), opening="1000", closing="1000", check="not_possible", known_from=None)
        # Fail closed when coverage misses the start, balances disagree, or neither boundary is told.
        partial = self.flow(spend("200", "2026-12-10"), balances=[told("2026-12-31", "1500")],
                            coverages={"daily": cover("2026-12-05", "2027-01-01")}, fetched={"daily": 10.0})
        self.assert_part(self.account(partial), opening=None, closing="1500", known_from="2026-12-10")
        disagree = self.flow(spend("200", "2026-12-10"),
                             balances=[told("2026-12-15", "1200"), told("2026-12-31", "1500")],
                             coverages={"daily": cover("2026-12-01", "2027-01-01")}, fetched={"daily": 10.0})
        self.assert_part(self.account(disagree), opening=None, closing="1500", known_from="2026-12-10")
        stale_read = self.flow(spend("200", "2026-12-10"), balances=[told("2026-12-15", "1500")],
                               coverages={"daily": cover("2026-12-01", "2027-01-01")}, fetched={"daily": 10.0})
        self.assert_part(self.account(stale_read), opening=None, closing="1500", known_from=None)
        # The bank's balance from before the month shows that nothing is missing.
        account = self.daily(*rows, balances=[told("2026-11-30", "500"), told("2026-12-31", "5400")])
        self.assert_part(account, opening="500", closing="5400", check="matches", known_from=None)

    def test_an_account_without_any_payment(self):
        account = self.daily(balances=[told("2026-11-30", "7"), told("2026-12-31", "7")])
        self.assert_part(account, opening="7", closing="7", money_in="0", money_out="0", check="matches", lines=[])
        account = self.account(self.flow(currency=None), currency=None)
        self.assert_part(account, opening=None, closing=None, check="not_possible", known_from=None, lines=[])

    def test_every_currency_has_its_own_row(self):
        result = self.flow(spend("10", "2026-12-05"), row("eur", "3", "2026-12-06", kind="expense", currency="EUR"),
                           balances=[told("2026-12-31", "2", currency="USD")])
        self.assertEqual([(item["currency"], item["money_out"], item["closing"]) for item in result["accounts"]
                          if item["account_id"] == "daily"], [("EUR", "3", None), ("PLN", "10", None), ("USD", "0", "2")])

    def test_a_month_in_the_future_is_refused(self):
        with self.assertRaises(month_budget.MonthInputError):
            self.flow(period="2027-02")


class LineTests(FlowCase):
    def test_a_transfer_names_the_other_account(self):
        result = self.flow(left("300", "2026-12-02", names="savings"), came("300", "2026-12-04", "savings"),
                           left("70", "2026-12-05", names="broker"), left("50", "2026-12-06"),
                           selected=("daily", "savings"))
        self.assertEqual(lines(self.account(result)), [
            line("out", "own_transfer", "300", account="savings", account_kind="savings"),
            # The other account is known, but its payments aren't.
            line("out", "own_transfer", "70", account_kind="other"),
            line("out", "set_aside", "50")])
        self.assertEqual(lines(self.account(result, "savings")),
                         [line("in", "own_transfer", "300", account="daily", account_kind="current")])
        self.assertFalse(result["transfer_scan_limited"])

    def test_a_refund_of_the_same_amount_is_not_the_other_side(self):
        refund = row("refund", "200", "2026-12-11", "joint", credit=True, kind="refund", category_id="cat-food")
        self.assertEqual(lines(self.daily(left("200", "2026-12-10"), refund)), [line("out", "set_aside", "200")])

    def test_the_owners_decision_comes_first(self):
        debit, credit = left("300", "2026-12-02"), came("300", "2026-12-02", "joint")
        other = came("300", "2026-12-02", "savings")
        result = self.flow(debit, credit, other, transfers=[pair(debit, credit)])
        self.assertEqual(lines(self.account(result)),
                         [line("out", "own_transfer", "300", account="joint", account_kind="current")])
        self.assertEqual(lines(self.account(result, "savings")), [line("in", "unclassified", "300")])

    def test_what_the_budget_counts_keeps_its_kind(self):
        account = self.daily(
            salary("5000", "2026-12-01"), row("back", "15", "2026-12-06", credit=True, kind="refund", category_id="cat-food"),
            row("gift", "80", "2026-12-07", credit=True, kind="income", category_id="cat-gift"), came("20", "2026-12-08"),
            spend("200", "2026-12-09", names="savings"), spend("30", "2026-12-10", category=None))
        self.assertEqual(lines(account), [
            line("in", "income", "5000", category="cat-salary"), line("in", "income", "80", category="cat-gift"),
            line("in", "unclassified", "20"), line("in", "refund", "15", category="cat-food"),
            line("out", "spending", "200", category="cat-food"), line("out", "spending", "30")])

    def test_a_card_is_an_account_of_its_own(self):
        repayment = left("500", "2026-12-05", text="SPLATA KARTY KREDYTOWEJ")
        self.assertTrue(core.is_bank_card_repayment(repayment["payload"], {}))
        result = self.flow(repayment, spend("120", "2026-12-10", account="card"),
                           balances=[told("2026-11-30", "9000", "card"), told("2026-12-31", "8880", "card")])
        self.assertEqual(lines(self.account(result)), [line("out", "own_transfer", "500", account_kind="credit_card")])
        card = self.account(result, "card")
        self.assertEqual(lines(card), [line("out", "spending", "120", category="cat-food")])
        self.assert_part(card, kind="credit_card", opening=None, closing=None, check="not_possible", unexplained=None)

    def test_too_many_equal_payments_leave_only_what_is_certain(self):
        rows = left("300", "2026-12-02", names="savings"), came("300", "2026-12-02", "savings")
        for error in (TransferMatchLimitError, TransferInputError):
            with self.subTest(error.__name__), mock.patch.object(own_transfers, "match_transfers", side_effect=error):
                result = self.flow(*rows)
                self.assertTrue(result["transfer_scan_limited"])
                self.assertEqual(lines(self.account(result)),
                                 [line("out", "own_transfer", "300", account="savings", account_kind="savings")])
                self.assertEqual(lines(self.account(result, "savings")), [line("in", "unclassified", "300")])

    def test_a_closed_account_is_listed_as_long_as_the_month_needs_it(self):
        def listed(*rows, **options):
            return {item["account_id"] for item in self.flow(*rows, closed=("savings",), **options)["accounts"]}

        everything = set(KINDS)
        self.assertEqual(listed(spend("5", "2026-12-05")), everything - {"savings"})
        self.assertEqual(listed(came("5", "2026-12-05", "savings")), everything)
        # The payment names it, or its other side was booked in the next month.
        self.assertEqual(listed(left("5", "2026-12-05", names="savings")), everything)
        self.assertEqual(listed(left("5", "2026-12-31"), came("5", "2027-01-02", "savings", names="daily")), everything)

    def test_one_sided_naming_and_month_end_chains_pair_their_transfers(self):
        late = (left("700", "2026-12-10"), came("700", "2026-12-18", "savings", names="daily"))
        for options in ({}, {"transfers": [pair(*late, "rejected")]}):
            with self.subTest(options=options):
                found = self.flow(*late, **options)
                self.assertEqual(lines(self.account(found)),
                                 [line("out", "own_transfer", "700", account="savings", account_kind="savings")])
                self.assertEqual(lines(self.account(found, "savings")),
                                 [line("in", "own_transfer", "700", account="daily", account_kind="current")])
        chain = (left("700", "2026-12-15", names="savings"), came("700", "2026-12-20", "savings"),
                 left("700", "2026-12-26", names="savings"), came("700", "2027-01-03", "savings"))
        january = self.flow(*chain, period="2027-01", today="2027-01-10", selected=("daily", "savings"))
        self.assertEqual(lines(self.account(january)), [])
        self.assertEqual(lines(self.account(january, "savings")),
                         [line("in", "own_transfer", "700", account="daily", account_kind="current")])

    def test_mutual_names_and_unbudgeted_deferrals_in_money_flow(self):
        rows = (spend("555", "2026-08-10"), left("888", "2026-08-11", names="savings"),
                came("888", "2026-08-12", "savings", names="daily"),
                left("700", "2026-12-10", "daily", names="savings"), came("700", "2026-12-10", "savings"),
                came("700", "2026-12-12", "savings", names="daily"), left("700", "2026-12-10", "joint"))
        built = []
        real_build = own_transfers.OwnTransfers._build

        def spy(transfers_self, row_item, **kwargs):
            built.append((kwargs["day"], kwargs["amount"]))
            return real_build(transfers_self, row_item, **kwargs)

        with mock.patch.object(own_transfers.OwnTransfers, "_build", spy):
            found = self.flow(*rows)
        self.assertEqual(lines(self.account(found, "joint")),
                         [line("out", "own_transfer", "700", account="savings", account_kind="savings")])
        self.assertEqual({day[:7] for day, _ in built}, {"2026-12"})


class HolderTests(FlowCase):
    HOLDERS = {"daily": ANN, "savings": ANN, "card": ANN, "deposit": BOB, "joint": JOINT}

    def total(self, result, holder, currency="PLN"):
        totals = next(item["totals"] for item in result["holders"] if item["holder"] == holder)
        return next(item for item in totals if item["currency"] == currency)

    def test_the_accounts_of_each_holder_together(self):
        rows = (salary("5000", "2026-12-01"), left("300", "2026-12-02", names="savings"),
                came("300", "2026-12-02", "savings", names="daily"), left("400", "2026-12-03", names="joint"),
                came("400", "2026-12-03", "joint", names="daily"), spend("120", "2026-12-10", account="card"),
                spend("60", "2026-03-10", account="card"), spend("40", "2026-01-01"), came("9", "2026-01-01", "savings"))
        result = self.flow(*rows, holders=self.HOLDERS, balances=[
            told("2025-12-30", "140"), told("2026-11-30", "100"), told("2026-12-31", "4395"),
            told("2026-11-30", "9", "savings"), told("2026-12-31", "309", "savings")])
        self.assertEqual([item["holder"] for item in result["holders"]], [JOINT, ANN, BOB, None])
        ann = self.total(result, ANN)
        self.assertEqual(lines(ann), [
            line("in", "income", "5000", category="cat-salary"),
            line("out", "own_transfer", "400", account="joint", account_kind="current"),
            line("out", "own_transfer", "300", account="savings", account_kind="savings")])
        self.assert_part(ann, money_in="5000", money_out="700", unexplained="-5")
        self.assertEqual(ann["month"], {"since": "2026-12-01", "current": "4295", "savings": "300", "other": None,
                                        "card_debt": "120", "complete": True})
        # The first card payment is from March, so earlier ones can be missing.
        self.assertEqual(ann["year"], {"since": "2026-01-01", "current": "4255", "savings": "309", "other": None,
                                       "card_debt": "180", "complete": False})
        joint = self.total(result, JOINT)
        self.assertEqual((joint["month"]["current"], joint["month"]["complete"]), ("400", False))
        self.assertEqual(self.total(result, BOB)["month"], {"since": "2026-12-01", "current": None, "savings": None,
                                                            "other": None, "card_debt": None, "complete": False})

    def test_a_transfer_between_two_current_accounts_of_one_holder_is_not_listed(self):
        rows = left("400", "2026-12-31", names="joint"), came("400", "2027-01-02", "joint", names="daily")
        same = left("50", "2026-12-03", names="joint"), came("50", "2026-12-03", "joint", names="daily")
        total = self.total(self.flow(*same), None)
        self.assert_part(total, lines=[], money_in="0", money_out="0")
        # The other side is in January, so in December the money is on its way.
        total = self.total(self.flow(*rows, *same), None)
        self.assertEqual(lines(total), [line("out", "own_transfer", "400", account="joint", account_kind="current")])
        self.assertEqual((total["month"]["current"], total["unexplained"]), ("-400", "0"))
        # If the budget counts one side, both stay, because leaving one out would hide spending.
        counted = spend("50", "2026-12-03", names="joint"), came("50", "2026-12-03", "joint", names="daily")
        total = self.total(self.flow(*counted), None)
        self.assertEqual(lines(total), [
            line("in", "own_transfer", "50", account="daily", account_kind="current"),
            line("out", "spending", "50", category="cat-food")])

    def test_other_accounts_and_an_unknown_currency(self):
        rows = spend("40", "2025-12-01"), left("25", "2025-12-01", "broker"), came("65", "2026-12-04", "broker"), came(
            "10", "2026-12-04", "new"), came("1", "2025-12-01", "new")
        kinds = {name: KINDS[name] for name in ("daily", "broker", "new")}
        total = self.total(self.flow(*rows, kinds=kinds), None)
        self.assertEqual(total["month"], {"since": "2026-12-01", "current": "0", "savings": None, "other": "75",
                                          "card_debt": None, "complete": True})
        self.assertEqual(total["year"]["other"], "75")
        # The savings account can have money in this currency, and nobody knows it.
        result = self.flow(*rows, kinds=kinds | {"savings": "savings"}, currency=None)
        self.assertEqual(self.account(result, "savings", None)["check"], "not_possible")
        self.assert_part(self.total(result, None)["month"], savings=None, complete=False)

    def test_covered_unused_card_and_late_first_payment_are_complete(self):
        kinds = {"daily": "current", "card": "credit_card"}
        holders = {"daily": ANN, "card": ANN}
        daily_balances = [told("2025-12-30", "100"), told("2026-11-30", "100"), told("2026-12-31", "100")]
        # Unused card with a clean sync covering the full year does not make month or year incomplete.
        unused = self.flow(kinds=kinds, holders=holders, balances=daily_balances,
                           coverages={"card": cover("2025-12-26", "2027-01-01")}, fetched={"card": 10.0})
        ann = self.total(unused, ANN)
        self.assert_part(ann["month"], card_debt=None, complete=True)
        self.assert_part(ann["year"], card_debt=None, complete=True)
        self.assertIsNone(self.account(unused, "card")["known_from"])
        # First payment after since is still complete when the clean sync covered since..cutoff.
        late = self.flow(spend("180", "2026-03-10", account="card"), kinds=kinds, holders=holders,
                         balances=daily_balances, coverages={"card": cover("2025-12-26", "2027-01-01")},
                         fetched={"card": 10.0})
        self.assert_part(self.total(late, ANN)["year"], card_debt="180", complete=True)
        # First payment mid-month clears known_from when the whole month is covered, and keeps it when not.
        mid_month = self.flow(spend("40", "2026-12-10", account="card"), kinds=kinds, holders=holders,
                              balances=daily_balances, coverages={"card": cover("2026-12-01", "2027-01-01")},
                              fetched={"card": 10.0})
        self.assertIsNone(self.account(mid_month, "card")["known_from"])
        self.assert_part(self.total(mid_month, ANN)["month"], card_debt="40", complete=True)
        self.assert_part(self.total(mid_month, ANN)["year"], card_debt="40", complete=False)
        partial_month = self.flow(spend("40", "2026-12-10", account="card"), kinds=kinds, holders=holders,
                                  balances=daily_balances, coverages={"card": cover("2026-12-05", "2027-01-01")},
                                  fetched={"card": 10.0})
        self.assertEqual(self.account(partial_month, "card")["known_from"], "2026-12-10")
        self.assert_part(self.total(partial_month, ANN)["month"], card_debt="40", complete=False)
        # Fail closed when stale, mismatched, missing stamp, or carrying unresolved rows.
        for label, extra in (
                ("stale date_to", {"coverages": {"card": cover("2025-12-26", "2026-12-20")}, "fetched": {"card": 10.0}}),
                # A read on the last day can miss what was booked later that day.
                ("read on the last day", {"coverages": {"card": cover("2025-12-26", "2026-12-31")},
                                          "fetched": {"card": 10.0}}),
                ("mismatched stamp", {"coverages": {"card": cover("2025-12-26", "2027-01-01")}, "fetched": {"card": 9.0}}),
                ("missing stamp", {"coverages": {"card": cover("2025-12-26", "2027-01-01")}, "fetched": {"card": None}}),
                ("unresolved row", {"coverages": {"card": cover("2025-12-26", "2027-01-01")}, "fetched": {"card": 10.0},
                                    "unresolved": {"card": [{"credit_debit_indicator": "DBIT"}]}})):
            with self.subTest(label):
                failed = self.flow(kinds=kinds, holders=holders, balances=daily_balances, **extra)
                self.assert_part(self.total(failed, ANN)["month"], card_debt=None, complete=False)
                self.assert_part(self.total(failed, ANN)["year"], card_debt=None, complete=False)

    def test_on_the_last_day_of_the_running_month_a_read_of_that_day_is_enough(self):
        result = self.flow(kinds={"card": "credit_card"}, period=None, today="2026-12-31",
                           coverages={"card": cover("2025-12-31", "2026-12-31")}, fetched={"card": 10.0})
        self.assert_part(self.total(result, None)["month"], card_debt=None, complete=True)

    def test_a_clean_read_proves_nothing_if_the_balances_show_a_missing_payment(self):
        def savings(*rows, balances, today="2027-01-03"):
            result = self.flow(*rows, kinds={"savings": "savings"}, today=today, balances=[
                told(day, amount, "savings") for day, amount in balances],
                coverages={"savings": cover("2025-12-26", "2027-01-01")}, fetched={"savings": 10.0})
            total = self.total(result, None)
            return (total["month"]["savings"], total["month"]["complete"], total["year"]["complete"],
                    self.account(result, "savings")["known_from"])

        interest = came("500", "2026-12-20", "savings")
        for label, rows, balances, expected in (
                ("no balance", (), (), (None, True, True, None)),
                ("nothing changed", (), (("2026-12-10", "1000"), ("2026-12-31", "1000")), (None, True, True, None)),
                ("500 came in", (), (("2026-12-10", "1000"), ("2026-12-31", "1500")), (None, False, False, None)),
                ("500 came in before the first balance of the month", (),
                 (("2026-11-28", "1000"), ("2026-12-10", "1500")), (None, False, False, None)),
                ("the payment explains it", (interest,), (("2026-12-10", "1000"), ("2026-12-31", "1500")),
                 ("500", True, True, None)),
                ("the payment explains only a part", (interest,), (("2026-12-10", "1000"), ("2026-12-31", "1600")),
                 ("500", False, False, "2026-12-20")),
                ("only January's payment is missing", (),
                 (("2026-12-10", "1000"), ("2026-12-31", "1000"), ("2027-01-02", "900")), (None, True, True, None)),
                ("the payment can be of either month", (), (("2026-12-10", "1000"), ("2027-01-02", "900")),
                 (None, False, False, None)),
                # It was missing before December, so the month is complete and the year isn't.
                ("an earlier payment is missing", (),
                 (("2026-10-10", "1000"), ("2026-12-10", "1500"), ("2026-12-31", "1500")), (None, True, False, None))):
            with self.subTest(label):
                self.assertEqual(savings(*rows, balances=balances), expected)


class StoredFlowTests(StoredCase):
    def balance(self, name, day, amount, balance_type="ITBD", currency="PLN"):
        with self.sessions.begin() as session:
            session.add(db.BudgetBalanceDay(account_id=self.accounts[name], day=day, balance_type=balance_type,
                                            currency=currency, amount=amount, reference_date=None, fetched_at=1.0))

    def read(self, period="2026-12"):
        result = self.store.money_flow("owner", period=period)
        api_contract.BudgetAnalyticsMoneyFlow.model_validate(json.loads(json.dumps(result)))
        return result

    def test_the_ledger_and_the_daily_balances_of_the_bank(self):
        for day, amount, kind in (("2026-11-30", "3000", "ITBD"), ("2026-12-31", "650", "ITBD"),
                                  ("2026-12-31", "1", "ITAV")):
            self.balance("a", day, amount, kind)
        result = self.read()
        account = next(item for item in result["accounts"] if item["account_id"] == self.accounts["a"])
        self.assertEqual({field: account[field] for field in ("opening", "money_in", "money_out", "closing", "check")},
                         {"opening": "3000", "money_in": "8000", "money_out": "10350", "closing": "650", "check": "matches"})
        self.assertEqual([(item["kind"], item["name"], item["account_id"], item["amount"]) for item in account["lines"]], [
            ("income", "Synthetic salary", None, "8000"), ("spending", "Synthetic food", None, "8350"),
            ("own_transfer", None, self.accounts["b"], "2000")])
        self.assertEqual(self.read(None)["period"], "2027-01")

    def test_accounts_that_are_closed_or_not_selected(self):
        def listed(period="2026-12"):
            return {item["account_id"]: item for item in self.read(period)["accounts"]}

        a, b = self.accounts["a"], self.accounts["b"]
        self.account("b", closed=True)
        self.assertIn(b, listed())
        self.assertNotIn(b, listed("2026-11"))
        self.account("b", closed=False, enabled=False)
        views.clear_projection_cache()
        self.assertNotIn(b, listed())
        transfer = listed()[a]["lines"][-1]
        self.assertEqual((transfer["kind"], transfer["account_id"], transfer["account_kind"]), ("own_transfer", None, "savings"))

    def test_errors_have_the_codes_of_the_other_reads(self):
        self.assert_invalid(lambda: self.store.money_flow("owner", period="2027-02"))
        self.assert_invalid(lambda: self.store.money_flow("owner", period="2026"))
        for error, code, status in ((month_budget.MonthLimitError(), "budget_analytics_limit", 413),
                                    (month_budget.MonthDataError(), "budget_analytics_data_error", 500),
                                    (core.AnalyticsError(), "budget_analytics_data_error", 500),
                                    (core.AnalyticsError("budget_analytics_limit", 413), "budget_analytics_limit", 413)):
            with self.subTest(code=code), mock.patch.object(money_flow.MoneyFlow, "evaluate", side_effect=error):
                self.assert_invalid(lambda: self.store.money_flow("owner"), code=code, status=status)

    def test_the_first_days_of_a_year_know_the_balance_before_it(self):
        flow = money_flow.MoneyFlow(owner="owner", period="2027-01", evaluated_at=self.now, settings=None, accounts=(),
                                    selected=(), identities={}, transfers=(), categories=())
        self.assertEqual(flow.balances_since, (date(2027, 1, 1) - timedelta(days=6)).isoformat())

    def test_unused_card_uses_stored_ledger_coverage_and_fails_closed_on_unresolved(self):
        b = self.accounts["b"]
        self.balance("a", "2026-11-30", "3000")
        self.balance("a", "2026-12-31", "650")
        self.account("b", kind="credit_card", kind_confirmed_at=1.0)
        for unused in ("c", "d"):
            self.account(unused, enabled=False)
        coverage = {"balances_at": 10.0, "transactions_at": 10.0, "date_from": "2025-12-26", "date_to": "2027-01-01"}
        with self.sessions.begin() as session:
            session.merge(db.BudgetAccountDisplay(
                account_id=b, product="Synthetic Card", currency="PLN", masked_suffix="0009",
                source="api", observed_at=10.0, imported_at=10.0, digest="d" * 64))
            session.merge(db.BudgetComponent(account_id=b, operation="transactions", last_success=10.0))
            session.merge(db.AppMeta(key=budget_store.ledger_coverage_meta_key(b), value=json.dumps(coverage)))
        views.clear_projection_cache()
        result = self.read()
        card = next(item for item in result["accounts"] if item["account_id"] == b)
        self.assertIsNone(card["known_from"])
        total = next(item for item in result["holders"][0]["totals"] if item["currency"] == "PLN")
        self.assertEqual((total["month"]["card_debt"], total["month"]["complete"]), (None, True))
        self.assertEqual((total["year"]["card_debt"], total["year"]["complete"]), (None, False))  # a has no Jan 1 read
        with self.sessions.begin() as session:
            session.add(db.BudgetUnresolved(
                account_id=b, ordinal=0, payload_json=json.dumps({"credit_debit_indicator": "DBIT"}), observed_at=10.0))
        views.clear_projection_cache()
        total = next(item for item in self.read()["holders"][0]["totals"] if item["currency"] == "PLN")
        self.assertEqual((total["month"]["card_debt"], total["month"]["complete"]), (None, False))

    def test_unused_card_fails_closed_on_uncertain_tx_and_import_unresolved(self):
        b = self.accounts["b"]
        self.balance("a", "2026-11-30", "3000")
        self.balance("a", "2026-12-31", "650")
        self.account("b", kind="credit_card", kind_confirmed_at=1.0)
        for unused in ("c", "d"):
            self.account(unused, enabled=False)
        coverage = {"balances_at": 10.0, "transactions_at": 10.0, "date_from": "2025-12-26", "date_to": "2027-01-01"}
        with self.sessions.begin() as session:
            session.merge(db.BudgetAccountDisplay(
                account_id=b, product="Synthetic Card", currency="PLN", masked_suffix="0009",
                source="api", observed_at=10.0, imported_at=10.0, digest="d" * 64))
            session.merge(db.BudgetComponent(account_id=b, operation="transactions", last_success=10.0))
            session.merge(db.AppMeta(key=budget_store.ledger_coverage_meta_key(b), value=json.dumps(coverage)))
            session.add(db.BudgetTransaction(
                account_id=b, entry_reference="uncertain-ref", observed_at=10.0, uncertain=True,
                payload_json=json.dumps({"status": "BOOK", "amount": "12.00", "currency": "PLN",
                                         "credit_debit_indicator": "DBIT", "booking_date": "2026-12-10",
                                         "remittance_information": ["Synthetic"]}),
            ))
        views.clear_projection_cache()
        total = next(item for item in self.read()["holders"][0]["totals"] if item["currency"] == "PLN")
        self.assertEqual((total["month"]["card_debt"], total["month"]["complete"]), (None, False))

        with self.sessions.begin() as session:
            session.delete(session.get(db.BudgetTransaction, (b, "uncertain-ref")))
        views.clear_projection_cache()
        total = next(item for item in self.read()["holders"][0]["totals"] if item["currency"] == "PLN")
        self.assertEqual((total["month"]["card_debt"], total["month"]["complete"]), (None, True))

        with self.sessions.begin() as session:
            session.add(db.BudgetImportBatch(
                id="batch-1", fingerprint="f" * 64, account_id=b, fetched_at=10.0, imported_at=10.0, report_json="{}"))
            session.flush()
            session.add(db.BudgetImportUnresolved(
                batch_id="batch-1", ordinal=0, reason="invalid", payload_json=json.dumps({"amount": "12.00"})))
        views.clear_projection_cache()
        total = next(item for item in self.read()["holders"][0]["totals"] if item["currency"] == "PLN")
        self.assertEqual((total["month"]["card_debt"], total["month"]["complete"]), (None, False))


if __name__ == "__main__":
    unittest.main()
