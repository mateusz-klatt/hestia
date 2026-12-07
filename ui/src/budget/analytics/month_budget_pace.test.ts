import { describe, expect, it } from "vitest";
import { forecastDeduplication, forecastItem, forecastOf, monthlyBudgetOf, monthlyBudgetPace, monthlyBudgetPassThrough,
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
    const mortgage = forecastItem({
      source: "mortgage", schedule_id: "mtg-1", confidence: "scheduled", label: "Home Mortgage",
      amount: "1000", expected_date: "2026-11-15", past_due: false,
    });
    const high = forecastItem({
      source: "recurring", schedule_id: null, confidence: "high", label: "Fiber",
      amount: "100", expected_date: "2026-11-18", past_due: false,
    });
    const medium = forecastItem({
      source: "recurring", schedule_id: null, confidence: "medium", label: "Synthetic Cloud",
      amount: "200", expected_date: "2026-11-20", past_due: false,
    });
    const baseline = {
      ...forecastItem({ amount: "300", expected_date: "2026-11-21" }),
      source: "category_baseline",
    } as unknown as AnalyticsForecastItem;
    const projection = buildMonthPaceProjection(budget(), scheduleData({
      forecast: forecastWith([mortgage, high, medium, baseline]),
    }));

    expect(projection?.scheduledItems.map((item) => ({
      label: item.label, estimated: item.estimated, approximate: item.approximate,
    }))).toEqual([
      { label: "Home Mortgage", estimated: false, approximate: false },
      { label: "Fiber", estimated: true, approximate: false },
      { label: "Synthetic Cloud", estimated: true, approximate: true },
    ]);
    // 100/10 * 30 = 300 trend + 1000 mortgage + 100 high + 200 medium = 1600 = 16000 / 10 (300 baseline excluded).
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "16000", denominator: 10 });
  });

  it("subtracts a paid medium-confidence recurring item once from the discretionary trend", () => {
    const current = budget({
      cutoff: "2026-11-10",
      evaluation_date: "2026-11-10",
      summary: { start_budget: "10000", spent: "700", remaining: "9300" },
    });
    const data = scheduleData({
      hints: [recurringHint({
        label: "Synthetic Cloud", amount: "200", occurrence_count: 3, distinct_months: 3,
        first_date: "2026-09-05", last_date: "2026-11-05", min_gap_days: 23, max_gap_days: 35,
        last_report_date: "2026-11-04",
      })],
    });
    const projection = buildMonthPaceProjection(current, data);

    // spent = 200 (paid medium recurring) + 500 (discretionary) -> discretionary = 500.
    expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "17000", denominator: 10 });

    // Neither a medium-confidence hint nor a 3-month high-confidence hint (< 6 occurrences) may mark
    // an unmarked same-amount mortgage paid within 5 days; each stays visible and counts once in recurring.
    for (const hint of [
      recurringHint({
        label: "Synthetic Cloud", amount: "200", occurrence_count: 3, distinct_months: 3,
        first_date: "2026-09-05", last_date: "2026-11-05", min_gap_days: 23, max_gap_days: 35,
        last_report_date: "2026-11-04",
      }),
      recurringHint({
        label: "Three Month Utility", amount: "200", occurrence_count: 3, distinct_months: 3,
        first_date: "2026-09-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
        last_report_date: "2026-11-04",
      }),
    ]) {
      const unmarkedMortgageCollision = buildMonthPaceProjection(
        budget({
          cutoff: "2026-11-10",
          evaluation_date: "2026-11-10",
          summary: { start_budget: "10000", spent: "700", remaining: "9300" },
        }),
        scheduleData({
          forecast: forecastWith([forecastItem({
            source: "mortgage", schedule_id: "mtg-unpaid-200", confidence: "scheduled", label: "Unpaid Mortgage",
            amount: "200", expected_date: "2026-11-08", past_due: true,
          })]),
          schedules: [mortgageSchedule({
            id: "mtg-unpaid-200", label: "Unpaid Mortgage", amount: "200", due_day: 8, paid_months: [],
          })],
          hints: [hint],
        }),
      );
      expect(unmarkedMortgageCollision?.scheduledItems.map((item) => item.label)).toEqual(["Unpaid Mortgage"]);
      expect(unmarkedMortgageCollision?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    }

    // A medium-confidence hint without a verified link is a separate expense from the paid mortgage.
    const paidMortgageLateCollision = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15",
        evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "900", remaining: "9100" },
      }),
      scheduleData({
        schedules: [mortgageSchedule({
          id: "mtg-paid-200", label: "Paid Mortgage", amount: "200", due_day: 5, paid_months: ["2026-11"],
        })],
        hints: [recurringHint({
          label: "Synthetic Cloud", amount: "200", occurrence_count: 3, distinct_months: 3,
          first_date: "2026-09-12", last_date: "2026-11-12", min_gap_days: 23, max_gap_days: 35,
          last_report_date: "2026-11-12",
        })],
      }),
    );
    // spent = 200 (paid mortgage) + 200 (Synthetic Cloud) + 500 (discretionary) -> discretionary = 500.
    expect(paidMortgageLateCollision?.dailyRate).toEqual({ numerator: "500", denominator: 15 });
  });

  it("uses the budget report date and waits for the booked payment", () => {
    const current = budget({
      summary: { start_budget: "10000", spent: "700", remaining: "9300" },
    });
    const hint = recurringHint({
      label: "Synthetic Subscription", amount: "200", occurrence_count: 3, distinct_months: 3,
      first_date: "2026-09-01", last_date: "2026-11-01", min_gap_days: 23, max_gap_days: 38,
    });
    const cases = [
      hint, // A server without a report date cannot show where this payment was counted.
      { ...hint, last_report_date: "2026-10-31" },
      { ...hint, last_report_date: "2026-11-11" },
      { ...hint, last_date: "2026-11-11", last_report_date: "2026-11-09" },
    ];
    for (const entry of cases) {
      const projection = buildMonthPaceProjection(current, scheduleData({ hints: [entry] }));
      expect(projection?.dailyRate).toEqual({ numerator: "700", denominator: 10 });
      expect(projection?.projectedMonthSpend).toEqual({ numerator: "21000", denominator: 10 });
    }

    const paid = buildMonthPaceProjection(current, scheduleData({
      hints: [{ ...hint, last_report_date: "2026-11-01" }],
    }));
    expect(paid?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    expect(paid?.projectedMonthSpend).toEqual({ numerator: "17000", denominator: 10 });
  });

  it("deducts the observed linked instalment once when the scheduled amount differs", () => {
    const cases = [
      { first: "2026-09-09", observed: "2026-11-09", cutoff: "2026-11-10", distance: 4, day: 10, projected: "36000" },
      // The forecast records the late linked debit because this instalment is explicitly paid.
      {
        first: "2026-09-12", observed: "2026-11-12", cutoff: "2026-11-12", distance: 7, day: 12, projected: "40200",
        key: "a".repeat(64),
      },
    ];
    for (const { first, observed, cutoff, distance, day, projected, key } of cases) {
      const projection = buildMonthPaceProjection(
        budget({
          cutoff, evaluation_date: cutoff,
          summary: { start_budget: "10000", spent: "2600", remaining: "7400" },
        }),
        scheduleData({
          forecast: {
            evaluation_date: cutoff,
            months: [{ month: "2026-11", currencies: [], items: [] }],
            deduplications: [forecastDeduplication({
              schedule_id: "mtg-linked-3x",
              recurring_label: key === undefined ? "Synthetic Bank Mortgage" : "RATA KREDYTU NR ••••1234",
              ...(key === undefined ? {} : { matched_evidence_key: key }),
              amount: "2100",
              currency: "PLN",
              matched_due_date: "2026-11-05",
              last_observed_date: observed,
              day_distance: distance,
              match_type: "linked",
              amount_delta: "100",
              account_stale: false,
            })],
          },
          schedules: [mortgageSchedule({
            id: "mtg-linked-3x", label: "Home Loan", amount: "2000", due_day: 5, paid_months: ["2026-11"],
          })],
          hints: [recurringHint({
            label: key === undefined ? "Synthetic Bank Mortgage" : "RATA KREDYTU NR TESTLN1234",
            ...(key === undefined ? {} : { last_evidence_key: key }),
            amount: "2100", occurrence_count: 3, distinct_months: 3,
            first_date: first, last_date: observed, min_gap_days: 23, max_gap_days: 38,
            last_report_date: observed,
          })],
        }),
      );
      expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: day });
      expect(projection?.projectedMonthSpend).toEqual({ numerator: projected, denominator: day });
    }
  });

  it("counts all verified mortgage components as covered by rent", () => {
    const components = [
      { label: "RATA KREDYTU NR TESTLN1234", masked: "RATA KREDYTU NR ••••1234", amount: "2000", delta: "-200", key: "a".repeat(64) },
      { label: "INSURANCE NR TESTLN4321", masked: "INSURANCE NR ••••4321", amount: "200", delta: "-2000", key: "b".repeat(64) },
    ];
    const projection = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15", evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "500", remaining: "9500" },
        pass_through: monthlyBudgetPassThrough({
          rent_received: "2200", mortgage_debits: "2200", matched: "2200", uncovered_mortgage: "0",
        }),
      }),
      scheduleData({
        forecast: {
          months: [{ month: "2026-11", currencies: [], items: [] }],
          deduplications: components.map(({ masked, amount, delta, key }) => forecastDeduplication({
            schedule_id: "mtg-linked-components", recurring_label: masked, amount, currency: "PLN",
            matched_due_date: "2026-11-05", last_observed_date: "2026-11-09",
            day_distance: 4, match_type: "linked", amount_delta: delta, matched_evidence_key: key,
          })),
        },
        schedules: [mortgageSchedule({
          id: "mtg-linked-components", amount: "2200", due_day: 5, paid_months: ["2026-11"],
        })],
        hints: components.map(({ label, amount, key }) => recurringHint({
          label, amount, last_evidence_key: key, occurrence_count: 3, distinct_months: 3,
          first_date: "2026-09-09", last_date: "2026-11-09", min_gap_days: 23, max_gap_days: 38,
          last_report_date: "2026-11-09",
        })),
      }),
    );
    expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 15 });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "15000", denominator: 15 });
  });

  it("counts expected rent once when spent already excludes the covered mortgage", () => {
    const projection = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15", evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "300", remaining: "9700" },
        pace: monthlyBudgetPace({
          basis: "received", budget: "10000", status: "within_budget",
          daily_rate: { numerator: "300", denominator: 15 },
          projected_month_spend: { numerator: "9000", denominator: 15 },
          exhaustion_day: null,
        }),
        pass_through: monthlyBudgetPassThrough({
          rent_received: "0", mortgage_debits: "2000", matched: "2000",
          unapplied_rent: "0", uncovered_mortgage: "0",
        }),
      }),
    );
    expect(projection?.projectedRemaining).toEqual({ numerator: "141000", denominator: 15 });
  });

  it("uses the distinct actual mortgage debits as a floor across rent coverage", () => {
    const principal = recurringHint({
      label: "Synthetic Primary Mortgage", amount: "2000", last_evidence_key: "a".repeat(64),
      last_date: "2026-11-09", last_report_date: "2026-11-09",
    });
    const insurance = recurringHint({
      label: "Synthetic Mortgage Insurance", amount: "200", last_evidence_key: "b".repeat(64),
      last_date: "2026-11-09", last_report_date: "2026-11-09",
    });
    const ordinary = { ...insurance, label: "Synthetic Separate Policy", last_evidence_key: "c".repeat(64) };
    const debitKeys = ["a".repeat(64), "b".repeat(64)];
    const forecast = {
      deduplications: [forecastDeduplication({
        schedule_id: "mtg-paid", recurring_label: principal.label, amount: principal.amount,
        matched_due_date: "2026-11-05", last_observed_date: principal.last_date,
        day_distance: 4, match_type: "linked", amount_delta: "0", matched_evidence_key: "a".repeat(64),
      })],
    };
    const schedules = [mortgageSchedule({
      id: "mtg-paid", amount: "2000", due_day: 5, paid_months: ["2026-11"],
    })];
    const check = (rent: number, includeOrdinary: boolean, hints = [principal, insurance]) => {
      const uncovered = Math.max(0, 2200 - rent);
      const spent = uncovered + (includeOrdinary ? 700 : 500);
      const projection = buildMonthPaceProjection(
        budget({
          cutoff: "2026-11-15", evaluation_date: "2026-11-15",
          summary: { start_budget: "10000", spent: String(spent), remaining: String(10000 - spent) },
          pass_through: monthlyBudgetPassThrough({
            rent_received: String(rent), mortgage_debits: "2200", matched: String(Math.min(rent, 2200)),
            unapplied_rent: String(Math.max(0, rent - 2200)),
            uncovered_mortgage: String(uncovered), mortgage_debit_keys: debitKeys,
          }),
        }),
        scheduleData({ forecast, schedules, hints: includeOrdinary ? [...hints, ordinary] : hints }),
      );
      expect(projection?.dailyRate, `rent ${String(rent)}`).toEqual({ numerator: "500", denominator: 15 });
      expect(projection?.projectedMonthSpend, `rent ${String(rent)}`).toEqual({
        numerator: String((spent + 500) * 15), denominator: 15,
      });
    };

    check(100, false);
    check(100, false, [principal, insurance, { ...insurance, label: "Synthetic Duplicate Insurance Hint" }]);
    for (const rent of [0, 1, 100, 199, 200, 201, 1999, 2000, 2001, 2199, 2200, 2201, 2600]) {
      check(rent, true);
    }
  });

  it("keeps a verified paid mortgage outside the pass-through category as a separate deduction", () => {
    const inside = recurringHint({
      label: "Synthetic Primary Mortgage", amount: "2000", last_evidence_key: "a".repeat(64),
      last_date: "2026-11-09", last_report_date: "2026-11-09",
    });
    const outside = recurringHint({
      label: "Synthetic Other Mortgage", amount: "800", last_evidence_key: "b".repeat(64),
      last_date: "2026-11-09", last_report_date: "2026-11-09",
    });
    const projection = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15", evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "1300", remaining: "8700" },
        pass_through: monthlyBudgetPassThrough({
          rent_received: "2000", mortgage_debits: "2000", matched: "2000", uncovered_mortgage: "0",
          mortgage_debit_keys: ["a".repeat(64)],
        }),
      }),
      scheduleData({
        forecast: {
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-other", recurring_label: outside.label, amount: outside.amount,
            matched_due_date: "2026-11-05", last_observed_date: outside.last_date,
            day_distance: 4, match_type: "linked", amount_delta: "0", matched_evidence_key: "b".repeat(64),
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-other", amount: "800", due_day: 5, paid_months: ["2026-11"],
        })],
        hints: [inside, outside],
      }),
    );
    expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 15 });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "27000", denominator: 15 });
  });

  it("pairs the verified category debit ahead of a closer equal insurance charge", () => {
    const policy = recurringHint({
      label: "Synthetic Ordinary Insurance", amount: "200", last_evidence_key: "b".repeat(64),
      occurrence_count: 6, distinct_months: 6, first_date: "2026-06-05",
      last_date: "2026-11-05", last_report_date: "2026-11-05",
    });
    const current = budget({
      cutoff: "2026-11-30", evaluation_date: "2026-11-30",
      summary: { start_budget: "10000", spent: "1200", remaining: "8800" },
      pass_through: monthlyBudgetPassThrough({
        rent_received: "200", mortgage_debits: "200", matched: "200", uncovered_mortgage: "0",
        mortgage_debit_keys: ["a".repeat(64)],
      }),
    });
    const schedules = [mortgageSchedule({
      id: "mtg-paid", amount: "200", due_day: 5, paid_months: ["2026-11"],
    })];
    for (const [first, booked] of [["2026-06-08", "2026-11-08"], ["2026-06-12", "2026-11-12"]] as const) {
      const mortgage = {
        ...policy, label: "Synthetic Mortgage", last_evidence_key: "a".repeat(64),
        first_date: first, last_date: booked, last_report_date: booked,
      };
      const projection = buildMonthPaceProjection(current, scheduleData({ schedules, hints: [policy, mortgage] }));
      expect(projection?.dailyRate, booked).toEqual({ numerator: "1000", denominator: 30 });
    }
  });

  it("keeps an unmarked mortgage scheduled when category membership cannot establish the recurring match", () => {
    const current = budget({
      pass_through: monthlyBudgetPassThrough({
        rent_received: "200", mortgage_debits: "200", matched: "200", uncovered_mortgage: "0",
        mortgage_debit_keys: ["a".repeat(64)],
      }),
    });
    const projection = buildMonthPaceProjection(current, scheduleData({
      forecast: forecastWith([forecastItem({
        schedule_id: "mtg-unmarked", amount: "200", expected_date: "2026-11-05",
      })]),
      schedules: [mortgageSchedule({ id: "mtg-unmarked", amount: "200", due_day: 5, paid_months: [] })],
      hints: [recurringHint({
        label: "Synthetic Short Mortgage History", amount: "200", last_evidence_key: "a".repeat(64),
        last_date: "2026-11-08", last_report_date: "2026-11-08",
      })],
    }));
    expect(projection?.scheduledItems.map((item) => item.label)).toEqual(["Synthetic Home Loan"]);
  });

  it("uses the net mortgage cost when the monthly budget identifies the recurring debit", () => {
    const key = "a".repeat(64);
    const schedule = mortgageSchedule({
      id: "mtg-paid", amount: "2000", due_day: 5, paid_months: ["2026-11"],
    });
    const cases = [
      {
        first: "2026-09-08", observed: "2026-11-07", maxGap: 37, rent: "2000", uncovered: "0",
        spent: "500", remaining: "9500", projected: "15000", inferred: true,
      },
      {
        first: "2026-09-12", observed: "2026-11-12", maxGap: 38, rent: "1700", uncovered: "300",
        spent: "800", remaining: "9200", projected: "19500", inferred: false,
      },
    ];
    for (const { first, observed, maxGap, rent, uncovered, spent, remaining, projected, inferred } of cases) {
      const hint = recurringHint({
        label: "Synthetic Loan Instalment", amount: "2000", first_date: first, last_date: observed,
        min_gap_days: 23, max_gap_days: maxGap, last_report_date: observed, last_evidence_key: key,
      });
      const projection = buildMonthPaceProjection(
        budget({
          cutoff: "2026-11-15", evaluation_date: "2026-11-15",
          summary: { start_budget: "10000", spent, remaining },
          pass_through: monthlyBudgetPassThrough({
            rent_received: rent, mortgage_debits: "2000", matched: rent, uncovered_mortgage: uncovered,
            mortgage_debit_keys: [key],
          }),
        }),
        scheduleData({
          forecast: {
            deduplications: inferred ? [forecastDeduplication({
              schedule_id: schedule.id, recurring_label: hint.label, amount: hint.amount,
              matched_due_date: "2026-11-05", last_observed_date: observed,
              day_distance: 2, match_type: "inferred", amount_delta: "0",
            })] : [],
          },
          schedules: [schedule],
          hints: [hint],
        }),
      );
      expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 15 });
      expect(projection?.projectedMonthSpend).toEqual({ numerator: projected, denominator: 15 });
    }
  });

  it("deducts a same-amount expense outside the mortgage category even with an inferred forecast match", () => {
    const hint = recurringHint({
      label: "Synthetic Separate Instalment", amount: "2000", first_date: "2026-09-08", last_date: "2026-11-07",
      min_gap_days: 23, max_gap_days: 37, last_report_date: "2026-11-07", last_evidence_key: "b".repeat(64),
    });
    const projection = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-15", evaluation_date: "2026-11-15",
        summary: { start_budget: "10000", spent: "2500", remaining: "7500" },
        pass_through: monthlyBudgetPassThrough({
          rent_received: "2000", mortgage_debits: "2000", matched: "2000", uncovered_mortgage: "0",
          mortgage_debit_keys: ["a".repeat(64)],
        }),
      }),
      scheduleData({
        forecast: {
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-paid", recurring_label: hint.label, amount: hint.amount,
            matched_due_date: "2026-11-05", last_observed_date: hint.last_date,
            day_distance: 2, match_type: "inferred", amount_delta: "0",
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-paid", amount: "2000", due_day: 5, paid_months: ["2026-11"],
        })],
        hints: [hint],
      }),
    );
    expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 15 });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "45000", denominator: 15 });
  });

  it("keeps a coincidentally identical recurring charge separate when only one key exists or keys disagree", () => {
    const key = "a".repeat(64);
    const hint = recurringHint({
      label: "Synthetic Payment", amount: "2100", last_date: "2026-11-09", last_report_date: "2026-11-09",
    });
    for (const [hintKey, auditKey] of [[key, undefined], [undefined, key], [key, "b".repeat(64)]]) {
      const projection = buildMonthPaceProjection(
        budget({ summary: { start_budget: "10000", spent: "4600", remaining: "5400" } }),
        scheduleData({
          forecast: {
            deduplications: [forecastDeduplication({
              schedule_id: "mtg-paid", recurring_label: hint.label, amount: hint.amount,
              matched_due_date: "2026-11-05", last_observed_date: hint.last_date,
              day_distance: 4, match_type: "linked", amount_delta: "100",
              ...(auditKey === undefined ? {} : { matched_evidence_key: auditKey }),
            })],
          },
          schedules: [mortgageSchedule({
            id: "mtg-paid", amount: "2000", due_day: 5, paid_months: ["2026-11"],
          })],
          hints: [{ ...hint, ...(hintKey === undefined ? {} : { last_evidence_key: hintKey }) }],
        }),
      );
      expect(projection?.dailyRate).toEqual({ numerator: "500", denominator: 10 });
    }
  });

  it("keeps a marked instalment out of the pace when its linked payment belongs to the previous budget month", () => {
    const hint = recurringHint({
      label: "Synthetic Bank Mortgage", amount: "2100", occurrence_count: 3, distinct_months: 3,
      first_date: "2026-09-01", last_date: "2026-11-01", min_gap_days: 23, max_gap_days: 38,
      last_report_date: "2026-10-31",
    });
    const projection = buildMonthPaceProjection(
      budget({ summary: { start_budget: "10000", spent: "700", remaining: "9300" } }),
      scheduleData({
        forecast: {
          ...forecastWith([forecastItem({
            schedule_id: "mtg-paid-early", amount: "2000", expected_date: "2026-11-01",
          })]),
          deduplications: [forecastDeduplication({
            schedule_id: "mtg-paid-early", recurring_label: hint.label, amount: hint.amount,
            matched_due_date: "2026-11-01", last_observed_date: hint.last_date,
            day_distance: 0, match_type: "linked", amount_delta: "100",
          })],
        },
        schedules: [mortgageSchedule({
          id: "mtg-paid-early", amount: "2000", due_day: 1, paid_months: ["2026-11"],
        })],
        hints: [hint],
      }),
    );
    expect(projection?.scheduledItems).toEqual([]);
    expect(projection?.dailyRate).toEqual({ numerator: "700", denominator: 10 });
    expect(projection?.projectedMonthSpend).toEqual({ numerator: "21000", denominator: 10 });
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

  it("treats unmarked schedules with fresh keyed linked evidence and a paid housing-fee hint as paid without double counting", () => {
    const keys = ["1".repeat(64), "2".repeat(64), "3".repeat(64), "4".repeat(64)] as const;
    const loans = [
      { id: "mtg-alpha", label: "Synthetic Loan Alpha", scheduled: "2400", actual: "2410", delta: "10", key: keys[0] },
      { id: "mtg-beta", label: "Synthetic Loan Beta", scheduled: "3100", actual: "3100", delta: "0", key: keys[1] },
      { id: "mtg-gamma", label: "Synthetic Loan Gamma", scheduled: "1800", actual: "1790", delta: "-10", key: keys[2] },
    ] as const;
    const housingFee = recurringHint({
      label: "Synthetic Housing Cooperative Fee", amount: "850", occurrence_count: 4, distinct_months: 4,
      first_date: "2026-08-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
      last_report_date: "2026-11-05", last_evidence_key: keys[3],
    });
    // Total spent = 2410 + 3100 + 1790 (7300 loans) + 850 (housing fee) + 700 (discretionary over 7 days) = 8850.
    const current = budget({
      cutoff: "2026-11-07",
      evaluation_date: "2026-11-07",
      summary: { start_budget: "15000", spent: "8850", remaining: "6150" },
      pace: monthlyBudgetPace({ budget: "15000" }),
    });
    const deduplications = loans.map(({ id, label, actual, delta, key }) => forecastDeduplication({
      schedule_id: id,
      schedule_label: label,
      recurring_label: `RATA KREDYTU NR ••••${id.slice(-4).toUpperCase()}`,
      amount: actual,
      currency: "PLN",
      matched_due_date: "2026-11-05",
      last_observed_date: "2026-11-05",
      day_distance: 0,
      match_type: "linked",
      amount_delta: delta,
      matched_evidence_key: key,
      account_stale: false,
    }));
    const schedules = loans.map(({ id, label, scheduled }) => mortgageSchedule({
      id, label, amount: scheduled, due_day: 5, paid_months: [],
    }));
    const hints = [
      ...loans.map(({ id, actual, key }) => recurringHint({
        label: `RATA KREDYTU NR TEST${id.slice(-4).toUpperCase()}`,
        amount: actual,
        occurrence_count: 4,
        distinct_months: 4,
        first_date: "2026-08-05",
        last_date: "2026-11-05",
        min_gap_days: 30,
        max_gap_days: 31,
        last_report_date: "2026-11-05",
        last_evidence_key: key,
      })),
      housingFee,
    ];

    // Works both when the server omits paid items and if a stale/rolling forecast still emitted them.
    for (const items of [
      [],
      loans.map(({ id, label, scheduled }) => forecastItem({
        schedule_id: id, label, amount: scheduled, expected_date: "2026-11-05", past_due: true,
      })),
    ]) {
      const projection = buildMonthPaceProjection(current, scheduleData({
        forecast: { months: [{ month: "2026-11", currencies: [], items }], deduplications },
        schedules,
        hints,
      }));
      expect(projection?.scheduledItems).toEqual([]);
      expect(projection?.dailyRate).toEqual({ numerator: "700", denominator: 7 });
      // 8850 spent + (700 / 7) * 23 remaining days = 8850 + 2300 = 11150 = 78050 / 7 (within 15000 budget).
      expect(projection?.projectedMonthSpend).toEqual({ numerator: "78050", denominator: 7 });
      expect(projection?.status).toBe("within_budget");
    }

    // Consistent with rent pass-through covering mtg-alpha (2000 rent against 2410 debit -> 410 uncovered).
    // Adjusted spent = 410 (uncovered alpha) + 3100 + 1790 + 850 + 700 = 6850.
    const withPassThrough = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-07",
        evaluation_date: "2026-11-07",
        summary: { start_budget: "15000", spent: "6850", remaining: "8150" },
        pace: monthlyBudgetPace({ budget: "15000" }),
        pass_through: monthlyBudgetPassThrough({
          rent_received: "2000", mortgage_debits: "2410", matched: "2000", uncovered_mortgage: "410",
          mortgage_debit_keys: [keys[0]],
        }),
      }),
      scheduleData({
        forecast: { months: [{ month: "2026-11", currencies: [], items: [] }], deduplications },
        schedules,
        hints,
      }),
    );
    expect(withPassThrough?.scheduledItems).toEqual([]);
    expect(withPassThrough?.dailyRate).toEqual({ numerator: "700", denominator: 7 });
    // 6850 + 2300 = 9150 = 64050 / 7.
    expect(withPassThrough?.projectedMonthSpend).toEqual({ numerator: "64050", denominator: 7 });

    // Stale account or unkeyed linked deduplication does not auto-mark an unmarked schedule paid.
    const alphaSchedule = mortgageSchedule({
      id: "mtg-alpha", label: "Synthetic Loan Alpha", amount: "2400", due_day: 5, paid_months: [],
    });
    const alphaHint = recurringHint({
      label: "RATA KREDYTU NR TESTLPHA", amount: "2410", occurrence_count: 4, distinct_months: 4,
      first_date: "2026-08-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
      last_report_date: "2026-11-05", last_evidence_key: keys[0],
    });
    for (const badDedup of [
      forecastDeduplication({
        schedule_id: "mtg-alpha", schedule_label: "Synthetic Loan Alpha",
        recurring_label: "RATA KREDYTU NR ••••LPHA", amount: "2410", currency: "PLN",
        matched_due_date: "2026-11-05", last_observed_date: "2026-11-05", day_distance: 0,
        match_type: "linked", amount_delta: "10", matched_evidence_key: keys[0], account_stale: true,
      }),
      forecastDeduplication({
        schedule_id: "mtg-alpha", schedule_label: "Synthetic Loan Alpha",
        recurring_label: alphaHint.label, amount: "2410", currency: "PLN",
        matched_due_date: "2026-11-05", last_observed_date: "2026-11-05", day_distance: 0,
        match_type: "linked", amount_delta: "10", account_stale: false,
      }),
    ]) {
      const staleOrUnkeyed = buildMonthPaceProjection(current, scheduleData({
        forecast: {
          months: [{
            month: "2026-11",
            currencies: [],
            items: [forecastItem({
              schedule_id: "mtg-alpha", label: "Synthetic Loan Alpha", amount: "2400",
              expected_date: "2026-11-05", past_due: true,
            })],
          }],
          deduplications: [badDedup],
        },
        schedules: [alphaSchedule],
        hints: [alphaHint],
      }));
      expect(staleOrUnkeyed?.scheduledItems.map((item) => ({ label: item.label, overdue: item.overdue }))).toEqual([
        { label: "Synthetic Loan Alpha", overdue: true },
      ]);
    }
  });

  it("honours server auto_paid_months from 0.88.0 without hiding an unpaid mortgage behind companion insurance dedup", () => {
    const insKey = "9".repeat(64);
    const loanKey = "8".repeat(64);
    const insuranceHint = recurringHint({
      label: "UBEZPIECZENIE KREDYTU NR TESTIN5678", amount: "25", occurrence_count: 3, distinct_months: 3,
      first_date: "2026-09-10", last_date: "2026-11-10", min_gap_days: 30, max_gap_days: 31,
      last_report_date: "2026-11-10", last_evidence_key: insKey,
    });
    const insuranceDedup = forecastDeduplication({
      schedule_id: "mtg-alpha",
      schedule_label: "Synthetic Loan Alpha",
      recurring_label: "UBEZPIECZENIE KREDYTU NR ••••5678",
      amount: "25",
      currency: "PLN",
      matched_due_date: "2026-11-05",
      last_observed_date: "2026-11-10",
      day_distance: 5,
      match_type: "linked",
      amount_delta: "-2375",
      matched_evidence_key: insKey,
      account_stale: false,
    });
    // Spent = 25 (November companion insurance) + 2000 (discretionary over 20 days); November 2400 instalment missed.
    const unpaidProjection = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-20",
        evaluation_date: "2026-11-20",
        summary: { start_budget: "10000", spent: "2025", remaining: "7975" },
        pace: monthlyBudgetPace({ budget: "10000" }),
      }),
      scheduleData({
        forecast: {
          months: [{
            month: "2026-11",
            currencies: [],
            items: [forecastItem({
              schedule_id: "mtg-alpha", label: "Synthetic Loan Alpha", amount: "2400",
              expected_date: "2026-11-05", past_due: true,
            })],
          }],
          deduplications: [insuranceDedup],
        },
        schedules: [mortgageSchedule({
          id: "mtg-alpha", label: "Synthetic Loan Alpha", amount: "2400", due_day: 5,
          paid_months: [], auto_paid_months: ["2026-09", "2026-10"],
        })],
        hints: [insuranceHint],
      }),
    );
    expect(unpaidProjection?.scheduledItems.map((item) => ({
      label: item.label, amount: item.amount, overdue: item.overdue,
    }))).toEqual([{ label: "Synthetic Loan Alpha", amount: "2400", overdue: true }]);
    expect(unpaidProjection?.dailyRate).toEqual({ numerator: "2000", denominator: 20 });
    // 2025 spent + (2000 / 20) * 10 remaining days + 2400 overdue mortgage = 5425 = 108500 / 20.
    expect(unpaidProjection?.projectedMonthSpend).toEqual({ numerator: "108500", denominator: 20 });

    // When auto_paid_months includes the period, the schedule is paid and pairs both linked components cleanly.
    const loanHint = recurringHint({
      label: "RATA KREDYTU NR TESTLN1111", amount: "2410", occurrence_count: 3, distinct_months: 3,
      first_date: "2026-09-05", last_date: "2026-11-05", min_gap_days: 30, max_gap_days: 31,
      last_report_date: "2026-11-05", last_evidence_key: loanKey,
    });
    const loanDedup = forecastDeduplication({
      schedule_id: "mtg-alpha",
      schedule_label: "Synthetic Loan Alpha",
      recurring_label: "RATA KREDYTU NR ••••1111",
      amount: "2410",
      currency: "PLN",
      matched_due_date: "2026-11-05",
      last_observed_date: "2026-11-05",
      day_distance: 0,
      match_type: "linked",
      amount_delta: "10",
      matched_evidence_key: loanKey,
      account_stale: false,
    });
    const paidProjection = buildMonthPaceProjection(
      budget({
        cutoff: "2026-11-20",
        evaluation_date: "2026-11-20",
        summary: { start_budget: "10000", spent: "4435", remaining: "5565" },
        pace: monthlyBudgetPace({ budget: "10000" }),
      }),
      scheduleData({
        forecast: { months: [{ month: "2026-11", currencies: [], items: [] }], deduplications: [loanDedup, insuranceDedup] },
        schedules: [mortgageSchedule({
          id: "mtg-alpha", label: "Synthetic Loan Alpha", amount: "2400", due_day: 5,
          paid_months: [], auto_paid_months: ["2026-09", "2026-10", "2026-11"],
        })],
        hints: [loanHint, insuranceHint],
      }),
    );
    expect(paidProjection?.scheduledItems).toEqual([]);
    expect(paidProjection?.dailyRate).toEqual({ numerator: "2000", denominator: 20 });

    // Defence in depth: even when forecast.deduplications is empty, an auto_paid_months schedule with a
    // different bank debit amount (2410 vs 2400) subtracts the bank debit once (including under rent pass-through),
    // matching the dedup-present projection.
    const autoPaidSchedule = mortgageSchedule({
      id: "mtg-alpha", label: "Synthetic Loan Alpha", amount: "2400", due_day: 5,
      paid_months: [], auto_paid_months: ["2026-09", "2026-10", "2026-11"],
    });
    for (const deduplications of [[], [loanDedup]]) {
      const directPace = buildMonthPaceProjection(
        budget({
          cutoff: "2026-11-07",
          evaluation_date: "2026-11-07",
          summary: { start_budget: "15000", spent: "3110", remaining: "11890" },
          pace: monthlyBudgetPace({ budget: "15000" }),
        }),
        scheduleData({
          forecast: { months: [{ month: "2026-11", currencies: [], items: [] }], deduplications },
          schedules: [autoPaidSchedule],
          hints: [loanHint],
        }),
      );
      expect(directPace?.scheduledItems).toEqual([]);
      expect(directPace?.dailyRate).toEqual({ numerator: "700", denominator: 7 });
      // 3110 spent + (700 / 7) * 23 remaining days = 5410 = 37870 / 7.
      expect(directPace?.projectedMonthSpend).toEqual({ numerator: "37870", denominator: 7 });

      const passThroughPace = buildMonthPaceProjection(
        budget({
          cutoff: "2026-11-07",
          evaluation_date: "2026-11-07",
          summary: { start_budget: "15000", spent: "1110", remaining: "13890" },
          pace: monthlyBudgetPace({ budget: "15000" }),
          pass_through: monthlyBudgetPassThrough({
            rent_received: "2000", mortgage_debits: "2410", matched: "2000", uncovered_mortgage: "410",
            mortgage_debit_keys: [loanKey],
          }),
        }),
        scheduleData({
          forecast: { months: [{ month: "2026-11", currencies: [], items: [] }], deduplications },
          schedules: [autoPaidSchedule],
          hints: [loanHint],
        }),
      );
      expect(passThroughPace?.scheduledItems).toEqual([]);
      expect(passThroughPace?.dailyRate).toEqual({ numerator: "700", denominator: 7 });
      // 1110 spent + (700 / 7) * 23 remaining days = 3410 = 23870 / 7.
      expect(passThroughPace?.projectedMonthSpend).toEqual({ numerator: "23870", denominator: 7 });
    }
  });
});
