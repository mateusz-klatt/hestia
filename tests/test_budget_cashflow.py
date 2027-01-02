"""Daily single-currency cashflow projection unit and snapshot tests (#597). Synthetic data only."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import unittest
from unittest import mock

from hestia import db
from hestia.budget import analytics_views, cashflow, forecast, month_budget
from hestia.budget.analytics_core import AnalyticsError
from hestia.budget.config import BudgetConfigError
from hestia.budget.mortgage_reminders import MortgageSchedule
from hestia.budget.recurring import RecurringHint, RecurringOccurrence
from tests.test_budget_analytics_views import ProjectionCase, identity

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc).timestamp()
MID_MONTH_NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc).timestamp()
PASS_THROUGH = month_budget.PassThroughSettings(rent_category_id="rent", mortgage_category_id="mortgage")
SETTINGS = month_budget.MonthBudgetSettings(
    income_category_ids=("salary", "benefit"), pass_through=PASS_THROUGH, income_window_start_day=18,
)
CATEGORIES = [
    {"id": "salary", "name": "Salary"},
    {"id": "benefit", "name": "Benefit"},
    {"id": "rent", "name": "Rent"},
    {"id": "mortgage", "name": "Mortgage"},
    {"id": "groceries", "name": "Groceries"},
]


def _balance(kind: str, amount: str, currency: str = "PLN", reference_date: str | None = None) -> dict:
    return {
        "name": kind,
        "balance_type": kind,
        "balance_amount": {"amount": amount, "currency": currency},
        "reference_date": reference_date,
    }


def _account(
    identifier: str = "acc-cur",
    kind: str = "current",
    balances=(),
    *,
    now: float = NOW,
    currency: str | None = "PLN",
    **changes,
) -> dict:
    fetched_at = changes.get("fetched_at", now - 3600)
    tx_fetched_at = changes.get("transactions_fetched_at", fetched_at)
    eval_day = month_budget.warsaw_date(now)[0]
    default_coverage = (
        {
            "balances_at": float(fetched_at),
            "transactions_at": float(tx_fetched_at),
            "date_from": "2026-09-01",
            "date_to": eval_day,
        }
        if isinstance(fetched_at, (int, float)) and isinstance(tx_fetched_at, (int, float))
        else None
    )
    return {
        "id": identifier,
        "kind": kind,
        "balances": list(balances),
        "bank_name": "Example Bank",
        "product": "Account",
        "currency": currency,
        "masked_suffix": "0001",
        "fetched_at": fetched_at,
        "transactions_fetched_at": tx_fetched_at,
        "ledger_coverage": default_coverage,
        "credit_limit": None,
        "holder": None,
        "unresolved": [],
        **changes,
    }


def _tx(
    ref: str,
    amount: str,
    posted: str,
    *,
    account_id: str = "acc-cur",
    currency: str = "PLN",
    direction: str = "CRDT",
    kind: str = "income",
    category_id: str | None = "salary",
    debtor_name: str | None = "Synthetic Employer",
) -> dict:
    return {
        "account_id": account_id,
        "entry_reference": ref,
        "metadata": None if debtor_name is None else {"debtor_name": debtor_name},
        "effective": {"kind": kind, "category_id": category_id},
        "payload": {
            "amount": amount,
            "currency": currency,
            "credit_debit_indicator": direction,
            "booking_date": posted,
            "value_date": None,
            "transaction_date": posted,
            "remittance_information": ["Synthetic item"],
        },
    }


def _schedule(
    schedule_id: str = "mort-1",
    *,
    due_day: int = 25,
    amount: str = "2000.00",
    currency: str = "PLN",
    start_date: str = "2026-10-01",
    end_date: str | None = None,
    paid_months: tuple[str, ...] = ("2026-10", "2026-11"),
    enabled: bool = True,
    match_references: list[dict[str, str]] | None = None,
) -> MortgageSchedule:
    return MortgageSchedule(
        owner="alice",
        schedule_id=schedule_id,
        label="Home Mortgage",
        amount=amount,
        currency=currency,
        due_day=due_day,
        start_date=start_date,
        destination_kind="owner_inbox",
        end_date=end_date,
        enabled=enabled,
        paid_months=frozenset(paid_months),
        match_references=match_references,
    )


def _hint(
    label: str = "Streaming Plan",
    *,
    amount: str = "49.99",
    currency: str = "PLN",
    last_date: str = "2026-11-24",
    cadence: str = "monthly",
) -> RecurringHint:
    occ1 = RecurringOccurrence("acc-cur", "r1", "2026-09-24", "1" * 64)
    occ2 = RecurringOccurrence("acc-cur", "r2", "2026-10-24", "2" * 64)
    occ3 = RecurringOccurrence("acc-cur", "r3", last_date, "3" * 64)
    return RecurringHint(
        label=label,
        normalized_label=label.casefold(),
        label_source="counterparty_name",
        amount=amount,
        currency=currency,
        cadence=cadence,
        occurrence_count=3,
        distinct_months=3,
        first_date="2026-09-24",
        last_date=last_date,
        min_gap_days=30,
        max_gap_days=31,
        account_ids=("acc-cur",),
        evidence=(occ1, occ2, occ3),
    )


def _evaluate(
    *,
    now: float = NOW,
    accounts=None,
    transactions=(),
    settings=SETTINGS,
    account_timestamps=None,
    excluded_accounts: int = 0,
    schedules=(),
    hints=(),
    identities=None,
    transfers=(),
    scan_limited: bool = False,
    baselines=(),
    reference_secret: bytes | None = None,
    currency: str | None = None,
    horizon_days: int = 30,
    include_credit_card_debt: bool = False,
    include_category_baselines: bool = False,
    scenarios=(),
) -> dict:
    if accounts is None:
        accounts = [_account(balances=[_balance("ITAV", "5000.00"), _balance("ITBD", "5200.00")], now=now)]
    if account_timestamps is None:
        account_timestamps = {row["id"]: (now - 3600, now - 3600) for row in accounts}
    return cashflow.evaluate_cashflow_projection(
        owner="alice",
        evaluated_at=now,
        accounts=accounts,
        transactions=transactions,
        categories=CATEGORIES,
        settings=settings,
        account_timestamps=account_timestamps,
        excluded_accounts=excluded_accounts,
        schedules=schedules,
        hints=hints,
        snapshot_digest="a" * 64,
        schedules_version="b" * 64,
        identities=identities,
        transfers=transfers,
        scan_limited=scan_limited,
        baselines=baselines,
        reference_secret=reference_secret,
        currency=currency,
        horizon_days=horizon_days,
        include_credit_card_debt=include_credit_card_debt,
        include_category_baselines=include_category_baselines,
        scenarios=scenarios,
    )


class CashflowPureTests(unittest.TestCase):
    def test_parse_cashflow_arguments_validates_types_bounds_and_scenarios(self):
        self.assertEqual(
            cashflow.parse_cashflow_arguments(None),
            {
                "currency": None,
                "horizon_days": 30,
                "include_credit_card_debt": False,
                "include_category_baselines": False,
                "scenarios": (),
            },
        )
        parsed = cashflow.parse_cashflow_arguments({
            "currency": "PLN",
            "horizon_days": 14.0,
            "include_credit_card_debt": True,
            "include_category_baselines": True,
            "scenarios": [
                {"label": " Tax refund ", "direction": "inflow", "date": "2026-12-22", "amount": "150.50"},
                {
                    "label": "Annual service",
                    "direction": "outflow",
                    "date": "2026-12-28",
                    "amount": "80",
                    "status": "verified",
                },
            ],
        })
        self.assertEqual(parsed["horizon_days"], 14)
        self.assertEqual(parsed["scenarios"][0]["status"], "planned")
        self.assertEqual(parsed["scenarios"][0]["label"], "Tax refund")
        self.assertEqual(parsed["scenarios"][1]["amount"], "80")

        bad_inputs = [
            "not-a-dict",
            {"unknown": 1},
            {"currency": "pln"},
            {"currency": 123},
            {"horizon_days": 0},
            {"horizon_days": 91},
            {"horizon_days": True},
            {"horizon_days": 12.5},
            {"horizon_days": 1e20},
            {"include_credit_card_debt": 1},
            {"include_category_baselines": "yes"},
            {"scenarios": "not-a-list"},
            {"scenarios": [123]},
            {"scenarios": [{"label": "x", "direction": "inflow", "date": "2026-12-20"}]},
            {"scenarios": [{"label": "x", "direction": "inflow", "date": "2026-12-20", "amount": "10", "extra": 1}]},
            {"scenarios": [{"label": "   ", "direction": "inflow", "date": "2026-12-20", "amount": "10"}]},
            {"scenarios": [{"label": "bad\x07", "direction": "inflow", "date": "2026-12-20", "amount": "10"}]},
            {"scenarios": [{"label": "x" * 129, "direction": "inflow", "date": "2026-12-20", "amount": "10"}]},
            {"scenarios": [{"label": "x", "direction": "sideways", "date": "2026-12-20", "amount": "10"}]},
            {"scenarios": [{"label": "x", "direction": "inflow", "date": 20261220, "amount": "10"}]},
            {"scenarios": [{"label": "x", "direction": "inflow", "date": "1899-12-20", "amount": "10"}]},
            {"scenarios": [{"label": "x", "direction": "inflow", "date": "2026-02-29", "amount": "10"}]},
            {"scenarios": [{"label": "x", "direction": "inflow", "date": "2026-12-20", "amount": 10}]},
            {"scenarios": [{"label": "x", "direction": "inflow", "date": "2026-12-20", "amount": "0"}]},
            {"scenarios": [{"label": "x", "direction": "inflow", "date": "2026-12-20", "amount": "-5"}]},
            {"scenarios": [{"label": "x", "direction": "inflow", "date": "2026-12-20", "amount": "1" * 81}]},
            {"scenarios": [{"label": "x", "direction": "inflow", "date": "2026-12-20", "amount": "10", "status": "bad"}]},
            {
                "scenarios": [
                    {"label": f"s{i}", "direction": "outflow", "date": "2026-12-20", "amount": "1"}
                    for i in range(cashflow.MAX_SCENARIOS + 1)
                ],
            },
        ]
        for raw in bad_inputs:
            with self.subTest(raw=raw), self.assertRaises(cashflow.CashflowInputError):
                cashflow.parse_cashflow_arguments(raw)

        for out_of_window in ("2026-12-18", "2027-01-18"):
            with self.subTest(day=out_of_window), self.assertRaises(cashflow.CashflowInputError):
                _evaluate(
                    horizon_days=10,
                    scenarios=({"label": "Out", "direction": "outflow", "date": out_of_window, "amount": "10",
                                "status": "planned"},),
                )

    def test_invariant_1_internal_transfers_and_non_income_credits_never_inflate_inflows(self):
        own_b_ident = identity("PL27114020040000300201355387")
        txs = [
            # Prior-window cross-month transfer credit and refund/unclassified/future/zero/foreign rows:
            _tx("tr-1", "4000.00", "2026-12-01", kind="transfer", category_id="salary"),
            # Suggested/identity-matched unaccepted own-account transfer categorized as income -> excluded!
            {
                **_tx("tr-sug", "3500.00", "2026-12-01", kind="income", category_id="salary"),
                "transfer": {"status": "suggested"},
                "metadata": {"debtor_name": "Own B", "debtor_accounts": [own_b_ident]},
            },
            # Review/ambiguous transfer candidate categorized as income -> excluded + unresolved_transfer_candidates!
            {
                **_tx("tr-rev", "1200.00", "2026-12-02", kind="income", category_id="salary"),
                "transfer": {"status": "review"},
            },
            # Future-accepted transfer leg outside evaluation_date:
            {
                **_tx("tr-fut-inc", "900.00", "2026-12-03", kind="transfer", category_id="salary"),
                "base_effective": {"kind": "income", "category_id": "salary"},
            },
            {
                **_tx("tr-fut-exp", "100.00", "2026-12-03", kind="transfer", category_id="groceries"),
                "base_effective": {"kind": "refund", "category_id": "groceries"},
            },
            _tx("rf-1", "300.00", "2026-11-25", kind="refund", category_id="salary"),
            _tx("uc-1", "500.00", "2026-11-26", kind="unclassified_credit", category_id=None),
            _tx("db-1", "200.00", "2026-11-26", direction="DBIT", kind="expense", category_id="groceries"),
            _tx("fx-1", "900.00", "2026-11-26", currency="EUR", kind="income", category_id="salary"),
            _tx("fu-1", "900.00", "2026-12-25", kind="income", category_id="salary"),
            _tx("zr-1", "0.00", "2026-11-26", kind="income", category_id="salary"),
        ]
        future_transfers = [
            {
                "status": "accepted",
                "debit": {"account_id": "acc-cur", "entry_reference": "d-1", "date": "2026-12-25"},
                "credit": {"account_id": "acc-cur", "entry_reference": "tr-fut-inc", "date": "2026-12-03"},
            },
            {
                "status": "accepted",
                "debit": {"account_id": "acc-cur", "entry_reference": "d-2", "date": "2026-12-25"},
                "credit": {"account_id": "acc-cur", "entry_reference": "tr-fut-exp", "date": "2026-12-03"},
            },
        ]
        result = _evaluate(
            transactions=txs,
            identities={"acc-cur": [identity("PL61109010140000071219812874")], "acc-b": [own_b_ident]},
            transfers=future_transfers,
            horizon_days=15,
        )
        self.assertEqual(result["summary"]["total_inflows"], "0")
        self.assertIn("pending_transfer_candidates", result["freshness"]["reasons"])
        self.assertIn("unresolved_transfer_candidates", result["freshness"]["reasons"])
        self.assertIn("missing_prior_income_history", result["freshness"]["reasons"])

        # scan_limited on real income marks transfer_scan_limited:
        scan_res = _evaluate(
            transactions=[_tx("sal-prev", "4000.00", "2026-11-20", category_id="salary")],
            scan_limited=True,
            horizon_days=5,
        )
        self.assertIn("transfer_scan_limited", scan_res["freshness"]["reasons"])
        self.assertTrue(scan_res["freshness"]["incomplete"])

    def test_invariant_2_pending_holds_savings_and_card_debt_follow_559_rules(self):
        accounts = [
            _account("cur", "current", [_balance("ITBD", "5000.00"), _balance("ITAV", "4600.00")]),
            _account("sav", "savings", [_balance("ITAV", "12000.00")]),
            _account(
                "card",
                "credit_card",
                [_balance("ITAV", "1500.00"), _balance("ITBD", "0.00")],
                credit_limit={"amount": "2000.00", "currency": "PLN"},
            ),
        ]
        default_view = _evaluate(accounts=accounts, settings=None, horizon_days=5)
        pos = default_view["starting_position"]
        self.assertEqual(pos["basis"], "current_available")
        self.assertEqual(pos["starting_balance"], "4600")
        self.assertEqual(pos["current_available"], "4600")
        self.assertEqual(pos["savings_available"], "12000")
        self.assertEqual(pos["card_debt"], "500")
        self.assertEqual(pos["after_cards"], "4100")
        self.assertEqual(pos["pending_holds_already_deducted"], "400")
        self.assertEqual(default_view["days"][0]["opening_balance"], "4600")
        self.assertEqual(default_view["freshness"]["status"], "complete")
        self.assertIn("income_unconfigured", default_view["freshness"]["reasons"])

        after_cards_view = _evaluate(
            accounts=accounts,
            settings=month_budget.MonthBudgetSettings(income_category_ids=(), pass_through=None),
            horizon_days=5,
            include_credit_card_debt=True,
        )
        # Savings-account or closed-account income history NEVER inflates spendable current-account inflows:
        sav_txs = [
            _tx("sav-sal", "7000.00", "2026-11-20", account_id="sav", category_id="salary"),
            _tx("closed-sal", "5000.00", "2026-11-20", account_id="closed-acc", category_id="salary"),
        ]
        no_sav_inflow = _evaluate(accounts=accounts, transactions=sav_txs, horizon_days=15)
        self.assertEqual(no_sav_inflow["summary"]["total_inflows"], "0")

    def test_invariant_3_already_booked_income_is_not_double_counted_and_future_windows_project(self):
        # Evaluated on 2026-12-19 (start_day=18 -> already inside 2027-01 income window!).
        # 2026-12 salary was booked on 2026-11-20; 2027-01 salary was ALREADY booked early on 2026-12-18!
        txs = [
            _tx("sal-dec", "6000.00", "2026-11-20", category_id="salary"),
            _tx("sal-jan-early", "6000.00", "2026-12-18", category_id="salary"),
            _tx("ben-nov", "800.00", "2026-10-25", category_id="benefit"),
            _tx("ben-dec", "800.00", "2026-11-25", category_id="benefit"),
            _tx("rent-nov", "2200.00", "2026-11-05", category_id="rent"),
            _tx("rent-dec", "2200.00", "2026-12-05", category_id="rent"),
        ]
        # Over 40 days (2026-12-19 .. 2027-01-27):
        # - 2027-01 salary (6000) is ALREADY in available -> 0 inflow on 2026-12-20!
        # - 2027-02 salary (6000) is NOT booked yet -> projected on 2027-01-20!
        # - 2027-01 benefit (800) is NOT booked yet -> projected on 2026-12-25!
        # - 2027-02 benefit (800) is NOT booked yet -> projected on 2027-01-25!
        # - 2026-12 rent (2200) is ALREADY booked on 2026-12-05 -> 0 inflow in Dec!
        # - 2027-01 rent (2200) is NOT booked yet -> projected on 2027-01-05!
        result = _evaluate(transactions=txs, horizon_days=40)
        self.assertEqual(result["freshness"]["status"], "complete")
        self.assertEqual(result["starting_position"]["for_later_income_included"], "6000")
        inflow_events = [
            (day["date"], ev["category_id"], ev["budget_period"], ev["amount"])
            for day in result["days"]
            for ev in day["events"]
            if ev["direction"] == "inflow"
        ]
        self.assertEqual(
            inflow_events,
            [
                ("2026-12-25", "benefit", "2027-01", "800"),
                ("2027-01-05", "rent", "2027-01", "2200"),
                ("2027-01-20", "salary", "2027-02", "6000"),
                ("2027-01-25", "benefit", "2027-02", "800"),
            ],
        )

    def test_expected_inflow_edge_cases_partial_undated_past_due_and_far_horizon(self):
        # Evaluated mid-month on 2026-12-10 (current_period="2026-12", start_day=18 -> window 2026-11-18..2026-12-17):
        # - salary: 2 reference credits in 2026-11 (Employer A on day 20, Employer B on day 5 -> 2026-12-05);
        #   only Employer A booked so far in 2026-12 -> partial, AND Employer B (due 2026-12-05 < 2026-12-10) is
        #   overdue -> kept out of day-0 liquidity in unscheduled_inflows, while BOTH Employer A (2026-12-20) and
        #   Employer B (2027-01-05) are preserved in 2027-01 (no partial-window shadowing)!
        # - benefit: 2 reference credits on different days without debtor -> undated expected_date=None!
        # - rent: 2 reference credits in 2026-11 on different days -> undated expected_date=None!
        txs = [
            _tx("s1", "3000.00", "2026-10-20", category_id="salary", debtor_name="Employer A"),
            _tx("s2", "2000.00", "2026-11-05", category_id="salary", debtor_name="Employer B"),
            _tx("s1-cur", "3000.00", "2026-11-20", category_id="salary", debtor_name="Employer A"),
            _tx("b1", "400.00", "2026-10-22", category_id="benefit", debtor_name=None),
            _tx("b2", "500.00", "2026-11-12", category_id="benefit", debtor_name=None),
            _tx("r1", "1000.00", "2026-11-03", category_id="rent", debtor_name=None),
            _tx("r2", "1200.00", "2026-11-10", category_id="rent", debtor_name=None),
        ]
        partial_res = _evaluate(now=MID_MONTH_NOW, transactions=txs, horizon_days=30)
        self.assertIn("partial_expected_income", partial_res["freshness"]["reasons"])
        self.assertIn("undated_expected_income", partial_res["freshness"]["reasons"])
        self.assertIn("overdue_expected_income", partial_res["freshness"]["reasons"])
        self.assertTrue(partial_res["freshness"]["incomplete"])
        # Day 0 does NOT optimistically assume overdue Employer B arrived today:
        day0_inflows = [ev for ev in partial_res["days"][0]["events"] if ev["direction"] == "inflow"]
        self.assertEqual(day0_inflows, [])
        overdue_unsched = [u for u in partial_res["unscheduled_inflows"] if u["past_due"]]
        self.assertEqual(len(overdue_unsched), 1)
        self.assertEqual(overdue_unsched[0]["expected_date"], "2026-12-05")
        self.assertEqual(overdue_unsched[0]["original_expected_date"], "2026-12-05")
        # Both Employer A (2026-12-20) and Employer B (2027-01-05) still project in 2027-01:
        dated_salaries = [
            (day["date"], ev["budget_period"], ev["amount"])
            for day in partial_res["days"]
            for ev in day["events"]
            if ev["direction"] == "inflow" and ev["category_id"] == "salary"
        ]
        self.assertEqual(
            dated_salaries,
            [("2026-12-20", "2027-01", "3000"), ("2027-01-05", "2027-01", "2000")],
        )

        # Past-due rent in current month goes to unscheduled_inflows (overdue_expected_income), not day 0:
        past_rent_txs = [
            _tx("sal-cur-only", "5000.00", "2026-11-20", category_id="salary"),
            _tx("rent-prev", "1800.00", "2026-11-05", category_id="rent"),
            _tx("ben-prev", "500.00", "2026-11-15", category_id="benefit"),
        ]
        short_res = _evaluate(now=MID_MONTH_NOW, transactions=past_rent_txs, horizon_days=2)
        self.assertEqual(short_res["days"][0]["events"], [])
        self.assertEqual(short_res["unscheduled_inflows"][0]["source"], "expected_rent")
        self.assertTrue(short_res["unscheduled_inflows"][0]["past_due"])
        self.assertEqual(short_res["unscheduled_inflows"][0]["original_expected_date"], "2026-12-05")

        # Rent expected after short horizon end_date is omitted; current-month-only rent projects into next month:
        late_rent_res = _evaluate(
            now=MID_MONTH_NOW,
            transactions=[_tx("rent-prev-late", "1800.00", "2026-11-25", category_id="rent")],
            horizon_days=2,
        )
        self.assertEqual(late_rent_res["summary"]["total_inflows"], "0")

        early_only_next = _evaluate(
            now=NOW,
            transactions=[
                _tx("sal-jan-only", "4500.00", "2026-12-18", category_id="salary"),
                _tx("rent-dec-only", "1900.00", "2026-12-06", category_id="rent"),
            ],
            horizon_days=40,
        )
        self.assertEqual(early_only_next["freshness"]["status"], "incomplete")
        self.assertIn("missing_prior_income_history", early_only_next["freshness"]["reasons"])
        jan_feb_inflows = [
            (day["date"], ev["source"], ev["budget_period"], ev["amount"])
            for day in early_only_next["days"]
            for ev in day["events"]
            if ev["direction"] == "inflow"
        ]
        self.assertEqual(
            jan_feb_inflows,
            [
                ("2027-01-06", "expected_rent", "2027-01", "1900"),
                ("2027-01-18", "expected_income", "2027-02", "4500"),
            ],
        )

        # Partial rent receipts: 2 prior-month payers, only Tenant A paid in 2026-12 -> Tenant B still projected!
        two_tenant_rent = _evaluate(
            now=MID_MONTH_NOW,
            settings=month_budget.MonthBudgetSettings(
                income_category_ids=(), pass_through=PASS_THROUGH, income_window_start_day=1,
            ),
            transactions=[
                _tx("rent-a-nov", "1100.00", "2026-11-05", category_id="rent", debtor_name="Tenant A"),
                _tx("rent-b-nov", "1300.00", "2026-11-18", category_id="rent", debtor_name="Tenant B"),
                _tx("rent-a-dec", "1100.00", "2026-12-05", category_id="rent", debtor_name="Tenant A"),
            ],
            horizon_days=15,
        )
        dec18_rent = [
            (day["date"], ev["source"], ev["amount"])
            for day in two_tenant_rent["days"]
            for ev in day["events"]
            if ev["direction"] == "inflow"
        ]
        self.assertEqual(dec18_rent, [("2026-12-18", "expected_rent", "1300")])

    def test_invariant_4_multi_currency_is_never_mixed_and_fallback_currency_resolves_cleanly(self):
        accounts = [
            _account("pln", "current", [_balance("ITAV", "1000.00", "PLN")], currency="PLN"),
            _account("eur", "current", [_balance("ITAV", "500.00", "EUR")], currency="EUR"),
        ]
        with self.assertRaises(cashflow.CashflowInputError):
            _evaluate(accounts=accounts, currency=None)

        eur_only = _evaluate(accounts=accounts, currency="EUR", settings=None, horizon_days=3)
        self.assertEqual(eur_only["currency"], "EUR")
        self.assertEqual(eur_only["starting_position"]["starting_balance"], "500")

        # Unrelated EUR, savings-account, future-dated, or ancient transfer candidates never degrade a complete PLN run:
        unrelated_accs = [
            _account("acc-cur", "current", [_balance("ITAV", "1000.00", "PLN")], currency="PLN"),
            _account("acc-eur", "current", [_balance("ITAV", "500.00", "EUR")], currency="EUR"),
            _account("acc-sav", "savings", [_balance("ITAV", "800.00", "PLN")], currency="PLN"),
        ]
        complete_pln_with_eur_transfer = _evaluate(
            accounts=unrelated_accs,
            account_timestamps={
                "acc-cur": (NOW - 1800, NOW - 1800),
                "acc-eur": (NOW - 1800, NOW - 1800),
                "acc-sav": (NOW - 1800, NOW - 1800),
            },
            currency="PLN",
            settings=month_budget.MonthBudgetSettings(
                income_category_ids=("salary",), pass_through=None, income_window_start_day=18,
            ),
            transactions=[
                _tx("sal-dec", "5000.00", "2026-11-20", account_id="acc-cur", currency="PLN", category_id="salary"),
                _tx("sal-jan", "5000.00", "2026-12-18", account_id="acc-cur", currency="PLN", category_id="salary"),
                {
                    **_tx("eur-sug", "400.00", "2026-12-01", account_id="acc-eur", currency="EUR", category_id="salary"),
                    "transfer": {"status": "suggested"},
                },
                {
                    **_tx("sav-sug", "400.00", "2026-12-01", account_id="acc-sav", currency="PLN", category_id="salary"),
                    "transfer": {"status": "suggested"},
                },
                {
                    **_tx("fut-sug", "400.00", "2026-12-25", account_id="acc-cur", currency="PLN", category_id="salary"),
                    "transfer": {"status": "suggested"},
                },
                {
                    **_tx("old-sug", "400.00", "2025-01-05", account_id="acc-cur", currency="PLN", category_id="salary"),
                    "transfer": {"status": "suggested"},
                },
            ],
            horizon_days=5,
        )
        self.assertEqual(complete_pln_with_eur_transfer["freshness"]["status"], "complete")
        self.assertNotIn("pending_transfer_candidates", complete_pln_with_eur_transfer["freshness"]["reasons"])

        # Empty accounts fall back to sole active schedule/hint currency, or fail closed if empty/ambiguous:
        fallback_view = _evaluate(
            accounts=[],
            account_timestamps={},
            schedules=(
                _schedule("m-pln", currency="PLN"),
                _schedule("m-off", currency="EUR", enabled=False),
            ),
            settings=None,
            horizon_days=3,
        )
        self.assertEqual(fallback_view["currency"], "PLN")
        self.assertIn("no_current_account_in_currency", fallback_view["freshness"]["reasons"])

        for bad_schedules in ((), (_schedule("m1", currency="PLN"), _schedule("m2", currency="EUR"))):
            with self.subTest(schedules=bad_schedules), self.assertRaises(cashflow.CashflowInputError):
                _evaluate(accounts=[], account_timestamps={}, schedules=bad_schedules, settings=None)

    def test_invariant_5_stale_and_incomplete_flags_surface_every_degraded_condition(self):
        # 1. Stale balance / stale transaction sync without missing data -> status == "stale"
        stale_acc = _account("cur", "current", [_balance("ITAV", "1000.00")], fetched_at=NOW - 86400)
        stale_res = _evaluate(
            accounts=[stale_acc],
            account_timestamps={"cur": (NOW - 800000, NOW - 800000)},
            settings=None,
            horizon_days=3,
        )
        self.assertEqual(stale_res["freshness"]["status"], "stale")
        self.assertTrue(stale_res["freshness"]["stale"])
        self.assertFalse(stale_res["freshness"]["incomplete"])
        self.assertIn("stale_account_balance", stale_res["freshness"]["reasons"])
        self.assertIn("stale_transaction_sync", stale_res["freshness"]["reasons"])

        # 2. Missing or short ledger_coverage mid-month (outside later-income window!) -> flagged incomplete!
        no_cov = _account(
            "cur-nocov", "current", [_balance("ITAV", "1000.00")], now=MID_MONTH_NOW, ledger_coverage=None,
        )
        nocov_res = _evaluate(now=MID_MONTH_NOW, accounts=[no_cov], settings=None, horizon_days=2)
        self.assertEqual(nocov_res["freshness"]["status"], "incomplete")
        self.assertIn("missing_ledger_coverage", nocov_res["freshness"]["reasons"])

        for acct_id, date_from, date_to in (
            ("cur-mid-short-start", "2026-12-01", "2026-12-10"),
            ("cur-mid-short-end", "2026-11-01", "2026-12-09"),
        ):
            mid_short_cov = _account(
                acct_id,
                "current",
                [_balance("ITAV", "1000.00", "PLN", "2026-12-10")],
                now=MID_MONTH_NOW,
                ledger_coverage={
                    "balances_at": float(MID_MONTH_NOW - 3600),
                    "transactions_at": float(MID_MONTH_NOW - 3600),
                    "date_from": date_from,
                    "date_to": date_to,
                },
            )
            mid_short_res = _evaluate(now=MID_MONTH_NOW, accounts=[mid_short_cov], horizon_days=2)
            self.assertEqual(mid_short_res["freshness"]["status"], "incomplete")
            self.assertIn("incomplete_ledger_coverage_window", mid_short_res["freshness"]["reasons"])

        # 3. Unaligned coverage timestamps, incomplete later-income coverage, unresolved rows, unknown currency/kind,
        # unavailable current/savings, missing card limit, excluded accounts, and secondary foreign balance:
        unaligned_cov = {
            "balances_at": float(NOW - 3600),
            "transactions_at": float(NOW - 7200),
            "date_from": "2026-12-19",
            "date_to": "2026-12-19",
        }
        short_later_cov = {
            "balances_at": float(NOW - 3600),
            "transactions_at": float(NOW - 3600),
            "date_from": "2026-12-19",
            "date_to": "2026-12-19",
        }
        degraded_accounts = [
            _account(
                "cur-unaligned",
                "current",
                [_balance("ITAV", "500.00")],
                transactions_fetched_at=NOW - 7200,
                ledger_coverage=unaligned_cov,
                unresolved=[{"credit_debit_indicator": "DBIT", "booking_date": "2026-12-19", "currency": "PLN"}],
            ),
            _account("cur-short-cov", "current", [_balance("ITAV", "200.00")], ledger_coverage=short_later_cov),
            _account("cur-unavail", "current", [], fetched_at=None, ledger_coverage=None),
            _account("sav-unavail", "savings", []),
            _account("card-nolimit", "credit_card", [_balance("ITAV", "300.00")]),
            _account("other-kind", "other", [_balance("ITAV", "50.00")]),
            _account("unk-kind", "unknown", [_balance("ITAV", "100.00")]),
            _account(
                "unk-cur-current",
                "current",
                [_balance("ITAV", "10.00", "PLN"), _balance("ITAV", "20.00", "EUR")],
                currency=None,
            ),
            _account(
                "unk-cur-card",
                "credit_card",
                [_balance("ITAV", "10.00", "PLN"), _balance("ITAV", "20.00", "EUR")],
                currency=None,
            ),
            _account(
                "unk-cur-sav",
                "savings",
                [_balance("ITAV", "10.00", "PLN"), _balance("ITAV", "20.00", "EUR")],
                currency=None,
            ),
        ]
        degraded = _evaluate(
            accounts=degraded_accounts,
            transactions=[_tx("sal-prev", "3000.00", "2026-11-20")],
            excluded_accounts=1,
            currency="PLN",
            horizon_days=3,
        )
        self.assertEqual(degraded["freshness"]["status"], "incomplete")
        for expected_reason in (
            "excluded_accounts_present",
            "unresolved_transactions_present",
            "unaligned_balance_and_ledger_sync",
            "incomplete_later_income_coverage",
            "unavailable_current_balance",
            "unavailable_savings_balance",
            "missing_credit_card_limit_or_balance",
            "unconfirmed_account_kind",
            "account_currency_unknown",
        ):
            self.assertIn(expected_reason, degraded["freshness"]["reasons"])

        # Secondary balance in target currency on a foreign-primary account marks multi_currency_account_balance:
        multi_acc = [
            _account("pln-main", "current", [_balance("ITAV", "1000.00", "PLN")], currency="PLN"),
            _account(
                "eur-with-pln-itbd",
                "current",
                [_balance("ITAV", "100.00", "EUR"), _balance("ITBD", "50.00", "PLN")],
                currency="EUR",
            ),
        ]
        multi_res = _evaluate(accounts=multi_acc, currency="PLN", settings=None, horizon_days=2)
        self.assertIn("multi_currency_account_balance", multi_res["freshness"]["reasons"])
        self.assertIsNone(multi_res["starting_position"]["after_cards"])

    def test_invariant_6_advisory_flags_shortfall_timeline_overdue_mortgage_and_baselines(self):
        from hestia.budget import loan_references

        accounts = [_account("cur", "current", [_balance("ITAV", "1000.00")])]
        # Unpaid PRIOR-month Nov mortgage (due 2026-11-10) + unpaid Dec mortgage (due 2026-12-10) + auto-paid schedule
        overdue_mortgage = _schedule(
            "mort-overdue", due_day=10, amount="350.00", start_date="2026-10-15",
            end_date="2027-01-15", paid_months=("2026-10",),
        )
        disabled_foreign = _schedule("mort-off", currency="EUR", enabled=False)
        ref_secret = b"cashflow-ref-secret"
        ref_cand = loan_references.loan_reference_candidates(
            "RATA KREDYTU NR KRD/2024/554433", owner="alice", secret=ref_secret,
        )[0]
        auto_paid_sched = _schedule(
            "mort-auto", due_day=24, amount="400.00", start_date="2026-09-01",
            paid_months=("2026-09", "2026-10"),
            match_references=[{"hash": ref_cand["hash"], "last4": ref_cand["last4"]}],
        )
        auto_paid_hint = _hint("RATA KREDYTU NR KRD/2024/554433", amount="400.00", last_date="2026-11-24")
        recurring = _hint("Cloud Backup", amount="200.00", last_date="2026-11-22")
        baseline = forecast.CategoryBaseline(
            category_id="groceries",
            name="Groceries",
            currency="PLN",
            monthly_amounts=("310.00", "310.00", "310.00"),
            typical_day=28,
            current_spend="0",
            account_ids=frozenset({"cur"}),
            last_observed_date="2026-11-28",
        )
        scenarios = (
            {"label": "Emergency repair", "direction": "outflow", "date": "2026-12-23", "amount": "500.00",
             "status": "planned"},
            {"label": "Confirmed reimbursement", "direction": "inflow", "date": "2026-12-26", "amount": "1300.00",
             "status": "verified"},
        )
        projected = _evaluate(
            accounts=accounts,
            account_timestamps={"acc-cur": (NOW - 1800, NOW - 1800), "cur": (NOW - 1800, NOW - 1800)},
            settings=None,
            schedules=(overdue_mortgage, disabled_foreign, auto_paid_sched),
            hints=(recurring, auto_paid_hint),
            baselines=(baseline,),
            reference_secret=ref_secret,
            include_category_baselines=True,
            horizon_days=15,
            scenarios=scenarios,
        )
        self.assertTrue(projected["advisory"])
        self.assertFalse(projected["scenario_guarantee"])
        self.assertIn("overdue_prior_month_schedules", projected["freshness"]["reasons"])
        self.assertTrue(projected["freshness"]["incomplete"])
        day0_events = projected["days"][0]["events"]
        # Both unpaid 2026-11-10 (350) and unpaid 2026-12-10 (350) appear on day 0 (total 700),
        # while 2026-11 of mort-auto was satisfied by auto_paid_months (and its Dec 24 instalment falls on Dec 24):
        self.assertEqual(
            [(ev["schedule_id"], ev["original_due_date"], ev["amount"]) for ev in day0_events],
            [("mort-overdue", "2026-11-10", "350"), ("mort-overdue", "2026-12-10", "350")],
        )
        # Baseline on 2026-12-28 (typical_day=28):
        dec28 = next(day for day in projected["days"] if day["date"] == "2026-12-28")
        self.assertEqual(dec28["events"][0]["basis"], "baseline_estimate")
        # Shortfall begins on 2026-12-23 (1000 - 700 - 200 - 500 = -400), deepens on Dec 24 (-400 - 400 = -800),
        # and recovers on 2026-12-26 (+1300 -> +500):
        self.assertEqual(projected["summary"]["first_shortfall_date"], "2026-12-23")
        self.assertEqual(projected["summary"]["first_shortfall_amount"], "400")
        self.assertEqual(projected["summary"]["shortfall_dates"], ["2026-12-23", "2026-12-24", "2026-12-25"])
        self.assertEqual(projected["summary"]["min_balance"], "-800")
        self.assertEqual(projected["summary"]["min_balance_date"], "2026-12-24")
        self.assertEqual(projected["summary"]["ending_balance"], "190")

    def test_error_translations_in_pure_engine(self):
        with mock.patch.object(cashflow.money_mod, "evaluate_money", side_effect=month_budget.MonthLimitError()):
            with self.assertRaises(cashflow.CashflowLimitError):
                _evaluate(settings=None)
        with mock.patch.object(cashflow.money_mod, "evaluate_money", side_effect=month_budget.MonthDataError()):
            with self.assertRaises(cashflow.CashflowDataError):
                _evaluate(settings=None)
        with mock.patch.object(cashflow.forecast_mod, "evaluate_forecast", side_effect=forecast.ForecastLimitError()):
            with self.assertRaises(cashflow.CashflowLimitError):
                _evaluate(settings=None)
        with mock.patch.object(cashflow.forecast_mod, "evaluate_forecast", side_effect=forecast.ForecastDataError()):
            with self.assertRaises(cashflow.CashflowDataError):
                _evaluate(settings=None)
        max_str = "9" * month_budget.MAX_AGGREGATE_CHARS
        with self.assertRaises(cashflow.CashflowLimitError):
            cashflow._checked_sum((max_str, max_str))
        with self.assertRaises(cashflow.CashflowLimitError):
            cashflow._checked_sub(f"-{max_str}", max_str)

        # Prior overdue schedules and combined events strictly enforce MAX_CASHFLOW_EVENTS (4,368):
        many_old_schedules = tuple(
            _schedule(f"old-{idx}", due_day=10, start_date="2000-01-01", paid_months=())
            for idx in range(24)
        )
        with self.assertRaises(cashflow.CashflowLimitError):
            _evaluate(schedules=many_old_schedules, settings=None, horizon_days=1)

        with mock.patch.object(cashflow, "MAX_CASHFLOW_EVENTS", 1), self.assertRaises(cashflow.CashflowLimitError):
            _evaluate(
                settings=None,
                horizon_days=3,
                scenarios=(
                    {"label": "S1", "direction": "outflow", "date": "2026-12-19", "amount": "10.00", "status": "planned"},
                    {"label": "S2", "direction": "outflow", "date": "2026-12-20", "amount": "10.00", "status": "planned"},
                ),
            )

        # Inflow materialization aborts immediately inside _emit_inflow_item when MAX_CASHFLOW_EVENTS is reached:
        with mock.patch.object(cashflow, "MAX_CASHFLOW_EVENTS", 1), self.assertRaises(cashflow.CashflowLimitError):
            _evaluate(
                transactions=[
                    _tx("sal-a", "3000.00", "2026-11-20", category_id="salary", debtor_name="Employer A"),
                    _tx("sal-b", "2000.00", "2026-11-22", category_id="salary", debtor_name="Employer B"),
                ],
                horizon_days=20,
            )

    def test_future_dated_debit_never_clears_prior_overdue_instalment(self):
        from dataclasses import replace
        from hestia.budget import loan_references

        dec1_now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc).timestamp()
        ref_secret = b"cashflow-dec1-ref-secret"
        ref_cand = loan_references.loan_reference_candidates(
            "RATA KREDYTU NR KRD/2024/998877", owner="alice", secret=ref_secret,
        )[0]
        sched = _schedule(
            "mort-nov30", due_day=30, amount="1200.00", start_date="2026-09-01",
            paid_months=("2026-09", "2026-10"),
            match_references=[{"hash": ref_cand["hash"], "last4": ref_cand["last4"]}],
        )
        # Future-dated occurrence on 2026-12-02 (within 5 days of 2026-11-30!) must be cut off on 2026-12-01,
        # AND retained 3 past occurrences (Aug/Sep/Oct) must project the past amount (1200), never the future amount (1250):
        future_linked_hint = RecurringHint(
            label="RATA KREDYTU NR KRD/2024/998877",
            normalized_label="rata kredytu nr krd/2024/998877",
            label_source="remittance",
            amount="1250.00",
            currency="PLN",
            cadence="monthly",
            occurrence_count=4,
            distinct_months=4,
            first_date="2026-08-30",
            last_date="2026-12-02",
            min_gap_days=28,
            max_gap_days=33,
            account_ids=("acc-cur",),
            evidence=(
                RecurringOccurrence("acc-cur", "m-aug", "2026-08-30", "fp0"),
                RecurringOccurrence("acc-cur", "m-sep", "2026-09-30", "fp1"),
                RecurringOccurrence("acc-cur", "m-oct", "2026-10-30", "fp2"),
                RecurringOccurrence("acc-cur", "m-dec-fut", "2026-12-02", "fp3"),
            ),
            observed_amounts=("1200.00", "1200.00", "1200.00", "1250.00"),
        )
        # Non-mortgage subscription with 3 past occurrences ending at 120.00 and future 125.00 projects 120.00:
        sub_hint = RecurringHint(
            label="Cloud Stream",
            normalized_label="cloud stream",
            label_source="counterparty_name",
            amount="125.00",
            currency="PLN",
            cadence="monthly",
            occurrence_count=4,
            distinct_months=4,
            first_date="2026-09-03",
            last_date="2026-12-03",
            min_gap_days=30,
            max_gap_days=31,
            account_ids=("acc-cur",),
            evidence=(
                RecurringOccurrence("acc-cur", "s-sep", "2026-09-03", "fps1"),
                RecurringOccurrence("acc-cur", "s-oct", "2026-10-03", "fps2"),
                RecurringOccurrence("acc-cur", "s-nov", "2026-11-03", "fps3"),
                RecurringOccurrence("acc-cur", "s-dec-fut", "2026-12-03", "fps4"),
            ),
            observed_amounts=("110.00", "115.00", "120.00", "125.00"),
        )
        # Cover all _cutoff_hints branches: first_date > eval, <3 retained occurrences (discarded!),
        # broken monthly gap after cutoff (discarded!), missing observed_amounts on future evidence (discarded!),
        # and future match_evidence-only (retained with original amount):
        extra_hints = (
            replace(sub_hint, first_date="2026-12-05", last_date="2026-12-05"),
            replace(
                sub_hint,
                label="Two Past Only",
                normalized_label="two past only",
                evidence=(
                    RecurringOccurrence("acc-cur", "two-1", "2026-10-03", "fp2"),
                    RecurringOccurrence("acc-cur", "two-2", "2026-11-03", "fp3"),
                    RecurringOccurrence("acc-cur", "two-fut", "2026-12-03", "fp4"),
                ),
                observed_amounts=("80.00", "80.00", "90.00"),
            ),
            replace(
                sub_hint,
                label="Gap Broken",
                normalized_label="gap broken",
                evidence=(
                    RecurringOccurrence("acc-cur", "g-1", "2026-07-03", "fg1"),
                    RecurringOccurrence("acc-cur", "g-2", "2026-08-03", "fg2"),
                    RecurringOccurrence("acc-cur", "g-3", "2026-11-03", "fg3"),
                    RecurringOccurrence("acc-cur", "g-fut", "2026-12-03", "fg4"),
                ),
                observed_amounts=("50.00", "50.00", "50.00", "50.00"),
            ),
            replace(sub_hint, label="No Obs Amounts", normalized_label="no obs amounts", observed_amounts=()),
            replace(
                sub_hint,
                label="Future Match Evidence Only",
                normalized_label="future match evidence only",
                amount="75.00",
                last_date="2026-11-04",
                evidence=(
                    RecurringOccurrence("acc-cur", "fm-1", "2026-09-04", "fm1"),
                    RecurringOccurrence("acc-cur", "fm-2", "2026-10-04", "fm2"),
                    RecurringOccurrence("acc-cur", "fm-3", "2026-11-04", "fm3"),
                ),
                observed_amounts=("75.00", "75.00", "75.00"),
                match_evidence=(
                    RecurringOccurrence("acc-cur", "me-past", "2026-08-04", "fm0"),
                    RecurringOccurrence("acc-cur", "me-fut", "2026-12-04", "fm4"),
                ),
            ),
        )
        dec1_acc = _account("acc-cur", "current", [_balance("ITAV", "5000.00")], now=dec1_now)
        res = _evaluate(
            now=dec1_now,
            accounts=[dec1_acc],
            account_timestamps={"acc-cur": (dec1_now - 1800, dec1_now - 1800)},
            schedules=(sched,),
            hints=(future_linked_hint, sub_hint, *extra_hints),
            reference_secret=ref_secret,
            settings=None,
            horizon_days=5,
        )
        self.assertIn("overdue_prior_month_schedules", res["freshness"]["reasons"])
        day0_overdue = [
            (ev["schedule_id"], ev["original_due_date"], ev["past_due"])
            for ev in res["days"][0]["events"]
        ]
        self.assertEqual(day0_overdue, [("mort-nov30", "2026-11-30", True)])
        dec3_events = next(day["events"] for day in res["days"] if day["date"] == "2026-12-03")
        self.assertEqual([(ev["label"], ev["amount"]) for ev in dec3_events], [("Cloud Stream", "120")])
        all_labels = {ev["label"] for day in res["days"] for ev in day["events"]}
        self.assertNotIn("Two Past Only", all_labels)
        self.assertIn("Future Match Evidence Only", all_labels)


class CashflowStoreSnapshotTests(ProjectionCase):
    def setUp(self):
        super().setUp()
        self.now = NOW
        self.views = self.store

    def _add_named_tx(self, account: str, ref: str, amount: str, day: str, *, direction: str, party_name: str,
                      counterparty_iban: str | None = None):
        extra = {}
        if counterparty_iban is not None:
            key = "creditor_account" if direction == "DBIT" else "debtor_account"
            extra[key] = {"iban": counterparty_iban}
        value = self.add_transaction(
            account, ref, amount=amount, credit_debit_indicator=direction, booking_date=day, **extra,
        )
        field = "creditor_name" if direction == "DBIT" else "debtor_name"
        with self.sessions.begin() as session:
            session.add(db.BudgetTransactionMetadata(
                account_id=self.accounts[account], entry_reference=ref, owner="owner",
                ledger_fingerprint=self.fingerprint(account, ref),
                payload_json=json.dumps({field: party_name}),
                source="api", observed_at=self.now, version=1,
            ))
        return value

    def test_store_cashflow_projection_excludes_cross_month_transfers_and_supports_baselines(self):
        # Enable second own account 'b' and identities so cross-month transfer 2026-11-30 -> 2026-12-01 pairs (#579)
        with self.sessions.begin() as session:
            acc_a = session.get(db.BudgetAccount, self.accounts["a"])
            acc_b = session.get(db.BudgetAccount, self.accounts["b"])
            for acc in (acc_a, acc_b):
                acc.enabled = True
                acc.kind = "current"
                acc.kind_confirmed_at = NOW - 7200
                acc.balances_json = json.dumps([_balance("ITAV", "2500.00", "PLN")])
            for comp in (
                db.BudgetComponent(
                    account_id=acc_a.id, operation="balances", last_success=NOW - 1800,
                    next_attempt=0, failures=0,
                ),
                db.BudgetComponent(
                    account_id=acc_a.id, operation="transactions", last_success=NOW - 1800,
                    next_attempt=0, failures=0,
                ),
                db.BudgetComponent(
                    account_id=acc_b.id, operation="balances", last_success=NOW - 1800,
                    next_attempt=0, failures=0,
                ),
                db.BudgetComponent(
                    account_id=acc_b.id, operation="transactions", last_success=NOW - 1800,
                    next_attempt=0, failures=0,
                ),
            ):
                session.merge(comp)
        self.identities("a", [identity("PL61109010140000071219812874")])
        self.identities("b", [identity("PL27114020040000300201355387")])

        # Cross-month internal transfer (Nov 30 DBIT on A -> Dec 1 CRDT on B, EVEN when credit is manually
        # categorized as income while transfer pair is still suggested!) + variable groceries debits
        self._add_named_tx(
            "a", "xfer-out", "1500.00", "2026-11-30", direction="DBIT",
            party_name="Own Account B", counterparty_iban="PL27114020040000300201355387",
        )
        self._add_named_tx(
            "b", "xfer-in", "1500.00", "2026-12-01", direction="CRDT",
            party_name="Own Account A", counterparty_iban="PL61109010140000071219812874",
        )
        groceries_id = self.views.create_category("owner", "Groceries")["id"]
        salary_id = self.views.create_category("owner", "Salary")["id"]
        self.views.annotate(
            "owner", self.accounts["b"], "xfer-in", mode="manual", kind="income", category_id=salary_id,
            expected_version=0, expected_fingerprint=self.fingerprint("b", "xfer-in"),
        )
        for idx, (day, amt, shop) in enumerate((
            ("2026-09-05", "250.00", "Market North"),
            ("2026-10-18", "300.00", "Market East"),
            ("2026-11-27", "350.00", "Market South"),
        )):
            ref = f"groc-{idx}"
            self._add_named_tx("a", ref, amt, day, direction="DBIT", party_name=shop)
            self.views.annotate(
                "owner", self.accounts["a"], ref, mode="manual", category_id=groceries_id,
                kind="expense", expected_version=0, expected_fingerprint=self.fingerprint("a", ref),
            )
        self._add_named_tx("a", "sal-nov", "5000.00", "2026-11-20", direction="CRDT", party_name="Synthetic Corp")
        self.views.annotate(
            "owner", self.accounts["a"], "sal-nov", mode="manual", kind="income", category_id=salary_id,
            expected_version=0, expected_fingerprint=self.fingerprint("a", "sal-nov"),
        )
        # Future-dated transaction (> evaluation_date 2026-12-19) in the baseline category (groceries_id!)
        # must NOT be counted as already-incurred December spending, so the 300.00 median baseline remains intact:
        self._add_named_tx("a", "fut-debit", "400.00", "2026-12-28", direction="DBIT", party_name="Future Market")
        self.views.annotate(
            "owner", self.accounts["a"], "fut-debit", mode="manual", category_id=groceries_id,
            kind="expense", expected_version=0, expected_fingerprint=self.fingerprint("a", "fut-debit"),
        )

        cfg = {
            "owner": month_budget.MonthBudgetSettings(
                income_category_ids=(salary_id,), pass_through=None, income_window_start_day=18,
            ),
            "baseline_categories": (groceries_id,),
        }
        fcfg = {"owner": forecast.ForecastBaselineSettings((groceries_id,), 3, "median")}
        with (mock.patch.object(month_budget, "load_month_config", return_value={"owner": cfg["owner"]}),
              mock.patch.object(forecast, "load_forecast_config", return_value=fcfg)):
            without_base = self.views.cashflow_projection("owner", horizon_days=15)
            with_base = self.views.cashflow_projection(
                "owner", horizon_days=15, include_category_baselines=True,
            )
        self.assertEqual(without_base["starting_position"]["starting_balance"], "5000")
        # Only the 5000 salary is projected (on 2026-12-20); the 1500 cross-month transfer is excluded!
        self.assertEqual(without_base["summary"]["total_inflows"], "5000")
        self.assertEqual(without_base["summary"]["total_outflows"], "0")
        self.assertEqual(with_base["summary"]["total_outflows"], "300")

        # Also exercise the no-future-transaction branch of cashflow_projection:
        with self.sessions.begin() as session:
            session.query(db.BudgetAnnotation).filter_by(entry_reference="fut-debit").delete()
            session.query(db.BudgetTransactionMetadata).filter_by(entry_reference="fut-debit").delete()
            session.query(db.BudgetTransaction).filter_by(entry_reference="fut-debit").delete()
        analytics_views.clear_projection_cache()
        with mock.patch.object(month_budget, "load_month_config", return_value={"owner": cfg["owner"]}):
            no_future_res = self.views.cashflow_projection("owner", horizon_days=5)
        self.assertEqual(no_future_res["summary"]["total_inflows"], "5000")

        # Error mappings on cashflow_projection:
        with mock.patch.object(
            cashflow, "evaluate_cashflow_projection", side_effect=cashflow.CashflowInputError(),
        ), self.assertRaises(AnalyticsError) as ctx400:
            self.views.cashflow_projection("owner")
        self.assertEqual(ctx400.exception.status, 400)

        with mock.patch.object(
            cashflow, "evaluate_cashflow_projection", side_effect=cashflow.CashflowLimitError(),
        ), self.assertRaises(AnalyticsError) as ctx413:
            self.views.cashflow_projection("owner")
        self.assertEqual(ctx413.exception.status, 413)

        with mock.patch.object(
            cashflow, "evaluate_cashflow_projection", side_effect=cashflow.CashflowDataError(),
        ), self.assertRaises(AnalyticsError) as ctx500:
            self.views.cashflow_projection("owner")
        self.assertEqual(ctx500.exception.status, 500)

        with mock.patch.object(
            self.views, "_projection", side_effect=AnalyticsError("bad", 400),
        ), self.assertRaises(AnalyticsError) as ctx_proj500:
            self.views.cashflow_projection("owner")
        self.assertEqual(ctx_proj500.exception.status, 500)

        with mock.patch.object(
            self.views, "_projection", side_effect=AnalyticsError("budget_analytics_unavailable", 503),
        ), self.assertRaises(AnalyticsError) as ctx_proj503:
            self.views.cashflow_projection("owner")
        self.assertEqual(ctx_proj503.exception.status, 503)


class CashflowExpectedIncome786Tests(unittest.TestCase):
    """Regression tests for #786 (same-day rent transfers, rule 3 parity, and active-window future pattern)."""

    @staticmethod
    def _eval(txs, *, now=datetime(2027, 1, 25, 12, 0, tzinfo=timezone.utc).timestamp(),
              horizon_days=45, accounts=None, settings=None):
        cal_settings = settings or month_budget.MonthBudgetSettings(
            income_category_ids=("salary",), pass_through=PASS_THROUGH, income_window_start_day=1,
        )
        accts = accounts or [_account("acc-cur", "current", [_balance("ITAV", "5000")], now=now)]
        return _evaluate(now=now, accounts=accts, transactions=txs, settings=cal_settings, horizon_days=horizon_days)

    @staticmethod
    def _inflows(result, category_id):
        dated = [
            (day["date"], ev["budget_period"], ev["amount"])
            for day in result["days"] for ev in day["events"]
            if ev["direction"] == "inflow" and ev["category_id"] == category_id
        ]
        undated = [
            (row["budget_period"], row["amount"], row["expected_date"])
            for row in result["unscheduled_inflows"]
            if row["category_id"] == category_id
        ]
        return dated, undated

    def test_rent_in_two_transfers_same_day_two_days_two_tenants_two_accounts_and_day_31(self):
        # Evaluated on 2027-01-10: projecting 2027-01 rent from 2026-12 rent.
        jan10 = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc).timestamp()
        two_same_day = [
            _tx("r1", "2000", "2026-12-18", category_id="rent", debtor_name="Tenant One"),
            _tx("r2", "50", "2026-12-18", category_id="rent", debtor_name="Tenant One"),
        ]
        res = self._eval(two_same_day, now=jan10, horizon_days=20)
        self.assertEqual(self._inflows(res, "rent"), ([("2027-01-18", "2027-01", "2050")], []))
        self.assertNotIn("partial_expected_income", res["freshness"]["reasons"])
        self.assertEqual(res["days"][-1]["closing_balance"], "7050")

        # Two transfers on different days remain undated and partial.
        two_days = [
            _tx("r1", "2000", "2026-12-18", category_id="rent", debtor_name="Tenant One"),
            _tx("r2", "50", "2026-12-20", category_id="rent", debtor_name="Tenant One"),
        ]
        res_days = self._eval(two_days, now=jan10, horizon_days=20)
        self.assertEqual(self._inflows(res_days, "rent"), ([], [("2027-01", "2050", None)]))
        self.assertIn("partial_expected_income", res_days["freshness"]["reasons"])
        self.assertEqual(res_days["days"][-1]["closing_balance"], "5000")

        # Two tenants with two same-day transfers each keep their own dated payments.
        two_tenants = [
            _tx("t1a", "2000", "2026-12-18", category_id="rent", debtor_name="Tenant One"),
            _tx("t1b", "50", "2026-12-18", category_id="rent", debtor_name="Tenant One"),
            _tx("t2a", "1500", "2026-12-22", category_id="rent", debtor_name="Tenant Two"),
            _tx("t2b", "30", "2026-12-22", category_id="rent", debtor_name="Tenant Two"),
        ]
        res_two = self._eval(two_tenants, now=jan10, horizon_days=20)
        self.assertEqual(
            self._inflows(res_two, "rent"),
            ([("2027-01-18", "2027-01", "2050"), ("2027-01-22", "2027-01", "1530")], []),
        )
        self.assertNotIn("partial_expected_income", res_two["freshness"]["reasons"])

        # Same tenant paying two transfers on day 18 into two different accounts stays separate (not merged).
        two_accts = [
            _account("acc-cur", "current", [_balance("ITAV", "5000")], now=jan10),
            _account("acc-two", "current", [_balance("ITAV", "0")], now=jan10),
        ]
        split_accts = [
            _tx("a1", "2000", "2026-12-18", account_id="acc-cur", category_id="rent", debtor_name="Tenant One"),
            _tx("a2", "50", "2026-12-18", account_id="acc-two", category_id="rent", debtor_name="Tenant One"),
        ]
        res_split = self._eval(split_accts, now=jan10, horizon_days=20, accounts=two_accts)
        self.assertEqual(
            self._inflows(res_split, "rent"),
            ([("2027-01-18", "2027-01", "2000"), ("2027-01-18", "2027-01", "50")], []),
        )

        # Mixed unnamed and named same-day rent preserves unnamed rows without merging them into named ones.
        mixed = [
            *two_same_day,
            _tx("u1", "100", "2026-12-19", category_id="rent", debtor_name=None),
        ]
        res_mixed = self._eval(mixed, now=jan10, horizon_days=20)
        self.assertEqual(
            self._inflows(res_mixed, "rent"),
            ([("2027-01-18", "2027-01", "2050")], [("2027-01", "100", None)]),
        )
        self.assertIn("partial_expected_income", res_mixed["freshness"]["reasons"])

        # Partial booked rent keeps partial_expected_income; all transfers settle it;
        # an unpaid tenant in the same month still gets one merged dated estimate.
        dec10 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc).timestamp()
        two_oct_nov = [
            _tx("o1", "1000", "2026-10-05", category_id="rent", debtor_name="Tenant One"),
            _tx("o2", "1000", "2026-10-05", category_id="rent", debtor_name="Tenant One"),
            _tx("n1", "1000", "2026-11-05", category_id="rent", debtor_name="Tenant One"),
            _tx("n2", "1000", "2026-11-05", category_id="rent", debtor_name="Tenant One"),
            _tx("d1", "1000", "2026-12-05", category_id="rent", debtor_name="Tenant One"),
        ]
        res_half_rent = self._eval(two_oct_nov, now=dec10, horizon_days=15)
        self.assertEqual(self._inflows(res_half_rent, "rent"), ([], []))
        self.assertIn("partial_expected_income", res_half_rent["freshness"]["reasons"])
        # Tenant One paid in full (two transfers); Tenant Two hasn't paid yet (two same-day transfers -> merged).
        with_unpaid_tenant = [
            *two_oct_nov,
            _tx("d2", "1000", "2026-12-05", category_id="rent", debtor_name="Tenant One"),
            _tx("t2n1", "1500", "2026-11-18", category_id="rent", debtor_name="Tenant Two"),
            _tx("t2n2", "30", "2026-11-18", category_id="rent", debtor_name="Tenant Two"),
        ]
        res_tenant_split = self._eval(with_unpaid_tenant, now=dec10, horizon_days=15)
        self.assertEqual(self._inflows(res_tenant_split, "rent"), ([("2026-12-18", "2026-12", "1530")], []))
        self.assertNotIn("partial_expected_income", res_tenant_split["freshness"]["reasons"])
        # Prior split across two days (5th & 6th), both booked on the 5th in current month -> settled by rule 3.
        split_days_settled = [
            _tx("sd1", "2000", "2026-11-05", category_id="rent", debtor_name="Tenant One"),
            _tx("sd2", "50", "2026-11-06", category_id="rent", debtor_name="Tenant One"),
            _tx("sc1", "2000", "2026-12-05", category_id="rent", debtor_name="Tenant One"),
            _tx("sc2", "50", "2026-12-05", category_id="rent", debtor_name="Tenant One"),
        ]
        res_split_settled = self._eval(split_days_settled, now=dec10, horizon_days=15)
        self.assertEqual(self._inflows(res_split_settled, "rent"), ([], []))
        self.assertNotIn("partial_expected_income", res_split_settled["freshness"]["reasons"])

        # Day 31 clamps to February 28 in a shorter month.
        feb1 = datetime(2027, 2, 1, 12, 0, tzinfo=timezone.utc).timestamp()
        jan31 = [
            _tx("d31a", "2000", "2027-01-31", category_id="rent", debtor_name="Tenant One"),
            _tx("d31b", "50", "2027-01-31", category_id="rent", debtor_name="Tenant One"),
        ]
        res_feb = self._eval(jan31, now=feb1, horizon_days=30)
        self.assertEqual(self._inflows(res_feb, "rent"), ([("2027-02-28", "2027-02", "2050")], []))

    def test_salary_in_two_parts_on_same_day_is_not_merged(self):
        jan10 = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc).timestamp()
        txs = [
            _tx("s1", "8000", "2026-12-24", category_id="salary", debtor_name="Employer"),
            _tx("s2", "900", "2026-12-24", category_id="salary", debtor_name="Employer"),
        ]
        res = self._eval(txs, now=jan10, horizon_days=20)
        self.assertEqual(self._inflows(res, "salary"), ([], [("2027-01", "8900", None)]))
        self.assertIn("partial_expected_income", res["freshness"]["reasons"])

    def test_case_2_table_rows_and_rule_3_parity_with_month_page(self):
        # Evaluated on 2027-01-25 (active window 2027-01, completed 2026-12, earlier 2026-11).
        jan25 = datetime(2027, 1, 25, 12, 0, tzinfo=timezone.utc).timestamp()
        two_accts = [
            _account("acc-cur", "current", [_balance("ITAV", "5000")], now=jan25),
            _account("acc-two", "current", [_balance("ITAV", "0")], now=jan25),
        ]
        cases = [
            # Row 1: salary | salary + bonus | salary -> next window 8000 on 24 Feb, not partial
            ("row1-bonus", [
                _tx("n", "8000", "2026-11-24"), _tx("d1", "8000", "2026-12-24"),
                _tx("d2", "900", "2026-12-26"), _tx("j", "8000", "2027-01-24"),
            ], [("2027-02-24", "2027-02", "8000")], [], False),
            # Row 1 with one-off label on bonus: bonus is no evidence even before active salary arrives
            ("row1-oneoff-bonus", [
                _tx("n", "8000", "2026-11-24"), _tx("d1", "8000", "2026-12-24"),
                {**_tx("d2", "900", "2026-12-26"),
                 "annotation": {"one_off_label": "Bonus", "one_off_amount": "900"}},
                _tx("j", "8000", "2027-01-24"),
            ], [("2027-02-24", "2027-02", "8000")], [], False),
            # Row 2: salary | salary | salary + bonus -> next window 8000 on 24 Feb
            ("row2-active-bonus", [
                _tx("n", "8000", "2026-11-24"), _tx("d1", "8000", "2026-12-24"),
                _tx("j1", "8000", "2027-01-24"), _tx("j2", "900", "2027-01-25"),
            ], [("2027-02-24", "2027-02", "8000")], [], False),
            # Row 3: two regular | same two | first one -> still incomplete, 8000 undated, partial
            ("row3-two-regular", [
                _tx("n1", "4000", "2026-11-10"), _tx("n2", "4000", "2026-11-24"),
                _tx("d1", "4000", "2026-12-10"), _tx("d2", "4000", "2026-12-24"),
                _tx("j1", "4000", "2027-01-10"),
            ], [], [("2027-02", "8000", None)], True),
            # Row 4: salary | salary + second regular begun | salary -> next window 8000 on 24 Feb
            ("row4-second-begun", [
                _tx("n", "8000", "2026-11-24"), _tx("d1", "8000", "2026-12-24"),
                _tx("d2", "2000", "2026-12-28"), _tx("j", "8000", "2027-01-24"),
            ], [("2027-02-24", "2027-02", "8000")], [], False),
            # Row 5: salary | salary + bonus | nothing yet -> active window still 8900 undated, partial
            ("row5-nothing-yet", [
                _tx("n", "8000", "2026-11-24"), _tx("d1", "8000", "2026-12-24"),
                _tx("d2", "900", "2026-12-26"),
            ], [], [("2027-01", "8900", None), ("2027-02", "8900", None)], True),
            # Row 6: salary | salary | salary on another account -> next window 8000 on 24 Feb
            ("row6-other-account", [
                _tx("n", "8000", "2026-11-24"), _tx("d1", "8000", "2026-12-24"),
                _tx("j", "8000", "2027-01-24", account_id="acc-two"),
            ], [("2027-02-24", "2027-02", "8000")], [], False),
        ]
        for name, txs, exp_dated, exp_undated, exp_partial in cases:
            with self.subTest(case=name):
                res = self._eval(txs, now=jan25, horizon_days=35, accounts=two_accts)
                self.assertEqual(self._inflows(res, "salary"), (exp_dated, exp_undated))
                self.assertEqual("partial_expected_income" in res["freshness"]["reasons"], exp_partial)

        # Projection and month page agree on the active window for row 1 (rule 3: nothing open, not partial).
        row1_txs = cases[0][1]
        cfg = month_budget.MonthBudgetSettings(
            income_category_ids=("salary",), pass_through=None, income_window_start_day=1,
        )
        income_months = month_budget.IncomeMonths(1)
        for row in row1_txs:
            income_months.add(row, "salary", row["payload"]["booking_date"], row["payload"]["amount"])
        month_expected = month_budget._compute_expected_income(
            "2027-01", "2027-01", "2027-01-25", "2027-01-01", "2027-01-31", ("salary",), income_months,
        )
        self.assertEqual(month_expected, {"status": "none", "total": "0", "items": []})
        proj = self._eval(row1_txs, now=jan25, horizon_days=5, settings=cfg)
        self.assertEqual(self._inflows(proj, "salary"), ([], []))
        self.assertNotIn("partial_expected_income", proj["freshness"]["reasons"])

        # Two payers: one settled with fewer payments never drops another payer who hasn't paid yet.
        two_payers = [
            _tx("n1", "8000", "2026-11-24", debtor_name="Employer A"),
            _tx("d1a", "8000", "2026-12-24", debtor_name="Employer A"),
            _tx("d1b", "900", "2026-12-26", debtor_name="Employer A"),
            _tx("d2", "3000", "2026-12-20", debtor_name="Employer B"),
            _tx("j1", "8000", "2027-01-24", debtor_name="Employer A"),
        ]
        res_two_payers = self._eval(two_payers, now=jan25, horizon_days=35, settings=cfg)
        self.assertEqual(
            self._inflows(res_two_payers, "salary"),
            ([("2027-02-20", "2027-02", "3000"), ("2027-02-24", "2027-02", "8000")],
             [("2027-01", "3000", "2027-01-20")]),
        )
        self.assertNotIn("partial_expected_income", res_two_payers["freshness"]["reasons"])
        self.assertIn("overdue_expected_income", res_two_payers["freshness"]["reasons"])

        # Completed window empty while older window has data (active & future windows).
        older_only = [_tx("nov-only", "8000", "2026-11-24")]
        res_older = self._eval(older_only, now=jan25, horizon_days=35, settings=cfg)
        self.assertEqual(
            self._inflows(res_older, "salary"),
            ([("2027-02-24", "2027-02", "8000")], [("2027-01", "8000", "2027-01-24")]),
        )
        # Empty completed and older windows fall back to active window for future periods.
        active_only = [_tx("jan-only", "8000", "2027-01-24")]
        res_active = self._eval(active_only, now=jan25, horizon_days=35, settings=cfg)
        self.assertEqual(self._inflows(res_active, "salary"), ([("2027-02-24", "2027-02", "8000")], []))


if __name__ == "__main__":
    unittest.main()
