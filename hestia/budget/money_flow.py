"""Where the money of each account came from and went in a month (#563).

Every booked payment is listed once, on its own account: by the budget's category, or as a transfer with the owner's
other account. With the balance at the start, the payments have to give the balance at the end. The bank's daily
balances (#627) check that, and what they don't explain is shown, never hidden.

- A payment belongs to the day on which the bank booked it, because only then can the amounts add up to the balances.
  The budget counts a purchase on the day of the purchase, so its spending in a month can differ a little.
- A credit card is an account of its own: its purchases are listed there, and its repayment is a transfer. So nothing
  counts twice. Its balances aren't checked, because banks put different things there.
- Money can't be traced inside an account. If a salary and a transfer arrive on one account, nobody can say which of
  the two paid for something.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, timedelta
from fractions import Fraction

from . import analytics_core as core
from . import month_budget as month
from .money import holder_key
from .own_transfers import CARD, CURRENT, SAVINGS, OwnTransfers, Side
from .transfer_match import TransferInputError, TransferMatchLimitError

# How far from the start or the end of a month a balance can be to check it. Long weekends can pass without a read.
_CLOSE_DAYS = 5
_DAY = timedelta(days=1)
_ZERO = "0"
_KIND_NAMES = {"expense": "spending", "unclassified_credit": "unclassified"}
_CHANGE_FIELDS = {CURRENT: "current", SAVINGS: "savings", CARD: "card_debt"}


def _shifted(day: str, by: timedelta) -> str:
    return (date.fromisoformat(day) + by).isoformat()


def _close_to(day: str, *, later: bool) -> list[str]:
    """``day`` and the days after it or before it, the closest first."""
    return [_shifted(day, _DAY * (count if later else -count)) for count in range(_CLOSE_DAYS + 1)]


def _covered_window(row: Mapping) -> tuple[str, str] | None:
    """The ``(date_from, date_to)`` window proven by the last clean transaction read, if any."""
    coverage = row.get("ledger_coverage")
    if not coverage or row.get("unresolved") or row.get("coverage_blocked"):
        return None
    if coverage["transactions_at"] != row.get("transactions_fetched_at"):
        return None
    return coverage["date_from"], coverage["date_to"]


class _Ledger:
    """The known payments of one account in one currency, and what the bank told about its balance.

    A balance is always the one at the start of a day, before its payments. If no payment is missing, every balance of
    the bank leads to the same amount before the first payment. This amount is the base, and two balances agree if
    their bases are equal.
    """

    def __init__(self, amounts: Mapping[str, Sequence[str]], reads: Iterable[Mapping],
                 covered: tuple[str, str] | None = None):
        self._days = sorted(amounts)
        self._sums = [_ZERO]
        for day in self._days:
            self._sums.append(month._sum_money_checked([self._sums[-1], *amounts[day]]))
        self._bases = {row["day"]: self._possible_bases(row) for row in reads}
        self._covered = covered

    def _possible_bases(self, row: Mapping) -> list[str]:
        """The bases that one balance can have, the most likely one first.

        It contains the payments of its day or not, depending on the time. Some banks name an earlier day for it.
        """
        day, named = row["day"], min(row["reference_date"] or row["day"], row["day"])
        amount = core.canonical_money(row["amount"])
        starts = _shifted(day, _DAY), _shifted(named, _DAY), day, named
        return list(dict.fromkeys(month._sub_money(amount, self._before(start)) for start in starts))

    @property
    def first_day(self) -> str | None:
        """The day of the first known payment."""
        return self._days[0] if self._days else None

    def _before(self, day: str) -> str:
        return self._sums[bisect_left(self._days, day)]

    def moved(self, start: str, after: str) -> str:
        """What the payments from ``start`` until the day before ``after`` changed."""
        return month._sub_money(self._before(after), self._before(start))

    def bases(self, days: Iterable[str]) -> list[str]:
        """The bases of the balances of ``days``. The one on which most of them agree comes first.

        If a balance can have several bases, the other balances decide. Otherwise a missing payment could stay hidden
        behind an equal one that a balance contains or not.
        """
        reads = [self._bases[day] for day in days if day in self._bases]
        votes = Counter(base for read in reads for base in read)
        found = Counter(base for read in reads for base in read if votes[base] == max(votes[other] for other in read))
        return [base for base, _ in found.most_common()]

    def any_base(self, day: str) -> str | None:
        """The base of the balances that are nearest to ``day``, however far away. ``None`` without a balance."""
        def distance(other):
            return abs((date.fromisoformat(other) - date.fromisoformat(day)).days)

        return next(iter(self.bases(sorted(self._bases, key=distance)[:_CLOSE_DAYS + 1])), None)

    def reaches(self, boundary: str, base: str | None = None) -> bool:
        """Whether the payments are known since ``boundary``. An account that was empty before the first one was new."""
        return self.first_day is not None and (base == _ZERO or self.first_day <= boundary)

    def covers(self, since: str, until: str) -> bool:
        """Whether a clean transaction sync covered every day from ``since`` through ``until``."""
        return self._covered is not None and self._covered[0] <= since and self._covered[1] >= until

    def agrees(self, since: str, cutoff: str) -> bool:
        """Whether one base fits all balances from ``since`` to ``cutoff`` and the closest one before and after them.

        If none does, the balances changed without a payment that explains it, so a payment is missing.
        """
        days = [day for day in self._bases if since <= day <= cutoff]
        for nearby in (_close_to(_shifted(since, -_DAY), later=False), _close_to(cutoff, later=True)):
            days.extend([day for day in nearby if day in self._bases][:1])
        reads = [set(self._bases[day]) for day in days]
        return not reads or bool(set.intersection(*reads))

    def balance(self, boundary: str, base: str | None, *, told: bool, proven: bool = False) -> str | None:
        """The balance at the start of ``boundary``. If the bank didn't tell one close to it, it is calculated."""
        if base is None or not (told or proven or self.reaches(boundary, base)):
            return None
        return month._add_money(base, self._before(boundary))


class _Account:
    """One account in one currency, in the month from ``start`` to ``cutoff``.

    A balance from before the month and one from its last day or later check every payment in between. While the month
    is running, its balances of the last days do: a bank can show a payment later than its balance.
    """

    def __init__(self, row: Mapping, kind: str, currency: str | None, ledger: _Ledger, *, start: str, cutoff: str,
                 running: bool):
        self.row, self.kind, self.currency = row, kind, currency
        self.sides: list[Side] = []
        self._ledger, self._start, self._cutoff, self._after = ledger, start, cutoff, _shifted(cutoff, _DAY)
        # A read on the last day of an ended month can miss what was booked after it. Only a later one is proof.
        self._read_until = cutoff if running else self._after
        # In the first days of a month, a balance from before it must not check itself.
        last_days = [day for day in _close_to(cutoff, later=not running) if day >= start]
        opening, closing = ledger.bases(self._before(start)), ledger.bases(last_days)
        if opening and closing:
            shared = next((base for base in opening if base in closing), None)
            self._base, last = (opening[0], closing[0]) if shared is None else (shared, shared)
            self.check = "differs" if shared is None else "matches"
            self.unexplained = month._sub_money(last, self._base)
        else:
            self._base = last = next(iter(closing or opening), ledger.any_base(cutoff))
            self.check, self.unexplained = "not_possible", None
        proven = ledger.first_day is not None and self._is_proven(self._start)
        self.opening = ledger.balance(start, self._base, told=bool(opening), proven=bool(closing) and proven)
        self.closing = ledger.balance(self._after, last, told=bool(closing), proven=bool(opening) and proven)

    @staticmethod
    def _before(boundary: str) -> list[str]:
        return _close_to(_shifted(boundary, -_DAY), later=False)

    @property
    def known_from(self) -> str | None:
        """The first known payment, if earlier ones of this month can be missing."""
        if self.check == "matches" or self._ledger.reaches(self._start, self._base) or self._is_proven(self._start):
            return None
        return self._ledger.first_day

    def _is_proven(self, since: str) -> bool:
        """Whether a clean read has every payment from ``since`` to the cutoff, and no balance says otherwise."""
        return self._ledger.covers(since, self._read_until) and self._ledger.agrees(since, self._cutoff)

    def change(self, since: str) -> tuple[str | None, bool]:
        """What changed from ``since`` to the end of the month, and whether this is everything. ``None`` if unknown."""
        start = self.opening
        if since != self._start:
            told = self._ledger.bases(self._before(since))
            start = self._ledger.balance(since, told[0] if told else self._base, told=bool(told))
        if start is not None and self.closing is not None:
            return month._sub_money(self.closing, start), True
        proven = self._is_proven(since)
        if self._ledger.first_day is None:
            return None, proven
        return self._ledger.moved(since, self._after), self._ledger.reaches(since) or proven


class MoneyFlow:
    """The money flow of a month for each account, and for the current accounts of each holder together.

    ``accounts`` are all accounts of the owner, and ``selected`` are those whose payments and balances are known.
    """

    def __init__(self, *, owner: str, period: str | None, evaluated_at: float,
                 settings: month.MonthBudgetSettings | None, accounts: Sequence[Mapping], selected: Sequence[Mapping],
                 identities: Mapping[str, Sequence[Mapping]], transfers: Sequence[Mapping],
                 categories: Sequence[Mapping]):
        self.evaluated_at = month._validate_timestamp(evaluated_at)
        self.today, current_month = month.warsaw_date(self.evaluated_at)
        self.period = current_month if period is None else period
        if self.period > current_month:
            raise month.MonthInputError()
        self.start, self.end = core.parse_period(self.period)
        self.cutoff = min(self.end, self.today)
        self.new_year = f"{self.period[:4]}-01-01"
        self.balances_since = _close_to(_shifted(self.new_year, -_DAY), later=False)[-1]
        self._names = {row["id"]: row["name"] for row in categories}
        self._selected = {row["id"]: row for row in selected}
        self._transfers = OwnTransfers(owner=owner, settings=settings, accounts=accounts, identities=identities,
                                       transfers=transfers, start=self.start, end=self.cutoff)
        self._others: dict[tuple[str, str], Side] = {}
        self._sides: list[Side] = []

    # Payments and balances

    def _payments(self, transactions: Sequence[Mapping]) -> Mapping[tuple[str, str], Mapping[str, Sequence[str]]]:
        """The signed amounts by account, currency and day. Non-zero payments are noted for transfer matching."""
        amounts = defaultdict(lambda: defaultdict(list))
        for row in transactions:
            payload, effective = row["payload"], row["effective"]
            day, amount = core.effective_date(payload), core.canonical_money(payload["amount"])
            if day > self.today or amount == _ZERO:
                continue
            direction = payload["credit_debit_indicator"]
            amounts[row["account_id"], payload["currency"]][day].append(
                amount if direction == "CRDT" else core.negate_money(amount))
            side = self._transfers.add(
                row, direction=direction, kind=effective["kind"], category_id=effective["category_id"],
                amount=amount, day=day)
            if side is not None:
                self._sides.append(side)
        return amounts

    def _accounts(self, amounts, balances) -> list[_Account]:
        """Every selected account in every currency that it has."""
        reads = defaultdict(list)
        for row in balances:
            reads[row["account_id"], row["currency"]].append(row)
        result = []
        for account_id, row in self._selected.items():
            kind = self._transfers.kinds[account_id]
            covered = _covered_window(row)
            known = {currency for owner_id, currency in (*amounts, *reads) if owner_id == account_id}
            for currency in sorted(known) or [row["currency"]]:
                key = account_id, currency
                ledger = _Ledger(amounts.get(key, {}), () if kind == CARD else reads.get(key, ()), covered=covered)
                result.append(_Account(row, kind, currency, ledger, start=self.start, cutoff=self.cutoff,
                                       running=self.end >= self.today))
        return result

    def _in_month(self, side: Side) -> bool:
        return self.start <= side.day <= self.cutoff

    def _match(self) -> bool:
        """Find the other side of every transfer. ``False`` if there are too many equal payments to tell them apart."""
        try:
            pairs, _ = self._transfers.match()
        except (TransferMatchLimitError, TransferInputError):
            return False
        for debit, credit in pairs:
            self._others |= {debit.entry.key: credit, credit.entry.key: debit}
        return True

    # Lines of money in and out

    def _other_account(self, side: Side) -> tuple[str | None, str | None] | None:
        """``(account_id, kind)`` of the owner's account on the other side, or ``None`` if there is none.

        The account stays open if the payment names several, or one that isn't selected.
        """
        other = self._others.get(side.entry.key)
        found = [other.entry.account_id] if other is not None else self._transfers.other_accounts(side)
        kind = self._transfers.own_kind(other) if other is not None else self._transfers.other_kind(side)
        if kind is None:
            return None
        return found[0] if len(found) == 1 and found[0] in self._selected else None, kind

    def _line(self, side: Side) -> tuple:
        """What a payment is listed as: direction, kind, category, other account and its kind."""
        direction = "out" if side.leaves else "in"
        other = None if side.in_budget else self._other_account(side)
        if other is not None:
            return direction, "own_transfer", None, *other
        kind = "set_aside" if side.set_aside else _KIND_NAMES.get(side.kind, side.kind)
        return direction, kind, side.category_id, None, None

    def _lines(self, sides: Iterable[Side]) -> dict:
        """The payments added up by line, the largest first."""
        grouped = defaultdict(list)
        for side in sides:
            grouped[self._line(side)].append(side.entry.amount)
        lines = [{"direction": direction, "kind": kind, "category_id": category_id,
                  "name": self._names.get(category_id), "account_id": account_id, "account_kind": account_kind,
                  "amount": month._sum_money_checked(amounts), "count": len(amounts)}
                 for (direction, kind, category_id, account_id, account_kind), amounts in grouped.items()]
        lines.sort(key=lambda line: (line["direction"], -Fraction(line["amount"]), line["kind"],
                                     line["category_id"] or "", line["account_id"] or ""))
        money_in, money_out = (
            month._sum_money_checked([line["amount"] for line in lines if line["direction"] == direction])
            for direction in ("in", "out"))
        return {"money_in": money_in, "money_out": money_out, "lines": lines}

    # The response

    def _account_wire(self, account: _Account) -> dict:
        row = account.row
        return {"account_id": row["id"], "kind": account.kind, "bank_name": row["bank_name"], "product": row["product"],
                "masked_suffix": row["masked_suffix"], "holder": row["holder"], "currency": account.currency,
                "opening": account.opening, "closing": account.closing, "check": account.check,
                "unexplained": account.unexplained, "known_from": account.known_from, **self._lines(account.sides)}

    @staticmethod
    def _change(accounts: Sequence[_Account], since: str, *, complete: bool) -> dict:
        """What changed on the accounts by kind. ``None`` for a kind without an account, or without any payment."""
        changes = {"current": None, "savings": None, "other": None, "card_debt": None}
        for account in accounts:
            field = _CHANGE_FIELDS.get(account.kind, "other")
            amount, known = account.change(since)
            complete = complete and known
            if amount is not None:
                amount = core.negate_money(amount) if field == "card_debt" else amount
                changes[field] = month._add_money(changes[field] or _ZERO, amount)
        return {"since": since, **changes, "complete": complete}

    def _stays_inside(self, side: Side, account_ids: frozenset[str]) -> bool:
        """Both sides of a transfer are on these accounts and in this month, so together nothing changed."""
        other = self._others.get(side.entry.key)
        return (other is not None and other.entry.account_id in account_ids and self._in_month(other)
                and not side.in_budget and not other.in_budget)

    def _total(self, accounts: Sequence[_Account], currency: str) -> dict:
        """One holder's accounts in one currency. The lines are those of the current accounts, taken together."""
        # An account that nobody knows the currency of can have this one.
        complete = all(account.currency is not None for account in accounts)
        accounts = [account for account in accounts if account.currency == currency]
        current = [account for account in accounts if account.kind == CURRENT]
        account_ids = frozenset(account.row["id"] for account in current)
        lines = self._lines(side for account in current for side in account.sides
                            if not self._stays_inside(side, account_ids))
        changed = self._change(accounts, self.start, complete=complete)
        explained = month._sub_money(lines["money_in"], lines["money_out"])
        return {"currency": currency, **lines, "unexplained": month._sub_money(changed["current"] or _ZERO, explained),
                "month": changed, "year": self._change(accounts, self.new_year, complete=complete)}

    def _holders(self, accounts: Sequence[_Account]) -> list[dict]:
        groups = defaultdict(list)
        for account in accounts:
            groups[holder_key(account.row["holder"])].append(account)
        return [{"holder": members[0].row["holder"],
                 "totals": [self._total(members, currency)
                            for currency in sorted({account.currency for account in members} - {None})]}
                for _, members in sorted(groups.items())]

    def evaluate(self, transactions: Sequence[Mapping], balances: Iterable[Mapping]) -> dict:
        """The response. ``balances`` are the booked balances of each day since ``balances_since``."""
        accounts = self._accounts(self._payments(transactions), balances)
        by_key = {(account.row["id"], account.currency): account for account in accounts}
        for side in self._sides:
            by_key[side.entry.account_id, side.entry.currency].sides.append(side)
        matched = self._match()
        named = {self._line(side)[3] for account in accounts for side in account.sides}
        return {
            "period": self.period, "start": self.start, "end": self.end, "cutoff": self.cutoff,
            "evaluated_at": self.evaluated_at, "transfer_scan_limited": not matched,
            # A closed account is of interest as long as a payment of the month is on it or names it.
            "accounts": [self._account_wire(account) for account in accounts
                         if account.sides or not account.row["closed"] or account.row["id"] in named],
            "holders": self._holders(accounts),
        }
