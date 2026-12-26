"""Pure owner-private loan and mortgage overview built over mortgage_reminders and forecast (#597).

Evaluates configured loan/mortgage schedules, reminder statuses, upcoming instalments over a
``1..12`` month horizon (default ``3``), deduplicated bank instalment and linked insurance series,
and unlinked recurring loan/insurance debits from one read-only SQLite snapshot.

PSD2 / EnableBanking does not supply remaining loan principal balances for tracked bank accounts;
this module always reports ``principal_balance_available: False`` and never estimates or fabricates
principal balances. Owner-private notification destinations and raw HMAC match references are never
exposed.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace

from . import analytics_core as core
from . import forecast as forecast_mod
from .mortgage_reminders import (
    MortgageInputError,
    MortgageLimitError,
    MortgageSchedule,
    evaluate_mortgage_reminders,
)
from .recurring import RecurringHint

PRINCIPAL_BALANCE_NOTE = (
    "PSD2 / EnableBanking does not supply remaining loan principal balances for tracked bank "
    "accounts; only configured schedules and observed recurring bank debits are reported."
)


class LoansInputError(ValueError):
    """Invalid loan projection arguments."""

    def __init__(self):
        super().__init__("Invalid loans query")


class LoansLimitError(ValueError):
    """Loan projection bound exceeded."""

    def __init__(self):
        super().__init__("Loans projection limit exceeded")


class LoansDataError(ValueError):
    """Malformed stored data encountered during loan projection."""

    def __init__(self):
        super().__init__("Invalid loans data")


def validate_loans_query(months: str | None = None, currency: str | None = None) -> tuple[int, str | None]:
    """Validate optional ``months`` (1..12, default 3) and ``currency`` (ISO-4217)."""
    try:
        return forecast_mod.validate_forecast_query(months, currency)
    except forecast_mod.ForecastInputError:
        raise LoansInputError() from None


def _match_and_partition_series(
    *,
    owner: str,
    evaluation_date: str,
    currency: str | None,
    account_timestamps: Mapping[str, tuple[int | float | None, int | float | None]],
    schedules: Sequence[MortgageSchedule],
    hints: Sequence[RecurringHint],
    reference_secret: bytes | None,
) -> tuple[dict[str, list[dict]], dict[str, list[dict]], list[dict]]:
    evaluation = forecast_mod._iso_day(evaluation_date)
    _latest, stale_accounts = forecast_mod._freshness(account_timestamps, evaluation)
    filtered_hints = (
        hints if currency is None else tuple(hint for hint in hints if hint.currency == currency)
    )
    active, _lapsed, _lapsed_count, _stale_count = forecast_mod._partition_hints(
        filtered_hints, evaluation, stale_accounts, owner=owner, reference_secret=reference_secret,
    )
    enabled_schedules = [
        schedule if reference_secret is not None else replace(schedule, match_references=())
        for schedule in schedules
        if schedule.enabled and (currency is None or schedule.currency == currency)
    ]
    candidates = forecast_mod._candidate_matches(
        enabled_schedules, active, include_late_paid_links=True,
    )
    selected_matches, used_hints = forecast_mod._select_matches(*forecast_mod._bucket_matches(candidates))

    linked_insurance_by_schedule: dict[str, list[dict]] = defaultdict(list)
    matched_installments_by_schedule: dict[str, list[dict]] = defaultdict(list)
    for match in selected_matches:
        sched_id = match.schedule.schedule_id
        eff_kind = match.active.loan_kind
        safe_label = forecast_mod._bounded_label(match.active.hint.label)
        if eff_kind == "insurance" or (eff_kind == "other_insurance" and match.match_type == "linked"):
            linked_insurance_by_schedule[sched_id].append({
                "label": safe_label,
                "amount": match.active.amount,
                "currency": match.active.hint.currency,
                "last_observed_date": match.active.hint.last_date,
                "matched_due_date": match.due,
                "account_stale": match.active.account_stale,
            })
        elif (
            (match.match_type == "linked" and eff_kind != "other_insurance")
            or match.match_type in ("pair", "inferred")
            or eff_kind == "instalment"
        ):
            matched_installments_by_schedule[sched_id].append({
                "label": safe_label,
                "amount": match.active.amount,
                "currency": match.active.hint.currency,
                "last_observed_date": match.active.hint.last_date,
                "matched_due_date": match.due,
                "match_type": match.match_type,
                "account_stale": match.active.account_stale,
            })

    unlinked: list[dict] = []
    for item in active:
        if item.hint.matching_only or item.key in used_hints:
            continue
        if item.loan_kind not in ("instalment", "insurance"):
            continue
        unlinked.append({
            "kind": item.loan_kind,
            "label": forecast_mod._bounded_label(item.hint.label),
            "amount": item.amount,
            "currency": item.hint.currency,
            "cadence": item.hint.cadence,
            "last_observed_date": item.hint.last_date,
            "account_stale": item.account_stale,
        })
    unlinked.sort(key=lambda row: (
        row["currency"], row["kind"], row["label"], row["amount"], row["last_observed_date"],
    ))
    return linked_insurance_by_schedule, matched_installments_by_schedule, unlinked


def evaluate_loans(
    *,
    owner: str,
    evaluation_date: str,
    ledger_as_of: str | None,
    months: int = 3,
    currency: str | None = None,
    account_timestamps: Mapping[str, tuple[int | float | None, int | float | None]],
    excluded_accounts: int,
    schedules: Sequence[MortgageSchedule],
    hints: Sequence[RecurringHint],
    snapshot_digest: str,
    schedules_version: str,
    reference_secret: bytes | None = None,
) -> dict:
    """Evaluate configured loan/mortgage schedules, linked insurance, and unlinked recurring loan debits."""
    try:
        auto_paid = (
            forecast_mod.schedule_evidence_paid_months(
                owner=owner,
                evaluation_date=evaluation_date,
                account_timestamps=account_timestamps,
                schedules=schedules,
                hints=hints,
                reference_secret=reference_secret,
            )
            if reference_secret is not None
            else {}
        )
        models = [
            replace(model, auto_paid_months=auto_paid[model.schedule_id])
            if model.schedule_id in auto_paid
            else model
            for model in schedules
        ]
        has_open_accounts = bool(account_timestamps)
        reminders = evaluate_mortgage_reminders(
            owner, evaluation_date, models,
            ledger_as_of=ledger_as_of,
            has_open_accounts=has_open_accounts,
        )
        forecast_view = forecast_mod.evaluate_forecast(
            owner=owner,
            evaluation_date=evaluation_date,
            months=months,
            currency=currency,
            account_timestamps=account_timestamps,
            excluded_accounts=excluded_accounts,
            schedules=models,
            hints=hints,
            snapshot_digest=snapshot_digest,
            schedules_version=schedules_version,
            include_schedule_links=False,
            include_late_paid_links=True,
            reference_secret=reference_secret,
            closed_ledger_as_of=None if has_open_accounts else ledger_as_of,
        )
        linked_insurance_by_schedule, matched_installments_by_schedule, unlinked = _match_and_partition_series(
            owner=owner,
            evaluation_date=evaluation_date,
            currency=currency,
            account_timestamps=account_timestamps,
            schedules=models,
            hints=hints,
            reference_secret=reference_secret,
        )
    except (MortgageLimitError, forecast_mod.ForecastLimitError):
        raise LoansLimitError() from None
    except (MortgageInputError, forecast_mod.ForecastDataError):
        raise LoansDataError() from None

    reminders_by_id = {item.schedule_id: item for item in reminders}
    upcoming_by_schedule: dict[str, list[dict]] = defaultdict(list)
    upcoming_amounts_by_currency: dict[str, list[str]] = defaultdict(list)
    for month_row in forecast_view["months"]:
        month_name = month_row["month"]
        for item in month_row["items"]:
            if item["source"] != "mortgage" or item["schedule_id"] is None:
                continue
            upcoming_by_schedule[item["schedule_id"]].append({
                "month": month_name,
                "due_date": item["expected_date"],
                "amount": item["amount"],
                "currency": item["currency"],
                "past_due": item["past_due"],
            })
            upcoming_amounts_by_currency[item["currency"]].append(item["amount"])

    loan_rows: list[dict] = []
    for model in models:
        if currency is not None and model.currency != currency:
            continue
        reminder = reminders_by_id.get(model.schedule_id)
        loan_rows.append({
            "schedule_id": model.schedule_id,
            "label": forecast_mod._bounded_label(model.label),
            "amount": core.canonical_money(model.amount),
            "currency": model.currency,
            "due_day": model.due_day,
            "start_date": model.start_date,
            "end_date": model.end_date,
            "enabled": model.enabled,
            "next_due_date": None if reminder is None else reminder.due_date,
            "days_until_due": None if reminder is None else reminder.days_until_due,
            "status": "disabled" if reminder is None else reminder.status,
            "paid_months": sorted(model.paid_months),
            "auto_paid_months": sorted(model.auto_paid_months),
            "upcoming_installments": upcoming_by_schedule.get(model.schedule_id, []),
            "linked_insurance": linked_insurance_by_schedule.get(model.schedule_id, []),
            "matched_installments": matched_installments_by_schedule.get(model.schedule_id, []),
        })

    totals_by_currency = [
        {
            "currency": curr,
            "upcoming_installment_count": len(amounts),
            "upcoming_installments_total": core.sum_money(amounts),
        }
        for curr, amounts in sorted(upcoming_amounts_by_currency.items())
    ]

    return {
        "evaluation_date": evaluation_date,
        "evaluation_timezone": "UTC",
        "ledger_as_of": ledger_as_of,
        "freshness_stale": forecast_view["freshness_stale"],
        "stale_account_ids": forecast_view["stale_account_ids"],
        "horizon_months": months,
        "currency": currency,
        "principal_balance_available": False,
        "principal_balance_note": PRINCIPAL_BALANCE_NOTE,
        "loans": loan_rows,
        "unlinked_loan_series": unlinked,
        "totals_by_currency": totals_by_currency,
    }


__all__ = [
    "LoansDataError",
    "LoansInputError",
    "LoansLimitError",
    "PRINCIPAL_BALANCE_NOTE",
    "evaluate_loans",
    "validate_loans_query",
]
