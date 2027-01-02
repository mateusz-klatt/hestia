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

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date, timedelta
import re

from . import analytics_core as core
from . import forecast as forecast_mod
from . import money as money_mod
from . import month_budget as month
from . import recurring as recurring_mod
from .mortgage_reminders import MortgageSchedule
from .recurring import RecurringHint

DEFAULT_HORIZON_DAYS = 30
MIN_HORIZON_DAYS = 1
MAX_HORIZON_DAYS = 90
MAX_SCENARIOS = 50
MAX_SCENARIO_LABEL = 128
MAX_CASHFLOW_EVENTS = forecast_mod.MAX_FORECAST_ITEMS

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


def _filter_income_transactions(
    transactions: Sequence[Mapping],
    *,
    evaluation_date: str,
    identities: Mapping[str, Sequence[Mapping]],
    transfers: Sequence[Mapping],
    scan_limited: bool,
    settings: month.MonthBudgetSettings | None,
) -> tuple[list[Mapping], list[tuple[str, str | None, str | None, str]]]:
    flagged: list[tuple[str, str | None, str | None, str]] = []
    if settings is None:
        return list(transactions), flagged
    tracked_cats = set(settings.income_category_ids)
    if settings.pass_through is not None:
        tracked_cats.add(settings.pass_through.rent_category_id)
    if not tracked_cats:
        return list(transactions), flagged

    per_account_identities = {
        acct_id: core.identity_pair_set(values) for acct_id, values in identities.items()
    }
    other_owned = month._other_owned_identities(per_account_identities)
    future_accepted = month._future_accepted_keys(transfers, evaluation_date)

    sanitized: list[Mapping] = []
    for row in transactions:
        payload = row["payload"]
        if payload.get("credit_debit_indicator") != "CRDT":
            sanitized.append(row)
            continue
        acct_id = row["account_id"]
        entry_ref = row.get("entry_reference")
        counterpart_outside = (acct_id, entry_ref) in future_accepted
        eff = row.get("base_effective", row["effective"]) if counterpart_outside else row["effective"]
        if eff["kind"] == "income" and eff["category_id"] in tracked_cats:
            tx_currency = payload.get("currency")
            posting_date = core.effective_date(payload)
            transfer_status = (row.get("transfer") or {}).get("status")
            metadata = row.get("metadata")
            own_identity_match = bool(
                metadata is not None
                and other_owned.get(acct_id)
                and (core.identity_pair_set(metadata.get("debtor_accounts", ())) & other_owned[acct_id])
            )
            if transfer_status == "suggested" or own_identity_match:
                flagged.append((acct_id, tx_currency, posting_date, "pending_transfer_candidates"))
                sanitized.append({**row, "effective": {**eff, "kind": "transfer"}})
                continue
            if transfer_status in ("review", "boundary") or counterpart_outside:
                flagged.append((acct_id, tx_currency, posting_date, "unresolved_transfer_candidates"))
                sanitized.append({**row, "effective": {**eff, "kind": "transfer"}})
                continue
            if scan_limited:
                flagged.append((acct_id, tx_currency, posting_date, "transfer_scan_limited"))
        if counterpart_outside:
            sanitized.append({**row, "effective": eff})
        else:
            sanitized.append(row)
    return sanitized, flagged


def _relevant_history_start(
    evaluation_date: str,
    current_period: str,
    settings: month.MonthBudgetSettings | None,
) -> str:
    candidates = [evaluation_date]
    if settings is not None:
        if settings.income_category_ids:
            active_inc = month._income_period_for_posting_date(
                evaluation_date, settings.income_window_start_day,
            )
            older_inc = month._shift_period(active_inc, -2)
            candidates.append(month._income_window(older_inc, settings.income_window_start_day)[0])
        if settings.pass_through is not None:
            prev_cal = month._shift_period(current_period, -1)
            candidates.append(f"{prev_cal}-01")
    return min(candidates)


def _cutoff_hints(
    hints: Sequence[RecurringHint],
    evaluation_date: str,
) -> tuple[RecurringHint, ...]:
    sanitized: list[RecurringHint] = []
    for hint in hints:
        if hint.first_date > evaluation_date:
            continue
        has_future_ev = any(occ.date > evaluation_date for occ in hint.evidence)
        has_future_mev = any(occ.date > evaluation_date for occ in hint.match_evidence)
        if not has_future_ev and not has_future_mev and hint.last_date <= evaluation_date:
            sanitized.append(hint)
            continue
        kept_indices = [idx for idx, occ in enumerate(hint.evidence) if occ.date <= evaluation_date]
        ev = tuple(hint.evidence[idx] for idx in kept_indices)
        mev = tuple(occ for occ in hint.match_evidence if occ.date <= evaluation_date)
        if len(ev) < recurring_mod.MIN_OCCURRENCES:
            continue
        days = [date.fromisoformat(occ.date).toordinal() for occ in ev]
        gaps = [right - left for left, right in zip(days, days[1:])]
        months = [occ.date[:7] for occ in ev]
        if (any(left_m >= right_m for left_m, right_m in zip(months, months[1:]))
                or any(not (recurring_mod.MIN_GAP_DAYS <= gap <= recurring_mod.MAX_GAP_DAYS) for gap in gaps)):
            continue
        if has_future_ev:
            if len(hint.observed_amounts) != len(hint.evidence):
                continue
            obs_amounts = tuple(hint.observed_amounts[idx] for idx in kept_indices)
            new_amount = obs_amounts[-1]
        else:
            obs_amounts = hint.observed_amounts
            new_amount = hint.amount
        sanitized.append(replace(
            hint,
            amount=new_amount,
            occurrence_count=len(ev),
            distinct_months=len(set(months)),
            first_date=ev[0].date,
            last_date=ev[-1].date,
            min_gap_days=min(gaps),
            max_gap_days=max(gaps),
            account_ids=tuple(sorted({occ.account_id for occ in ev})),
            evidence=ev,
            observed_amounts=obs_amounts,
            match_evidence=mev,
        ))
    return tuple(sanitized)


def _required_coverage_start(
    evaluation_date: str,
    current_period: str,
    settings: month.MonthBudgetSettings | None,
) -> str:
    candidates = [evaluation_date]
    if settings is not None:
        if settings.income_category_ids:
            active_inc = month._income_period_for_posting_date(
                evaluation_date, settings.income_window_start_day,
            )
            candidates.append(month._income_window(active_inc, settings.income_window_start_day)[0])
        if settings.pass_through is not None:
            candidates.append(f"{current_period}-01")
    return min(candidates)


def _starting_and_freshness(
    *,
    money_view: Mapping,
    raw_accounts: Sequence[Mapping],
    evaluated_at: float,
    evaluation_date: str,
    current_period: str,
    settings: month.MonthBudgetSettings | None,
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
    required_cov_start = _required_coverage_start(evaluation_date, current_period, settings)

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
            else:
                bal_date = month.warsaw_date(cov["balances_at"])[0]
                ref_dates = [
                    entry["reference_date"]
                    for entry in raw_acc.get("balances", ())
                    if (isinstance(entry, Mapping)
                        and entry.get("balance_type") == "ITAV"
                        and isinstance(entry.get("balance_amount"), Mapping)
                        and entry["balance_amount"].get("currency") == target_currency
                        and isinstance(entry.get("reference_date"), str)
                        and entry["reference_date"] <= evaluation_date)
                ]
                required_cov_end = max([bal_date, *ref_dates])
                if cov["date_from"] > required_cov_start or cov["date_to"] < required_cov_end:
                    reasons.add("incomplete_ledger_coverage_window")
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
    # Money on the way to a current account is on none of them yet, but it is there for the days to come.
    in_transit = _ZERO if total_row is None else total_row["in_transit"]
    on_hand = _checked_sum([current_available, in_transit])
    after_cards = _checked_sub(on_hand, card_debt) if current_complete and cards_complete else None
    left_now = (
        _checked_sub(after_cards, for_later)
        if after_cards is not None and for_later is not None
        else None
    )
    starting_balance = (
        _checked_sub(on_hand, card_debt)
        if include_credit_card_debt
        else on_hand
    )
    starting_position = {
        "basis": "after_credit_card_debt" if include_credit_card_debt else "current_available",
        "starting_balance": starting_balance,
        "current_available": current_available,
        "in_transit": in_transit,
        "savings_available": savings_available,
        "card_debt": card_debt,
        "card_debt_complete": cards_complete,
        "after_cards": after_cards,
        "for_later_income_included": for_later,
        "left_for_current_month": left_now,
        "pending_holds_already_deducted": pending_holds,
    }
    return starting_position, starting_balance, reasons, fetched_stamps, account_summaries


def _future_pattern_rows(
    completed_rows: Sequence[month._IncomeCredit],
    active_rows: Sequence[month._IncomeCredit],
    earlier_rows: Sequence[month._IncomeCredit],
) -> list[month._IncomeCredit]:
    """Use a payer's active-window credits for later windows when rule 3 settles them with fewer payments."""
    if not active_rows:
        return list(completed_rows)
    active_counts = Counter(row.norm_name for row in active_rows if row.norm_name)
    completed_counts = Counter(row.norm_name for row in completed_rows if row.norm_name)
    settled = {
        name for name, count in active_counts.items()
        if count < completed_counts.get(name, 0)
        and month._paid_as_often(name, earlier_rows, completed_rows, active_rows)
    }
    if not settled:
        return list(completed_rows)
    return [
        *(row for row in completed_rows if row.norm_name not in settled),
        *(row for row in active_rows if row.norm_name in settled),
    ]


def _income_reference_rows(
    income: month.IncomeMonths,
    cat_id: str,
    period_cursor: str,
    active_inc_period: str,
    completed_inc_period: str,
    older_inc_period: str,
) -> tuple[list[month._IncomeCredit], Sequence[month._IncomeCredit]]:
    completed_actual = income.credits(cat_id, completed_inc_period)
    older_rows = income.credits(cat_id, older_inc_period)
    if period_cursor == active_inc_period:
        if completed_actual:
            return completed_actual, older_rows
        return older_rows, income.credits(cat_id, month._shift_period(older_inc_period, -1))
    if completed_actual:
        return _future_pattern_rows(completed_actual, income.credits(cat_id, active_inc_period), older_rows), older_rows
    if older_rows:
        return older_rows, income.credits(cat_id, month._shift_period(older_inc_period, -1))
    return income.credits(cat_id, active_inc_period), ()


def _merge_same_day_rent(rows: Sequence[month._IncomeCredit]) -> list[month._IncomeCredit]:
    """Collapse multiple rent transfers from one named tenant into one account on the same day."""
    grouped: dict[tuple[str, str, int], list[month._IncomeCredit]] = defaultdict(list)
    result: list[month._IncomeCredit] = []
    for row in rows:
        if not row.norm_name:
            result.append(row)
        else:
            grouped[(row.account_id, row.norm_name, row.day)].append(row)
    for credits in grouped.values():
        if len(credits) == 1:
            result.append(credits[0])
        else:
            first = credits[0]
            result.append(month._IncomeCredit(
                first.account_id, first.entry_reference,
                month._sum_money_checked(credit.amount for credit in credits),
                first.day, first.norm_name,
                frozenset().union(*(credit.payer_accounts for credit in credits)),
            ))
    return result


def _project_expected_inflows(
    *,
    transactions: Sequence[Mapping],
    open_current_account_ids: frozenset[str],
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
    active_inc_period = month._income_period_for_posting_date(evaluation_date, start_day)
    completed_inc_period = month._shift_period(active_inc_period, -1)
    older_inc_period = month._shift_period(completed_inc_period, -1)

    income = month.IncomeMonths(start_day)
    rent_by_cal_month: dict[str, list[month._IncomeCredit]] = defaultdict(list)

    for row in transactions:
        if row["account_id"] not in open_current_account_ids:
            continue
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
        if cat_id in income_set:
            income.add(row, cat_id, posting_date, amount)
        if rent_cat_id is not None and cat_id == rent_cat_id:
            rent_by_cal_month[posting_date[:7]].append(month._IncomeCredit(
                row["account_id"], row["entry_reference"], amount,
                date.fromisoformat(posting_date).day, month._normalize_debtor_name(row["metadata"]),
            ))

    dated_inflows: list[tuple[str, dict]] = []
    unscheduled: list[dict] = []

    def _emit_inflow_item(cat_id: str, budget_period: str, amount: str, exp_date: str | None, source: str) -> None:
        if exp_date is not None and exp_date > end_date:
            return
        if len(dated_inflows) + len(unscheduled) >= MAX_CASHFLOW_EVENTS:
            raise CashflowLimitError()
        if exp_date is None:
            reasons.add("undated_expected_income")
            unscheduled.append({
                "category_id": cat_id,
                "name": names[cat_id],
                "budget_period": budget_period,
                "amount": amount,
                "currency": target_currency,
                "source": source,
                "basis": "estimated",
                "confidence": "low",
                "expected_date": None,
                "past_due": False,
            })
        elif exp_date < evaluation_date:
            reasons.add("overdue_expected_income")
            unscheduled.append({
                "category_id": cat_id,
                "name": names[cat_id],
                "budget_period": budget_period,
                "amount": amount,
                "currency": target_currency,
                "source": source,
                "basis": "estimated",
                "confidence": "low",
                "expected_date": exp_date,
                "original_expected_date": exp_date,
                "past_due": True,
            })
        else:
            dated_inflows.append((exp_date, {
                "direction": "inflow",
                "source": source,
                "basis": "estimated",
                "confidence": "estimated",
                "category_id": cat_id,
                "name": names[cat_id],
                "label": names[cat_id],
                "budget_period": budget_period,
                "amount": amount,
                "currency": target_currency,
                "past_due": False,
            }))

    for cat_id in sorted(settings.income_category_ids):
        has_completed = income.credits(cat_id, completed_inc_period) or income.credits(cat_id, older_inc_period)
        if not has_completed and open_current_account_ids:
            reasons.add("missing_prior_income_history")

    # Evaluate every budget period >= active_inc_period whose income window overlaps [evaluation_date, end_date].
    period_cursor = active_inc_period
    limit_period = month._shift_period(end_date[:7], 1)
    while period_cursor <= limit_period:
        w_start, w_end = month._income_window(period_cursor, start_day)
        if w_end >= evaluation_date and w_start <= end_date:
            for cat_id in sorted(settings.income_category_ids):
                booked_rows = income.credits(cat_id, period_cursor)
                ref_rows, earlier_rows = _income_reference_rows(
                    income, cat_id, period_cursor, active_inc_period, completed_inc_period, older_inc_period,
                )
                if not ref_rows:
                    continue
                items, partial = month._expected_income_for_category(
                    cat_id, w_start, w_end, ref_rows, booked_rows, earlier_rows,
                )
                if partial:
                    reasons.add("partial_expected_income")
                for item in items:
                    _emit_inflow_item(
                        cat_id, period_cursor, item["amount"], item["expected_date"], "expected_income",
                    )
        period_cursor = month._shift_period(period_cursor, 1)

    if rent_cat_id is not None:
        cal_cursor = current_period
        end_cal = end_date[:7]
        prev_rent = rent_by_cal_month.get(prev_period, [])
        older_rent = rent_by_cal_month.get(month._shift_period(prev_period, -1), [])
        cur_rent = rent_by_cal_month.get(current_period, [])
        if not prev_rent and open_current_account_ids:
            reasons.add("missing_prior_income_history")
        while cal_cursor <= end_cal:
            booked_rent = rent_by_cal_month.get(cal_cursor, [])
            # Always prefer the latest closed calendar month (prev_rent) over the in-progress current_period.
            use_prev = cal_cursor == current_period or bool(prev_rent)
            ref_rent = prev_rent if use_prev else cur_rent
            if ref_rent:
                if not booked_rent and all(not row.norm_name for row in ref_rent):
                    rent_item = month._expected_rent_item(
                        rent_cat_id, cal_cursor, [(row.amount, row.day) for row in ref_rent],
                    )
                    rent_items = [rent_item]
                    rent_partial = rent_item["expected_date"] is None
                else:
                    cal_end = month._calendar_expected_date(31, cal_cursor)
                    paid = {row.norm_name for row in booked_rent}
                    prior_rent = [
                        *(row for row in ref_rent if row.norm_name in paid),
                        *_merge_same_day_rent([row for row in ref_rent if row.norm_name not in paid]),
                    ]
                    rent_items, rent_partial = month._expected_income_for_category(
                        rent_cat_id, f"{cal_cursor}-01", cal_end,
                        prior_rent, booked_rent, older_rent if use_prev else (),
                    )
                if rent_partial:
                    reasons.add("partial_expected_income")
                for rent_item in rent_items:
                    _emit_inflow_item(
                        rent_cat_id, cal_cursor, rent_item["amount"],
                        rent_item["expected_date"], "expected_rent",
                    )
            cal_cursor = month._shift_period(cal_cursor, 1)

    return dated_inflows, unscheduled, reasons


def _outflow_basis(source: str) -> str:
    if source == "mortgage":
        return "scheduled"
    if source == "category_baseline":
        return "baseline_estimate"
    return "estimated"


def _prior_overdue_schedule_events(
    schedules: Sequence[MortgageSchedule],
    *,
    evaluation_date: str,
    target_currency: str,
) -> list[dict]:
    eval_month = evaluation_date[:7]
    overdue_events: list[dict] = []
    for sched in schedules:
        if not sched.enabled or sched.currency != target_currency:
            continue
        paid = set(sched.paid_months) | set(sched.auto_paid_months)
        m_cursor = sched.start_date[:7]
        last_month = eval_month if sched.end_date is None else min(eval_month, month._shift_period(sched.end_date[:7], 1))
        while m_cursor < last_month:
            due = forecast_mod._due_date(sched, m_cursor)
            if due is not None and m_cursor not in paid:
                if len(overdue_events) >= MAX_CASHFLOW_EVENTS:
                    raise CashflowLimitError()
                overdue_events.append({
                    "direction": "outflow",
                    "source": "mortgage",
                    "basis": "scheduled",
                    "confidence": "scheduled",
                    "label": forecast_mod._bounded_label(sched.label),
                    "schedule_id": sched.schedule_id,
                    "amount": core.canonical_money(sched.amount),
                    "currency": target_currency,
                    "past_due": True,
                    "original_due_date": due,
                })
            m_cursor = month._shift_period(m_cursor, 1)
    return overdue_events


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
    identities: Mapping[str, Sequence[Mapping]] | None = None,
    transfers: Sequence[Mapping] = (),
    scan_limited: bool = False,
    in_transit: Sequence[Mapping] = (),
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
        validated_ts = month._validate_timestamp(evaluated_at)
        prelim_eval_date, _ = month.warsaw_date(validated_ts)
        filtered_txs, flagged_transfers = _filter_income_transactions(
            transactions,
            evaluation_date=prelim_eval_date,
            identities={} if identities is None else identities,
            transfers=transfers,
            scan_limited=scan_limited,
            settings=settings,
        )
        money_view = money_mod.evaluate_money(
            evaluated_at=validated_ts, accounts=accounts, transactions=filtered_txs,
            categories=categories, settings=settings, in_transit=in_transit,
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

    effective_hints = _cutoff_hints(hints, evaluation_date)
    target_currency = _resolve_currency(currency, money_view, schedules, effective_hints)
    months_needed = _months_spanning(evaluation_date, end_date)
    try:
        auto_paid = (
            forecast_mod.schedule_evidence_paid_months(
                owner=owner,
                evaluation_date=evaluation_date,
                account_timestamps=account_timestamps,
                schedules=schedules,
                hints=effective_hints,
                reference_secret=reference_secret,
            )
            if reference_secret is not None
            else {}
        )
        schedules_with_auto = [
            replace(item, auto_paid_months=auto_paid[item.schedule_id])
            if item.schedule_id in auto_paid
            else item
            for item in schedules
        ]
        forecast_view = forecast_mod.evaluate_forecast(
            owner=owner, evaluation_date=evaluation_date, months=months_needed, currency=target_currency,
            account_timestamps=account_timestamps, excluded_accounts=excluded_accounts,
            schedules=schedules_with_auto, hints=effective_hints, snapshot_digest=snapshot_digest,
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
        evaluation_date=evaluation_date, current_period=current_period, settings=settings,
        target_currency=target_currency, include_credit_card_debt=include_credit_card_debt,
        forecast_stale_ids=forecast_view["stale_account_ids"],
        excluded_accounts=excluded_accounts,
    )
    open_current_ids = frozenset(
        acc["account_id"]
        for acc in money_view["accounts"]
        if acc["kind"] == "current" and acc["currency"] == target_currency
    )
    min_history_start = _relevant_history_start(evaluation_date, current_period, settings)
    for acct_id, tx_curr, posting_date, tr_reason in flagged_transfers:
        if (acct_id in open_current_ids
                and tx_curr == target_currency
                and posting_date is not None
                and min_history_start <= posting_date <= evaluation_date):
            reasons.add(tr_reason)

    dated_inflows, unscheduled_inflows, inflow_reasons = _project_expected_inflows(
        transactions=filtered_txs, open_current_account_ids=open_current_ids,
        categories=categories, settings=settings,
        target_currency=target_currency, evaluation_date=evaluation_date,
        end_date=end_date, current_period=current_period,
    )
    reasons.update(inflow_reasons)

    events_by_day: dict[str, list[dict]] = defaultdict(list)
    total_events = len(unscheduled_inflows)
    for placed_day, event in dated_inflows:
        events_by_day[placed_day].append(event)
        total_events += 1
    prior_overdue = _prior_overdue_schedule_events(
        schedules_with_auto, evaluation_date=evaluation_date, target_currency=target_currency,
    )
    if prior_overdue or forecast_view["summary"]["overdue_mortgage_schedule_count"] > 0:
        reasons.add("overdue_prior_month_schedules")
    for overdue_ev in prior_overdue:
        events_by_day[evaluation_date].append(overdue_ev)
        total_events += 1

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
            total_events += 1

    total_events += len(scenarios)
    if total_events > MAX_CASHFLOW_EVENTS:
        raise CashflowLimitError()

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
