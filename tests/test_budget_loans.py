"""Owner-private loans and mortgages projection tests (#597). Synthetic data only."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest
from unittest import mock

from hestia import db
from hestia.budget import forecast, loan_references, loans
from hestia.budget.analytics_core import AnalyticsError
from hestia.budget.mortgage_reminders import MortgageInputError, MortgageLimitError, MortgageSchedule
from hestia.budget.recurring import RecurringEntry, RecurringHint, RecurringOccurrence, detect_recurring_charges
from tests.test_budget_analytics_views import ProjectionCase

EVAL_DATE = "2026-12-19"
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc).timestamp()
SECRET = b"synthetic-loan-ref-secret"


def _schedule(
    schedule_id: str = "loan-1",
    *,
    label: str = "Home Mortgage + Insurance",
    amount: str = "2400.00",
    currency: str = "PLN",
    due_day: int = 31,
    start_date: str = "2026-09-01",
    end_date: str | None = None,
    paid_months: tuple[str, ...] = ("2026-09", "2026-10", "2026-11"),
    enabled: bool = True,
    match_references: list[dict[str, str]] | None = None,
) -> MortgageSchedule:
    return MortgageSchedule(
        owner="alice",
        schedule_id=schedule_id,
        label=label,
        amount=amount,
        currency=currency,
        due_day=due_day,
        start_date=start_date,
        destination_kind="owner_email",
        destination_target="private-owner@example.test",
        end_date=end_date,
        paid_months=frozenset(paid_months),
        enabled=enabled,
        match_references=match_references,
    )


def _hint(
    label: str,
    *,
    amount: str,
    currency: str = "PLN",
    last_date: str = "2026-11-30",
    cadence: str = "monthly",
    account_id: str = "acc-1",
) -> RecurringHint:
    ev = (
        RecurringOccurrence(account_id, f"{label}-1", "2026-09-30", "1" * 64),
        RecurringOccurrence(account_id, f"{label}-2", "2026-10-30", "2" * 64),
        RecurringOccurrence(account_id, f"{label}-3", last_date, "3" * 64),
    )
    return RecurringHint(
        label=label,
        normalized_label=label.casefold(),
        label_source="description",
        amount=amount,
        currency=currency,
        cadence=cadence,
        occurrence_count=3,
        distinct_months=3,
        first_date="2026-09-30",
        last_date=last_date,
        min_gap_days=30,
        max_gap_days=31,
        account_ids=(account_id,),
        evidence=ev,
    )


class LoansPureTests(unittest.TestCase):
    def test_validate_loans_query_bounds_and_currency(self):
        self.assertEqual(loans.validate_loans_query(None, None), (3, None))
        self.assertEqual(loans.validate_loans_query("6", "EUR"), (6, "EUR"))
        for bad_months, bad_curr in (("0", None), ("13", None), ("abc", None), (None, "pln")):
            with self.subTest(m=bad_months, c=bad_curr), self.assertRaises(loans.LoansInputError):
                loans.validate_loans_query(bad_months, bad_curr)

    def test_empty_schedules_still_report_principal_balance_unavailable(self):
        result = loans.evaluate_loans(
            owner="alice",
            evaluation_date=EVAL_DATE,
            ledger_as_of=EVAL_DATE,
            months=3,
            currency=None,
            account_timestamps={"acc-1": (NOW - 1800, NOW - 1800)},
            excluded_accounts=0,
            schedules=(),
            hints=(),
            snapshot_digest="a" * 64,
            schedules_version="b" * 64,
        )
        self.assertIs(result["principal_balance_available"], False)
        self.assertIn("PSD2", result["principal_balance_note"])
        self.assertEqual(result["loans"], [])
        self.assertEqual(result["unlinked_loan_series"], [])
        self.assertEqual(result["totals_by_currency"], [])

    def test_closed_only_accounts_report_last_read_day_without_stale_warning(self):
        schedule = _schedule("loan-closed", due_day=15)
        closed_read = loans.evaluate_loans(
            owner="alice",
            evaluation_date=EVAL_DATE,
            ledger_as_of="2026-01-10",
            months=2,
            currency=None,
            account_timestamps={},
            excluded_accounts=0,
            schedules=(schedule,),
            hints=(),
            snapshot_digest="a" * 64,
            schedules_version="b" * 64,
        )
        self.assertEqual(
            (closed_read["ledger_as_of"], closed_read["freshness_stale"], closed_read["stale_account_ids"]),
            ("2026-01-10", False, []),
        )

        never_read = loans.evaluate_loans(
            owner="alice",
            evaluation_date=EVAL_DATE,
            ledger_as_of=None,
            months=2,
            currency=None,
            account_timestamps={},
            excluded_accounts=0,
            schedules=(schedule,),
            hints=(),
            snapshot_digest="a" * 64,
            schedules_version="b" * 64,
        )
        self.assertEqual((never_read["ledger_as_of"], never_read["freshness_stale"]), (None, True))

    def test_schedules_linked_insurance_unlinked_series_privacy_stripping_and_currency_filter(self):
        # Reference-linked schedule with instalment (2200) + linked insurance (200) + February month-end clamping (31 -> Feb 28)
        ref_cand = loan_references.loan_reference_candidates(
            "RATA KREDYTU NR KRD/2024/987654", owner="alice", secret=SECRET,
        )[0]
        sched_pln = _schedule(
            "loan-pln",
            label="Hipopoteka NR KRD/2024/987654 Ubezpieczenie",
            amount="2400.00",
            currency="PLN",
            due_day=31,
            match_references=[{"hash": ref_cand["hash"], "last4": ref_cand["last4"]}],
        )
        sched_disabled = _schedule(
            "loan-disabled",
            label="Paused Renovations Loan NR KRD/2023/445566",
            amount="800.00",
            currency="PLN",
            due_day=10,
            enabled=False,
        )
        sched_eur = _schedule(
            "loan-eur",
            label="Car Loan EUR",
            amount="350.00",
            currency="EUR",
            due_day=15,
            paid_months=("2026-09", "2026-10", "2026-11", "2026-12"),
        )
        linked_inst = _hint("RATA KREDYTU NR KRD/2024/987654", amount="2200.00")
        # Long >260-char linked insurance label whose insurance keyword falls past the 256-char display truncation:
        long_linked_ins = _hint(
            "SKLADKA " + ("X" * 255) + " UBEZPIECZENIE KREDYTU NR KRD/2024/987654",
            amount="200.00",
        )
        unlinked_loan = _hint("SPLATA POZYCZKI NR POZ/2025/112233", amount="450.00")
        unlinked_ins = _hint("UBEZPIECZENIE POZYCZKI NR POZ/2025/112233", amount="35.00")
        en_unlinked_loan = _hint("MONTHLY MORTGAGE REPAYMENT", amount="1200.00")
        en_unlinked_payment = _hint("MONTHLY LOAN PAYMENT", amount="620.00")
        en_unlinked_ins = _hint("MORTGAGE PROTECTION INSURANCE", amount="55.00")
        en_unlinked_policy = _hint("MORTGAGE PROTECTION POLICY", amount="42.00")
        en_servicing_fee = _hint("MORTGAGE LOAN SERVICING FEE", amount="15.00")
        en_loaner_vehicle_ins = _hint("LOANER VEHICLE INSURANCE", amount="75.00")
        # Unrelated CAR INSURANCE POLICY with the exact same amount (350.00 EUR) and date (2026-11-15) as sched_eur:
        unrelated_car_ins = _hint(
            "CAR INSURANCE POLICY", amount="350.00", currency="EUR", last_date="2026-11-15",
        )
        # Non-loan streaming subscription with the EXACT same amount (350.00 EUR) and date (2026-11-15) as sched_eur:
        streaming_overlap = _hint(
            "STREAMING BUNDLE", amount="350.00", currency="EUR", last_date="2026-11-15",
        )
        non_loan_sub = _hint("STREAMING SUBSCRIPTION", amount="49.99")
        matching_only_hint = RecurringHint(
            **{**unlinked_loan.__dict__, "label": "LAPSED LOAN", "normalized_label": "lapsed loan", "matching_only": True}
        )

        # Reference-linked English repayment auto-pays its due month and deducts from upcoming totals,
        # whereas a reference-linked servicing fee on an unpaid schedule NEVER marks the full instalment paid:
        en_ref = loan_references.loan_reference_candidates(
            "MONTHLY MORTGAGE REPAYMENT REF LN/2025/334455", owner="alice", secret=SECRET,
        )[0]
        en_sched = _schedule(
            "loan-en-linked",
            label="English Home Mortgage",
            amount="900.00",
            currency="GBP",
            due_day=10,
            paid_months=("2026-09", "2026-10", "2026-11"),
            match_references=[{"hash": en_ref["hash"], "last4": en_ref["last4"]}],
        )
        en_linked_repayment = _hint(
            "MONTHLY MORTGAGE REPAYMENT REF LN/2025/334455",
            amount="900.00",
            currency="GBP",
            last_date="2026-12-10",
        )
        fee_ref = loan_references.loan_reference_candidates(
            "MONTHLY MORTGAGE REPAYMENT SERVICE FEE REF LN/2025/889900", owner="alice", secret=SECRET,
        )[0]
        fee_sched = _schedule(
            "loan-en-fee-only",
            label="Second English Mortgage",
            amount="900.00",
            currency="CHF",
            due_day=10,
            paid_months=("2026-09", "2026-10", "2026-11"),
            match_references=[{"hash": fee_ref["hash"], "last4": fee_ref["last4"]}],
        )
        en_linked_fee = _hint(
            "MONTHLY MORTGAGE REPAYMENT SERVICE FEE REF LN/2025/889900",
            amount="15.00",
            currency="CHF",
            last_date="2026-12-10",
        )

        full = loans.evaluate_loans(
            owner="alice",
            evaluation_date=EVAL_DATE,
            ledger_as_of=EVAL_DATE,
            months=3,
            currency=None,
            account_timestamps={"acc-1": (NOW - 1800, NOW - 1800)},
            excluded_accounts=0,
            schedules=(sched_pln, sched_disabled, sched_eur, en_sched, fee_sched),
            hints=(
                linked_inst, long_linked_ins, unlinked_loan, unlinked_ins,
                en_unlinked_loan, en_unlinked_payment, en_unlinked_ins, en_unlinked_policy,
                en_servicing_fee, en_loaner_vehicle_ins,
                unrelated_car_ins, streaming_overlap, non_loan_sub, matching_only_hint,
                en_linked_repayment, en_linked_fee,
            ),
            snapshot_digest="a" * 64,
            schedules_version="b" * 64,
            reference_secret=SECRET,
        )
        self.assertIs(full["principal_balance_available"], False)
        raw_dump = json.dumps(full)
        # Private destination fields, raw HMAC hashes, and unmasked contract references (including in schedule labels!)
        # never escape:
        self.assertNotIn("private-owner@example.test", raw_dump)
        self.assertNotIn("destination_target", raw_dump)
        self.assertNotIn("destination_kind", raw_dump)
        self.assertNotIn("match_references", raw_dump)
        self.assertNotIn("987654", raw_dump)
        self.assertNotIn("445566", raw_dump)
        self.assertNotIn("112233", raw_dump)
        self.assertNotIn("334455", raw_dump)

        pln_loan = next(row for row in full["loans"] if row["schedule_id"] == "loan-pln")
        self.assertIn("••••7654", pln_loan["label"])
        disabled_row = next(row for row in full["loans"] if row["schedule_id"] == "loan-disabled")
        self.assertFalse(disabled_row["enabled"])
        self.assertEqual(disabled_row["status"], "disabled")
        self.assertIsNone(disabled_row["next_due_date"])
        self.assertIsNone(disabled_row["days_until_due"])
        self.assertEqual(disabled_row["upcoming_installments"], [])

        eur_row = next(row for row in full["loans"] if row["schedule_id"] == "loan-eur")
        # Non-loan streaming overlap AND unrelated CAR INSURANCE POLICY overlap (350 EUR on Nov 15) are excluded:
        self.assertEqual(eur_row["matched_installments"], [])
        self.assertEqual(eur_row["linked_insurance"], [])

        gbp_row = next(row for row in full["loans"] if row["schedule_id"] == "loan-en-linked")
        self.assertIn("2026-12", gbp_row["auto_paid_months"])
        self.assertEqual([item["month"] for item in gbp_row["upcoming_installments"]], ["2027-01", "2027-02"])

        # Reference-linked servicing fee on fee_sched NEVER marks December paid or enters matched_installments:
        chf_row = next(row for row in full["loans"] if row["schedule_id"] == "loan-en-fee-only")
        self.assertEqual(chf_row["auto_paid_months"], [])
        self.assertEqual(chf_row["status"], "overdue")
        self.assertEqual(chf_row["matched_installments"], [])
        self.assertEqual(chf_row["linked_insurance"], [])
        self.assertEqual(
            [item["month"] for item in chf_row["upcoming_installments"]],
            ["2026-12", "2027-01", "2027-02"],
        )

        # Dec 31, Jan 31, Feb 28 (month-end clamping!)
        self.assertEqual(
            [item["due_date"] for item in pln_loan["upcoming_installments"]],
            ["2026-12-31", "2027-01-31", "2027-02-28"],
        )
        self.assertEqual(len(pln_loan["matched_installments"]), 1)
        self.assertEqual(pln_loan["matched_installments"][0]["amount"], "2200")
        # Pre-truncation insurance classification keeps >256-char linked insurance in linked_insurance:
        self.assertEqual(len(pln_loan["linked_insurance"]), 1)
        self.assertEqual(pln_loan["linked_insurance"][0]["amount"], "200")

        # Polish + English unlinked loan and loan-insurance series are surfaced, excluding fees, loaner & car policies:
        self.assertEqual(
            [(row["kind"], row["amount"]) for row in full["unlinked_loan_series"]],
            [
                ("instalment", "620"),
                ("instalment", "1200"),
                ("instalment", "450"),
                ("insurance", "55"),
                ("insurance", "42"),
                ("insurance", "35"),
            ],
        )
        self.assertIn("••••2233", full["unlinked_loan_series"][2]["label"])

        # When reference_secret is None, stored match_references are safely ignored without error:
        no_secret_res = loans.evaluate_loans(
            owner="alice",
            evaluation_date=EVAL_DATE,
            ledger_as_of=EVAL_DATE,
            months=2,
            currency="PLN",
            account_timestamps={"acc-1": (NOW - 1800, NOW - 1800)},
            excluded_accounts=0,
            schedules=(sched_pln,),
            hints=(linked_inst,),
            snapshot_digest="a" * 64,
            schedules_version="b" * 64,
            reference_secret=None,
        )
        self.assertEqual(len(no_secret_res["loans"]), 1)

        # Per-currency totals never mix CHF, EUR, GBP, and PLN:
        self.assertEqual(
            full["totals_by_currency"],
            [
                {"currency": "CHF", "upcoming_installment_count": 3, "upcoming_installments_total": "2700"},
                {"currency": "EUR", "upcoming_installment_count": 2, "upcoming_installments_total": "700"},
                {"currency": "GBP", "upcoming_installment_count": 2, "upcoming_installments_total": "1800"},
                {"currency": "PLN", "upcoming_installment_count": 3, "upcoming_installments_total": "7200"},
            ],
        )

        # Explicit currency filter selects only EUR without PLN rows:
        eur_only = loans.evaluate_loans(
            owner="alice",
            evaluation_date=EVAL_DATE,
            ledger_as_of=EVAL_DATE,
            months=3,
            currency="EUR",
            account_timestamps={"acc-1": (NOW - 1800, NOW - 1800)},
            excluded_accounts=0,
            schedules=(sched_pln, sched_eur),
            hints=(linked_inst, long_linked_ins, unlinked_loan),
            snapshot_digest="a" * 64,
            schedules_version="b" * 64,
            reference_secret=SECRET,
        )
        self.assertEqual([row["schedule_id"] for row in eur_only["loans"]], ["loan-eur"])
        self.assertEqual(eur_only["unlinked_loan_series"], [])
        self.assertEqual(
            eur_only["totals_by_currency"],
            [{"currency": "EUR", "upcoming_installment_count": 2, "upcoming_installments_total": "700"}],
        )

    def test_reference_linked_service_fee_never_blocks_shared_reference_repayment(self):
        for fee_label in (
            "MONTHLY MORTGAGE REPAYMENT SERVICE FEE REF LN/2025/778899",
            "PROWIZJA ZA KREDYT NR LN/2025/778899",
            "OPLATA ZA OBSLUGE KREDYTU NR LN/2025/778899",
            "ACCOUNT SERVICE FEE REF LN/2025/778899",
        ):
            norm = loan_references.normalized_loan_label(fee_label)
            self.assertIsNone(loan_references.bank_loan_debit_kind(norm))
            self.assertEqual(loan_references.loan_debit_kind(norm), "fee")

        shared_ref = loan_references.loan_reference_candidates(
            "MONTHLY MORTGAGE REPAYMENT REF LN/2025/778899", owner="alice", secret=SECRET,
        )[0]
        sched = _schedule(
            "loan-shared-ref",
            label="Shared Ref Mortgage",
            amount="900.00",
            currency="GBP",
            due_day=10,
            paid_months=("2026-09", "2026-10", "2026-11"),
            match_references=[{"hash": shared_ref["hash"], "last4": shared_ref["last4"]}],
        )
        repayment = _hint(
            "MONTHLY MORTGAGE REPAYMENT REF LN/2025/778899",
            amount="900.00",
            currency="GBP",
            last_date="2026-12-05",
            account_id="acc-1",
        )
        # Servicing fees on Dec 15 are INSIDE the 5-day due-date window of Dec 10 (|15 - 10| == 5)
        # yet 10 days apart from the Dec 5 repayment (|15 - 5| == 10 > 5, different debit window!):
        fee_other_account = _hint(
            "MONTHLY MORTGAGE REPAYMENT SERVICE FEE REF LN/2025/778899",
            amount="15.00",
            currency="GBP",
            last_date="2026-12-15",
            account_id="acc-2",
        )
        fee_same_account = _hint(
            "MONTHLY MORTGAGE REPAYMENT SERVICE FEE REF LN/2025/778899",
            amount="15.00",
            currency="GBP",
            last_date="2026-12-15",
            account_id="acc-1",
        )
        generic_ref_fee = _hint(
            "ACCOUNT SERVICE FEE REF LN/2025/778899",
            amount="15.00",
            currency="GBP",
            last_date="2026-12-15",
            account_id="acc-2",
        )
        for fee_hint in (fee_other_account, fee_same_account, generic_ref_fee):
            with self.subTest(label=fee_hint.label, fee_accounts=fee_hint.account_ids):
                res = loans.evaluate_loans(
                    owner="alice",
                    evaluation_date=EVAL_DATE,
                    ledger_as_of=EVAL_DATE,
                    months=3,
                    currency="GBP",
                    account_timestamps={"acc-1": (NOW - 1800, NOW - 1800), "acc-2": (NOW - 1800, NOW - 1800)},
                    excluded_accounts=0,
                    schedules=(sched,),
                    hints=(repayment, fee_hint),
                    snapshot_digest="a" * 64,
                    schedules_version="b" * 64,
                    reference_secret=SECRET,
                )
                row = res["loans"][0]
                self.assertIn("2026-12", row["auto_paid_months"])
                self.assertEqual(row["status"], "upcoming")
                self.assertEqual([item["month"] for item in row["upcoming_installments"]], ["2027-01", "2027-02"])
                self.assertEqual(len(row["matched_installments"]), 1)
                self.assertEqual(row["matched_installments"][0]["amount"], "900")
                self.assertEqual(res["unlinked_loan_series"], [])

        # Combined repayment+fee description remains an instalment, not a standalone fee:
        combined_norm = loan_references.normalized_loan_label("MONTHLY MORTGAGE REPAYMENT AND SERVICING FEE")
        self.assertEqual(loan_references.bank_loan_debit_kind(combined_norm), "instalment")
        self.assertEqual(loan_references.loan_debit_kind(combined_norm), "instalment")
        self.assertEqual(loan_references.schedule_label_kind(combined_norm), "loan")

        # Even on a reference-free schedule, a mixed "repayment and servicing fee" schedule, or in keyless
        # mode (reference_secret=None), an equal-amount servicing fee (including when bank supplies a generic
        # creditor name alongside a fee remittance!) is NEVER deduplicated against an unpaid instalment:
        unlinked_sched = _schedule(
            "loan-ref-free",
            label="Reference Free Mortgage",
            amount="900.00",
            currency="GBP",
            due_day=10,
            paid_months=("2026-09", "2026-10", "2026-11"),
            match_references=None,
        )
        mixed_label_sched = _schedule(
            "loan-mixed-label",
            label="Monthly mortgage repayment and servicing fee",
            amount="900.00",
            currency="GBP",
            due_day=10,
            paid_months=("2026-09", "2026-10", "2026-11"),
            match_references=[{"hash": shared_ref["hash"], "last4": shared_ref["last4"]}],
        )
        mixed_ref_free_sched = _schedule(
            "loan-mixed-ref-free",
            label="Monthly mortgage repayment and servicing fee",
            amount="900.00",
            currency="GBP",
            due_day=10,
            paid_months=("2026-09", "2026-10", "2026-11"),
            match_references=None,
        )
        equal_amount_loan_fee = _hint(
            "MORTGAGE LOAN SERVICING FEE",
            amount="900.00",
            currency="GBP",
            last_date="2026-11-10",
            account_id="acc-1",
        )
        creditor_masked_entries = [
            RecurringEntry(
                owner="alice",
                account_id="acc-1",
                entry_reference=f"cred-fee-{idx}",
                amount="900.00",
                currency="GBP",
                direction="DBIT",
                effective_kind="expense",
                date=dt,
                fingerprint=str(idx) * 64,
                counterparty_name="Synthetic Lender",
                description="MORTGAGE LOAN SERVICING FEE",
            )
            for idx, dt in enumerate(("2026-09-10", "2026-10-10", "2026-11-10"), 1)
        ]
        (creditor_fee_hint,) = detect_recurring_charges("alice", creditor_masked_entries, {"acc-1"})
        self.assertEqual(creditor_fee_hint.label, "Synthetic Lender")
        self.assertEqual(creditor_fee_hint.label_source, "counterparty_name")
        self.assertTrue(creditor_fee_hint.remittance_fee)

        for target_sched, secret, fee_item in (
            (unlinked_sched, SECRET, equal_amount_loan_fee),
            (sched, None, equal_amount_loan_fee),
            (unlinked_sched, SECRET, creditor_fee_hint),
            (mixed_ref_free_sched, SECRET, equal_amount_loan_fee),
            (mixed_label_sched, None, creditor_fee_hint),
        ):
            with self.subTest(sched=target_sched.schedule_id, keyless=secret is None, label=fee_item.label):
                fc = forecast.evaluate_forecast(
                    owner="alice",
                    evaluation_date=EVAL_DATE,
                    months=1,
                    currency="GBP",
                    account_timestamps={"acc-1": (NOW - 1800, NOW - 1800)},
                    excluded_accounts=0,
                    schedules=(target_sched,),
                    hints=(fee_item,),
                    baselines=(),
                    snapshot_digest="a" * 64,
                    schedules_version="b" * 64,
                    reference_secret=secret,
                )
                self.assertEqual(fc["deduplications"], [])
                self.assertEqual(
                    fc["months"][0]["currencies"],
                    [{"currency": "GBP", "total": "1800", "scheduled_total": "900", "estimated_total": "900"}],
                )
                self.assertEqual(
                    sorted(item["source"] for item in fc["months"][0]["items"]),
                    ["mortgage", "recurring"],
                )

        # By contrast, an explicit fee-only schedule ("Monthly servicing fee") still exact-deduplicates a fee:
        fee_only_sched = _schedule(
            "fee-only-sched",
            label="Monthly servicing fee",
            amount="900.00",
            currency="GBP",
            due_day=10,
            paid_months=("2026-09", "2026-10", "2026-11"),
            match_references=None,
        )
        fee_only_fc = forecast.evaluate_forecast(
            owner="alice",
            evaluation_date=EVAL_DATE,
            months=1,
            currency="GBP",
            account_timestamps={"acc-1": (NOW - 1800, NOW - 1800)},
            excluded_accounts=0,
            schedules=(fee_only_sched,),
            hints=(creditor_fee_hint,),
            baselines=(),
            snapshot_digest="a" * 64,
            schedules_version="b" * 64,
            reference_secret=SECRET,
        )
        self.assertEqual(len(fee_only_fc["deduplications"]), 1)
        self.assertEqual(fee_only_fc["months"][0]["currencies"][0]["total"], "900")

    def _december(self, title, *, label, linked, amount="1000.00"):
        entries = [
            RecurringEntry(
                owner="alice", account_id="acc-1", entry_reference=f"debit-{index}", amount=amount, currency="PLN",
                direction="DBIT", effective_kind="expense", date=day, fingerprint=str(index) * 64,
                counterparty_name=None, description=title,
            )
            for index, day in enumerate(("2026-10-10", "2026-11-10", "2026-12-10"), 1)
        ]
        reference = loan_references.loan_reference_candidates("NR 1234567890", owner="alice", secret=SECRET)[0]
        schedule = _schedule(
            "loan", label=label, amount="1000.00", currency="PLN", due_day=10,
            paid_months=("2026-09", "2026-10", "2026-11"),
            match_references=[{"hash": reference["hash"], "last4": reference["last4"]}] if linked else None,
        )
        return loans.evaluate_loans(
            owner="alice", evaluation_date="2026-12-20", ledger_as_of="2026-12-20", months=2, currency=None,
            account_timestamps={"acc-1": (NOW, NOW)}, excluded_accounts=0, schedules=(schedule,),
            hints=detect_recurring_charges("alice", entries, {"acc-1"}), snapshot_digest="a" * 64,
            schedules_version="b" * 64, reference_secret=SECRET,
        ), forecast.evaluate_forecast(
            owner="alice", evaluation_date="2026-12-20", months=2, currency=None,
            account_timestamps={"acc-1": (NOW, NOW)}, excluded_accounts=0, schedules=(schedule,),
            hints=detect_recurring_charges("alice", entries, {"acc-1"}), snapshot_digest="a" * 64,
            schedules_version="b" * 64, include_late_paid_links=True, reference_secret=SECRET,
        )

    def test_an_instalment_that_lists_a_commission_is_paid_and_counted_once(self):
        for title in (
            "SPŁATA KREDYTU NR 1234567890 PROWIZJA 0,00",
            "SPŁATA KREDYTU NR 1234567890\nPROWIZJA 10,00",
            "SPŁATA KREDYTU NR 1234567890 OPŁATA ZA OBSŁUGĘ 5,00",
            "SPŁATA KREDYTU NR 1234567890 KAPITAŁ 890,00 ODSETKI 100,00 PROWIZJA 10,00",
            "RATA KREDYTU NR 1234567890, OPŁATA BANKOWA 0,00",
        ):
            with self.subTest(title=title):
                view, projected = self._december(title, label="Kredyt na dom", linked=True)
                (loan,) = view["loans"]
                self.assertEqual(loan["auto_paid_months"], ["2026-10", "2026-11", "2026-12"])
                self.assertEqual(loan["status"], "upcoming")
                self.assertEqual([row["amount"] for row in loan["matched_installments"]], ["1000"])
                self.assertEqual([item["month"] for item in loan["upcoming_installments"]], ["2027-01"])
                self.assertEqual([[item["source"] for item in month["items"]] for month in projected["months"]],
                                 [[], ["mortgage"]])

    def test_a_fee_pays_its_own_schedule_but_never_a_loan(self):
        title = "OPŁATA ZA OBSŁUGĘ KREDYTU NR 1234567890"
        for label, linked, amount, sources in (
            ("Opłata za obsługę kredytu", True, "1000.00", ["mortgage"]),
            ("Opłata za obsługę kredytu", False, "1000.00", ["mortgage"]),
            ("Opłata za obsługę kredytu", True, "15.00", ["mortgage"]),
            ("Kredyt na dom", True, "1000.00", ["mortgage", "recurring"]),
            ("Kredyt na dom", False, "1000.00", ["mortgage", "recurring"]),
            # These labels don't say whether the owner plans a loan or a fee.
            ("Wspólnota mieszkaniowa", True, "1050.00", ["mortgage"]),
            ("Wspólnota mieszkaniowa", False, "1000.00", ["mortgage"]),
            ("Dom", True, "15.00", ["mortgage", "recurring"]),
        ):
            with self.subTest(label=label, linked=linked, amount=amount):
                _view, projected = self._december(title, label=label, linked=linked, amount=amount)
                self.assertEqual(sorted(item["source"] for item in projected["months"][1]["items"]), sources)

    def test_error_translations_in_pure_engine(self):
        for exc, expected in (
            (MortgageLimitError(), loans.LoansLimitError),
            (forecast.ForecastLimitError(), loans.LoansLimitError),
            (MortgageInputError(), loans.LoansDataError),
            (forecast.ForecastDataError(), loans.LoansDataError),
        ):
            with self.subTest(exc=type(exc).__name__), mock.patch.object(
                loans, "evaluate_mortgage_reminders", side_effect=exc,
            ), self.assertRaises(expected):
                loans.evaluate_loans(
                    owner="alice", evaluation_date=EVAL_DATE, ledger_as_of=None,
                    account_timestamps={}, excluded_accounts=0, schedules=(), hints=(),
                    snapshot_digest="a" * 64, schedules_version="b" * 64,
                )


class LoansStoreSnapshotTests(ProjectionCase):
    def setUp(self):
        super().setUp()
        self.now = NOW

    def test_store_loans_projection_and_error_mappings(self):
        saved = self.store.save_mortgage_schedule(
            "owner",
            schedule_id=None,
            label="Synthetic Mortgage",
            amount="1900.00",
            currency="PLN",
            due_day=25,
            start_date="2026-10-01",
            end_date=None,
            remind_days_before=5,
            destination_kind="owner_inbox",
            enabled=True,
            expected_version=0,
        )
        result = self.store.loans("owner", months="2", currency="PLN")
        self.assertIs(result["principal_balance_available"], False)
        self.assertEqual(len(result["loans"]), 1)
        self.assertEqual(result["loans"][0]["schedule_id"], saved["id"])
        self.assertEqual(len(result["loans"][0]["upcoming_installments"]), 2)

        # Also verify when rule_key_context is absent:
        no_key_store = type(self.store)(self.sessions, clock=lambda: self.now, cursor_secret=b"no-rule-key")
        no_key_res = no_key_store.loans("owner")
        self.assertEqual(no_key_res["loans"][0]["auto_paid_months"], [])

        with mock.patch.object(loans, "evaluate_loans", side_effect=loans.LoansLimitError()), \
                self.assertRaises(AnalyticsError) as e413:
            self.store.loans("owner")
        self.assertEqual(e413.exception.status, 413)

        with mock.patch.object(loans, "evaluate_loans", side_effect=loans.LoansDataError()), \
                self.assertRaises(AnalyticsError) as e500:
            self.store.loans("owner")
        self.assertEqual(e500.exception.status, 500)

        with mock.patch.object(self.store, "_projection", side_effect=AnalyticsError("bad", 400)), \
                self.assertRaises(AnalyticsError) as e400:
            self.store.loans("owner")
        self.assertEqual(e400.exception.status, 500)

        with mock.patch.object(
            self.store, "_projection", side_effect=AnalyticsError("budget_analytics_unavailable", 503),
        ), self.assertRaises(AnalyticsError) as e503:
            self.store.loans("owner")
        self.assertEqual(e503.exception.status, 503)


if __name__ == "__main__":
    unittest.main()
