"""One balance per account, day, type and currency (#627).

A bank tells only the balance of now, and each read replaces the one before in ``budget_accounts.balances_json``. So the
last balance of every day is kept here as well: a day that isn't stored can't be fetched later. The rows are as private
as the account and go with it.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from ..db import BudgetBalanceDay

_WARSAW = ZoneInfo("Europe/Warsaw")


def _key(balance: Mapping) -> tuple[str, str]:
    return balance["balance_type"], balance["balance_amount"]["currency"]


def record_day(session, account_id: str, balances: Sequence[Mapping], fetched_at: float) -> None:
    """Keep the normalized ``balances`` of one read: the last clear value of the day in Warsaw, by type and currency.

    Two balances of the same type and currency are left out, because nothing says which one is right. For the same
    reason the account overview shows no amount then. What an earlier read on that day said stays, with its own time.
    """
    day = datetime.fromtimestamp(fetched_at, _WARSAW).date().isoformat()
    seen = Counter(map(_key, balances))
    for balance in balances:
        if seen[_key(balance)] == 1:
            balance_type, currency = _key(balance)
            session.merge(BudgetBalanceDay(
                account_id=account_id, day=day, balance_type=balance_type, currency=currency,
                amount=balance["balance_amount"]["amount"], reference_date=balance.get("reference_date"),
                fetched_at=fetched_at))
