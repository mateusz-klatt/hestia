import { canonicalAmount, daysBetween, formatScaledBigInt, isScheduledForecastItem, parseScaledInt } from "./model";
import type { AnalyticsForecast, AnalyticsForecastMonth, AnalyticsMonthlyBudget, AnalyticsMonthlyBudgetPace,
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

function highConfidence(hint: AnalyticsRecurringHint): boolean {
  return hint.occurrence_count >= 3
    && hint.distinct_months >= 3
    && hint.max_gap_days - hint.min_gap_days <= 7;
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

function matchEdges(edges: Edge[], matchedHints: Set<number>, matchedSchedules: Set<string>): void {
  edges.sort((a, b) => a.distance - b.distance || a.due.localeCompare(b.due)
    || a.hintKey.localeCompare(b.hintKey) || a.scheduleId.localeCompare(b.scheduleId));
  for (const edge of edges) {
    if (matchedHints.has(edge.hintIndex) || matchedSchedules.has(edge.scheduleId)) continue;
    matchedHints.add(edge.hintIndex);
    matchedSchedules.add(edge.scheduleId);
  }
}

function normalizeLoanChars(value: string): string {
  return value.replace(/Ł/g, "L").replace(/ł/g, "l")
    .normalize("NFKD")
    .replace(/\p{M}/gu, "")
    .toUpperCase()
    .replace(/[^A-Z0-9]/g, "");
}

function gapMatchesTail(gap: string, tail: string | null): boolean {
  if (tail === null) return true;
  const normalized = normalizeLoanChars(gap);
  return normalized.length > tail.length && normalized.endsWith(tail.toUpperCase());
}

function findMaskedSegment(
  foldedHint: string,
  hintLabel: string,
  cursor: number,
  literal: string,
  prevTail: string | null,
): number {
  if (literal.length === 0) return prevTail === null ? cursor : -1;
  let searchFrom = cursor;
  while (searchFrom <= foldedHint.length) {
    const idx = foldedHint.indexOf(literal, searchFrom);
    if (idx === -1) return -1;
    if (gapMatchesTail(hintLabel.slice(cursor, idx), prevTail)) return idx;
    searchFrom = idx + 1;
  }
  return -1;
}

interface MaskedPart {
  literal: string;
  tail: string | null;
}

function parseMaskedPattern(pattern: string): { parts: MaskedPart[]; trailing: string } {
  const parts: MaskedPart[] = [];
  let lastIndex = 0;
  for (const match of pattern.matchAll(/•{2,}([A-Za-z0-9]{4})?/g)) {
    parts.push({ literal: pattern.slice(lastIndex, match.index), tail: match[1] ?? null });
    lastIndex = match.index + match[0].length;
  }
  return { parts, trailing: pattern.slice(lastIndex).toUpperCase() };
}

function matchMaskedTrailing(
  foldedHint: string,
  hintLabel: string,
  cursor: number,
  trailing: string,
  lastTail: string | null,
  truncated: boolean,
): boolean {
  if (truncated) {
    if (trailing.length === 0) {
      return lastTail === null || normalizeLoanChars(hintLabel.slice(cursor)).includes(lastTail.toUpperCase());
    }
    return findMaskedSegment(foldedHint, hintLabel, cursor, trailing, lastTail) !== -1;
  }
  if (trailing.length === 0) return gapMatchesTail(hintLabel.slice(cursor), lastTail);
  if (!foldedHint.endsWith(trailing) || foldedHint.length - trailing.length < cursor) return false;
  return gapMatchesTail(hintLabel.slice(cursor, foldedHint.length - trailing.length), lastTail);
}

function labelMatchesForecast(hintLabel: string, forecastLabel: string): boolean {
  if (hintLabel === forecastLabel) return true;
  const truncated = forecastLabel.endsWith("…");
  if (!truncated && !forecastLabel.includes("••")) return false;
  const pattern = truncated ? forecastLabel.slice(0, -1) : forecastLabel;
  const { parts, trailing } = parseMaskedPattern(pattern);
  const foldedHint = hintLabel.toUpperCase();
  const first = parts[0];
  if (first === undefined) return foldedHint.startsWith(trailing);
  if (!foldedHint.startsWith(first.literal.toUpperCase())) return false;
  let cursor = first.literal.length;
  for (let i = 1; i < parts.length; i += 1) {
    const part = parts[i];
    const prevTail = parts[i - 1]?.tail ?? null;
    if (part === undefined) continue;
    const literal = part.literal.toUpperCase();
    const idx = findMaskedSegment(foldedHint, hintLabel, cursor, literal, prevTail);
    if (idx === -1) return false;
    cursor = idx + literal.length;
  }
  return matchMaskedTrailing(foldedHint, hintLabel, cursor, trailing, parts.at(-1)?.tail ?? null, truncated);
}

function expectedDateInMonth(hintLastDate: string, month: string): string {
  const year = Number(month.slice(0, 4));
  const monthNumber = Number(month.slice(5, 7));
  const lastDay = new Date(Date.UTC(year, monthNumber, 0)).getUTCDate();
  const hintDay = Number(hintLastDate.slice(8, 10));
  return `${month}-${String(Math.min(hintDay, lastDay)).padStart(2, "0")}`;
}

function isProjectedRecurring(
  hint: AnalyticsRecurringHint,
  currency: string,
  futureMonths: readonly AnalyticsForecastMonth[],
): boolean {
  return futureMonths.some((month) => {
    const expected = expectedDateInMonth(hint.last_date, month.month);
    return month.items.some((item) => item.source === "recurring"
      && item.currency === currency
      && item.expected_date === expected
      && sameAmount(item.amount, hint.amount)
      && labelMatchesForecast(hint.label, item.label));
  });
}

interface DedupEdge {
  tier: number;
  dedupIndex: number;
  hintIndex: number;
  hintKey: string;
}

function dedupMatchTier(
  hint: AnalyticsRecurringHint,
  recurringLabel: string,
  allowCounterpartyFallback: boolean,
  currency: string,
  futureMonths: readonly AnalyticsForecastMonth[],
): number | null {
  if (hint.label === recurringLabel) return 0;
  if (labelMatchesForecast(hint.label, recurringLabel)) return 1;
  if (allowCounterpartyFallback
    && hint.label_source === "counterparty_name"
    && !isProjectedRecurring(hint, currency, futureMonths)) {
    return 2;
  }
  return null;
}

function collectDedupEdges(
  dedups: AnalyticsForecast["deduplications"],
  period: string,
  hints: readonly AnalyticsRecurringHint[],
  currency: string,
  futureMonths: readonly AnalyticsForecastMonth[],
): DedupEdge[] {
  const edges: DedupEdge[] = [];
  dedups.forEach((dedup, dedupIndex) => {
    if (!dedup.last_observed_date.startsWith(`${period}-`)) return;
    const allowCounterpartyFallback = dedup.match_type === "inferred" || dedup.match_type === "linked";
    hints.forEach((hint, hintIndex) => {
      if (hint.last_date !== dedup.last_observed_date || !sameAmount(hint.amount, dedup.amount)) return;
      const tier = dedupMatchTier(hint, dedup.recurring_label, allowCounterpartyFallback, currency, futureMonths);
      if (tier !== null) {
        edges.push({
          tier, dedupIndex, hintIndex,
          hintKey: `${hint.label}|${hint.label_source}|${hint.first_date}|${hint.last_date}`,
        });
      }
    });
  });
  edges.sort((a, b) => a.tier - b.tier || a.dedupIndex - b.dedupIndex
    || a.hintKey.localeCompare(b.hintKey) || a.hintIndex - b.hintIndex);
  return edges;
}

function reconcileForecastDeduplications(
  budget: AnalyticsMonthlyBudget,
  data: MonthPaceScheduleData,
  enabledScheduleIds: ReadonlySet<string>,
  activeScheduleIds: ReadonlySet<string>,
  hints: readonly AnalyticsRecurringHint[],
): {
  mortgageAmounts: string[];
  matchedHints: Set<number>;
  paidScheduleIds: Set<string>;
  dedupCoveredSchedules: Set<string>;
} {
  const { period, currency } = budget;
  const futureMonths = data.forecast.months.filter((month) => month.month > period);
  const dedups = data.forecast.deduplications.filter((dedup) => dedup.currency === currency
    && enabledScheduleIds.has(dedup.schedule_id)
    && dedup.last_observed_date <= budget.evaluation_date);
  const paidScheduleIds = new Set<string>();
  const dedupCoveredSchedules = new Set<string>();
  for (const dedup of dedups) {
    if (dedup.matched_due_date.startsWith(`${period}-`) && activeScheduleIds.has(dedup.schedule_id)) {
      paidScheduleIds.add(dedup.schedule_id);
      dedupCoveredSchedules.add(dedup.schedule_id);
    }
  }
  const matchedHints = new Set<number>();
  const matchedDedups = new Set<number>();
  const mortgageAmounts: string[] = [];
  for (const edge of collectDedupEdges(dedups, period, hints, currency, futureMonths)) {
    if (matchedDedups.has(edge.dedupIndex) || matchedHints.has(edge.hintIndex)) continue;
    matchedDedups.add(edge.dedupIndex);
    matchedHints.add(edge.hintIndex);
    const hint = hints[edge.hintIndex];
    if (hint !== undefined) mortgageAmounts.push(hint.amount);
  }
  return { mortgageAmounts, matchedHints, paidScheduleIds, dedupCoveredSchedules };
}

function pairLatePaidSchedules(
  explicitPaidSchedules: readonly { schedule: AnalyticsMortgageSchedule; due: string }[],
  hints: readonly AnalyticsRecurringHint[],
  matchedHints: Set<number>,
): void {
  const latePaidEdges: Edge[] = [];
  hints.forEach((hint, hintIndex) => {
    if (matchedHints.has(hintIndex) || !highConfidence(hint)) return;
    for (const { schedule, due } of explicitPaidSchedules) {
      if (!sameAmount(hint.amount, schedule.amount)) continue;
      latePaidEdges.push({
        distance: daysBetween(hint.last_date, due), due, hintIndex, scheduleId: schedule.id,
        hintKey: `${hint.label}|${hint.label_source}|${hint.first_date}|${hint.last_date}`,
      });
    }
  });
  matchEdges(latePaidEdges, matchedHints, new Set<string>());
}

function paidScheduledAmounts(budget: AnalyticsMonthlyBudget, data?: MonthPaceScheduleData): {
  mortgageAmounts: string[];
  recurringAmounts: string[];
  paidScheduleIds: ReadonlySet<string>;
} {
  if (data === undefined) return { mortgageAmounts: [], recurringAmounts: [], paidScheduleIds: new Set() };
  const period = budget.period;
  const currency = budget.currency;
  const enabledScheduleIds = new Set(
    data.mortgages.schedules
      .filter((schedule) => schedule.enabled && schedule.currency === currency)
      .map((schedule) => schedule.id),
  );
  const schedules = data.mortgages.schedules
    .map((schedule) => ({
      schedule,
      due: schedule.enabled && schedule.currency === currency ? dueDate(schedule, period) : null,
    }))
    .filter((entry): entry is { schedule: AnalyticsMortgageSchedule; due: string } => entry.due !== null);
  const activeScheduleIds = new Set(schedules.map(({ schedule }) => schedule.id));
  const hints = data.recurring.hints.filter((hint) => hint.currency === currency
    && hint.last_date.startsWith(`${period}-`)
    && hint.last_date <= budget.evaluation_date);

  // Pass 1: reconcile authoritative backend mortgage deduplications against observed period hints.
  const { mortgageAmounts, matchedHints, paidScheduleIds, dedupCoveredSchedules } = reconcileForecastDeduplications(
    budget, data, enabledScheduleIds, activeScheduleIds, hints,
  );

  // Explicit paid_months schedules not already accounted for by forecast deduplications.
  const explicitPaidSchedules: Array<{ schedule: AnalyticsMortgageSchedule; due: string }> = [];
  for (const entry of schedules) {
    if (!entry.schedule.paid_months.includes(period)) continue;
    paidScheduleIds.add(entry.schedule.id);
    if (!dedupCoveredSchedules.has(entry.schedule.id)) {
      explicitPaidSchedules.push(entry);
      mortgageAmounts.push(entry.schedule.amount);
    }
  }

  // Pass 2: a mortgage explicitly marked paid in paid_months without a forecast deduplication
  // (e.g. booked > 5 days from due_day) pairs 1:1 with a same-amount high-confidence hint so it is
  // not subtracted twice, without absorbing unrelated medium-confidence recurring debits.
  pairLatePaidSchedules(explicitPaidSchedules, hints, matchedHints);
  return {
    mortgageAmounts,
    recurringAmounts: hints.filter((_, index) => !matchedHints.has(index)).map((hint) => hint.amount),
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
    ...paid.recurringAmounts,
    ...scheduled.map((item) => item.amount),
  ]);
  const spentUnits = decimalUnits(summary.spent, scale);
  const budgetUnits = decimalUnits(pace.budget, scale);
  const paidMortgageUnits = paid.mortgageAmounts.reduce((total, amount) => total + decimalUnits(amount, scale), 0n);
  let paidScheduledSubtraction = paidMortgageUnits;
  if (passThrough !== null) {
    // mortgage_debits stands in for the pass-through schedule's share; uncovered_mortgage is the part in spent.
    const debitsUnits = clampBigInt(decimalUnits(passThrough.mortgage_debits, scale), 0n, paidMortgageUnits);
    const uncoveredUnits = clampBigInt(decimalUnits(passThrough.uncovered_mortgage, scale), 0n, paidMortgageUnits);
    paidScheduledSubtraction = clampBigInt(paidMortgageUnits - debitsUnits + uncoveredUnits, 0n, paidMortgageUnits);
  }
  const paidRecurringUnits = paid.recurringAmounts.reduce((total, amount) => total + decimalUnits(amount, scale), 0n);
  const paidUnits = paidScheduledSubtraction + paidRecurringUnits;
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
