"""The month that an income counts towards, chosen by the owner or suggested by Hestia (#562). Synthetic data only."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy.exc import IntegrityError

from hestia import api_contract, db, web
from hestia.budget import analytics_views as views
from hestia.budget import month_budget
from hestia.budget.analytics_core import AnalyticsError, financial_fingerprint
from hestia.budget.config import BudgetConfigError
from hestia.budget.normalize import AccountSnapshot, Snapshot
from tests import test_budget_analytics_api as analytics_api_tests
from tests import test_budget_api as fixture
from tests import test_budget_cashflow as flow
from tests import test_budget_money as overview
from tests.migration_head import HEAD
from tests.test_budget_analytics_store import AnalyticsCase
from tests.test_budget_analytics_views import ProjectionCase
from tests.test_budget_month import _tx
from tests.test_budget_month_result import ResultCase, at, moving, number, spend
from tests.test_budget_store import transaction

# A salary of 8000 comes on the 28th. From the 26th on, an income is for the next month.
SETTINGS = month_budget.MonthBudgetSettings(income_category_ids=("cat-salary",), income_window_start_day=26)
TWO_KINDS = month_budget.MonthBudgetSettings(income_category_ids=("cat-gift", "cat-salary"), income_window_start_day=26)
SALARY, EARLY = "2026-11-27", "2026-12-23"


def annotated(chosen=None, stale=False, label=None):
    return {"version": 1 if chosen or stale or label else 0, "mode": "auto", "category_id": None, "kind": "auto",
            "stale": stale, "label": label, "budget_period": chosen}


def paid(day, amount="8000", payer="Synthetic Employer", *, account="daily", chosen=None, stale=False,
         category="cat-salary", kind="income", label=None, source=()):
    """A booked income. ``chosen`` is the month that the owner picked for it, ``label`` marks it as one-off.
    ``source`` has the identifiers of the payer's bank account."""
    return _tx(account, f"{payer}-{day}-{amount}", amount=amount, direction="CRDT", booking_date=day, kind=kind,
               category_id=category, metadata={"debtor_name": payer, "debtor_accounts": list(source)},
               annotation=annotated(chosen, stale, label), observed_at=at("2026-09-01"))


USUAL = (paid("2026-10-28"), paid(SALARY))


class IncomeMonthCase(ResultCase):
    def evaluate(self, *rows, settings=SETTINGS, charts=True, **options):
        return super().evaluate(*rows, settings=settings, charts=charts, **options)

    def income(self, *rows, today="2027-01-03", months=("2026-11", "2026-12", "2027-01")):
        """The booked income of each month."""
        return [self.evaluate(*rows, today=today, period=month)["summary"]["start_budget"] for month in months]


class ChosenMonthTests(IncomeMonthCase):
    def test_an_early_and_a_late_salary_move_and_come_back(self):
        for name, rows, chosen, automatic, moved in (
            ("early", lambda chosen: (*USUAL, paid(EARLY, "8100", chosen=chosen)), "2027-01",
             ["8000", "16100", "0"], ["8000", "8000", "8100"]),
            ("late", lambda chosen: (paid("2026-10-24"), paid("2026-11-26", "8100", chosen=chosen), paid("2026-12-24")),
             "2026-11", ["0", "16100", "0"], ["8100", "8000", "0"]),
        ):
            with self.subTest(name):
                self.assertEqual(self.income(*rows(None)), automatic)
                self.assertEqual(self.income(*rows(chosen)), moved)

    def test_a_changed_payment_goes_back_to_the_month_of_its_date(self):
        moved = paid(EARLY, chosen="2027-01", stale=True)
        self.assertEqual(self.income(*USUAL, moved), ["8000", "16000", "0"])

    def test_only_the_budget_income_moves(self):
        gift = paid(EARLY, "50", chosen="2027-01", category="cat-food")
        refund = paid(EARLY, "50", chosen="2027-01", category="cat-food", kind="refund")
        before = self.evaluate(*USUAL, period="2026-12")
        self.assertEqual(self.evaluate(*USUAL, gift, period="2026-12")["summary"], before["summary"])
        self.assertEqual(self.evaluate(*USUAL, refund, period="2026-12")["summary"]["spent"], "-50")

    def test_the_history_shows_the_income_in_the_chosen_month(self):
        def history(chosen):
            rows = [*USUAL, paid(EARLY, chosen=chosen)]
            series = month_budget.evaluate_monthly_budget_charts(
                owner="owner", period="2027-01", currency="PLN", evaluated_at=at("2027-01-03"), transactions=rows,
                transfers=(), scan_limited=False, categories=[{"id": name, "name": name} for name in
                                                              ("cat-gift", "cat-salary")],
                rules=(), identities={"daily": []}, limits=(), account_component_timestamps={"daily": at("2027-01-03")},
                account_kinds={}, settings=SETTINGS, history=6, one_off_secret=b"synthetic")["series"]
            return [json.dumps(series).count(f'"{amount}"') for amount in ("16000", "8000")]

        self.assertGreater(history(None)[0], 0)
        self.assertEqual(history("2027-01")[0], 0)
        self.assertGreater(history("2027-01")[1], history(None)[1])


class ExpectedIncomeTests(IncomeMonthCase):
    def expected(self, *rows, today):
        found = self.evaluate(*rows, today=today)["expected_income"]
        return found["total"], [(item["amount"], item["expected_date"]) for item in found["items"]]

    def test_an_early_salary_is_not_expected_again(self):
        # Two payments for December and none for January make two salaries seem to be missing.
        self.assertEqual(self.expected(*USUAL, paid(EARLY), today="2027-01-03")[0], "16000")
        self.assertEqual(self.expected(*USUAL, paid(EARLY, chosen="2027-01"), today="2027-01-03"), ("0", []))

    def test_an_unusual_pay_day_does_not_become_the_usual_one(self):
        moved = paid(EARLY, chosen="2027-01")
        self.assertEqual(self.expected(*USUAL, moved, today="2027-01-30"), ("0", []))
        self.assertEqual(self.expected(*USUAL, moved, today="2027-02-01"), ("8000", [("8000", "2027-01-27")]))
        # Another payer's date says nothing about it. Without an ordinary payment it is the nearest day of the window.
        other = paid("2026-11-29", payer="Synthetic Office")
        self.assertEqual(self.expected(other, moved, today="2027-02-01"), ("8000", [("8000", "2027-01-26")]))
        late = paid("2026-12-27", chosen="2026-12")
        self.assertEqual(self.expected(late, today="2027-01-03"), ("8000", [("8000", "2027-01-25")]))


class CompleteIncomeTests(IncomeMonthCase):
    """Whether January's income is complete on the 5th (#768). The salary for it came on 28 December."""
    NOW = paid("2026-12-28")
    OFFICE = "Synthetic Office"

    def check(self, cases):
        for name, rows, expected in cases:
            with self.subTest(name):
                found = self.evaluate(*rows, today="2027-01-05")["expected_income"]
                self.assertEqual((found["status"], found["total"]), expected)

    def test_an_extra_payment_leaves_nothing_open(self):
        second = (paid("2026-11-10", "1500"), paid("2026-12-10", "1500"))
        self.check((name, rows, ("none", "0")) for name, rows in (
            ("an extra payment last month", (*USUAL, paid("2026-12-10", "1500"), self.NOW)),
            ("an extra payment this month", (*USUAL, self.NOW, paid("2027-01-04", "1500"))),
            ("the salary again and another payer", (*USUAL, self.NOW, paid("2027-01-04", "1500", self.OFFICE))),
            ("the salary again and no payer's name", (*USUAL, self.NOW, paid("2027-01-04", "1500", None))),
            ("the salary again and another account", (*USUAL, self.NOW, paid("2027-01-04", "1500", account="joint"))),
            ("two payments every month, both are here", (*USUAL, *second, self.NOW, paid("2027-01-04", "1500"))),
        ))

    def test_a_payment_that_may_be_missing_keeps_the_warning(self):
        two = (*USUAL, paid("2026-11-10", "1500"), paid("2026-12-10", "1500"))
        elsewhere = (paid(SALARY), paid(SALARY, "3000", account="joint"), paid("2026-12-28", account="savings"))
        self.check((
            ("one of two regular payments", (*two, self.NOW), ("partial", None)),
            ("one of two, without an older month", (*two[1:2], *two[3:], self.NOW), ("partial", None)),
            ("none of two", two, ("partial", "9500")),
            ("one payment instead of two accounts", elsewhere, ("partial", None)),
            ("only another payer", (*USUAL, paid("2026-12-28", payer=self.OFFICE)), ("partial", None)),
            ("nobody's name is known", (paid(SALARY, payer=None),), ("partial", "8000")),
        ))

    def test_a_payer_with_a_new_name_is_known_by_the_bank_account(self):
        # Since November the bank adds an address to the employer's name. In December the employer paid a bonus.
        payroll = number("payroll"), {"scheme": "BBAN", "identification": "0000-PAYROLL"}
        benefits, other = [number("benefits")], [number("other")]
        old, full, club = self.OFFICE, f"{self.OFFICE} PL 00-001 Town Main Street 1", "Synthetic Club"

        def rows(*others, payer=old, source=payroll, now=payroll, **options):
            return (paid("2026-10-28", payer=payer, source=source, **options),
                    paid(SALARY, payer=full, source=payroll), paid("2026-12-10", "1500", full, source=benefits),
                    paid("2026-12-28", payer=full, source=now), *others)

        def second(payer, source):
            """Another payment in the window before the last one."""
            return rows(paid("2026-11-10", "1500", payer, source=source))

        def every_month(payer):
            return [paid(day, "900", payer, source=payroll) for day in ("2026-11-28", "2026-12-29")]

        self.check((name, found, ("none", "0")) for name, found in (
            ("the same account", rows()),
            ("only one of its identifiers", rows(source=payroll[1:])),
            ("another spelling of it", rows(source=[{"scheme": "iban", "identification": "synthetic payroll"}])),
            # Nothing from the second account this month, so nobody knows whether that was the same payer.
            ("somebody else's old payment", rows(paid("2026-11-10", "1500", club, source=benefits), payer=full)),
        ))
        self.check((name, found, ("partial", None)) for name, found in (
            ("another account", rows(source=other)),
            ("no account", rows(source=())),
            ("no usable account", rows(source=[{"scheme": "IBAN", "identification": "?"}])),
            ("no name", rows(payer=None)),
            ("the account doesn't pay any more", rows(now=other)),
            ("it paid into another account", rows(account="joint")),
            ("the old name is still there", rows(*every_month(old))),
            ("another payer uses the account too", rows(*every_month(club))),
            # The payer paid twice in each window before, and only once now.
            ("both payments under the old name", second(old, benefits)),
            ("both under the old name, one from an unknown account", second(old, other)),
            ("one under each name", second(full, benefits)),
            ("both under an old name, but not the same one", second(club, benefits)),
        ))

    def test_the_other_payers_are_judged_on_their_own(self):
        # The employer's extra payment is settled. The office paid twice each month and only once now.
        office = [paid(day, "900", self.OFFICE) for day in ("2026-10-29", "2026-11-12", "2026-11-28", "2026-12-12")]
        extra = (*USUAL, paid("2026-12-10", "1500"), self.NOW)
        self.check((
            ("the office has paid nothing", (*extra, *office), ("partial", None)),
            ("the office has paid once", (*extra, *office, paid("2026-12-29", "900", self.OFFICE)), ("partial", None)),
            ("the office paid once before, and not yet now", (*extra, office[2]), ("estimated", "900")),
        ))

    def test_a_settled_payer_paying_extra_into_another_account_keeps_other_estimates(self):
        # Office paid 5000 on daily in both prior and current windows (matched in Step 1) and an extra 700 on joint.
        # Tenant has not paid yet this window (#785 Case 2).
        tenant = (paid("2026-12-09", "1200", "Synthetic Tenant"),)
        matched_office = (paid("2026-11-28", "5000", self.OFFICE), paid("2026-12-28", "5000", self.OFFICE))
        extra_other_account = paid("2027-01-02", "700", self.OFFICE, account="joint")
        # A payer who paid two windows ago (not last window) stays partial.
        older_only = (paid("2026-10-28", "400", "Synthetic Old"), paid("2027-01-02", "400", "Synthetic Old"))
        self.check((
            ("extra payment into another account after same-account match",
             (*tenant, *matched_office, extra_other_account), ("estimated", "1200")),
            ("older-only payer does not slip through",
             (*tenant, *matched_office, *older_only), ("partial", None)),
        ))

    def test_a_salary_that_came_early_keeps_the_warning(self):
        # Two salaries in December's window. In December nothing is open, in January both seem to be missing.
        for today, total in (("2026-12-24", None), ("2027-01-05", "16000")):
            with self.subTest(today):
                found = self.evaluate(*USUAL, paid(EARLY), today=today)["expected_income"]
                self.assertEqual((found["status"], found["total"]), ("partial", total))

    def test_a_one_off_payment_says_nothing_about_the_next_month(self):
        def bonus(day, amount="1500", **options):
            return paid(day, amount, label="Synthetic bonus", **options)

        self.check((
            ("last month, and the salary is here", (*USUAL, bonus("2026-12-10"), self.NOW), ("none", "0")),
            ("last month, and the salary isn't here", (*USUAL, bonus("2026-12-10")), ("estimated", "8000")),
            ("this month, and the salary isn't here", (*USUAL, bonus("2027-01-04")), ("estimated", "8000")),
            ("another payer's", (*USUAL, bonus("2026-12-10", payer=self.OFFICE), self.NOW), ("none", "0")),
            ("only a one-off payment so far", (bonus("2026-12-10"),), ("unavailable", None)),
            # As large as a salary, so without the label it could be February's.
            ("this month, and large", (*USUAL, self.NOW, bonus("2027-01-04", "7900")), ("none", "0")),
        ))

    def test_a_one_off_payment_does_not_move_the_usual_pay_day(self):
        # The owner has given December's salary to January, so its day comes from the payer's other payments.
        rows = (*USUAL, paid(EARLY, chosen="2027-01"), paid("2026-12-27", "1500", label="Synthetic bonus"))
        found = self.evaluate(*rows, today="2027-02-01")["expected_income"]
        self.assertEqual([(item["amount"], item["expected_date"]) for item in found["items"]], [("8000", "2027-01-27")])


class SuggestionTests(IncomeMonthCase):
    def suggestions(self, *rows, period="2026-12", today="2027-01-03", **options):
        budget = month_budget.evaluate_monthly_budget(
            owner="owner", period=period, currency="PLN", evaluated_at=at(today), transactions=rows, transfers=(),
            scan_limited=False, categories=[{"id": name, "name": name, "archived": False} for name in
                                            ("cat-gift", "cat-salary")],
            rules=(), identities={"daily": [], "joint": []}, limits=(),
            account_component_timestamps={"daily": at(today), "joint": at(today)}, account_kinds={},
            **{"settings": SETTINGS, "include_income_suggestions": True, **options})
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(json.loads(json.dumps(budget)))
        return budget.get("income_suggestions")

    def test_an_early_and_a_late_payment_are_suggested_in_both_months(self):
        early = paid(EARLY, "4000.00")
        late = paid("2026-11-26", "8100")
        for name, rows, entry, target, amount in (
            ("early", (*USUAL, early), early, "2027-01", "4000"),
            ("late", (paid("2026-10-24"), late, paid("2026-12-24")), late, "2026-11", "8100"),
        ):
            with self.subTest(name):
                expected = [{
                    "account_id": "daily", "entry_reference": entry["entry_reference"],
                    "fingerprint": entry["financial_fp"], "annotation": annotated(), "category_id": "cat-salary",
                    "amount": amount, "posted_on": entry["payload"]["booking_date"], "period": "2026-12",
                    "suggested_period": target}]
                for month in ("2026-10", "2026-11", "2026-12", "2027-01"):
                    self.assertEqual(self.suggestions(*rows, period=month),
                                     expected if month in ("2026-12", target) else [], month)

    def test_nothing_is_suggested_when_the_payments_look_right(self):
        early = paid(EARLY)
        for name, rows in {
            "one payment a month": USUAL,
            "the next month has its own": (*USUAL, early, paid("2026-12-28")),
            "a small bonus": (*USUAL, paid(EARLY, "3999.99")),
            "the same payer pays twice a month": (paid("2026-10-28"), paid("2026-11-12"), paid(SALARY), early),
            "three payments": (*USUAL, paid("2026-12-10"), early),
            "no earlier payment to compare with": (paid(SALARY), early),
            "another payer": (*USUAL, paid(EARLY, payer="Synthetic Office")),
            "another account": (*USUAL, paid(EARLY, account="joint")),
            "payers without a name": (paid("2026-10-28", payer=""), paid(SALARY, payer=""), paid(EARLY, payer="")),
            "no income of the budget": (*USUAL, paid(EARLY, kind="refund")),
            "moved": (*USUAL, paid(EARLY, chosen="2027-01")),
            "left where it is on purpose": (*USUAL, paid(EARLY, chosen="2026-12")),
            "changed since it was annotated": (*USUAL, paid(EARLY, stale=True)),
            "a late payment left on purpose": (
                paid("2026-10-24"), paid("2026-11-26", chosen="2026-12"), paid("2026-12-24")),
        }.items():
            for month in ("2026-11", "2026-12", "2027-01"):
                with self.subTest(name, month=month):
                    self.assertEqual(self.suggestions(*rows, period=month), [])
        self.assertEqual(self.suggestions(*USUAL, paid(EARLY, category="cat-gift"), settings=TWO_KINDS), [])

    def test_a_moved_payment_counts_like_the_others(self):
        # January has the early payment and an ordinary one, and none is left for February.
        rows = (*USUAL, paid(EARLY, chosen="2027-01"), paid("2027-01-20"))
        found = self.suggestions(*rows, period="2027-01", today="2027-01-30")
        self.assertEqual([(item["posted_on"], item["suggested_period"]) for item in found], [("2027-01-20", "2027-02")])

    def test_several_suggestions_are_in_the_order_of_the_dates(self):
        rows = [paid(day, payer=payer) for payer, days in (
            ("Synthetic Office", ("2026-10-28", SALARY, EARLY)),
            ("Synthetic Employer", ("2026-10-27", SALARY, "2026-12-22"))) for day in days]
        self.assertEqual([item["posted_on"] for item in self.suggestions(*rows)], ["2026-12-22", EARLY])

    def test_they_are_only_there_for_who_asks_and_empty_without_a_configured_budget(self):
        rows = (*USUAL, paid(EARLY))
        self.assertIsNone(self.suggestions(*rows, include_income_suggestions=False))
        self.assertEqual(self.suggestions(*rows, settings=None), [])


class SettledMonthTests(IncomeMonthCase):
    def test_moving_an_income_changes_what_an_ended_month_left(self):
        spent = spend("7000", "2026-12-10")
        settled = {"on": "2027-01-02", "amount": "9000"}
        for chosen, mark, amount, move in ((None, None, "9000", moving("to_savings", "9000")),
                                           ("2027-01", None, "1000", moving("to_savings", "1000")),
                                           (None, settled, "9000", None),
                                           # 8000 too much went to savings, because the salary was for January.
                                           ("2027-01", settled, "1000", moving("from_savings", "8000"))):
            with self.subTest(chosen=chosen, settled=mark):
                result = self.evaluate(*USUAL, paid(EARLY, chosen=chosen), spent, settled=mark)["month_result"]
                self.assertEqual((result["period"], result["amount"], result["move"], result["settled"]),
                                 ("2026-12", amount, move, mark))


class MoneyTests(unittest.TestCase):
    """The overview's settings: income from the 18th on is for the next month."""

    def left(self, *incomes, today="2026-12-19", fetched="2026-12-19", **changes):
        now, fetched_at = at(today), at(fetched, 11)
        coverage = {"balances_at": fetched_at, "transactions_at": fetched_at, "date_from": "2026-09-21",
                    "date_to": fetched}
        account = overview.account(
            balances=[overview.balance("ITAV", "10000")], fetched_at=fetched_at, transactions_fetched_at=fetched_at,
            **{"ledger_coverage": coverage, **changes})
        rows = [overview.credit("6000", "salary", day) | {"annotation": annotated(chosen)} for day, chosen in incomes]
        with mock.patch.object(overview, "NOW", now):
            found = overview.evaluate([account], rows)["accounts"][0]
        return found["for_later"], found["left_now"]

    def test_an_income_moved_to_a_later_month_is_not_left_for_this_one(self):
        self.assertEqual(self.left(("2026-12-15", None)), ("0", "10000"))
        self.assertEqual(self.left(("2026-12-15", "2027-01")), ("6000", "4000"))
        self.assertEqual(self.left(("2026-12-18", None)), ("6000", "4000"))
        self.assertEqual(self.left(("2026-12-18", "2026-12")), ("0", "10000"))

    def test_before_the_window_opens_the_balance_must_be_as_new_as_the_moved_income(self):
        moved = ("2026-12-15", "2027-01")
        self.assertEqual(self.left(moved, today="2026-12-16", fetched="2026-12-16"), ("6000", "4000"))
        self.assertEqual(self.left(moved, today="2026-12-16", fetched="2026-12-14"), (None, None))
        self.assertEqual(self.left(("2026-12-15", None), today="2026-12-16", fetched="2026-12-14"), ("0", "10000"))
        # The transactions were read after the balance, so the payment may be missing in the balance.
        self.assertEqual(self.left(moved, today="2026-12-16", fetched="2026-12-16", ledger_coverage=None), (None, None))


class CashflowTests(unittest.TestCase):
    """The projection's settings: income from the 18th on is for the next month. Today is 19 December."""

    def salaries(self, *incomes):
        rows = [flow._tx(f"salary-{day}", "6000.00", day) | {"annotation": annotated(chosen)}
                for day, chosen in incomes]
        found = flow._evaluate(transactions=rows, horizon_days=65)
        dated = [(day["date"], event["budget_period"], event["amount"]) for day in found["days"]
                 for event in day["events"] if event["source"] == "expected_income"]
        return dated, "undated_expected_income" in found["freshness"]["reasons"]

    def test_a_moved_salary_is_not_expected_again_and_keeps_the_usual_day(self):
        before = (("2026-10-19", None), ("2026-11-19", None))
        # Two salaries for December and none for January: Hestia can't tell when the next ones come.
        self.assertEqual(self.salaries(*before, ("2026-12-16", None)), ([], True))
        self.assertEqual(self.salaries(*before, ("2026-12-16", "2027-01")), (
            [("2027-01-19", "2027-02", "6000"), ("2027-02-19", "2027-03", "6000")], False))


class StoredCase(ProjectionCase):
    """The salaries of November, December and January. The last one came on 23 December. Today is 3 January."""

    def setUp(self):
        super().setUp()
        self.now = at("2027-01-03")
        views.clear_projection_cache()
        self.addCleanup(views.clear_projection_cache)
        self.salary = self.store.create_category("owner", "Synthetic salary")["id"]
        for day in ("2026-10-28", SALARY, EARLY):
            self.receive(day)
        self.configure(26)

    def receive(self, day, *, kind="income", category_id=None):
        self.add_transaction("a", day, amount="8000", booking_date=day, credit_debit_indicator="CRDT")
        self.metadata("a", day, {"debtor_name": "Synthetic Employer"})
        self.annotation(reference=day, category_id=category_id or self.salary, kind=kind)

    def configure(self, start_day):
        config = {"owner": {"income_category_ids": [self.salary], "income_window_start_day": start_day}}
        patcher = mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: json.dumps(config)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def choose(self, period, reference=EARLY, **changes):
        """Choose the month in the way a client does: everything else stays as the ledger shows it. ``...`` leaves the
        month out, like a client that doesn't know it."""
        row = self.output(reference, include_income_months=True)
        annotation = row["annotation"]
        saved = self.store.annotate(
            "owner", row["account_id"], reference, **{
                "mode": annotation["mode"], "category_id": annotation["category_id"], "kind": annotation["kind"],
                "expected_version": annotation["version"], "expected_fingerprint": row["fingerprint"],
                **({} if period is ... else {"budget_period": period}), **changes})
        api_contract.BudgetAnalyticsAnnotationSaved.model_validate(saved)
        return saved

    def months(self):
        return [self.store.monthly_budget("owner", period=period)["summary"]["start_budget"]
                for period in ("2026-11", "2026-12", "2027-01")]

    def suggestions(self, period="2026-12"):
        options = {"period": period, "include_income_suggestions": True}
        found = self.store.monthly_budget("owner", **options)
        self.assertEqual(self.store.monthly_budget_charts("owner", **options)["budget"], found)
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(json.loads(json.dumps(found)))
        return found["income_suggestions"]

    def counts_towards(self, reference=EARLY, **options):
        row = self.output(reference, include_income_months=True, **options)
        api_contract.BudgetAnalyticsTransaction.model_validate(json.loads(json.dumps(row)))
        return row["annotation"]["budget_period"], row["counts_towards"]


class ChoiceTests(StoredCase):
    def test_the_suggestion_can_be_accepted_or_refused_and_the_choice_taken_back(self):
        self.assertEqual(self.months(), ["8000", "16000", "0"])
        suggestion, = self.suggestions()
        self.assertEqual(self.suggestions("2027-01"), [suggestion])
        row = self.output(EARLY)
        self.assertEqual((suggestion["entry_reference"], suggestion["fingerprint"], suggestion["annotation"]),
                         (EARLY, row["fingerprint"], row["annotation"] | {"budget_period": None}))
        for period, months in ((suggestion["suggested_period"], ["8000", "8000", "8000"]),
                               (suggestion["period"], ["8000", "16000", "0"])):
            with self.subTest(period=period):
                saved = self.choose(period)
                self.assertEqual((saved["budget_period"], saved["changed"]), (period, True))
                self.assertEqual((self.months(), self.suggestions(), self.suggestions("2027-01")), (months, [], []))
        self.assertIsNone(self.choose(None)["budget_period"])
        self.assertEqual(self.suggestions()[0]["entry_reference"], EARLY)

    def test_the_transactions_say_which_month_an_income_counts_towards(self):
        choices = ["2026-11", "2026-12", "2027-01"]
        automatic = {"period": "2026-12", "automatic": "2026-12", "choices": choices}
        self.assertEqual(self.counts_towards(), (None, automatic))
        self.choose("2027-01")
        moved = automatic | {"period": "2027-01"}
        self.assertEqual(self.counts_towards(), ("2027-01", moved))
        by_key, = self.store.transactions_by_keys(
            "owner", row_keys=[f"{self.accounts['a']}/{EARLY}"], include_income_months=True)["transactions"]
        self.assertEqual((by_key["annotation"]["budget_period"], by_key["counts_towards"]), ("2027-01", moved))
        for row in (self.output(EARLY), self.store.transactions_by_keys(
                "owner", row_keys=[f"{self.accounts['a']}/{EARLY}"])["transactions"][0]):
            self.assertNotIn("counts_towards", row)
            self.assertNotIn("budget_period", row["annotation"])

    def test_a_broken_configuration_only_hides_the_months_in_the_list(self):
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: "{"}):
            self.assertEqual(self.counts_towards(), (None, None))
            self.assertRaises(BudgetConfigError, self.store.monthly_budget, "owner")

    def test_a_choice_stays_valid_when_the_start_day_changes(self):
        self.choose("2026-11")
        self.configure(1)
        self.assertEqual(self.counts_towards(), ("2026-11", {
            "period": "2026-11", "automatic": "2026-12", "choices": ["2026-11", "2026-12", "2027-01"]}))
        self.configure(20)
        self.assertEqual(self.counts_towards(), ("2026-11", {
            "period": "2026-11", "automatic": "2027-01", "choices": ["2026-11", "2026-12", "2027-01", "2027-02"]}))
        self.assertFalse(self.choose("2026-11")["changed"])
        self.rule(category=self.salary, kind="income", value="synthetic")
        self.assertTrue(self.choose("2026-11", mode="auto", category_id=None, kind="auto")["changed"])

    def test_a_payment_that_changed_counts_towards_the_month_of_its_date(self):
        self.rule(category=self.salary, kind="income", value="synthetic")
        self.choose("2027-01", mode="auto", category_id=None, kind="auto")
        self.assertEqual(self.months(), ["8000", "8000", "8000"])
        self.change_transaction("a", EARLY, amount="8001", remittance_information=["Synthetic salary"])
        self.assertEqual(self.months(), ["8000", "16001", "0"])
        chosen, counted = self.counts_towards()
        self.assertEqual((chosen, counted["period"], counted["automatic"]), ("2027-01", "2026-12", "2026-12"))
        self.assertEqual(self.suggestions(), [])

    def test_after_a_change_by_the_bank_a_kept_choice_must_fit_the_new_date(self):
        self.choose("2027-01")
        for changes, kept, period in (({"amount": "8001"}, "2027-01", "2027-01"),
                                      ({"booking_date": "2026-12-27"}, "2027-01", "2027-01"),
                                      ({"booking_date": "2026-11-20"}, None, "2026-11"),
                                      ({"booking_date": EARLY}, None, "2026-12")):
            with self.subTest(changes=changes):
                self.change_transaction("a", EARLY, **changes)
                self.assertEqual(self.choose(...)["budget_period"], kept)
                chosen, counted = self.counts_towards()
                self.assertEqual((chosen, counted["period"]), (kept, period))

    def test_a_choice_that_no_longer_fits_is_refused_and_never_blocks_another_save(self):
        self.choose("2027-01")
        self.change_transaction("a", EARLY, booking_date="2026-11-20")
        with self.assertRaises(AnalyticsError) as refused:
            self.choose("2027-01")
        self.assertEqual((refused.exception.code, refused.exception.status), ("budget_analytics_invalid_request", 400))
        self.assertEqual(self.counts_towards()[0], "2027-01")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: "{"}):
            self.assertRaises(BudgetConfigError, self.choose, "2027-01")
            self.assertIsNone(self.choose(...)["budget_period"])
        self.change_transaction("a", EARLY, booking_date=EARLY, amount="8002")
        self.assertEqual(self.choose("2027-01")["budget_period"], "2027-01")
        self.change_transaction("a", EARLY, amount="8003")
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: ""}):
            self.assertIsNone(self.choose(...)["budget_period"])

    def test_other_entries_do_not_count_towards_a_month(self):
        other = self.store.create_category("owner", "Synthetic gifts")["id"]
        bonus = self.store.create_category("owner", "Synthetic bonus")["id"]
        self.receive("2026-12-02", category_id=other)
        self.receive("2026-12-03", kind="refund")
        for reference in ("2026-12-02", "2026-12-03"):
            self.assertEqual(self.counts_towards(reference), (None, None))
            with self.assertRaises(AnalyticsError) as refused:
                self.choose("2026-12", reference=reference)
            self.assertEqual((refused.exception.code, refused.exception.status),
                             ("budget_analytics_invalid_request", 400))

        # Switching an income with a stored month to another configured income category without budget_period keeps it;
        # reclassifying out of income without budget_period clears the stored month instead of failing (#647).
        config = {"owner": {"income_category_ids": [self.salary, bonus], "income_window_start_day": 26}}
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: json.dumps(config)}):
            self.assertEqual(self.choose("2027-01")["budget_period"], "2027-01")
            kept = self.choose(..., category_id=bonus)
            self.assertEqual((kept["category_id"], kept["budget_period"]), (bonus, "2027-01"))
            cleared = self.choose(..., category_id=other)
            self.assertEqual((cleared["category_id"], cleared["budget_period"]), (other, None))
            self.assertEqual(self.choose("2027-01", category_id=self.salary, kind="income")["budget_period"], "2027-01")
            refunded = self.choose(..., kind="refund")
            self.assertEqual((refunded["kind"], refunded["budget_period"]), ("refund", None))

        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: ""}):
            self.assertEqual(self.counts_towards(), (None, None))


class StoreTests(AnalyticsCase):
    """The entry "credit" of account b came on 2026-12-01."""

    def setUp(self):
        super().setUp()
        with self.sessions.begin() as session:
            session.add(db.BudgetCategory(
                id="synthetic", owner="owner", name="Synthetic", name_key="synthetic",
                archived=False, version=1, created_at=self.now, updated_at=self.now))
            session.add(db.BudgetRule(
                id="rule-income", owner="owner", field="description", operator="contains", value="shop",
                category_id="synthetic", kind="income", priority=100, enabled=True, version=1,
                created_at=self.now, updated_at=self.now))
        config = json.dumps({"owner": {"income_category_ids": ["synthetic"], "income_window_start_day": 26}})
        patcher = mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: config})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_month_needs_a_row_and_an_omitted_one_stays(self):
        def save(version, **changes):
            saved = self.annotation(account="b", reference="credit", mode="auto", expected_version=version, **changes)
            return saved["changed"], saved["version"], saved["budget_period"], saved["label"]

        self.assertEqual(save(0, budget_period=None), (False, 0, None, None))
        self.assertEqual(self.rows(db.BudgetAnnotation), [])
        self.assertEqual(save(0, budget_period="2026-11"), (True, 1, "2026-11", None))
        self.assertEqual(save(1, budget_period="2026-11"), (False, 1, "2026-11", None))
        self.assertEqual(save(1), (False, 1, "2026-11", None))
        self.assertEqual(save(1, label="Synthetic"), (True, 2, "2026-11", "Synthetic"))
        self.assertEqual(save(2, budget_period="2027-01"), (True, 3, "2027-01", "Synthetic"))
        self.assertEqual(save(3, budget_period=None), (True, 4, None, "Synthetic"))
        audit = [(json.loads(row.before_json or "{}") or {}, json.loads(row.after_json)) for row in
                 self.rows(db.BudgetAnalyticsAudit)]
        self.assertEqual([(before.get("budget_period"), after["budget_period"]) for before, after in audit],
                         [(None, "2026-11"), ("2026-11", "2026-11"), ("2026-11", "2027-01"), ("2027-01", None)])

    def test_only_an_income_can_be_moved_and_only_to_the_next_month(self):
        self.add_transaction("b", "undated", credit_debit_indicator="CRDT", booking_date=None, value_date=None)
        for reference, period in (("credit", "2026-10"), ("credit", "2027-02"), ("credit", "2026-13"),
                                  ("credit", "december"), ("credit", ""), ("credit", 202612), ("undated", "2026-12")):
            with self.subTest(reference=reference, period=period), self.assertRaises(AnalyticsError) as refused:
                self.annotation(account="b", reference=reference, mode="auto", budget_period=period)
            self.assertEqual((refused.exception.code, refused.exception.status),
                             ("budget_analytics_invalid_request", 400))
        with self.assertRaises(AnalyticsError):
            self.annotation(account="a", reference="debit", mode="auto", budget_period="2026-12")
        for config in ("", json.dumps({"other": {"income_category_ids": ["synthetic"]}})):
            with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: config}), \
                    self.assertRaises(AnalyticsError):
                self.annotation(account="b", reference="credit", mode="auto", budget_period="2026-12")
        self.assertEqual(self.rows(db.BudgetAnnotation), [])
        for version, period in enumerate(("2026-11", "2026-12", "2027-01")):
            self.assertEqual(self.annotation(account="b", reference="credit", mode="auto", expected_version=version,
                                             budget_period=period)["budget_period"], period)

    def test_non_income_credits_and_accepted_transfers_refuse_explicit_months(self):
        other = self.store.create_category("owner", "Synthetic gifts")["id"]
        # Manual non-income kinds or categories are refused when budget_period is supplied.
        for changes in (
            {"mode": "manual", "category_id": None, "kind": "auto"},
            {"mode": "manual", "category_id": None, "kind": "income"},
            {"mode": "manual", "category_id": other, "kind": "income"},
            {"mode": "manual", "category_id": "synthetic", "kind": "refund"},
            {"mode": "manual", "category_id": "synthetic", "kind": "excluded"},
        ):
            with self.subTest(changes=changes), self.assertRaises(AnalyticsError):
                self.annotation(account="b", reference="credit", budget_period="2026-12", **changes)

        # Auto mode without an income rule (or with a refund rule) is refused; missing rule key file still matches text rules.
        self.rule_key_file.unlink()
        self.assertEqual(
            self.annotation(account="b", reference="credit", mode="auto", budget_period="2026-12")["budget_period"],
            "2026-12",
        )
        with self.sessions.begin() as session:
            session.get(db.BudgetRule, "rule-income").kind = "refund"
        with self.assertRaises(AnalyticsError):
            self.annotation(account="b", reference="credit", mode="auto", expected_version=1, budget_period="2026-12")
        self.assertIsNone(self.annotation(account="b", reference="credit", mode="auto", expected_version=1)["budget_period"])
        with self.sessions.begin() as session:
            session.get(db.BudgetRule, "rule-income").enabled = False
        with self.assertRaises(AnalyticsError):
            self.annotation(account="b", reference="credit", mode="auto", expected_version=2, budget_period="2026-12")
        with self.sessions.begin() as session:
            rule = session.get(db.BudgetRule, "rule-income")
            rule.enabled, rule.kind = True, "income"

        # Active accepted transfer overrides the credit leg to transfer; boundary, stale, or older rule_version keeps income.
        decision = self.decide()
        with self.assertRaises(AnalyticsError):
            self.annotation(account="b", reference="credit", mode="auto", expected_version=2, budget_period="2026-12")
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts["a"]).enabled = False
        self.assertEqual(
            self.annotation(account="b", reference="credit", mode="auto", expected_version=2,
                            budget_period="2026-12")["budget_period"],
            "2026-12",
        )
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts["a"]).enabled = True
        self.assertIsNone(self.annotation(account="b", reference="credit", mode="auto", expected_version=3)["budget_period"])

        with self.sessions.begin() as session:
            session.get(db.BudgetTransferDecision, decision["id"]).rule_version = 2
        self.assertEqual(
            self.annotation(account="b", reference="credit", mode="auto", expected_version=4,
                            budget_period="2026-12")["budget_period"],
            "2026-12",
        )
        with self.sessions.begin() as session:
            session.get(db.BudgetTransferDecision, decision["id"]).rule_version = 1
        self.change_transaction("a", "debit", amount="101")
        self.assertEqual(
            self.annotation(account="b", reference="credit", mode="auto", expected_version=5,
                            budget_period="2027-01")["budget_period"],
            "2027-01",
        )


class APITests(unittest.IsolatedAsyncioTestCase):
    """A salary came on 23 December. Income from the 26th on is for the next month. Today is 3 January."""
    base = analytics_api_tests.BudgetAnalyticsAPITests
    rows, token, headers, get, post = base.rows, base.token, base.headers, base.get, base.post

    async def asyncSetUp(self):
        await self.base.asyncSetUp(self)
        saved = await self.post("category-create", {"name": "Synthetic salary"})
        self.category = (await saved.json())["category"]["id"]
        self.salary = transaction("synthetic-salary", amount="8000", credit_debit_indicator="CRDT", booking_date=EARLY)
        self.store.commit_snapshot("bank", Snapshot(web._now() + 31536000, (
            AccountSnapshot(fixture.PRIVATE_A, (), (self.salary,)),
            AccountSnapshot("ALICE-SYNTHETIC-CREDIT", (), (self.credit,))), "2026-01-01", "2026-12-31"))
        config = {"alice": {"income_category_ids": [self.category], "income_window_start_day": 26}}
        for patcher in (mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: json.dumps(config)}),
                        mock.patch.object(views.BudgetAnalyticsViews, "_now", return_value=at("2027-01-03"))):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def choose(self, version, expected_version, *, status=200, **changes):
        response = await self.post("annotation", {
            "account_id": self.alice_id, "entry_reference": "synthetic-salary", "mode": "manual", "kind": "income",
            "category_id": self.category, "expected_version": expected_version,
            "expected_fingerprint": financial_fingerprint(self.salary), **changes,
        }, headers=self.headers(origin=True) | version)
        body = await response.json()
        self.assertEqual(response.status, status, body)
        return body["error"] if status != 200 else body["annotation"]

    async def read(self, version):
        """The salary as both transaction lists show it, and the suggestions of the month and of its charts."""
        headers = self.headers(origin=True) | version
        found = [await self.get("transactions", params={"period": "2026-12"}, headers=headers),
                 await self.post("transactions-by-keys", {"row_keys": [f"{self.alice_id}/synthetic-salary"]},
                                 headers=headers)]
        rows = []
        for response in found:
            body = await response.json()
            api_contract.BudgetAnalyticsTransactions.model_validate(body)
            row, = [item for item in body["transactions"] if item["entry_reference"] == "synthetic-salary"]
            rows.append((row["annotation"].get("budget_period", "absent"), row.get("counts_towards", "absent")))
        self.assertEqual(rows[0], rows[1])
        month = await (await self.get("monthly-budget", headers=headers)).json()
        charts = await (await self.get("monthly-budget/charts", headers=headers)).json()
        self.assertEqual(month.get("income_suggestions"), charts["budget"].get("income_suggestions"))
        return *rows[0], month["summary"]["start_budget"], month.get("income_suggestions", "absent")

    async def test_older_versions_neither_see_nor_change_the_month(self):
        header = "X-Hestia-Contract-Version"
        newer = {header: api_contract.INCOME_MONTH_VERSION_LABEL}
        older = ({}, {header: "0.60.0"}, {header: "0.{}.0".format(api_contract.INCOME_MONTH_VERSION[1] - 1)})
        for version in older:
            for value in ("2027-01", None):
                self.assertEqual(await self.choose(version, 0, status=400, budget_period=value),
                                 "budget_analytics_invalid_request")
        self.assertEqual(await self.choose(newer, 0, status=400, budget_period="2026-13"), "budget_invalid_request")
        self.assertEqual(self.rows(db.BudgetAnnotation), [])
        self.assertIsNone((await self.choose(newer, 0))["budget_period"])
        counted = {"period": "2026-12", "automatic": "2026-12", "choices": ["2026-11", "2026-12", "2027-01"]}
        self.assertEqual(await self.read(newer), (None, counted, "0", []))
        saved = await self.choose(newer, 1, budget_period="2027-01")
        self.assertEqual((saved["budget_period"], saved["version"]), ("2027-01", 2))
        self.assertEqual(await self.read(newer), ("2027-01", counted | {"period": "2027-01"}, "8000", []))
        for version, options in enumerate(older, start=2):
            # The older client changes something else, and the month stays.
            answer = await self.choose(options, version, label=f"Synthetic {version}")
            self.assertEqual((answer["changed"], "budget_period" in answer), (True, False))
            self.assertEqual(await self.read(options), ("absent", "absent", "8000", "absent"))
        self.assertEqual([row.budget_period for row in self.rows(db.BudgetAnnotation)], ["2027-01"])

    async def test_after_a_bank_change_a_broken_config_answers_503_for_stored_month(self):
        newer = {"X-Hestia-Contract-Version": api_contract.INCOME_MONTH_VERSION_LABEL}
        saved = await self.choose(newer, 0, budget_period="2027-01")
        self.salary = self.salary | {"amount": "8001"}
        self.store.commit_snapshot("bank", Snapshot(web._now() + 31536000, (
            AccountSnapshot(fixture.PRIVATE_A, (), (self.salary,)),
            AccountSnapshot("ALICE-SYNTHETIC-CREDIT", (), (self.credit,))), "2026-01-01", "2026-12-31"))
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: "{"}):
            self.assertEqual(await self.choose(newer, saved["version"], status=503, budget_period="2027-01"),
                             "budget_unavailable")
            self.assertIsNone((await self.choose(newer, saved["version"]))["budget_period"])


class MigrationTests(unittest.TestCase):
    def test_the_column_is_added_in_place_and_accepts_only_months(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        engine = db.make_engine(Path(directory.name) / "synthetic.db")
        self.addCleanup(engine.dispose)

        def migrate(step, revision):
            with engine.begin() as connection:
                step(db._alembic_config(connection), revision)

        def run(statement):
            with engine.begin() as connection:
                result = connection.exec_driver_sql(statement)
                return result.fetchall() if result.returns_rows else None

        def schema():
            return run("SELECT type, name, sql FROM sqlite_master WHERE tbl_name = 'budget_annotations' ORDER BY name")

        migrate(command.upgrade, "0061")
        for statement in (
            "users (username, password_hash, role) VALUES ('alice', 'h', 'admin')",
            "budget_connections (id, owner, application_id, bank_name, country, enabled, next_attempt, failures) "
            "VALUES ('c1', 'alice', 'app', 'bank', 'PL', 1, 0, 0)",
            "budget_accounts (id, connection_id, owner, identification_hash, enabled, balances_json) "
            "VALUES ('a1', 'c1', 'alice', 'hash', 1, '[]')",
            "budget_transactions (account_id, entry_reference, payload_json, observed_at, uncertain) "
            "VALUES ('a1', 'kept', '{}', 1, 0)",
            "budget_annotations (account_id, entry_reference, owner, mode, category_id, kind, ledger_fingerprint, "
            "version, updated_at, label) "
            "VALUES ('a1', 'kept', 'alice', 'manual', NULL, 'income', 'fp', 3, 1, 'Synthetic')",
        ):
            run("INSERT INTO " + statement)
        before, row = schema(), run("SELECT * FROM budget_annotations")
        triggers = [item for item in before if item[0] == "trigger"]
        self.assertTrue(triggers)
        migrate(command.upgrade, "0062")
        self.assertEqual(run("SELECT * FROM budget_annotations"), [(*row[0], None)])
        self.assertEqual([item for item in schema() if item[0] == "trigger"], triggers)
        for value in ("'2026-01'", "'2026-12'", "NULL"):
            run(f"UPDATE budget_annotations SET budget_period = {value}")
        for value in ("''", "'2026-00'", "'2026-13'", "'2026-1'", "'2026-1x'", "'x026-10'", "'2026-10-01'", "'202610'"):
            with self.subTest(value=value), self.assertRaises(IntegrityError):
                run(f"UPDATE budget_annotations SET budget_period = {value}")
        migrate(command.downgrade, "0061")
        self.assertEqual((schema(), run("SELECT * FROM budget_annotations")), (before, row))
        migrate(command.upgrade, HEAD)
        with engine.connect() as connection:
            context = MigrationContext.configure(connection, opts={"compare_type": True})
            self.assertEqual(compare_metadata(context, db.Base.metadata), [])


if __name__ == "__main__":
    unittest.main()
