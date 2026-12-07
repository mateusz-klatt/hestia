import { canonicalAmount, daysBetween, formatScaledBigInt, isScheduledForecastItem, parseScaledInt } from "./model";
import type { AnalyticsForecast, AnalyticsForecastDeduplication, AnalyticsMonthlyBudget, AnalyticsMonthlyBudgetPace,
  AnalyticsMonthlyBudgetRatio, AnalyticsMortgageSchedule, AnalyticsMortgages, AnalyticsRecurring,
  AnalyticsRecurringHint } from "./model";

export interface MonthPaceScheduleData {
  forecast: AnalyticsForecast;
  mortgages: AnalyticsMortgages;
  recurring: AnalyticsRecurring;
}

export interface ScheduledPaceItem {
  label: string;
  amount: string;
  expectedDate: string;
  stepDay: number;
  overdue: boolean;
  estimated: boolean;
  approximate: boolean;
}

export interface MonthPacePoint {
  day: number;
  date: string;
  before: AnalyticsMonthlyBudgetRatio;
  value: AnalyticsMonthlyBudgetRatio;
  items: readonly ScheduledPaceItem[];
}

export interface MonthPaceProjection {
  status: AnalyticsMonthlyBudgetPace["status"];
  dailyRate: AnalyticsMonthlyBudgetRatio | null;
  projectedMonthSpend: AnalyticsMonthlyBudgetRatio | null;
  projectedRemaining: AnalyticsMonthlyBudgetRatio | null;
  exhaustionDay: number | null;
  scheduledItems: readonly ScheduledPaceItem[];
  points: readonly MonthPacePoint[];
}

function isLegacyPaceHint(hint: AnalyticsRecurringHint): boolean {
  return hint.occurrence_count >= 6 && hint.max_gap_days - hint.min_gap_days <= 7;
}

function isLinkedScheduleDeduplication(
  hint: AnalyticsRecurringHint,
  scheduleId: string,
  due: string,
  deduplications: readonly AnalyticsForecastDeduplication[],
  markedPaid: boolean,
): boolean {
  return deduplications.some((dedup) => {
    if (dedup.schedule_id !== scheduleId || dedup.match_type !== "linked"
      || dedup.matched_due_date !== due || dedup.currency !== hint.currency) return false;
    if (!markedPaid && dedup.account_stale) return false;
    const hintKey = hint.last_evidence_key;
    const dedupKey = dedup.matched_evidence_key;
    if (hintKey !== undefined || dedupKey !== undefined) return hintKey !== undefined && hintKey === dedupKey;
    return markedPaid && dedup.recurring_label === hint.label && dedup.last_observed_date === hint.last_date
      && sameAmount(dedup.amount, hint.amount);
  });
}

function sameAmount(left: string, right: string): boolean {
  const a = canonicalAmount(left);
  const b = canonicalAmount(right);
  return a !== null && a === b;
}

function dueDate(schedule: AnalyticsMortgageSchedule, period: string): string | null {
  const year = Number(period.slice(0, 4));
  const month = Number(period.slice(5, 7));
  const lastDay = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const due = `${period}-${String(Math.min(schedule.due_day, lastDay)).padStart(2, "0")}`;
  if (due < schedule.start_date || (schedule.end_date !== null && due > schedule.end_date)) return null;
  return due;
}

interface Edge {
  distance: number;
  due: string;
  hintIndex: number;
  scheduleId: string;
  hintKey: string;
}

function matchEdges(
  edges: Edge[], matchedHints: Set<number>, matchedSchedules: Set<string>, allowMultipleComponents = false,
): Edge[] {
  edges.sort((a, b) => a.distance - b.distance || a.due.localeCompare(b.due)
    || a.hintKey.localeCompare(b.hintKey) || a.scheduleId.localeCompare(b.scheduleId));
  const matches: Edge[] = [];
  for (const edge of edges) {
    if (matchedHints.has(edge.hintIndex) || (!allowMultipleComponents && matchedSchedules.has(edge.scheduleId))) continue;
    matchedHints.add(edge.hintIndex);
    matchedSchedules.add(edge.scheduleId);
    matches.push(edge);
  }
  return matches;
}

function paidScheduledAmounts(budget: AnalyticsMonthlyBudget, data?: MonthPaceScheduleData): {
  mortgageAmounts: string[];
  nonPassThroughMortgageAmounts: string[];
  passThroughDebitAmounts: string[];
  recurringAmounts: string[];
  paidScheduleIds: ReadonlySet<string>;
} {
  if (data === undefined) return {
    mortgageAmounts: [], nonPassThroughMortgageAmounts: [], passThroughDebitAmounts: [],
    recurringAmounts: [], paidScheduleIds: new Set(),
  };
  const period = budget.period;
  const currency = budget.currency;
  const schedules = data.mortgages.schedules
    .map((schedule) => ({
      schedule,
      due: schedule.enabled && schedule.currency === currency ? dueDate(schedule, period) : null,
    }))
    .filter((entry): entry is { schedule: AnalyticsMortgageSchedule; due: string } => entry.due !== null);
  const hints = data.recurring.hints
    .filter((hint) => hint.currency === currency && hint.last_date <= budget.evaluation_date)
    .flatMap((hint) => {
      // Older servers only expose the posting date. Keep the existing fallback for established series.
      const reportDate = hint.last_report_date ?? (isLegacyPaceHint(hint) ? hint.last_date : undefined);
      if (reportDate === undefined) return [];
      const inBudget = reportDate.startsWith(`${period}-`) && reportDate <= budget.cutoff;
      // A linked debit outside the budget can still identify a paid instalment.
      return inBudget || hint.last_report_date !== undefined ? [{ hint, inBudget }] : [];
    });
  const passThroughKeys = budget.pass_through?.mortgage_debit_keys;
  const mortgageDebitKeys = new Set(passThroughKeys);
  const passThroughDebits = new Map<string, string>();
  const paidScheduleIds = new Set(schedules.filter(({ schedule }) =>
    schedule.paid_months.includes(period) || schedule.auto_paid_months?.includes(period) === true)
    .map(({ schedule }) => schedule.id));
  const keyedLinkedEdges: Edge[] = [];
  const linkedEdges: Edge[] = [];
  const categoryEdges: Edge[] = [];
  const heuristicEdges: Edge[] = [];
  hints.forEach(({ hint, inBudget }, hintIndex) => {
    const key = hint.last_evidence_key;
    const categoryDebit = inBudget && key !== undefined && mortgageDebitKeys.has(key);
    if (categoryDebit) passThroughDebits.set(key, hint.amount);
    const legacy = inBudget && isLegacyPaceHint(hint);
    const hintKey = `${hint.label}|${hint.label_source}|${hint.first_date}|${hint.last_date}`;
    for (const { schedule, due } of schedules) {
      const markedPaid = paidScheduleIds.has(schedule.id);
      // From 0.88.0 the server supplies auto_paid_months; never infer paid status from client deduplications.
      if (!markedPaid && schedule.auto_paid_months !== undefined) continue;
      const linked = isLinkedScheduleDeduplication(hint, schedule.id, due, data.forecast.deduplications, markedPaid);
      const sameLegacyAmount = legacy && sameAmount(hint.amount, schedule.amount);
      if (!linked && !sameLegacyAmount) continue;
      const edge = { distance: daysBetween(hint.last_date, due), due, hintIndex, scheduleId: schedule.id, hintKey };
      if (linked) (hint.last_evidence_key === undefined ? linkedEdges : keyedLinkedEdges).push(edge);
      if (sameLegacyAmount && (edge.distance <= 5 || markedPaid)) {
        (categoryDebit ? categoryEdges : heuristicEdges).push(edge);
      }
    }
  });
  const matchedHints = new Set<number>();
  const matchedSchedules = new Set<string>();
  const linkedAmounts = new Map<string, string[]>();
  const nonPassThroughMortgageAmounts: string[] = [];
  // Verified links can cover several separate debits, such as the payment and insurance.
  for (const { scheduleId, hintIndex } of [
    ...matchEdges(keyedLinkedEdges, matchedHints, matchedSchedules, true),
    ...matchEdges(linkedEdges, matchedHints, matchedSchedules),
  ]) {
    const entry = hints[hintIndex];
    const amounts = linkedAmounts.get(scheduleId) ?? [];
    if (entry?.inBudget) {
      const key = entry.hint.last_evidence_key;
      if (passThroughKeys !== undefined && key !== undefined && !mortgageDebitKeys.has(key)) {
        nonPassThroughMortgageAmounts.push(entry.hint.amount);
      } else {
        amounts.push(entry.hint.amount);
      }
    }
    linkedAmounts.set(scheduleId, amounts);
  }
  // Use category membership before relying on amount and date alone. Each group matches nearest first.
  matchEdges(categoryEdges, matchedHints, matchedSchedules);
  matchEdges(heuristicEdges, matchedHints, matchedSchedules);
  for (const scheduleId of matchedSchedules) paidScheduleIds.add(scheduleId);
  return {
    mortgageAmounts: schedules.filter(({ schedule }) => paidScheduleIds.has(schedule.id))
      .flatMap(({ schedule }) => linkedAmounts.get(schedule.id)
        ?? (matchedSchedules.has(schedule.id) || schedule.auto_paid_months?.includes(period) !== true
          ? [schedule.amount]
          : [])),
    nonPassThroughMortgageAmounts,
    passThroughDebitAmounts: [...passThroughDebits.values()],
    // The monthly budget already accounts for these exact debits through rent pass-through.
    recurringAmounts: hints.filter(({ hint, inBudget }, index) => inBudget && !matchedHints.has(index)
      && (hint.last_evidence_key === undefined || !mortgageDebitKeys.has(hint.last_evidence_key)))
      .map(({ hint }) => hint.amount),
    paidScheduleIds,
  };
}

function hasKnownDueDate(source: string, confidence: string): boolean {
  return source === "mortgage" || (source === "recurring" && (confidence === "high" || confidence === "medium"));
}

function scheduledItems(budget: AnalyticsMonthlyBudget, data: MonthPaceScheduleData | undefined,
  paidScheduleIds: ReadonlySet<string>): ScheduledPaceItem[] {
  const month = data?.forecast.months.find((item) => item.month === budget.period);
  const cutoffDay = Number(budget.evaluation_date.slice(8, 10));
  return (month?.items ?? []).filter((item) => item.currency === budget.currency
    && hasKnownDueDate(item.source, item.confidence)
    && !(item.source === "mortgage" && item.schedule_id !== null && paidScheduleIds.has(item.schedule_id)))
    .map((item) => {
      const overdue = item.expected_date < budget.evaluation_date;
      return {
        label: item.label,
        amount: item.amount,
        expectedDate: item.expected_date,
        stepDay: overdue ? cutoffDay : Number(item.expected_date.slice(8, 10)),
        overdue,
        estimated: !isScheduledForecastItem(item),
        approximate: item.source === "recurring" && item.confidence === "medium",
      };
    })
    .sort((a, b) => a.stepDay - b.stepDay || a.expectedDate.localeCompare(b.expectedDate)
      || a.label.localeCompare(b.label) || a.amount.localeCompare(b.amount));
}

function decimalScale(values: readonly string[]): number {
  return values.reduce((scale, value) => Math.max(scale, parseScaledInt(value)?.scale ?? 0), 0);
}

function decimalUnits(value: string, scale: number): bigint {
  const parsed = parseScaledInt(value);
  if (parsed === null) return 0n;
  return (parsed.negative ? -parsed.coeff : parsed.coeff) * (10n ** BigInt(scale - parsed.scale));
}

function sumDecimalUnits(values: readonly string[], scale: number): bigint {
  return values.reduce((total, amount) => total + decimalUnits(amount, scale), 0n);
}

function ratio(units: bigint, scale: number, denominator: number): AnalyticsMonthlyBudgetRatio {
  return { numerator: formatScaledBigInt(units, scale), denominator };
}

function clampBigInt(value: bigint, min: bigint, max: bigint): bigint {
  return value < min ? min : value > max ? max : value;
}

export function buildMonthPaceProjection(
  budget: AnalyticsMonthlyBudget,
  data?: MonthPaceScheduleData,
): MonthPaceProjection | null {
  const { summary, pace } = budget;
  if (summary === null || pace === null || budget.period !== budget.current_month || pace.status === "historical") {
    return null;
  }
  const cutoffDay = Number(budget.evaluation_date.slice(8, 10));
  const daysInMonth = Number(budget.end.slice(8, 10));
  const paid = paidScheduledAmounts(budget, data);
  const scheduled = scheduledItems(budget, data, paid.paidScheduleIds);
  const passThrough = budget.pass_through;
  const scale = decimalScale([
    summary.spent,
    pace.budget,
    ...(passThrough === null ? [] : [passThrough.mortgage_debits, passThrough.uncovered_mortgage]),
    ...paid.mortgageAmounts,
    ...paid.nonPassThroughMortgageAmounts,
    ...paid.passThroughDebitAmounts,
    ...paid.recurringAmounts,
    ...scheduled.map((item) => item.amount),
  ]);
  const spentUnits = decimalUnits(summary.spent, scale);
  const budgetUnits = decimalUnits(pace.budget, scale);
  const paidMortgageUnits = sumDecimalUnits(paid.mortgageAmounts, scale);
  let paidScheduledSubtraction = paidMortgageUnits;
  if (passThrough !== null) {
    // Verified debits may include charges absent from the paid schedules. They provide a lower bound.
    const actualCategoryUnits = sumDecimalUnits(paid.passThroughDebitAmounts, scale);
    const categoryUnits = actualCategoryUnits > paidMortgageUnits ? actualCategoryUnits : paidMortgageUnits;
    const debitsUnits = clampBigInt(decimalUnits(passThrough.mortgage_debits, scale), 0n, categoryUnits);
    const uncoveredUnits = clampBigInt(decimalUnits(passThrough.uncovered_mortgage, scale), 0n, categoryUnits);
    paidScheduledSubtraction = clampBigInt(categoryUnits - debitsUnits + uncoveredUnits, 0n, categoryUnits);
  }
  const paidUnits = paidScheduledSubtraction + sumDecimalUnits(paid.nonPassThroughMortgageAmounts, scale)
    + sumDecimalUnits(paid.recurringAmounts, scale);
  const discretionaryUnits = spentUnits > paidUnits ? spentUnits - paidUnits : 0n;
  const denominator = BigInt(cutoffDay);
  const itemsByDay = new Map<number, ScheduledPaceItem[]>();
  for (const item of scheduled) {
    const items = itemsByDay.get(item.stepDay) ?? [];
    items.push(item);
    itemsByDay.set(item.stepDay, items);
  }

  const points: MonthPacePoint[] = [];
  let scheduledUnits = 0n;
  if (spentUnits > 0n || scheduled.length > 0) {
    for (let day = cutoffDay; day <= daysInMonth; day += 1) {
      const items = itemsByDay.get(day) ?? [];
      const beforeUnits = spentUnits * denominator + discretionaryUnits * BigInt(day - cutoffDay)
        + scheduledUnits * denominator;
      for (const item of items) scheduledUnits += decimalUnits(item.amount, scale);
      const valueUnits = beforeUnits + items.reduce((total, item) => total + decimalUnits(item.amount, scale), 0n)
        * denominator;
      points.push({
        day,
        date: `${budget.period}-${String(day).padStart(2, "0")}`,
        before: ratio(beforeUnits, scale, cutoffDay),
        value: ratio(valueUnits, scale, cutoffDay),
        items,
      });
    }
  }

  const projected = points.at(-1)?.value ?? null;
  const projectedUnits = points.length === 0 ? null : decimalUnits(points.at(-1)?.value.numerator ?? "0", scale);
  const projectedRemaining = projectedUnits === null ? null
    : ratio(budgetUnits * denominator - projectedUnits, scale, cutoffDay);
  const dailyRate = points.length === 0 ? null : ratio(discretionaryUnits, scale, cutoffDay);
  let status: AnalyticsMonthlyBudgetPace["status"];
  let exhaustionDay: number | null = null;
  if (paidUnits === 0n && scheduled.length === 0) {
    status = pace.status;
    exhaustionDay = pace.exhaustion_day;
  } else if (budgetUnits <= 0n) {
    status = "no_budget";
  } else if (spentUnits >= budgetUnits) {
    status = "already_reached";
    exhaustionDay = cutoffDay;
  } else if (points.length === 0) {
    status = "no_positive_pace";
  } else {
    const exhausted = points.find((point) => decimalUnits(point.value.numerator, scale) >= budgetUnits * denominator);
    status = exhausted === undefined ? "within_budget" : "runs_out";
    exhaustionDay = exhausted?.day ?? null;
  }
  return {
    status,
    dailyRate,
    projectedMonthSpend: projected,
    projectedRemaining,
    exhaustionDay,
    scheduledItems: scheduled,
    points,
  };
}
