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
from hestia.budget.month_forecast import MonthForecast, joined_series, moved_series, without_closed_series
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
       label=None, currency="PLN", source="manual", transfer="none"):
    """A booked row. ``day`` is the day of purchase and ``booked`` the day the bank booked it."""
    credit = kind in ("income", "refund")
    annotation = {"version": 1, "mode": "manual", "category_id": category, "kind": kind, "stale": False, "label": label}
    return _tx(account, reference, amount=amount, currency=currency, direction="CRDT" if credit else "DBIT",
               booking_date=booked or day, transaction_date=day, kind=kind, category_id=category, source=source,
               annotation=annotation, metadata=None if name is None else {"creditor_name": name},
               transfer_status=transfer, observed_at=noon("2026-11-01"))


def series(label, amount, *days, account="acc-a", category="cat-home", booked_after=0, **changes):
    """The booked payments of one recurring series, and the hint that the detector finds in them."""
    rows = [tx(f"{label}-{day}", amount, day, account=account, category=category, name=label,
               booked=(date.fromisoformat(day) + timedelta(days=booked_after)).isoformat()) for day in days]
    hint, = recurring.detect_recurring_charges("owner", [recurring.RecurringEntry(
        owner="owner", account_id=account, entry_reference=row["entry_reference"], amount=amount, currency="PLN",
        direction="DBIT", effective_kind="expense", date=row["payload"]["booking_date"],
        fingerprint=row["financial_fp"], counterparty_name=label) for row in rows], {account})
    return rows, replace(hint, **changes)


def kept_series(hints, transactions, closed):
    """The series of a projection: updated after a move, and without the ones of closed accounts."""
    return without_closed_series(moved_series(hints, transactions, closed), closed)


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
                 currency="PLN", closed=(), secret=None, stale=(), unread=(), rent_estimate=True,
                 include_liquidity=False):
        """The whole month budget with its forecast. Every case checks that the published figures add up."""
        now = noon(today)
        timestamps = {name: (now - 3600, now - 3600) for name in ("acc-a", "acc-b", "acc-c")}
        timestamps.update({name: (noon("2026-10-01"),) * 2 for name in stale})
        timestamps.update({name: (None, None) for name in unread})
        overview = money.evaluate_money(
            evaluated_at=now, accounts=accounts, transactions=rows, categories=CATEGORIES, settings=settings)
        pass_through = settings.pass_through
        forecast = MonthForecast(
            owner="owner", evaluation_date=today, currency=currency, hints=hints, schedules=schedules,
            account_timestamps=timestamps, accounts=accounts, money=overview,
            mortgage_category_id=None if pass_through is None else pass_through.mortgage_category_id,
            closed_accounts=frozenset(closed), reference_secret=secret, include_liquidity=include_liquidity)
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
        self.assert_allowance(result)
        savings = result["savings"]
        if savings is None:
            return
        for part in (savings, *savings["holders"]):
            if part["left_now"] is None:
                self.assertIsNone(part["spare"])
            else:
                self.assert_sum(part["left_now"], part["still_to_pay"], part.get("at_pace", part["spare"]))
        if savings["holders"]:
            self.assert_sum(savings["still_to_pay"], *(part["still_to_pay"] for part in savings["holders"]))
            if savings["left_now"] is not None:
                self.assert_sum(savings["spare"], *(part["spare"] for part in savings["holders"]))

    def assert_allowance(self, result):
        """What is left after the fixed payments is the month end plus the everyday spending, signed."""
        allowance, end = result["allowance"], result["month_end"]
        self.assert_sum(result["budget"], result["spent"], result["unsettled"]["amount"], result["fixed"]["budget_amount"],
                        allowance["after_fixed"])
        self.assert_sum(allowance["after_fixed"], end["remaining"], result["everyday"]["expected"])
        days, pool = allowance["days"], Decimal(allowance["after_fixed"])
        self.assertEqual(days, result["everyday"]["days_left"] + 1)
        daily, weekly = Decimal(allowance["daily"]), Decimal(allowance["weekly"])
        if pool <= 0:
            self.assertEqual((allowance["daily"], allowance["weekly"]), ("0", "0"))
            return
        # Rounded to cents, a week is never more than the month has left, and a day never more than a week.
        self.assertLessEqual(abs(daily - pool / days), Decimal("0.005"))
        self.assertLessEqual(abs(weekly - pool * min(7, days) / days), Decimal("0.005"))
        self.assertTrue(0 <= daily <= weekly <= pool)

    def assert_sum(self, total, *parts):
        self.assertEqual(Decimal(total), sum(map(Decimal, parts)))

    @staticmethod
    def due(result):
        return [(item["label"], item["amount"], item["expected_date"]) for item in result["fixed"]["items"]]


class EverydayTests(ForecastCase):
    def test_left_now_minus_the_pace_and_the_fixed_payments_gives_the_month_end(self):
        gym, hint = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")
        budget = self.evaluate(*BASE, *EVERYDAY, *gym, hints=[hint], accounts=[account(now=noon("2026-11-10"))])
        self.assertEqual(budget["summary"], {"start_budget": "8000", "spent": "2500", "remaining": "5500"})
        result = budget["forecast"]
        self.assertEqual(result["everyday"], {
            "start": "2026-10-11", "end": "2026-11-09", "days": 30, "spent": "3000", "daily": "100",
            "days_left": 20, "expected": "2100", "left_out": {"limit": None, "amount": "0", "items": []}})
        self.assertEqual(result["fixed"], {"amount": "300", "budget_amount": "300", "items": [{
            "source": "recurring", "schedule_id": None, "label": "Gym", "amount": "300", "budget_amount": "300",
            "expected_date": "2026-11-20", "overdue": False, "approximate": False}]})
        self.assertEqual(result["month_end"], {"spent": "4900", "remaining": "3100"})
        self.assertEqual((result["status"], result["budget"], result["expected_income"], result["runs_out_on"]),
                         ("within_budget", "8000", "0", None))
        self.assertEqual(result["savings"], {"status": "available", "left_now": "5000", "still_to_pay": "2400",
                                             "spare": "2600", "in_transit": "0", "holders": []})
        days = {day["date"]: (day["before"], day["after"]) for day in result["days"]}
        self.assertEqual(days["2026-11-10"], ("2600", "2600"))
        self.assertEqual(days["2026-11-19"], ("3500", "3500"))
        self.assertEqual(days["2026-11-20"], ("3600", "3900"))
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
        # The screen can say what the pace left out (#760).
        self.assertEqual(result["everyday"]["left_out"], {"limit": None, "amount": "850", "items": [
            {"reason": "one_off", "date": "2026-11-03", "label": "Synthetic", "amount": "900", "counted": "0"},
            {"reason": "one_off", "date": "2026-11-04", "label": "Synthetic", "amount": "-50", "counted": "0"}]})

    def test_today_counts_until_it_reaches_the_pace(self):
        # The pace is 100 a day. Up to that amount, today's purchases were expected.
        for spent, expected, remaining in (("40", "2060", "3400"), ("100", "2000", "3400"), ("250", "2000", "3250")):
            with self.subTest(spent=spent):
                result = self.forecast(*BASE, *EVERYDAY, tx("today", spent, "2026-11-10"))
                self.assertEqual((result["everyday"]["expected"], result["month_end"]["remaining"]),
                                 (expected, remaining))
        # Money that comes back today is no reason to spend more.
        result = self.forecast(*BASE, *EVERYDAY, tx("back", "30", "2026-11-10", kind="refund"))
        self.assertEqual((result["everyday"]["expected"], result["month_end"]["remaining"]), ("2100", "3430"))
        # A booked purchase whose effective date is after today is not today's spending (#767).
        future = self.forecast(*BASE, *EVERYDAY, tx("future-dated", "100", "2026-11-11", booked="2026-11-10"))
        self.assertEqual(future["everyday"]["expected"], "2100")

    def test_an_instalment_outside_the_mortgage_category_is_not_everyday(self):
        def everyday(*schedules, settings=SETTINGS, category=None, name=None):
            row = tx("transfer-to-bank", "1500.00", "2026-10-22", category=category, name=name)
            return self.forecast(*BASE, *EVERYDAY, row, schedules=schedules, settings=settings)["everyday"]["spent"]

        paid = schedule(due_day=20, paid=("2026-10", "2026-11"))
        self.assertEqual(everyday(), "4500")
        self.assertEqual(everyday(paid), "3000")
        self.assertEqual(everyday(schedule(due_day=20, start="2026-11-01")), "4500")
        self.assertEqual(everyday(paid, category="cat-home"), "4500")
        self.assertEqual(everyday(paid, category="cat-home", name="RATA KREDYTU 7"), "3000")
        self.assertEqual(everyday(schedule(due_day=5, paid=("2026-10", "2026-11")), name="RATA KREDYTU 7"), "4500")
        without_rent = month_budget.MonthBudgetSettings(income_category_ids=("cat-salary",))
        self.assertEqual(everyday(paid, category="cat-home", settings=without_rent), "3000")

    def test_more_refunds_than_purchases_never_add_money(self):
        result = self.forecast(*BASE, tx("small", "500", "2026-11-02"), tx("back", "800", "2026-11-03", kind="refund"))
        self.assertEqual((result["everyday"]["spent"], result["everyday"]["daily"], result["everyday"]["expected"]),
                         ("-300", "0", "0"))
        self.assertEqual(result["month_end"], {"spent": "-300", "remaining": "8300"})

    def test_first_and_last_day_of_the_month(self):
        first = self.forecast(*BASE, tx("october", "3000", "2026-10-15"), today="2026-11-01")
        self.assertEqual((first["everyday"]["days_left"], first["everyday"]["expected"]), (29, "3000"))
        self.assertEqual((first["spent"], first["month_end"]["remaining"]), ("0", "5000"))
        last = self.forecast(*BASE, *EVERYDAY, tx("today", "33.33", "2026-11-30"), today="2026-11-30")
        self.assertEqual((last["everyday"]["days_left"], last["everyday"]["expected"]), (0, "50"))
        self.assertEqual(last["days"], [{"date": "2026-11-30", "before": "2583.33", "after": "2583.33"}])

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
                         ("33.33", 7, "266.67"))

    def test_currencies_stay_apart(self):
        gym, hint = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")
        rows = (*BASE, *EVERYDAY, *gym, tx("first-eur", "1", "2026-09-01", currency="EUR"),
                tx("trip", "60", "2026-11-02", currency="EUR"))
        self.assertEqual(self.forecast(*rows, hints=[hint])["everyday"]["spent"], "3000")
        euro = self.forecast(*rows, hints=[hint], schedules=[schedule()], currency="EUR")
        self.assertEqual((euro["everyday"]["spent"], euro["everyday"]["daily"], euro["fixed"]["items"]), ("60", "2", []))
        self.assertEqual(euro["status"], "no_budget")


# Four months of a shop that charges small amounts three times a month, so that a limit for large purchases exists.
def shop(*months, amount="100", name="Synthetic grocery"):
    return [tx(f"shop-{month}-{day:02}", amount, f"{month}-{day:02}", name=name)
            for month in months for day in (5, 14, 23)]


def monthly(name, *payments, account="acc-a", kind="expense"):
    """The payments of one payer, given as ``(day, amount)``."""
    return [tx(f"{name}-{day}", amount, day, name=name, account=account, kind=kind) for day, amount in payments]


class LargePurchaseTests(ForecastCase):
    """A large purchase or its refund counts in the pace only up to a limit (#760)."""

    def ledger(self, *rows, first="2026-08-01"):
        """Six purchases of 200 and twelve of 100 since August: no more than two a month are above 200."""
        groceries = [tx(f"grocery-{day}", "100", day, name="Synthetic grocery") for day in (
            "2026-08-05", "2026-08-13", "2026-08-21", "2026-08-29", "2026-09-06", "2026-09-14", "2026-09-22",
            "2026-09-30", "2026-10-08", "2026-10-16", "2026-10-24", "2026-11-01")]
        pharmacy = [tx(f"pharmacy-{day}", "200", day, name="Synthetic pharmacy") for day in (
            "2026-08-10", "2026-08-25", "2026-09-10", "2026-09-25", "2026-10-10", "2026-10-25")]
        return (tx("first", "1", first, name="Synthetic kiosk"), BASE[1], *groceries, *pharmacy, *rows)

    TV = tx("tv", "3000", "2026-10-20", account="acc-b", name="Synthetic electronics")

    def test_a_large_purchase_counts_up_to_the_limit_also_for_whose_spending_it_is(self):
        now = noon("2026-11-10")
        result = self.forecast(*self.ledger(self.TV), accounts=[account("acc-a", now=now, holder=ANNA),
                                                                account("acc-b", "1000", now=now, holder=BEN)])
        self.assertEqual(result["everyday"], {
            "start": "2026-10-11", "end": "2026-11-09", "days": 30, "spent": "700", "daily": "23.33",
            "days_left": 20, "expected": "490", "left_out": {"limit": "200", "amount": "2800", "items": [{
                "reason": "large", "date": "2026-10-20", "label": "Synthetic electronics", "amount": "3000",
                "counted": "200"}]}})
        # Ben paid 200 of the 700 that the pace counts, not 3000 of 3500.
        self.assertEqual([(part["holder"], part["still_to_pay"]) for part in result["savings"]["holders"]],
                         [(ANNA, "350"), (BEN, "140")])
        self.assertEqual(result["savings"]["still_to_pay"], "490")

    def test_a_refund_of_a_large_purchase_and_a_large_purchase_today_count_up_to_the_limit_too(self):
        back = tx("tv-back", "3000", "2026-11-03", account="acc-b", kind="refund", name="Synthetic electronics")
        sofa = tx("sofa", "1000", "2026-11-10", name="Synthetic furniture")
        everyday = self.forecast(*self.ledger(self.TV, back, sofa))["everyday"]
        self.assertEqual((everyday["spent"], everyday["daily"], everyday["expected"]), ("500", "16.67", "333.33"))
        self.assertEqual(everyday["left_out"], {"limit": "200", "amount": "0", "items": [
            {"reason": "large", "date": "2026-10-20", "label": "Synthetic electronics", "amount": "3000",
             "counted": "200"},
            {"reason": "large", "date": "2026-11-03", "label": "Synthetic electronics", "amount": "-3000",
             "counted": "-200"}]})

    def test_on_the_first_day_of_a_month_the_window_ends_with_the_last_month(self):
        everyday = self.forecast(*self.ledger(self.TV), today="2026-11-01")["everyday"]
        self.assertEqual((everyday["end"], everyday["left_out"]["limit"], everyday["spent"], everyday["expected"]),
                         ("2026-10-31", "200", "900", "870"))

    def test_a_history_shorter_than_60_days_has_no_limit(self):
        rows = self.ledger(self.TV, first="2026-08-01")[2:]  # The first purchase on 5 August: 97 days.
        self.assertEqual(self.forecast(*rows)["everyday"]["left_out"]["limit"], "200")
        rows = [row for row in rows if row["payload"]["booking_date"] >= "2026-09-14"]  # 57 days.
        everyday = self.forecast(*rows)["everyday"]
        self.assertEqual((everyday["days"], everyday["spent"], everyday["left_out"]),
                         (30, "3500", {"limit": None, "amount": "0", "items": []}))
        everyday = self.forecast(*[row for row in rows if row["payload"]["booking_date"] >= "2026-10-24"])["everyday"]
        self.assertEqual((everyday["start"], everyday["days"], everyday["left_out"]["limit"]),
                         ("2026-10-24", 17, None))

    def test_a_sparse_ledger_has_no_large_purchase_limit(self):
        # Twelve purchases of 400 and one of 20 over 180 days: 13 purchases cannot have 12 above the limit (#767).
        first = date(2026, 5, 14)
        purchases = [tx(f"p-{index}", "400", (first + timedelta(days=13 * index)).isoformat(), name="Synthetic store")
                     for index in range(11)]
        purchases.append(tx("p-11", "400", "2026-10-25", name="Synthetic store"))
        purchases.append(tx("small", "20", "2026-09-01", name="Synthetic kiosk"))
        salary = tx("salary", "8000", "2026-11-01", category="cat-salary", kind="income")
        everyday = self.forecast(salary, *purchases, today="2026-11-10")["everyday"]
        self.assertEqual((everyday["left_out"]["limit"], everyday["spent"], everyday["daily"]),
                         (None, "400", "13.33"))
        extra = [tx(f"s-{index}", "20", (first + timedelta(days=5 * index + 1)).isoformat(), name="Synthetic kiosk")
                 for index in range(11)]
        self.assertIsNone(self.forecast(salary, *purchases, *extra, today="2026-11-10")["everyday"]["left_out"]["limit"])
        extra.append(tx("s-11", "20", "2026-08-15", name="Synthetic kiosk"))
        self.assertEqual(self.forecast(salary, *purchases, *extra, today="2026-11-10")["everyday"]["left_out"]["limit"],
                         "20")

    def test_a_payment_without_any_name_has_no_label(self):
        nameless = tx("nameless", "900", "2026-11-02", label="Synthetic one-off")
        nameless["payload"]["remittance_information"] = []
        items = self.forecast(*BASE, *EVERYDAY, nameless)["everyday"]["left_out"]["items"]
        self.assertEqual(items, [{"reason": "one_off", "date": "2026-11-02", "label": None, "amount": "900",
                                  "counted": "0"}])


class IrregularPayeeTests(ForecastCase):
    """Without a recurring series, a payee of a varying amount stays everyday spending (#760).

    A shop visited once to three times a month, with amounts that vary widely, is no monthly bill that is missing late
    in the month. A large payment to it, or to a bill of a varying amount, counts in the pace up to the limit.
    """

    POWER = monthly("Synthetic power", ("2026-07-15", "210"), ("2026-08-16", "250"), ("2026-09-15", "190"),
                    ("2026-10-17", "230"), ("2026-11-16", "240"))
    HARDWARE = monthly("Synthetic hardware", ("2026-07-04", "40"), ("2026-07-19", "260"), ("2026-08-11", "120"),
                       ("2026-09-02", "30"), ("2026-09-12", "75"), ("2026-09-27", "310"), ("2026-10-09", "18"),
                       ("2026-10-30", "220"))

    def test_an_irregular_payee_is_no_missing_bill_late_in_the_month(self):
        result = self.forecast(
            tx("first", "1", "2026-07-01", name="Synthetic kiosk"), BASE[1],
            *shop("2026-07", "2026-08", "2026-09", "2026-10", "2026-11"), *self.POWER, *self.HARDWARE,
            today="2026-11-28")
        self.assertEqual(result["fixed"], {"amount": "0", "budget_amount": "0", "items": []})
        self.assertEqual(result["everyday"], {
            "start": "2026-10-29", "end": "2026-11-27", "days": 30, "spent": "500", "daily": "16.67",
            "days_left": 2, "expected": "50", "left_out": {"limit": "100", "amount": "260", "items": [
                {"reason": "large", "date": "2026-10-30", "label": "Synthetic hardware", "amount": "220",
                 "counted": "100"},
                {"reason": "large", "date": "2026-11-16", "label": "Synthetic power", "amount": "240",
                 "counted": "100"}]}})


class StatusTests(ForecastCase):
    def test_runs_out_on_the_day_the_budget_is_used_up(self):
        # 2500 spent and 100 a day from today on: 3000 is reached on the fifth day.
        salary = tx("salary", "3000", "2026-11-01", category="cat-salary", kind="income")
        result = self.forecast(BASE[0], salary, *EVERYDAY)
        self.assertEqual((result["status"], result["runs_out_on"]), ("runs_out", "2026-11-14"))
        self.assertEqual(result["month_end"], {"spent": "4600", "remaining": "-1600"})

    def test_a_fixed_payment_can_be_what_runs_the_budget_out(self):
        gym, hint = series("Gym", "3300", "2026-08-20", "2026-09-20", "2026-10-20")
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


class AllowanceTests(ForecastCase):
    """What is left after the fixed payments, per day and per week."""
    RENT = tx("rent", "1200", "2026-11-03", category="cat-rent", kind="income")

    def allowance(self, *rows, **options):
        return self.forecast(*rows, **options)["allowance"]

    def test_the_start_of_the_month_is_spread_over_every_day_of_it(self):
        # Nothing is spent yet, and the loan and the gym still have to be paid: 8000 - 1500 - 300.
        gym, hint = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")
        rows = (*BASE, tx("october", "3000", "2026-10-15"), *gym)
        result = self.forecast(*rows, hints=[hint], schedules=[schedule(due_day=12)], today="2026-11-01")
        self.assertEqual(result["spent"], "0")
        self.assertEqual(result["allowance"], {"after_fixed": "6200", "days": 30, "daily": "206.67", "weekly": "1446.67"})
        # The forecast for the month end also subtracts the everyday spending that the allowance is for.
        self.assertEqual((result["month_end"]["remaining"], result["everyday"]["expected"]), ("3200", "3000"))

    def test_booked_blocked_and_unpaid_loans_and_bills_are_taken_out(self):
        gym, hint = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")
        # Rent pays 1200 of the loan, so the budget pays 300 of it. 8000 - 2500 - 120.50 - 300 - 300.
        result = self.forecast(*BASE, *EVERYDAY, *gym, self.RENT, hints=[hint], schedules=[schedule(due_day=12)],
                               accounts=[account(blocked="120.50", now=noon("2026-11-10"))])
        self.assertEqual(result["allowance"],
                         {"after_fixed": "4779.5", "days": 21, "daily": "227.6", "weekly": "1593.17"})

    def test_a_week_is_never_more_than_the_month_has_left(self):
        # 2500 is spent and 100 a day is the pace, so 5500 is left, and so many days of November are left.
        for today, days, daily, weekly in (
            ("2026-11-10", 21, "261.9", "1833.33"), ("2026-11-23", 8, "687.5", "4812.5"),
            ("2026-11-24", 7, "785.71", "5500"), ("2026-11-25", 6, "916.67", "5500"),
            ("2026-11-29", 2, "2750", "5500"), ("2026-11-30", 1, "5500", "5500"),
        ):
            with self.subTest(today=today):
                self.assertEqual(self.allowance(*BASE, *EVERYDAY, today=today),
                                 {"after_fixed": "5500", "days": days, "daily": daily, "weekly": weekly})

    def test_nothing_is_allowed_when_the_fixed_payments_use_up_the_budget(self):
        # 8000 - 2500 - 5500 is exactly nothing, and 300 more is missing.
        for amount, missing in (("5500", "0"), ("5800", "-300")):
            with self.subTest(amount=amount):
                big, hint = series("Rent", amount, "2026-08-20", "2026-09-20", "2026-10-20")
                self.assertEqual(self.allowance(*BASE, *EVERYDAY, *big, hints=[hint]),
                                 {"after_fixed": missing, "days": 21, "daily": "0", "weekly": "0"})

    def test_a_missing_budget_leaves_nothing_to_spend(self):
        # No income is booked, so there is no budget at all.
        result = self.forecast(BASE[0], *EVERYDAY)
        self.assertEqual((result["status"], result["allowance"]["daily"], result["allowance"]["weekly"]), ("no_budget", "0", "0"))
        self.assertEqual(result["allowance"]["after_fixed"], "-2500")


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

    def test_a_weekend_can_move_a_payment_into_another_month(self):
        # October's 900 came on 2 November, because 31 October was a Saturday. November's 200 left on 30 October.
        late, late_hint = series("Kindergarten", "900", "2026-07-31", "2026-08-31", "2026-09-30", "2026-11-02")
        early, early_hint = series("Music school", "200", "2026-08-01", "2026-09-01", "2026-10-01", "2026-10-30")
        for today in ("2026-11-03", "2026-11-10", "2026-11-29"):
            with self.subTest(today=today):
                result = self.forecast(*BASE, *EVERYDAY, *late, *early, hints=[late_hint, early_hint], today=today)
                self.assertEqual(self.due(result), [("Kindergarten", "900", "2026-11-30")])

    def test_the_usual_day_is_the_one_that_most_payments_share(self):
        for today, expected, days in (
            # The last days of October, January and February were on a weekend.
            ("2027-03-10", "2027-03-31",
             ("2026-09-30", "2026-11-02", "2026-11-30", "2026-12-31", "2027-02-01", "2027-03-01")),
            ("2027-02-10", "2027-02-28", ("2026-11-30", "2026-12-31", "2027-01-31")),
            # The payment moved from the 5th to the 12th.
            ("2026-11-10", "2026-11-12", ("2026-06-05", "2026-07-05", "2026-08-12", "2026-09-12", "2026-10-12")),
        ):
            with self.subTest(today=today):
                gym, hint = series("Gym", "300", *days)
                self.assertEqual(self.due(self.forecast(*BASE, *gym, hints=[hint], today=today)),
                                 [("Gym", "300", expected)])

    def test_a_payment_can_come_every_28_or_30_days(self):
        def every(cycle, first, today):
            """What is due on this day if the payments keep coming."""
            days, day = [], date.fromisoformat(first)
            while day <= date.fromisoformat(today):
                days.append(day.isoformat())
                day += timedelta(days=cycle)
            gym, hint = series("Gym", "300", *days[-8:])
            return [item[2] for item in self.due(self.forecast(*BASE, *gym, hints=[hint], today=today))]

        # Paid on 31 August, 30 September, 30 October and 29 November.
        self.assertEqual(every(30, "2026-04-03", "2026-09-10"), ["2026-09-30"])
        self.assertEqual(every(30, "2026-04-03", "2026-10-29"), ["2026-10-30"])
        self.assertEqual(every(30, "2026-04-03", "2026-10-30"), [])
        # Twice in one month: on 1 and 29 October.
        self.assertEqual(every(28, "2026-04-16", "2026-09-30"), [])
        self.assertEqual(every(28, "2026-04-16", "2026-10-01"), ["2026-10-29"])
        gym, hint = series("Gym", "300", "2026-07-09", "2026-08-06", "2026-09-03")
        self.assertEqual(self.due(self.forecast(*BASE, *gym, hints=[hint], today="2026-10-01", stale=["acc-a"])),
                         [("Gym", "300", "2026-10-01"), ("Gym", "300", "2026-10-29")])
        # Nothing came on 18 October. November's payment is still expected.
        gym, hint = series("Gym", "300", "2026-07-26", "2026-08-23", "2026-09-20")
        self.assertEqual(self.due(self.forecast(*BASE, *gym, hints=[hint], today="2026-11-02")), [("Gym", "300", "2026-11-15")])

    def test_a_late_payment_is_added_today(self):
        gym, hint = series("Gym", "300", "2026-08-05", "2026-09-05", "2026-10-05")
        result = self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint])
        self.assertEqual([(item["expected_date"], item["overdue"]) for item in result["fixed"]["items"]],
                         [("2026-11-05", True)])
        self.assertEqual(result["days"][0], {"date": "2026-11-10", "before": "2600", "after": "2900"})
        # No payment for over 45 days: the series has ended.
        gone = self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint], today="2026-11-20")
        self.assertEqual(self.due(gone), [])

    def test_a_series_on_an_account_without_fresh_transactions_stays_due(self):
        gym, hint = series("Gym", "300", "2026-07-05", "2026-08-05", "2026-09-05")
        self.assertEqual(self.due(self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint])), [])
        result = self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint], stale=["acc-a"])
        self.assertEqual(self.due(result), [("Gym", "300", "2026-11-05")])

    def test_a_series_that_had_ended_before_the_account_was_last_read_stays_ended(self):
        # The account was last read on 1 October, 46 days after the last payment.
        gym, hint = series("Gym", "300", "2026-06-16", "2026-07-16", "2026-08-16")
        self.assertEqual(self.due(self.forecast(*BASE, *EVERYDAY, *gym, hints=[hint], stale=["acc-a"])), [])
        # Without a time of reading, the 45 days count until today.
        club, club_hint = series("Club", "40", "2026-08-05", "2026-09-05", "2026-10-05")
        result = self.forecast(*BASE, *EVERYDAY, *gym, *club, hints=[hint, club_hint], unread=["acc-a"])
        self.assertEqual(self.due(result), [("Club", "40", "2026-11-05")])

    def test_a_title_with_the_name_of_a_creditor_is_another_payment(self):
        gym, hint = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")
        self.assertEqual(hint.label_source, "counterparty_name")
        other = tx("other", "300", "2026-11-08", account="acc-b", name="Ben Example")
        other["payload"]["remittance_information"] = ["Gym"]
        self.assertEqual(self.due(self.forecast(*BASE, *gym, other, hints=[hint])), [("Gym", "300", "2026-11-20")])
        kept, = kept_series((hint,), [other], frozenset({"acc-a"}))
        self.assertTrue(kept.matching_only)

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
        rows = (*BASE, *EVERYDAY, *gym)
        result = self.forecast(*rows, moved, hints=[hint], accounts=accounts, today="2026-11-10")
        self.assertEqual((self.due(result), result["everyday"]["spent"]), ([("Gym", "300", "2026-11-28")], "3000"))
        self.assertEqual([(part["holder"], part["still_to_pay"]) for part in result["savings"]["holders"]],
                         [(ANNA, "2100"), (BEN, "300")])
        # The old account's last payment is over 45 days ago by now, but the new one's isn't.
        dearer = tx("moved", "310", "2026-10-28", account="acc-b", name="Gym")
        result = self.forecast(*rows, dearer, hints=[hint], closed=("acc-a", "acc-b"), today="2026-11-20")
        self.assertEqual(self.due(result), [])
        for closed in ((), ("acc-a",)):
            with self.subTest(closed=closed):
                result = self.forecast(*rows, dearer, hints=[hint], closed=closed, today="2026-11-20")
                self.assertEqual(self.due(result), [("Gym", "310", "2026-11-28")])
                self.assertEqual(result["everyday"]["spent"], "2500")

    def test_a_series_that_returns_to_its_first_account_counts_once(self):
        gym, hint = series("Gym", "300", "2026-07-28", "2026-08-28", "2026-09-28")
        away = tx("away", "300", "2026-10-28", account="acc-b", name="Gym")
        back = tx("back", "310", "2026-11-28", name="Gym")
        rows = (*BASE, *EVERYDAY, *gym)
        result = self.forecast(*rows, away, back, hints=[hint], today="2026-11-29")
        self.assertEqual((self.due(result), result["everyday"]["spent"]), ([], "2500"))
        result = self.forecast(*rows, away, back, hints=[hint], today="2026-12-10")
        self.assertEqual(self.due(result), [("Gym", "310", "2026-12-28")])
        # Without a payment from another account in between, the first account's own series decides.
        result = self.forecast(*rows, tx("late", "300", "2026-10-28", name="Gym"), hints=[hint], today="2026-10-29")
        self.assertEqual(self.due(result), [("Gym", "300", "2026-10-28")])

    def test_a_series_that_keeps_changing_its_account_is_due_once(self):
        # Only the first three payments make a series. All later ones go on with it, also those of over 90 days ago.
        gym, hint = series("Gym", "300", "2026-06-20", "2026-07-20", "2026-08-20")
        later = [tx(f"gym-{day}", "300", day, account=name, name="Gym") for day, name in (
            ("2026-09-20", "acc-b"), ("2026-10-20", "acc-a"), ("2026-11-20", "acc-a"), ("2026-12-20", "acc-b"))]
        for today, due in (("2026-12-27", []), ("2027-01-10", [("Gym", "300", "2027-01-20")])):
            with self.subTest(today=today):
                result = self.forecast(*BASE, *gym, *later, tx("food", "600", "2026-12-15"), hints=[hint], today=today)
                self.assertEqual((self.due(result), result["everyday"]["spent"]), (due, "600"))

    def test_a_purchase_at_the_same_shop_does_not_take_the_place_of_a_payment(self):
        # The series moved to acc-b in October. The purchase costs 310 and is everyday spending.
        gym, hint = series("Gym", "300", "2026-07-01", "2026-08-01", "2026-09-01")
        moved = tx("gym-october", "300", "2026-10-01", account="acc-b", name="Gym")
        for label, purchase, payment in (
                ("the first account buys something", ("acc-a", "2026-10-24"), ("acc-b", "2026-11-01")),
                ("the series returns after a purchase", ("acc-b", "2026-10-24"), ("acc-a", "2026-11-01")),
                ("the series returns before a purchase", ("acc-a", "2026-11-08"), ("acc-a", "2026-11-01")),
                # If both are on time, the closer day comes first, and the first account comes last on a tie.
                ("the payment is a day late", ("acc-a", "2026-11-03"), ("acc-b", "2026-11-02")),
                ("the payment is two days early", ("acc-a", "2026-11-04"), ("acc-b", "2026-10-30")),
                ("the same day on the other account", ("acc-a", "2026-11-01"), ("acc-b", "2026-11-01")),
                ("the closest one of the same account", ("acc-b", "2026-10-29"), ("acc-b", "2026-11-01"))):
            with self.subTest(label):
                rows = [*gym, moved, tx("purchase", "310", purchase[1], account=purchase[0], name="Gym"),
                        tx("gym-november", "300", payment[1], account=payment[0], name="Gym")]
                result = self.forecast(*BASE, *EVERYDAY, *rows, hints=[hint], today="2026-11-10")
                self.assertEqual((self.due(result), result["everyday"]["spent"]), ([], "3310"))
                projected, = moved_series([hint], rows, frozenset())
                self.assertEqual((projected.last_date, projected.amount, projected.account_ids),
                                 (payment[1], "300", (payment[0],)))

    def test_a_payment_marked_as_one_off_never_continues_a_series(self):
        gym, hint = series("Gym", "300", "2026-07-01", "2026-08-01", "2026-09-01")
        moved = tx("gym-october", "300", "2026-10-01", account="acc-b", name="Gym")
        for account_id in ("acc-a", "acc-b"):
            # Without the mark the same purchase is the payment of November.
            for label, due, last_date, payer in ((None, [], "2026-11-01", account_id),
                                                 ("Gift", [("Gym", "300", "2026-11-01")], "2026-10-01", "acc-b")):
                with self.subTest(account=account_id, label=label):
                    purchase = tx("purchase", "300", "2026-11-01", account=account_id, name="Gym", label=label)
                    rows = [*gym, moved, purchase]
                    result = self.forecast(*BASE, *EVERYDAY, *rows, hints=[hint], today="2026-11-10")
                    self.assertEqual(self.due(result), due)
                    projected, = moved_series([hint], rows, frozenset())
                    self.assertEqual((projected.last_date, projected.account_ids), (last_date, (payer,)))

    def test_an_on_time_payment_from_the_first_account_beats_a_later_purchase(self):
        gym, hint = series("Gym", "300", "2026-07-01", "2026-08-01", "2026-09-01")
        moved = tx("moved", "300", "2026-10-01", account="acc-b", name="Gym")
        returned = tx("returned", "300", "2026-11-01", account="acc-a", name="Gym")
        purchase = tx("purchase", "300", "2026-11-04", account="acc-b", name="Gym")
        rows = [*gym, moved, returned, purchase]
        projected, = moved_series([hint], rows, frozenset())
        self.assertEqual((projected.last_date, projected.account_ids), ("2026-11-01", ("acc-a",)))
        result = self.forecast(*BASE, *EVERYDAY, *rows, hints=[hint], today="2026-11-10")
        self.assertEqual(self.due(result), [])
        # When both accounts pay on the exact same day, the non-returned account still wins.
        same_day = tx("same-day", "300", "2026-11-01", account="acc-b", name="Gym")
        tie, = moved_series([hint], [*gym, moved, returned, same_day], frozenset())
        self.assertEqual((tie.last_date, tie.account_ids), ("2026-11-01", ("acc-b",)))

    def test_an_early_purchase_before_a_move_does_not_hide_the_real_series(self):
        gym, hint = series("Gym", "300", "2026-05-20", "2026-06-20", "2026-07-20")
        purchase = tx("purchase", "300", "2026-07-30", account="acc-b", name="Gym")
        paid = [tx(f"b-{month}", "300", f"2026-{month}-20", account="acc-b", name="Gym") for month in ("08", "09", "10")]
        rows = [*gym, purchase, *paid]
        projected, = moved_series([hint], rows, frozenset())
        self.assertEqual((projected.last_date, projected.account_ids), ("2026-10-20", ("acc-b",)))
        result = self.forecast(*BASE, *EVERYDAY, *rows, hints=[hint], today="2026-11-10")
        self.assertEqual(self.due(result), [("Gym", "300", "2026-11-20")])
        # A closer valid first payment beats an earlier valid-gap purchase, while a worse one never replaces it.
        closer = [tx("early", "300", "2026-08-15", account="acc-b", name="Gym"),
                  tx("exact", "300", "2026-08-20", account="acc-b", name="Gym")]
        chosen, = moved_series([hint], [*gym, *closer], frozenset())
        self.assertEqual(chosen.last_date, "2026-08-20")
        worse = [tx("exact", "300", "2026-08-20", account="acc-b", name="Gym"),
                 tx("late", "300", "2026-08-25", account="acc-b", name="Gym")]
        kept, = moved_series([hint], [*gym, *worse], frozenset())
        self.assertEqual(kept.last_date, "2026-08-20")

    def test_the_first_account_goes_on_with_a_series_only_on_time(self):
        gym, hint = series("Gym", "300", "2026-07-01", "2026-08-01", "2026-09-01")
        moved = tx("moved", "300", "2026-10-01", account="acc-b", name="Gym")
        for day, last in (("2026-10-26", "2026-10-01"), ("2026-10-27", "2026-10-27"), ("2026-11-06", "2026-11-06"),
                          ("2026-11-07", "2026-10-01")):
            with self.subTest(day):
                projected, = moved_series([hint], [*gym, moved, tx("back", "300", day, name="Gym")], frozenset())
                self.assertEqual(projected.last_date, last)

    def test_same_name_moved_series_break_ties_by_gap_and_ignore_same_day_order(self):
        # Equal amounts (#723 finding 6): 5 Nov belongs to the 5th-of-month plan, not the 20th-of-month one.
        rows_20, hint_20 = series("Plan", "50", "2026-07-20", "2026-08-20", "2026-09-20", "2026-10-20")
        rows_5, hint_5 = series("Plan", "50", "2026-08-05", "2026-09-05", "2026-10-05")
        moved = [tx("b-5", "50", "2026-11-05", account="acc-b", name="Plan"),
                 tx("b-20", "50", "2026-11-20", account="acc-b", name="Plan")]
        first, second = moved_series([hint_20, hint_5], [*rows_20, *rows_5, *moved], frozenset())
        self.assertEqual((first.last_date, first.account_ids), ("2026-11-20", ("acc-b",)))
        self.assertEqual((second.last_date, second.account_ids), ("2026-11-05", ("acc-b",)))

        # Same-day payments pick the closer amount regardless of entry reference order.
        low_rows, low = series("Plan", "50", "2026-08-20", "2026-09-20", "2026-10-20")
        high_rows, high = series("Plan", "55.50", "2026-08-20", "2026-09-20", "2026-10-20")
        for refs in (("a-first", "z-second"), ("z-first", "a-second")):
            with self.subTest(refs=refs):
                same_day = [tx(refs[0], "53", "2026-11-20", account="acc-b", name="Plan"),
                            tx(refs[1], "55.50", "2026-11-20", account="acc-b", name="Plan")]
                got_low, got_high = moved_series([low, high], [*low_rows, *high_rows, *same_day], frozenset())
                self.assertEqual((got_low.amount, got_high.amount), ("53", "55.5"))

        # An evicted payment is re-offered to another matching series instead of being dropped.
        evict_rows_a, evict_a = series("Plan", "50", "2026-08-20", "2026-09-20", "2026-10-20")
        evict_rows_b, evict_b = series("Plan", "50.50", "2026-08-05", "2026-09-05", "2026-10-05")
        evict_moved = [tx("b-5", "50", "2026-11-05", account="acc-b", name="Plan"),
                       tx("b-20", "50", "2026-11-20", account="acc-b", name="Plan")]
        got_a, got_b = moved_series([evict_a, evict_b], [*evict_rows_a, *evict_rows_b, *evict_moved], frozenset())
        self.assertEqual((got_a.last_date, got_b.last_date), ("2026-11-20", "2026-11-05"))

    def test_a_moved_series_ends_like_any_other(self):
        gym, hint = series("Gym", "300", "2026-07-28", "2026-08-28", "2026-09-28")
        first = tx("first-moved", "300", "2026-10-28", account="acc-b", name="Gym")
        second = tx("second-moved", "300", "2026-11-28", account="acc-b", name="Gym")

        def due(*rows, today):
            return self.due(self.forecast(*BASE, *EVERYDAY, *gym, *rows, hints=[hint], today=today))

        self.assertEqual(due(first, second, today="2026-12-13"), [("Gym", "300", "2026-12-28")])
        self.assertEqual(due(first, today="2026-12-13"), [])
        # Two months after the last payment, the same name and amount are a new purchase.
        self.assertEqual(due(second, today="2026-12-13"), [])

    def test_after_a_move_the_new_account_tells_the_usual_day(self):
        def due(*days, moved, today):
            gym, hint = series("Gym", "300", *days)
            moved = [tx(f"moved-{day}", "300", day, account="acc-b", name="Gym") for day in moved]
            result = self.forecast(*BASE, *EVERYDAY, *gym, *moved, hints=[hint], today=today)
            return [item["expected_date"] for item in result["fixed"]["items"]]

        late = ("2026-08-25", "2026-09-25", "2026-10-25")
        self.assertEqual(due(*late, moved=["2026-11-08", "2026-12-08"], today="2026-12-10"), [])
        self.assertEqual(due(*late, moved=["2026-11-08", "2026-12-08"], today="2027-01-02"), ["2027-01-08"])
        early = ("2026-08-05", "2026-09-05", "2026-10-05")
        self.assertEqual(due(*early, moved=["2026-10-28", "2026-11-28"], today="2026-12-10"), ["2026-12-28"])
        # A single payment can also be late or a purchase at the same shop, so it doesn't change the usual day.
        self.assertEqual(due(*late, moved=["2026-11-08"], today="2026-11-10"), ["2026-11-25"])
        self.assertEqual(due(*late, moved=["2026-12-02"], today="2026-12-10"), ["2026-12-25"])
        # A payment that a weekend moved doesn't change it, either.
        self.assertEqual(due("2026-07-01", "2026-08-01", "2026-09-01", moved=["2026-10-01", "2026-10-30"],
                             today="2026-11-10"), [])
        # A payment every 28 days keeps its rhythm.
        self.assertEqual(due("2026-08-10", "2026-09-07", "2026-10-05", moved=["2026-11-02"], today="2026-11-10"),
                         ["2026-11-30"])

    def test_a_moved_payment_joins_the_series_with_the_closest_amount(self):
        mobile_50, hint_50 = series("Mobile", "50", "2026-08-10", "2026-09-10", "2026-10-10")
        mobile_52, hint_52 = series("Mobile", "52", "2026-08-12", "2026-09-12", "2026-10-12")
        paid_52 = tx("moved-52", "52", "2026-11-12", account="acc-b", name="Mobile")
        closed = frozenset({"acc-a"})
        kept_50, kept_52 = kept_series((hint_50, replace(hint_52, observed_amounts=())), [paid_52], closed)
        self.assertTrue(kept_50.matching_only)
        self.assertFalse(kept_52.matching_only)
        self.assertEqual((kept_52.amount, kept_52.last_date, kept_52.account_ids, kept_52.observed_amounts),
                         ("52", "2026-11-12", ("acc-b",), ()))
        result = self.forecast(*BASE, *EVERYDAY, *mobile_50, *mobile_52, paid_52,
                               hints=[hint_50, hint_52], closed=["acc-a"], today="2026-12-01")
        self.assertEqual(self.due(result), [("Mobile", "52", "2026-12-12")])
        # When both lines move and pay 52 two days apart in the same month, each series takes one payment.
        earlier_52 = tx("moved-earlier", "52", "2026-11-10", account="acc-b", name="Mobile")
        both_50, both_52 = kept_series((hint_50, hint_52), [earlier_52, paid_52], closed)
        self.assertEqual((both_50.matching_only, both_50.amount, both_50.last_date), (False, "52", "2026-11-12"))
        self.assertEqual((both_52.matching_only, both_52.amount, both_52.last_date), (False, "52", "2026-11-10"))
        # When every series is already matching_only or receipt-labelled, hints return untouched.
        self.assertEqual(kept_series((replace(hint_50, matching_only=True),), [paid_52], closed),
                         (replace(hint_50, matching_only=True),))


class JoinedSeriesTests(unittest.TestCase):
    """From its third payment on, a new account has a series of its own."""

    def setUp(self):
        _, self.old = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")

    @staticmethod
    def starting(first, *, label="Gym", amount="300", account="acc-b"):
        days = [(date.fromisoformat(first) + timedelta(days=30 * index)).isoformat() for index in range(3)]
        return series(label, amount, *days, account=account)[1]

    def test_a_series_that_starts_where_another_account_stopped_goes_on_with_it(self):
        # At most one month may overlap, and a whole month may be missing.
        for first in ("2026-10-02", "2026-10-20", "2026-11-20", "2026-12-04"):
            with self.subTest(first=first):
                new = self.starting(first)
                self.assertEqual(joined_series((self.old, new)), (replace(new, match_evidence=self.old.evidence),))
        # Later, the price can be another one.
        new = replace(self.starting("2026-11-20", amount="330"), amount="400")
        self.assertEqual(len(joined_series((new, self.old))), 1)
        self.assertEqual(len(joined_series((self.old, replace(new, observed_amounts=())))), 2)
        # Evaluation date allows a series starting on that date, not completely after it.
        on_day = self.starting("2026-11-20")
        self.assertEqual(len(joined_series((self.old, on_day), evaluation_date="2026-11-20")), 1)
        self.assertEqual(joined_series((self.old, on_day), evaluation_date="2026-11-19"), (self.old, on_day))
        # Fee series may only join other fee series.
        old_fee, new_fee = replace(self.old, remittance_fee=True), replace(on_day, remittance_fee=True)
        self.assertEqual(len(joined_series((old_fee, new_fee))), 1)

    def test_what_is_not_the_same_series_stays(self):
        parallel_old = series("Gym", "300", "2026-10-05", "2026-11-05", "2026-12-05")[1]
        parallel_new = series("Gym", "300", "2026-11-15", "2026-12-15", "2027-01-15", account="acc-b")[1]
        self.assertEqual(joined_series((parallel_old, parallel_new), evaluation_date="2027-01-16"),
                         (parallel_old, parallel_new))
        aug_nov = series("Gym", "300", "2026-08-02", "2026-09-02", "2026-10-02", "2026-11-02")[1]
        oct_dec = series("Gym", "300", "2026-10-12", "2026-11-12", "2026-12-12", account="acc-b")[1]
        self.assertEqual(joined_series((aug_nov, oct_dec)), (aug_nov, oct_dec))
        for other in (self.starting("2026-09-27"), self.starting("2026-09-28"), self.starting("2026-12-05"),
                      self.starting("2026-11-20", amount="331"), self.starting("2026-11-20", label="Other gym"),
                      self.starting("2026-12-04", account="acc-a"),
                      replace(self.starting("2026-11-20"), currency="EUR"),
                      replace(self.starting("2026-11-20"), remittance_fee=True),
                      replace(self.starting("2026-11-20"), receipt_label=True)):
            with self.subTest(other=other):
                self.assertEqual(joined_series((self.old, other)), (self.old, other))
        fee = replace(self.old, remittance_fee=True)
        receipt = replace(self.old, receipt_label=True)
        new = self.starting("2026-11-20")
        self.assertEqual(joined_series((fee, new)), (fee, new))
        self.assertEqual(joined_series((receipt, new)), (receipt, new))

    def test_a_series_can_move_more_than_once(self):
        second, back = self.starting("2026-11-20"), self.starting("2027-02-18", account="acc-a")
        zoo = self.starting("2026-11-02", label="Zoo")
        expected = replace(back, match_evidence=(*self.old.evidence, *second.evidence))
        self.assertEqual(joined_series((zoo, self.old, second, back)), (zoo, expected))
        self.assertEqual(joined_series((back, second, zoo, self.old)), (expected, zoo))

    def test_each_series_goes_on_with_the_closest_amount_once(self):
        dearer = replace(self.old, amount="310")
        new, new_dearer = self.starting("2026-11-20", amount="301"), self.starting("2026-11-21", amount="309")
        third = self.starting("2026-11-22", amount="305")
        joined = joined_series((self.old, dearer, new, new_dearer, third))
        self.assertEqual([(item.amount, len(item.match_evidence)) for item in joined],
                         [("301", 3), ("309", 3), ("305", 0)])


class InstalmentTests(ForecastCase):
    def test_an_instalment_is_due_until_it_is_paid(self):
        rows = (*BASE, *EVERYDAY)
        result = self.forecast(*rows, schedules=[schedule()])
        self.assertEqual(result["fixed"]["items"], [{
            "source": "mortgage", "schedule_id": "loan", "label": "Synthetic loan", "amount": "1500",
            "budget_amount": "1500", "expected_date": "2026-11-20", "overdue": False, "approximate": False}])
        self.assertEqual(result["month_end"]["remaining"], "1900")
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

    def test_a_linked_insurance_is_listed_unless_the_schedule_includes_it(self):
        days = ("2026-08-07", "2026-09-07", "2026-10-07")
        insurance, insurance_hint, references = self.linked("UBEZPIECZENIE KREDYTU NR 12345678901", "25", *days)
        loan = ("Synthetic loan", "1500", "2026-11-05")
        listed = (commitments._bounded_label("UBEZPIECZENIE KREDYTU NR 12345678901"), "25", "2026-11-07")
        for name, amount, expected in (("no instalment is known", None, [loan, listed]),
                                       ("the instalment alone is the schedule's amount", "1500", [loan, listed]),
                                       ("both together are the schedule's amount", "1475", [loan])):
            with self.subTest(name):
                rows, hints = list(insurance), [insurance_hint]
                if amount is not None:
                    paid, hint, _ = self.linked("RATA KREDYTU NR 12345678901", amount, *days)
                    rows, hints = [*rows, *paid], [*hints, hint]
                result = self.forecast(*BASE, *EVERYDAY, *rows, hints=hints, secret=SECRET, today="2026-11-03",
                                       schedules=[schedule(due_day=5, references=references)])
                self.assertEqual(self.due(result), expected)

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
        self.assertEqual((result["month_end"]["remaining"], result["savings"]["still_to_pay"]), ("3400", "3600"))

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

    def test_a_loan_debit_can_differ_a_little_and_come_half_a_month_late(self):
        def due(amount, day, **changes):
            debit = tx("loan-debit", amount, day, **{"category": "cat-mortgage", **changes})
            rows = (*BASE, *EVERYDAY, debit)
            return len(self.due(self.forecast(*rows, schedules=[schedule(due_day=5)], today="2026-11-25")))

        for amount, day, left in (("1500.37", "2026-11-05", 0), ("1350", "2026-11-05", 0), ("1650", "2026-11-05", 0),
                                  ("1349.99", "2026-11-05", 1), ("1650.01", "2026-11-05", 1),
                                  ("1500", "2026-10-31", 0), ("1500", "2026-10-30", 1),
                                  ("1500", "2026-11-20", 0), ("1500", "2026-11-21", 1)):
            with self.subTest(amount=amount, day=day):
                self.assertEqual(due(amount, day), left)
        self.assertEqual(due("1530", "2026-11-05", category="cat-home", name="RATA KREDYTU 7"), 0)

    def test_what_can_pay_an_instalment_without_saying_that_it_is_a_loan(self):
        def due(settings=SETTINGS, **changes):
            debit = tx("debit", "1500", "2026-11-05", **{"category": None, **changes})
            result = self.forecast(*BASE, *EVERYDAY, debit, schedules=[schedule(due_day=5)], settings=settings)
            return len(self.due(result))

        without_rent = month_budget.MonthBudgetSettings(income_category_ids=("cat-salary",))
        for name, left, options in (
            ("no category", 0, {}), ("another category", 1, {"category": "cat-food"}),
            ("no mortgage category to compare with", 0, {"category": "cat-food", "settings": without_rent}),
            ("a one-off purchase", 1, {"label": "New bike"}),
            ("the owner calls it a transfer", 0, {"kind": "transfer"}), ("left out", 0, {"kind": "excluded"}),
            ("to another own account", 1, {"transfer": "suggested"}),
            ("a confirmed own transfer", 1, {"kind": "transfer", "source": "transfer", "transfer": "accepted"}),
            ("a card repayment", 1, {"kind": "transfer", "source": "default"}),
            ("a loan that looks like a transfer", 0, {"category": "cat-mortgage", "transfer": "suggested"}),
            ("a transfer that mentions a loan", 1, {"name": "RATA KREDYTU 7", "transfer": "suggested"}),
        ):
            with self.subTest(name):
                self.assertEqual(due(**options), left)

    def test_capital_and_interest_booked_apart_pay_one_instalment(self):
        days = ("2026-08-05", "2026-09-05", "2026-10-05", "2026-11-05")
        for count, today, due in ((3, "2026-11-03", [("Synthetic loan", "1500", "2026-11-05")]), (4, "2026-11-10", [])):
            with self.subTest(today=today):
                capital, first = series("Lender, capital", "1000", *days[:count], category="cat-mortgage")
                interest, second = series("Lender, interest", "500", *days[:count], category="cat-mortgage")
                result = self.forecast(*BASE, *EVERYDAY, *capital, *interest, hints=[first, second],
                                       schedules=[schedule(due_day=5)], today=today)
                self.assertEqual(self.due(result), due)

    def test_the_last_debit_tells_how_the_next_instalment_leaves(self):
        # A new loan, still without a series. The owner calls its payments transfers, so the budget doesn't see them.
        earlier = tx("september", "1500", "2026-09-07", category=None)
        last = tx("october", "1500", "2026-10-05", category=None, kind="transfer", account="acc-b")
        now = noon("2026-11-03")
        accounts = [account(now=now, holder=ANNA), account("acc-b", now=now, holder=BEN)]
        for rows in ((earlier, last), (last, earlier)):
            result = self.forecast(*BASE, *rows, accounts=accounts, schedules=[schedule(due_day=5)], today="2026-11-03")
            item, = result["fixed"]["items"]
            self.assertEqual((item["amount"], item["budget_amount"]), ("1500", "0"))
            self.assertEqual([part["still_to_pay"] for part in result["savings"]["holders"]], ["0", "1500"])

    def test_a_schedule_has_one_payer(self):
        # The bank takes 1530 for the schedule of 1500. A second loan has no schedule, but 1480 is even closer.
        first = [f"2026-{number:02}-05" for number in range(8, 12)]
        second = [f"2026-{number:02}-08" for number in range(8, 12)]
        loan, other = ("Synthetic loan", "1500", "2026-11-05"), ("Other lender", "1480", "2026-11-08")
        for name, paid, other_paid, today, due in (
            ("both to pay", 3, 3, "2026-11-03", [loan, other]), ("one paid", 4, 3, "2026-11-06", [other]),
            ("both paid", 4, 4, "2026-11-10", []), ("only the other one paid", 3, 4, "2026-11-10", [loan]),
        ):
            with self.subTest(name):
                lender, hint = series("Lender", "1530", *first[:paid], category="cat-mortgage")
                another, other_hint = series("Other lender", "1480", *second[:other_paid], category="cat-mortgage")
                rows = (*BASE, *EVERYDAY, *lender, *another)
                result = self.forecast(*rows, hints=[hint, other_hint], schedules=[schedule(due_day=5)], today=today)
                self.assertEqual(self.due(result), due)

    def test_a_payer_can_change_and_an_extra_payment_is_not_the_payer(self):
        def due(*rows, today="2026-11-10"):
            return len(self.due(self.forecast(*BASE, *EVERYDAY, *rows, schedules=[schedule(due_day=5)], today=today)))

        old = [tx(f"old-{day}", "1530", day, category="cat-mortgage", name="Old name") for day in ("2026-09-07", "2026-10-05")]
        new = tx("new", "1530", "2026-11-05", category="cat-mortgage", name="New name", account="acc-b")
        extra = tx("extra", "1500", "2026-10-06", category="cat-mortgage", name="Extra payment")
        self.assertEqual(due(*old), 1)
        self.assertEqual(due(*old, new), 0)
        self.assertEqual(due(*old, extra), 1)
        self.assertEqual(due(*old, extra, new), 0)

    def test_one_name_can_pay_two_schedules(self):
        plans = [schedule("one", due_day=5), schedule("two", "1480", due_day=8)]
        rows = [tx(f"{amount}-{day}", amount, day, category="cat-mortgage", name="Lender")
                for amount, day in (("1530", "2026-10-05"), ("1510", "2026-10-08"), ("1510", "2026-11-09"))]
        result = self.forecast(*BASE, *EVERYDAY, *rows, schedules=plans, today="2026-11-10")
        self.assertEqual(self.due(result), [("Synthetic one", "1500", "2026-11-05")])

    def test_a_loan_without_a_schedule_does_not_pay_the_instalment_of_another(self):
        days = ("2026-08-05", "2026-09-05", "2026-10-05")
        first, first_hint = series("RATA KREDYTU", "1500", *days, category="cat-mortgage")
        for paid, today, due in (
            ((), "2026-11-03", [("Synthetic loan", "1500", "2026-11-05"), ("Other lender", "1480", "2026-11-08")]),
            (("2026-11-08",), "2026-11-10", [("Synthetic loan", "1500", "2026-11-05")]),
        ):
            with self.subTest(today=today):
                other, other_hint = series("Other lender", "1480", "2026-08-08", "2026-09-08", "2026-10-08", *paid,
                                           category="cat-mortgage")
                result = self.forecast(*BASE, *EVERYDAY, *first, *other, hints=[first_hint, other_hint],
                                       schedules=[schedule(due_day=5)], today=today)
                self.assertEqual(self.due(result), due)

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

    def test_instalments_at_the_turn_of_the_year_and_in_february(self):
        for today, dates in (("2027-01-03", ["2026-12-31", "2027-01-31"]), ("2027-02-10", ["2027-02-28"])):
            with self.subTest(today=today):
                result = self.forecast(*BASE, schedules=[schedule(due_day=31)], today=today)
                self.assertEqual([item["expected_date"] for item in result["fixed"]["items"]], dates)


class RentTests(ForecastCase):
    RENT = tx("rent", "1200", "2026-11-03", category="cat-rent", kind="income")

    def takes(self, result):
        return [(item["amount"], item["budget_amount"]) for item in result["fixed"]["items"]]

    def test_rent_covers_the_mortgage_before_and_after_it_is_paid(self):
        gym, hint = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")
        rows = (*BASE, *EVERYDAY, *gym, self.RENT)
        before = self.forecast(*rows, hints=[hint], schedules=[schedule(due_day=12)])
        self.assertEqual(self.takes(before), [("1500", "300"), ("300", "300")])
        self.assertEqual((before["spent"], before["month_end"]["remaining"]), ("2500", "2800"))
        paid = tx("instalment", "1500", "2026-11-10", category="cat-mortgage")
        after = self.forecast(*rows, paid, hints=[hint], schedules=[schedule(due_day=12)])
        self.assertEqual(self.takes(after), [("300", "300")])
        self.assertEqual((after["spent"], after["month_end"]["remaining"]), ("2800", "2800"))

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
            self.assertEqual(result["month_end"]["remaining"], "3400")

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
        self.assertEqual(result["month_end"]["remaining"], "3249.5")
        self.assertEqual(result["days"][0]["before"], "2750.5")
        savings = result["savings"]
        self.assertEqual((savings["left_now"], savings["still_to_pay"], savings["spare"]), ("5010", "2100", "2910"))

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

        self.assertEqual(evaluate("450"), ("150", "300", "2100"))
        self.assertEqual(evaluate("300"), ("0", "300", "2100"))
        self.assertEqual(evaluate("200"), ("200", "300", "2400"))
        # Tomorrow's payment can't be what is blocked today.
        self.assertEqual(evaluate("450", "2026-11-09"), ("450", "300", "2500"))

    def test_one_blocked_amount_explains_one_payment(self):
        gym, gym_hint = series("Gym", "300", "2026-08-09", "2026-09-09", "2026-10-09")
        club, club_hint = series("Club", "200", "2026-08-10", "2026-09-10", "2026-10-10")
        result = self.forecast(*BASE, *EVERYDAY, *gym, *club, hints=[gym_hint, club_hint],
                               accounts=[account(blocked="400", now=self.NOW)])
        self.assertEqual((result["unsettled"]["amount"], result["fixed"]["amount"], result["savings"]["still_to_pay"]),
                         ("100", "500", "2300"))


class LiquidityTests(ForecastCase):
    """The no-income projection, the lowest balance within budget and the amount to move (#771)."""

    def liquid(self, *rows, today="2026-11-10", left="100", blocked="0", **options):
        cash = account(available=left, now=noon(today), blocked=blocked, holder=JOINT)
        return self.forecast(*rows, today=today, accounts=[cash], include_liquidity=True, **options)["savings"]

    @staticmethod
    def prior_salary(day, *, named=True):
        item = tx("prior", "100", f"2026-10-{day:02}", category="cat-salary", kind="income")
        if named:
            item["metadata"] = {"debtor_name": "Synthetic employer"}
        return item

    def test_pace_above_and_below_the_budget_with_expected_or_received_rent(self):
        club, hint = series("Synthetic club", "1500", "2026-09-20", "2026-10-20", "2026-11-20")
        rent = tx("rent", "1500", "2026-11-08", category="cat-rent", kind="income")
        salary = tx("salary", "8000", "2026-12-01", category="cat-salary", kind="income")
        # A full month with 31 days, a loan of 2000, other bills of 1500 and a daily pace of 210 or 150.
        for left, daily, arrived, end, at_pace, lowest, spare in (
            ("8000", 210, False, "-510", "-2010", "0", "0"),
            ("7000", 210, False, "-510", "-3010", "-1000", "-1000"),
            ("11000", 210, False, "-510", "990", "3000", "990"),
            ("8000", 150, False, "1350", "-150", "1350", "0"),
            ("9500", 150, True, "1350", "1350", "1350", "1350"),
        ):
            with self.subTest(left=left, daily=daily):
                rows = [*club, salary, rent, tx("food", str(daily * 30), "2026-11-15")]
                if arrived:
                    rows.append(replace_day(rent, "2026-12-01"))
                options = dict(today="2026-12-01", schedules=[schedule(amount="2000", due_day=12)], hints=[hint],
                               accounts=[account(available=left, now=noon("2026-12-01"), holder=JOINT)])
                current = self.forecast(*rows, include_liquidity=True, **options)
                legacy = self.forecast(*rows, **options)
                self.assertEqual(current["month_end"], legacy["month_end"])
                self.assertEqual(current["month_end"]["remaining"], end)
                old, new = legacy["savings"], current["savings"]
                self.assertNotIn("at_pace", old)
                self.assertEqual((old["spare"], new["at_pace"], new["in_budget"], new["spare"]),
                                 (at_pace, at_pace, lowest, spare))
                self.assertEqual(new["lowest_on"], "2026-12-31")
                self.assertEqual(new["rent_cover"], "0" if arrived else "1500")
                self.assertEqual(new["expected_income"], "0")
                self.assertEqual(new["everyday_in_budget"], "6000" if daily == 210 else "4650")
                self.assertTrue(old["holders"])
                self.assertEqual(new["holders"], old["holders"] if Decimal(spare) > 0 else [])

    def test_only_a_small_end_of_month_estimate_is_quiet_and_the_exact_gap_remains(self):
        # Ten a day across 21 days. A full day of spending still warrants a warning.
        for left, gap, minor in (("209.99", "-0.01", True), ("201", "-9", True), ("200", "-10", False)):
            with self.subTest(left=left):
                savings = self.liquid(*BASE, tx("food", "300", "2026-10-19"), left=left)
                self.assertEqual((savings["in_budget"], savings["spare"], savings["shortfall_is_minor"]),
                                 (gap, gap, minor))
        # A bill that cannot be paid before a deposit is a warning even for a tiny month-end gap.
        savings = self.liquid(BASE[0], self.prior_salary(15), tx("food", "300", "2026-10-19"),
                              today="2026-11-01", left="0", schedules=[schedule(amount="0.01", due_day=5)])
        self.assertFalse(savings["shortfall_is_minor"])

    def test_money_that_arrives_after_the_due_date_cannot_pay_the_instalment(self):
        # Same month end (+50), but only an earlier or same-day deposit prevents a gap.
        for payday, lowest, spare in ((3, "50", "0"), (5, "50", "0"), (15, "-50", "-50")):
            with self.subTest(payday=payday):
                savings = self.liquid(BASE[0], self.prior_salary(payday), today="2026-11-01",
                                      schedules=[schedule(amount="150", due_day=5)],
                                      settings=replace(SETTINGS, pass_through=None))
                self.assertEqual((savings["expected_income"], savings["rent_cover"], savings["at_pace"]),
                                 ("100", "0", "-50"))
                self.assertEqual((savings["in_budget"], savings["lowest_on"], savings["spare"]),
                                 (lowest, "2026-11-05", spare))

    def test_daily_spending_before_a_deposit_can_be_the_lowest_balance(self):
        # 100 of budget for 30 days, but only 40 on the account until the 15th.
        savings = self.liquid(BASE[0], self.prior_salary(15), tx("food", "300", "2026-10-19"),
                              today="2026-11-01", left="40")
        self.assertEqual((savings["everyday_in_budget"], savings["lowest_on"]), ("100", "2026-11-14"))
        self.assertEqual((savings["in_budget"], savings["spare"]), ("-6.67", "-6.67"))

    def test_opening_balance_and_first_minimum_count_even_on_the_day_of_an_inflow(self):
        savings = self.liquid(BASE[0], self.prior_salary(10), left="-0.01", schedules=[schedule(amount="100")])
        self.assertEqual((savings["at_pace"], savings["in_budget"], savings["spare"], savings["lowest_on"]),
                         ("-100.01", "-0.01", "-0.01", "2026-11-10"))

    def test_undated_and_overdue_income_is_only_counted_on_the_last_day(self):
        for prior in (self.prior_salary(3), self.prior_salary(15, named=False)):
            for due, low in ((29, "-50"), (30, "50")):
                with self.subTest(due=due, prior_date=prior["payload"]["booking_date"]):
                    savings = self.liquid(BASE[0], prior, schedules=[schedule(amount="150", due_day=due)])
                    self.assertEqual((savings["in_budget"], savings["lowest_on"]), (low, f"2026-11-{due}"))

    def test_rent_and_mortgage_can_be_booked_in_either_order(self):
        previous = tx("last-rent", "1200", "2026-10-12", category="cat-rent", kind="income")
        rent = replace_day(previous, "2026-11-09")
        paid = tx("paid", "1500", "2026-11-09", category="cat-mortgage")
        for booked, left, cover, at_pace in (
            ([], "8000", "1200", "4400"), ([paid], "6500", "1200", "4400"),
            ([rent], "9200", "0", "5600"), ([paid, rent], "7700", "0", "5600"),
        ):
            with self.subTest(left=left):
                savings = self.liquid(*BASE, previous, tx("food", "3000", "2026-10-15"), *booked, left=left,
                                      schedules=[schedule(due_day=10)])
                self.assertEqual((savings["rent_cover"], savings["expected_income"], savings["in_budget"],
                                  savings["at_pace"]), (cover, "0", "5600", at_pace))

    def test_rent_covers_only_eligible_net_payments_and_only_on_its_day(self):
        prior = tx("prior-rent", "2500", "2026-10-20", category="cat-rent", kind="income")
        paid = tx("paid", "1000", "2026-11-04", category="cat-mortgage")
        refund = tx("refund", "400", "2026-11-06", category="cat-mortgage", kind="refund")
        for due, low, when in ((15, "-1400", "15"), (25, "100", "10")):
            with self.subTest(due=due):
                savings = self.liquid(*BASE, prior, paid, refund, schedules=[schedule(due_day=due)])
                self.assertEqual((savings["rent_cover"], savings["in_budget"], savings["lowest_on"]),
                                 ("2100", low, f"2026-11-{when}"))

    def test_a_loan_outside_the_budget_still_leaves_the_accounts_without_rent_cover(self):
        paid, hint = series("Synthetic lender", "1500", "2026-08-20", "2026-09-20", "2026-10-20",
                            category="cat-mortgage")
        excluded = [{**item, "effective": {**item["effective"], "kind": "excluded"}} for item in paid]
        rent = tx("prior-rent", "2000", "2026-10-11", category="cat-rent", kind="income")
        savings = self.liquid(*BASE, rent, *excluded, hints=[replace(hint, matching_only=True)], schedules=[schedule()])
        self.assertEqual((savings["rent_cover"], savings["still_to_pay"], savings["spare"]), ("0", "1500", "-1400"))

    def test_a_hold_for_a_due_payment_is_not_subtracted_from_the_account_twice(self):
        club, hint = series("Synthetic club", "300", "2026-08-10", "2026-09-10", "2026-10-10")
        for amount, low in (("450", "100"), ("300", "100"), ("200", "-200")):
            with self.subTest(blocked=amount):
                savings = self.liquid(*BASE, *club, hints=[hint], blocked=amount)
                self.assertEqual((savings["at_pace"], savings["in_budget"], savings["spare"]), (low, low, low))

    def test_overspending_does_not_create_a_negative_daily_allowance(self):
        savings = self.liquid(*BASE, *EVERYDAY, schedules=[schedule(amount="5800")])
        self.assertEqual((savings["everyday_in_budget"], savings["at_pace"], savings["in_budget"], savings["spare"]),
                         ("0", "-7800", "-5700", "-5700"))

    def test_rounding_the_daily_share_does_not_lose_a_cent(self):
        # One cent over three days. A share rounded independently each day would always be zero.
        savings = self.liquid(*BASE, tx("food", "0.10", "2026-10-29"), today="2026-11-28", left="0")
        self.assertEqual((savings["everyday_in_budget"], savings["in_budget"], savings["spare"]),
                         ("0.01", "-0.01", "-0.01"))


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
                         ("available", "7200", "2900", "4300"))
        self.assertEqual(self.parts(savings), [(JOINT, "4000", "1830", "2170"), (ANNA, "1200", "550", "650"),
                                               (BEN, "2000", "520", "1480")])

    def test_a_missing_card_limit_leaves_only_the_others_known(self):
        savings = self.household(limit=None)
        self.assertEqual((savings["status"], savings["left_now"], savings["spare"]), ("partial", None, None))
        self.assertEqual(self.parts(savings), [(JOINT, "4000", "1830", "2170"), (ANNA, None, "550", None),
                                               (BEN, "2000", "520", "1480")])

    def test_liquidity_keeps_an_unknown_opening_balance_unknown(self):
        savings = self.household(limit=None, include_liquidity=True)
        self.assertEqual(savings["status"], "partial")
        for field in ("left_now", "at_pace", "in_budget", "lowest_on", "spare"):
            self.assertIsNone(savings[field])
        self.assertEqual(savings["holders"], [])
        self.assertEqual(savings["still_to_pay"], "2900")

    def small(self, *rows, accounts, **options):
        return self.forecast(*BASE, *rows, accounts=accounts, today="2026-11-29", **options)["savings"]

    def people(self, *holders):
        now = noon("2026-11-29")
        return [account(f"acc-{name}", "100", now=now, holder=holder) for name, holder in zip("abc", holders)]

    def test_the_parts_of_the_everyday_spending_add_up_to_the_cent(self):
        rows = [tx(name, "10", "2026-11-05", account=f"acc-{name}") for name in "abc"]
        savings = self.small(*rows, accounts=self.people(ANNA, BEN, JOINT))
        self.assertEqual([(part["holder"], part["still_to_pay"]) for part in savings["holders"]],
                         [(JOINT, "0.67"), (ANNA, "0.66"), (BEN, "0.67")])

    def test_refunds_of_one_holder_are_nobody_elses_spending(self):
        savings = self.small(tx("bought", "60", "2026-11-05"), tx("back", "30", "2026-11-06", account="acc-b", kind="refund"),
                             accounts=self.people(ANNA, BEN))
        self.assertEqual([part["still_to_pay"] for part in savings["holders"]], ["2", "0"])

    def test_no_holders_and_no_everyday_spending(self):
        self.assertEqual(self.small(tx("bought", "60", "2026-11-05"), accounts=self.people(None))["holders"], [])
        savings = self.small(accounts=self.people(ANNA, None))
        self.assertEqual(self.parts(savings), [(ANNA, "100", "0", "100"), (None, "100", "0", "100")])

    def test_spending_on_a_closed_account_goes_to_whoever_still_spends(self):
        old, new = tx("old", "30", "2026-11-05", account="closed"), tx("new", "30", "2026-11-06")
        savings = self.small(old, new, accounts=self.people(ANNA, BEN), closed=["closed"])
        self.assertEqual(self.parts(savings), [(ANNA, "100", "4", "96"), (BEN, "100", "0", "100")])
        savings = self.small(old, accounts=self.people(ANNA, BEN), closed=["closed"])
        self.assertEqual(self.parts(savings)[-1], (None, "0", "2", "-2"))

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
        self.assertEqual(result["month_end"], {"spent": "5240", "remaining": "2760"})
        self.assertEqual(result["savings"], {
            "status": "available", "left_now": "7000", "still_to_pay": "3900", "spare": "3100", "holders": [
                {"holder": ANNA, "left_now": "7000", "still_to_pay": "2400", "spare": "4600"},
                {"holder": None, "left_now": "0", "still_to_pay": "1500", "spare": "-1500"}]})

    def test_the_forecast_is_only_there_when_asked_and_only_for_the_current_month(self):
        self.assertNotIn("forecast", self.read(include_forecast=False))
        self.assertIsNotNone(self.read(period="2026-11")["forecast"])
        self.assertIsNone(self.read(period="2026-10")["forecast"])
        without = {key: value for key, value in self.read().items() if key != "forecast"}
        self.assertEqual(self.read(include_forecast=False), without)
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: ""}):
            self.assertIsNone(self.read()["forecast"])

    def test_only_a_client_that_knows_it_gets_what_the_pace_left_out(self):
        self.assertNotIn("left_out", self.read()["forecast"]["everyday"])
        self.assertEqual(self.read(include_left_out=True)["forecast"]["everyday"]["left_out"],
                         {"limit": None, "amount": "0", "items": []})

    def test_only_a_client_that_knows_it_gets_what_is_left_after_the_fixed_payments(self):
        self.assertNotIn("allowance", self.read()["forecast"])
        forecast = self.read(include_allowance=True)["forecast"]
        self.assertEqual(forecast["allowance"]["days"], forecast["everyday"]["days_left"] + 1)
        self.assertEqual(Decimal(forecast["allowance"]["after_fixed"]),
                         Decimal(forecast["month_end"]["remaining"]) + Decimal(forecast["everyday"]["expected"]))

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

    def projected(self):
        """The series in the forecast by month, in the cash flow projection and in the month forecast."""
        months = self.store.forecast("owner", months="2")["months"]
        days = self.store.cashflow_projection("owner", currency="PLN", horizon_days=60)["days"]
        fixed = self.read()["forecast"]["fixed"]["items"]
        return ([item["expected_date"] for month in months for item in month["items"] if item["source"] == "recurring"],
                [day["date"] for day in days for event in day["events"] if event["source"] == "recurring"],
                [item["expected_date"] for item in fixed if item["source"] == "recurring"])

    def test_a_series_of_a_closed_account_is_in_no_projection(self):
        due = ["2026-11-20", "2026-12-20"]
        self.assertEqual(self.projected(), (due, due, due[:1]))
        self.store.set_account_closed("owner", self.accounts["a"], True, actor="owner")
        self.assertEqual(self.projected(), ([], [], []))
        self.assertEqual(self.store.forecast("owner")["summary"]["lapsed_recurring_count"], 0)
        self.now = noon("2026-12-20")
        self.assertEqual(self.store.forecast("owner")["summary"]["lapsed_recurring_count"], 0)

    def pay_from(self, account, amount, day, name, *, title=None):
        reference = f"{account}-{name}-{day}-{amount}"
        self.add_transaction(account, reference, amount=amount, booking_date=day, transaction_date=day, currency="PLN",
                             credit_debit_indicator="DBIT", remittance_information=[title or reference])
        self.metadata(account, reference, {"creditor_name": name})
        self.annotation(account=account, reference=reference, category_id=self.categories["food"], kind="expense")

    def close_the_old_account(self):
        """The series of the tests ran on account a. Account b is open."""
        self.now = noon("2026-11-25")
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts["b"]).enabled = True
        self.store.set_account_closed("owner", self.accounts["a"], True, actor="owner")

    def test_a_loan_named_after_its_title_goes_on_from_an_open_account(self):
        for day in ("2026-08-14", "2026-09-14", "2026-10-14"):
            self.pay_from("a", "900", day, "Synthetic bank", title="Loan repayment")
        self.close_the_old_account()
        self.assertEqual(self.projected()[:2], ([], []))
        self.pay_from("b", "900", "2026-11-14", "Bank with another name", title="Loan repayment")
        views.clear_projection_cache()
        self.assertEqual(self.projected(), (["2026-12-14"], ["2026-12-14", "2027-01-14"], []))
        self.now = noon("2026-12-02")
        self.assertEqual(self.projected(), (["2026-12-14", "2027-01-14"], ["2026-12-14", "2027-01-14"], ["2026-12-14"]))

    def test_a_series_that_moves_between_open_accounts_is_not_expected_twice_or_dropped_at_day_46(self):
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts["b"]).enabled = True
        self.pay_from("b", "300", "2026-11-20", "Synthetic gym")
        self.now = noon("2026-11-25")
        views.clear_projection_cache()
        self.assertEqual(self.projected(), (["2026-12-20"], ["2026-12-20", "2027-01-20"], []))
        # 47 days after old account a's last payment (2026-10-20), all three projections still expect December.
        self.now = noon("2026-12-06")
        self.assertEqual(self.projected(), (["2026-12-20", "2027-01-20"], ["2026-12-20", "2027-01-20"], ["2026-12-20"]))
        self.assertEqual(self.store.forecast("owner")["summary"]["lapsed_recurring_count"], 0)
        # Once account b is freshly read 47 days after its 2026-11-20 payment with no December payment, it lapses.
        self.now = noon("2027-01-06")
        with self.sessions.begin() as session:
            for operation in ("balances", "transactions"):
                session.merge(db.BudgetComponent(account_id=self.accounts["b"], operation=operation,
                                                 last_success=self.now - 60))
        views.clear_projection_cache()
        self.assertEqual(self.projected(), ([], [], []))
        self.assertEqual(self.store.forecast("owner")["summary"]["lapsed_recurring_count"], 1)

    def test_a_series_that_returns_to_its_first_account_goes_on(self):
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts["b"]).enabled = True
        self.pay_from("b", "300", "2026-11-20", "Synthetic gym")
        self.pay_from("a", "300", "2026-12-20", "Synthetic gym")
        self.now = noon("2026-12-22")
        views.clear_projection_cache()
        # December is paid, so nothing is expected before 20 January.
        self.assertEqual(self.projected(), (["2027-01-20"], ["2027-01-20"], []))
        self.now = noon("2027-01-05")
        due = ["2027-01-20", "2027-02-20"]
        self.assertEqual(self.projected(), (due, due, due[:1]))

    def test_category_baselines_track_moved_and_unmoved_closed_series(self):
        config = json.dumps({"owner": {"category_ids": [self.categories["food"]], "history_months": 3}})
        conflict = [{"category_id": self.categories["food"], "reason": "recurring"}]

        def baseline_sources():
            forecast = self.store.forecast("owner", months="2")
            cashflow = self.store.cashflow_projection(
                "owner", currency="PLN", horizon_days=60, include_category_baselines=True)
            return (
                forecast["summary"]["baseline_conflicts"],
                any(item["source"] == "category_baseline" for m in forecast["months"] for item in m["items"]),
                any(e["source"] == "category_baseline" for d in cashflow["days"] for e in d["events"]),
            )

        with mock.patch.dict(os.environ, {commitments.FORECAST_CONFIG_ENV: config}):
            # Unmoved closed-account series keeps blocking its category baseline until day 46, then unblocks it.
            self.store.set_account_closed("owner", self.accounts["a"], True, actor="owner")
            self.now = noon("2026-11-25")
            self.assertEqual(baseline_sources(), (conflict, False, False))
            self.now = noon("2026-12-06")
            self.assertEqual(baseline_sources(), ([], True, True))

            # Reopen account a (stale since 2026-11-10) and move the series to fresh account b on 2026-11-20.
            self.store.set_account_closed("owner", self.accounts["a"], False, actor="owner")
            with self.sessions.begin() as session:
                session.get(db.BudgetAccount, self.accounts["b"]).enabled = True
            self.pay_from("b", "300", "2026-11-20", "Synthetic gym")
            views.clear_projection_cache()
            # Day 47 after old account a's last payment: active on b, so category baseline stays blocked (no double count).
            self.now = noon("2026-12-06")
            self.assertEqual(baseline_sources(), (conflict, False, False))
            # Day 47 after account b's 2026-11-20 payment (with b fresh and a still stale): lapsed on b -> baseline returns.
            self.now = noon("2027-01-06")
            with self.sessions.begin() as session:
                for operation in ("balances", "transactions"):
                    session.merge(db.BudgetComponent(account_id=self.accounts["b"], operation=operation,
                                                     last_success=self.now - 60))
            views.clear_projection_cache()
            self.assertEqual(baseline_sources(), ([], True, True))

    def test_a_series_of_its_own_doesnt_keep_the_closed_one(self):
        self.close_the_old_account()
        for day in ("2026-08-22", "2026-09-22", "2026-10-22", "2026-11-22"):
            self.pay_from("b", "300", day, "Synthetic gym")
        views.clear_projection_cache()
        self.assertEqual(self.projected()[:2], (["2026-12-22"], ["2026-12-22", "2027-01-22"]))

    def test_a_series_that_moved_from_an_account_nobody_reads_any_more_counts_once(self):
        """The access to the old bank has ended, but its account isn't marked as closed."""
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts["b"]).enabled = True
        for month, due in (("2026-11", ["2026-12-20", "2027-01-20"]), ("2026-12", ["2027-01-20", "2027-02-20"]),
                           ("2027-01", ["2027-02-20", "2027-03-20"])):
            with self.subTest(month=month):
                self.pay_from("b", "300", f"{month}-20", "Synthetic gym")
                self.now = noon(f"{month}-25")
                with self.sessions.begin() as session:
                    session.merge(db.BudgetComponent(account_id=self.accounts["b"], operation="transactions",
                                                     last_success=self.now - 60))
                views.clear_projection_cache()
                self.assertEqual(self.projected(), (due[:1], due, []))

    def test_one_payment_keeps_one_closed_series(self):
        _, hint = series("Gym", "300", "2026-08-20", "2026-09-20", "2026-10-20")
        _, twin = series("Gym", "300", "2026-08-21", "2026-09-21", "2026-10-21", account="acc-c")
        paid = tx("new", "300", "2026-11-20", account="acc-b", name="Gym")
        closed = frozenset({"acc-a", "acc-c"})
        kept = kept_series((hint, twin), [paid], closed)
        self.assertEqual([item.matching_only for item in kept], [False, True])
        named = replace(hint, receipt_label=True)
        self.assertEqual(kept_series((named,), [], closed), (named,))

    def test_a_series_goes_on_if_an_open_account_has_paid_it_since(self):
        self.now = noon("2026-11-25")
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts["b"]).enabled = True
        self.store.set_account_closed("owner", self.accounts["a"], True, actor="owner")
        for reference, amount, day, name, kind, goes_on in (
            ("other", "300", "2026-11-19", "Another gym", "expense", False),
            ("dearer", "340", "2026-11-19", "Synthetic gym", "expense", False),
            ("earlier", "300", "2026-10-19", "Synthetic gym", "expense", False),
            ("left out", "300", "2026-11-19", "Synthetic gym", "excluded", False),
            ("moved", "310", "2026-11-20", "Synthetic gym", "expense", True),
        ):
            with self.subTest(reference):
                self.add_transaction("b", reference, amount=amount, booking_date=day, transaction_date=day,
                                     currency="PLN", credit_debit_indicator="DBIT", remittance_information=[reference])
                self.metadata("b", reference, {"creditor_name": name})
                category = self.categories["food"] if kind == "expense" else None
                self.annotation(account="b", reference=reference, category_id=category, kind=kind)
                views.clear_projection_cache()
                forecast, cashflow, _ = self.projected()
                self.assertEqual((forecast, cashflow),
                                 (["2026-12-20"], ["2026-12-20", "2027-01-20"]) if goes_on else ([], []))
        projected_items = [item for month in self.store.forecast("owner", months="2")["months"]
                           for item in month["items"] if item["source"] == "recurring"]
        self.assertEqual([item["amount"] for item in projected_items], ["310"])
        self.store.set_account_closed("owner", self.accounts["b"], True, actor="owner")
        self.assertEqual(self.projected()[:2], ([], []))

    def test_limits_and_broken_data_give_the_errors_of_the_month_budget(self):
        for error, code, status in ((commitments.ForecastLimitError(), "budget_analytics_limit", 413),
                                    (commitments.ForecastDataError(), "budget_analytics_data_error", 500)):
            with self.subTest(code), mock.patch.object(self.store, "_forecast_schedules", side_effect=error):
                self.assert_invalid(self.read, code=code, status=status)

    def test_a_schedule_with_an_impossible_date_gives_the_error_of_broken_data(self):
        with self.sessions.begin() as session:
            session.get(db.BudgetMortgageSchedule, self.mortgage["id"]).start_date = "2026-02-30"
        self.assert_invalid(self.read, code="budget_analytics_data_error", status=500)
        self.assertNotIn("forecast", self.read(include_forecast=False))


if __name__ == "__main__":
    unittest.main()
