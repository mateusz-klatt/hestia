"""Replay past months to compare rules for the everyday spending in the month-end forecast (#760).

For several days of each past month, the forecast is made from what was booked by then and compared with what the month
really cost. Every rule sees the same days. Nothing is written, and the report has no amounts, names or dates: errors
are relative to a plain average of 30 days ("mean30"), whose average error is 100. The forecast now uses cut-top2; the
replay switches that off and applies each rule itself.

    python -m tools.replay_month_forecast                              # a made-up ledger
    python -m tools.replay_month_forecast --db hestia.db --owner NAME  # works on a temporary copy

A real ledger needs the server's HESTIA_BUDGET_MONTH_CONFIG and rule key settings, as on the server itself. Without the
key, mortgages aren't matched by their reference.

Limits: labels, categories, rules and pairs of own transfers are those of today, also those that a person set after the
replayed day. A payment counts as known from its booking day, even if the bank sent it later. Blocked purchases aren't
replayed, because nobody stored them. So the table compares the rules; it doesn't say how good the forecasts on the page
were.
The large purchases that come after the day of a forecast are part of what it is compared with. No rule can know them,
so the rules differ more in their bias than in their error.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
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

DAYS = (1, 2, 3, 7, 8, 11, 15, 16, 19, 23, 24, 26, 28)  # With pairs of days in a row, for the daily moves.
PARTS = (("start", 1, 2), ("early", 3, 10), ("middle", 11, 20), ("late", 21, 31))
HISTORY_DAYS = month_forecast.LARGE_HISTORY_DAYS  # What a limit for large purchases is taken from.
MIN_HISTORY_DAYS = month_forecast.MIN_LARGE_HISTORY_DAYS
BLOCK_DAYS = 30
SETTLED_DAYS = 10  # Late bookings of a month are in the ledger by then.
IN_USE = "cut-top2"  # The rule of the forecast today. The others are compared with it month by month.
DRAWS = 2000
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


@dataclass(frozen=True)
class Rule:
    """How the everyday spending of one day is estimated.

    average: "mean" of the last ``days``, "median" of their blocks of 30 days, "fading", where a day counts half as much
    as one ``days`` later, or "blend", the middle between the mean of ``days`` and that of the whole history.
    limit: what a large purchase is. excess: what happens to the part above the limit. "cut" forgets it, "drop" forgets
    the whole purchase, "spread" averages it over the whole history.
    """

    average: str = "mean"
    days: int = 30
    limit: str | None = None
    excess: str = "cut"

    @property
    def name(self):
        average = f"{self.average}{self.days}"
        if self.limit is None:
            return average
        return f"{self.excess}-{self.limit}" + ("" if average == "mean30" else f"+{average}")


AVERAGES = [("mean", days) for days in (30, 60, 90, 180)] + [("median", 90), ("median", 180)] + [
    ("fading", days) for days in (15, 30, 60)] + [("blend", 30)]
RULES = {rule.name: rule for rule in (
    *(Rule(average, days) for average, days in AVERAGES),
    *(Rule(limit=limit, excess=excess) for excess in ("cut", "spread") for limit in LIMITS),
    Rule(limit="top1", excess="drop"), Rule(limit="top2", excess="drop"),
    *(Rule(average, days, "top2", excess) for excess in ("cut", "spread")
      for average, days in (("mean", 60), ("mean", 90), ("fading", 30))),
)}


class Replay(month_forecast.MonthForecast):
    """The real forecast, made once by each rule. Its own limit for large purchases is switched off."""

    results: dict = {}

    def __init__(self, **options):
        super().__init__(**options)
        self._rule = RULES["mean30"]
        self._same_for_all = self._payments_by_age = None

    def _fixed(self):
        """The fixed payments don't depend on the rule, and finding them takes most of the time."""
        if self._same_for_all is None:
            self._same_for_all = super()._fixed()
        return self._same_for_all

    def _everyday_by_age(self, fixed_rows, history):
        """How many days ago each everyday payment or refund was made, and its amount."""
        if self._payments_by_age is None:
            ages = (((self._today - date.fromisoformat(item.day)).days, item) for item in (*self._older, *self._booked))
            self._payments_by_age = [(age, Fraction(item.amount)) for age, item in ages
                                     if age <= history and self._is_everyday(item, fixed_rows)]
        return self._payments_by_age

    def observe(self, row, **payment):
        super().observe(row, **payment)
        # The forecast itself needs refunds of the last 90 days only. Longer averages need the older ones too.
        if (payment["kind"] == "refund" and payment["direction"] != "DBIT"
                and self._older_since <= payment["report_date"] < self._since):
            self._older.append(month_forecast._Booked(
                (row["account_id"], row["entry_reference"]), payment["report_date"],
                core.negate_money(payment["amount"]), payment["category_id"], "refund", row))

    def _large_limit(self, fixed_rows):
        return None

    def evaluate(self, budget):
        for name, rule in RULES.items():
            self._rule = rule
            result = super().evaluate(budget)
            if result is not None:
                type(self).results[name] = (Fraction(result["month_end"]["spent"])
                                            - Fraction(result["unsettled"]["amount"]))
        self._rule = RULES["mean30"]
        return super().evaluate(budget)

    def _pace(self, fixed_rows):
        pace = super()._pace(fixed_rows)
        if pace is None:
            return None
        rule, history = self._rule, min(HISTORY_DAYS, (self._today - date.fromisoformat(self._first_day)).days)
        payments = self._everyday_by_age(fixed_rows, history)
        limit = None
        purchases = [amount for age, amount in payments if age > 0 and amount > 0]
        if rule.limit is not None and history >= MIN_HISTORY_DAYS and purchases:
            limit = LIMITS[rule.limit](purchases, history)
        by_age, today, above = defaultdict(Fraction), Fraction(0), Fraction(0)
        for age, amount in payments:
            counted = amount
            if limit is not None and abs(amount) > limit:
                counted = Fraction(0) if rule.excess == "drop" else limit if amount > 0 else -limit
            if age > 0:
                by_age[age] += counted
                above += amount - counted
            else:
                today += counted
        daily = _average(rule, by_age, history)
        if rule.excess == "spread":
            daily += max(above, 0) / history
        return replace(pace, spent=month_forecast._cents(daily * pace.days), today=month_forecast._cents(today))


def _average(rule, by_age, history):
    """Everyday spending a day, from what was spent so many days ago."""
    days = min(rule.days, history)
    if rule.average == "fading":
        weights = {age: 0.5 ** (age / rule.days) for age in range(1, history + 1)}
        return Fraction(sum(float(by_age[age]) * weight for age, weight in weights.items()) / sum(weights.values()))
    if rule.average == "median" and days >= 2 * BLOCK_DAYS:
        blocks = [sum(by_age[age] for age in range(start + 1, start + BLOCK_DAYS + 1))
                  for start in range(0, days - BLOCK_DAYS + 1, BLOCK_DAYS)]
        return median(blocks) / BLOCK_DAYS
    recent = sum((by_age[age] for age in range(1, days + 1)), Fraction(0)) / days
    return recent if rule.average == "mean" else (recent + sum(by_age.values()) / history) / 2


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
    """``[(month, day of the month, what the month cost, {rule: forecast})]`` of the last months."""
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
                found.append((start, number, actual, Replay.results))
    return found


def _by_month(found, rule, value):
    """The average of ``value(forecast, actual)`` in each month."""
    months = defaultdict(list)
    for start, _, actual, results in found:
        months[start].append(value(results[rule], actual))
    return {start: float(mean(values)) for start, values in months.items()}


def _error(forecast, actual):
    return abs(forecast - actual)


def _moves(found, rule):
    """How far the forecast moves from one day to the next, where both were replayed."""
    steps = [abs(after[3][rule] - before[3][rule]) for before, after in pairwise(found)
             if before[0] == after[0] and after[1] == before[1] + 1]
    return mean(steps) if steps else 0


def report(found):
    """Two tables: the error, the bias and the share of forecasts that were too low by part of the month, and how sure
    the comparison with the rule in use is."""
    if not found:
        raise SystemExit("No past month has enough history.")
    parts = [("all", found), *((name, [row for row in found if low <= row[1] <= high]) for name, low, high in PARTS)]
    parts = [(name, rows) for name, rows in parts if rows]
    base = {name: mean(_error(results["mean30"], actual) for _, _, actual, results in rows) or 1
            for name, rows in parts}
    errors = {rule: _by_month(found, rule, _error) for rule in RULES}
    months = sorted(errors[IN_USE])
    order = sorted(RULES, key=lambda rule: mean(errors[rule].values()))
    lines = [f"{len(found)} forecasts of {len(months)} months. Error and bias in percent of the average error of "
             "mean30 in that part of the month.", "bias above 0: the forecast expects more spending than there was. "
             "low: how many forecasts were too low.", "",
             f"{'rule':24}" + "".join(f"{name + ' err':>11}{'bias':>6}{'low':>6}" for name in base)]
    for rule in order:
        cells = []
        for name, rows in parts:
            differences = [results[rule] - actual for _, _, actual, results in rows]
            cells.append(f"{float(100 * mean(map(abs, differences)) / base[name]):11.0f}"
                         f"{float(100 * mean(differences) / base[name]):6.0f}"
                         f"{100 * sum(item < 0 for item in differences) / len(differences):5.0f}%")
        lines.append(f"{rule:24}" + "".join(cells))

    chance = random.Random(1)
    draws = [chance.choices(months, k=len(months)) for _ in range(DRAWS)]
    lines += ["",
              f"Compared with {IN_USE}, the rule in use. better: in how many of the {len(months)} months the average "
              "error was smaller.",
              "error: 90% of the draws with whole months drawn again. If 100 lies inside, these months can't tell the "
              "two rules apart.",
              "worst: the error of the worst month. moves: how much the forecast changes from one day to the next.",
              "-: the rule in use had no error there, so there is nothing to compare with.", "",
              f"{'rule':24}{'better':>8}{'error':>7}{'from':>7}{'to':>7}{'worst':>7}{'moves':>7}"]
    for rule in order:
        own, used = errors[rule], errors[IN_USE]
        drawn = [(sum(own[item] for item in draw), sum(used[item] for item in draw)) for draw in draws]
        drawn = sorted((pair for pair in drawn if pair[1]), key=lambda pair: pair[0] / pair[1]) or [(0, 0)]
        lines.append(f"{rule:24}{sum(own[item] < used[item] for item in months):8}" + "".join(
            f"{float(100 * value / reference):7.0f}" if reference else f"{'-':>7}" for value, reference in (
                (sum(own.values()), sum(used.values())), drawn[len(drawn) // 20], drawn[-len(drawn) // 20],
                (max(own.values()), max(used.values())), (_moves(found, rule), _moves(found, IN_USE)))))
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
