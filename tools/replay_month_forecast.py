"""Replay past months to compare rules for the month-end forecast (#760).

For several days of each past month, the forecast is made from what was booked by then and compared with what the month
really cost. Every rule sees the same days. Nothing is written, and the report has no amounts, names or dates: errors
are relative to the current rule, whose average error is 100.

    python -m tools.replay_month_forecast                              # a made-up ledger
    python -m tools.replay_month_forecast --db hestia.db --owner NAME  # works on a temporary copy

A real ledger needs the server's HESTIA_BUDGET_MONTH_CONFIG and rule key settings, as on the server itself. Without the
key, mortgages aren't matched by their reference.

Limits: labels, categories and rules are those of today. Blocked purchases aren't replayed, because nobody stored them.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from itertools import pairwise
import json
import os
from pathlib import Path
import random
import sqlite3
from statistics import mean, median
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sqlalchemy import insert

from hestia import db, store_sql
from hestia.budget import analytics_core as core
from hestia.budget import month_forecast
from hestia.budget.analytics_views import BudgetAnalyticsViews

DAYS = (3, 7, 11, 15, 19, 23, 26, 28)
PARTS = (("early", 1, 10), ("middle", 11, 20), ("late", 21, 31))
HISTORY_DAYS = 180  # What a limit for large purchases is taken from.
MIN_HISTORY_DAYS = 60
SETTLED_DAYS = 10  # Late bookings of a month are in the ledger by then.
SYNTHETIC_OWNER = "synthetic-owner"


# The rules

def largest_by_frequency(per_month):
    """The amount that no more than ``per_month`` purchases a month exceed."""
    def limit(amounts, days):
        ordered = sorted(amounts, reverse=True)
        index = int(per_month * days / 30)
        return ordered[index] if index < len(ordered) else None
    return limit


def far_above_the_usual(amounts, _days):
    """The upper quartile plus three times the distance between the quartiles, a common test for outliers."""
    ordered = sorted(amounts)
    lower, upper = ordered[len(ordered) // 4], ordered[len(ordered) * 3 // 4]
    return upper + 3 * (upper - lower)


LIMITS = {"top1": largest_by_frequency(1), "top2": largest_by_frequency(2), "top4": largest_by_frequency(4),
          "outlier": far_above_the_usual}
# name: (limit for large purchases, what to do with the part above it, how to find bills, days of the average)
# cut: forget it. drop: forget the whole purchase. spread: average it over the whole history instead of 30 days.
RULES = {"current": (None, "cut", None, 30)}
for _limit in (None, *LIMITS):
    for _bills in (None, "lanes", "totals"):
        RULES["+".join(filter(None, (_limit and f"cut-{_limit}", _bills and f"bills-{_bills}"))) or "current"] = (
            _limit, "cut", _bills, 30)
RULES |= {"drop-top1": ("top1", "drop", None, 30), "drop-outlier": ("outlier", "drop", None, 30),
          "days60": (None, "cut", None, 60), "days90": (None, "cut", None, 90),
          "days90+bills-totals": (None, "cut", "totals", 90)}
for _limit in LIMITS:
    RULES |= {f"spread-{_limit}": (_limit, "spread", None, 30),
              f"spread-{_limit}+bills-totals": (_limit, "spread", "totals", 30)}


def monthly_lanes(items):
    """The payments of one payer as up to four monthly series, or nothing if any of them comes at another time.

    Somebody who simply buys often has payments between the monthly ones, so that such a payer has no series.
    """
    lanes = []
    for item in items:
        day = date.fromisoformat(item.day)
        for lane in lanes:
            last = date.fromisoformat(lane[-1].day)
            if 23 <= (day - last).days <= 38 and _day_distance(last, day) <= 4:
                lane.append(item)
                break
        else:
            lanes.append([item])
    return lanes if len(lanes) <= 4 and all(len(lane) >= 3 for lane in lanes) else []


def monthly_totals(items, today):
    """What a payer took in each of the last full months, or nothing if it isn't one that charges a few times a month.

    It has to charge in each of the last four months, twice a month on average at the most.
    """
    months, current = [], today.replace(day=1)
    for _ in range(4):
        current = (current - timedelta(days=1)).replace(day=1)
        months.append(current.isoformat()[:7])
    found = [[item for item in items if item.day[:7] == name] for name in months]
    if not all(found) or sum(map(len, found)) > 8:
        return []
    return [sum(Decimal(item.amount) for item in part) for part in found]


def _day_distance(left, right):
    distance = abs(left.day - right.day)
    return min(distance, 31 - distance)


class Replay(month_forecast.MonthForecast):
    """The real forecast, made once by each rule."""

    results: dict = {}

    def __init__(self, **options):
        super().__init__(**options)
        self._older = []
        self._rule = RULES["current"]

    def observe(self, row, *, direction, kind, category_id, amount, report_date):
        count = len(self._booked)
        super().observe(row, direction=direction, kind=kind, category_id=category_id, amount=amount,
                        report_date=report_date)
        start = (self._today - timedelta(days=HISTORY_DAYS)).isoformat()
        if len(self._booked) == count and direction == "DBIT" and report_date >= start:
            self._older.append(month_forecast._Booked((row["account_id"], row["entry_reference"]), report_date, amount,
                                                      category_id, kind, row))

    def evaluate(self, budget):
        for name, rule in RULES.items():
            self._rule = rule
            result = super().evaluate(budget)
            if result is not None:
                type(self).results[name] = (Fraction(result["month_end"]["spent"])
                                            - Fraction(result["unsettled"]["amount"]))
        self._rule = RULES["current"]
        return super().evaluate(budget)

    def _fixed(self):
        rows, due = super()._fixed()
        if self._rule[2] is None:
            return rows, due
        payers = defaultdict(list)
        for item in sorted((*self._older, *self._booked), key=lambda item: item.day):
            if (item.kind == "expense" and self._is_everyday(item, rows) and not item.is_own_transfer
                    and item.label is not None):
                payers[item.label].append(item)
        bills, expected = set(), []
        for label, items in payers.items():
            if self._rule[2] == "totals":
                if totals := monthly_totals(items, self._today):
                    bills.update(item.key for item in items)
                    paid = sum(Decimal(item.amount) for item in items if item.day[:7] == self._month)
                    if (rest := median(totals) - paid) > 0:
                        usual = month_forecast._usual_day([date.fromisoformat(item.day) for item in items[-6:]])
                        expected.append(month_forecast._Due(
                            self._in_this_month(usual), label, core.canonical_money(str(rest)), items[-1].payment,
                            approximate=True))
                continue
            for lane in monthly_lanes(items):
                bills.update(item.key for item in lane)
                last = lane[-1].payment
                if self._ended(last):
                    continue
                amount = core.canonical_money(str(median(sorted(Decimal(item.amount) for item in lane[-3:]))))
                expected += [month_forecast._Due(day, label, amount, last, approximate=True)
                             for day in self._expected_days([date.fromisoformat(item.day) for item in lane[-6:]])]
        return rows | bills, [*due, *expected]

    def _pace(self, fixed_rows):
        name, excess, _, length = self._rule
        booked = self._booked
        everyday = [item for item in (*self._older, *booked) if self._is_everyday(item, fixed_rows)]
        limit = None
        if name is not None and self._first_day is not None:
            history = min(HISTORY_DAYS, (self._today - date.fromisoformat(self._first_day)).days)
            amounts = [Fraction(item.amount) for item in everyday
                       if item.kind == "expense" and item.day < self._today.isoformat()]
            if history >= MIN_HISTORY_DAYS and amounts:
                limit = LIMITS[name](amounts, history)
        try:
            if length != month_forecast.PACE_DAYS:
                self._booked = everyday
            if limit is not None:
                self._booked = [_Cut(item, limit, excess == "drop") for item in self._booked]
            with patch.object(month_forecast, "PACE_DAYS", length):
                pace = super()._pace(fixed_rows)
            if limit is None or excess != "spread" or pace is None:
                return pace
            above = sum(Fraction(item.amount) - Fraction(_Cut(item, limit, False).amount) for item in everyday
                        if item.day < self._today.isoformat())
            share = month_forecast._cents(max(above, 0) * pace.days / history)
            return replace(pace, spent=core.sum_money((pace.spent, share)))
        finally:
            self._booked = booked


class _Cut:
    """A purchase or a refund whose amount counts only up to a limit."""

    def __init__(self, item, limit, drop):
        self._item = item
        amount = Fraction(item.amount)
        self.amount = item.amount if abs(amount) <= limit else "0" if drop else month_forecast._cents(
            limit if amount > 0 else -limit)

    def __getattr__(self, name):
        return getattr(self._item, name)


# The past

class PastViews(BudgetAnalyticsViews):
    """The ledger as it was on one day: without later payments, balances and marks."""

    as_of = 0.0

    def _now(self):
        return self.as_of

    @property
    def _day(self):
        return datetime.fromtimestamp(self.as_of, timezone.utc).date().isoformat()

    def _projection(self, session, owner):
        full = super()._projection(session, owner)
        return {**{key: value for key, value in full.items() if not key.startswith("_")
                   or key in ("_transfers", "_scan_limited")},
                "transactions": [row for row in full["transactions"]
                                 if core.effective_date(row["payload"]) <= self._day],
                "digest": f"{full['digest']}:{self._day}"}

    def _forecast_account_timestamps(self, session, owner):
        return {name: (self.as_of, self.as_of) for name in super()._forecast_account_timestamps(session, owner)}

    def _forecast_schedules(self, session, owner, key_context):
        schedules = super()._forecast_schedules(session, owner, key_context)
        return [{**row, "paid_months": [item for item in row["paid_months"] if item < self._day[:7]]}
                for row in schedules]

    def _closed_accounts(self, session, owner):
        return frozenset()


def noon(day):
    return datetime(day.year, day.month, day.day, 11, tzinfo=timezone.utc).timestamp()


def month_starts(first, last):
    """The first days of the full months between two days."""
    current = (first.replace(day=1) + timedelta(days=32)).replace(day=1)
    while (following := (current + timedelta(days=32)).replace(day=1)) <= last:
        yield current, following
        current = following


def replay(views, owner, currency, months, today):
    """``[(day of the month, what the month cost, {rule: forecast})]`` of the last months."""
    views.as_of = noon(today)
    with views._read(owner) as session:
        days = [core.effective_date(row["payload"]) for row in views._projection(session, owner)["transactions"]]
    if not days:
        raise SystemExit("The ledger has no payments.")
    found = []
    last = today - timedelta(days=SETTLED_DAYS)
    for start, following in list(month_starts(date.fromisoformat(min(days)), last))[-months:]:
        views.as_of = noon(today)
        actual = Fraction(views.monthly_budget(owner, period=start.isoformat()[:7], currency=currency)
                          ["summary"]["spent"])
        for number in DAYS:
            views.as_of = noon(start.replace(day=number))
            Replay.results = {}
            views.monthly_budget(owner, currency=currency, include_forecast=True)
            if Replay.results:
                found.append((number, actual, Replay.results))
    return found


def report(found):
    """The table: the average error, the bias and how often a rule promised too much, by part of the month."""
    if not found:
        raise SystemExit("No past month has enough history.")
    lines = [f"{len(found)} forecasts. Error and bias in percent of the current rule's average error in that part of the "
             "month.", "Bias above 0: the forecast expects more spending than there was. Low: how many forecasts were "
             "too low.", ""]
    parts = [("all", found), *((name, [row for row in found if low <= row[0] <= high]) for name, low, high in PARTS)]
    base = {name: mean(abs(results["current"] - actual) for _, actual, results in rows) or 1
            for name, rows in parts if rows}
    lines.append(f"{'rule':28}" + "".join(f"{name + ' err':>11}{'bias':>6}{'low':>6}" for name in base))

    def order(rule):
        return mean(abs(results[rule] - actual) for _, actual, results in found)

    for rule in sorted(RULES, key=order):
        cells = []
        for name, rows in parts:
            if rows:
                errors = [results[rule] - actual for _, actual, results in rows]
                cells.append(f"{float(100 * mean(map(abs, errors)) / base[name]):11.0f}"
                             f"{float(100 * mean(errors) / base[name]):6.0f}"
                             f"{100 * sum(error < 0 for error in errors) / len(errors):5.0f}%")
        lines.append(f"{rule:28}" + "".join(cells))
    return "\n".join(lines)


# A made-up ledger

def seed(sessions, today, number):
    """Fifteen months of a household that doesn't exist, with bills that change and a few large purchases."""
    chance = random.Random(number)
    rows = []

    def pay(day, name, amount, direction="DBIT"):
        if day <= today:
            rows.append((day, name, f"{amount:.2f}", direction))

    first = (today - timedelta(days=456)).replace(day=1)
    for offset in range((today - first).days + 1):
        day = first + timedelta(days=offset)
        for _ in range(chance.choice((0, 1, 1, 2, 3))):
            pay(day, f"Synthetic Grocery {chance.randrange(4)}", chance.uniform(15, 160))
        if chance.random() < 0.15:
            pay(day, f"Synthetic Shop {chance.randrange(40)}", chance.uniform(40, 400))
        if chance.random() < 0.025:
            pay(day, f"Synthetic Store {chance.randrange(40)}", chance.uniform(1200, 4500))
        if day.day == 5:
            pay(day + timedelta(days=chance.randrange(3)), "Synthetic Power Company", chance.uniform(150, 420))
        if day.day == 12:
            pay(day, "Synthetic Cloud", chance.uniform(60, 240))
        if day.day == 25:
            pay(day, "Synthetic Assistant", chance.uniform(300, 900))
            if chance.random() < 0.5:
                pay(day - timedelta(days=chance.randrange(3, 15)), "Synthetic Assistant", chance.uniform(40, 300))
        if day.day == 10:
            pay(day, "Synthetic Gym", 120)
        if day.day == 1:
            pay(day, "Synthetic Employer", 12000, "CRDT")
    now = noon(today)
    account = {"account_id": "synthetic-account"}
    transactions, metadata = [], []
    for index, (day, name, amount, direction) in enumerate(rows):
        reference, side = f"synthetic-{index:05d}", "creditor" if direction == "DBIT" else "debtor"
        payload = {"entry_reference": reference, "amount": amount, "currency": "PLN", "status": "BOOK",
                   "credit_debit_indicator": direction, "booking_date": day.isoformat(),
                   "value_date": day.isoformat(), "transaction_date": day.isoformat(), "remittance_information": [name]}
        transactions.append({**account, "entry_reference": reference, "observed_at": now, "source": "api",
                             "api_observed_at": now, "uncertain": False, "payload_json": json.dumps(payload)})
        metadata.append({**account, "entry_reference": reference, "owner": SYNTHETIC_OWNER, "source": "api",
                         "ledger_fingerprint": core.financial_fingerprint(payload), "observed_at": now, "version": 1,
                         "payload_json": json.dumps({f"{side}_name": name})})
    stamps = {"created_at": now, "updated_at": now, "version": 1, "owner": SYNTHETIC_OWNER}
    with sessions.begin() as session:
        session.execute(insert(db.BudgetConnection), [{
            "id": "synthetic-bank", "owner": SYNTHETIC_OWNER, "application_id": "synthetic-app", "country": "PL",
            "bank_name": "Synthetic Bank", "enabled": True, "next_attempt": now, "failures": 0}])
        session.execute(insert(db.BudgetAccount), [{
            "id": "synthetic-account", "connection_id": "synthetic-bank", "owner": SYNTHETIC_OWNER, "kind": "current",
            "identification_hash": "synthetic-account", "kind_confirmed_at": now, "enabled": True, "configured": True,
            "balances_json": "[]"}])
        session.execute(insert(db.BudgetCategory), [{"id": "synthetic-salary", "name": "Synthetic salary",
                                                     "name_key": "synthetic salary", "archived": False, **stamps}])
        session.execute(insert(db.BudgetRule), [{
            "id": "synthetic-rule", "field": "counterparty_name", "operator": "equals", "value": "Synthetic Employer",
            "category_id": "synthetic-salary", "kind": "income", "priority": 1, "enabled": True, **stamps}])
        session.execute(insert(db.BudgetTransaction), transactions)
        session.execute(insert(db.BudgetTransactionMetadata), metadata)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, help="a Hestia database; only a temporary copy of it is opened for writing")
    parser.add_argument("--owner", help="whose ledger, with --db")
    parser.add_argument("--currency", default="PLN")
    parser.add_argument("--months", type=int, default=12)
    parser.add_argument("--seed", type=int, default=1, help="another made-up ledger")
    args = parser.parse_args()
    if (args.db is None) != (args.owner is None):
        parser.error("--db and --owner belong together")
    with TemporaryDirectory(prefix="hestia-replay-") as directory:
        path = Path(directory) / "ledger.db"
        environment = {"HESTIA_DB": str(path), "HESTIA_PERSIST": "sqlite"}
        today = datetime.now(timezone.utc).date()
        if args.db is None:
            today = date(2026, 12, 31)
            environment["HESTIA_BUDGET_MONTH_CONFIG"] = json.dumps(
                {SYNTHETIC_OWNER: {"income_category_ids": ["synthetic-salary"]}})
        else:
            with closing(sqlite3.connect(f"{args.db.resolve().as_uri()}?mode=ro", uri=True)) as source, \
                 closing(sqlite3.connect(path)) as copy:
                source.backup(copy)
        with patch.dict(os.environ, environment), patch.object(month_forecast, "MonthForecast", Replay):
            engine, sessions = db.init_db()
            try:
                if args.db is None:
                    store_sql.cutover_users(engine, {SYNTHETIC_OWNER: "synthetic-unused-password"})
                    seed(sessions, today, args.seed)
                views = PastViews(sessions, cursor_secret=b"replay-only",
                                  rule_key_file=os.environ.get("HESTIA_BUDGET_RULE_KEY_FILE") if args.db else None)
                print(report(replay(views, args.owner or SYNTHETIC_OWNER, args.currency, args.months, today)))
            finally:
                engine.dispose()
                db.reset_engine_cache()


if __name__ == "__main__":
    main()
