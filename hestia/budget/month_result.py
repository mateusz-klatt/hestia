"""How an ended month is settled with savings, and what moved to and from savings (#560).

One calculation for every client. Both results are information: neither changes ``summary.remaining``, and Hestia
never moves money.

- The result of a month is its ``summary.remaining``. A month below zero is covered from savings, and what is left of
  a month above zero can be moved there. Only the owner says that a month is settled: a transfer to savings can just as
  well be a surplus of earlier months.
- A transfer to or from savings is a payment that the budget leaves out, so nothing is both spending and a transfer.
  Savings at a bank that isn't connected are unknown, not zero.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta

from . import analytics_core as core
from . import month_budget as month
from .own_transfers import CARD, CURRENT, SAVINGS, UNCONFIRMED, OwnTransfers, Side
from .transfer_match import TransferInputError, TransferMatchLimitError

# Banks book card purchases up to 4 days later. A week also covers public holidays.
BOOKING_DAYS = 7
# The other side of a transfer, or its booking, can be in the month before or after.
_MARGIN = timedelta(days=14)
_ZERO = "0"


def ended_period(period: str | None, current_month: str) -> str:
    """The month whose result a response shows: a past month its own, the current month the one before it."""
    return month._shift_period(current_month, -1) if period in (None, current_month) else period


class _Totals:
    """What moved to and from savings, and what may have."""

    def __init__(self):
        self.to_savings: list[str] = []
        self.from_savings: list[str] = []
        self.outgoing: list[str] = []
        self.incoming: list[str] = []

    def add(self, source: str, target: str, amount: str) -> None:
        """Count a transfer between two accounts of the owner. One without a confirmed kind may be a savings account."""
        known = UNCONFIRMED not in (source, target)
        if source != SAVINGS and target in (SAVINGS, UNCONFIRMED):
            (self.to_savings if known else self.outgoing).append(amount)
        if target != SAVINGS and source in (SAVINGS, UNCONFIRMED):
            (self.from_savings if known else self.incoming).append(amount)

    def wire(self, *, savings_known: bool) -> dict:
        to_savings, from_savings, outgoing, incoming = map(
            month._sum_money_checked, (self.to_savings, self.from_savings, self.outgoing, self.incoming))
        unknown = {"outgoing": outgoing, "incoming": incoming}
        if not (savings_known or self.to_savings or self.from_savings):
            return {"status": "unavailable", "to_savings": None, "from_savings": None, "net": None, "unknown": unknown}
        return {
            "status": "partial" if self.outgoing or self.incoming else "available",
            "to_savings": to_savings, "from_savings": from_savings,
            "net": month._sub_money(to_savings, from_savings), "unknown": unknown,
        }


class MonthResult:
    """The result of the ended month ``period``, and the savings transfers in the month of the response.

    The month evaluation adds up ``period`` next to its own months. It passes every booked row of the budget's currency
    to :meth:`observe`, and then the totals of ``period`` to :meth:`evaluate`. A transfer to an account that isn't in
    ``accounts`` counts as one to an unknown account.
    """

    def __init__(self, *, owner: str, period: str | None, currency: str, evaluated_at: float,
                 settings: month.MonthBudgetSettings | None, accounts: Sequence[Mapping],
                 identities: Mapping[str, Sequence[Mapping]], transfers: Sequence[Mapping],
                 savings_known: bool, settled: Mapping[str, str] | None):
        self._today, current_month = month.warsaw_date(evaluated_at)
        self.period = ended_period(period, current_month)
        self._is_last = self.period == ended_period(None, current_month)
        self._start, self._end = core.parse_period(period or current_month)
        self._since = (date.fromisoformat(self._start) - _MARGIN).isoformat()
        self._until = (date.fromisoformat(self._end) + _MARGIN).isoformat()
        self._transfers = OwnTransfers(
            owner=owner, settings=settings, accounts=accounts, identities=identities, transfers=transfers)
        self._savings_known = savings_known
        self._settled = settled

    def observe(self, row: Mapping, *, direction: str, kind: str, category_id: str | None, amount: str,
                report_date: str) -> None:
        """Note one booked row, with the kind, category and date the month evaluation uses for it."""
        if self._since <= report_date <= self._until and core.compare_money(amount, _ZERO) != 0:
            self._transfers.add(row, direction=direction, kind=kind, category_id=category_id, amount=amount,
                                day=report_date)

    # The result of the ended month

    def evaluate(self, *, start_budget: str, spent: str, to_review: bool, read_times: Mapping[str, float | None],
                 spare: str | None = None) -> dict | None:
        """The result of the ended month, or ``None`` if it had no income: then nothing says what it could spend.

        ``spare`` is what the current accounts can spare in the month that is running, if the forecast knows it.
        """
        if core.compare_money(start_budget, _ZERO) <= 0:
            return None
        amount = month._sub_money(start_budget, spent)
        final_on = (date.fromisoformat(core.parse_period(self.period)[1]) + timedelta(days=BOOKING_DAYS + 1)).isoformat()
        waiting_for = []
        if self._today < final_on:
            waiting_for.append("late_purchases")
        elif any(self._unread(account_id, read_at, final_on) for account_id, read_at in read_times.items()):
            waiting_for.append("unread_accounts")
        if to_review:
            waiting_for.append("transfers_to_review")
        return {
            "period": self.period,
            "amount": amount,
            "move": self._move(amount, spare),
            "status": "provisional" if waiting_for else "final",
            "waiting_for": waiting_for,
            "final_on": final_on,
            "settled": self._settled,
        }

    def _unread(self, account_id: str, read_at: float | None, final_on: str) -> bool:
        """A payment of the ended month can still be missing on this account."""
        if read_at is None:  # Some banks never send the payments of a savings account.
            return self._transfers.kinds[account_id] in (CURRENT, CARD, UNCONFIRMED)
        return month.warsaw_date(read_at)[0] < final_on

    def _move(self, amount: str, spare: str | None) -> dict | None:
        """What still has to be moved so that nothing of the ended month is left or missing.

        An older month that nobody marked asks for nothing: Hestia doesn't know whether it was settled at the time.
        """
        if self._settled is not None:
            amount = month._sub_money(amount, self._settled["amount"])
        elif not self._is_last:
            return None
        sign = core.compare_money(amount, _ZERO)
        if sign == 0:
            return None
        if sign < 0:
            amount, spare = core.negate_money(amount), None if spare is None else core.negate_money(spare)
        return {"direction": "to_savings" if sign > 0 else "from_savings", "amount": amount,
                "amount_now": self._part_now(amount, spare)}

    @staticmethod
    def _part_now(amount: str, possible: str | None) -> str | None:
        """The part of ``amount`` that has to be moved now, or ``None`` if nobody knows.

        To savings, ``possible`` is what the current accounts can spare: the money of the ended month may have gone to
        savings already, or the running month needs it. From savings, it is what the accounts lack. The overspent money
        has left them already, so they may still have enough for the running month.
        """
        if possible is None:
            return None
        if core.compare_money(possible, _ZERO) <= 0:
            return _ZERO
        return possible if core.compare_money(possible, amount) < 0 else amount

    # Transfers to and from savings

    def savings_transfers(self) -> dict:
        """What moved between savings and the other accounts in the month of the response."""
        totals = _Totals()
        try:
            pairs, singles = self._transfers.match()
        except (TransferMatchLimitError, TransferInputError):
            # Too many equal payments to tell them apart, or a payment that names more accounts than can be compared.
            return totals.wire(savings_known=False)
        for debit, credit in pairs:
            if self._counts(debit) and not credit.in_budget:
                totals.add(self._transfers.own_kind(debit), self._transfers.own_kind(credit), debit.entry.amount)
        for side in filter(self._counts, singles):
            self._add_single(totals, side)
        return totals.wire(savings_known=self._savings_known)

    def _counts(self, side: Side) -> bool:
        """A transfer belongs to the month in which the money left. The credit's date counts if nothing else is known."""
        return self._start <= side.day <= self._end and not side.in_budget

    def _add_single(self, totals: _Totals, side: Side) -> None:
        """Count a payment whose other side isn't in the ledger."""
        own, other = self._transfers.own_kind(side), self._transfers.other_kind(side)
        if other is not None:
            totals.add(*((own, other) if side.leaves else (other, own)), side.entry.amount)
        elif side.set_aside and own in (CURRENT, UNCONFIRMED):
            # Only the accounts for daily use: interest and card repayments come from unknown accounts too.
            (totals.outgoing if side.leaves else totals.incoming).append(side.entry.amount)
