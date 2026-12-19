"""Pure overview of the money on the owner's selected accounts (#559).

One row per account: what is available, what is booked, the debt of a credit card, and the configured income
that came in for the current budget month or a later one. Money cannot be traced inside an account, so an
income is what came in, never what is left of it.

A credit card's booked balance is ignored, because banks put different things there. Its debt is the limit
minus what is available, so blocked purchases count before the bank books them. Amounts of different
currencies are never added up, and a total that lacks an account says so.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence

from . import analytics_core as core
from . import month_budget as month
from .config import BudgetConfigError
from .store import BudgetStoreError, parse_credit_limit

_ZERO = "0"
_TOTAL_KINDS = {"current": "current", "savings": "savings"}


def _balance(entries, balance_type, evaluation_date):
    """The only balance of this type as ``(amount, currency, reference_date)``; ``None`` if absent or ambiguous."""
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        raise month.MonthDataError()
    found = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise month.MonthDataError()
        if entry.get("balance_type") == balance_type:
            found.append(entry)
    if len(found) != 1:
        return None
    amount, reference_date = found[0].get("balance_amount"), found[0].get("reference_date")
    if not isinstance(amount, Mapping):
        raise month.MonthDataError()
    currency = amount.get("currency")
    if not isinstance(currency, str) or not month._CURRENCY_RE.fullmatch(currency):
        raise month.MonthDataError()
    try:
        value = core.canonical_money(amount.get("amount"))
    except core.AnalyticsError:
        raise month.MonthDataError() from None
    if reference_date is not None and month._valid_iso_date(reference_date) > evaluation_date:
        return None
    return month._check_aggregate(value), currency, reference_date


def _card(limit, available, currency):
    """``(limit, debt)`` of a credit card, or two ``None`` without a usable limit."""
    if limit is None or available is None:
        return None, None
    try:
        parsed = parse_credit_limit(limit)
    except BudgetStoreError:
        raise month.MonthDataError() from None
    if parsed["currency"] != currency:
        return None, None
    return parsed["amount"], month._max_money(month._sub_money(parsed["amount"], available), _ZERO)


def _account(row, *, evaluated_at, evaluation_date):
    stamp = row["fetched_at"]
    fetched_at = None if stamp is None else min(month._validate_timestamp(stamp), evaluated_at)
    available = _balance(row["balances"], "ITAV", evaluation_date)
    amount, currency, reference_date = available or (None, row["currency"], None)
    kind = row["kind"]
    booked = limit = debt = held = None
    if kind == "credit_card":
        limit, debt = _card(row["credit_limit"], amount, currency)
    else:
        found = _balance(row["balances"], "ITBD", evaluation_date)
        if found is not None and available is not None and found[1] == currency:
            booked = found[0]
            difference = month._sub_money(booked, amount)
            # An overdraft limit can make more available than is booked. That isn't a block.
            held = difference if core.compare_money(difference, _ZERO) >= 0 else None
    if available is None:
        status = "unavailable"
    elif month._is_card_balance_stale(fetched_at, reference_date, evaluation_date, evaluated_at):
        status = "stale"
    else:
        status = "available"
    return {"account_id": row["id"], "kind": kind, "bank_name": row["bank_name"], "product": row["product"],
            "masked_suffix": row["masked_suffix"], "currency": currency, "status": status, "available": amount,
            "booked": booked, "held": held, "credit_limit": limit, "debt": debt, "fetched_at": fetched_at}


def _incomes(transactions, *, settings, names, period, evaluation_date):
    """Configured income and rent by account, for the budget month ``period`` and later ones."""
    if settings is None:
        return {}
    rent = None if settings.pass_through is None else settings.pass_through.rent_category_id
    income = frozenset(settings.income_category_ids)
    grouped = defaultdict(list)
    for row in transactions:
        payload, effective = row["payload"], row["effective"]
        category, posted = effective["category_id"], core.effective_date(payload)
        if payload["credit_debit_indicator"] != "CRDT" or effective["kind"] != "income" or posted > evaluation_date:
            continue
        if category in income:
            budget_period = month._income_period_for_posting_date(posted, settings.income_window_start_day)
        elif rent is not None and category == rent:
            budget_period = posted[:7]  # Rent is set against the mortgage of its calendar month.
        else:
            continue
        if budget_period >= period:
            grouped[(row["account_id"], budget_period, category, payload["currency"])].append(payload["amount"])
    result = defaultdict(list)
    for (account_id, budget_period, category, currency), amounts in sorted(grouped.items()):
        result[account_id].append({
            "category_id": category, "name": names[category], "budget_period": budget_period,
            "source": "rent" if category == rent else "income", "currency": currency,
            "amount": month._sum_money_checked(amounts)})
    return result


def _later(row, period):
    """``(for_later, left_now)`` of a current account: income for later months, and what is available without it."""
    if row["kind"] != "current" or row["available"] is None:
        return None, None
    later = month._sum_money_checked([item["amount"] for item in row["incomes"] if item["source"] == "income"
                                      and item["budget_period"] > period and item["currency"] == row["currency"]])
    return later, month._sub_money(row["available"], later)


def _totals(accounts):
    """Sums by currency. ``after_cards`` needs every current account and card of that currency."""
    unknown_currency = any(row["currency"] is None for row in accounts)
    result = []
    for currency in sorted({row["currency"] for row in accounts if row["currency"] is not None}):
        sums, missing = {"current": [], "savings": [], "other": [], "card_debt": [], "for_later": []}, set()
        partial = unknown_currency
        for row in accounts:
            if row["currency"] != currency:
                continue
            card = row["kind"] == "credit_card"
            field, value = ("card_debt", row["debt"]) if card else (
                _TOTAL_KINDS.get(row["kind"], "other"), row["available"])
            if value is None:
                missing.add(field)
            else:
                sums[field].append(value)
                if row["for_later"] is not None:
                    sums["for_later"].append(row["for_later"])
            partial = partial or value is None or row["status"] != "available"
        total = {field: month._sum_money_checked(values) for field, values in sums.items()}
        complete = not unknown_currency and not missing & {"current", "card_debt"}
        after_cards = month._sub_money(total["current"], total["card_debt"]) if complete else None
        result.append({"currency": currency, "status": "partial" if partial else "available", **total,
                       "after_cards": after_cards,
                       "left_now": None if after_cards is None else month._sub_money(after_cards, total["for_later"])})
    return result


def evaluate_money(*, evaluated_at, accounts, transactions, categories, settings):
    """Accounts, totals and incomes at one moment, for the current budget month in Europe/Warsaw."""
    evaluated_at = month._validate_timestamp(evaluated_at)
    evaluation_date, period = month.warsaw_date(evaluated_at)
    names = {row["id"]: row["name"] for row in categories}
    if settings is not None:
        configured = set(settings.income_category_ids)
        if settings.pass_through is not None:
            configured.add(settings.pass_through.rent_category_id)
        if configured - names.keys():
            raise BudgetConfigError("Invalid monthly budget configuration")
    incomes = _incomes(transactions, settings=settings, names=names, period=period, evaluation_date=evaluation_date)
    rows = [{**_account(row, evaluated_at=evaluated_at, evaluation_date=evaluation_date),
             "incomes": incomes.get(row["id"], [])} for row in accounts]
    for row in rows:
        row["for_later"], row["left_now"] = _later(row, period)
    window = None
    if settings is not None:
        start, end = month._income_window(period, settings.income_window_start_day)
        window = {"start": start, "end": end, "start_day": settings.income_window_start_day}
    return {"evaluated_at": evaluated_at, "evaluation_date": evaluation_date, "period": period,
            "income_window": window, "accounts": rows, "totals": _totals(rows)}
