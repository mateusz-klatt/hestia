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
from .account_holder import JOINT, parse_holder
from .config import BudgetConfigError
from .store import BudgetStoreError, parse_credit_limit, parse_ledger_coverage

_ZERO = "0"
_TRANSIT_FIELDS = ("from_account_id", "to_account_id", "currency", "amount", "date")
_TOTAL_KINDS = {"current": "current", "savings": "savings"}
_SPENDING_KINDS = {"current", "credit_card"}


def _balances(entries):
    """Validated balances grouped by ``balance_type`` and ``currency``, plus all observed currencies."""
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        raise month.MonthDataError()
    grouped = defaultdict(lambda: defaultdict(list))
    currencies = set()
    for entry in entries:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("balance_type"), str):
            raise month.MonthDataError()
        amount, reference_date = entry.get("balance_amount"), entry.get("reference_date")
        if not isinstance(amount, Mapping):
            raise month.MonthDataError()
        currency = amount.get("currency")
        if not isinstance(currency, str) or not month._CURRENCY_RE.fullmatch(currency):
            raise month.MonthDataError()
        try:
            value = core.canonical_money(amount.get("amount"))
        except core.AnalyticsError:
            raise month.MonthDataError() from None
        if reference_date is not None:
            month._valid_iso_date(reference_date)
        checked = month._check_aggregate(value)
        grouped[entry["balance_type"]][currency].append((checked, currency, reference_date))
        currencies.add(currency)
    return grouped, currencies


def _select_balance(by_currency, evaluation_date, *, prefer_currency=None):
    """The only usable balance for ``prefer_currency`` (or the sole currency), else ``None``."""
    if prefer_currency is not None and prefer_currency in by_currency:
        found = by_currency[prefer_currency]
    elif len(by_currency) == 1:
        found, = by_currency.values()
    else:
        return None
    if len(found) != 1:
        return None
    value, currency, reference_date = found[0]
    if reference_date is not None and reference_date > evaluation_date:
        return None
    return value, currency, reference_date


def _parse_limit(limit):
    if limit is None:
        return None
    try:
        return parse_credit_limit(limit)
    except BudgetStoreError:
        raise month.MonthDataError() from None


def _parse_coverage(coverage):
    if coverage is None:
        return None
    try:
        return parse_ledger_coverage(coverage)
    except BudgetStoreError:
        raise month.MonthDataError() from None


def _covers_balance(coverage, *, raw_fetched_at, raw_tx_fetched_at, fetched_at, transactions_fetched_at,
                    reference_date, latest_later_income_date, unresolved_blocking, later_window_start, evaluated_at):
    if later_window_start is None and latest_later_income_date is None:
        return True
    if (unresolved_blocking or coverage is None or fetched_at is None or transactions_fetched_at is None
            or coverage["balances_at"] != raw_fetched_at or coverage["transactions_at"] != raw_tx_fetched_at
            or coverage["balances_at"] != coverage["transactions_at"]
            or (evaluated_at - transactions_fetched_at) >= month.STALE_AFTER["transactions"]):
        return False
    balance_date = month.warsaw_date(fetched_at)[0]
    cutoff_date = balance_date if reference_date is None else reference_date
    if latest_later_income_date is not None and latest_later_income_date > cutoff_date:
        return False
    if later_window_start is None:
        return True  # Only income that the owner moved is for later. The ledger can't lack any of it.
    if reference_date is not None and reference_date > balance_date:
        balance_date = reference_date
    return coverage["date_from"] <= later_window_start and coverage["date_to"] >= balance_date


def _has_unresolved_later_credit(entries, *, later_window_start, evaluation_date, account_currency):
    if entries is None:
        return False
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        raise month.MonthDataError()
    blocking = False
    for payload in entries:
        if not isinstance(payload, Mapping) or payload.get("credit_debit_indicator") not in ("CRDT", "DBIT"):
            raise month.MonthDataError()
        try:
            posted = core.effective_date(payload)
        except core.AnalyticsError:
            raise month.MonthDataError() from None
        tx_currency = payload.get("currency")
        relevant_currency = (
            account_currency is None
            or not isinstance(tx_currency, str)
            or not month._CURRENCY_RE.fullmatch(tx_currency)
            or tx_currency == account_currency
        )
        if payload["credit_debit_indicator"] == "CRDT" and later_window_start is not None and relevant_currency:
            if posted is None or later_window_start <= posted <= evaluation_date:
                blocking = True
    return blocking


def _card(parsed_limit, available, currency):
    """``(limit, debt)`` of a credit card, or two ``None`` without a usable limit."""
    if parsed_limit is None or available is None or parsed_limit["currency"] != currency:
        return None, None
    return parsed_limit["amount"], month._max_money(month._sub_money(parsed_limit["amount"], available), _ZERO)


def _account(row, *, evaluated_at, evaluation_date, later_window_start, latest_later_by_currency):
    stamp = row["fetched_at"]
    raw_fetched_at = None if stamp is None else month._validate_timestamp(stamp)
    fetched_at = None if raw_fetched_at is None else min(raw_fetched_at, evaluated_at)
    tx_stamp = row.get("transactions_fetched_at")
    raw_tx_fetched_at = None if tx_stamp is None else month._validate_timestamp(tx_stamp)
    transactions_fetched_at = None if raw_tx_fetched_at is None else min(raw_tx_fetched_at, evaluated_at)
    coverage = _parse_coverage(row.get("ledger_coverage"))
    stored_currency = row["currency"]
    if stored_currency is not None and (
            not isinstance(stored_currency, str) or not month._CURRENCY_RE.fullmatch(stored_currency)):
        raise month.MonthDataError()
    grouped, observed_currencies = _balances(row["balances"])
    kind = row["kind"]
    parsed_limit = _parse_limit(row["credit_limit"]) if kind == "credit_card" else None
    prefer_currency = None if parsed_limit is None else parsed_limit["currency"]
    itav = grouped.get("ITAV", {})
    available = _select_balance(itav, evaluation_date, prefer_currency=prefer_currency)
    amount, currency, reference_date = available or (None, None, None)
    booked = limit = debt = held = None
    itbd = {} if kind == "credit_card" else grouped.get("ITBD", {})
    if kind == "credit_card":
        limit, debt = _card(parsed_limit, amount, currency)
    else:
        found = _select_balance(itbd, evaluation_date, prefer_currency=currency)
        if found is not None and (currency is None or found[1] == currency):
            booked = found[0]
            currency = currency or found[1]
            if available is not None:
                difference = month._sub_money(booked, amount)
                # An overdraft limit can make more available than is booked. That isn't a block.
                held = difference if core.compare_money(difference, _ZERO) >= 0 else None
    if currency is None:
        currency = stored_currency or prefer_currency or (
            next(iter(observed_currencies)) if len(observed_currencies) == 1 else None)
    unresolved_blocking = _has_unresolved_later_credit(
        row.get("unresolved"), later_window_start=later_window_start, evaluation_date=evaluation_date,
        account_currency=currency)
    latest_later_income_date = None if currency is None else latest_later_by_currency.get(currency)
    if available is None:
        status = "unavailable"
    elif month._is_card_balance_stale(fetched_at, reference_date, evaluation_date, evaluated_at):
        status = "stale"
    else:
        status = "available"
    raw_holder = row.get("holder")
    if raw_holder is None:
        holder = None
    else:
        holder = parse_holder(raw_holder)
        if holder is None or holder != raw_holder:
            raise month.MonthDataError()
    affected = set(itav) | set(itbd)
    if currency is not None:
        affected.add(currency)
    if prefer_currency is not None:
        affected.add(prefer_currency)
    ledger_ready = _covers_balance(
        coverage, raw_fetched_at=raw_fetched_at, raw_tx_fetched_at=raw_tx_fetched_at,
        fetched_at=fetched_at, transactions_fetched_at=transactions_fetched_at,
        reference_date=reference_date, latest_later_income_date=latest_later_income_date,
        unresolved_blocking=unresolved_blocking, later_window_start=later_window_start, evaluated_at=evaluated_at,
    )
    return ({"account_id": row["id"], "kind": kind, "bank_name": row["bank_name"], "product": row["product"],
             "masked_suffix": row["masked_suffix"], "currency": currency, "status": status, "available": amount,
             "holder": holder, "booked": booked, "held": held, "credit_limit": limit, "debt": debt,
             "fetched_at": fetched_at},
            affected, ledger_ready)


def _incomes(transactions, *, settings, names, period, evaluation_date):
    """Configured income and rent by account, plus the latest posting date of later-month income per account."""
    if settings is None:
        return {}, {}
    rent = None if settings.pass_through is None else settings.pass_through.rent_category_id
    income = frozenset(settings.income_category_ids)
    grouped = defaultdict(list)
    latest_later = defaultdict(dict)
    for row in transactions:
        payload, effective = row["payload"], row["effective"]
        try:
            posted = core.effective_date(payload)
            value = month._check_aggregate(core.canonical_money(payload.get("amount")))
        except core.AnalyticsError:
            raise month.MonthDataError() from None
        currency = payload.get("currency")
        if posted is None or not isinstance(currency, str) or not month._CURRENCY_RE.fullmatch(currency):
            raise month.MonthDataError()
        category = effective["category_id"]
        if payload["credit_debit_indicator"] != "CRDT" or effective["kind"] != "income" or posted > evaluation_date:
            continue
        if category in income:
            budget_period = month.income_period(row, posted, settings.income_window_start_day)
            if budget_period > period:
                by_currency = latest_later[row["account_id"]]
                prev = by_currency.get(currency)
                if prev is None or posted > prev:
                    by_currency[currency] = posted
        elif rent is not None and category == rent:
            budget_period = posted[:7]  # Rent is set against the mortgage of its calendar month.
        else:
            continue
        if budget_period >= period:
            grouped[(row["account_id"], budget_period, category, currency)].append(value)
    result = defaultdict(list)
    for (account_id, budget_period, category, currency), amounts in sorted(grouped.items()):
        result[account_id].append({
            "category_id": category, "name": names[category], "budget_period": budget_period,
            "source": "rent" if category == rent else "income", "currency": currency,
            "amount": month._sum_money_checked(amounts)})
    return result, latest_later


def _later(row, period, *, ledger_ready):
    """``(for_later, left_now)`` of a current account: income for later months, and what is available without it."""
    if row["kind"] != "current" or row["available"] is None or not ledger_ready:
        return None, None
    later = month._sum_money_checked([item["amount"] for item in row["incomes"] if item["source"] == "income"
                                      and item["budget_period"] > period and item["currency"] == row["currency"]])
    return later, month._sub_money(row["available"], later)


def _in_transit(items, accounts):
    """The transfers on the way with ``counted``: whether they belong to what is left on the current accounts."""
    rows = {row["account_id"]: row for row in accounts}
    result = []
    for item in items:
        receiver = rows[item["to_account_id"]]
        result.append({
            **{field: item[field] for field in _TRANSIT_FIELDS},
            # Money for savings is put aside, and a repayment may already show in what a card has available.
            "counted": (item["countable"] and receiver["kind"] == "current" and receiver["available"] is not None
                        and receiver["currency"] == item["currency"] and not _may_contain(receiver, item["amount"]))})
    return result


def _may_contain(row, amount):
    """More is available than is booked, so the bank may have announced ``amount`` before booking it."""
    return row["booked"] is not None and core.compare_money(
        month._sub_money(row["available"], row["booked"]), amount) >= 0


def _totals(accounts, affected, in_transit):
    """Sums by currency. ``after_cards`` needs every current account and card of that currency."""
    unknown_currency = any(not affected[row["account_id"]] for row in accounts)
    unknown_spending = any(not affected[row["account_id"]] and row["kind"] in _SPENDING_KINDS for row in accounts)
    currencies = sorted({currency for values in affected.values() for currency in values})
    own = {row["account_id"] for row in accounts}
    result = []
    for currency in currencies:
        sums, missing = {"current": [], "savings": [], "other": [], "card_debt": [], "for_later": []}, set()
        partial = unknown_currency
        for row in accounts:
            if currency not in affected[row["account_id"]]:
                continue
            card = row["kind"] == "credit_card"
            field, value = ("card_debt", row["debt"]) if card else (
                _TOTAL_KINDS.get(row["kind"], "other"), row["available"])
            if row["currency"] != currency or value is None:
                missing.add(field)
                partial = True
            else:
                sums[field].append(value)
                if row["for_later"] is not None:
                    sums["for_later"].append(row["for_later"])
                elif row["kind"] == "current":
                    missing.add("for_later")
                    partial = True
                partial = partial or row["status"] != "available"
        total = {field: month._sum_money_checked(values) for field, values in sums.items()}
        complete = not unknown_spending and not missing & {"current", "card_debt"}
        # The money belongs to the account that it is going to.
        coming = month._sum_money_checked([item["amount"] for item in in_transit if item["counted"]
                                           and item["currency"] == currency and item["to_account_id"] in own])
        after_cards = (month._sub_money(month._add_money(total["current"], coming), total["card_debt"])
                       if complete else None)
        left_now = (None if after_cards is None or "for_later" in missing
                    else month._sub_money(after_cards, total["for_later"]))
        result.append({"currency": currency, "status": "partial" if partial else "available", **total,
                       "in_transit": coming,
                       "after_cards": after_cards, "left_now": left_now})
    return result


def holder_key(holder):
    """What makes two holders the same, in the order they are shown: joint, people by name, accounts without one."""
    if holder is None:
        return 2, ""
    return (0, "") if holder["kind"] == JOINT else (1, holder["name"].casefold())


def _by_holder(accounts, affected, in_transit):
    """The same totals for each holder, in the order of ``holder_key``."""
    if not any(row["holder"] is not None for row in accounts):
        return []
    groups = defaultdict(list)
    for row in accounts:
        groups[holder_key(row["holder"])].append(row)
    return [
        {"holder": rows[0]["holder"],
         "totals": _totals(rows, {row["account_id"]: affected[row["account_id"]] for row in rows}, in_transit)}
        for _, rows in sorted(groups.items())
    ]


def evaluate_money(*, evaluated_at, accounts, transactions, categories, settings, in_transit=()):
    """Accounts, totals and incomes at one moment, for the current budget month in Europe/Warsaw.

    ``in_transit`` are the transfers between these accounts that ``in_transit.find`` has found.
    """
    evaluated_at = month._validate_timestamp(evaluated_at)
    evaluation_date, period = month.warsaw_date(evaluated_at)
    names = {row["id"]: row["name"] for row in categories}
    if settings is not None:
        configured = set(settings.income_category_ids)
        if settings.pass_through is not None:
            configured.add(settings.pass_through.rent_category_id)
        if configured - names.keys():
            raise BudgetConfigError("Invalid monthly budget configuration")
    incomes, latest_later = _incomes(
        transactions, settings=settings, names=names, period=period, evaluation_date=evaluation_date)
    later_window_start = (
        f"{period}-{settings.income_window_start_day:02d}"
        if (settings is not None
            and bool(settings.income_category_ids)
            and month._income_period_for_posting_date(evaluation_date, settings.income_window_start_day) > period)
        else None
    )
    rows = []
    affected = {}
    for item in accounts:
        evaluated, currencies, ledger_ready = _account(
            item, evaluated_at=evaluated_at, evaluation_date=evaluation_date, later_window_start=later_window_start,
            latest_later_by_currency=latest_later.get(item["id"], {}))
        row = {**evaluated, "incomes": incomes.get(item["id"], [])}
        row["for_later"], row["left_now"] = _later(row, period, ledger_ready=ledger_ready)
        rows.append(row)
        affected[row["account_id"]] = currencies
    transit = _in_transit(in_transit, rows)
    window = None
    if settings is not None:
        start, end = month._income_window(period, settings.income_window_start_day)
        window = {"start": start, "end": end, "start_day": settings.income_window_start_day}
    return {"evaluated_at": evaluated_at, "evaluation_date": evaluation_date, "period": period,
            "income_window": window, "accounts": rows, "totals": _totals(rows, affected, transit),
            "holders": _by_holder(rows, affected, transit), "in_transit": transit}
