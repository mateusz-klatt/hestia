import { describe, expect, it } from "vitest";
import { forecastDeduplication, forecastItem, forecastOf, monthlyBudgetOf, monthlyBudgetPace,
  mortgageSchedule, mortgagesOf, recurringHint, recurringOf } from "./fixtures";
import type { AnalyticsForecastItem, AnalyticsMonthlyBudget } from "./model";
import { buildMonthPaceProjection } from "./month_budget_pace";
import type { MonthPaceScheduleData } from "./month_budget_pace";

function budget(changes: Parameters<typeof monthlyBudgetOf>[0] = {}): AnalyticsMonthlyBudget {
  return monthlyBudgetOf({
    period: "2026-11",
    current_month: "2026-11",
    start: "2026-11-01",
    end: "2026-11-30",
    cutoff: "2026-11-10",
    evaluation_date: "2026-11-10",
    summary: { start_budget: "10000", spent: "100", remaining: "9900" },
    pace: monthlyBudgetPace({ budget: "10000" }),
    ...changes,
  });
}

function scheduleData(changes: {
  forecast?: Parameters<typeof forecastOf>[0];
  mortgages?: Parameters<typeof mortgagesOf>[2];
  schedules?: Parameters<typeof mortgagesOf>[0];
  recurring?: Parameters<typeof recurringOf>[1];
  hints?: Parameters<typeof recurringOf>[0];
} = {}): MonthPaceScheduleData {
  return {
    forecast: forecastOf(changes.forecast),
    mortgages: mortgagesOf(changes.schedules ?? [], [], changes.mortgages),
    recurring: recurringOf(changes.hints ?? [], changes.recurring),
  };
}

function forecastWith(items: AnalyticsForecastItem[], month = "2026-11"): MonthPaceScheduleData["forecast"] {
  return forecastOf({
    months: [{ month, currencies: [], items }],
  });
}

describe("buildMonthPaceProjection", () => {
  it("steps on a known due date independently of the discretionary trend", () => {
    const current = budget({
      period: "2026-12",
      current_month: "2026-12",
      start: "2026-12-01",
      end: "2026-12-31",
      cutoff: "2026-12-01",
      evaluation_date: "2026-12-01",
    });
    const data = scheduleData({
      forecast: forecastWith([forecastItem({
        label: "Kredyt hipoteczny – mieszkanie",
        amount: "6286.90",
        expected_date: "2026-12-05",
        past_due: false,
      })], "2026-12"),
    });
    const projection = buildMonthPaceProjection(current, data);

    expect(projection?.dailyRate).toEqual({ numerator: "100", denominator: 1 });
    expect(projection?.points.find((point) => point.day === 4)?.value).toEqual({ numerator: "400", denominator: 1 });
    expect(projection?.points.find((point) => point.day === 5)?.before).toEqual({ numerator: "500", denominator: 1 });
    expect(projection?.points.find((point) => point.day === 5)?.value).toEqual({ numerator: "6786.9", denominator: 1 });
    expect(projection?.points.find((point) => point.day === 5)?.items[0]).toMatchObject({
      label: "Kredyt hipoteczny – mieszkanie", expectedDate: "2026-12-05", stepDay: 5, overdue: false,
    });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "9386.9", denominator: 1 });
    expect(projection?.projectedRemaining).toEqual({ numerator: "613.1", denominator: 1 });
  });

  it("excludes paid scheduled items from the trend and does not step them again", () => {
    const current = budget({
      cutoff: "2026-11-06",
      evaluation_date: "2026-11-06",
      summary: { start_budget: "10000", spent: "6500", remaining: "3500" },
    });
    const schedule = mortgageSchedule({
      id: "mtg-paid", amount: "6000", due_day: 5, paid_months: ["2026-11"],
    });
    const data: MonthPaceScheduleData = {
      forecast: forecastWith([forecastItem({
        schedule_id: "mtg-paid", amount: "6000", expected_date: "2026-11-05",
      })]),
      mortgages: mortgagesOf([schedule]),
      recurring: recurringOf([recurringHint({
        label: "Synthetic mortgage observation", amount: "6000", occurrence_count: 6,
        first_date: "2026-06-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
      })]),
    };
    const projection = buildMonthPaceProjection(current, data);

    expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 6 });
    expect(projection?.scheduledItems).toEqual([]);
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "51000", denominator: 6 });
    expect(projection?.projectedRemaining).toEqual({ numerator: "9000", denominator: 6 });
  });

  it("subtracts a paid high-confidence recurring item once", () => {
    const current = budget({
      cutoff: "2026-11-06",
      evaluation_date: "2026-11-06",
      summary: { start_budget: "10000", spent: "650", remaining: "9350" },
    });
    const data = scheduleData({
      hints: [recurringHint({
        amount: "600", occurrence_count: 6, first_date: "2026-06-05", last_date: "2026-11-05",
        min_gap_days: 30, max_gap_days: 31,
      })],
    });
    const projection = buildMonthPaceProjection(current, data);

    expect(projection?.dailyRate).toEqual({ numerator: "50", denominator: 6 });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "5100", denominator: 6 });
  });

  it("steps an overdue item today and marks it overdue", () => {
    const current = budget({
      cutoff: "2026-11-22",
      evaluation_date: "2026-11-22",
    });
    const data = scheduleData({
      forecast: forecastWith([forecastItem({
        source: "recurring", schedule_id: null, confidence: "high", label: "Synthetic subscription",
        amount: "50", expected_date: "2026-11-05", past_due: false,
      })]),
    });
    const projection = buildMonthPaceProjection(current, data);

    expect(projection?.points[0]?.day).toBe(22);
    expect(projection?.points[0]?.before).toEqual({ numerator: "2200", denominator: 22 });
    expect(projection?.points[0]?.value).toEqual({ numerator: "3300", denominator: 22 });
    expect(projection?.points[0]?.items[0]).toMatchObject({ expectedDate: "2026-11-05", stepDay: 22, overdue: true });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "4100", denominator: 22 });
  });

  it("falls back to the pure calendar-day trend for an empty schedule", () => {
    const projection = buildMonthPaceProjection(budget(), scheduleData());

    expect(projection?.dailyRate).toEqual({ numerator: "100", denominator: 10 });
    expect(projection?.points[0]?.value).toEqual({ numerator: "1000", denominator: 10 });
    expect(projection?.points.at(-1)?.value).toEqual({ numerator: "3000", denominator: 10 });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "3000", denominator: 10 });
    expect(projection?.projectedRemaining).toEqual({ numerator: "97000", denominator: 10 });
    expect(projection?.scheduledItems).toEqual([]);
  });

  it("keeps PLN and EUR schedules and paid items separate", () => {
    const data: MonthPaceScheduleData = {
      forecast: forecastWith([
        forecastItem({ label: "PLN step", amount: "100", expected_date: "2026-11-20" }),
        forecastItem({ label: "EUR step", amount: "500", currency: "EUR", expected_date: "2026-11-20" }),
      ]),
      mortgages: mortgagesOf([mortgageSchedule({
        id: "eur-paid", currency: "EUR", amount: "9000", paid_months: ["2026-11"],
      })]),
      recurring: recurringOf([recurringHint({
        currency: "EUR", amount: "7000", occurrence_count: 6, last_date: "2026-11-05",
        min_gap_days: 30, max_gap_days: 31,
      })]),
    };
    const pln = buildMonthPaceProjection(budget(), data);
    const eur = buildMonthPaceProjection(budget({
      currency: "EUR",
      summary: { start_budget: "10000", spent: "20000", remaining: "-10000" },
    }), data);

    expect(pln?.scheduledItems.map((item) => item.label)).toEqual(["PLN step"]);
    expect(pln?.dailyRate).toEqual({ numerator: "100", denominator: 10 });
    expect(eur?.scheduledItems.map((item) => item.label)).toEqual(["EUR step"]);
    expect(eur?.dailyRate).toEqual({ numerator: "4000", denominator: 10 });
  });

  it("steps medium recurring items as approximate while leaving category-baseline estimates in the trend", () => {
    const medium = forecastItem({
      source: "recurring", schedule_id: null, confidence: "medium", label: "GridPower Utility",
      amount: "200", expected_date: "2026-11-20",
    });
    const baseline = {
      ...forecastItem({ amount: "300", expected_date: "2026-11-21", confidence: "estimated" }),
      source: "category_baseline",
    } as unknown as AnalyticsForecastItem;
    const projection = buildMonthPaceProjection(budget(), scheduleData({
      forecast: forecastWith([medium, baseline]),
    }));

    expect(projection?.scheduledItems).toEqual([{
      label: "GridPower Utility",
      amount: "200",
      expectedDate: "2026-11-20",
      stepDay: 20,
      overdue: false,
      estimated: true,
      approximate: true,
    }]);
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "5000", denominator: 10 });
  });

  it("keeps unrelated medium and 3-month recurring bills separate from mortgages unless forecast deduplicates them", () => {
    const current = budget({
      cutoff: "2026-11-10",
      evaluation_date: "2026-11-10",
      summary: { start_budget: "10000", spent: "800", remaining: "9200" },
    });
    // Irregular gap spread (> 7 days) => medium confidence.
    const mediumPaidHint = recurringHint({
      label: "GridPower Utility", amount: "300", occurrence_count: 3, distinct_months: 3,
      first_date: "2026-09-05", last_date: "2026-11-05", min_gap_days: 23, max_gap_days: 34,
    });
    const unmarkedMortgage = mortgageSchedule({ id: "mtg-unmarked", amount: "300", due_day: 5, paid_months: [] });
    const projection = buildMonthPaceProjection(current, scheduleData({
      forecast: forecastWith([forecastItem({
        schedule_id: "mtg-unmarked", label: "Unmarked Mortgage", amount: "300", expected_date: "2026-11-05", past_due: true,
      })]),
      schedules: [unmarkedMortgage],
      hints: [mediumPaidHint],
    }));

    // Medium hint is subtracted from discretionary trend (800 - 300 = 500) AND does not suppress the unmarked mortgage.
    expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(projection?.scheduledItems).toHaveLength(1);
    expect(projection?.scheduledItems[0]).toMatchObject({
      label: "Unmarked Mortgage", approximate: false, estimated: false, overdue: true,
    });

    // An unrelated 3-month tight-gap utility of the same amount within 5 days must NOT hide an unmarked mortgage
    // without an authoritative forecast deduplication.
    const tightThreeMonthHint = recurringHint({
      label: "Northside HOA", amount: "300", occurrence_count: 3, distinct_months: 3,
      first_date: "2026-09-05", last_date: "2026-11-05", min_gap_days: 28, max_gap_days: 33,
    });
    const unmarkedWithTightUtility = buildMonthPaceProjection(current, scheduleData({
      forecast: forecastWith([forecastItem({
        schedule_id: "mtg-unmarked", label: "Unmarked Mortgage", amount: "300", expected_date: "2026-11-05", past_due: true,
      })]),
      schedules: [unmarkedMortgage],
      hints: [tightThreeMonthHint],
    }));
    expect(unmarkedWithTightUtility?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(unmarkedWithTightUtility?.scheduledItems.map((item) => item.label)).toEqual(["Unmarked Mortgage"]);

    // Without forecast deduplication, a marked-paid mortgage must NOT absorb an unrelated medium recurring debit.
    const explicitPaidWithUnrelatedMedium = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-10",
        evaluation_date: "2026-11-10",
        summary: { start_budget: "10000", spent: "800", remaining: "9200" },
      }),
      scheduleData({
        schedules: [mortgageSchedule({ id: "mtg-paid-med", amount: "300", due_day: 5, paid_months: ["2026-11"] })],
        hints: [mediumPaidHint],
      }),
    );
    expect(explicitPaidWithUnrelatedMedium?.dailyRate).toEqual({ numerator: "200", denominator: 10 });
    expect(explicitPaidWithUnrelatedMedium?.scheduledItems).toEqual([]);

    // Even a generic exact-amount backend deduplication (match_type omitted) for an ordinary utility
    // must NOT remove an unmarked mortgage step or absorb that utility into a paid mortgage.
    const genericExactDedup = buildMonthPaceProjection(current, scheduleData({
      forecast: {
        months: [{
          month: "2026-11",
          currencies: [],
          items: [forecastItem({
            schedule_id: "mtg-unmarked", label: "Unmarked Mortgage", amount: "300",
            expected_date: "2026-11-05", past_due: true,
          })],
        }],
        deduplications: [forecastDeduplication({
          schedule_id: "mtg-unmarked", recurring_label: "Northside HOA", amount: "300",
          matched_due_date: "2026-11-05", last_observed_date: "2026-11-05", day_distance: 0, account_stale: false,
        })],
      },
      schedules: [unmarkedMortgage],
      hints: [tightThreeMonthHint],
    }));
    expect(genericExactDedup?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(genericExactDedup?.scheduledItems.map((item) => item.label)).toEqual(["Unmarked Mortgage"]);

    // With a loan-specific forecast deduplication (match_type: inferred/linked), an unmarked mortgage
    // stays in scheduledItems (consistent with forecast.py) while a marked paid_months mortgage pairs
    // 1:1 with the medium-confidence loan debit without double subtraction.
    const mediumLoanHint = recurringHint({
      label: "RATA KREDYTU NR LOAN778899", label_source: "description", amount: "300",
      occurrence_count: 3, distinct_months: 3,
      first_date: "2026-09-05", last_date: "2026-11-05", min_gap_days: 23, max_gap_days: 34,
    });
    const dedupedUnmarked = buildMonthPaceProjection(current, scheduleData({
      forecast: {
        months: [{
          month: "2026-11",
          currencies: [],
          items: [forecastItem({
            schedule_id: "mtg-unmarked", label: "Unmarked Mortgage", amount: "300",
            expected_date: "2026-11-05", past_due: true,
          })],
        }],
        deduplications: [forecastDeduplication({
          schedule_id: "mtg-unmarked", recurring_label: "RATA KREDYTU NR ••••8899", amount: "300",
          matched_due_date: "2026-11-05", last_observed_date: "2026-11-05", day_distance: 0,
          match_type: "inferred", amount_delta: "0", account_stale: false,
        })],
      },
      schedules: [unmarkedMortgage],
      hints: [mediumLoanHint],
    }));
    expect(dedupedUnmarked?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(dedupedUnmarked?.scheduledItems.map((item) => item.label)).toEqual(["Unmarked Mortgage"]);

    const dedupedPaidMedium = buildMonthPaceProjection(current, scheduleData({
      forecast: {
        months: [{
          month: "2026-11",
          currencies: [],
          items: [forecastItem({
            schedule_id: "mtg-paid-loan", label: "Paid Mortgage", amount: "300",
            expected_date: "2026-11-05", past_due: true,
          })],
        }],
        deduplications: [forecastDeduplication({
          schedule_id: "mtg-paid-loan", recurring_label: "RATA KREDYTU NR ••••8899", amount: "300",
          matched_due_date: "2026-11-05", last_observed_date: "2026-11-05", day_distance: 0,
          match_type: "inferred", amount_delta: "0", account_stale: false,
        })],
      },
      schedules: [mortgageSchedule({ id: "mtg-paid-loan", amount: "300", due_day: 5, paid_months: ["2026-11"] })],
      hints: [mediumLoanHint],
    }));
    expect(dedupedPaidMedium?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(dedupedPaidMedium?.scheduledItems).toEqual([]);
  });

  it("never suppresses unmarked mortgages from bank titles and pairs paid schedules by unambiguous identity", () => {
    // 1. Linked insurance, fee, or interest-only debits never suppress an unmarked mortgage step,
    // because paid_months is the sole source of truth for step removal (matching forecast.py).
    for (const [dedupLabel, hintLabel, amount] of [
      ["SKŁADKA MIESIĘCZNA BEZP KREDYT ••••0001", "SKŁADKA MIESIĘCZNA BEZP KREDYT 92000001", "100"],
      ["LOAN SERVICE FEE ••••8877", "LOAN SERVICE FEE LOAN998877", "50"],
      ["KREDYT NR ••••8877 ODSETKI", "KREDYT NR LOAN998877 ODSETKI", "300"],
      ["Mortgage interest repayment ••••8877", "Mortgage interest repayment LOAN998877", "300"],
      ["MORTGAGE REPAYMENT – INTEREST ON THE OUTSTANDING LOAN PRINCIPAL ••••8877", "MORTGAGE REPAYMENT – INTEREST ON THE OUTSTANDING LOAN PRINCIPAL LOAN998877", "300"],
    ] as const) {
      const unmarkedProj = buildMonthPaceProjection(
        budget({
          cutoff: "2026-11-16",
          evaluation_date: "2026-11-16",
          summary: { start_budget: "10000", spent: String(500 + Number(amount)), remaining: String(9500 - Number(amount)) },
        }),
        scheduleData({
          forecast: {
            months: [{
              month: "2026-11",
              currencies: [],
              items: [forecastItem({
                schedule_id: "mtg-unmarked-aux", label: "Home Loan", amount: "2000",
                expected_date: "2026-11-15", past_due: true,
              })],
            }],
            deduplications: [forecastDeduplication({
              schedule_id: "mtg-unmarked-aux", recurring_label: dedupLabel, amount,
              matched_due_date: "2026-11-15", last_observed_date: "2026-11-16", day_distance: 1,
              match_type: "linked", amount_delta: String(Number(amount) - 2000), account_stale: false,
            })],
          },
          schedules: [mortgageSchedule({
            id: "mtg-unmarked-aux", label: "Home Loan", amount: "2000", due_day: 15, paid_months: [],
          })],
          hints: [recurringHint({
            label: hintLabel, label_source: "description", amount,
            occurrence_count: 6, first_date: "2026-06-16", last_date: "2026-11-16", min_gap_days: 30, max_gap_days: 31,
          })],
        }),
      );
      expect(unmarkedProj?.scheduledItems.map((item) => item.label)).toEqual(["Home Loan"]);
      expect(unmarkedProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });
    }

    // When a final instalment IS marked paid in paid_months, any combined principal-and-interest title
    // (including one printing remaining balance SALDO KAPITAŁU: 0,00) reconciles cleanly once.
    const finalInstalmentProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
      }),
      scheduleData({
        forecast: {
          months: [{
            month: "2026-11",
            currencies: [],
            items: [forecastItem({
              schedule_id: "mtg-final", label: "Home Loan", amount: "2000",
              expected_date: "2026-11-15", past_due: true,
            })],
          }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-final",
            recurring_label: "RATA KREDYTU – KAPITAŁ: 1800,00, ODSETKI: 200,00, SALDO KAPITAŁU: 0,00 ••••8877",
            amount: "2000", matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
            match_type: "linked", amount_delta: "0", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-final", label: "Home Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU – KAPITAŁ: 1800,00, ODSETKI: 200,00, SALDO KAPITAŁU: 0,00 LOAN998877",
          label_source: "description", amount: "2000",
          occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(finalInstalmentProj?.scheduledItems).toEqual([]);
    expect(finalInstalmentProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });

    // 1b. A linked 50 PLN service fee on a marked-paid 2,000 PLN schedule must NOT displace the 2,000 PLN
    // instalment (nor may a linked "MORTGAGE SERVICE FEE" with matching last4 and no full hash replace it).
    const linkedFeeOnPaidProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "10000", spent: "2550", remaining: "7450" },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-paid-fee", recurring_label: "LOAN SERVICE FEE ••••8877", amount: "50",
            matched_due_date: "2026-11-15", last_observed_date: "2026-11-16", day_distance: 1,
            match_type: "linked", amount_delta: "-1950", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-paid-fee", label: "Home Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "LOAN SERVICE FEE LOAN998877", label_source: "description", amount: "50",
          occurrence_count: 6, first_date: "2026-06-16", last_date: "2026-11-16", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    // Both 2000 marked instalment AND 50 fee are subtracted once -> discretionary = 500.
    expect(linkedFeeOnPaidProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });

    const last4FeeFallbackProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "10000", spent: "2550", remaining: "7450" },
      }),
      scheduleData({
        forecast: { months: [{ month: "2026-11", currencies: [], items: [] }] },
        schedules: [mortgageSchedule({
          id: "mtg-last4-fee", label: "Home Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "MORTGAGE SERVICE FEE LOAN998877", label_source: "description", amount: "50",
          occurrence_count: 6, first_date: "2026-06-16", last_date: "2026-11-16", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(last4FeeFallbackProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });

    // 2. Rule-excluded (matching_only) instalment is recognized as paid (step removed) without subtracting
    // an amount that Month Budget never counted in summary.spent; paired expense instalment + excluded
    // insurance subtracts only the verified expense instalment.
    const excludedInstalmentProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-12",
        evaluation_date: "2026-11-12",
        summary: { start_budget: "10000", spent: "600", remaining: "9400" },
      }),
      scheduleData({
        forecast: {
          months: [{
            month: "2026-11",
            currencies: [],
            items: [forecastItem({
              schedule_id: "mtg-excl", label: "Excluded Loan", amount: "2000",
              expected_date: "2026-11-10", past_due: true,
            })],
          }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-excl", recurring_label: "RATA KREDYTU NR ••••8877", amount: "1985",
            matched_due_date: "2026-11-10", last_observed_date: "2026-11-10", day_distance: 0,
            match_type: "inferred", amount_delta: "-15", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({ id: "mtg-excl", amount: "2000", due_day: 10, paid_months: ["2026-11"] })],
        hints: [],
      }),
    );
    expect(excludedInstalmentProj?.scheduledItems).toEqual([]);
    expect(excludedInstalmentProj?.dailyRate).toEqual({ numerator: "600", denominator: 12 });

    const pairedExcludedInsuranceProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-20",
        evaluation_date: "2026-11-20",
        summary: { start_budget: "10000", spent: "1333", remaining: "8667" },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [
            forecastDeduplication({
              schedule_id: "mtg-pair-excl", recurring_label: "RATA KREDYTU NR ••••0001", amount: "833",
              matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
              match_type: "inferred", amount_delta: "-67", account_stale: false,
            }),
            forecastDeduplication({
              schedule_id: "mtg-pair-excl", recurring_label: "SKŁADKA MIESIĘCZNA BEZP KREDYT ••••0001", amount: "100",
              matched_due_date: "2026-11-15", last_observed_date: "2026-11-16", day_distance: 1,
              match_type: "inferred", amount_delta: "-67", account_stale: false,
            }),
          ],
        },
        schedules: [mortgageSchedule({ id: "mtg-pair-excl", amount: "1000", due_day: 15, paid_months: ["2026-11"] })],
        // Only the 833 instalment is an expense in /recurring; the 100 insurance was rule-excluded.
        hints: [recurringHint({
          label: "RATA KREDYTU NR 91000001", label_source: "description", amount: "833",
          occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(pairedExcludedInsuranceProj?.dailyRate).toEqual({ numerator: "500", denominator: 20 });

    // 3. An explicitly paid mortgage does NOT absorb an unrelated same-amount high-confidence utility,
    // yet DOES pair a unique medium-confidence late-booked mortgage debit (> 5 days) by loan identity.
    const unrelatedHighProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "6500", remaining: "3500" },
      }),
      scheduleData({
        schedules: [mortgageSchedule({
          id: "mtg-explicit-id", label: "Home Loan", amount: "3000", due_day: 5, paid_months: ["2026-11"],
        })],
        hints: [recurringHint({
          label: "Northside HOA", amount: "3000", occurrence_count: 6, distinct_months: 6,
          first_date: "2026-06-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(unrelatedHighProj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    const mediumLateLoanProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "3500", remaining: "6500" },
      }),
      scheduleData({
        schedules: [mortgageSchedule({
          id: "mtg-late-med", label: "Home Loan", amount: "3000", due_day: 5, paid_months: ["2026-11"],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU NR LOAN554433", label_source: "description", amount: "3000",
          occurrence_count: 3, distinct_months: 3, first_date: "2026-09-12", last_date: "2026-11-12",
          min_gap_days: 23, max_gap_days: 35,
        })],
      }),
    );
    expect(mediumLateLoanProj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    // 4. Ambiguous same-amount loans for an unlinked explicit paid schedule are left unmatched rather than merged.
    const ambiguousLoansProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "9500", remaining: "500" },
      }),
      scheduleData({
        schedules: [mortgageSchedule({
          id: "mtg-ambig", label: "Home Loan", amount: "3000", due_day: 5, paid_months: ["2026-11"],
        })],
        hints: [
          recurringHint({
            label: "RATA KREDYTU NR LOAN111111", label_source: "description", amount: "3000",
            occurrence_count: 6, first_date: "2026-06-12", last_date: "2026-11-12", min_gap_days: 30, max_gap_days: 31,
          }),
          recurringHint({
            label: "RATA KREDYTU NR LOAN222222", label_source: "description", amount: "3000",
            occurrence_count: 6, first_date: "2026-06-13", last_date: "2026-11-13", min_gap_days: 30, max_gap_days: 31,
          }),
        ],
      }),
    );
    // Neither competing loan is arbitrarily absorbed: 3000 schedule + 3000 + 3000 loans = 9000 -> discretionary 500.
    expect(ambiguousLoansProj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    // 4b. A competing unmarked active schedule of the same amount and due date creates fallback ambiguity
    // so a late-booked debit (8 days late) is NOT absorbed into the explicitly marked schedule.
    const competingUnmarkedProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "6500", remaining: "3500" },
      }),
      scheduleData({
        forecast: {
          months: [{
            month: "2026-11",
            currencies: [],
            items: [forecastItem({
              schedule_id: "mtg-comp-unmarked", label: "Second Loan", amount: "3000",
              expected_date: "2026-11-05", past_due: true,
            })],
          }],
        },
        schedules: [
          mortgageSchedule({
            id: "mtg-comp-marked", label: "First Loan", amount: "3000", due_day: 5, paid_months: ["2026-11"],
          }),
          mortgageSchedule({
            id: "mtg-comp-unmarked", label: "Second Loan", amount: "3000", due_day: 5, paid_months: [],
          }),
        ],
        hints: [recurringHint({
          label: "Bank Mortgage", amount: "3000", occurrence_count: 6,
          first_date: "2026-06-13", last_date: "2026-11-13", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    // Unmarked schedule still appears, and both 3000 marked mortgage + 3000 ambiguous late debit stay separate -> 500.
    expect(competingUnmarkedProj?.scheduledItems.map((item) => item.label)).toEqual(["Second Loan"]);
    expect(competingUnmarkedProj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    // 4c. An ambiguous stronger exact-label match (two equal-amount schedules both named "Bank Mortgage",
    // due on the 1st and 5th) must NOT fall through to the weaker 10-day instalment tier for a debit on the 13th.
    const tierFallthroughBlockedProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "6500", remaining: "3500" },
      }),
      scheduleData({
        forecast: {
          months: [{
            month: "2026-11",
            currencies: [],
            items: [forecastItem({
              schedule_id: "mtg-label-1st", label: "Bank Mortgage", amount: "3000",
              expected_date: "2026-11-01", past_due: true,
            })],
          }],
        },
        schedules: [
          mortgageSchedule({
            id: "mtg-label-1st", label: "Bank Mortgage", amount: "3000", due_day: 1, paid_months: [],
          }),
          mortgageSchedule({
            id: "mtg-label-5th", label: "Bank Mortgage", amount: "3000", due_day: 5, paid_months: ["2026-11"],
          }),
        ],
        hints: [recurringHint({
          label: "Bank Mortgage", amount: "3000", occurrence_count: 6,
          first_date: "2026-06-13", last_date: "2026-11-13", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(tierFallthroughBlockedProj?.scheduledItems.map((item) => item.label)).toEqual(["Bank Mortgage"]);
    expect(tierFallthroughBlockedProj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    // 5. A conflicting full reference hash vetoes last4 fallback even when the 4-character suffix collides.
    const conflictingHashProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "4500", remaining: "5500" },
      }),
      scheduleData({
        forecast: {
          months: [
            { month: "2026-11", currencies: [], items: [] },
            {
              month: "2026-12",
              currencies: [],
              items: [forecastItem({
                source: "recurring", schedule_id: null, label: "RATA KREDYTU NR ••••8877", amount: "2000",
                expected_date: "2026-12-13", confidence: "high", past_due: false,
                match_references: [{ hash: "hash-different-loan", last4: "8877" }],
              })],
            },
          ],
        },
        schedules: [mortgageSchedule({
          id: "mtg-linked-veto", label: "Rental Loan", amount: "2000", due_day: 5, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-expected-loan", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU NR OTHER998877", label_source: "description", amount: "2000",
          occurrence_count: 6, first_date: "2026-06-13", last_date: "2026-11-13", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    // Conflicting hash vetoes last4 fallback: both 2000 schedule and 2000 other loan stay separate -> discretionary 500.
    expect(conflictingHashProj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    // 5b. A masked-label collision across two future forecast items (same amount, date, and last4)
    // leaves hash attribution ambiguous so the wrong loan cannot inherit the schedule's hash.
    const maskedCollisionProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "4500", remaining: "5500" },
      }),
      scheduleData({
        forecast: {
          months: [
            { month: "2026-11", currencies: [], items: [] },
            {
              month: "2026-12",
              currencies: [],
              items: [
                forecastItem({
                  source: "recurring", schedule_id: null, label: "RATA KREDYTU NR ••••8877", amount: "2000",
                  expected_date: "2026-12-13", confidence: "high", past_due: false,
                  match_references: [{ hash: "hash-expected-loan", last4: "8877" }],
                }),
                forecastItem({
                  source: "recurring", schedule_id: null, label: "RATA KREDYTU NR ••••8877", amount: "2000",
                  expected_date: "2026-12-13", confidence: "high", past_due: false,
                  match_references: [{ hash: "hash-other-loan", last4: "8877" }],
                }),
              ],
            },
          ],
        },
        schedules: [mortgageSchedule({
          id: "mtg-collision", label: "Rental Loan", amount: "2000", due_day: 5, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-expected-loan", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU NR OTHER998877", label_source: "description", amount: "2000",
          occurrence_count: 6, first_date: "2026-06-13", last_date: "2026-11-13", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    // Ambiguous masked-label collision leaves the hint unmatched -> 2000 schedule + 2000 hint -> discretionary 500.
    expect(maskedCollisionProj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    // 6. A matching full reference hash pairs a variable-amount medium-confidence late-booked debit
    // and uses the observed debit amount (1985) under pass_through.
    const linkedLateProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "600", remaining: "9400" },
        pass_through: {
          rent_category_id: "cat-rent",
          mortgage_category_id: "cat-mortgage",
          rent_received: "1985",
          mortgage_debits: "1985",
          mortgage_refunds: "0",
          unapplied_mortgage_refunds: "0",
          matched: "1985",
          unapplied_rent: "0",
          uncovered_mortgage: "0",
        },
      }),
      scheduleData({
        forecast: {
          months: [
            { month: "2026-11", currencies: [], items: [] },
            {
              month: "2026-12",
              currencies: [],
              items: [forecastItem({
                source: "recurring", schedule_id: null, label: "RATA KREDYTU NR ••••8877", amount: "1985",
                expected_date: "2026-12-13", confidence: "medium", past_due: false,
                match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
              })],
            },
          ],
        },
        schedules: [mortgageSchedule({
          id: "mtg-linked-late", label: "Rental Loan", amount: "2000", due_day: 5, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU NR LOAN998877", label_source: "description", amount: "1985",
          occurrence_count: 3, distinct_months: 3, first_date: "2026-09-13", last_date: "2026-11-13",
          min_gap_days: 23, max_gap_days: 35,
        })],
      }),
    );
    expect(linkedLateProj?.dailyRate).toEqual({ numerator: "600", denominator: 15 });

    // 7. Out-of-tolerance full-hash debits on a marked-paid schedule never double-subtract observed + nominal,
    // while keeping the 10% guard so a small unlabelled debit cannot undercut the nominal instalment,
    // and standalone insurance stays separate in recurring deductions.
    const variableDownTier0Proj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
      }),
      scheduleData({
        forecast: {
          months: [
            { month: "2026-11", currencies: [], items: [] },
            {
              month: "2026-12",
              currencies: [],
              items: [forecastItem({
                source: "recurring", schedule_id: null, label: "RATA KREDYTU NR ••••8877", amount: "1600",
                expected_date: "2026-12-13", confidence: "medium", past_due: false,
                match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
              })],
            },
          ],
        },
        schedules: [mortgageSchedule({
          id: "mtg-var-down", label: "Home Loan", amount: "2000", due_day: 5, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU NR LOAN998877", label_source: "description", amount: "1600",
          occurrence_count: 3, distinct_months: 3, first_date: "2026-09-13", last_date: "2026-11-13",
          min_gap_days: 23, max_gap_days: 35,
        })],
      }),
    );
    // Consumes 1600 hint and uses nominal 2000 once (not 1600 + 2000 = 3600) -> discretionary = 500.
    expect(variableDownTier0Proj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    // Under pass_through covering the observed 1600 debit, the 400 nominal shortfall gap is NOT deducted.
    const variableDownTier0PassThroughProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "500", remaining: "9500" },
        pass_through: {
          rent_category_id: "cat-rent",
          mortgage_category_id: "cat-mortgage",
          rent_received: "1600",
          mortgage_debits: "1600",
          mortgage_refunds: "0",
          unapplied_mortgage_refunds: "0",
          matched: "1600",
          unapplied_rent: "0",
          uncovered_mortgage: "0",
        },
      }),
      scheduleData({
        forecast: {
          months: [
            { month: "2026-11", currencies: [], items: [] },
            {
              month: "2026-12",
              currencies: [],
              items: [forecastItem({
                source: "recurring", schedule_id: null, label: "RATA KREDYTU NR ••••8877", amount: "1600",
                expected_date: "2026-12-13", confidence: "medium", past_due: false,
                match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
              })],
            },
          ],
        },
        schedules: [mortgageSchedule({
          id: "mtg-var-down-pt", label: "Rental Loan", amount: "2000", due_day: 5, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU NR LOAN998877", label_source: "description", amount: "1600",
          occurrence_count: 3, distinct_months: 3, first_date: "2026-09-13", last_date: "2026-11-13",
          min_gap_days: 23, max_gap_days: 35,
        })],
      }),
    );
    expect(variableDownTier0PassThroughProj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    // Terse bank titles ("KREDYT NR …") for a verified 1600 variable payment on a 2000 schedule
    // also reconcile via the guarded path instead of subtracting both 1600 and 2000.
    const terseVariableTier0Proj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
      }),
      scheduleData({
        forecast: {
          months: [
            { month: "2026-11", currencies: [], items: [] },
            {
              month: "2026-12",
              currencies: [],
              items: [forecastItem({
                source: "recurring", schedule_id: null, label: "KREDYT NR ••••8877", amount: "1600",
                expected_date: "2026-12-13", confidence: "medium", past_due: false,
                match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
              })],
            },
          ],
        },
        schedules: [mortgageSchedule({
          id: "mtg-terse-t0", label: "Home Loan", amount: "2000", due_day: 5, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "KREDYT NR LOAN998877", label_source: "description", amount: "1600",
          occurrence_count: 3, distinct_months: 3, first_date: "2026-09-13", last_date: "2026-11-13",
          min_gap_days: 23, max_gap_days: 35,
        })],
      }),
    );
    expect(terseVariableTier0Proj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    // A variable principal-and-interest payment ("RATA KREDYTU – KAPITAŁ: 1400, ODSETKI: 200", 1600 PLN)
    // reconciles via the guarded path in Pass 2 Tier 0 instead of subtracting both 1600 and 2000.
    const principalInterestTier0Proj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
      }),
      scheduleData({
        forecast: {
          months: [
            { month: "2026-11", currencies: [], items: [] },
            {
              month: "2026-12",
              currencies: [],
              items: [forecastItem({
                source: "recurring", schedule_id: null,
                label: "RATA KREDYTU – KAPITAŁ: 1400, ODSETKI: 200 ••••8877",
                amount: "1600", expected_date: "2026-12-13", confidence: "medium", past_due: false,
                match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
              })],
            },
          ],
        },
        schedules: [mortgageSchedule({
          id: "mtg-pi-t0", label: "Home Loan", amount: "2000", due_day: 5, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU – KAPITAŁ: 1400, ODSETKI: 200 LOAN998877", label_source: "description",
          amount: "1600", occurrence_count: 3, distinct_months: 3, first_date: "2026-09-13", last_date: "2026-11-13",
          min_gap_days: 23, max_gap_days: 35,
        })],
      }),
    );
    expect(principalInterestTier0Proj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    const variableUpTier0Proj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "2900", remaining: "7100" },
      }),
      scheduleData({
        forecast: {
          months: [
            { month: "2026-11", currencies: [], items: [] },
            {
              month: "2026-12",
              currencies: [],
              items: [forecastItem({
                source: "recurring", schedule_id: null, label: "RATA KREDYTU NR ••••8877", amount: "2400",
                expected_date: "2026-12-13", confidence: "medium", past_due: false,
                match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
              })],
            },
          ],
        },
        schedules: [mortgageSchedule({
          id: "mtg-var-up", label: "Home Loan", amount: "2000", due_day: 5, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU NR LOAN998877", label_source: "description", amount: "2400",
          occurrence_count: 3, distinct_months: 3, first_date: "2026-09-13", last_date: "2026-11-13",
          min_gap_days: 23, max_gap_days: 35,
        })],
      }),
    );
    // Consumes 2400 hint and subtracts observed 2400 once (not 2400 + 2000 = 4400) -> discretionary = 500.
    expect(variableUpTier0Proj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });

    const standaloneInsuranceTier0Proj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "2600", remaining: "7400" },
      }),
      scheduleData({
        forecast: {
          months: [
            { month: "2026-11", currencies: [], items: [] },
            {
              month: "2026-12",
              currencies: [],
              items: [forecastItem({
                source: "recurring", schedule_id: null, label: "SKŁADKA UBEZP KREDYT NR ••••8877", amount: "100",
                expected_date: "2026-12-13", confidence: "high", past_due: false,
                match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
              })],
            },
          ],
        },
        schedules: [mortgageSchedule({
          id: "mtg-ins-only", label: "Home Loan", amount: "2000", due_day: 5, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "SKŁADKA UBEZP KREDYT NR LOAN998877", label_source: "description", amount: "100",
          occurrence_count: 6, first_date: "2026-06-13", last_date: "2026-11-13", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    // Standalone insurance (100) stays separate from the 2000 nominal instalment -> discretionary = 500.
    expect(standaloneInsuranceTier0Proj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });
  });

  it("reconciles variable-amount, paired, and bank-creditor loans via forecast deduplications under pass_through", () => {
    // Variable-amount loan debit (1985 vs 2000 schedule) with masked loan reference and 100% rent pass_through.
    const variableBudget = budget({
      cutoff: "2026-11-12",
      evaluation_date: "2026-11-12",
      summary: { start_budget: "10000", spent: "600", remaining: "9400" },
      pass_through: {
        rent_category_id: "cat-rent",
        mortgage_category_id: "cat-mortgage",
        rent_received: "1985",
        mortgage_debits: "1985",
        mortgage_refunds: "0",
        unapplied_mortgage_refunds: "0",
        matched: "1985",
        unapplied_rent: "0",
        uncovered_mortgage: "0",
      },
    });
    const variableProj = buildMonthPaceProjection(variableBudget, scheduleData({
      forecast: {
        months: [{
          month: "2026-11",
          currencies: [],
          items: [forecastItem({
            schedule_id: "mtg-var", label: "Rental Loan", amount: "2000",
            expected_date: "2026-11-10", past_due: true,
          })],
        }],
        deduplications: [forecastDeduplication({
          schedule_id: "mtg-var", recurring_label: "RATA KREDYTU NR ••••8877", amount: "1985",
          matched_due_date: "2026-11-10", last_observed_date: "2026-11-10", day_distance: 0,
          match_type: "inferred", amount_delta: "-15", account_stale: false,
        })],
      },
      schedules: [mortgageSchedule({ id: "mtg-var", amount: "2000", due_day: 10, paid_months: ["2026-11"] })],
      hints: [recurringHint({
        label: "RATA KREDYTU NR LOAN998877", label_source: "description", amount: "1985",
        occurrence_count: 3, distinct_months: 3, first_date: "2026-09-10", last_date: "2026-11-10",
        min_gap_days: 30, max_gap_days: 31,
      })],
    }));
    // Rent covered the 1985 debit completely -> discretionary remains all 600, paid mortgage is no longer stepped.
    expect(variableProj?.dailyRate).toEqual({ numerator: "600", denominator: 12 });
    expect(variableProj?.scheduledItems).toEqual([]);

    // Even before the user marks paid_months, the observed variable debit still nets cleanly under pass_through
    // without gross subtraction while the unmarked mortgage step stays visible.
    const unmarkedVariableProj = buildMonthPaceProjection(variableBudget, scheduleData({
      forecast: {
        months: [{
          month: "2026-11",
          currencies: [],
          items: [forecastItem({
            schedule_id: "mtg-var", label: "Rental Loan", amount: "2000",
            expected_date: "2026-11-10", past_due: true,
          })],
        }],
        deduplications: [forecastDeduplication({
          schedule_id: "mtg-var", recurring_label: "RATA KREDYTU NR ••••8877", amount: "1985",
          matched_due_date: "2026-11-10", last_observed_date: "2026-11-10", day_distance: 0,
          match_type: "inferred", amount_delta: "-15", account_stale: false,
        })],
      },
      schedules: [mortgageSchedule({ id: "mtg-var", amount: "2000", due_day: 10, paid_months: [] })],
      hints: [recurringHint({
        label: "RATA KREDYTU NR LOAN998877", label_source: "description", amount: "1985",
        occurrence_count: 3, distinct_months: 3, first_date: "2026-09-10", last_date: "2026-11-10",
        min_gap_days: 30, max_gap_days: 31,
      })],
    }));
    expect(unmarkedVariableProj?.dailyRate).toEqual({ numerator: "600", denominator: 12 });
    expect(unmarkedVariableProj?.scheduledItems.map((item) => item.label)).toEqual(["Rental Loan"]);

    // Bank-creditor hint ("Synthetic Bank") matched to a remittance-titled inferred loan deduplication,
    // while an unrelated same-date same-amount utility projected in 2026-12 stays in recurringAmounts.
    const creditorMismatchProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "2600", remaining: "7400" },
        pass_through: {
          rent_category_id: "cat-rent",
          mortgage_category_id: "cat-mortgage",
          rent_received: "1985",
          mortgage_debits: "1985",
          mortgage_refunds: "0",
          unapplied_mortgage_refunds: "0",
          matched: "1985",
          unapplied_rent: "0",
          uncovered_mortgage: "0",
        },
      }),
      scheduleData({
        forecast: {
          months: [
            { month: "2026-11", currencies: [], items: [] },
            {
              month: "2026-12",
              currencies: [],
              items: [forecastItem({
                source: "recurring", schedule_id: null, label: "Office Co-Op", amount: "1985",
                expected_date: "2026-12-10", confidence: "high", past_due: false,
              })],
            },
          ],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-bank", recurring_label: "RATA KREDYTU NR ••••3456", amount: "1985",
            matched_due_date: "2026-11-10", last_observed_date: "2026-11-10", day_distance: 0,
            match_type: "inferred", amount_delta: "-15", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({ id: "mtg-bank", amount: "2000", due_day: 10, paid_months: ["2026-11"] })],
        hints: [
          recurringHint({
            label: "Office Co-Op", label_source: "counterparty_name", amount: "1985",
            occurrence_count: 6, first_date: "2026-06-10", last_date: "2026-11-10",
            min_gap_days: 30, max_gap_days: 31,
          }),
          recurringHint({
            label: "Synthetic Bank", label_source: "counterparty_name", amount: "1985",
            occurrence_count: 6, first_date: "2026-06-10", last_date: "2026-11-10",
            min_gap_days: 30, max_gap_days: 31,
          }),
        ],
      }),
    );
    // spent = 0 (covered Synthetic Bank loan) + 1985 (Office Co-Op) + 615 (discretionary) -> discretionary = 615.
    expect(creditorMismatchProj?.dailyRate).toEqual({ numerator: "615", denominator: 15 });

    // Paired instalment (833) + insurance (100) for one schedule (1000) sums observed 933 once, not 1000.
    const pairedProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-20",
        evaluation_date: "2026-11-20",
        summary: { start_budget: "10000", spent: "1433", remaining: "8567" },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [
            forecastDeduplication({
              schedule_id: "mtg-pair", recurring_label: "RATA KREDYTU NR ••••0001", amount: "833",
              matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
              match_type: "inferred", amount_delta: "-67", account_stale: false,
            }),
            forecastDeduplication({
              schedule_id: "mtg-pair", recurring_label: "SKŁADKA MIESIĘCZNA BEZP KREDYT ••••0001", amount: "100",
              matched_due_date: "2026-11-15", last_observed_date: "2026-11-16", day_distance: 1,
              match_type: "inferred", amount_delta: "-67", account_stale: false,
            }),
          ],
        },
        schedules: [mortgageSchedule({ id: "mtg-pair", amount: "1000", due_day: 15, paid_months: ["2026-11"] })],
        hints: [
          recurringHint({
            label: "RATA KREDYTU NR 91000001", label_source: "description", amount: "833",
            occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15",
            min_gap_days: 30, max_gap_days: 31,
          }),
          recurringHint({
            label: "SKŁADKA MIESIĘCZNA BEZP KREDYT 92000001", label_source: "description", amount: "100",
            occurrence_count: 6, first_date: "2026-06-16", last_date: "2026-11-16",
            min_gap_days: 30, max_gap_days: 31,
          }),
        ],
      }),
    );
    expect(pairedProj?.dailyRate).toEqual({ numerator: "500", denominator: 20 });

    // Mixed linked instalment (1700) + inferred insurance companion (300) for one 2000 schedule are validated
    // together by (schedule_id, matched_due_date) so pass_through covers both legs without gross subtraction.
    const mixedLinkedInferredProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "10000", spent: "600", remaining: "9400" },
        pass_through: {
          rent_category_id: "cat-rent",
          mortgage_category_id: "cat-mortgage",
          rent_received: "2000",
          mortgage_debits: "2000",
          mortgage_refunds: "0",
          unapplied_mortgage_refunds: "0",
          matched: "2000",
          unapplied_rent: "0",
          uncovered_mortgage: "0",
        },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [
            forecastDeduplication({
              schedule_id: "mtg-mixed-pair", recurring_label: "RATA KREDYTU NR ••••7766", amount: "1700",
              matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
              match_type: "linked", amount_delta: "-300", account_stale: false,
            }),
            forecastDeduplication({
              schedule_id: "mtg-mixed-pair", recurring_label: "SKŁADKA MIESIĘCZNA BEZP KREDYT ••••7766", amount: "300",
              matched_due_date: "2026-11-15", last_observed_date: "2026-11-16", day_distance: 1,
              match_type: "inferred", amount_delta: "0", account_stale: false,
            }),
          ],
        },
        schedules: [mortgageSchedule({
          id: "mtg-mixed-pair", label: "Rental Loan z ubezpieczeniem", amount: "2000", due_day: 15,
          paid_months: ["2026-11"], match_references: [{ hash: "hash-loan-7766", last4: "7766" }],
        })],
        hints: [
          recurringHint({
            label: "RATA KREDYTU NR LOAN117766", label_source: "description", amount: "1700",
            occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
          }),
          recurringHint({
            label: "SKŁADKA MIESIĘCZNA BEZP KREDYT LOAN227766", label_source: "description", amount: "300",
            occurrence_count: 6, first_date: "2026-06-16", last_date: "2026-11-16", min_gap_days: 30, max_gap_days: 31,
          }),
        ],
      }),
    );
    expect(mixedLinkedInferredProj?.dailyRate).toEqual({ numerator: "600", denominator: 16 });

    // Pass 1 guarded reconciliation for out-of-tolerance linked debits on a marked-paid schedule:
    // a 1600 variable debit subtracts 2000 once (never 1600 + 2000), a 2400 rate hike subtracts 2400 once,
    // and an unlabelled 50 PLN debit keeps the 2000 nominal floor instead of displacing it down to 50.
    const pass1GuardedDownProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-p1-down", recurring_label: "RATA KREDYTU NR ••••8877", amount: "1600",
            matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
            match_type: "linked", amount_delta: "-400", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-p1-down", label: "Home Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU NR LOAN998877", label_source: "description", amount: "1600",
          occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(pass1GuardedDownProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });

    // Under pass_through covering the observed 1600 debit (even alongside a separate non-pass-through
    // nominal schedule of 6287), the 400 nominal shortfall gap is NOT deducted from discretionary spend.
    const pass1GuardedPassThroughProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "20000", spent: "6787", remaining: "13213" },
        pass_through: {
          rent_category_id: "cat-rent",
          mortgage_category_id: "cat-mortgage",
          rent_received: "1600",
          mortgage_debits: "1600",
          mortgage_refunds: "0",
          unapplied_mortgage_refunds: "0",
          matched: "1600",
          unapplied_rent: "0",
          uncovered_mortgage: "0",
        },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-p1-down-pt", recurring_label: "RATA KREDYTU NR ••••8877", amount: "1600",
            matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
            match_type: "linked", amount_delta: "-400", account_stale: false,
          })],
        },
        schedules: [
          mortgageSchedule({
            id: "mtg-p1-down-pt", label: "Rental Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
            match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
          }),
          mortgageSchedule({
            id: "mtg-p1-home", label: "Home Loan", amount: "6287", due_day: 6, paid_months: ["2026-11"],
          }),
        ],
        hints: [recurringHint({
          label: "RATA KREDYTU NR LOAN998877", label_source: "description", amount: "1600",
          occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    // spent = 6287 (Home nominal) + 0 (1600 Rental covered) + 500 (discretionary) -> discretionary = 500.
    expect(pass1GuardedPassThroughProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });

    // Category-wide pass_through debits from a second mortgage (3600 total debits = 1600 verified + 2000
    // nominal fallback, with 1600 rent -> 2000 uncovered) must NOT reinstate the 400 guarded gap.
    const pass1CategoryWidePassThroughProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "20000", spent: "2500", remaining: "17500" },
        pass_through: {
          rent_category_id: "cat-rent",
          mortgage_category_id: "cat-mortgage",
          rent_received: "1600",
          mortgage_debits: "3600",
          mortgage_refunds: "0",
          unapplied_mortgage_refunds: "0",
          matched: "1600",
          unapplied_rent: "0",
          uncovered_mortgage: "2000",
        },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-cat-var", recurring_label: "RATA KREDYTU NR ••••8877", amount: "1600",
            matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
            match_type: "linked", amount_delta: "-400", account_stale: false,
          })],
        },
        schedules: [
          mortgageSchedule({
            id: "mtg-cat-var", label: "Rental Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
            match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
          }),
          mortgageSchedule({
            id: "mtg-cat-nom", label: "Second Loan", amount: "2000", due_day: 6, paid_months: ["2026-11"],
          }),
        ],
        hints: [recurringHint({
          label: "RATA KREDYTU NR LOAN998877", label_source: "description", amount: "1600",
          occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    // spent = 2000 (uncovered_mortgage) + 500 (discretionary) -> deducts 2000 (not 2400) -> discretionary = 500.
    expect(pass1CategoryWidePassThroughProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });

    const pass1GuardedUpProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "10000", spent: "2900", remaining: "7100" },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-p1-up", recurring_label: "RATA KREDYTU NR ••••8877", amount: "2400",
            matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
            match_type: "linked", amount_delta: "400", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-p1-up", label: "Home Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU NR LOAN998877", label_source: "description", amount: "2400",
          occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(pass1GuardedUpProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });

    // Small auxiliary debits ("KREDYT NR ••••8877 ANEKS", 50 PLN) stay separate alongside the 2000
    // nominal instalment (2050 total -> discretionary = 500 from 2550 spent); variable terse and
    // principal+interest payments (1600 PLN) reconcile via the guarded path without double deduction;
    // and interest-only debits stay separate.
    const pass1UnlabelledSmallProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "10000", spent: "2550", remaining: "7450" },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-p1-small", recurring_label: "KREDYT NR ••••8877 ANEKS", amount: "50",
            matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
            match_type: "linked", amount_delta: "-1950", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-p1-small", label: "Home Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "KREDYT NR LOAN998877 ANEKS", label_source: "description", amount: "50",
          occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(pass1UnlabelledSmallProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });

    const pass1PrincipalInterestProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-p1-pi", recurring_label: "RATA KREDYTU – KAPITAŁ: 1400, ODSETKI: 200 ••••8877",
            amount: "1600", matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
            match_type: "linked", amount_delta: "-400", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-p1-pi", label: "Home Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "RATA KREDYTU – KAPITAŁ: 1400, ODSETKI: 200 LOAN998877", label_source: "description",
          amount: "1600", occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15",
          min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(pass1PrincipalInterestProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });

    const pass1TerseVariableProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-p1-terse", recurring_label: "KREDYT NR ••••8877", amount: "1600",
            matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
            match_type: "linked", amount_delta: "-400", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-p1-terse", label: "Home Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "KREDYT NR LOAN998877", label_source: "description", amount: "1600",
          occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(pass1TerseVariableProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });

    const pass1InterestOnlyProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "10000", spent: "2800", remaining: "7200" },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-p1-int",
            recurring_label: "MORTGAGE REPAYMENT – INTEREST ON THE OUTSTANDING LOAN PRINCIPAL ••••8877",
            amount: "300", matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
            match_type: "linked", amount_delta: "-1700", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-p1-int", label: "Home Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "MORTGAGE REPAYMENT – INTEREST ON THE OUTSTANDING LOAN PRINCIPAL LOAN998877",
          label_source: "description", amount: "300",
          occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    // 2000 nominal instalment + 300 separate interest debit = 2300 -> discretionary = 500.
    expect(pass1InterestOnlyProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });

    // Standalone linked insurance (100) in Pass 1 stays separate from the 2000 marked-paid instalment.
    const pass1StandaloneInsProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-16",
        evaluation_date: "2026-11-16",
        summary: { start_budget: "10000", spent: "2600", remaining: "7400" },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-p1-ins", recurring_label: "SKŁADKA UBEZP KREDYT NR ••••8877", amount: "100",
            matched_due_date: "2026-11-15", last_observed_date: "2026-11-15", day_distance: 0,
            match_type: "linked", amount_delta: "-1900", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-p1-ins", label: "Home Loan", amount: "2000", due_day: 15, paid_months: ["2026-11"],
          match_references: [{ hash: "hash-loan-8877", last4: "8877" }],
        })],
        hints: [recurringHint({
          label: "SKŁADKA UBEZP KREDYT NR LOAN998877", label_source: "description", amount: "100",
          occurrence_count: 6, first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(pass1StandaloneInsProj?.dailyRate).toEqual({ numerator: "500", denominator: 16 });
  });

  it("handles cross-month forecast deduplications without hiding current-month due items or over-subtracting", () => {
    // Late-booked prior month instalment (due 2026-10-31, booked 2026-11-02) nets via pass_through
    // without hiding November's own 2026-11-30 mortgage schedule.
    const latePriorProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-10",
        evaluation_date: "2026-11-10",
        summary: { start_budget: "10000", spent: "500", remaining: "9500" },
        pass_through: {
          rent_category_id: "cat-rent",
          mortgage_category_id: "cat-mortgage",
          rent_received: "2000",
          mortgage_debits: "2000",
          mortgage_refunds: "0",
          unapplied_mortgage_refunds: "0",
          matched: "2000",
          unapplied_rent: "0",
          uncovered_mortgage: "0",
        },
      }),
      scheduleData({
        forecast: {
          months: [{
            month: "2026-11",
            currencies: [],
            items: [forecastItem({
              schedule_id: "mtg-eom", label: "Month-End Loan", amount: "2000",
              expected_date: "2026-11-30", past_due: false,
            })],
          }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-eom", recurring_label: "RATA KREDYTU NR ••••4321", amount: "2000",
            matched_due_date: "2026-10-31", last_observed_date: "2026-11-02", day_distance: 2,
            match_type: "linked", amount_delta: "0", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({ id: "mtg-eom", amount: "2000", due_day: 31, paid_months: ["2026-10"] })],
        hints: [recurringHint({
          label: "RATA KREDYTU NR LOAN54321", label_source: "description", amount: "2000",
          occurrence_count: 6, first_date: "2026-06-02", last_date: "2026-11-02",
          min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(latePriorProj?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(latePriorProj?.scheduledItems.map((item) => item.label)).toEqual(["Month-End Loan"]);

    // Early-paid current month instalment (due 2026-11-01, paid 2026-10-31) suppresses the 2026-11-01 step
    // without subtracting schedule.amount from November's spending.
    const earlyPaidProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-10",
        evaluation_date: "2026-11-10",
        summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
      }),
      scheduleData({
        forecast: {
          months: [{
            month: "2026-11",
            currencies: [],
            items: [forecastItem({
              schedule_id: "mtg-first", label: "First-of-Month Loan", amount: "2000",
              expected_date: "2026-11-01", past_due: true,
            })],
          }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-first", recurring_label: "RATA KREDYTU NR ••••1111", amount: "2000",
            matched_due_date: "2026-11-01", last_observed_date: "2026-10-31", day_distance: 1,
            match_type: "linked", amount_delta: "0", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({ id: "mtg-first", amount: "2000", due_day: 1, paid_months: ["2026-11"] })],
      }),
    );
    expect(earlyPaidProj?.dailyRate).toEqual({ numerator: "2500", denominator: 10 });
    expect(earlyPaidProj?.scheduledItems).toEqual([]);

    // Early-paid out-of-tolerance instalment (1600 on 2000 schedule, due 2026-11-01, paid 2026-10-31)
    // covers November's schedule without subtracting the 2000 nominal fallback from November spend.
    const earlyPaidVariableProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-10",
        evaluation_date: "2026-11-10",
        summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
      }),
      scheduleData({
        forecast: {
          months: [{
            month: "2026-11",
            currencies: [],
            items: [forecastItem({
              schedule_id: "mtg-first-var", label: "First-of-Month Loan", amount: "2000",
              expected_date: "2026-11-01", past_due: true,
            })],
          }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-first-var", recurring_label: "RATA KREDYTU NR ••••1111", amount: "1600",
            matched_due_date: "2026-11-01", last_observed_date: "2026-10-31", day_distance: 1,
            match_type: "linked", amount_delta: "-400", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({ id: "mtg-first-var", amount: "2000", due_day: 1, paid_months: ["2026-11"] })],
      }),
    );
    expect(earlyPaidVariableProj?.dailyRate).toEqual({ numerator: "2500", denominator: 10 });
    expect(earlyPaidVariableProj?.scheduledItems).toEqual([]);

    // A small same-loan debit on October 31 ("KREDYT NR ••••8877 ANEKS", 50 PLN) without an explicit
    // instalment title must NOT suppress November's 2000 nominal fallback when the real payment occurred in November.
    const earlySmallSameLoanProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-10",
        evaluation_date: "2026-11-10",
        summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-first-aneks", recurring_label: "KREDYT NR ••••8877 ANEKS", amount: "50",
            matched_due_date: "2026-11-01", last_observed_date: "2026-10-31", day_distance: 1,
            match_type: "linked", amount_delta: "-1950", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({ id: "mtg-first-aneks", amount: "2000", due_day: 1, paid_months: ["2026-11"] })],
      }),
    );
    // 2000 nominal fallback still subtracted from 2500 November spend -> discretionary = 500.
    expect(earlySmallSameLoanProj?.dailyRate).toEqual({ numerator: "500", denominator: 10 });

    // Explicitly interest-only debits on October 31 (including English INTEREST ON THE OUTSTANDING LOAN
    // PRINCIPAL and Polish SPŁATA ODSETEK, even when >= 50% of schedule amount) against a November 1 due
    // date must NOT suppress November's 2000 nominal fallback when the real instalment is in November spend.
    for (const [label, amount] of [
      ["MORTGAGE REPAYMENT – INTEREST ON THE OUTSTANDING LOAN PRINCIPAL ••••8877", "300"],
      ["RATA KREDYTU – SPŁATA ODSETEK ••••8877", "1200"],
    ] as const) {
      const earlyInterestOnlyProj = buildMonthPaceProjection(
        budget({
          cutoff: "2026-11-10",
          evaluation_date: "2026-11-10",
          summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
        }),
        scheduleData({
          forecast: {
            months: [{ month: "2026-11", currencies: [], items: [] }],
            deduplications: [forecastDeduplication({
              schedule_id: "mtg-first-int", recurring_label: label,
              amount, matched_due_date: "2026-11-01", last_observed_date: "2026-10-31", day_distance: 1,
              match_type: "linked", amount_delta: String(Number(amount) - 2000), account_stale: false,
            })],
          },
          schedules: [mortgageSchedule({ id: "mtg-first-int", amount: "2000", due_day: 1, paid_months: ["2026-11"] })],
        }),
      );
      expect(earlyInterestOnlyProj?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    }

    // Late-booked out-of-tolerance prior-month instalment (1600 on 2000 schedule, due 2026-10-31,
    // observed 2026-11-02) nets cleanly via pass_through without hiding November's 2026-11-30 step.
    const latePriorVariableProj = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-10",
        evaluation_date: "2026-11-10",
        summary: { start_budget: "10000", spent: "500", remaining: "9500" },
        pass_through: {
          rent_category_id: "cat-rent",
          mortgage_category_id: "cat-mortgage",
          rent_received: "1600",
          mortgage_debits: "1600",
          mortgage_refunds: "0",
          unapplied_mortgage_refunds: "0",
          matched: "1600",
          unapplied_rent: "0",
          uncovered_mortgage: "0",
        },
      }),
      scheduleData({
        forecast: {
          months: [{
            month: "2026-11",
            currencies: [],
            items: [forecastItem({
              schedule_id: "mtg-eom-var", label: "Month-End Loan", amount: "2000",
              expected_date: "2026-11-30", past_due: false,
            })],
          }],
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-eom-var", recurring_label: "RATA KREDYTU NR ••••4321", amount: "1600",
            matched_due_date: "2026-10-31", last_observed_date: "2026-11-02", day_distance: 2,
            match_type: "linked", amount_delta: "-400", account_stale: false,
          })],
        },
        schedules: [mortgageSchedule({ id: "mtg-eom-var", amount: "2000", due_day: 31, paid_months: ["2026-10"] })],
        hints: [recurringHint({
          label: "RATA KREDYTU NR LOAN54321", label_source: "description", amount: "1600",
          occurrence_count: 6, first_date: "2026-06-02", last_date: "2026-11-02", min_gap_days: 30, max_gap_days: 31,
        })],
      }),
    );
    expect(latePriorVariableProj?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(latePriorVariableProj?.scheduledItems.map((item) => item.label)).toEqual(["Month-End Loan"]);
  });

  it("reads the Warsaw month from a 2-month forecast when UTC is still on the previous month", () => {
    const current = budget({
      period: "2026-12",
      current_month: "2026-12",
      start: "2026-12-01",
      end: "2026-12-31",
      cutoff: "2026-12-01",
      evaluation_date: "2026-12-01",
    });
    const data = scheduleData({
      forecast: {
        evaluation_date: "2026-11-30",
        start_month: "2026-11",
        end_month: "2026-12",
        horizon_months: 2,
        months: [
          { month: "2026-11", currencies: [], items: [] },
          {
            month: "2026-12",
            currencies: [],
            items: [forecastItem({ label: "December step", amount: "2000", expected_date: "2026-12-05", past_due: false })],
          },
        ],
      },
    });
    const projection = buildMonthPaceProjection(current, data);

    expect(projection?.scheduledItems.map((item) => item.label)).toEqual(["December step"]);
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "5100", denominator: 1 });
  });

  it("ignores disabled and out-of-window mortgage schedules in paid amounts and hint matching", () => {
    const current = budget({
      cutoff: "2026-11-10",
      evaluation_date: "2026-11-10",
      summary: { start_budget: "10000", spent: "1000", remaining: "9000" },
    });
    const disabledPaid = mortgageSchedule({
      id: "mtg-disabled", amount: "500", due_day: 5, enabled: false, paid_months: ["2026-11"],
    });
    const futurePaid = mortgageSchedule({
      id: "mtg-future", amount: "300", due_day: 5, start_date: "2026-12-01", paid_months: ["2026-11"],
    });
    const endedPaid = mortgageSchedule({
      id: "mtg-ended", amount: "200", due_day: 5, end_date: "2026-10-31", paid_months: ["2026-11"],
    });
    const partialMonthSkipped = mortgageSchedule({
      id: "mtg-midstart", amount: "150", due_day: 10, start_date: "2026-11-15", paid_months: ["2026-11"],
    });
    const data = scheduleData({
      schedules: [disabledPaid, futurePaid, endedPaid, partialMonthSkipped],
    });
    expect(buildMonthPaceProjection(current, data)?.dailyRate).toEqual({ numerator: "1000", denominator: 10 });

    // Neither a disabled schedule nor an out-of-window schedule may capture a high-confidence recurring hint.
    const hintCapturedCheck = scheduleData({
      schedules: [
        mortgageSchedule({ id: "mtg-disabled-cap", amount: "400", due_day: 5, enabled: false }),
        mortgageSchedule({ id: "mtg-ended-cap", amount: "250", due_day: 5, end_date: "2026-10-31" }),
      ],
      hints: [
        recurringHint({
          label: "Streaming A", amount: "400", occurrence_count: 6,
          first_date: "2026-06-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
        }),
        recurringHint({
          label: "Streaming B", amount: "250", occurrence_count: 6,
          first_date: "2026-06-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
        }),
      ],
    });
    expect(buildMonthPaceProjection(current, hintCapturedCheck)?.dailyRate).toEqual({
      numerator: "350",
      denominator: 10,
    });
  });

  it("does not subtract the rent-covered pass_through.matched share from paid mortgage installments", () => {
    const current = budget({
      cutoff: "2026-11-10",
      evaluation_date: "2026-11-10",
      summary: { start_budget: "10000", spent: "4550", remaining: "5450" },
      pass_through: {
        rent_category_id: "cat-rent",
        mortgage_category_id: "cat-mortgage",
        rent_received: "2000",
        mortgage_debits: "6000",
        mortgage_refunds: "0",
        unapplied_mortgage_refunds: "0",
        matched: "2000",
        unapplied_rent: "0",
        uncovered_mortgage: "4000",
      },
    });
    const data = scheduleData({
      schedules: [mortgageSchedule({ id: "mtg-pt", amount: "6000", due_day: 5, paid_months: ["2026-11"] })],
      hints: [
        recurringHint({
          label: "Bank Mortgage", amount: "6000", occurrence_count: 6,
          first_date: "2026-06-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
        }),
        recurringHint({
          label: "Fiber", amount: "50", occurrence_count: 6,
          first_date: "2026-06-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
        }),
      ],
    });
    const projection = buildMonthPaceProjection(current, data);

    // spent = 4000 (uncovered mortgage) + 50 (Fiber) + 500 (discretionary) -> discretionary = 500.
    // projected = 4550 + 500/10 * 20 = 5550 = 55500 / 10.
    expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "55500", denominator: 10 });

    // Fully rent-covered paid mortgage (matched === amount) still subtracts paid recurring items cleanly.
    const fullyCovered = budget({
      cutoff: "2026-11-10",
      evaluation_date: "2026-11-10",
      summary: { start_budget: "10000", spent: "550", remaining: "9450" },
      pass_through: {
        rent_category_id: "cat-rent",
        mortgage_category_id: "cat-mortgage",
        rent_received: "2000",
        mortgage_debits: "2000",
        mortgage_refunds: "0",
        unapplied_mortgage_refunds: "0",
        matched: "2000",
        unapplied_rent: "0",
        uncovered_mortgage: "0",
      },
    });
    const fullData = scheduleData({
      schedules: [mortgageSchedule({ id: "mtg-full", amount: "2000", due_day: 5, paid_months: ["2026-11"] })],
      hints: [
        recurringHint({
          label: "Fiber", amount: "50", occurrence_count: 6,
          first_date: "2026-06-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
        }),
      ],
    });
    expect(buildMonthPaceProjection(fullyCovered, fullData)?.dailyRate).toEqual({ numerator: "500", denominator: 10 });

    // Unpaid mortgage with an unrelated pass_through.matched still preserves paid recurring subtraction.
    const unpaidWithMatch = budget({
      cutoff: "2026-11-10",
      evaluation_date: "2026-11-10",
      summary: { start_budget: "10000", spent: "550", remaining: "9450" },
      pass_through: {
        rent_category_id: "cat-rent",
        mortgage_category_id: "cat-mortgage",
        rent_received: "1000",
        mortgage_debits: "1000",
        mortgage_refunds: "0",
        unapplied_mortgage_refunds: "0",
        matched: "1000",
        unapplied_rent: "0",
        uncovered_mortgage: "0",
      },
    });
    const unpaidData = scheduleData({
      forecast: forecastWith([forecastItem({
        schedule_id: "mtg-unpaid", amount: "2000", expected_date: "2026-11-25", past_due: false,
      })]),
      schedules: [mortgageSchedule({ id: "mtg-unpaid", amount: "2000", due_day: 25, paid_months: [] })],
      hints: [
        recurringHint({
          label: "Fiber", amount: "50", occurrence_count: 6,
          first_date: "2026-06-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
        }),
      ],
    });
    const unpaidProj = buildMonthPaceProjection(unpaidWithMatch, unpaidData);
    expect(unpaidProj?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(unpaidProj?.scheduledItems).toHaveLength(1);
  });

  it("subtracts pass_through.uncovered_mortgage instead of installment minus matched when a mortgage refund is recognized", () => {
    const current = budget({
      cutoff: "2026-11-10",
      evaluation_date: "2026-11-10",
      summary: { start_budget: "10000", spent: "3500", remaining: "6500" },
      pass_through: {
        rent_category_id: "cat-rent",
        mortgage_category_id: "cat-mortgage",
        rent_received: "2000",
        mortgage_debits: "6000",
        mortgage_refunds: "1000",
        unapplied_mortgage_refunds: "0",
        matched: "2000",
        unapplied_rent: "0",
        uncovered_mortgage: "3000",
      },
    });
    const data = scheduleData({
      schedules: [mortgageSchedule({ id: "mtg-refund", amount: "6000", due_day: 5, paid_months: ["2026-11"] })],
      hints: [
        recurringHint({
          label: "Bank Mortgage", amount: "6000", occurrence_count: 6,
          first_date: "2026-06-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
        }),
      ],
    });
    const projection = buildMonthPaceProjection(current, data);

    // spent = 3000 (uncovered_mortgage = 6000 - 2000 matched - 1000 refund) + 500 discretionary.
    // projected = 3500 + 500/10 * 20 = 4500 = 45000 / 10.
    expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "45000", denominator: 10 });

    // Negative uncovered_mortgage and over-large mortgage_debits stay clamped in [0, paidMortgageUnits].
    const clamped = budget({
      cutoff: "2026-11-10",
      evaluation_date: "2026-11-10",
      summary: { start_budget: "10000", spent: "500", remaining: "9500" },
      pass_through: {
        rent_category_id: "cat-rent",
        mortgage_category_id: "cat-mortgage",
        rent_received: "6000",
        mortgage_debits: "6000",
        mortgage_refunds: "0",
        unapplied_mortgage_refunds: "0",
        matched: "6000",
        unapplied_rent: "0",
        uncovered_mortgage: "-100",
      },
    });
    const clampedProj = buildMonthPaceProjection(clamped, data);
    expect(clampedProj?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
  });

  it("keeps non-pass-through paid schedules subtracted when another paid schedule is in pass-through", () => {
    const current = budget({
      cutoff: "2026-11-10",
      evaluation_date: "2026-11-10",
      summary: { start_budget: "20000", spent: "6787", remaining: "13213" },
      pass_through: {
        rent_category_id: "cat-rent",
        mortgage_category_id: "cat-mortgage",
        rent_received: "2427",
        mortgage_debits: "2427",
        mortgage_refunds: "0",
        unapplied_mortgage_refunds: "0",
        matched: "2427",
        unapplied_rent: "0",
        uncovered_mortgage: "0",
      },
    });
    const data = scheduleData({
      schedules: [
        mortgageSchedule({
          id: "mtg-czerniakowska", label: "Czerniakowska", amount: "2427", due_day: 5, paid_months: ["2026-11"],
        }),
        mortgageSchedule({
          id: "mtg-home", label: "Home", amount: "6287", due_day: 6, paid_months: ["2026-11"],
        }),
      ],
    });
    const projection = buildMonthPaceProjection(current, data);

    // paidMortgageUnits = 2427 + 6287 = 8714; pass_through subtraction = 8714 - 2427 + 0 = 6287.
    // spent = 6287 (Home) + 0 (Czerniakowska covered) + 500 (discretionary) -> discretionary = 500.
    expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "77870", denominator: 10 });
  });

  it("does not double-subtract a paid mortgage booked more than 5 days from its due date", () => {
    const current = budget({
      cutoff: "2026-11-15",
      evaluation_date: "2026-11-15",
      summary: { start_budget: "10000", spent: "3500", remaining: "6500" },
    });
    const data = scheduleData({
      forecast: forecastWith([forecastItem({
        schedule_id: "mtg-late-book", amount: "3000", expected_date: "2026-11-05", past_due: true,
      })]),
      schedules: [mortgageSchedule({ id: "mtg-late-book", amount: "3000", due_day: 5, paid_months: ["2026-11"] })],
      hints: [recurringHint({
        label: "Bank Mortgage", amount: "3000", occurrence_count: 6,
        first_date: "2026-06-12", last_date: "2026-11-12", min_gap_days: 30, max_gap_days: 31,
      })],
    });
    const projection = buildMonthPaceProjection(current, data);

    expect(projection?.scheduledItems).toEqual([]);
    expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 15 });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "60000", denominator: 15 });

    // A second distinct recurring hint of the same amount stays subtracted once.
    const twoHints = scheduleData({
      schedules: [mortgageSchedule({ id: "mtg-late-book", amount: "3000", due_day: 5, paid_months: ["2026-11"] })],
      hints: [
        recurringHint({
          label: "Bank Mortgage", amount: "3000", occurrence_count: 6,
          first_date: "2026-06-12", last_date: "2026-11-12", min_gap_days: 30, max_gap_days: 31,
        }),
        recurringHint({
          label: "Other Monthly", amount: "3000", occurrence_count: 6,
          first_date: "2026-06-14", last_date: "2026-11-14", min_gap_days: 30, max_gap_days: 31,
        }),
      ],
    });
    const twoHintsProj = buildMonthPaceProjection(
      budget({ cutoff: "2026-11-15", evaluation_date: "2026-11-15", summary: { start_budget: "10000", spent: "6500", remaining: "3500" } }),
      twoHints,
    );
    expect(twoHintsProj?.dailyRate).toEqual({ numerator: "500", denominator: 15 });
  });

  it("ignores recurring hints whose last_date is after evaluation_date", () => {
    const current = budget({
      cutoff: "2026-11-10",
      evaluation_date: "2026-11-10",
      summary: { start_budget: "10000", spent: "1000", remaining: "9000" },
    });
    const data = scheduleData({
      forecast: forecastWith([forecastItem({
        schedule_id: "mtg-upcoming", label: "Upcoming Mortgage", amount: "3000", expected_date: "2026-11-15", past_due: false,
      })]),
      schedules: [mortgageSchedule({ id: "mtg-upcoming", amount: "3000", due_day: 15, paid_months: [] })],
      hints: [
        recurringHint({
          label: "Future Mortgage Hint", amount: "3000", occurrence_count: 6,
          first_date: "2026-06-15", last_date: "2026-11-15", min_gap_days: 30, max_gap_days: 31,
        }),
        recurringHint({
          label: "Today Hint", amount: "200", occurrence_count: 6,
          first_date: "2026-06-10", last_date: "2026-11-10", min_gap_days: 30, max_gap_days: 31,
        }),
      ],
    });
    const projection = buildMonthPaceProjection(current, data);

    expect(projection?.scheduledItems.map((item) => item.label)).toEqual(["Upcoming Mortgage"]);
    expect(projection?.dailyRate).toEqual({ numerator: "800", denominator: 10 });
  });
});
