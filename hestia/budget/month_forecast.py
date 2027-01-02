"""The month-end forecast and the amount that can go to savings (#561). One calculation for every client.

Spending has three parts, and each is treated in its own way:

- fixed: mortgages and recurring payments. Each is added once, on its own date, while it is still due;
- one-off: purchases the owner labelled. They are part of what is spent, but not of the pace;
- everyday: all the rest. The last 30 full days give its pace, which counts for the rest of today as well.

One rule keeps single payments from distorting the pace (#760): a purchase or refund above the amount that only two
everyday purchases a month exceed counts in the pace only up to that amount. A bill of a varying amount that forms no
recurring series stays everyday spending: telling it from a shop by its payments alone guessed wrong too often.

The parts lead to two results. The budget at the month end follows the rules of ``summary.spent``, where rent
covers mortgages. The money that can leave the current accounts starts from the balances: blocked purchases are
already missing there, and a mortgage leaves the account in full.

Only the everyday part is rounded, so the published figures add up exactly.
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from fractions import Fraction
from functools import cache, cached_property
from itertools import combinations, pairwise, takewhile

from . import analytics_core as core
from . import forecast as commitments
from . import money as money_mod
from . import month_budget as month
from . import recurring
from .cashflow import _cutoff_hints
from .loan_references import loan_debit_kind, normalized_loan_label
from .mortgage_reminders import MortgageSchedule

PACE_DAYS = 30
MIN_PACE_DAYS = 14
_ZERO = "0"
_NOTHING = Fraction(0)
_MATCH_DAYS = commitments._MAX_MATCH_DISTANCE
_LATE_DAYS = 15  # Half a month: later than that, a debit is closer to the next instalment.
_HISTORY_DAYS = 2 * commitments.LAPSED_AFTER_DAYS
_RECENT_PAYMENTS = 6  # Enough to tell a series' usual day from the days that weekends moved.
_REGULAR_GAP_SPREAD = 7
_DAY_CYCLES = 28, 30  # Some subscriptions count days instead of months.
_NOBODY = money_mod.holder_key(None)
LARGE_PER_MONTH = 2  # Larger purchases than all but so many a month count in the pace only up to that amount.
_MONTH_DAYS = 30
LARGE_HISTORY_DAYS = 180  # What the limit for large purchases is taken from.
MIN_LARGE_HISTORY_DAYS = 60  # A shorter history has no limit.
WEEK_DAYS = 7


@dataclass(frozen=True, repr=False)
class _Payment:
    """The last payment of a series or a loan. The next one is expected to be like it."""

    day: str
    account_id: str | None
    category_id: str | None
    in_budget: bool = True


@dataclass(frozen=True, repr=False)
class _Booked:
    """A booked debit or refund. A refund has a negative amount."""

    key: tuple[str, str]
    day: str
    amount: str
    category_id: str | None
    kind: str
    row: Mapping

    @property
    def payment(self) -> _Payment:
        return _Payment(self.day, self.key[0], self.category_id, self.kind == "expense")

    @cached_property
    def _labels(self) -> tuple[str | None, str | None]:
        label = recurring._label((self.row["metadata"] or {}).get("creditor_name"),
                                 "\n".join(self.row["payload"]["remittance_information"]))
        return (None, None) if label is None else label[1:]

    @property
    def label(self) -> str | None:
        """The name that payments of one payer share."""
        return self._labels[1]

    @property
    def shown_label(self) -> str | None:
        return self._labels[0]

    @property
    def names(self) -> set[str | None]:
        """What a series with this payment can be called. The series of a loan has the name of its title."""
        title = recurring._label(None, "\n".join(self.row["payload"]["remittance_information"]))
        return {self.label} if title is None else {self.label, title[2]}

    @property
    def is_one_off(self) -> bool:
        return core.active_one_off_label(self.row["annotation"], self.amount) is not None

    @property
    def is_own_transfer(self) -> bool:
        """Hestia knows or suspects that the money only went to another own account."""
        return (self.row["transfer"]["status"] not in ("none", "rejected")
                or self.kind == "transfer" and self.row["effective"]["source"] == "default")


@dataclass(frozen=True, repr=False)
class _Due:
    """A fixed payment that is still expected this month."""

    expected_date: str
    label: str
    amount: str
    like: _Payment
    schedule_id: str | None = None
    approximate: bool = False


@dataclass(frozen=True, repr=False)
class _Loans:
    """What the ledger tells about the mortgage schedules."""

    paid: set[tuple[str, str]]  # The schedule and the month of every instalment that is paid.
    last: Mapping[str, tuple[_Payment, str]]  # The last payment of each schedule, and how much it was.
    series: set[tuple]  # Series that a schedule stands for. They are not listed on their own.
    rows: set[tuple[str, str]]  # Debits that paid an instalment without being part of such a series.


@dataclass(frozen=True, repr=False)
class _Pace:
    """Everyday spending of the last full days, in total and by account, and what today has seen so far."""

    start: str
    end: str
    days: int
    spent: str
    per_account: Mapping[str, str]
    today: str
    limit: Fraction | None = None  # Larger purchases and refunds count only up to it.

    @property
    def daily(self) -> Fraction:
        """Refunds can outweigh the purchases, but they never add money."""
        return max(Fraction(self.spent), _NOTHING) / self.days

    def expected(self, days: int) -> str:
        """Everyday spending still to come: what today lacks to the pace, and so many days after it."""
        today = max(Fraction(self.today), _NOTHING)
        return _cents(max(self.daily - today, _NOTHING) + self.daily * days)


def _cents(value: Fraction) -> str:
    return core._format(round(value * 100), 2)


def _counted(amount: str, limit: Fraction | None) -> str:
    """What a purchase or a refund adds to the pace: as much as the limit at the most."""
    value = Fraction(amount)
    if limit is None or abs(value) <= limit:
        return amount
    return _cents(limit if value > 0 else -limit)


def _closest(day: int, near: date) -> date:
    """The date closest to ``near`` that falls on this day of a month. A shorter month has it on its last day."""
    def in_month_of(other):
        return other.replace(day=min(day, calendar.monthrange(other.year, other.month)[1]))

    same = in_month_of(near)
    if abs((same - near).days) < _LATE_DAYS:
        return same
    other = in_month_of(near.replace(day=1) - timedelta(days=1) if same > near else
                        near.replace(day=28) + timedelta(days=4))
    return min(same, other, key=lambda item: abs((item - near).days))


def _misses(day: int, days: Sequence[date]) -> list[int]:
    """How far each payment is from this day of the month."""
    return [abs((_closest(day, item) - item).days) for item in days]


def _usual_day(days: Sequence[date]) -> int:
    """The day of the month a series is paid on. A weekend moves some payments, so the day most of them share counts."""
    def fit(day):
        misses = _misses(day, days)
        return sum(miss > 0 for miss in misses), sum(misses)

    return min(dict.fromkeys(item.day for item in reversed(days)), key=fit)


def _day_cycle(days: Sequence[date], usual_day: int) -> int | None:
    """28 or 30 if a series comes exactly every so many days. One day off the usual day can still be a weekend."""
    gaps = {(later - earlier).days for earlier, later in pairwise(days)}
    if sum(_misses(usual_day, days)) <= 1:
        return None
    return next((cycle for cycle in _DAY_CYCLES if gaps == {cycle}), None)


def _uncovered(pass_through: Mapping, more: str) -> str:
    """What rent leaves uncovered once ``more`` mortgage debits are booked. The same rule as ``summary.spent``."""
    covered = month._sum_money_checked(
        (pass_through["matched"], pass_through["unapplied_rent"], pass_through["mortgage_refunds"]))
    debits = month._add_money(pass_through["mortgage_debits"], more)
    return month._max_money(month._sub_money(debits, covered), _ZERO)


def _one_reading(account: Mapping) -> bool:
    """The balance and the transactions come from one refresh, so a booked purchase can't still be blocked."""
    coverage = account["ledger_coverage"]
    return (coverage is not None and coverage["balances_at"] == account["fetched_at"]
            and coverage["transactions_at"] == account["transactions_fetched_at"]
            and coverage["balances_at"] == coverage["transactions_at"])


class MonthForecast:
    """The forecast of the current budget month.

    The month evaluation passes every booked row of the budget's currency to :meth:`observe` and then its
    finished result to :meth:`evaluate`. ``money`` is the money overview of the same moment and ``accounts`` are
    the stored accounts it was made from.
    """

    def __init__(self, *, owner: str, evaluation_date: str, currency: str, hints: Sequence[recurring.RecurringHint],
                 schedules: Sequence[MortgageSchedule], account_timestamps: Mapping, accounts: Sequence[Mapping],
                 money: Mapping, mortgage_category_id: str | None = None,
                 closed_accounts: frozenset[str] = frozenset(), reference_secret: bytes | None = None,
                 include_liquidity: bool = False):
        self._owner = owner
        self._today = date.fromisoformat(evaluation_date)
        self._month = evaluation_date[:7]
        self._currency = currency
        self._hints = [hint for hint in _cutoff_hints(hints, evaluation_date) if hint.currency == currency]
        # Stored references are keyed with the secret and say nothing without it.
        self._schedules = [
            replace(schedule, amount=core.canonical_money(schedule.amount),
                    match_references=None if reference_secret is None else schedule.match_references)
            for schedule in schedules if schedule.enabled and schedule.currency == currency
        ]
        self._account_timestamps = account_timestamps
        self._accounts = {row["id"]: row for row in accounts}
        self._money = money
        self._include_liquidity = include_liquidity
        self._mortgage_category_id = mortgage_category_id
        self._closed_accounts = closed_accounts
        self._reference_secret = reference_secret
        self._recent_keys = {(item.account_id, item.entry_reference)
                             for hint in self._hints for item in hint.evidence[-_RECENT_PAYMENTS:]}
        self._recent: dict[tuple[str, str], _Payment] = {}
        self._since = (self._today - timedelta(days=_HISTORY_DAYS)).isoformat()
        self._older_since = (self._today - timedelta(days=LARGE_HISTORY_DAYS)).isoformat()
        self._booked: list[_Booked] = []
        # Earlier debits, only for the limit for large purchases and for series that changed their account.
        self._older: list[_Booked] = []
        self._first_day: str | None = None

    def observe(self, row: Mapping, *, direction: str, kind: str, category_id: str | None, amount: str,
                report_date: str) -> None:
        """Note one booked row, with the kind, category and date the month evaluation uses for it."""
        if self._first_day is None or report_date < self._first_day:
            self._first_day = report_date
        key = row["account_id"], row["entry_reference"]
        if key in self._recent_keys:
            self._recent[key] = _Payment(report_date, row["account_id"], category_id, kind == "expense")
        if report_date < self._since:
            if direction == "DBIT" and report_date >= self._older_since:
                self._older.append(_Booked(key, report_date, amount, category_id, kind, row))
            return
        if direction == "DBIT":
            self._booked.append(_Booked(key, report_date, amount, category_id, kind, row))
        elif kind == "refund":
            self._booked.append(_Booked(key, report_date, core.negate_money(amount), category_id, kind, row))

    def evaluate(self, budget: Mapping) -> dict | None:
        """The ``forecast`` of a configured current month, or ``None`` while the history is too short for a pace."""
        fixed_rows, due = self._fixed()
        pace = self._pace(fixed_rows)
        if pace is None:
            return None
        days_left = calendar.monthrange(self._today.year, self._today.month)[1] - self._today.day
        everyday = pace.expected(days_left)
        due.sort(key=lambda item: (self._step(item), item.expected_date, item.label, item.amount))
        pass_through = budget["pass_through"]
        takes = list(self._budget_amounts(due, pass_through))
        blocked, complete = self._blocked()
        free = self._not_explained(due, blocked)

        spent = budget["summary"]["spent"]
        rent_category = None if pass_through is None else pass_through["rent_category_id"]
        expected_income = month._sum_money_checked(
            item["amount"] for item in budget["expected_income"]["items"] if item["category_id"] != rent_category)
        available = month._add_money(budget["summary"]["start_budget"], expected_income)
        unsettled = month._sum_money_checked(free.values())
        fixed_budget = month._sum_money_checked(takes)
        days = self._days(month._add_money(spent, unsettled), due, takes, pace, days_left)
        month_spent = days[-1]["after"]
        runs_out_on = None
        if core.compare_money(available, _ZERO) <= 0:
            status = "no_budget"
        elif core.compare_money(spent, available) >= 0:
            status = "already_reached"
        else:
            runs_out_on = next((day["date"] for day in days if core.compare_money(day["after"], available) >= 0), None)
            status = "within_budget" if runs_out_on is None else "runs_out"
        result = {
            "status": status,
            "budget": available,
            "expected_income": expected_income,
            "spent": spent,
            "unsettled": {"amount": unsettled, "complete": complete},
            "fixed": {
                "amount": month._sum_money_checked(item.amount for item in due),
                "budget_amount": fixed_budget,
                "items": [{
                    "source": "recurring" if item.schedule_id is None else "mortgage",
                    "schedule_id": item.schedule_id, "label": commitments._bounded_label(item.label),
                    "amount": item.amount, "budget_amount": take, "expected_date": item.expected_date,
                    "overdue": item.expected_date < self._today.isoformat(), "approximate": item.approximate,
                } for item, take in zip(due, takes)],
            },
            "everyday": {
                "start": pace.start, "end": pace.end, "days": pace.days, "spent": pace.spent,
                "daily": _cents(pace.daily), "days_left": days_left, "expected": everyday,
                "left_out": self._left_out(pace, fixed_rows),
            },
            "month_end": {"spent": month_spent, "remaining": month._sub_money(available, month_spent)},
            "allowance": self._allowance(
                month._sub_money(available, month._sum_money_checked((spent, unsettled, fixed_budget))), days_left + 1),
            "runs_out_on": runs_out_on,
            "days": days,
            "savings": self._savings(pace, everyday, due, blocked, free),
        }
        if self._include_liquidity and result["savings"] is not None:
            self._apply_liquidity(result, budget, due)
        return result

    @staticmethod
    def _allowance(after_fixed: str, days: int) -> dict:
        """What is left after the fixed payments, and what that allows for each of the ``days`` the month still has.

        ``after_fixed`` is the budget minus what is spent, unsettled and still due as fixed payments. It stays signed, so
        that a person sees how much is missing. The allowance for a day or a week is never below 0. A week is 7 days of
        the pool, or all of it when the month has fewer days left, so that it never exceeds what the month has left.
        """
        daily = weekly = _ZERO
        if core.compare_money(after_fixed, _ZERO) > 0:
            pool = Fraction(after_fixed)
            daily, weekly = _cents(pool / days), _cents(pool * min(WEEK_DAYS, days) / days)
        return {"after_fixed": after_fixed, "days": days, "daily": daily, "weekly": weekly}

    # Fixed payments

    def _history(self) -> list[_Booked]:
        """The debits of the last 180 days and the refunds of the last 90, the oldest first."""
        return sorted((*self._older, *self._booked), key=lambda item: item.day)

    def _fixed(self) -> tuple[set[tuple[str, str]], list[_Due]]:
        """The rows that are fixed payments, and the fixed payments this month still has to make."""
        _, stale = commitments._freshness(self._account_timestamps, self._today)
        active, lapsed, _, _ = commitments._partition_hints(
            self._hints, self._today, stale, owner=self._owner, reference_secret=self._reference_secret,
            enforce_limit=False)
        series = [*active, *lapsed]
        loans = self._loans(active, series)
        rows = self._keys(series) | loans.rows
        return rows, [*self._instalments_due(loans), *self._recurring_due(series, loans.series, rows)]

    @staticmethod
    def _keys(series) -> set[tuple[str, str]]:
        return {(item.account_id, item.entry_reference)
                for active in series for item in (*active.hint.evidence, *active.hint.match_evidence)}

    def _payments(self, hint) -> list[_Payment]:
        """The last payments of a series, the newest at the end."""
        return [self._recent.get((item.account_id, item.entry_reference), _Payment(item.date, item.account_id, None))
                for item in hint.evidence[-_RECENT_PAYMENTS:]]

    # Recurring payments

    def _recurring_due(self, series, covered, rows) -> Iterator[_Due]:
        by_name = {self._currency: _by_name(item for item in self._history() if item.kind == "expense")}
        projected = [(active, self._payments(active.hint)) for active in series
                     if not active.hint.matching_only and active.key not in covered]
        moved_all = _moved_by_series([(active.hint, payments[-1].day) for active, payments in projected],
                                     by_name, rows)
        for (active, payments), moved in zip(projected, moved_all):
            hint = active.hint
            payments.extend(item.payment for item in moved)
            last = payments[-1]
            payers = {*hint.account_ids, *(item.key[0] for item in moved)}
            if self._ended(last) or self._closed_accounts.issuperset(payers):
                continue
            for expected in self._expected_days(payments[-_RECENT_PAYMENTS:]):
                yield _Due(expected, hint.label, moved[-1].amount if moved else active.amount, last,
                           approximate=hint.max_gap_days - hint.min_gap_days > _REGULAR_GAP_SPREAD)

    def _expected_days(self, payments) -> Iterator[str]:
        """The days of this month on which a series with these last payments still has to be paid."""
        days = [date.fromisoformat(item.day) for item in payments]
        usual = _usual_day(days)
        cycle = _day_cycle(days, usual)
        if cycle is None:
            # Another account can have another usual day, and then only its own payments tell it. A single one can also
            # be late or a purchase at the same shop.
            since_move = takewhile(lambda item: item.account_id == payments[-1].account_id, reversed(payments))
            moved = days[-sum(1 for _ in since_move):]
            if len(moved) > 1 and min(_misses(usual, moved)) > _MATCH_DAYS:
                usual = _usual_day(moved)
            # The last payment belongs to the closest usual day. That can be one of the month before or after.
            if _closest(usual, days[-1]).isoformat()[:7] < self._month:
                yield self._in_this_month(usual)
            return
        expected = days[-1] + timedelta(days=cycle)
        while (day := expected.isoformat())[:7] <= self._month:
            if day[:7] == self._month:
                yield day
            expected += timedelta(days=cycle)

    def _ended(self, last: _Payment) -> bool:
        """The series had already ended when its account was last read."""
        read_at = self._account_timestamps.get(last.account_id, ())
        read, _ = commitments._freshness({last.account_id: read_at}, self._today)
        known = self._today if read is None else date.fromisoformat(read)
        return (known - date.fromisoformat(last.day)).days > commitments.LAPSED_AFTER_DAYS

    # Mortgages

    def _loans(self, active, series) -> _Loans:
        """Which payments belong to which mortgage schedule."""
        matches, matched = commitments._select_matches(*commitments._bucket_matches(
            commitments._candidate_matches(self._schedules, active, include_late_paid_links=False)))
        # With an insurance in the same schedule, the larger amount is the instalment.
        own = {match.schedule.schedule_id: match for match in
               sorted(filter(self._pays, matches), key=lambda match: Fraction(match.active.amount))}
        paid = {(schedule_id, period) for schedule_id, periods in
                commitments._linked_auto_paid(self._schedules, series).items() for period in periods}
        paid.update((schedule_id, period) for schedule_id, match in own.items() for period in self._periods(match))
        debits = self._instalment_debits(own, paid, self._keys(item for item in series if item.key in matched),
                                         self._keys(series))
        rows = {item.key for items in debits.values() for item in items}
        last = self._last_instalments(own, debits)
        covered = {match.active.key for match in matches if self._pays(match) or self._is_included(match, last)}
        covered.update(item.key for item in series
                       if (item.hint.evidence[-1].account_id, item.hint.evidence[-1].entry_reference) in rows)
        return _Loans(paid | debits.keys(), last, covered, rows)

    def _periods(self, match) -> Iterator[str]:
        """The months whose instalment a series has paid lately."""
        yield match.due[:7]
        for item in match.active.hint.evidence:
            if item.date >= self._since and (due := self._due_for(match.schedule, item.date)[0]) is not None:
                yield due[:7]

    def _last_instalments(self, own, debits) -> dict[str, tuple[_Payment, str]]:
        """The last payment of each schedule, and how much it was."""
        found = {schedule_id: (self._payments(match.active.hint)[-1], match.active.amount)
                 for schedule_id, match in own.items()}
        for (schedule_id, _), items in debits.items():
            if schedule_id not in found or found[schedule_id][0].day < items[0].day:
                found[schedule_id] = items[0].payment, self._total(items)
        return found

    @staticmethod
    def _pays(match) -> bool:
        """A linked series can also be the loan's insurance. That one doesn't pay the instalment."""
        return (match.match_type != "linked" or match.active.loan_kind not in ("insurance", "other_insurance")
                or commitments._within_inferred_amount(match.active.amount, match.schedule.amount))

    @staticmethod
    def _is_included(match, last) -> bool:
        """The schedule's amount contains this insurance if the instalment alone is further away from it."""
        if match.schedule.schedule_id not in last:
            return False
        missing = Fraction(match.schedule.amount) - Fraction(last[match.schedule.schedule_id][1])
        return abs(missing - Fraction(match.active.amount)) < abs(missing)

    def _instalment_debits(self, own, paid, matched_rows, series_rows) -> dict[tuple[str, str], tuple[_Booked, ...]]:
        """The debits that paid an instalment without belonging to a matched series. The best payer comes first.

        A payer with a debit in a month that another one has paid is another loan. It pays none of the instalments.
        """
        found, used = {}, set()
        for schedule_id, months in self._payers(own, matched_rows, series_rows):
            if not {(schedule_id, period) for period in months}.isdisjoint(found.keys() | paid):
                continue
            for period, offers in months.items():
                items = next((items for *_, keys, items in sorted(offers) if used.isdisjoint(keys)), ())
                if items:
                    found[schedule_id, period] = items
                    used.update(item.key for item in items)
        return found

    def _payers(self, own, matched_rows, series_rows) -> list[tuple[str, Mapping[str, list[tuple]]]]:
        """Who could pay each schedule, with the debits by month: the same accounts and labels are one payer.

        The best one has a debit in nearly every month, once with exactly the right amount, and close to the due date.
        """
        payers = defaultdict(lambda: defaultdict(list))
        for schedule, items, late_days in self._offers(own, matched_rows, series_rows):
            due, distance = self._due_for(schedule, items[0].day, late_days)
            if due is not None:
                difference = abs(Fraction(self._total(items)) - Fraction(schedule.amount))
                payer = tuple(sorted({(item.key[0], item.label or "") for item in items}))
                payers[schedule.schedule_id, payer][due[:7]].append(
                    (difference > 0, distance, difference, [item.key for item in items], items))
        most = defaultdict(int)
        for (schedule_id, _), months in payers.items():
            most[schedule_id] = max(most[schedule_id], len(months))

        def fit(entry):
            (schedule_id, payer), months = entry
            inexact, distances, differences, *_ = zip(*map(min, months.values()))
            return (len(months) + 1 < most[schedule_id], all(inexact), Fraction(sum(distances), len(months)),
                    sum(differences) / len(months), len(payer), payer, schedule_id)

        return [(schedule_id, months) for (schedule_id, _), months in sorted(payers.items(), key=fit)]

    def _offers(self, own, matched_rows, series_rows) -> Iterator[tuple[MortgageSchedule, tuple[_Booked, ...], int]]:
        """The debits that could pay an instalment of a schedule, and how many days late they can be.

        A loan's debit needs about the right amount, because rates change. The bank can also book capital and
        interest apart, on the same day. Any other debit needs exactly the right amount.
        """
        loans = defaultdict(list)
        says_loan = cache(lambda label: loan_debit_kind(normalized_loan_label(label)) == "instalment")
        for item in self._booked if self._schedules else ():
            if item.kind == "refund" or item.key in matched_rows or item.is_one_off:
                continue
            # The owner's category or the bank's label says that this debit pays a loan.
            if self._is_mortgage(item.category_id) or (not item.is_own_transfer and says_loan(item.label or "")):
                loans[item.key[0], item.day].append(item)
            elif item.key not in series_rows and self._can_be_loan_debit(item):
                yield from ((schedule, (item,), _MATCH_DAYS) for schedule in self._schedules
                            if schedule.amount == item.amount)
        for same_day in loans.values():
            for items in (*combinations(same_day, 1), *combinations(same_day, 2)):
                amount = self._total(items)
                # A schedule with a series of its own isn't paid by another series.
                other_series = not series_rows.isdisjoint(item.key for item in items)
                yield from ((schedule, items, _LATE_DAYS) for schedule in self._schedules
                            if not (other_series and schedule.schedule_id in own)
                            and commitments._within_inferred_amount(amount, schedule.amount))

    def _can_be_loan_debit(self, item) -> bool:
        """Nothing says that this debit is something else."""
        return not item.is_own_transfer and (item.category_id is None or self._mortgage_category_id is None)

    @staticmethod
    def _total(items) -> str:
        return month._sum_money_checked(item.amount for item in items)

    @staticmethod
    def _due_for(schedule, day: str, late_days: int = _LATE_DAYS) -> tuple[str | None, int]:
        """The due date a debit on this day can belong to, and the days between them. It can come a few days early."""
        for offset in (-1, 0, 1):
            due = commitments._due_date(schedule, month._shift_period(day[:7], offset))
            if due is not None:
                late = (date.fromisoformat(day) - date.fromisoformat(due)).days
                if -_MATCH_DAYS <= late <= late_days:
                    return due, abs(late)
        return None, 0

    def _instalments_due(self, loans) -> Iterator[_Due]:
        for schedule in self._schedules:
            like, _ = loans.last.get(schedule.schedule_id, (_Payment("", None, self._mortgage_category_id), _ZERO))
            for due in self._due_dates(schedule):
                if due[:7] not in schedule.paid_months and (schedule.schedule_id, due[:7]) not in loans.paid:
                    yield _Due(due, schedule.label, schedule.amount, like, schedule_id=schedule.schedule_id)

    def _due_dates(self, schedule) -> Iterator[str]:
        """This month's due date, and last month's for a few days after it: a weekend can move its debit."""
        for period in (month._shift_period(self._month, -1), self._month):
            due = commitments._due_date(schedule, period)
            if due is not None and (period == self._month
                                    or (self._today - date.fromisoformat(due)).days <= _MATCH_DAYS):
                yield due

    def _is_mortgage(self, category_id) -> bool:
        return category_id is not None and category_id == self._mortgage_category_id

    def _in_this_month(self, day: int) -> str:
        last_day = calendar.monthrange(self._today.year, self._today.month)[1]
        return self._today.replace(day=min(day, last_day)).isoformat()

    def _step(self, item: _Due) -> str:
        """The day a payment is added on: an overdue one can come today at the earliest."""
        return max(item.expected_date, self._today.isoformat())

    def _budget_amounts(self, due, pass_through) -> Iterator[str]:
        """What each payment takes from the budget: nothing if the owner leaves such payments out of it."""
        mortgages = _ZERO
        for item in due:
            if not item.like.in_budget:
                yield _ZERO
            elif pass_through is None or not self._is_mortgage(item.like.category_id):
                yield item.amount
            else:
                before = _uncovered(pass_through, mortgages)
                mortgages = month._add_money(mortgages, item.amount)
                yield month._sub_money(_uncovered(pass_through, mortgages), before)

    # Everyday spending

    def _pace(self, fixed_rows) -> _Pace | None:
        """Everyday spending over the last 30 full days, or ``None`` while the history is too short to tell."""
        if self._first_day is None:
            return None
        end = self._today - timedelta(days=1)
        start = max(self._today - timedelta(days=PACE_DAYS), date.fromisoformat(self._first_day))
        days = (end - start).days + 1
        if days < MIN_PACE_DAYS:
            return None
        limit = self._large_limit(fixed_rows)
        start_day, end_day, today_day = start.isoformat(), end.isoformat(), self._today.isoformat()
        amounts, today = defaultdict(list), []
        for item in self._booked:
            if start_day <= item.day <= today_day and self._is_everyday(item, fixed_rows):
                (amounts[item.key[0]] if item.day <= end_day else today).append(_counted(item.amount, limit))
        per_account = {account_id: month._sum_money_checked(values) for account_id, values in amounts.items()}
        return _Pace(start.isoformat(), end.isoformat(), days, month._sum_money_checked(per_account.values()),
                     per_account, month._sum_money_checked(today), limit)

    def _large_limit(self, fixed_rows) -> Fraction | None:
        """The amount that no more than two everyday purchases a month exceed in the last 180 days.

        ``None`` while the history is shorter than 60 days or has too few purchases to tell.
        """
        history = min(LARGE_HISTORY_DAYS, (self._today - date.fromisoformat(self._first_day)).days)
        if history < MIN_LARGE_HISTORY_DAYS:
            return None
        today = self._today.isoformat()
        ordered = sorted((Fraction(item.amount) for item in self._history()
                          if item.kind == "expense" and item.day < today and self._is_everyday(item, fixed_rows)),
                         reverse=True)
        index = LARGE_PER_MONTH * history // _MONTH_DAYS
        return ordered[index] if 2 * index < len(ordered) else None

    def _is_spending(self, item, fixed_rows) -> bool:
        return (item.kind in ("expense", "refund") and item.key not in fixed_rows
                and not self._is_mortgage(item.category_id))

    def _is_everyday(self, item, fixed_rows) -> bool:
        return self._is_spending(item, fixed_rows) and not item.is_one_off

    def _left_out(self, pace, fixed_rows) -> dict:
        """What the pace's days had that the pace doesn't count in full, so that its daily amount can be checked."""
        items = []
        for item in self._booked:
            if not pace.start <= item.day <= pace.end:
                continue
            part = self._left_out_part(item, fixed_rows, pace.limit)
            if part is not None:
                label = item.shown_label
                items.append({"reason": part[0], "date": item.day, "amount": item.amount, "counted": part[1],
                              "label": None if label is None else commitments._bounded_label(label)})
        items.sort(key=lambda entry: (entry["date"], entry["reason"], entry["label"] or "", Fraction(entry["amount"])))
        return {
            "limit": None if pace.limit is None else _cents(pace.limit),
            "amount": month._sum_money_checked(month._sub_money(entry["amount"], entry["counted"]) for entry in items),
            "items": items,
        }

    def _left_out_part(self, item, fixed_rows, limit) -> tuple[str, str] | None:
        """Why a row counts less than its amount in the pace, and how much it counts."""
        if not self._is_spending(item, fixed_rows):
            return None
        if item.is_one_off:
            return "one_off", _ZERO
        counted = _counted(item.amount, limit)
        return None if counted == item.amount else ("large", counted)

    # What the bank has not booked yet

    def _blocked(self) -> tuple[dict[str, str], bool]:
        """What is blocked on each current account, and whether that is all of it. Cards don't tell."""
        blocked, complete = {}, True
        for row in self._money["accounts"]:
            if row["currency"] != self._currency or row["kind"] in ("savings", "other"):
                continue
            if (row["kind"] == "current" and row["status"] == "available" and row["held"] is not None
                    and _one_reading(self._accounts[row["account_id"]])):
                blocked[row["account_id"]] = row["held"]
            else:
                complete = False
        return blocked, complete

    def _not_explained(self, due, blocked) -> dict[str, str]:
        """What stays blocked without the fixed payments due by today: those are already in ``due``."""
        free = dict(blocked)
        for item in due:
            amount = free.get(item.like.account_id)
            if (amount is not None and item.expected_date <= self._today.isoformat()
                    and core.compare_money(amount, item.amount) >= 0):
                free[item.like.account_id] = month._sub_money(amount, item.amount)
        return free

    # Results

    def _days(self, spent, due, takes, pace, days_left) -> list[dict]:
        """The month's spending by the end of each day from today on, without and with that day's fixed payments."""
        fixed = defaultdict(list)
        for item, take in zip(due, takes):
            fixed[self._step(item)].append(take)
        days = []
        for offset in range(days_left + 1):
            day = (self._today + timedelta(days=offset)).isoformat()
            before = month._add_money(spent, pace.expected(offset))
            spent = month._sum_money_checked((spent, *fixed[day]))
            days.append({"date": day, "before": before, "after": month._add_money(spent, pace.expected(offset))})
        return days

    def _savings(self, pace, everyday, due, blocked, free) -> dict | None:
        """What the current accounts can spare after everything that still has to leave them this month."""
        totals = [row for row in self._money["totals"] if row["currency"] == self._currency]
        if not totals:
            return None
        leaving = defaultdict(list)
        for item in due:
            leaving[item.like.account_id].append(item.amount)
        for account_id, amount in blocked.items():
            # A blocked fixed payment has already left the balance.
            leaving[account_id].append(month._sub_money(free[account_id], amount))
        fixed = {account_id: month._sum_money_checked(amounts) for account_id, amounts in leaving.items()}
        return {
            "status": totals[0]["status"],
            **self._spare(totals[0]["left_now"], month._sum_money_checked((everyday, *fixed.values()))),
            "in_transit": totals[0]["in_transit"],
            "holders": self._holders(pace, everyday, fixed),
        }

    def _rent_cover(self, pass_through, due) -> str:
        """Only rent still expected against a net eligible mortgage can fund this month's plan."""
        if not pass_through or "expected_rent" not in pass_through:
            return _ZERO
        eligible = month._sum_money_checked(
            item.amount for item in due if item.like.in_budget and self._is_mortgage(item.like.category_id))
        debits = month._add_money(pass_through["mortgage_debits"], eligible)
        net = month._sub_money(debits, pass_through["mortgage_refunds"])
        return month._min_money(pass_through["expected_rent"], month._max_money(net, _ZERO))

    def _apply_liquidity(self, forecast, budget, due) -> None:
        """Separate the amount safe without further deposits from a gap before a deposit arrives."""
        savings = forecast["savings"]
        at_pace = savings["spare"]
        rent = self._rent_cover(budget["pass_through"], due)
        cap = month._max_money(forecast["allowance"]["after_fixed"], _ZERO)
        everyday = month._min_money(forecast["everyday"]["expected"], cap)
        savings.update(at_pace=at_pace, expected_income=forecast["expected_income"], rent_cover=rent,
                       everyday_in_budget=everyday, in_budget=None, lowest_on=None, shortfall_is_minor=False)
        if at_pace is not None:
            low, day, minor = self._lowest_balance(forecast, budget, due)
            savings.update(in_budget=low, lowest_on=day, shortfall_is_minor=minor,
                           spare=month._add_money(month._max_money(at_pace, _ZERO), month._min_money(low, _ZERO)))
        if at_pace is None or core.compare_money(at_pace, _ZERO) <= 0:
            savings["holders"] = []

    def _lowest_balance(self, forecast, budget, due) -> tuple[str, str, bool]:
        """Compare the opening balance with the close of each date after its payments and deposits."""
        savings = forecast["savings"]
        dates = [entry["date"] for entry in forecast["days"]]
        today, end = dates[0], dates[-1]
        changes = defaultdict(list)
        rent_category = (budget["pass_through"] or {}).get("rent_category_id")
        for item in budget["expected_income"]["items"]:
            # An undated or overdue deposit cannot cover an earlier bill with any certainty.
            day = item["expected_date"] or end
            amount = savings["rent_cover"] if item["category_id"] == rent_category else item["amount"]
            changes[day if today <= day <= end else end].append(amount)

        # Only payments due by today can already be blocked. Use the same net fixed total as the accounts,
        # moving each future debit to its due date. This also keeps full payments excluded from the budget.
        fixed_now = month._sub_money(savings["still_to_pay"], forecast["everyday"]["expected"])
        for payment in due:
            if payment.expected_date > today:
                fixed_now = month._sub_money(fixed_now, payment.amount)
                changes[payment.expected_date].append(core.negate_money(payment.amount))
        changes[today].append(core.negate_money(fixed_now))

        balance = lowest = savings["left_now"]
        lowest_on = today
        fixed_low = balance
        everyday = savings["everyday_in_budget"]
        daily = Fraction(everyday) / len(dates)
        for index, day in enumerate(dates, 1):
            balance = month._sum_money_checked((balance, *changes[day]))
            fixed_low = month._min_money(fixed_low, balance)
            # Round cumulative spending, retaining the exact cap on the last day even for sub-cent amounts.
            spent = everyday if day == end else month._min_money(everyday, _cents(daily * index))
            close = month._sub_money(balance, spent)
            if core.compare_money(close, lowest) < 0:
                lowest, lowest_on = close, day
        # Tone down only a small end-of-month estimate. A shortfall against a fixed bill always matters.
        minor = lowest_on == end and core.compare_money(fixed_low, _ZERO) >= 0 and -daily < Fraction(lowest) < 0
        return lowest, lowest_on, minor

    @staticmethod
    def _spare(left_now, still_to_pay):
        return {"left_now": left_now, "still_to_pay": still_to_pay,
                "spare": None if left_now is None else month._sub_money(left_now, still_to_pay)}

    def _holders(self, pace, everyday, fixed) -> list[dict]:
        """The same by holder. Everyday spending is divided by whose accounts it left in the last 30 days."""
        if not self._money["holders"]:
            return []
        keys = {row["account_id"]: money_mod.holder_key(row["holder"]) for row in self._money["accounts"]}
        parts = defaultdict(list)
        for account_id, amount in fixed.items():
            parts[keys.get(account_id, _NOBODY)].append(amount)
        for key, amount in self._split(pace, everyday, keys):
            parts[key].append(amount)
        result = []
        for group in self._money["holders"]:
            left_now = [row["left_now"] for row in group["totals"] if row["currency"] == self._currency]
            still_to_pay = parts.pop(money_mod.holder_key(group["holder"]), [])
            if left_now or still_to_pay:
                result.append({"holder": group["holder"],
                               **self._spare(left_now[0] if left_now else _ZERO,
                                             month._sum_money_checked(still_to_pay))})
        # Payments from an account that isn't known yet, when every known account has a holder.
        result.extend({"holder": None, **self._spare(_ZERO, month._sum_money_checked(amounts))}
                      for amounts in parts.values())
        return result

    @staticmethod
    def _split(pace, everyday, keys) -> Iterator[tuple[tuple, str]]:
        """``everyday`` divided by each holder's part of the everyday spending. The parts add up exactly."""
        if everyday == _ZERO:
            return
        shares = defaultdict(Fraction)
        for account_id, amount in pace.per_account.items():
            if account_id in keys:
                shares[keys[account_id]] += Fraction(amount)
        shares = {key: share for key, share in shares.items() if share > 0} or {_NOBODY: Fraction(1)}
        total, running, given = sum(shares.values()), Fraction(0), _ZERO
        for key in sorted(shares):
            running += shares[key]
            upto = _cents(Fraction(everyday) * running / total)
            yield key, month._sub_money(upto, given)
            given = upto


def _by_name(items: Iterable[_Booked]) -> Mapping[str | None, list[_Booked]]:
    """The payments under each of their names, the oldest first."""
    result = defaultdict(list)
    for item in sorted(items, key=lambda item: item.day):
        for name in item.names:
            result[name].append(item)
    return result


class _MovedSeries:
    """A series, and the payments that go on with it since it moved to another account."""

    def __init__(self, hint: recurring.RecurringHint, last_day: str) -> None:
        self._hint, self._amount = hint, Fraction(hint.amount)
        self._days = [date.fromisoformat(last_day)]  # Of the last payment before the move and of all after it.
        self.moved: list[_Booked] = []

    def drift(self, item: _Booked) -> Fraction:
        return abs(Fraction(item.amount) - self._amount)

    def is_like(self, item: _Booked) -> bool:
        return ((self._hint.label_source == "description" or item.label == self._hint.normalized_label)
                and recurring._within_bridge_drift(Fraction(item.amount), self._amount))

    def _fit(self, item: _Booked, before: date) -> tuple[bool, int, bool] | None:
        """How well a payment follows the one on ``before``: the lowest value fits best, ``None`` doesn't fit.

        A payment on time comes first, then the closest one, then one that isn't from the first account. The first
        account can also have paid for something else in the same shop, so its payment only counts on time.
        """
        day, returned = date.fromisoformat(item.day), item.key[0] in self._hint.account_ids
        miss, = _misses(before.day, [day])
        late = miss > _MATCH_DAYS
        if returned and late or not recurring.MIN_GAP_DAYS <= (day - before).days <= commitments.LAPSED_AFTER_DAYS:
            return None
        return late, miss, returned

    def goes_on_with(self, item: _Booked) -> bool:
        """Whether a payment can be the next one. The first one after a move can come on another day of the month."""
        if self.moved:
            return self._fit(item, self._days[-1]) is not None
        return (item.key[0] not in self._hint.account_ids
                and 1 <= (date.fromisoformat(item.day) - self._days[-1]).days <= commitments.LAPSED_AFTER_DAYS)

    def prefers(self, item: _Booked) -> bool:
        """Whether a payment fits better than the last one."""
        if not self.moved:
            return False
        fit = self._fit(item, self._days[-2])
        if fit is None:
            return False
        current = self._fit(self.moved[-1], self._days[-2])
        return current is None or fit < current

    def gap_miss(self, item: _Booked) -> tuple[int, int]:
        """How far the day of month (then a 30-day gap) is from the previous payment, to break equal-amount ties."""
        day = date.fromisoformat(item.day)
        miss, = _misses(self._days[-1].day, [day])
        return miss, abs((day - self._days[-1]).days - 30)

    def add(self, item: _Booked) -> None:
        self.moved.append(item)
        self._days.append(date.fromisoformat(item.day))

    def drop_last(self) -> _Booked:
        self._days.pop()
        return self.moved.pop()


def _moved_by_series(entries: Sequence[tuple[recurring.RecurringHint, str]],
                     by_name: Mapping[str, Mapping[str | None, Sequence[_Booked]]],
                     taken: set[tuple[str, str]]) -> list[list[_Booked]]:
    """Payments of each series that now come from another account, matched to the closest amount first.

    Equal amounts break ties by the gap closest to a month, and same-day payments are tried from the best amount fit
    so row order never steals a closer match. ``taken`` belongs to a series already and grows with every matched
    payment.
    """
    every, groups = [_MovedSeries(hint, last_day) for hint, last_day in entries], defaultdict(list)
    for (hint, _), series in zip(entries, every):
        groups[hint.currency, hint.normalized_label].append(series)
    for (currency, name), group in groups.items():
        items = [
            (item, similar)
            for item in by_name.get(currency, {}).get(name, ())
            if item.key not in taken and not item.is_one_off
            and (similar := [series for series in group if series.is_like(item)])
        ]
        items.sort(key=lambda pair: (pair[0].day, min(series.drift(pair[0]) for series in pair[1]), pair[0].key))
        for item, similar in items:
            similar.sort(key=lambda series: (series.drift(item), series.gap_miss(item)))
            chosen = next((series for series in similar if series.goes_on_with(item)), None)
            dropped = None
            if chosen is None:
                # No series can go on with this payment, but it can fit better than the last one of a series.
                chosen = next((series for series in similar if series.prefers(item)), None)
                if chosen is None:
                    continue
                dropped = chosen.drop_last()
                taken.remove(dropped.key)
            chosen.add(item)
            taken.add(item.key)
            if dropped is not None:
                fallback = sorted(
                    (series for series in group if series is not chosen and series.is_like(dropped)),
                    key=lambda series: (series.drift(dropped), series.gap_miss(dropped)),
                )
                other = next((series for series in fallback if series.goes_on_with(dropped)), None)
                if other is not None:
                    other.add(dropped)
                    taken.add(dropped.key)
    return [series.moved for series in every]


def _with_moved(hint: recurring.RecurringHint, moved: Sequence[_Booked]) -> recurring.RecurringHint:
    """Extend ``hint`` with moved payments from an open account so projections know its latest date and amount."""
    added = tuple(
        recurring.RecurringOccurrence(
            account_id=item.key[0], entry_reference=item.key[1], date=item.day,
            fingerprint=item.row["financial_fp"],
        )
        for item in moved
    )
    evidence = (*hint.evidence, *added)
    days = [date.fromisoformat(hint.last_date), *(date.fromisoformat(item.day) for item in moved)]
    gaps = [later.toordinal() - earlier.toordinal() for earlier, later in pairwise(days)]
    observed = (*hint.observed_amounts, *(item.amount for item in moved)) if hint.observed_amounts else ()
    return replace(
        hint,
        amount=moved[-1].amount,
        occurrence_count=len(evidence),
        distinct_months=len({item.date[:7] for item in evidence}),
        last_date=moved[-1].day,
        min_gap_days=min(hint.min_gap_days, *gaps),
        max_gap_days=max(hint.max_gap_days, *gaps),
        account_ids=(moved[-1].key[0],),
        evidence=evidence,
        observed_amounts=observed,
    )


def moved_series(hints: Sequence[recurring.RecurringHint], transactions: Sequence[Mapping],
                 closed_accounts: frozenset[str], *,
                 evaluation_date: str | None = None) -> tuple[recurring.RecurringHint, ...]:
    """The series, updated where an open account has taken over the payments of another one."""
    movable = [index for index, hint in enumerate(hints) if not hint.receipt_label and not hint.matching_only]
    if not movable:
        return joined_series(hints, evaluation_date=evaluation_date)
    since = min(hints[index].last_date for index in movable)
    candidates = defaultdict(list)
    for row in transactions:
        payload, effective, day = row["payload"], row["effective"], core.effective_date(row["payload"])
        if (row["account_id"] not in closed_accounts and effective["kind"] == "expense"
                and day is not None and day > since):
            item = _Booked((row["account_id"], row["entry_reference"]), day, core.canonical_money(payload["amount"]),
                           effective["category_id"], effective["kind"], row)
            candidates[payload["currency"]].append(item)
    by_name = {currency: _by_name(items) for currency, items in candidates.items()}
    taken = {(item.account_id, item.entry_reference)
             for hint in hints for item in (*hint.evidence, *hint.match_evidence)}
    moved_all = _moved_by_series([(hints[index], hints[index].last_date) for index in movable], by_name, taken)
    result = list(hints)
    for index, moved in zip(movable, moved_all):
        if moved:
            result[index] = _with_moved(hints[index], moved)
    return joined_series(result, evaluation_date=evaluation_date)


def joined_series(hints: Sequence[recurring.RecurringHint], *,
                  evaluation_date: str | None = None) -> tuple[recurring.RecurringHint, ...]:
    """One series instead of two where another account has gone on with the payments of the first one.

    The new account gets a series of its own with its third payment, and the old one would stay due for as long as
    nobody reads its account. At most one month may overlap between the two series. Series named after a receipt
    and series lying completely after ``evaluation_date`` never join. Fee series only join other fee series.
    """
    result, by_name = dict(enumerate(hints)), defaultdict(list)
    for index in sorted(result, key=lambda index: hints[index].first_date):
        hint = hints[index]
        if hint.receipt_label or (evaluation_date is not None and hint.first_date > evaluation_date):
            continue
        earlier = by_name[hint.currency, hint.normalized_label, hint.remittance_fee]
        first = date.fromisoformat(hint.first_date)
        months = {item.date[:7] for item in (*hint.match_evidence, *hint.evidence)}
        amount = Fraction(hint.observed_amounts[0] if hint.observed_amounts else hint.amount)
        matching = [
            other for other in earlier
            if result[other].account_ids != hint.account_ids
            and -recurring.MIN_GAP_DAYS < (first - date.fromisoformat(result[other].last_date)).days
            <= commitments.LAPSED_AFTER_DAYS
            and len(months & {item.date[:7]
                              for item in (*result[other].match_evidence, *result[other].evidence)}) <= 1
            and recurring._within_bridge_drift(amount, Fraction(result[other].amount))
        ]
        if matching:
            chosen = min(matching, key=lambda other: abs(amount - Fraction(result[other].amount)))
            earlier.remove(chosen)
            before = result.pop(chosen)
            result[index] = replace(
                hint, match_evidence=(*before.match_evidence, *before.evidence, *hint.match_evidence))
        earlier.append(index)
    return tuple(result[index] for index in sorted(result))


def without_closed_series(hints: Sequence[recurring.RecurringHint],
                          closed_accounts: frozenset[str]) -> tuple[recurring.RecurringHint, ...]:
    """The series for a projection. One that only closed accounts pay can just explain a mortgage payment.

    A series named after a receipt stays until it lapses, because the bank doesn't give that name to a new payment.
    """
    return tuple(
        replace(hint, matching_only=True)
        if not hint.receipt_label and closed_accounts.issuperset(hint.account_ids) else hint
        for hint in hints
    )
