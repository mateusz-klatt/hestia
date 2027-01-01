"""How many months the savings cover at the recent spending (#772).

One figure for every client: what is available on the savings accounts, divided by the average spending of the last
three complete calendar months. It is a ratio for orientation, never a forecast: no income counts, neither a salary
nor rent nor a benefit, and the money on the current accounts doesn't count either.

- Spending is what the budget counts as an expense, minus refunds, on the day the budget uses for it. A loan
  instalment counts in full, also one that rent covers, because rent is income. A transfer between own accounts and
  the repayment of a card are no expenses, so nothing counts twice.
- A savings account without a known balance is left out, and the result says that it is incomplete. If no balance
  is known at all, there is no figure: an unknown balance is never shown as zero.
- The ledger has to reach back before the three months. Otherwise their spending can lack a part, and the savings
  would seem to last longer than they do.
- A payment that may still turn out to be a transfer between own accounts counts as the budget classifies it today.
  The result then says that it is incomplete, like the month of such a payment.
"""
from __future__ import annotations

from collections.abc import Mapping
from fractions import Fraction

from . import analytics_core as core
from . import month_budget as month

MONTHS = 3
_ZERO = "0"
_TENTHS = 10


class SavingsRunway:
    """The savings of ``currency`` in ``money`` against the spending of the three months before ``evaluation_date``.

    The month evaluation passes every booked row of the budget's currency to :meth:`observe`, with the kind and the
    day it uses for the row itself. It calls :meth:`to_review` for a counted row that may still turn out to be a
    transfer, and :meth:`evaluate` at the end. ``money`` is the money overview of the same moment.
    """

    def __init__(self, *, evaluation_date: str, currency: str, money: Mapping):
        current = evaluation_date[:7]
        self._from, self._to = month._shift_period(current, -MONTHS), month._shift_period(current, -1)
        self._start, self._end = f"{self._from}-01", f"{current}-01"
        savings = [row for row in money["accounts"] if row["kind"] == "savings"]
        self._accounts = [row for row in savings if row["currency"] == currency]
        # An account without a currency can be one of this currency.
        self._unknown = any(row["currency"] is None for row in savings)
        self._spent: list[str] = []
        self._reaches_back = False
        self._undecided = False

    def observe(self, row: Mapping, *, direction: str, kind: str, category_id: str | None, amount: str,
                report_date: str) -> bool:
        """Note one booked row, with the kind and the date the month evaluation uses for it.

        Every observer of the evaluation gets the same arguments. This one needs neither ``row`` nor ``category_id``.
        The answer is whether the row changes the spending of the three months: an expense or a refund in them, with
        an amount above zero.
        """
        if report_date < self._start:
            self._reaches_back = True
            return False
        if report_date >= self._end:
            return False
        if direction == "DBIT" and kind == "expense":
            self._spent.append(amount)
        elif direction == "CRDT" and kind == "refund":
            self._spent.append(core.negate_money(amount))
        else:
            return False
        return core.compare_money(amount, _ZERO) > 0

    def to_review(self) -> None:
        """A row that changes the spending may still turn out to be a transfer between own accounts."""
        self._undecided = True

    def evaluate(self, *, stale: bool, scan_limited: bool) -> dict | None:
        """The figure, or ``None`` if no account can be a savings account of the currency.

        ``stale`` says that the transactions of an account are out of date, so that the spending can lack a part.
        ``scan_limited`` says that the search for transfers between own accounts didn't see every payment, so that a
        counted payment can be such a transfer. The first status that applies counts: ``no_balance``,
        ``no_history``, ``no_spending``, ``partial``, ``available``.
        """
        if not self._accounts and not self._unknown:
            return None
        known = [row for row in self._accounts if row["available"] is not None]
        read = [row["fetched_at"] for row in known if row["fetched_at"] is not None]
        result = {"status": "no_balance", "savings": None,
                  "balance_date": month.warsaw_date(min(read))[0] if read else None,
                  "monthly_spending": None, "months": None, "from": self._from, "to": self._to}
        if self._reaches_back:
            average = Fraction(month._sum_money_checked(self._spent)) / MONTHS
            result["monthly_spending"] = core._format(round(average * 100), 2)
        if not known:
            return result
        result["savings"] = savings = month._sum_money_checked([row["available"] for row in known])
        spending = result["monthly_spending"]
        if spending is None:
            return result | {"status": "no_history"}
        if core.compare_money(spending, _ZERO) <= 0:
            return result | {"status": "no_spending"}
        # Rounded down, so that the savings never seem to last longer than the two published amounts say.
        tenths = max(Fraction(savings) * _TENTHS // Fraction(spending), 0)
        # An average above zero has at least one counted payment above zero, and a limited search may have missed
        # that it is a transfer.
        complete = not (stale or scan_limited or self._undecided or self._unknown
                        or len(known) < len(self._accounts) or any(row["status"] != "available" for row in known))
        return result | {"status": "available" if complete else "partial",
                         "months": f"{tenths // _TENTHS}.{tenths % _TENTHS}"}
