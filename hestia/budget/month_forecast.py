"""The month-end forecast and the amount that can go to savings (#561). One calculation for every client.

Spending has three parts, and each is treated in its own way:

- fixed: mortgages and recurring payments. Each is added once, on its own date, while it is still due;
- one-off: purchases the owner labelled. They are part of what is spent, but not of the pace;
- everyday: all the rest. The last 30 full days give its pace.

The parts lead to two results. The budget at the month end follows the rules of ``summary.spent``, where rent
covers mortgages. The money that can leave the current accounts starts from the balances: blocked purchases are
already missing there, and a mortgage leaves the account in full.

Only the everyday part is rounded, so the published figures add up exactly.
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from fractions import Fraction

from . import analytics_core as core
from . import forecast as commitments
from . import money as money_mod
from . import month_budget as month
from . import recurring
from .cashflow import _cutoff_hints
from .mortgage_reminders import MortgageSchedule

PACE_DAYS = 30
MIN_PACE_DAYS = 14
_ZERO = "0"
_MATCH_DAYS = commitments._MAX_MATCH_DISTANCE
_REGULAR_GAP_SPREAD = 7
_NOBODY = money_mod.holder_key(None)


@dataclass(frozen=True, repr=False)
class _Spending:
    """A booked row that counts as spending. A refund has a negative amount."""

    key: tuple[str, str]
    day: str
    amount: str
    category_id: str | None
    row: Mapping


@dataclass(frozen=True, repr=False)
class _Payment:
    """The last payment of a series. The next one is expected to be like it."""

    day: str
    account_id: str | None
    category_id: str | None
    in_budget: bool = True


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
class _Pace:
    """Everyday spending of the last full days, in total and by account."""

    start: str
    end: str
    days: int
    spent: str
    per_account: Mapping[str, str]

    def over(self, days: int) -> str:
        """What the same pace costs in so many days. Refunds can outweigh the purchases, but never add money."""
        return _cents(Fraction(month._max_money(self.spent, _ZERO)) * days / self.days)


def _cents(value: Fraction) -> str:
    return core._format(round(value * 100), 2)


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
                 closed_accounts: frozenset[str] = frozenset(), reference_secret: bytes | None = None):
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
        self._mortgage_category_id = mortgage_category_id
        self._closed_accounts = closed_accounts
        self._reference_secret = reference_secret
        self._latest_keys = {self._latest_key(hint) for hint in self._hints}
        self._latest: dict[tuple[str, str], _Payment] = {}
        self._since = (self._today - timedelta(days=PACE_DAYS + _MATCH_DAYS)).isoformat()
        self._spending: list[_Spending] = []
        self._first_day: str | None = None

    @staticmethod
    def _latest_key(hint):
        return hint.evidence[-1].account_id, hint.evidence[-1].entry_reference

    def observe(self, row: Mapping, *, direction: str, kind: str, category_id: str | None, amount: str,
                report_date: str) -> None:
        """Note one booked row, with the kind, category and date the month evaluation uses for it."""
        if self._first_day is None or report_date < self._first_day:
            self._first_day = report_date
        key = row["account_id"], row["entry_reference"]
        if key in self._latest_keys:
            self._latest[key] = _Payment(report_date, row["account_id"], category_id, kind == "expense")
        if report_date < self._since:
            return
        if direction == "DBIT" and kind == "expense":
            self._spending.append(_Spending(key, report_date, amount, category_id, row))
        elif direction == "CRDT" and kind == "refund":
            self._spending.append(_Spending(key, report_date, core.negate_money(amount), category_id, row))

    def evaluate(self, budget: Mapping) -> dict | None:
        """The ``forecast`` of a configured current month, or ``None`` while the history is too short for a pace."""
        fixed_rows, due = self._fixed()
        pace = self._pace(fixed_rows)
        if pace is None:
            return None
        days_left = calendar.monthrange(self._today.year, self._today.month)[1] - self._today.day
        everyday = pace.over(days_left)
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
        return {
            "status": status,
            "budget": available,
            "expected_income": expected_income,
            "spent": spent,
            "unsettled": {"amount": unsettled, "complete": complete},
            "fixed": {
                "amount": month._sum_money_checked(item.amount for item in due),
                "budget_amount": month._sum_money_checked(takes),
                "items": [{
                    "source": "recurring" if item.schedule_id is None else "mortgage",
                    "schedule_id": item.schedule_id, "label": commitments._bounded_label(item.label),
                    "amount": item.amount, "budget_amount": take, "expected_date": item.expected_date,
                    "overdue": item.expected_date < self._today.isoformat(), "approximate": item.approximate,
                } for item, take in zip(due, takes)],
            },
            "everyday": {
                "start": pace.start, "end": pace.end, "days": pace.days, "spent": pace.spent, "daily": pace.over(1),
                "days_left": days_left, "expected": everyday,
            },
            "month_end": {"spent": month_spent, "remaining": month._sub_money(available, month_spent)},
            "runs_out_on": runs_out_on,
            "days": days,
            "savings": self._savings(pace, everyday, due, blocked, free),
        }

    # Fixed payments

    def _fixed(self) -> tuple[set[tuple[str, str]], list[_Due]]:
        """The rows that are fixed payments, and the fixed payments this month still has to make."""
        _, stale = commitments._freshness(self._account_timestamps, self._today)
        active, lapsed, _, _ = commitments._partition_hints(
            self._hints, self._today, stale, owner=self._owner, reference_secret=self._reference_secret,
            enforce_limit=False)
        matches, matched_hints = commitments._select_matches(*commitments._bucket_matches(
            commitments._candidate_matches(self._schedules, active, include_late_paid_links=False)))
        auto_paid = commitments._linked_auto_paid(self._schedules, [*active, *lapsed])
        rows = {(item.account_id, item.entry_reference)
                for hint in self._hints for item in (*hint.evidence, *hint.match_evidence)}
        due = [*self._recurring_due(active, matched_hints, rows), *self._instalments_due(matches, auto_paid, rows)]
        return rows, due

    def _recurring_due(self, active, matched_hints, rows) -> Iterator[_Due]:
        by_label = defaultdict(list)
        for item in self._spending:
            if item.key not in rows and not item.amount.startswith("-"):
                by_label[self._label(item.row)].append(item)
        for series in active:
            hint = series.hint
            if hint.matching_only or series.key in matched_hints or self._closed_accounts.issuperset(hint.account_ids):
                continue
            last = self._last(hint)
            if moved := self._moved(hint, last.day, by_label[hint.normalized_label]):
                rows.update(item.key for item in moved)
                latest = max(moved, key=lambda item: item.day)
                last = _Payment(latest.day, latest.key[0], latest.category_id)
            if last.day[:7] < self._month:
                yield _Due(self._in_this_month(last.day), hint.label, series.amount, last,
                           approximate=hint.max_gap_days - hint.min_gap_days > _REGULAR_GAP_SPREAD)

    def _last(self, hint) -> _Payment:
        key = self._latest_key(hint)
        return self._latest.get(key, _Payment(hint.last_date, key[0], None))

    @staticmethod
    def _label(row):
        label = recurring._label((row["metadata"] or {}).get("creditor_name"),
                                 "\n".join(row["payload"]["remittance_information"]))
        return None if label is None else label[2]

    @staticmethod
    def _moved(hint, last_day, candidates):
        """Payments of a series that now come from another account. Until three of them are there, the old account's
        series still looks due, and the payment would count twice."""
        amount = Fraction(hint.amount)
        return [item for item in candidates
                if item.key[0] not in hint.account_ids and item.day > last_day
                and recurring._within_bridge_drift(Fraction(item.amount), amount)]

    def _instalments_due(self, matches, auto_paid, rows) -> Iterator[_Due]:
        series = defaultdict(list)
        for match in matches:
            if self._pays(match):
                series[match.schedule.schedule_id].append(match)
        unpaid = []
        for schedule in self._schedules:
            paid_months = schedule.paid_months | auto_paid.get(schedule.schedule_id, frozenset())
            paid_dates = {match.due for match in series[schedule.schedule_id]}
            unpaid.extend((due, schedule) for due in self._due_dates(schedule)
                          if due[:7] not in paid_months and due not in paid_dates)
        for due, schedule in sorted(unpaid, key=lambda item: (item[0], item[1].schedule_id)):
            debit = self._instalment_debit(schedule, due, rows)
            if debit is not None:
                rows.add(debit)
                continue
            known = [self._last(match.active.hint) for match in series[schedule.schedule_id]]
            yield _Due(due, schedule.label, schedule.amount,
                       known[0] if known else _Payment(due, None, self._mortgage_category_id),
                       schedule_id=schedule.schedule_id)

    @staticmethod
    def _pays(match) -> bool:
        """A linked series can also be the loan's insurance. That one doesn't pay the instalment."""
        return (match.match_type != "linked" or match.active.loan_kind not in ("insurance", "other_insurance")
                or commitments._within_inferred_amount(match.active.amount, match.schedule.amount))

    def _due_dates(self, schedule) -> Iterator[str]:
        """This month's due date, and one from the last days of the previous month: a weekend can move its debit."""
        for period in (month._shift_period(self._month, -1), self._month):
            due = commitments._due_date(schedule, period)
            if due is not None and (period == self._month
                                    or (self._today - date.fromisoformat(due)).days <= _MATCH_DAYS):
                yield due

    def _instalment_debit(self, schedule, due, rows):
        """The closest debit of exactly this amount around the due date. It may be too new to form a series."""
        day = date.fromisoformat(due)
        found = [(distance, item.day, item.key) for item in self._spending
                 if item.amount == schedule.amount and item.key not in rows
                 and (distance := abs((date.fromisoformat(item.day) - day).days)) <= _MATCH_DAYS]
        return min(found)[2] if found else None

    def _is_mortgage(self, category_id) -> bool:
        return category_id is not None and category_id == self._mortgage_category_id

    def _in_this_month(self, day: str) -> str:
        last_day = calendar.monthrange(self._today.year, self._today.month)[1]
        return self._today.replace(day=min(int(day[8:10]), last_day)).isoformat()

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
        amounts = defaultdict(list)
        for item in self._spending:
            if start.isoformat() <= item.day <= end.isoformat() and self._is_everyday(item, fixed_rows):
                amounts[item.key[0]].append(item.amount)
        per_account = {account_id: month._sum_money_checked(values) for account_id, values in amounts.items()}
        return _Pace(start.isoformat(), end.isoformat(), days, month._sum_money_checked(per_account.values()),
                     per_account)

    def _is_everyday(self, item, fixed_rows) -> bool:
        if item.key in fixed_rows or self._is_mortgage(item.category_id):
            return False
        if core.active_one_off_label(item.row["annotation"], item.amount) is not None:
            return False
        return not any(schedule.amount == item.amount and commitments._schedule_debit_matches(schedule, item.day)
                       for schedule in self._schedules)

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
        """The month's spending at the start and at the end of each day from today on."""
        fixed = defaultdict(list)
        for item, take in zip(due, takes):
            fixed[self._step(item)].append(take)
        days = []
        for offset in range(days_left + 1):
            day = (self._today + timedelta(days=offset)).isoformat()
            before = month._add_money(spent, pace.over(offset))
            spent = month._sum_money_checked((spent, *fixed[day]))
            days.append({"date": day, "before": before, "after": month._add_money(spent, pace.over(offset))})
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
            "holders": self._holders(pace, everyday, fixed),
        }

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
