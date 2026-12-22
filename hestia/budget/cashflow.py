"""Pure owner-private daily cashflow projection built over money, forecast, and month_budget (#597).

Evaluates one ISO-4217 currency over a bounded ``1..90`` day horizon starting on ``evaluation_date``
in ``Europe/Warsaw`` from a single read-only SQLite snapshot. Starting liquidity comes from
:func:`hestia.budget.money.evaluate_money` (open ``current`` ``ITAV`` available balances, keeping
``savings`` separate and never double-deducting pending holds already subtracted from ``available``).
Scheduled and recurring commitments come from :func:`hestia.budget.forecast.evaluate_forecast`,
expected inflows come from :mod:`hestia.budget.month_budget` (excluding all full-ledger internal
transfers, including cross-month pairs, and deduplicating income already booked into ``available``),
and optional caller scenarios remain explicitly marked non-guaranteed.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
import re

from . import analytics_core as core
from . import forecast as forecast_mod
from . import money as money_mod
from . import month_budget as month
from .mortgage_reminders import MortgageSchedule
from .recurring import RecurringHint

DEFAULT_HORIZON_DAYS = 30
MIN_HORIZON_DAYS = 1
MAX_HORIZON_DAYS = 90
MAX_SCENARIOS = 50
MAX_SCENARIO_LABEL = 128

_ZERO = "0"
_MAX_SAFE_INTEGER = 2**53 - 1
_AMOUNT_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?\Z", re.ASCII)
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z", re.ASCII)
_DIRECTIONS = frozenset({"inflow", "outflow"})
_SCENARIO_STATUSES = frozenset({"planned", "verified"})
_ALLOWED_ARGS = frozenset({
    "currency", "horizon_days", "include_credit_card_debt", "include_category_baselines", "scenarios",
})
_SCENARIO_KEYS = frozenset({"label", "direction", "date", "amount", "status"})
_REQUIRED_SCENARIO_KEYS = frozenset({"label", "direction", "date", "amount"})


class CashflowInputError(ValueError):
    """Invalid cashflow arguments or ambiguous multi-currency selection."""

    def __init__(self):
        super().__init__("Invalid cashflow projection query")


class CashflowDataError(ValueError):
    """Invalid stored snapshot data encountered during cashflow projection."""

    def __init__(self):
        super().__init__("Invalid cashflow projection data")


class CashflowLimitError(ValueError):
    """Cashflow projection bound exceeded."""

    def __init__(self):
        super().__init__("Cashflow projection limit exceeded")


def _coerce_int(value) -> int:
    if type(value) is int:
        return value
    if type(value) is float and value.is_integer() and abs(value) <= _MAX_SAFE_INTEGER:
        return int(value)
    raise CashflowInputError()


def _parse_iso_day(value) -> str:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value) or not 1900 <= int(value[:4]) <= 9999:
        raise CashflowInputError()
    try:
        date.fromisoformat(value)
    except ValueError:
        raise CashflowInputError() from None
    return value


def _parse_scenario(raw) -> dict:
    if not isinstance(raw, Mapping):
        raise CashflowInputError()
    keys = set(raw)
    if not _REQUIRED_SCENARIO_KEYS <= keys or not keys <= _SCENARIO_KEYS:
        raise CashflowInputError()
    label = raw["label"]
    if (not isinstance(label, str) or not 1 <= len(label) <= MAX_SCENARIO_LABEL
            or not label.strip() or month._CONTROL_RE.search(label)):
        raise CashflowInputError()
    direction = raw["direction"]
    if not isinstance(direction, str) or direction not in _DIRECTIONS:
        raise CashflowInputError()
    day = _parse_iso_day(raw["date"])
    raw_amount = raw["amount"]
    if not isinstance(raw_amount, str) or len(raw_amount) > 80 or not _AMOUNT_RE.fullmatch(raw_amount):
        raise CashflowInputError()
    amount = core.canonical_money(raw_amount)
    if core.compare_money(amount, _ZERO) <= 0:
        raise CashflowInputError()
    checked_amount = month._check_aggregate(amount)
    status = raw.get("status", "planned")
    if not isinstance(status, str) or status not in _SCENARIO_STATUSES:
        raise CashflowInputError()
    return {
        "label": label.strip(),
        "direction": direction,
        "date": day,
        "amount": checked_amount,
        "status": status,
    }


def parse_cashflow_arguments(args) -> dict:
    """Validate and normalize ``budget_cashflow_projection`` arguments."""
    if args is None:
        args = {}
    if not isinstance(args, Mapping) or not set(args) <= _ALLOWED_ARGS:
        raise CashflowInputError()
    currency = args.get("currency")
    if currency is not None and (not isinstance(currency, str) or not month._CURRENCY_RE.fullmatch(currency)):
        raise CashflowInputError()
    horizon_days = DEFAULT_HORIZON_DAYS
    if "horizon_days" in args:
        horizon_days = _coerce_int(args["horizon_days"])
        if not MIN_HORIZON_DAYS <= horizon_days <= MAX_HORIZON_DAYS:
            raise CashflowInputError()
    include_cards = args.get("include_credit_card_debt", False)
    if type(include_cards) is not bool:
        raise CashflowInputError()
    include_baselines = args.get("include_category_baselines", False)
    if type(include_baselines) is not bool:
        raise CashflowInputError()
    raw_scenarios = args.get("scenarios", ())
    if (not isinstance(raw_scenarios, Sequence) or isinstance(raw_scenarios, (str, bytes))
            or len(raw_scenarios) > MAX_SCENARIOS):
        raise CashflowInputError()
    scenarios = tuple(_parse_scenario(item) for item in raw_scenarios)
    return {
        "currency": currency,
        "horizon_days": horizon_days,
        "include_credit_card_debt": include_cards,
        "include_category_baselines": include_baselines,
        "scenarios": scenarios,
    }


def _resolve_currency(
    requested: str | None,
    money_view: Mapping,
    schedules: Sequence[MortgageSchedule],
    hints: Sequence[RecurringHint],
) -> str:
    if requested is not None:
        return requested
    account_currencies = {item["currency"] for item in money_view["totals"]}
    if len(account_currencies) == 1:
        return next(iter(account_currencies))
    if len(account_currencies) > 1:
        raise CashflowInputError()
    fallback = {item.currency for item in schedules if item.enabled} | {hint.currency for hint in hints}
    if len(fallback) == 1:
        return next(iter(fallback))
    raise CashflowInputError()


def _months_spanning(start_day: str, end_day: str) -> int:
    sy, sm = int(start_day[:4]), int(start_day[5:7])
    ey, em = int(end_day[:4]), int(end_day[5:7])
    return (ey - sy) * 12 + (em - sm) + 1


def _checked_sum(values) -> str:
    try:
        return month._sum_money_checked(values)
    except month.MonthLimitError:
        raise CashflowLimitError() from None


def _checked_sub(left: str, right: str) -> str:
    try:
        return month._sub_money(left, right)
    except month.MonthLimitError:
        raise CashflowLimitError() from None


def _starting_and_freshness(
    *,
    money_view: Mapping,
    raw_accounts: Sequence[Mapping],
    evaluated_at: float,
    target_currency: str,
    include_credit_card_debt: bool,
    forecast_stale_ids: Sequence[str],
    excluded_accounts: int,
) -> tuple[dict, str, set[str], list[int | float], list[dict]]:
    reasons: set[str] = set()
    fetched_stamps: list[int | float] = []
    account_summaries: list[dict] = []
    current_amounts: list[str] = []
    savings_amounts: list[str] = []
    held_amounts: list[str] = []
    card_debts: list[str] = []
    later_amounts: list[str] = []
    has_current_in_currency = False
    current_complete = True
    cards_complete = True
    later_complete = True
    raw_by_id = {row["id"]: row for row in raw_accounts}

    if excluded_accounts > 0:
        reasons.add("excluded_accounts_present")
    if forecast_stale_ids:
        reasons.add("stale_transaction_sync")

    for acc in money_view["accounts"]:
        acc_currency = acc["currency"]
        kind = acc["kind"]
        raw_acc = raw_by_id[acc["account_id"]]
        if acc_currency is None:
            reasons.add("account_currency_unknown")
            if kind in ("current", "unknown"):
                current_complete = False
            if kind in ("credit_card", "unknown"):
                cards_complete = False
            continue
        if acc_currency != target_currency:
            continue
        if acc["fetched_at"] is not None:
            fetched_stamps.append(acc["fetched_at"])
        if acc["status"] == "stale":
            reasons.add("stale_account_balance")
        raw_tx_ts = raw_acc.get("transactions_fetched_at")
        if raw_tx_ts is None or (evaluated_at - min(float(raw_tx_ts), evaluated_at)) >= month.STALE_AFTER["transactions"]:
            reasons.add("stale_transaction_sync")
        if raw_acc.get("unresolved"):
            reasons.add("unresolved_transactions_present")
        if kind == "unknown":
            reasons.add("unconfirmed_account_kind")
            current_complete = False
        elif kind == "current":
            has_current_in_currency = True
            if acc["available"] is None:
                reasons.add("unavailable_current_balance")
                current_complete = False
            else:
                current_amounts.append(acc["available"])
            if acc["held"] is not None:
                held_amounts.append(acc["held"])
            cov = raw_acc.get("ledger_coverage")
            if cov is None:
                reasons.add("missing_ledger_coverage")
            elif (cov.get("balances_at") != raw_acc.get("fetched_at")
                  or cov.get("transactions_at") != raw_acc.get("transactions_fetched_at")
                  or cov.get("balances_at") != cov.get("transactions_at")):
                reasons.add("unaligned_balance_and_ledger_sync")
            if acc["for_later"] is None:
                if cov is not None:
                    reasons.add("incomplete_later_income_coverage")
                later_complete = False
            else:
                later_amounts.append(acc["for_later"])
        elif kind == "savings":
            if acc["available"] is None:
                reasons.add("unavailable_savings_balance")
            else:
                savings_amounts.append(acc["available"])
        elif kind == "credit_card":
            if acc["debt"] is None:
                reasons.add("missing_credit_card_limit_or_balance")
                cards_complete = False
            else:
                card_debts.append(acc["debt"])
        account_summaries.append({
            "account_id": acc["account_id"],
            "kind": kind,
            "status": acc["status"],
            "available": acc["available"],
            "held": acc["held"],
            "debt": acc["debt"],
            "fetched_at": acc["fetched_at"],
        })

    total_row = next((row for row in money_view["totals"] if row["currency"] == target_currency), None)
    if total_row is not None and total_row["after_cards"] is None and current_complete and cards_complete:
        reasons.add("multi_currency_account_balance")
        current_complete = False

    if not has_current_in_currency:
        reasons.add("no_current_account_in_currency")
        current_complete = False

    current_available = _checked_sum(current_amounts)
    savings_available = _checked_sum(savings_amounts)
    pending_holds = _checked_sum(held_amounts)
    card_debt = _checked_sum(card_debts)
    for_later = _checked_sum(later_amounts) if has_current_in_currency and later_complete else None
    after_cards = _checked_sub(current_available, card_debt) if current_complete and cards_complete else None
    left_now = (
        _checked_sub(after_cards, for_later)
        if after_cards is not None and for_later is not None
        else None
    )
    starting_balance = (
        _checked_sub(current_available, card_debt)
        if include_credit_card_debt
        else current_available
    )
    starting_position = {
        "basis": "after_credit_card_debt" if include_credit_card_debt else "current_available",
        "starting_balance": starting_balance,
        "current_available": current_available,
        "savings_available": savings_available,
        "card_debt": card_debt,
        "card_debt_complete": cards_complete,
        "after_cards": after_cards,
        "for_later_income_included": for_later,
        "left_for_current_month": left_now,
        "pending_holds_already_deducted": pending_holds,
    }
    return starting_position, starting_balance, reasons, fetched_stamps, account_summaries


def _window_expected_date(day: int, period: str, start_day: int, w_start: str, w_end: str) -> str:
    cal_month = month._shift_period(period, -1) if start_day > 1 and day >= start_day else period
    expected = month._calendar_expected_date(day, cal_month)
    return min(max(expected, w_start), w_end)


def _project_expected_inflows(
    *,
    transactions: Sequence[Mapping],
    categories: Sequence[Mapping],
    settings: month.MonthBudgetSettings | None,
    target_currency: str,
    evaluation_date: str,
    end_date: str,
    current_period: str,
) -> tuple[list[tuple[str, dict]], list[dict], set[str]]:
    reasons: set[str] = set()
    if settings is None or (not settings.income_category_ids and settings.pass_through is None):
        reasons.add("income_unconfigured")
        return [], [], reasons

    names = {row["id"]: row["name"] for row in categories}
    income_set = frozenset(settings.income_category_ids)
    rent_cat_id = None if settings.pass_through is None else settings.pass_through.rent_category_id
    start_day = settings.income_window_start_day
    prev_period = month._shift_period(current_period, -1)

    income_by_period_cat: dict[tuple[str, str], list[month._IncomeCredit]] = defaultdict(list)
    rent_by_cal_month: dict[str, list[tuple[str, int]]] = defaultdict(list)

    for row in transactions:
        payload = row["payload"]
        if payload["currency"] != target_currency or payload["credit_debit_indicator"] != "CRDT":
            continue
        posting_date = core.effective_date(payload)
        if posting_date > evaluation_date:
            continue
        effective = row["effective"]
        # Full-ledger transfers (#579, including cross-month pairs), refunds, and unclassified credits never count.
        if effective["kind"] != "income":
            continue
        amount = month._check_aggregate(core.canonical_money(payload["amount"]))
        if core.compare_money(amount, _ZERO) <= 0:
            continue
        cat_id = effective["category_id"]
        posting_day = date.fromisoformat(posting_date).day
        if cat_id in income_set:
            inc_period = month._income_period_for_posting_date(posting_date, start_day)
            income_by_period_cat[(inc_period, cat_id)].append(month._IncomeCredit(
                row["account_id"], row["entry_reference"], amount,
                posting_day, month._normalize_debtor_name(row["metadata"]),
            ))
        if rent_cat_id is not None and cat_id == rent_cat_id:
            rent_by_cal_month[posting_date[:7]].append((amount, posting_day))

    dated_inflows: list[tuple[str, dict]] = []
    unscheduled: list[dict] = []

    # Evaluate every budget period >= current_period whose income window overlaps [evaluation_date, end_date].
    period_cursor = current_period
    limit_period = month._shift_period(end_date[:7], 1)
    while period_cursor <= limit_period:
        w_start, w_end = month._income_window(period_cursor, start_day)
        if w_end >= evaluation_date and w_start <= end_date:
            for cat_id in sorted(settings.income_category_ids):
                booked_rows = income_by_period_cat.get((period_cursor, cat_id), [])
                if period_cursor == current_period:
                    ref_rows = income_by_period_cat.get((prev_period, cat_id), [])
                else:
                    ref_rows = (
                        income_by_period_cat.get((current_period, cat_id))
                        or income_by_period_cat.get((prev_period, cat_id))
                        or income_by_period_cat.get((month._shift_period(period_cursor, -1), cat_id), [])
                    )
                if not ref_rows:
                    if not booked_rows:
                        reasons.add("missing_prior_income_history")
                    continue
                # Pass a 31-day anchor month so _expected_income_for_category preserves row.day (1..31) losslessly,
                # then place each expected day into the actual calendar month of [w_start, w_end].
                items, partial = month._expected_income_for_category(
                    cat_id, "2024-01", "2024-01-01", "2024-01-31", ref_rows, booked_rows,
                )
                if partial:
                    reasons.add("partial_expected_income")
                for item in items:
                    raw_exp = item["expected_date"]
                    exp_date = (
                        None if raw_exp is None
                        else _window_expected_date(int(raw_exp[8:10]), period_cursor, start_day, w_start, w_end)
                    )
                    if exp_date is None:
                        reasons.add("undated_expected_income")
                        unscheduled.append({
                            "category_id": cat_id,
                            "name": names[cat_id],
                            "budget_period": period_cursor,
                            "amount": item["amount"],
                            "currency": target_currency,
                            "source": "expected_income",
                            "basis": "estimated",
                            "confidence": "low",
                        })
                    elif exp_date <= end_date:
                        placed = evaluation_date if exp_date < evaluation_date else exp_date
                        dated_inflows.append((placed, {
                            "direction": "inflow",
                            "source": "expected_income",
                            "basis": "estimated",
                            "confidence": "estimated",
                            "category_id": cat_id,
                            "name": names[cat_id],
                            "label": names[cat_id],
                            "budget_period": period_cursor,
                            "amount": item["amount"],
                            "currency": target_currency,
                            "past_due": exp_date < evaluation_date,
                        }))
        period_cursor = month._shift_period(period_cursor, 1)

    if rent_cat_id is not None:
        cal_cursor = current_period
        end_cal = end_date[:7]
        while cal_cursor <= end_cal:
            booked_rent = rent_by_cal_month.get(cal_cursor, [])
            ref_rent = (
                rent_by_cal_month.get(prev_period)
                if cal_cursor == current_period
                else (
                    rent_by_cal_month.get(current_period)
                    or rent_by_cal_month.get(prev_period)
                    or rent_by_cal_month.get(month._shift_period(cal_cursor, -1), [])
                )
            )
            if not booked_rent and ref_rent:
                rent_item = month._expected_rent_item(rent_cat_id, cal_cursor, ref_rent)
                exp_date = rent_item["expected_date"]
                if exp_date is None:
                    reasons.add("undated_expected_income")
                    unscheduled.append({
                        "category_id": rent_cat_id,
                        "name": names[rent_cat_id],
                        "budget_period": cal_cursor,
                        "amount": rent_item["amount"],
                        "currency": target_currency,
                        "source": "expected_rent",
                        "basis": "estimated",
                        "confidence": "low",
                    })
                elif exp_date <= end_date:
                    placed = evaluation_date if exp_date < evaluation_date else exp_date
                    dated_inflows.append((placed, {
                        "direction": "inflow",
                        "source": "expected_rent",
                        "basis": "estimated",
                        "confidence": "estimated",
                        "category_id": rent_cat_id,
                        "name": names[rent_cat_id],
                        "label": names[rent_cat_id],
                        "budget_period": cal_cursor,
                        "amount": rent_item["amount"],
                        "currency": target_currency,
                        "past_due": exp_date < evaluation_date,
                    }))
            cal_cursor = month._shift_period(cal_cursor, 1)

    return dated_inflows, unscheduled, reasons


def _outflow_basis(source: str) -> str:
    if source == "mortgage":
        return "scheduled"
    if source == "category_baseline":
        return "baseline_estimate"
    return "estimated"


def evaluate_cashflow_projection(
    *,
    owner: str,
    evaluated_at: int | float,
    accounts: Sequence[Mapping],
    transactions: Sequence[Mapping],
    categories: Sequence[Mapping],
    settings: month.MonthBudgetSettings | None,
    account_timestamps: Mapping[str, tuple[int | float | None, int | float | None]],
    excluded_accounts: int,
    schedules: Sequence[MortgageSchedule],
    hints: Sequence[RecurringHint],
    snapshot_digest: str,
    schedules_version: str,
    baselines: Sequence[forecast_mod.CategoryBaseline] = (),
    baseline_estimator: str = "median",
    baseline_conflicts: Sequence[Mapping] = (),
    reference_secret: bytes | None = None,
    currency: str | None = None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    include_credit_card_debt: bool = False,
    include_category_baselines: bool = False,
    scenarios: Sequence[Mapping] = (),
) -> dict:
    """Project daily single-currency cashflow over ``[evaluation_date, end_date]``."""
    try:
        money_view = money_mod.evaluate_money(
            evaluated_at=evaluated_at, accounts=accounts, transactions=transactions,
            categories=categories, settings=settings,
        )
    except month.MonthLimitError:
        raise CashflowLimitError() from None
    except month.MonthDataError:
        raise CashflowDataError() from None

    evaluation_date = money_view["evaluation_date"]
    current_period = money_view["period"]
    start_dt = date.fromisoformat(evaluation_date)
    end_dt = start_dt + timedelta(days=horizon_days - 1)
    end_date = end_dt.isoformat()

    for scenario in scenarios:
        if not evaluation_date <= scenario["date"] <= end_date:
            raise CashflowInputError()

    target_currency = _resolve_currency(currency, money_view, schedules, hints)
    months_needed = _months_spanning(evaluation_date, end_date)
    try:
        forecast_view = forecast_mod.evaluate_forecast(
            owner=owner, evaluation_date=evaluation_date, months=months_needed, currency=target_currency,
            account_timestamps=account_timestamps, excluded_accounts=excluded_accounts,
            schedules=schedules, hints=hints, snapshot_digest=snapshot_digest,
            schedules_version=schedules_version,
            baselines=baselines if include_category_baselines else (),
            baseline_estimator=baseline_estimator,
            baseline_conflicts=baseline_conflicts if include_category_baselines else (),
            reference_secret=reference_secret,
        )
    except forecast_mod.ForecastLimitError:
        raise CashflowLimitError() from None
    except forecast_mod.ForecastDataError:
        raise CashflowDataError() from None

    starting_position, starting_balance, reasons, fetched_stamps, account_summaries = _starting_and_freshness(
        money_view=money_view, raw_accounts=accounts, evaluated_at=float(money_view["evaluated_at"]),
        target_currency=target_currency, include_credit_card_debt=include_credit_card_debt,
        forecast_stale_ids=forecast_view["stale_account_ids"],
        excluded_accounts=excluded_accounts,
    )
    dated_inflows, unscheduled_inflows, inflow_reasons = _project_expected_inflows(
        transactions=transactions, categories=categories, settings=settings,
        target_currency=target_currency, evaluation_date=evaluation_date,
        end_date=end_date, current_period=current_period,
    )
    reasons.update(inflow_reasons)

    events_by_day: dict[str, list[dict]] = defaultdict(list)
    for placed_day, event in dated_inflows:
        events_by_day[placed_day].append(event)

    for month_row in forecast_view["months"]:
        for item in month_row["items"]:
            exp_date = item["expected_date"]
            if exp_date > end_date:
                continue
            placed_day = evaluation_date if exp_date < evaluation_date else exp_date
            out_event = {
                "direction": "outflow",
                "source": item["source"],
                "basis": _outflow_basis(item["source"]),
                "confidence": item["confidence"],
                "label": item["label"],
                "schedule_id": item["schedule_id"],
                "amount": item["amount"],
                "currency": target_currency,
                "past_due": item["past_due"],
            }
            if exp_date < evaluation_date:
                out_event["original_due_date"] = exp_date
            events_by_day[placed_day].append(out_event)

    for scenario in scenarios:
        basis = "scenario_verified" if scenario["status"] == "verified" else "scenario_planned"
        events_by_day[scenario["date"]].append({
            "direction": scenario["direction"],
            "source": "scenario",
            "basis": basis,
            "confidence": scenario["status"],
            "label": scenario["label"],
            "amount": scenario["amount"],
            "currency": target_currency,
            "past_due": False,
        })

    stale_reasons = {"stale_account_balance", "stale_transaction_sync"}
    incomplete_reasons = reasons - stale_reasons - {"income_unconfigured"}
    stale = bool(reasons & stale_reasons)
    incomplete = bool(incomplete_reasons)
    freshness_status = "incomplete" if incomplete else ("stale" if stale else "complete")

    days: list[dict] = []
    running_balance = starting_balance
    all_inflows: list[str] = []
    all_outflows: list[str] = []
    min_balance = starting_balance
    min_balance_date = evaluation_date
    shortfall_dates: list[str] = []
    first_shortfall_date: str | None = None
    first_shortfall_amount: str | None = None

    for offset in range(horizon_days):
        day_iso = (start_dt + timedelta(days=offset)).isoformat()
        day_events = sorted(
            events_by_day.get(day_iso, ()),
            key=lambda ev: (0 if ev["direction"] == "inflow" else 1, ev["basis"], ev["label"], ev["amount"]),
        )
        day_inflows = _checked_sum(ev["amount"] for ev in day_events if ev["direction"] == "inflow")
        day_outflows = _checked_sum(ev["amount"] for ev in day_events if ev["direction"] == "outflow")
        net_change = _checked_sub(day_inflows, day_outflows)
        closing_balance = _checked_sum((running_balance, net_change))
        shortfall = core.compare_money(closing_balance, _ZERO) < 0
        if shortfall:
            shortfall_dates.append(day_iso)
            if first_shortfall_date is None:
                first_shortfall_date = day_iso
                first_shortfall_amount = core.negate_money(closing_balance)
        if offset == 0 or core.compare_money(closing_balance, min_balance) < 0:
            min_balance = closing_balance
            min_balance_date = day_iso
        all_inflows.append(day_inflows)
        all_outflows.append(day_outflows)
        days.append({
            "date": day_iso,
            "opening_balance": running_balance,
            "inflows_total": day_inflows,
            "outflows_total": day_outflows,
            "net_change": net_change,
            "closing_balance": closing_balance,
            "shortfall": shortfall,
            "events": day_events,
        })
        running_balance = closing_balance

    return {
        "advisory": True,
        "scenario_guarantee": False,
        "currency": target_currency,
        "evaluated_at": money_view["evaluated_at"],
        "evaluation_date": evaluation_date,
        "end_date": end_date,
        "evaluation_timezone": month.WARSAW_TIMEZONE,
        "horizon_days": horizon_days,
        "starting_position": starting_position,
        "freshness": {
            "status": freshness_status,
            "stale": stale,
            "incomplete": incomplete,
            "reasons": sorted(reasons),
            "min_fetched_at": min(fetched_stamps) if fetched_stamps else None,
            "max_fetched_at": max(fetched_stamps) if fetched_stamps else None,
            "stale_account_ids": forecast_view["stale_account_ids"],
            "accounts": account_summaries,
        },
        "unscheduled_inflows": unscheduled_inflows,
        "summary": {
            "starting_balance": starting_balance,
            "ending_balance": running_balance,
            "total_inflows": _checked_sum(all_inflows),
            "total_outflows": _checked_sum(all_outflows),
            "min_balance": min_balance,
            "min_balance_date": min_balance_date,
            "shortfall_dates": shortfall_dates,
            "first_shortfall_date": first_shortfall_date,
            "first_shortfall_amount": first_shortfall_amount,
        },
        "days": days,
    }
