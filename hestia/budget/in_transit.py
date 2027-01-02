"""Transfers that left one of the owner's accounts and haven't reached the other one yet (#758).

Each bank is read at its own time, and a transfer between two banks can take a few days. Until the second bank shows
it, the money is on neither account, so the money overview would report too little.

A payment is on the way if it names exactly one other open account of the owner and no payment there matches it. What
the budget thinks of the payment doesn't matter: a rule may leave it out, or nobody has said anything about it yet.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta

from . import analytics_core as core
from .own_transfers import OwnTransfers
from .transfer_match import TransferInputError, TransferMatchLimitError

# A weekend and a holiday can keep a transfer away for this long. An older one isn't counted any more.
COUNTED_DAYS = 5
# After this many days a transfer without its other side isn't listed any more.
LISTED_DAYS = 14
_ZERO = "0"


def _one_reading(account: Mapping, day: str) -> bool:
    """The balance and the payments since ``day`` come from one refresh, so neither knows more than the other."""
    coverage = account.get("ledger_coverage")
    return (coverage is not None and coverage["balances_at"] == coverage["transactions_at"]
            and coverage["balances_at"] == account["fetched_at"]
            and coverage["transactions_at"] == account["transactions_fetched_at"] and coverage["date_from"] <= day)


def _countable(sender: Mapping, receiver: Mapping, day: str, today: str) -> bool:
    """Whether the money has certainly left the balance of ``sender`` and isn't in the one of ``receiver`` yet."""
    # A quarantined payment of the receiver could be this one.
    return (day >= _days_before(today, COUNTED_DAYS) and _one_reading(sender, day) and _one_reading(receiver, day)
            and not receiver.get("unresolved"))


def _days_before(today: str, days: int) -> str:
    return (date.fromisoformat(today) - timedelta(days=days)).isoformat()


def _money_key(payload: Mapping) -> tuple[str, str]:
    return payload["currency"], core.canonical_money(payload["amount"])


def _named_own_account(row: Mapping, owned: Mapping[str, frozenset]) -> bool:
    named = core.identity_pair_set((row.get("metadata") or {}).get("creditor_accounts", ()))
    return any(account_id != row["account_id"] and not named.isdisjoint(pairs) for account_id, pairs in owned.items())


def find(*, owner: str, today: str, accounts: Sequence[Mapping], known_accounts: Sequence[Mapping],
         identities: Mapping[str, Sequence[Mapping]], transfers: Sequence[Mapping],
         transactions: Sequence[Mapping]) -> list[dict]:
    """The transfers without their second side, the oldest first.

    ``accounts`` are the open selected accounts as the money overview reads them, ``known_accounts`` all accounts of
    the owner, and ``transactions`` every booked payment. ``countable`` says that adding the amount to the balances
    can't count it twice.
    """
    start = _days_before(today, LISTED_DAYS)
    selected = {row["id"]: row for row in accounts}
    owned = {row["id"]: frozenset(core.identity_pair_set(identities.get(row["id"], ()))) for row in known_accounts}
    sent = {}
    for row in transactions:
        payload = row["payload"]
        if (payload["credit_debit_indicator"] == "DBIT" and row["account_id"] in selected
                and start <= core.effective_date(payload) <= today and _named_own_account(row, owned)):
            key = _money_key(payload)
            if key[1] != _ZERO:
                sent[row["account_id"], row["entry_reference"]] = key
    if not sent:
        return []
    matcher = OwnTransfers(owner=owner, settings=None, accounts=known_accounts, identities=identities,
                           transfers=transfers, start=start, end=today)
    wanted = set(sent.values())
    for row in transactions:
        payload = row["payload"]
        key = _money_key(payload)
        if key in wanted:
            # Only the movement of the money counts here, so the budget's own kind of the payment is left out.
            matcher.add(row, direction=payload["credit_debit_indicator"], kind="transfer", category_id=None,
                        amount=key[1], day=core.effective_date(payload))
    try:
        _, alone = matcher.match()
    except (TransferMatchLimitError, TransferInputError):
        return []  # Nobody can say which payments belong together.
    result = []
    for side in alone:
        if side.entry.key not in sent:
            continue
        receivers = matcher.other_accounts(side)
        if len(receivers) != 1 or receivers[0] not in selected:
            continue
        sender, receiver = side.entry.account_id, receivers[0]
        result.append({"from_account_id": sender, "to_account_id": receiver, "currency": side.entry.currency,
                       "amount": side.entry.amount, "date": side.day, "entry_reference": side.entry.entry_reference,
                       "countable": _countable(selected[sender], selected[receiver], side.day, today)})
    result.sort(key=lambda item: (item["date"], item["from_account_id"], item["to_account_id"], item["amount"]))
    return result
