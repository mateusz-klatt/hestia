import { canonicalAmount, daysBetween, formatScaledBigInt, isScheduledForecastItem, parseScaledInt } from "./model";
import type { AnalyticsForecast, AnalyticsForecastDeduplication, AnalyticsForecastItem, AnalyticsForecastMonth,
  AnalyticsMonthlyBudget, AnalyticsMonthlyBudgetPace, AnalyticsMonthlyBudgetRatio, AnalyticsMortgageSchedule,
  AnalyticsMortgages, AnalyticsRecurring, AnalyticsRecurringHint } from "./model";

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

const BANK_LOAN_INSURANCE_RE = new RegExp(
  "\\b(?:U?BEZP(?:IECZENI[A-Z]*)?|INSURANCE)\\b.{0,24}\\b(?:KREDYT[A-Z]*|POZYCZK[A-Z]*|LOAN)\\b"
  + "|\\b(?:KREDYT[A-Z]*|POZYCZK[A-Z]*|LOAN)\\b.{0,24}\\b(?:U?BEZP(?:IECZENI[A-Z]*)?|INSURANCE)\\b",
);
const OTHER_INSURANCE_RE = /\b(?:U?BEZP(?:IECZENI[A-Z]*)?|INSURANCE|POLIS[A-Z]*|SKLADK[A-Z]*|POLICY)\b/;
const FEE_OR_CHARGE_RE = /\b(?:PROWIZJ[A-Z]*|OPLAT[A-Z]*|ANEKS[A-Z]*|FEES?|CHARGES?)\b/;
const INTEREST_RE = /\b(?:ODSET(?:EK|K[A-Z]*)|INTEREST)\b/;
const INTEREST_ON_PRINCIPAL_RE = new RegExp(
  "\\b(?:ODSET(?:EK|K[A-Z]*)\\s+OD\\s+(?:[A-Z]+\\s+){0,3}KAPITAL[A-Z]*"
  + "|INTEREST\\s+ON\\s+(?:[A-Z]+\\s+){0,4}PRINCIPAL)\\b",
  "g",
);
const NON_PAYMENT_PRINCIPAL_RE = new RegExp(
  "\\b(?:SALDO\\s+KAPITAL[A-Z]*|OUTSTANDING\\s+(?:LOAN\\s+)?PRINCIPAL"
  + "|PRINCIPAL\\s+(?:BALANCE|DEFERRED|WAIVED|SUSPENDED)"
  + "|(?:KAPITAL[A-Z]*|PRINCIPAL)\\s*[:=-]?\\s*0+(?:[.,]0+)?)\\b",
  "g",
);
const PRINCIPAL_RE = /\b(?:KAPITAL[A-Z]*|PRINCIPAL)\b/;
const BANK_INSTALMENT_RE = /\b(?:RATA|SPLATA)\s+(?:KREDYTU|POZYCZKI)\b/;
const EXPLICIT_INSTALMENT_AUDIT_RE = new RegExp(
  "\\b(?:RATA|SPLATA)\\s+(?:KREDYTU|POZYCZKI)\\b"
  + "|\\b(?:MORTGAGE|LOAN)\\s+(?:INSTALMENTS?|INSTALLMENTS?|REPAYMENTS?|PAYMENTS?)\\b",
);
const EXPLICIT_PAID_LOAN_RE = /\b(?:RATA\s+KREDYTU|KREDYT|POZYCZKA|LEASING|MORTGAGE)\b/;
const MAX_UNLINKED_LATE_DAYS = 10;

function normalizeLoanText(value: string): string {
  return value.replace(/Ł/g, "L").replace(/ł/g, "l")
    .normalize("NFKD")
    .replace(/\p{M}/gu, "")
    .toUpperCase();
}

function normalizeLoanChars(value: string): string {
  return normalizeLoanText(value).replace(/[^A-Z0-9]/g, "");
}

function isFeeOrChargeLabel(label: string): boolean {
  return FEE_OR_CHARGE_RE.test(normalizeLoanText(label));
}

function isInterestOnlyLabel(label: string): boolean {
  const normalized = normalizeLoanText(label);
  if (!INTEREST_RE.test(normalized)) return false;
  const stripped = normalized
    .replace(INTEREST_ON_PRINCIPAL_RE, " ")
    .replace(NON_PAYMENT_PRINCIPAL_RE, " ");
  return !PRINCIPAL_RE.test(stripped);
}

function isInsuranceLabel(label: string): boolean {
  const normalized = normalizeLoanText(label);
  if (BANK_LOAN_INSURANCE_RE.test(normalized)) return true;
  if (BANK_INSTALMENT_RE.test(normalized)) return false;
  return OTHER_INSURANCE_RE.test(normalized);
}

function isExplicitInstalmentAuditLabel(label: string): boolean {
  const normalized = normalizeLoanText(label);
  if (FEE_OR_CHARGE_RE.test(normalized) || BANK_LOAN_INSURANCE_RE.test(normalized) || isInterestOnlyLabel(label)) {
    return false;
  }
  return EXPLICIT_INSTALMENT_AUDIT_RE.test(normalized);
}

function meetsGuardedAmountFloor(observedAmounts: readonly string[], scheduleAmount: string): boolean {
  const scale = decimalScale([...observedAmounts, scheduleAmount]);
  const expected = decimalUnits(scheduleAmount, scale);
  if (expected <= 0n) return false;
  const total = observedAmounts.reduce((acc, value) => acc + decimalUnits(value, scale), 0n);
  return total * 2n >= expected;
}

function withinInferredAmount(observedAmounts: readonly string[], scheduleAmount: string): boolean {
  const scale = decimalScale([...observedAmounts, scheduleAmount]);
  const expected = decimalUnits(scheduleAmount, scale);
  if (expected <= 0n) return false;
  const total = observedAmounts.reduce((acc, value) => acc + decimalUnits(value, scale), 0n);
  const diff = total >= expected ? total - expected : expected - total;
  return diff * 10n <= expected;
}

function shortfallAmount(observedAmounts: readonly string[], scheduleAmount: string): string | null {
  const scale = decimalScale([...observedAmounts, scheduleAmount]);
  const expected = decimalUnits(scheduleAmount, scale);
  const total = observedAmounts.reduce((acc, value) => acc + decimalUnits(value, scale), 0n);
  return expected > total ? formatScaledBigInt(expected - total, scale) : null;
}

function isExplicitPaidInstalmentLabel(label: string): boolean {
  const normalized = normalizeLoanText(label);
  if (FEE_OR_CHARGE_RE.test(normalized) || BANK_LOAN_INSURANCE_RE.test(normalized)) return false;
  if (BANK_INSTALMENT_RE.test(normalized)) return true;
  if (OTHER_INSURANCE_RE.test(normalized)) return false;
  return EXPLICIT_PAID_LOAN_RE.test(normalized);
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

function matchingFutureRecurringItems(
  hint: AnalyticsRecurringHint,
  currency: string,
  futureMonths: readonly AnalyticsForecastMonth[],
): AnalyticsForecastItem[] {
  const matched: AnalyticsForecastItem[] = [];
  for (const month of futureMonths) {
    const expected = expectedDateInMonth(hint.last_date, month.month);
    for (const item of month.items) {
      if (item.source === "recurring"
        && item.currency === currency
        && item.expected_date === expected
        && sameAmount(item.amount, hint.amount)
        && labelMatchesForecast(hint.label, item.label)) {
        matched.push(item);
      }
    }
  }
  return matched;
}

function isLoanDedup(dedup: AnalyticsForecastDeduplication): boolean {
  return dedup.match_type === "linked" || dedup.match_type === "inferred";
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
  currency: string,
  futureMonths: readonly AnalyticsForecastMonth[],
): number | null {
  if (hint.label === recurringLabel) return 0;
  if (labelMatchesForecast(hint.label, recurringLabel)) return 1;
  if (hint.label_source === "counterparty_name"
    && matchingFutureRecurringItems(hint, currency, futureMonths).length === 0) {
    return 2;
  }
  return null;
}

function collectDedupEdges(
  dedups: readonly AnalyticsForecastDeduplication[],
  hints: readonly AnalyticsRecurringHint[],
  currency: string,
  futureMonths: readonly AnalyticsForecastMonth[],
): DedupEdge[] {
  const edges: DedupEdge[] = [];
  dedups.forEach((dedup, dedupIndex) => {
    hints.forEach((hint, hintIndex) => {
      if (hint.last_date !== dedup.last_observed_date || !sameAmount(hint.amount, dedup.amount)) return;
      const tier = dedupMatchTier(hint, dedup.recurring_label, currency, futureMonths);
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

interface LoanDedupGroup {
  scheduleId: string;
  amounts: string[];
  allInferred: boolean;
  hasInstalmentLeg: boolean;
  hasExplicitInstalmentLeg: boolean;
  hasInterestOnlyLeg: boolean;
  allObservedInPeriod: boolean;
}

interface GuardedGroupInfo {
  allObservedInPeriod: boolean;
  hasExplicitInstalmentLeg: boolean;
}

function groupLoanDedups(
  dedups: readonly AnalyticsForecastDeduplication[],
  period: string,
): Map<string, LoanDedupGroup> {
  const groups = new Map<string, LoanDedupGroup>();
  for (const dedup of dedups) {
    const key = `${dedup.schedule_id}|${dedup.matched_due_date}`;
    const group = groups.get(key) ?? {
      scheduleId: dedup.schedule_id,
      amounts: [],
      allInferred: true,
      hasInstalmentLeg: false,
      hasExplicitInstalmentLeg: false,
      hasInterestOnlyLeg: false,
      allObservedInPeriod: true,
    };
    group.amounts.push(dedup.amount);
    if (dedup.match_type !== "inferred") group.allInferred = false;
    if (!isInsuranceLabel(dedup.recurring_label)) group.hasInstalmentLeg = true;
    if (isExplicitInstalmentAuditLabel(dedup.recurring_label)) group.hasExplicitInstalmentLeg = true;
    if (isInterestOnlyLabel(dedup.recurring_label)) group.hasInterestOnlyLeg = true;
    if (!dedup.last_observed_date.startsWith(`${period}-`)) group.allObservedInPeriod = false;
    groups.set(key, group);
  }
  return groups;
}

function classifyLoanGroups(
  dedups: readonly AnalyticsForecastDeduplication[],
  scheduleAmounts: ReadonlyMap<string, string>,
  period: string,
): { validGroups: Set<string>; guardedGroups: Map<string, GuardedGroupInfo> } {
  // Validate linked and inferred legs together per (schedule_id, matched_due_date): require at
  // least one non-insurance leg so standalone premiums never displace an instalment, keep
  // linked+inferred pairs within 10% together under pass_through, and route out-of-tolerance
  // non-interest-only groups that meet the 50% amount floor to guarded reconciliation so variable
  // instalments (including combined principal+interest and terse titles) are not double-deducted
  // while small auxiliary or interest-only debits remain separate.
  const validGroups = new Set<string>();
  const guardedGroups = new Map<string, GuardedGroupInfo>();
  for (const [key, group] of groupLoanDedups(dedups, period)) {
    if (!group.hasInstalmentLeg) continue;
    const expected = scheduleAmounts.get(group.scheduleId);
    if (expected === undefined) continue;
    if (group.allInferred || withinInferredAmount(group.amounts, expected)) {
      validGroups.add(key);
    } else if (!group.hasInterestOnlyLeg && meetsGuardedAmountFloor(group.amounts, expected)) {
      guardedGroups.set(key, {
        allObservedInPeriod: group.allObservedInPeriod,
        hasExplicitInstalmentLeg: group.hasExplicitInstalmentLeg,
      });
    }
  }
  return { validGroups, guardedGroups };
}

function routeGuardedDedup(
  dedup: AnalyticsForecastDeduplication,
  info: GuardedGroupInfo,
  inPeriodDue: boolean,
  inPeriodObserved: boolean,
  explicitPaidIds: ReadonlySet<string>,
  dedupCoveredSchedules: Set<string>,
  guardedPeriodDedups: AnalyticsForecastDeduplication[],
): void {
  const isMarkedCurrent = inPeriodDue && explicitPaidIds.has(dedup.schedule_id);
  // Suppress the nominal fallback without a current-month hint only when the audit explicitly
  // identifies an instalment (never for small same-loan auxiliary debits like ANEKS).
  if (isMarkedCurrent && info.hasExplicitInstalmentLeg) dedupCoveredSchedules.add(dedup.schedule_id);
  if (inPeriodObserved && (info.hasExplicitInstalmentLeg || isMarkedCurrent)) {
    guardedPeriodDedups.push(dedup);
  }
}

function partitionLoanDedups(
  loanDedups: readonly AnalyticsForecastDeduplication[],
  validGroups: ReadonlySet<string>,
  guardedGroups: ReadonlyMap<string, GuardedGroupInfo>,
  period: string,
  activeScheduleIds: ReadonlySet<string>,
  explicitPaidIds: ReadonlySet<string>,
): {
  validCoveredSchedules: Set<string>;
  dedupCoveredSchedules: Set<string>;
  validPeriodDedups: AnalyticsForecastDeduplication[];
  guardedPeriodDedups: AnalyticsForecastDeduplication[];
} {
  // Track instalment coverage (matched_due_date in period) separately from spend timing
  // (last_observed_date in period) for both valid and guarded groups so cross-month debits
  // never trigger a phantom nominal fallback or miss pass-through netting.
  const validCoveredSchedules = new Set<string>();
  const dedupCoveredSchedules = new Set<string>();
  const validPeriodDedups: AnalyticsForecastDeduplication[] = [];
  const guardedPeriodDedups: AnalyticsForecastDeduplication[] = [];
  for (const dedup of loanDedups) {
    const key = `${dedup.schedule_id}|${dedup.matched_due_date}`;
    const inPeriodDue = dedup.matched_due_date.startsWith(`${period}-`);
    const inPeriodObserved = dedup.last_observed_date.startsWith(`${period}-`);
    if (validGroups.has(key)) {
      if (inPeriodDue && activeScheduleIds.has(dedup.schedule_id)) {
        validCoveredSchedules.add(dedup.schedule_id);
        dedupCoveredSchedules.add(dedup.schedule_id);
      }
      if (inPeriodObserved) validPeriodDedups.push(dedup);
      continue;
    }
    const guardedInfo = guardedGroups.get(key);
    if (guardedInfo !== undefined) {
      routeGuardedDedup(
        dedup, guardedInfo, inPeriodDue, inPeriodObserved, explicitPaidIds,
        dedupCoveredSchedules, guardedPeriodDedups,
      );
    }
  }
  return { validCoveredSchedules, dedupCoveredSchedules, validPeriodDedups, guardedPeriodDedups };
}

interface GuardedReconciliationContext {
  period: string;
  currency: string;
  scheduleAmounts: ReadonlyMap<string, string>;
  explicitPaidIds: ReadonlySet<string>;
  guardedGroups: ReadonlyMap<string, GuardedGroupInfo>;
  validCoveredSchedules: ReadonlySet<string>;
  dedupCoveredSchedules: Set<string>;
  hints: readonly AnalyticsRecurringHint[];
  matchedHints: Set<number>;
  verifiedMortgageAmounts: string[];
  guardedGapAmounts: string[];
  futureMonths: readonly AnalyticsForecastMonth[];
}

function reconcileGuardedDedups(
  guardedDedups: readonly AnalyticsForecastDeduplication[],
  ctx: GuardedReconciliationContext,
): void {
  const eligible = guardedDedups.filter((dedup) => !ctx.validCoveredSchedules.has(dedup.schedule_id));
  if (eligible.length === 0) return;
  const matchedDedups = new Set<number>();
  const observedByGroup = new Map<string, { scheduleId: string; amounts: string[] }>();
  for (const edge of collectDedupEdges(eligible, ctx.hints, ctx.currency, ctx.futureMonths)) {
    if (matchedDedups.has(edge.dedupIndex) || ctx.matchedHints.has(edge.hintIndex)) continue;
    const dedup = eligible[edge.dedupIndex];
    const hint = ctx.hints[edge.hintIndex];
    if (dedup === undefined || hint === undefined) continue;
    matchedDedups.add(edge.dedupIndex);
    ctx.matchedHints.add(edge.hintIndex);
    ctx.verifiedMortgageAmounts.push(hint.amount);
    const key = `${dedup.schedule_id}|${dedup.matched_due_date}`;
    const info = ctx.guardedGroups.get(key);
    if (!dedup.matched_due_date.startsWith(`${ctx.period}-`) || !ctx.explicitPaidIds.has(dedup.schedule_id)) continue;
    ctx.dedupCoveredSchedules.add(dedup.schedule_id);
    if (info?.allObservedInPeriod !== true) continue;
    const entry = observedByGroup.get(key) ?? { scheduleId: dedup.schedule_id, amounts: [] };
    entry.amounts.push(hint.amount);
    observedByGroup.set(key, entry);
  }
  for (const { scheduleId, amounts } of observedByGroup.values()) {
    const expected = ctx.scheduleAmounts.get(scheduleId);
    const gap = expected === undefined ? null : shortfallAmount(amounts, expected);
    if (gap !== null) ctx.guardedGapAmounts.push(gap);
  }
}

function reconcileForecastDeduplications(
  budget: AnalyticsMonthlyBudget,
  data: MonthPaceScheduleData,
  scheduleAmounts: ReadonlyMap<string, string>,
  activeScheduleIds: ReadonlySet<string>,
  explicitPaidIds: ReadonlySet<string>,
  hints: readonly AnalyticsRecurringHint[],
  futureMonths: readonly AnalyticsForecastMonth[],
): {
  verifiedMortgageAmounts: string[];
  guardedGapAmounts: string[];
  matchedHints: Set<number>;
  dedupCoveredSchedules: Set<string>;
} {
  const { period, currency } = budget;
  // Reconcile loan-specific backend deduplications (linked and inferred) excluding fee/charge
  // rows and insurance-only groups, validating combined linked+inferred legs together per due date.
  const loanDedups = data.forecast.deduplications.filter((dedup) => dedup.currency === currency
    && scheduleAmounts.has(dedup.schedule_id)
    && isLoanDedup(dedup)
    && !isFeeOrChargeLabel(dedup.recurring_label)
    && dedup.last_observed_date <= budget.evaluation_date);
  const { validGroups, guardedGroups } = classifyLoanGroups(loanDedups, scheduleAmounts, period);
  const { validCoveredSchedules, dedupCoveredSchedules, validPeriodDedups, guardedPeriodDedups } = partitionLoanDedups(
    loanDedups, validGroups, guardedGroups, period, activeScheduleIds, explicitPaidIds,
  );
  // Forecast deduplications also match rule-excluded (matching_only) debits that Month Budget
  // never counted in summary.spent, so subtract only debits corroborated by an expense hint in
  // /recurring.
  const matchedHints = new Set<number>();
  const matchedDedups = new Set<number>();
  const verifiedMortgageAmounts: string[] = [];
  const guardedGapAmounts: string[] = [];
  for (const edge of collectDedupEdges(validPeriodDedups, hints, currency, futureMonths)) {
    if (matchedDedups.has(edge.dedupIndex) || matchedHints.has(edge.hintIndex)) continue;
    matchedDedups.add(edge.dedupIndex);
    matchedHints.add(edge.hintIndex);
    const hint = hints[edge.hintIndex];
    if (hint !== undefined) verifiedMortgageAmounts.push(hint.amount);
  }
  reconcileGuardedDedups(guardedPeriodDedups, {
    period, currency, scheduleAmounts, explicitPaidIds, guardedGroups, validCoveredSchedules,
    dedupCoveredSchedules, hints, matchedHints, verifiedMortgageAmounts, guardedGapAmounts, futureMonths,
  });
  return { verifiedMortgageAmounts, guardedGapAmounts, matchedHints, dedupCoveredSchedules };
}

interface PaidIdentityEdge {
  tier: number;
  hintIndex: number;
  scheduleId: string;
}

interface ReferenceAttribution {
  hashes: string[];
  ambiguous: boolean;
}

interface FutureItemMatch {
  key: string;
  hashes: string[];
}

function futureMatchesInFirstMonth(
  hint: AnalyticsRecurringHint,
  currency: string,
  futureMonths: readonly AnalyticsForecastMonth[],
): FutureItemMatch[] {
  for (let monthIndex = 0; monthIndex < futureMonths.length; monthIndex += 1) {
    const month = futureMonths[monthIndex];
    if (month === undefined) continue;
    const expected = expectedDateInMonth(hint.last_date, month.month);
    const matches: FutureItemMatch[] = [];
    month.items.forEach((item, itemIndex) => {
      if (item.source === "recurring"
        && item.currency === currency
        && item.expected_date === expected
        && sameAmount(item.amount, hint.amount)
        && labelMatchesForecast(hint.label, item.label)) {
        matches.push({
          key: `${String(monthIndex)}:${String(itemIndex)}`,
          hashes: item.match_references?.map((ref) => ref.hash) ?? [],
        });
      }
    });
    if (matches.length > 0) return matches;
  }
  return [];
}

function buildReferenceAttributions(
  hints: readonly AnalyticsRecurringHint[],
  matchedHints: ReadonlySet<number>,
  currency: string,
  futureMonths: readonly AnalyticsForecastMonth[],
): Map<number, ReferenceAttribution> {
  const matchesByHint = new Map<number, FutureItemMatch[]>();
  const claimsByItem = new Map<string, number>();
  hints.forEach((hint, hintIndex) => {
    if (matchedHints.has(hintIndex)) return;
    const matches = futureMatchesInFirstMonth(hint, currency, futureMonths);
    matchesByHint.set(hintIndex, matches);
    for (const match of matches) {
      claimsByItem.set(match.key, (claimsByItem.get(match.key) ?? 0) + 1);
    }
  });
  const attributions = new Map<number, ReferenceAttribution>();
  for (const [hintIndex, matches] of matchesByHint) {
    if (matches.length === 0) {
      attributions.set(hintIndex, { hashes: [], ambiguous: false });
      continue;
    }
    const sole = matches[0];
    if (matches.length > 1 || sole === undefined || (claimsByItem.get(sole.key) ?? 0) > 1) {
      attributions.set(hintIndex, { hashes: [], ambiguous: true });
    } else {
      attributions.set(hintIndex, { hashes: sole.hashes, ambiguous: false });
    }
  }
  return attributions;
}

function explicitPaidIdentityTier(
  schedule: AnalyticsMortgageSchedule,
  due: string,
  hint: AnalyticsRecurringHint,
  attribution: ReferenceAttribution,
  otherScheduleHashes: ReadonlySet<string>,
): number | null {
  const refs = schedule.match_references ?? [];
  if (refs.length > 0) {
    if (attribution.ambiguous || attribution.hashes.length === 0 || isFeeOrChargeLabel(hint.label)) return null;
    const refHashes = new Set(refs.map((ref) => ref.hash));
    return attribution.hashes.some((hash) => refHashes.has(hash)) ? 0 : null;
  }
  if (attribution.ambiguous || attribution.hashes.some((hash) => otherScheduleHashes.has(hash))) return null;
  if (!sameAmount(hint.amount, schedule.amount)) return null;
  if (normalizeLoanText(hint.label).trim() === normalizeLoanText(schedule.label).trim()) return 1;
  if (isExplicitPaidInstalmentLabel(hint.label) && daysBetween(hint.last_date, due) <= MAX_UNLINKED_LATE_DAYS) {
    return 2;
  }
  return null;
}

interface PairedScheduleAmounts {
  verified: string[];
  gap: string | null;
}

interface PairingContext {
  explicitPaidIds: ReadonlySet<string>;
  scheduleAmounts: ReadonlyMap<string, string>;
  claimedHints: Set<number>;
  matchedHints: Set<number>;
  pairedSchedules: Set<string>;
  pairedResults: Map<string, PairedScheduleAmounts>;
  hints: readonly AnalyticsRecurringHint[];
}

function blockCrossClaimedHashEdges(edges: readonly PaidIdentityEdge[], ctx: PairingContext): void {
  const hintClaims = new Map<number, Set<string>>();
  for (const edge of edges) {
    const schedules = hintClaims.get(edge.hintIndex) ?? new Set<string>();
    schedules.add(edge.scheduleId);
    hintClaims.set(edge.hintIndex, schedules);
  }
  for (const [hintIndex, schedules] of hintClaims) {
    if (schedules.size <= 1) continue;
    // Block cross-claimed hints and all competing schedules from falling through to weaker tiers.
    ctx.claimedHints.add(hintIndex);
    for (const scheduleId of schedules) ctx.pairedSchedules.add(scheduleId);
  }
}

function applyScheduleHashGroup(
  scheduleId: string,
  scheduleEdges: readonly PaidIdentityEdge[],
  ctx: PairingContext,
): void {
  const expected = ctx.scheduleAmounts.get(scheduleId);
  const hasInstalmentLeg = scheduleEdges.some((edge) => {
    const label = ctx.hints[edge.hintIndex]?.label;
    return label !== undefined && !isInsuranceLabel(label);
  });
  if (expected === undefined || !hasInstalmentLeg) return;
  const amounts = scheduleEdges.map((edge) => ctx.hints[edge.hintIndex]?.amount ?? "0");
  const inRange = withinInferredAmount(amounts, expected);
  const isExplicitPaid = ctx.explicitPaidIds.has(scheduleId);
  const hasInterestOnlyLeg = scheduleEdges.some((edge) => {
    const label = ctx.hints[edge.hintIndex]?.label;
    return label !== undefined && isInterestOnlyLabel(label);
  });
  // Keep out-of-tolerance interest-only and sub-50% auxiliary debits separate, while reconciling
  // variable full-hash instalments (including principal+interest and terse titles) via the guarded
  // path so observed + nominal are never both subtracted.
  if (!inRange && (!isExplicitPaid || hasInterestOnlyLeg || !meetsGuardedAmountFloor(amounts, expected))) return;
  ctx.pairedSchedules.add(scheduleId);
  for (const edge of scheduleEdges) {
    ctx.claimedHints.add(edge.hintIndex);
    if (isExplicitPaid) ctx.matchedHints.add(edge.hintIndex);
  }
  if (isExplicitPaid) {
    ctx.pairedResults.set(scheduleId, {
      verified: amounts,
      gap: inRange ? null : shortfallAmount(amounts, expected),
    });
  }
}

function applyHashTierEdges(edges: readonly PaidIdentityEdge[], ctx: PairingContext): void {
  blockCrossClaimedHashEdges(edges, ctx);
  const bySchedule = new Map<string, PaidIdentityEdge[]>();
  for (const edge of edges) {
    if (ctx.claimedHints.has(edge.hintIndex)) continue;
    const list = bySchedule.get(edge.scheduleId) ?? [];
    list.push(edge);
    bySchedule.set(edge.scheduleId, list);
  }
  for (const [scheduleId, scheduleEdges] of bySchedule) {
    applyScheduleHashGroup(scheduleId, scheduleEdges, ctx);
  }
}

function applyUniqueTierEdges(edges: readonly PaidIdentityEdge[], ctx: PairingContext): void {
  const available = edges.filter((edge) => !ctx.claimedHints.has(edge.hintIndex) && !ctx.pairedSchedules.has(edge.scheduleId));
  const byHint = new Map<number, number>();
  const bySchedule = new Map<string, number>();
  for (const edge of available) {
    byHint.set(edge.hintIndex, (byHint.get(edge.hintIndex) ?? 0) + 1);
    bySchedule.set(edge.scheduleId, (bySchedule.get(edge.scheduleId) ?? 0) + 1);
  }
  for (const edge of available) {
    // An ambiguous stronger match blocks both the hint and competing schedules from weaker tiers.
    ctx.claimedHints.add(edge.hintIndex);
    ctx.pairedSchedules.add(edge.scheduleId);
    if (byHint.get(edge.hintIndex) !== 1 || bySchedule.get(edge.scheduleId) !== 1) continue;
    if (!ctx.explicitPaidIds.has(edge.scheduleId)) continue;
    ctx.matchedHints.add(edge.hintIndex);
    const hint = ctx.hints[edge.hintIndex];
    if (hint !== undefined) ctx.pairedResults.set(edge.scheduleId, { verified: [hint.amount], gap: null });
  }
}

function pairExplicitPaidSchedules(
  candidateSchedules: readonly { schedule: AnalyticsMortgageSchedule; due: string }[],
  explicitPaidIds: ReadonlySet<string>,
  allEnabledSchedules: readonly AnalyticsMortgageSchedule[],
  scheduleAmounts: ReadonlyMap<string, string>,
  hints: readonly AnalyticsRecurringHint[],
  matchedHints: Set<number>,
  currency: string,
  futureMonths: readonly AnalyticsForecastMonth[],
): Map<string, PairedScheduleAmounts> {
  if (explicitPaidIds.size === 0) return new Map();
  const otherScheduleHashes = new Set(
    allEnabledSchedules.flatMap((schedule) => schedule.match_references?.map((ref) => ref.hash) ?? []),
  );
  const attributions = buildReferenceAttributions(hints, matchedHints, currency, futureMonths);
  const byTier: [PaidIdentityEdge[], PaidIdentityEdge[], PaidIdentityEdge[]] = [[], [], []];
  hints.forEach((hint, hintIndex) => {
    if (matchedHints.has(hintIndex)) return;
    const attribution = attributions.get(hintIndex) ?? { hashes: [], ambiguous: false };
    for (const { schedule, due } of candidateSchedules) {
      const tier = explicitPaidIdentityTier(schedule, due, hint, attribution, otherScheduleHashes);
      if (tier !== null) byTier[tier]?.push({ tier, hintIndex, scheduleId: schedule.id });
    }
  });
  const ctx: PairingContext = {
    explicitPaidIds,
    scheduleAmounts,
    claimedHints: new Set(matchedHints),
    matchedHints,
    pairedSchedules: new Set<string>(),
    pairedResults: new Map<string, PairedScheduleAmounts>(),
    hints,
  };
  applyHashTierEdges(byTier[0], ctx);
  applyUniqueTierEdges(byTier[1], ctx);
  applyUniqueTierEdges(byTier[2], ctx);
  return ctx.pairedResults;
}

function activePeriodSchedules(
  mortgages: AnalyticsMortgages,
  currency: string,
  period: string,
): {
  enabledSchedules: AnalyticsMortgageSchedule[];
  scheduleAmounts: Map<string, string>;
  schedules: Array<{ schedule: AnalyticsMortgageSchedule; due: string }>;
  activeScheduleIds: Set<string>;
} {
  const enabledSchedules: AnalyticsMortgageSchedule[] = [];
  const scheduleAmounts = new Map<string, string>();
  const schedules: Array<{ schedule: AnalyticsMortgageSchedule; due: string }> = [];
  const activeScheduleIds = new Set<string>();
  for (const schedule of mortgages.schedules) {
    if (!schedule.enabled || schedule.currency !== currency) continue;
    enabledSchedules.push(schedule);
    scheduleAmounts.set(schedule.id, schedule.amount);
    const due = dueDate(schedule, period);
    if (due !== null) {
      schedules.push({ schedule, due });
      activeScheduleIds.add(schedule.id);
    }
  }
  return { enabledSchedules, scheduleAmounts, schedules, activeScheduleIds };
}

interface PaidScheduledSummary {
  verifiedMortgageAmounts: string[];
  nominalMortgageAmounts: string[];
  guardedGapAmounts: string[];
  recurringAmounts: string[];
  paidScheduleIds: ReadonlySet<string>;
}

function paidScheduledAmounts(budget: AnalyticsMonthlyBudget, data?: MonthPaceScheduleData): PaidScheduledSummary {
  if (data === undefined) {
    return {
      verifiedMortgageAmounts: [],
      nominalMortgageAmounts: [],
      guardedGapAmounts: [],
      recurringAmounts: [],
      paidScheduleIds: new Set(),
    };
  }
  const { period, currency } = budget;
  const { enabledSchedules, scheduleAmounts, schedules, activeScheduleIds } = activePeriodSchedules(
    data.mortgages, currency, period,
  );
  const hints = data.recurring.hints.filter((hint) => hint.currency === currency
    && hint.last_date.startsWith(`${period}-`)
    && hint.last_date <= budget.evaluation_date);
  const futureMonths = data.forecast.months.filter((month) => month.month > period);

  // Payment status is governed strictly by schedule.paid_months (matching forecast.py), so
  // unmarked mortgages are never silently suppressed by heuristics on bank titles.
  const paidScheduleIds = new Set(
    schedules.filter(({ schedule }) => schedule.paid_months.includes(period)).map(({ schedule }) => schedule.id),
  );

  // Pass 1: reconcile loan-specific backend mortgage deduplications against verified expense hints.
  const {
    verifiedMortgageAmounts, guardedGapAmounts, matchedHints, dedupCoveredSchedules,
  } = reconcileForecastDeduplications(
    budget, data, scheduleAmounts, activeScheduleIds, paidScheduleIds, hints, futureMonths,
  );

  const candidateSchedules = schedules.filter((entry) => !dedupCoveredSchedules.has(entry.schedule.id));
  const explicitPaidSchedules = candidateSchedules.filter((entry) => paidScheduleIds.has(entry.schedule.id));
  const explicitPaidIds = new Set(explicitPaidSchedules.map(({ schedule }) => schedule.id));

  // Pass 2: pair explicit paid_months schedules by unambiguous debit/loan identity across ALL
  // active schedules (marked and unmarked) so a late debit for a competing unmarked mortgage
  // cannot be merged into an explicitly marked schedule.
  const pairedResults = pairExplicitPaidSchedules(
    candidateSchedules, explicitPaidIds, enabledSchedules, scheduleAmounts, hints, matchedHints, currency, futureMonths,
  );
  const nominalMortgageAmounts: string[] = [];
  for (const { schedule } of explicitPaidSchedules) {
    const matched = pairedResults.get(schedule.id);
    if (matched === undefined) {
      nominalMortgageAmounts.push(schedule.amount);
    } else {
      verifiedMortgageAmounts.push(...matched.verified);
      if (matched.gap !== null) guardedGapAmounts.push(matched.gap);
    }
  }
  return {
    verifiedMortgageAmounts,
    nominalMortgageAmounts,
    guardedGapAmounts,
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

function sumDecimalUnits(values: readonly string[], scale: number): bigint {
  return values.reduce((total, amount) => total + decimalUnits(amount, scale), 0n);
}

function computePaidScheduledSubtraction(
  paid: PaidScheduledSummary,
  passThrough: AnalyticsMonthlyBudget["pass_through"],
  scale: number,
): bigint {
  const verifiedUnits = sumDecimalUnits(paid.verifiedMortgageAmounts, scale);
  const nominalUnits = sumDecimalUnits(paid.nominalMortgageAmounts, scale);
  const guardedGapUnits = sumDecimalUnits(paid.guardedGapAmounts, scale);
  const baseUnits = verifiedUnits + nominalUnits;
  if (passThrough === null) return baseUnits + guardedGapUnits;
  const rawDebits = decimalUnits(passThrough.mortgage_debits, scale);
  const rawUncovered = decimalUnits(passThrough.uncovered_mortgage, scale);
  if (rawDebits <= 0n && rawUncovered <= 0n) return baseUnits + guardedGapUnits;
  // Net pass-through strictly against verified debits and pure nominal fallbacks — never use
  // aggregate category-wide debits to substantiate a schedule-specific guarded shortfall gap.
  const debitsUnits = clampBigInt(rawDebits, 0n, baseUnits);
  const uncoveredUnits = clampBigInt(rawUncovered, 0n, baseUnits);
  return clampBigInt(baseUnits - debitsUnits + uncoveredUnits, 0n, baseUnits);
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
    ...paid.verifiedMortgageAmounts,
    ...paid.nominalMortgageAmounts,
    ...paid.guardedGapAmounts,
    ...paid.recurringAmounts,
    ...scheduled.map((item) => item.amount),
  ]);
  const spentUnits = decimalUnits(summary.spent, scale);
  const budgetUnits = decimalUnits(pace.budget, scale);
  const paidScheduledSubtraction = computePaidScheduledSubtraction(paid, passThrough, scale);
  const paidRecurringUnits = sumDecimalUnits(paid.recurringAmounts, scale);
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
