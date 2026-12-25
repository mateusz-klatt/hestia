"""Which payments are transfers between the owner's own accounts.

Used by the savings transfers of a month (#560) and by the money flow (#563), so that both say the same. The owner's
decisions come first, then unblocked pairs that agree on at least one side's named account or equal amounts on close
days, and at last rejected pairs that still agree on a named account.
A payment whose other side isn't in the ledger still counts if it names an account of the owner.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from . import analytics_core as core
from .month_budget import MonthBudgetSettings
from .transfer_match import MAX_DAYS, TransferCandidate, TransferEntry, match_transfers

# Holidays can keep the two sides of a transfer apart. An equal amount alone says less, so it gets MAX_DAYS.
_NAMED_DAYS = 7
# Both sides may be booked up to two weeks apart when a named account links them.
_LATE_DAYS = 14
CURRENT, SAVINGS, CARD, UNCONFIRMED = "current", "savings", "credit_card", "unknown"
_SET_ASIDE = frozenset({"transfer", "excluded"})
_BUDGET_KINDS = frozenset({"expense", "refund"})
_Key = tuple[str, str]


@dataclass(frozen=True, repr=False)
class Side:
    """One side of a possible transfer: a payment that left an account of the owner or reached it."""

    entry: TransferEntry
    day: str
    kind: str
    category_id: str | None
    in_budget: bool  # The budget counts it as spending, as income or against the mortgage.
    repays_card: bool

    @property
    def leaves(self) -> bool:
        return self.entry.direction == "DBIT"

    @property
    def set_aside(self) -> bool:
        """The owner, a rule or Hestia says that it is neither spending nor income."""
        return self.kind in _SET_ASIDE


class OwnTransfers:
    """The payments of one owner, and who is on their other side. An account that isn't in ``accounts`` is unknown."""

    def __init__(self, *, owner: str, settings: MonthBudgetSettings | None, accounts: Sequence[Mapping],
                 identities: Mapping[str, Sequence[Mapping]], transfers: Sequence[Mapping], start: str, end: str):
        self._owner = owner
        self._start, self._end = start, end
        self._income = set() if settings is None else set(settings.income_category_ids)
        if settings is not None and settings.pass_through is not None:
            self._income.add(settings.pass_through.rent_category_id)
        self.kinds = {row["id"]: UNCONFIRMED if row["kind_confirmed_at"] is None else row["kind"] for row in accounts}
        self._identities = {row["id"]: core.identity_pair_set(identities.get(row["id"], ())) for row in accounts}
        self._accepted, self._rejected = self._decisions(transfers)
        self._partners = self._accepted | {credit: debit for debit, credit in self._accepted.items()}
        self._sides: dict[_Key, Side] = {}
        self._needed: set[tuple[str, str]] = set()
        self._deferred: list[tuple[Mapping, str, str, str | None, str, str, bool]] = []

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

    def _build(self, row: Mapping, *, direction: str, kind: str, category_id: str | None, amount: str, day: str,
               in_budget: bool) -> Side:
        payload, metadata = row["payload"], row["metadata"] or {}
        named = metadata.get("creditor_accounts" if direction == "DBIT" else "debtor_accounts", ())
        entry = TransferEntry(self._owner, row["account_id"], row["entry_reference"], amount, payload["currency"],
                              direction, core.effective_date(payload), row["transfer_fp"],
                              tuple(core.identity_pair_set(named)))
        side = self._sides[entry.key] = Side(
            entry, day, kind, category_id, in_budget=in_budget,
            repays_card=core.is_bank_card_repayment(payload, metadata))
        return side

    def add(self, row: Mapping, *, direction: str, kind: str, category_id: str | None, amount: str,
            day: str) -> Side | None:
        """Note one booked payment, deferring out-of-period sides until matching knows which amounts matter."""
        in_budget = kind in _BUDGET_KINDS or (kind == "income" and category_id in self._income)
        if self._start <= day <= self._end:
            side = self._build(row, direction=direction, kind=kind, category_id=category_id, amount=amount, day=day,
                               in_budget=in_budget)
            if not in_budget:
                self._needed.add((side.entry.currency, amount))
            return side
        self._deferred.append((row, direction, kind, category_id, amount, day, in_budget))
        return None

    def _build_needed(self) -> None:
        if self._needed:
            for row, direction, kind, category_id, amount, day, in_budget in self._deferred:
                if (row["payload"]["currency"], amount) in self._needed:
                    self._build(row, direction=direction, kind=kind, category_id=category_id, amount=amount, day=day,
                                in_budget=in_budget)
        self._deferred.clear()

    def own_kind(self, side: Side) -> str:
        return self.kinds[side.entry.account_id]

    def match(self) -> tuple[list[tuple[Side, Side]], list[Side]]:
        """The transfers with both sides in the ledger, and the sides that stay alone. Every payment is used once.

        A transfer that the budget counts on one side is found as well, so that its other side isn't listed alone.
        Raises ``TransferMatchLimitError`` if too many equal payments can't be told apart, and ``TransferInputError``
        if a payment names more accounts than can be compared.
        """
        self._build_needed()
        pairs, singles = self._join(self._accepted.items(), self._sides.values())
        unblocked = self._candidates(singles, max_days=_LATE_DAYS, blocked_pairs=frozenset(self._rejected))
        found, singles = self._join(self._best_first(filter(self._is_likely, unblocked)), singles)
        # Each of these would count as a transfer of its own, so a rejected pair that agrees on an account would count twice.
        named_keys = {(side.entry.currency, side.entry.amount) for side in singles if self.other_accounts(side)}
        late = self._candidates(
            [side for side in singles if (side.entry.currency, side.entry.amount) in named_keys],
            max_days=_LATE_DAYS,
        )
        named, singles = self._join(self._best_first(filter(self._is_named_pair, late)), singles)
        return [*pairs, *found, *named], singles

    def _relevant_entries(self, sides: Sequence[Side]) -> list[TransferEntry]:
        """Keep entries in time-connected runs (gaps <= _LATE_DAYS) that touch an unbudgeted row in ``_start.._end``."""
        groups: dict[tuple[str, str], list[tuple[int, Side]]] = {}
        for side in sides:
            key = side.entry.currency, side.entry.amount
            groups.setdefault(key, []).append((date.fromisoformat(side.entry.date).toordinal(), side))
        entries: list[TransferEntry] = []
        for items in groups.values():
            items.sort(key=lambda item: item[0])
            run: list[Side] = []
            needed = False
            prev_day: int | None = None
            for ordinal, side in items:
                if prev_day is not None and ordinal - prev_day > _LATE_DAYS:
                    if needed:
                        entries.extend(item.entry for item in run)
                    run, needed = [], False
                run.append(side)
                needed = needed or (not side.in_budget and self._start <= side.day <= self._end)
                prev_day = ordinal
            if needed:
                entries.extend(item.entry for item in run)
        return entries

    def _candidates(self, sides: Sequence[Side], **options) -> Sequence[TransferCandidate]:
        """The possible pairs of these payments, scoped to components touching the target period."""
        entries = self._relevant_entries(sides)
        accounts = {entry.account_id: tuple(self._identities[entry.account_id]) for entry in entries}
        return match_transfers(self._owner, entries, accounts, reserved_entries=frozenset(self._partners), **options)

    @staticmethod
    def _join(keys: Iterable[tuple[_Key, _Key]], sides: Iterable[Side]) -> tuple[list[tuple[Side, Side]], list[Side]]:
        """The pairs among ``sides``, the first ones first, and the sides that are left."""
        free, pairs = {side.entry.key: side for side in sides}, []
        for debit, credit in keys:
            if debit in free and credit in free:
                pairs.append((free.pop(debit), free.pop(credit)))
        return pairs, list(free.values())

    def _best_first(self, candidates: Iterable[TransferCandidate]) -> list[tuple[_Key, _Key]]:
        return [self._keys(candidate) for candidate in sorted(candidates, key=self._rank)]

    @staticmethod
    def _keys(candidate) -> tuple[_Key, _Key]:
        return candidate.debit_key, candidate.credit_key

    @staticmethod
    def _is_named(candidate) -> bool:
        return candidate.source == "account_identity"

    def _is_likely(self, candidate) -> bool:
        """Accept compatible named pairs or unbudgeted equal-amount pairs within three days."""
        if self._is_named(candidate):
            return self._is_named_pair(candidate)
        return candidate.date_distance <= MAX_DAYS and not self._is_in_budget(candidate)

    def _is_mutual(self, debit: Side, credit: Side) -> bool:
        return (credit.entry.account_id in self.other_accounts(debit)
                and debit.entry.account_id in self.other_accounts(credit))

    def _is_named_pair(self, candidate) -> bool:
        """At least one side names the other's account (neither names another), and arrival isn't long before exit."""
        debit, credit = (self._sides[key] for key in self._keys(candidate))
        debit_targets, credit_targets = self.other_accounts(debit), self.other_accounts(credit)
        return (self._is_named(candidate)
                and (not debit_targets or credit.entry.account_id in debit_targets)
                and (not credit_targets or debit.entry.account_id in credit_targets)
                and (candidate.date_distance <= _NAMED_DAYS
                     or (debit.entry.date < credit.entry.date
                         and (not self._is_in_budget(candidate) or self._is_mutual(debit, credit)))))

    def _is_in_budget(self, candidate) -> bool:
        return any(self._sides[key].in_budget for key in self._keys(candidate))

    def _rank(self, candidate) -> tuple[bool, bool, bool, bool, int, bool]:
        debit, credit = (self._sides[key] for key in self._keys(candidate))
        backward = debit.entry.date > credit.entry.date
        return (not self._is_named(candidate), self._is_in_budget(candidate), not self._is_mutual(debit, credit),
                backward and candidate.date_distance > MAX_DAYS, candidate.date_distance, backward)

    def other_accounts(self, side: Side) -> list[str]:
        """The account that the owner paired the payment with, or else their accounts that it names."""
        partner = self._partners.get(side.entry.key)
        if partner is not None:
            return [partner[0]] if partner[0] in self.kinds else []
        return [account_id for account_id, identities in self._identities.items()
                if account_id != side.entry.account_id and not identities.isdisjoint(side.entry.counterparty_accounts)]

    def other_kind(self, side: Side) -> str | None:
        """The kind of the owner's account on the other side, or ``None`` if the account isn't known."""
        kinds = {self.kinds[account_id] for account_id in self.other_accounts(side)}
        if len(kinds) > 1:
            return UNCONFIRMED
        return next(iter(kinds), CARD if side.repays_card else None)
