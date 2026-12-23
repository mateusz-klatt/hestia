"""The month-end forecast and the amount that can go to savings (#561). Synthetic data only."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import os
import unittest
from unittest import mock

from hestia import api_contract, db
from hestia.budget import analytics_core as core
from hestia.budget import analytics_views as views
from hestia.budget import forecast as commitments
from hestia.budget import money, month_budget, recurring
from hestia.budget.loan_references import loan_reference_candidates
from hestia.budget.month_forecast import MonthForecast
from hestia.budget.mortgage_reminders import MortgageSchedule
from tests.test_budget_analytics_views import ProjectionCase
from tests.test_budget_money import account as money_account, balance
from tests.test_budget_month import _cat, _tx

SECRET = b"synthetic-reference-secret-32-by"
SETTINGS = month_budget.MonthBudgetSettings(
    income_category_ids=("cat-salary",),
    pass_through=month_budget.PassThroughSettings(rent_category_id="cat-rent", mortgage_category_id="cat-mortgage"),
)
CATEGORIES = [_cat(f"cat-{name}", name.title()) for name in ("salary", "rent", "mortgage", "food", "home")]
JOINT, ANNA, BEN = ({"kind": "joint", "name": None}, {"kind": "person", "name": "Anna"},
                    {"kind": "person", "name": "Ben"})


def noon(day):
    return datetime.fromisoformat(f"{day}T12:00:00+00:00").timestamp()


def tx(reference, amount, day, *, account="acc-a", category="cat-food", kind="expense", booked=None, name=None,
       label=None, currency="PLN"):
    """A booked row. ``day`` is the day of purchase and ``booked`` the day the bank booked it."""
    credit = kind in ("income", "refund")
    annotation = {"version": 1, "mode": "manual", "category_id": category, "kind": kind, "stale": False, "label": label}
    return _tx(account, reference, amount=amount, currency=currency, direction="CRDT" if credit else "DBIT",
               booking_date=booked or day, transaction_date=day, kind=kind, category_id=category, source="manual",
               annotation=annotation, metadata=None if name is None else {"creditor_name": name},
               observed_at=noon("2026-11-01"))


def series(label, amount, *days, account="acc-a", category="cat-home", booked_after=0, **changes):
    """The booked payments of one recurring series, and the hint that the detector finds in them."""
    rows = [tx(f"{label}-{day}", amount, day, account=account, category=category, name=label,
               booked=(date.fromisoformat(day) + timedelta(days=booked_after)).isoformat()) for day in days]
    hint, = recurring.detect_recurring_charges("owner", [recurring.RecurringEntry(
        owner="owner", account_id=account, entry_reference=row["entry_reference"], amount=amount, currency="PLN",
        direction="DBIT", effective_kind="expense", date=row["payload"]["booking_date"],
        fingerprint=row["financial_fp"], counterparty_name=label) for row in rows], {account})
    return rows, replace(hint, **changes)


def schedule(schedule_id="loan", amount="1500", due_day=20, *, currency="PLN", start="2026-01-01", end=None,
             paid=(), enabled=True, references=None):
    return MortgageSchedule(
        owner="owner", schedule_id=schedule_id, label=f"Synthetic {schedule_id}", amount=amount, currency=currency,
        due_day=due_day, start_date=start, end_date=end, destination_kind="owner_inbox", paid_months=frozenset(paid),
        enabled=enabled, match_references=references)


def account(identifier="acc-a", available="5000", *, blocked="0", now, kind="current", balances=None, **changes):
    if balances is None:
        balances = [balance("ITAV", available), balance("ITBD", core.sum_money((available, blocked)))]
    return money_account(identifier, kind, balances, **{"fetched_at": now - 3600, **changes})


# The ledger starts in September, so the pace has its 30 days. November's budget is 8000.
BASE = (
    tx("first", "1", "2026-09-01"),
    tx("salary", "8000", "2026-11-01", category="cat-salary", kind="income"),
)
# Everyday spending of 3000 from 11 October to 9 November, 2500 of it in November.
EVERYDAY = (tx("october", "500", "2026-10-15"), tx("november", "2500", "2026-11-05"))


class ForecastCase(unittest.TestCase):
    def evaluate(self, *rows, today="2026-11-10", hints=(), schedules=(), accounts=(), settings=SETTINGS,
                 currency="PLN", closed=(), secret=None, stale=(), rent_estimate=True):
        """The whole month budget with its forecast. Every case checks that the published figures add up."""
        now = noon(today)
        timestamps = {name: (now - 3600, now - 3600) for name in ("acc-a", "acc-b", "acc-c")}
        timestamps.update({name: (noon("2026-10-01"),) * 2 for name in stale})
        overview = money.evaluate_money(
            evaluated_at=now, accounts=accounts, transactions=rows, categories=CATEGORIES, settings=settings)
        pass_through = settings.pass_through
        forecast = MonthForecast(
            owner="owner", evaluation_date=today, currency=currency, hints=hints, schedules=schedules,
            account_timestamps=timestamps, accounts=accounts, money=overview,
            mortgage_category_id=None if pass_through is None else pass_through.mortgage_category_id,
            closed_accounts=frozenset(closed), reference_secret=secret)
        budget = month_budget.evaluate_monthly_budget(
            owner="owner", period=None, currency=currency, evaluated_at=now, transactions=rows, transfers=(),
            scan_limited=False, categories=CATEGORIES, rules=(), identities={}, limits=(),
            account_component_timestamps={name: now - 3600 for name in timestamps}, account_kinds={},
            settings=settings, one_off_secret=SECRET, include_expected_rent_pass_through=rent_estimate,
            closed_accounts=frozenset(closed), forecast=forecast)
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(json.loads(json.dumps(budget)))
        if budget["forecast"] is not None:
            self.assert_adds_up(budget)
        return budget

    def forecast(self, *rows, **options):
        return self.evaluate(*rows, **options)["forecast"]

    def assert_adds_up(self, budget):
        result, summary = budget["forecast"], budget["summary"]
        fixed, everyday, end = result["fixed"], result["everyday"], result["month_end"]
        self.assertEqual(result["spent"], summary["spent"])
        self.assert_sum(result["budget"], summary["start_budget"], result["expected_income"])
        self.assert_sum(end["spent"], result["spent"], result["unsettled"]["amount"], fixed["budget_amount"],
                        everyday["expected"])
        self.assert_sum(result["budget"], end["spent"], end["remaining"])
        self.assert_sum(fixed["amount"], *(item["amount"] for item in fixed["items"]))
        self.assert_sum(fixed["budget_amount"], *(item["budget_amount"] for item in fixed["items"]))
        days = result["days"]
        self.assertEqual((days[0]["date"], days[-1]["date"]), (budget["evaluation_date"], budget["end"]))
        self.assertEqual(len(days), everyday["days_left"] + 1)
        self.assertEqual(days[-1]["after"], end["spent"])
        steps = [Decimal(day[side]) for day in days for side in ("before", "after")]
        self.assertEqual(steps, sorted(steps))
        savings = result["savings"]
        if savings is None:
            return
        for part in (savings, *savings["holders"]):
            if part["left_now"] is None:
                self.assertIsNone(part["spare"])
            else:
                self.assert_sum(part["left_now"], part["still_to_pay"], part["spare"])
        if savings["holders"]:
            self.assert_sum(savings["still_to_pay"], *(part["still_to_pay"] for part in savings["holders"]))
            if savings["left_now"] is not None:
                self.assert_sum(savings["spare"], *(part["spare"] for part in savings["holders"]))

    def assert_sum(self, total, *parts):
        self.assertEqual(Decimal(total), sum(map(Decimal, parts)))

    @staticmethod
    def due(result):
        return [(item["label"], item["amount"], item["expected_date"]) for item in result["fixed"]["items"]]


class EverydayTests(ForecastCase):
    def test_left_now_minus_the_pace_and_the_fixed_payments_gives_the_month_end(self):
        gym, hint = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")
        budget = self.evaluate(*BASE, *EVERYDAY, *gym, hints=[hint])
        self.assertEqual(budget["summary"], {"start_budget": "8000", "spent": "2500", "remaining": "5500"})
        result = budget["forecast"]
        self.assertEqual(result["everyday"], {
            "start": "2026-10-11", "end": "2026-11-09", "days": 30, "spent": "3000", "daily": "100",
            "days_left": 20, "expected": "2000"})
        self.assertEqual(result["fixed"], {"amount": "300", "budget_amount": "300", "items": [{
            "source": "recurring", "schedule_id": None, "label": "Gym", "amount": "300", "budget_amount": "300",
            "expected_date": "2026-11-20", "overdue": False, "approximate": False}]})
        self.assertEqual(result["month_end"], {"spent": "4800", "remaining": "3200"})
        self.assertEqual((result["status"], result["budget"], result["expected_income"], result["runs_out_on"]),
                         ("within_budget", "8000", "0", None))
        self.assertIsNone(result["savings"])
        days = {day["date"]: (day["before"], day["after"]) for day in result["days"]}
        self.assertEqual(days["2026-11-10"], ("2500", "2500"))
        self.assertEqual(days["2026-11-19"], ("3400", "3400"))
        self.assertEqual(days["2026-11-20"], ("3500", "3800"))
        # Older clients still read their own pace.
        self.assertEqual(budget["pace"]["projected_month_spend"], {"numerator": "75000", "denominator": 10})

    def test_only_everyday_spending_makes_the_pace(self):
        gym, hint = series("Gym", "600", "2026-08-20", "2026-09-20", "2026-10-20")
        result = self.forecast(
            *BASE, *EVERYDAY, *gym,
            tx("loan", "1500", "2026-10-25", category="cat-mortgage"),
            tx("loan-refund", "40", "2026-10-26", category="cat-mortgage", kind="refund"),
            tx("sofa", "900", "2026-11-03", label="New sofa"),
            tx("sofa-refund", "50", "2026-11-04", label="New sofa", kind="refund"),
            tx("own", "2000", "2026-11-04", kind="transfer", category=None),
            tx("ignored", "70", "2026-11-04", kind="excluded", category=None),
            tx("too-old", "999", "2026-10-10"), tx("today", "80", "2026-11-10"),
            tx("tomorrow", "999", "2026-11-09", booked="2026-11-11"),
            hints=[hint])
        self.assertEqual((result["everyday"]["spent"], result["everyday"]["daily"]), ("3000", "100"))
        # The sofa and today's purchase are spent, but they don't make the rest of the month dearer.
        self.assertEqual(result["spent"], "3430")

    def test_an_instalment_outside_the_mortgage_category_is_not_everyday(self):
        rows = (*BASE, *EVERYDAY, tx("transfer-to-bank", "1500.00", "2026-10-22", category="cat-home"))
        self.assertEqual(self.forecast(*rows)["everyday"]["spent"], "4500")
        result = self.forecast(*rows, schedules=[schedule(due_day=20, paid=("2026-10", "2026-11"))])
        self.assertEqual(result["everyday"]["spent"], "3000")
        far = self.forecast(*rows, schedules=[schedule(due_day=5, paid=("2026-10", "2026-11"))])
        self.assertEqual(far["everyday"]["spent"], "4500")

    def test_more_refunds_than_purchases_never_add_money(self):
        result = self.forecast(*BASE, tx("small", "500", "2026-11-02"), tx("back", "800", "2026-11-03", kind="refund"))
        self.assertEqual((result["everyday"]["spent"], result["everyday"]["daily"], result["everyday"]["expected"]),
                         ("-300", "0", "0"))
        self.assertEqual(result["month_end"], {"spent": "-300", "remaining": "8300"})

    def test_first_and_last_day_of_the_month(self):
        first = self.forecast(*BASE, tx("october", "3000", "2026-10-15"), today="2026-11-01")
        self.assertEqual((first["everyday"]["days_left"], first["everyday"]["expected"]), (29, "2900"))
        self.assertEqual((first["spent"], first["month_end"]["remaining"]), ("0", "5100"))
        last = self.forecast(*BASE, *EVERYDAY, today="2026-11-30")
        self.assertEqual((last["everyday"]["days_left"], last["everyday"]["expected"]), (0, "0"))
        self.assertEqual(last["days"], [{"date": "2026-11-30", "before": "2500", "after": "2500"}])

    def test_a_short_history_shortens_the_window_and_a_very_short_one_gives_no_forecast(self):
        salary = BASE[1]
        self.assertIsNone(self.forecast(salary, tx("start", "10", "2026-10-28")))
        self.assertIsNone(self.forecast(salary, tx("later", "10", "2026-11-10"), today="2026-11-10"))
        self.assertIsNone(self.evaluate()["forecast"])
        result = self.forecast(salary, tx("start", "700", "2026-10-27"), tx("more", "700", "2026-11-08"))
        self.assertEqual((result["everyday"]["start"], result["everyday"]["days"], result["everyday"]["daily"]),
                         ("2026-10-27", 14, "100"))

    def test_the_expected_amount_is_rounded_once(self):
        result = self.forecast(*BASE, tx("one", "1000", "2026-11-05"), today="2026-11-23")
        self.assertEqual((result["everyday"]["daily"], result["everyday"]["days_left"], result["everyday"]["expected"]),
                         ("33.33", 7, "233.33"))

    def test_currencies_stay_apart(self):
        gym, hint = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")
        rows = (*BASE, *EVERYDAY, *gym, tx("first-eur", "1", "2026-09-01", currency="EUR"),
                tx("trip", "60", "2026-11-02", currency="EUR"))
        self.assertEqual(self.forecast(*rows, hints=[hint])["everyday"]["spent"], "3000")
        euro = self.forecast(*rows, hints=[hint], schedules=[schedule()], currency="EUR")
        self.assertEqual((euro["everyday"]["spent"], euro["everyday"]["daily"], euro["fixed"]["items"]), ("60", "2", []))
        self.assertEqual(euro["status"], "no_budget")


class StatusTests(ForecastCase):
    def test_runs_out_on_the_day_the_budget_is_used_up(self):
        # 2500 spent and 100 a day: 3000 is reached after five days.
        salary = tx("salary", "3000", "2026-11-01", category="cat-salary", kind="income")
        result = self.forecast(BASE[0], salary, *EVERYDAY)
        self.assertEqual((result["status"], result["runs_out_on"]), ("runs_out", "2026-11-15"))
        self.assertEqual(result["month_end"], {"spent": "4500", "remaining": "-1500"})

    def test_a_fixed_payment_can_be_what_runs_the_budget_out(self):
        gym, hint = series("Gym", "3400", "2026-08-20", "2026-09-20", "2026-10-20")
        result = self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint])
        self.assertEqual((result["status"], result["runs_out_on"]), ("within_budget", None))
        salary = tx("salary", "6800", "2026-11-01", category="cat-salary", kind="income")
        result = self.forecast(BASE[0], salary, *EVERYDAY, *gym, hints=[hint])
        self.assertEqual((result["status"], result["runs_out_on"]), ("runs_out", "2026-11-20"))

    def test_spending_that_already_reached_the_budget(self):
        salary = tx("salary", "2500", "2026-11-01", category="cat-salary", kind="income")
        result = self.forecast(BASE[0], salary, *EVERYDAY)
        self.assertEqual((result["status"], result["runs_out_on"]), ("already_reached", None))

    def test_income_that_is_still_expected_is_part_of_the_budget(self):
        october = tx("october-salary", "7000", "2026-10-25", category="cat-salary", kind="income")
        result = self.forecast(BASE[0], october, *EVERYDAY)
        self.assertEqual((result["expected_income"], result["budget"], result["status"]),
                         ("7000", "7000", "within_budget"))
        self.assertEqual(self.forecast(BASE[0], *EVERYDAY)["status"], "no_budget")


class RecurringTests(ForecastCase):
    def test_a_payment_made_this_month_is_not_due_again(self):
        gym, hint = series("Gym", "300", "2026-09-08", "2026-10-08", "2026-11-08")
        result = self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint])
        self.assertEqual((self.due(result), result["everyday"]["spent"], result["spent"]), ([], "3000", "2800"))

    def test_the_day_of_purchase_decides_the_month(self):
        # Bought on 31 October and booked on 2 November: October's payment. November's is still to come.
        gym, hint = series("Gym", "300", "2026-08-31", "2026-10-01", "2026-10-31", booked_after=2)
        self.assertEqual(hint.last_date, "2026-11-02")
        result = self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint])
        self.assertEqual(self.due(result), [("Gym", "300", "2026-11-30")])

    def test_a_late_payment_is_added_today(self):
        gym, hint = series("Gym", "300", "2026-08-05", "2026-09-05", "2026-10-05")
        result = self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint])
        self.assertEqual([(item["expected_date"], item["overdue"]) for item in result["fixed"]["items"]],
                         [("2026-11-05", True)])
        self.assertEqual(result["days"][0], {"date": "2026-11-10", "before": "2500", "after": "2800"})
        # No payment for over 45 days: the series has ended.
        gone = self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint], today="2026-11-20")
        self.assertEqual(self.due(gone), [])

    def test_a_series_on_an_account_without_fresh_transactions_stays_due(self):
        gym, hint = series("Gym", "300", "2026-07-05", "2026-08-05", "2026-09-05")
        self.assertEqual(self.due(self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint])), [])
        result = self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint], stale=["acc-a"])
        self.assertEqual(self.due(result), [("Gym", "300", "2026-11-05")])

    def test_varying_days_are_marked_as_approximate(self):
        gym, hint = series("Gym", "300", "2026-08-10", "2026-09-17", "2026-10-14")
        self.assertGreater(hint.max_gap_days - hint.min_gap_days, 7)
        self.assertTrue(self.forecast(*BASE, *gym, hints=[hint])["fixed"]["items"][0]["approximate"])

    def test_only_a_projected_series_on_an_open_account_is_due(self):
        gym, hint = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")
        rows = (*BASE, *EVERYDAY, *gym)
        self.assertEqual(self.due(self.forecast(*rows, hints=[replace(hint, matching_only=True)])), [])
        closed = self.forecast(*rows, hints=[hint], closed=["acc-a"])
        self.assertEqual((self.due(closed), closed["everyday"]["spent"]), ([], "3000"))
        self.assertEqual(self.due(self.forecast(*rows, hints=[replace(hint, currency="EUR")])), [])

    def test_payments_are_listed_by_date_and_labels_hide_account_numbers(self):
        late, late_hint = series("Zoo", "10", "2026-08-25", "2026-09-25", "2026-10-25")
        soon, soon_hint = series("To PL61109010140000071219812874", "20", "2026-08-15", "2026-09-15", "2026-10-15")
        result = self.forecast(*BASE, *late, *soon, hints=[late_hint, soon_hint])
        self.assertEqual(self.due(result), [("To PL••2874", "20", "2026-11-15"), ("Zoo", "10", "2026-11-25")])

    def test_a_series_that_moved_to_another_account_counts_once(self):
        gym, hint = series("Gym", "300", "2026-08-08", "2026-09-08", "2026-10-08")
        rows = (*BASE, *EVERYDAY, *gym)
        moved = tx("moved", "310", "2026-11-08", account="acc-b", name="GYM")
        result = self.forecast(*rows, moved, hints=[hint])
        self.assertEqual((self.due(result), result["everyday"]["spent"], result["spent"]), ([], "3000", "2810"))
        for other in (tx("other", "310", "2026-11-08", account="acc-b", name="Other gym"),
                      tx("other", "340", "2026-11-08", account="acc-b", name="Gym"),
                      tx("other", "310", "2026-11-08", account="acc-a", name="Gym"),
                      tx("other", "310", "2026-10-07", account="acc-b", name="Gym"),
                      tx("other", "310", "2026-11-08", account="acc-b", name="Gym", kind="refund")):
            with self.subTest(other=other["payload"]):
                self.assertEqual(self.due(self.forecast(*rows, other, hints=[hint])), [("Gym", "300", "2026-11-08")])

    def test_a_series_that_moved_last_month_is_due_from_the_new_account(self):
        gym, hint = series("Gym", "300", "2026-07-28", "2026-08-28", "2026-09-28")
        now = noon("2026-11-10")
        moved = tx("moved", "300", "2026-10-28", account="acc-b", name="Gym", category="cat-mortgage")
        accounts = [account(now=now, holder=ANNA), account("acc-b", now=now, holder=BEN)]
        result = self.forecast(*BASE, *EVERYDAY, *gym, moved, hints=[hint], accounts=accounts, today="2026-11-10")
        self.assertEqual((self.due(result), result["everyday"]["spent"]), ([("Gym", "300", "2026-11-28")], "3000"))
        self.assertEqual([(part["holder"], part["still_to_pay"]) for part in result["savings"]["holders"]],
                         [(ANNA, "2000"), (BEN, "300")])


class InstalmentTests(ForecastCase):
    def test_an_instalment_is_due_until_it_is_paid(self):
        rows = (*BASE, *EVERYDAY)
        result = self.forecast(*rows, schedules=[schedule()])
        self.assertEqual(result["fixed"]["items"], [{
            "source": "mortgage", "schedule_id": "loan", "label": "Synthetic loan", "amount": "1500",
            "budget_amount": "1500", "expected_date": "2026-11-20", "overdue": False, "approximate": False}])
        self.assertEqual(result["month_end"]["remaining"], "2000")
        late = self.forecast(*rows, schedules=[schedule(due_day=3)])
        self.assertTrue(late["fixed"]["items"][0]["overdue"])
        for name, item in (("marked as paid", schedule(paid=("2026-11",))), ("disabled", schedule(enabled=False)),
                           ("ended", schedule(end="2026-11-19")), ("not started", schedule(start="2026-11-21")),
                           ("other currency", schedule(currency="EUR"))):
            with self.subTest(name):
                self.assertEqual(self.due(self.forecast(*rows, schedules=[item])), [])

    def test_a_series_that_pays_a_schedule_replaces_it_for_that_month_only(self):
        paid, hint = series("Synthetic lender", "1500", "2026-09-05", "2026-10-05", "2026-11-05",
                            category="cat-mortgage")
        rows = (*BASE, *EVERYDAY, *paid)
        result = self.forecast(*rows, hints=[hint], schedules=[schedule(due_day=5)])
        self.assertEqual((self.due(result), result["spent"]), ([], "4000"))
        october, hint = series("Synthetic lender", "1500", "2026-08-15", "2026-09-15", "2026-10-15",
                               category="cat-mortgage")
        result = self.forecast(*BASE, *EVERYDAY, *october, hints=[hint], schedules=[schedule(due_day=15)])
        self.assertEqual(self.due(result), [("Synthetic loan", "1500", "2026-11-15")])

    @staticmethod
    def linked(label, amount, *days, category="cat-mortgage"):
        """A series that the owner linked to a loan by its reference number."""
        rows, hint = series(label, amount, *days, category=category)
        return rows, hint, loan_reference_candidates(label, owner="owner", secret=SECRET)

    def test_a_linked_instalment_can_have_another_amount(self):
        paid, hint, references = self.linked("RATA KREDYTU NR 12345678901", "1312.40",
                                             "2026-09-05", "2026-10-05", "2026-11-05")
        plan = schedule(due_day=5, references=references)
        rows = (*BASE, *EVERYDAY, *paid)
        self.assertEqual(self.due(self.forecast(*rows, hints=[hint], schedules=[plan], secret=SECRET)), [])
        # The link can't be read without the key, so the instalment stays on the list until it is marked as paid.
        self.assertEqual(self.due(self.forecast(*rows, hints=[hint], schedules=[plan])),
                         [("Synthetic loan", "1500", "2026-11-05")])

    def test_a_linked_insurance_does_not_pay_the_instalment(self):
        paid, hint, references = self.linked("UBEZPIECZENIE KREDYTU NR 12345678901", "25",
                                             "2026-09-08", "2026-10-08", "2026-11-08", category="cat-home")
        rows = (*BASE, *EVERYDAY, *paid, RentTests.RENT)
        result = self.forecast(*rows, hints=[hint], schedules=[schedule(due_day=5, references=references)], secret=SECRET)
        # The rent of 1200 covers the instalment, although the insurance is in another category.
        self.assertEqual([(item["label"], item["amount"], item["budget_amount"]) for item in result["fixed"]["items"]],
                         [("Synthetic loan", "1500", "300")])
        self.assertEqual(result["everyday"]["spent"], "3000")
        # A schedule for the insurance itself is paid by it.
        cover = schedule(amount="25", due_day=5, references=references)
        self.assertEqual(self.due(self.forecast(*rows, hints=[hint], schedules=[cover], secret=SECRET)), [])

    def test_a_schedule_for_the_instalment_and_its_insurance_is_paid_by_both(self):
        plan = replace(schedule(due_day=5), label="Synthetic loan with insurance")
        for month, due in ((11, []), (10, [("Synthetic loan with insurance", "1500", "2026-11-05")])):
            with self.subTest(month=month):
                days = [f"2026-{number:02d}-05" for number in range(month - 2, month + 1)]
                instalment, loan = series("RATA KREDYTU", "1475", *days, category="cat-mortgage")
                premium, insurance = series("UBEZPIECZENIE KREDYTU", "25", *days, category="cat-mortgage")
                result = self.forecast(*BASE, *EVERYDAY, *instalment, *premium, hints=[loan, insurance], schedules=[plan])
                self.assertEqual(self.due(result), due)

    def test_a_payment_that_the_owner_leaves_out_of_the_budget_still_leaves_the_account(self):
        paid, hint = series("Synthetic lender", "1500", "2026-08-20", "2026-09-20", "2026-10-20")
        left_out = [{**row, "effective": {**row["effective"], "kind": "excluded"}} for row in paid]
        result = self.forecast(*BASE, *EVERYDAY, *left_out, hints=[replace(hint, matching_only=True)],
                               schedules=[schedule()], accounts=[account(now=noon("2026-11-10"))])
        self.assertEqual([(item["amount"], item["budget_amount"]) for item in result["fixed"]["items"]], [("1500", "0")])
        self.assertEqual((result["month_end"]["remaining"], result["savings"]["still_to_pay"]), ("3500", "3500"))

    def test_one_debit_of_the_same_amount_pays_one_instalment(self):
        # A new loan has too few payments for a series.
        debit = tx("new-loan", "1500", "2026-11-04", category="cat-mortgage")
        plans = [schedule("one", due_day=5), schedule("two", due_day=6)]
        result = self.forecast(*BASE, *EVERYDAY, debit, schedules=plans)
        self.assertEqual(self.due(result), [("Synthetic two", "1500", "2026-11-06")])
        second = tx("new-loan-2", "1500", "2026-11-05", category="cat-mortgage")
        self.assertEqual(self.due(self.forecast(*BASE, *EVERYDAY, debit, second, schedules=plans)), [])
        for name, other in (("too far", tx("far", "1500", "2026-10-30")), ("other amount", tx("less", "1499", "2026-11-05")),
                            ("a refund", tx("back", "1500", "2026-11-05", kind="refund"))):
            with self.subTest(name):
                result = self.forecast(*BASE, *EVERYDAY, other, schedules=[schedule(due_day=5)])
                self.assertEqual(self.due(result), [("Synthetic loan", "1500", "2026-11-05")])

    def test_a_series_of_another_payment_does_not_pay_an_instalment(self):
        # The lender's own fee series is matched to no schedule, but its rows are known to be something else.
        gym, hint = series("Gym", "1500", "2026-09-04", "2026-10-04", "2026-11-04")
        plans = [schedule("one", due_day=5), schedule("two", due_day=5)]
        result = self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint], schedules=plans)
        self.assertEqual(self.due(result), [("Synthetic two", "1500", "2026-11-05")])

    def test_an_unpaid_instalment_from_the_end_of_last_month_still_counts_for_a_few_days(self):
        rows = (*BASE, tx("october", "3000", "2026-10-15"))
        plan = schedule(due_day=31, paid=("2026-09",))
        result = self.forecast(*rows, schedules=[plan], today="2026-11-02")
        self.assertEqual(self.due(result), [("Synthetic loan", "1500", "2026-10-31"), ("Synthetic loan", "1500", "2026-11-30")])
        debit = tx("october-instalment", "1500", "2026-11-02", category="cat-mortgage")
        result = self.forecast(*rows, debit, schedules=[plan], today="2026-11-02")
        self.assertEqual(self.due(result), [("Synthetic loan", "1500", "2026-11-30")])
        later = self.forecast(*rows, schedules=[plan], today="2026-11-06")
        self.assertEqual(self.due(later), [("Synthetic loan", "1500", "2026-11-30")])


class RentTests(ForecastCase):
    RENT = tx("rent", "1200", "2026-11-03", category="cat-rent", kind="income")

    def takes(self, result):
        return [(item["amount"], item["budget_amount"]) for item in result["fixed"]["items"]]

    def test_rent_covers_the_mortgage_before_and_after_it_is_paid(self):
        gym, hint = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")
        rows = (*BASE, *EVERYDAY, *gym, self.RENT)
        before = self.forecast(*rows, hints=[hint], schedules=[schedule(due_day=12)])
        self.assertEqual(self.takes(before), [("1500", "300"), ("300", "300")])
        self.assertEqual((before["spent"], before["month_end"]["remaining"]), ("2500", "2900"))
        paid = tx("instalment", "1500", "2026-11-10", category="cat-mortgage")
        after = self.forecast(*rows, paid, hints=[hint], schedules=[schedule(due_day=12)])
        self.assertEqual(self.takes(after), [("300", "300")])
        self.assertEqual((after["spent"], after["month_end"]["remaining"]), ("2800", "2900"))

    def test_rent_covers_several_mortgages_in_the_order_they_are_due(self):
        plans = [schedule("first", "1000", 12), schedule("second", "700", 15), schedule("third", "50", 18)]
        result = self.forecast(*BASE, *EVERYDAY, self.RENT, schedules=plans)
        self.assertEqual(self.takes(result), [("1000", "0"), ("700", "500"), ("50", "50")])

    def test_rent_beyond_the_mortgage_never_counts_as_budget(self):
        october = tx("october-rent", "2000", "2026-10-20", category="cat-rent", kind="income")
        expected = self.forecast(*BASE, *EVERYDAY, october, schedules=[schedule()])
        arrived = self.forecast(*BASE, *EVERYDAY, october, replace_day(october, "2026-11-08"), schedules=[schedule()])
        for result in (expected, arrived):
            self.assertEqual((result["budget"], result["expected_income"], self.takes(result)),
                             ("8000", "0", [("1500", "0")]))
            self.assertEqual(result["month_end"]["remaining"], "3500")

    def test_a_mortgage_refund_lowers_what_is_uncovered(self):
        refund = tx("refund", "100", "2026-11-04", category="cat-mortgage", kind="refund")
        result = self.forecast(*BASE, *EVERYDAY, self.RENT, refund, schedules=[schedule()])
        self.assertEqual(self.takes(result), [("1500", "200")])

    def test_the_category_decides_whether_rent_covers_a_payment(self):
        insurance, insurance_hint = series("Loan cover", "80", "2026-08-20", "2026-09-20", "2026-10-20",
                                           category="cat-mortgage")
        lender, lender_hint = series("Synthetic lender", "1500", "2026-08-15", "2026-09-15", "2026-10-15",
                                     category="cat-home")
        result = self.forecast(*BASE, *EVERYDAY, *insurance, *lender, self.RENT, hints=[insurance_hint, lender_hint],
                               schedules=[schedule(due_day=15)])
        self.assertEqual(self.takes(result), [("1500", "1500"), ("80", "0")])

    def test_without_rent_settings_every_payment_counts_in_full(self):
        settings = month_budget.MonthBudgetSettings(income_category_ids=("cat-salary",))
        result = self.forecast(*BASE, *EVERYDAY, self.RENT, schedules=[schedule()], settings=settings)
        self.assertEqual(self.takes(result), [("1500", "1500")])


def replace_day(row, day):
    return {**row, "entry_reference": row["entry_reference"] + day,
            "payload": {**row["payload"], "booking_date": day, "transaction_date": day}}


class UnsettledTests(ForecastCase):
    NOW = noon("2026-11-10")

    def unsettled(self, *accounts, **options):
        return self.forecast(*BASE, *EVERYDAY, accounts=accounts, **options)["unsettled"]

    def test_blocked_purchases_lower_the_forecast_but_not_the_amount_for_savings(self):
        result = self.forecast(*BASE, *EVERYDAY, accounts=[
            account(blocked="120.50", now=self.NOW), account("acc-b", "10", blocked="30", now=self.NOW),
            account("acc-c", "900", blocked="77", now=self.NOW, kind="savings")])
        self.assertEqual(result["unsettled"], {"amount": "150.5", "complete": True})
        self.assertEqual(result["month_end"]["remaining"], "3349.5")
        self.assertEqual(result["days"][0]["before"], "2650.5")
        savings = result["savings"]
        self.assertEqual((savings["left_now"], savings["still_to_pay"], savings["spare"]), ("5010", "2000", "3010"))

    def test_an_account_that_cannot_tell_makes_the_amount_incomplete(self):
        good = account("acc-b", blocked="30", now=self.NOW)
        overdraft = account(now=self.NOW, balances=[balance("ITAV", "500"), balance("ITBD", "100")])
        apart = account(blocked="9", now=self.NOW, transactions_fetched_at=self.NOW - 60)
        for name, other in (
            ("card", account(now=self.NOW, kind="credit_card", credit_limit={"amount": "9000", "currency": "PLN"})),
            ("unknown kind", account(blocked="9", now=self.NOW, kind="unknown")),
            ("old balance", account(blocked="9", now=self.NOW, fetched_at=self.NOW - 3 * 86400)),
            ("no balance", account(now=self.NOW, balances=[])),
            ("overdraft", overdraft), ("transactions read later", apart),
            ("never read together", account(blocked="9", now=self.NOW, ledger_coverage=None)),
        ):
            with self.subTest(name):
                self.assertEqual(self.unsettled(other, good), {"amount": "30", "complete": False})
        euro = account("acc-c", now=self.NOW, balances=[balance("ITAV", "1", "EUR")], currency="EUR")
        self.assertEqual(self.unsettled(good, euro), {"amount": "30", "complete": True})

    def test_a_payment_due_by_today_that_is_already_blocked_counts_once(self):
        gym, hint = series("Gym", "300", "2026-08-10", "2026-09-10", "2026-10-10")
        rows = (*BASE, *EVERYDAY, *gym)

        def evaluate(blocked, today="2026-11-10"):
            result = self.forecast(*rows, hints=[hint], accounts=[account(blocked=blocked, now=noon(today))], today=today)
            return (result["unsettled"]["amount"], result["fixed"]["amount"], result["savings"]["still_to_pay"])

        self.assertEqual(evaluate("450"), ("150", "300", "2000"))
        self.assertEqual(evaluate("300"), ("0", "300", "2000"))
        self.assertEqual(evaluate("200"), ("200", "300", "2300"))
        # Tomorrow's payment can't be what is blocked today.
        self.assertEqual(evaluate("450", "2026-11-09"), ("450", "300", "2400"))

    def test_one_blocked_amount_explains_one_payment(self):
        gym, gym_hint = series("Gym", "300", "2026-08-09", "2026-09-09", "2026-10-09")
        club, club_hint = series("Club", "200", "2026-08-10", "2026-09-10", "2026-10-10")
        result = self.forecast(*BASE, *EVERYDAY, *gym, *club, hints=[gym_hint, club_hint],
                               accounts=[account(blocked="400", now=self.NOW)])
        self.assertEqual((result["unsettled"]["amount"], result["fixed"]["amount"], result["savings"]["still_to_pay"]),
                         ("100", "500", "2200"))


class SavingsTests(ForecastCase):
    TODAY = "2026-11-20"
    NOW = noon(TODAY)
    WINDOW = replace(SETTINGS, income_window_start_day=18)

    def household(self, *, limit="5000", **options):
        """Anna 1500, Ben 600 and joint 900 of everyday spending. Anna's next salary has arrived."""
        gym, gym_hint = series("Gym", "300", "2026-08-25", "2026-09-25", "2026-10-25", account="ben")
        loan, loan_hint = series("Synthetic lender", "1500", "2026-08-26", "2026-09-26", "2026-10-26", account="joint",
                                 category="cat-mortgage")
        accounts = [
            account("anna", "5000", now=self.NOW, holder=ANNA),
            money_account("card", "credit_card", [balance("ITAV", "4200")], fetched_at=self.NOW - 3600, holder=ANNA,
                          credit_limit=None if limit is None else {"amount": limit, "currency": "PLN"}),
            account("ben", "2000", now=self.NOW, holder=BEN), account("joint", "4000", now=self.NOW, holder=JOINT)]
        return self.forecast(
            tx("first", "1", "2026-09-01"),
            tx("salary", "8000", "2026-10-20", account="anna", category="cat-salary", kind="income"),
            tx("next", "3000", "2026-11-19", account="anna", category="cat-salary", kind="income"),
            tx("a1", "1000", "2026-11-02", account="anna"), tx("a2", "500", "2026-11-03", account="card"),
            tx("b1", "600", "2026-11-04", account="ben"), tx("j1", "900", "2026-11-05", account="joint"),
            *gym, *loan, hints=[gym_hint, loan_hint], schedules=[schedule(due_day=26)], accounts=accounts,
            settings=self.WINDOW, today=self.TODAY, **options)["savings"]

    @staticmethod
    def parts(savings):
        return [(part["holder"], part["left_now"], part["still_to_pay"], part["spare"]) for part in savings["holders"]]

    def test_what_can_go_to_savings_in_total_and_from_whose_account(self):
        savings = self.household()
        self.assertEqual((savings["status"], savings["left_now"], savings["still_to_pay"], savings["spare"]),
                         ("available", "7200", "2800", "4400"))
        self.assertEqual(self.parts(savings), [(JOINT, "4000", "1800", "2200"), (ANNA, "1200", "500", "700"),
                                               (BEN, "2000", "500", "1500")])

    def test_a_missing_card_limit_leaves_only_the_others_known(self):
        savings = self.household(limit=None)
        self.assertEqual((savings["status"], savings["left_now"], savings["spare"]), ("partial", None, None))
        self.assertEqual(self.parts(savings), [(JOINT, "4000", "1800", "2200"), (ANNA, None, "500", None),
                                               (BEN, "2000", "500", "1500")])

    def small(self, *rows, accounts, **options):
        return self.forecast(*BASE, *rows, accounts=accounts, today="2026-11-29", **options)["savings"]

    def people(self, *holders):
        now = noon("2026-11-29")
        return [account(f"acc-{name}", "100", now=now, holder=holder) for name, holder in zip("abc", holders)]

    def test_the_parts_of_the_everyday_spending_add_up_to_the_cent(self):
        rows = [tx(name, "10", "2026-11-05", account=f"acc-{name}") for name in "abc"]
        savings = self.small(*rows, accounts=self.people(ANNA, BEN, JOINT))
        self.assertEqual([(part["holder"], part["still_to_pay"]) for part in savings["holders"]],
                         [(JOINT, "0.33"), (ANNA, "0.34"), (BEN, "0.33")])

    def test_refunds_of_one_holder_are_nobody_elses_spending(self):
        savings = self.small(tx("bought", "60", "2026-11-05"), tx("back", "30", "2026-11-06", account="acc-b", kind="refund"),
                             accounts=self.people(ANNA, BEN))
        self.assertEqual([part["still_to_pay"] for part in savings["holders"]], ["1", "0"])

    def test_no_holders_and_no_everyday_spending(self):
        self.assertEqual(self.small(tx("bought", "60", "2026-11-05"), accounts=self.people(None))["holders"], [])
        savings = self.small(accounts=self.people(ANNA, None))
        self.assertEqual(self.parts(savings), [(ANNA, "100", "0", "100"), (None, "100", "0", "100")])

    def test_spending_on_a_closed_account_goes_to_whoever_still_spends(self):
        old, new = tx("old", "30", "2026-11-05", account="closed"), tx("new", "30", "2026-11-06")
        savings = self.small(old, new, accounts=self.people(ANNA, BEN))
        self.assertEqual(self.parts(savings), [(ANNA, "100", "2", "98"), (BEN, "100", "0", "100")])
        savings = self.small(old, accounts=self.people(ANNA, BEN))
        self.assertEqual(self.parts(savings)[-1], (None, "0", "1", "-1"))

    def test_a_payment_from_an_unknown_account_has_no_holder(self):
        savings = self.small(accounts=self.people(ANNA), schedules=[schedule(due_day=30, amount="40")])
        self.assertEqual(self.parts(savings), [(ANNA, "100", "0", "100"), (None, "0", "40", "-40")])

    def test_only_accounts_in_the_currency_of_the_budget_count(self):
        now = noon("2026-11-29")
        euro = account("acc-b", now=now, balances=[balance("ITAV", "7", "EUR")], currency="EUR", holder=BEN)
        savings = self.small(accounts=[*self.people(ANNA), euro])
        self.assertEqual(self.parts(savings), [(ANNA, "100", "0", "100")])
        self.assertIsNone(self.small(accounts=[euro]))


class StoreTests(ProjectionCase):
    """The whole path from the stored ledger to the response."""

    def setUp(self):
        super().setUp()
        self.now = noon("2026-11-10")
        views.clear_projection_cache()
        self.addCleanup(views.clear_projection_cache)
        self.categories = {name: self.store.create_category("owner", f"Synthetic {name}")["id"]
                           for name in ("salary", "rent", "mortgage", "food")}
        self.pay("salary", "8000", "2026-11-01", kind="income")
        self.pay("rent", "1200", "2026-11-03", kind="income")
        self.pay("food", "1", "2026-09-01")
        self.pay("food", "500", "2026-10-15")
        self.pay("food", "2500", "2026-11-05")
        for day in ("2026-08-20", "2026-09-20", "2026-10-20"):
            self.pay("food", "300", day, name="Synthetic gym")
        with self.sessions.begin() as session:
            for name in "bcd":
                session.get(db.BudgetAccount, self.accounts[name]).enabled = False
            row = session.get(db.BudgetAccount, self.accounts["a"])
            row.kind, row.kind_confirmed_at = "current", self.now
            row.balances_json = json.dumps([balance("ITAV", "7000"), balance("ITBD", "7040")])
            for operation in ("balances", "transactions"):
                session.merge(db.BudgetComponent(account_id=row.id, operation=operation, last_success=self.now - 60))
            session.merge(db.AppMeta(key=f"budget_account_ledger_coverage:{row.id}", value=json.dumps({
                "balances_at": self.now - 60, "transactions_at": self.now - 60,
                "date_from": "2026-08-01", "date_to": "2026-11-10"})))
        self.store.set_account_holder("owner", self.accounts["a"], {"kind": "person", "name": "Anna"}, actor="owner")
        self.mortgage = self.store.save_mortgage_schedule(
            "owner", schedule_id=None, expected_version=0, label="Synthetic home loan", amount="1500",
            currency="PLN", due_day=12, start_date="2026-11-01", end_date=None, remind_days_before=3,
            destination_kind="owner_inbox", enabled=True)
        self.configure({"income_category_ids": [self.categories["salary"]], "pass_through": {
            "rent_category_id": self.categories["rent"], "mortgage_category_id": self.categories["mortgage"]}})

    def configure(self, settings):
        patcher = mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: json.dumps({"owner": settings})})
        patcher.start()
        self.addCleanup(patcher.stop)

    def pay(self, category, amount, day, *, kind="expense", name=None):
        reference = f"{category}-{day}-{amount}"
        self.add_transaction("a", reference, amount=amount, booking_date=day, transaction_date=day, currency="PLN",
                             credit_debit_indicator="CRDT" if kind == "income" else "DBIT",
                             remittance_information=[reference])
        if name is not None:
            self.metadata("a", reference, {"creditor_name": name})
        self.annotation(account="a", reference=reference, category_id=self.categories[category], kind=kind)

    def read(self, **options):
        options = {"include_pass_through_evidence": True, "include_expected_rent_pass_through": True,
                   "include_forecast": True, **options}
        budget = self.store.monthly_budget("owner", **options)
        charts = self.store.monthly_budget_charts("owner", **options)
        self.assertEqual(charts["budget"], budget)
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(json.loads(json.dumps(budget)))
        return budget

    def test_the_forecast_comes_from_the_ledger_the_balances_and_the_schedules(self):
        result = self.read()["forecast"]
        self.assertEqual(result["everyday"]["spent"], "3000")
        self.assertEqual(result["unsettled"], {"amount": "40", "complete": True})
        self.assertEqual(
            [(item["source"], item["schedule_id"], item["label"], item["amount"], item["budget_amount"],
              item["expected_date"]) for item in result["fixed"]["items"]],
            [("mortgage", self.mortgage["id"], "Synthetic home loan", "1500", "300", "2026-11-12"),
             ("recurring", None, "Synthetic gym", "300", "300", "2026-11-20")])
        self.assertEqual(result["month_end"], {"spent": "5140", "remaining": "2860"})
        self.assertEqual(result["savings"], {
            "status": "available", "left_now": "7000", "still_to_pay": "3800", "spare": "3200", "holders": [
                {"holder": ANNA, "left_now": "7000", "still_to_pay": "2300", "spare": "4700"},
                {"holder": None, "left_now": "0", "still_to_pay": "1500", "spare": "-1500"}]})

    def test_the_forecast_is_only_there_when_asked_and_only_for_the_current_month(self):
        self.assertNotIn("forecast", self.read(include_forecast=False))
        self.assertIsNotNone(self.read(period="2026-11")["forecast"])
        self.assertIsNone(self.read(period="2026-10")["forecast"])
        without = {key: value for key, value in self.read().items() if key != "forecast"}
        self.assertEqual(self.read(include_forecast=False), without)
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: ""}):
            self.assertIsNone(self.read()["forecast"])

    def test_without_rent_settings_and_without_the_rule_key(self):
        self.configure({"income_category_ids": [self.categories["salary"]]})
        self.rule_key_file.unlink()
        result = self.read()["forecast"]
        self.assertEqual([item["budget_amount"] for item in result["fixed"]["items"]], ["1500", "300"])

    def test_a_closed_account_has_no_payments_due(self):
        self.store.set_account_closed("owner", self.accounts["a"], True, actor="owner")
        result = self.read()["forecast"]
        self.assertEqual([item["source"] for item in result["fixed"]["items"]], ["mortgage"])
        self.assertIsNone(result["savings"])

    def test_limits_and_broken_data_give_the_errors_of_the_month_budget(self):
        for error, code, status in ((commitments.ForecastLimitError(), "budget_analytics_limit", 413),
                                    (commitments.ForecastDataError(), "budget_analytics_data_error", 500)):
            with self.subTest(code), mock.patch.object(self.store, "_forecast_schedules", side_effect=error):
                self.assert_invalid(self.read, code=code, status=status)


if __name__ == "__main__":
    unittest.main()
