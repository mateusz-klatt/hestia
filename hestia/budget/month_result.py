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
from dataclasses import dataclass
from datetime import date, timedelta

from . import analytics_core as core
from . import month_budget as month
from .transfer_match import (MAX_DAYS, TransferEntry, TransferInputError, TransferMatchLimitError,
                             match_transfers)

# Banks book card purchases up to 4 days later. A week also covers public holidays.
BOOKING_DAYS = 7
# Holidays can also keep the two sides of a transfer apart. An equal amount alone says less, so it gets MAX_DAYS.
_NAMED_DAYS = 7
# The other side of a transfer, or its booking, can be in the month before or after.
_MARGIN = timedelta(days=14)
_ZERO = "0"
_CURRENT, _SAVINGS, _CARD, _UNCONFIRMED = "current", "savings", "credit_card", "unknown"
_SET_ASIDE = frozenset({"transfer", "excluded"})
_Key = tuple[str, str]


def ended_period(period: str | None, current_month: str) -> str:
    """The month whose result a response shows: a past month its own, the current month the one before it."""
    return month._shift_period(current_month, -1) if period in (None, current_month) else period


@dataclass(frozen=True, repr=False)
class _Side:
    """One side of a possible transfer: a payment that left an account of the owner or reached it."""

    entry: TransferEntry
    day: str
    in_budget: bool
    set_aside: bool  # The owner, a rule or Hestia says that it is neither spending nor income.
    repays_card: bool

    @property
    def leaves(self) -> bool:
        return self.entry.direction == "DBIT"


class _Totals:
    """What moved to and from savings, and what may have."""

    def __init__(self):
        self.to_savings: list[str] = []
        self.from_savings: list[str] = []
        self.outgoing: list[str] = []
        self.incoming: list[str] = []

    def add(self, source: str, target: str, amount: str) -> None:
        """Count a transfer between two accounts of the owner. One without a confirmed kind may be a savings account."""
        known = _UNCONFIRMED not in (source, target)
        if source != _SAVINGS and target in (_SAVINGS, _UNCONFIRMED):
            (self.to_savings if known else self.outgoing).append(amount)
        if target != _SAVINGS and source in (_SAVINGS, _UNCONFIRMED):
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
        self._owner = owner
        self._currency = currency
        self._start, self._end = core.parse_period(period or current_month)
        self._since = (date.fromisoformat(self._start) - _MARGIN).isoformat()
        self._until = (date.fromisoformat(self._end) + _MARGIN).isoformat()
        self._income = set() if settings is None else set(settings.income_category_ids)
        if settings is not None and settings.pass_through is not None:
            self._income.add(settings.pass_through.rent_category_id)
        self._kinds = {row["id"]: _UNCONFIRMED if row["kind_confirmed_at"] is None else row["kind"] for row in accounts}
        self._identities = {row["id"]: core.identity_pair_set(identities.get(row["id"], ())) for row in accounts}
        self._savings_known = savings_known
        self._settled = settled
        self._accepted, self._rejected = self._decisions(transfers)
        self._partners = self._accepted | {credit: debit for debit, credit in self._accepted.items()}
        self._sides: dict[_Key, _Side] = {}

    @staticmethod
    def _decisions(transfers) -> tuple[dict[_Key, _Key], set[tuple[_Key, _Key]]]:
        """The pairs that the owner accepted and rejected. A pair stays accepted if one account isn't selected."""
        accepted, rejected = {}, set()
        for view in transfers:
            debit, credit = ((view[side]["account_id"], view[side]["entry_reference"]) for side in ("debit", "credit"))
            if view["status"] in ("accepted", "boundary"):
                accepted[debit] = credit
            elif view["status"] in ("rejected", "undone"):
                rejected.add((debit, credit))
        return accepted, rejected

    def observe(self, row: Mapping, *, direction: str, kind: str, category_id: str | None, amount: str,
                report_date: str) -> None:
        """Note one booked row, with the kind, category and date the month evaluation uses for it."""
        if not self._since <= report_date <= self._until or core.compare_money(amount, _ZERO) == 0:
            return
        payload, metadata = row["payload"], row["metadata"] or {}
        named = metadata.get("creditor_accounts" if direction == "DBIT" else "debtor_accounts", ())
        entry = TransferEntry(self._owner, row["account_id"], row["entry_reference"], amount, self._currency, direction,
                              core.effective_date(payload), row["transfer_fp"], tuple(core.identity_pair_set(named)))
        self._sides[entry.key] = _Side(
            entry, report_date,
            in_budget=kind in ("expense", "refund") or (kind == "income" and category_id in self._income),
            set_aside=kind in _SET_ASIDE, repays_card=core.is_bank_card_repayment(payload, metadata))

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
            return self._kinds[account_id] in (_CURRENT, _CARD, _UNCONFIRMED)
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
            pairs, singles = self._match()
        except (TransferMatchLimitError, TransferInputError):
            # Too many equal payments to tell them apart, or a payment that names more accounts than can be compared.
            return totals.wire(savings_known=False)
        for debit, credit in pairs:
            if self._counts(debit) and not credit.in_budget:
                totals.add(self._kind(debit), self._kind(credit), debit.entry.amount)
        for side in filter(self._counts, singles):
            self._add_single(totals, side)
        return totals.wire(savings_known=self._savings_known)

    def _counts(self, side: _Side) -> bool:
        """A transfer belongs to the month in which the money left. The credit's date counts if nothing else is known."""
        return self._start <= side.day <= self._end and not side.in_budget

    def _kind(self, side: _Side) -> str:
        return self._kinds[side.entry.account_id]

    def _match(self) -> tuple[list[tuple[_Side, _Side]], list[_Side]]:
        """The transfers with both sides in the ledger, and the sides that stay alone. Every payment is used once.

        The owner's decisions come first, then the pairs in which one side names the other's account, then equal amounts.
        A transfer that the budget counts on one side is found as well, so that its other side isn't listed.
        """
        amounts = {side.entry.amount for side in self._sides.values() if not side.in_budget}
        entries = [side.entry for side in self._sides.values() if side.entry.amount in amounts]
        candidates = match_transfers(
            self._owner, entries, {entry.account_id: tuple(self._identities[entry.account_id]) for entry in entries},
            blocked_pairs=frozenset(self._rejected), reserved_entries=frozenset(self._partners), max_days=_NAMED_DAYS)
        pairs, used = [], set()
        for keys in (*self._accepted.items(), *map(self._keys, sorted(filter(self._is_likely, candidates), key=self._rank))):
            if used.isdisjoint(keys) and all(key in self._sides for key in keys):
                pairs.append(tuple(self._sides[key] for key in keys))
                used.update(keys)
        return pairs, [side for key, side in self._sides.items() if key not in used]

    @staticmethod
    def _keys(candidate) -> tuple[_Key, _Key]:
        return candidate.debit_key, candidate.credit_key

    @staticmethod
    def _is_named(candidate) -> bool:
        return candidate.source == "account_identity"

    def _is_likely(self, candidate) -> bool:
        return self._is_named(candidate) or candidate.date_distance <= MAX_DAYS

    def _rank(self, candidate) -> tuple[bool, bool, int]:
        return (not self._is_named(candidate), any(self._sides[key].in_budget for key in self._keys(candidate)),
                candidate.date_distance)

    def _add_single(self, totals: _Totals, side: _Side) -> None:
        """Count a payment whose other side isn't in the ledger."""
        own, other = self._kind(side), self._other_kind(side)
        if other is not None:
            totals.add(*((own, other) if side.leaves else (other, own)), side.entry.amount)
        elif side.set_aside and own in (_CURRENT, _UNCONFIRMED):
            # Only the accounts for daily use: interest and card repayments come from unknown accounts too.
            (totals.outgoing if side.leaves else totals.incoming).append(side.entry.amount)

    def _other_kind(self, side: _Side) -> str | None:
        """The kind of the owner's account on the other side, or ``None`` if the account isn't known."""
        kinds = {self._kinds[account_id] for account_id in self._other_accounts(side)}
        if len(kinds) > 1:
            return _UNCONFIRMED
        return next(iter(kinds), _CARD if side.repays_card else None)

    def _other_accounts(self, side: _Side) -> list[str]:
        """The account that the owner paired the payment with, or else their accounts that it names."""
        partner = self._partners.get(side.entry.key)
        if partner is not None:
            return [partner[0]] if partner[0] in self._kinds else []
        return [account_id for account_id, identities in self._identities.items()
                if account_id != side.entry.account_id and not identities.isdisjoint(side.entry.counterparty_accounts)]
