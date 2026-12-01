import { canonicalAmount, daysBetween, formatScaledBigInt, isScheduledForecastItem, parseScaledInt } from "./model";
import type { AnalyticsForecast, AnalyticsForecastDeduplication, AnalyticsForecastItem, AnalyticsForecastMonth,
  AnalyticsMonthlyBudget, AnalyticsMonthlyBudgetPace, AnalyticsMonthlyBudgetRatio, AnalyticsMortgageSchedule,
  AnalyticsMortgages, AnalyticsRecurring, AnalyticsRecurringHint, MortgageMatchReference } from "./model";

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
const INSURANCE_OR_FEE_RE = new RegExp(
  "\\b(?:U?BEZP(?:IECZENI[A-Z]*)?|INSURANCE|POLIS[A-Z]*|SKLADK[A-Z]*|POLICY"
  + "|PROWIZJ\\w*|OPLAT\\w*|FEE|CHARGE)\\b",
);
const INTEREST_RE = /\b(?:ODSET(?:K\w*|EK)|INTEREST)\b/;
const PRINCIPAL_RE = /\b(?:KAPITAL\w*|PRINCIPAL)\b/;
const INTEREST_ONLY_RE = new RegExp(
  "\\b(?:RAT[AY]\\s+ODSETKOW\\w*|SPLAT[AY]\\s+ODSETEK|INTEREST[\\s-]+ONLY|KARENCJ\\w*"
  + "|(?:NO|WITHOUT|ZERO|BEZ|ODROCZ\\w*|ZAWIESZ\\w*|WSTRZYM\\w*)\\s+(?:KAPITAL\\w*|PRINCIPAL)\\b"
  + "|(?:KAPITAL\\w*|PRINCIPAL)\\s*[:=]?\\s*(?:0+(?:[.,]0+)?(?![0-9]|[.,][0-9])"
  + "|(?:ZERO|DEFERRED|HOLIDAY|WAIVED|SUSPENDED|GRACE|ODROCZ\\w*|ZAWIESZ\\w*|WSTRZYM\\w*)\\b))",
);
const NON_PAYMENT_PRINCIPAL_RE = new RegExp(
  "\\b(?:ODSET(?:K\\w*|EK)(?:\\s+\\w+){0,2}\\s+(?:OD|ZA)\\s+(?:\\w+\\s+){0,2}KAPITAL\\w*"
  + "|INTEREST(?:\\s+\\w+){0,2}\\s+(?:ON|OF|FROM)\\s+(?:\\w+\\s+){0,2}PRINCIPAL"
  + "|(?:SALDO|STAN|POZOSTAL\\w*)\\s+KAPITAL\\w*"
  + "|(?:REMAINING|OUTSTANDING)\\s+PRINCIPAL|PRINCIPAL\\s+BALANCE)\\b",
  "g",
);
const INSTALMENT_REPAYMENT_RE = new RegExp(
  "\\b(?:(?:RATA|RATY|SPLATA|SPLATY)\\s+(?:KREDYT\\w*|POZYCZK\\w*|LEASING\\w*)"
  + "|(?:KREDYT\\w*|POZYCZK\\w*|LEASING\\w*)\\s+(?:RATA|RATY|SPLATA|SPLATY)"
  + "|(?:INSTAL+MENT|REPAYMENT)\\b.{0,24}\\b(?:LOAN|MORTGAGE|LEASING)"
  + "|(?:LOAN|MORTGAGE|LEASING)\\b.{0,24}\\b(?:INSTAL+MENT|REPAYMENT))\\b",
);
const EXPLICIT_PAID_LOAN_RE = /\b(?:RATA\s+KREDYTU|KREDYT|POZYCZKA|LEASING|MORTGAGE)\b/;
const REF_TOKEN_RE = /[A-Z0-9]+(?:[./-][A-Z0-9]+)*/g;
const REF_DATE_RE = /^(?:[0-9]{4}-[0-9]{2}|[0-9]{1,4}([./-])[0-9]{1,2}\1[0-9]{1,4})$/;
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

function isNonInstalmentDebit(normalized: string): boolean {
  if (BANK_LOAN_INSURANCE_RE.test(normalized)
    || INSURANCE_OR_FEE_RE.test(normalized)
    || INTEREST_ONLY_RE.test(normalized)) {
    return true;
  }
  if (!INTEREST_RE.test(normalized)) return false;
  // Ignore non-payment mentions of principal (e.g. "odsetki od kapitału", "principal balance")
  // before checking whether principal is a paid component.
  const withoutBasePrincipal = normalized.replace(NON_PAYMENT_PRINCIPAL_RE, " ");
  return !PRINCIPAL_RE.test(withoutBasePrincipal);
}

function isInstalmentRepaymentTitle(label: string): boolean {
  const normalized = normalizeLoanText(label);
  if (isNonInstalmentDebit(normalized)) return false;
  return INSTALMENT_REPAYMENT_RE.test(normalized);
}

function isExplicitPaidInstalmentLabel(label: string): boolean {
  const normalized = normalizeLoanText(label);
  if (isNonInstalmentDebit(normalized)) return false;
  return INSTALMENT_REPAYMENT_RE.test(normalized) || EXPLICIT_PAID_LOAN_RE.test(normalized);
}

function hintMatchesScheduleRefLast4(hintLabel: string, refs: readonly MortgageMatchReference[]): boolean {
  if (!isInstalmentRepaymentTitle(hintLabel)) return false;
  const last4Set = new Set(refs.map((ref) => ref.last4.toUpperCase()));
  for (const match of normalizeLoanText(hintLabel).matchAll(REF_TOKEN_RE)) {
    const token = match[0];
    if (REF_DATE_RE.test(token)) continue;
    const compact = token.replace(/[^A-Z0-9]/g, "");
    if (compact.length >= 5 && last4Set.has(compact.slice(-4))) return true;
  }
  return false;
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

function reconcileForecastDeduplications(
  budget: AnalyticsMonthlyBudget,
  data: MonthPaceScheduleData,
  enabledScheduleIds: ReadonlySet<string>,
  activeScheduleIds: ReadonlySet<string>,
  hints: readonly AnalyticsRecurringHint[],
  futureMonths: readonly AnalyticsForecastMonth[],
): {
  mortgageAmounts: string[];
  matchedHints: Set<number>;
  paidScheduleIds: Set<string>;
  dedupCoveredSchedules: Set<string>;
} {
  const { period, currency } = budget;
  // Require loan-specific backend evidence (linked or inferred) so generic exact-amount
  // forecast deduplications from ordinary utilities never hide an unpaid mortgage.
  const dedups = data.forecast.deduplications.filter((dedup) => dedup.currency === currency
    && enabledScheduleIds.has(dedup.schedule_id)
    && isLoanDedup(dedup)
    && dedup.last_observed_date <= budget.evaluation_date);
  const paidScheduleIds = new Set<string>();
  const dedupCoveredSchedules = new Set<string>();
  const periodDedups: AnalyticsForecastDeduplication[] = [];
  for (const dedup of dedups) {
    // Only explicit instalment/repayment evidence (never an insurance premium, fee, or interest
    // debit) establishes that the scheduled instalment for this period was paid.
    if (dedup.matched_due_date.startsWith(`${period}-`)
      && activeScheduleIds.has(dedup.schedule_id)
      && isInstalmentRepaymentTitle(dedup.recurring_label)) {
      paidScheduleIds.add(dedup.schedule_id);
      dedupCoveredSchedules.add(dedup.schedule_id);
    }
    if (dedup.last_observed_date.startsWith(`${period}-`)) {
      periodDedups.push(dedup);
    }
  }
  // Separate payment recognition from spend subtraction: forecast deduplications also match
  // rule-excluded (matching_only) debits that Month Budget never counted in summary.spent, so
  // subtract only debits corroborated by an expense hint in /recurring.
  const matchedHints = new Set<number>();
  const matchedDedups = new Set<number>();
  const mortgageAmounts: string[] = [];
  for (const edge of collectDedupEdges(periodDedups, hints, currency, futureMonths)) {
    if (matchedDedups.has(edge.dedupIndex) || matchedHints.has(edge.hintIndex)) continue;
    matchedDedups.add(edge.dedupIndex);
    matchedHints.add(edge.hintIndex);
    const hint = hints[edge.hintIndex];
    if (hint !== undefined) mortgageAmounts.push(hint.amount);
  }
  return { mortgageAmounts, matchedHints, paidScheduleIds, dedupCoveredSchedules };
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
    if (attribution.ambiguous) return null;
    const refHashes = new Set(refs.map((ref) => ref.hash));
    // Attributable full hashes take precedence: a disagreeing hash vetoes suffix fallback.
    if (attribution.hashes.length > 0) {
      return attribution.hashes.some((hash) => refHashes.has(hash)) ? 0 : null;
    }
    return hintMatchesScheduleRefLast4(hint.label, refs) ? 1 : null;
  }
  if (attribution.ambiguous || attribution.hashes.some((hash) => otherScheduleHashes.has(hash))) return null;
  if (!sameAmount(hint.amount, schedule.amount)) return null;
  if (normalizeLoanText(hint.label).trim() === normalizeLoanText(schedule.label).trim()) return 2;
  if (isExplicitPaidInstalmentLabel(hint.label) && daysBetween(hint.last_date, due) <= MAX_UNLINKED_LATE_DAYS) {
    return 3;
  }
  return null;
}

interface PairingContext {
  explicitPaidIds: ReadonlySet<string>;
  claimedHints: Set<number>;
  matchedHints: Set<number>;
  pairedSchedules: Set<string>;
  pairedAmounts: Map<string, string[]>;
  hints: readonly AnalyticsRecurringHint[];
}

function applyHashTierEdges(edges: readonly PaidIdentityEdge[], ctx: PairingContext): void {
  const hintClaims = new Map<number, Set<string>>();
  for (const edge of edges) {
    const schedules = hintClaims.get(edge.hintIndex) ?? new Set<string>();
    schedules.add(edge.scheduleId);
    hintClaims.set(edge.hintIndex, schedules);
  }
  for (const [hintIndex, schedules] of hintClaims) {
    if (schedules.size > 1) {
      // Block cross-claimed hints and all competing schedules from falling through to weaker tiers.
      ctx.claimedHints.add(hintIndex);
      for (const scheduleId of schedules) ctx.pairedSchedules.add(scheduleId);
    }
  }
  for (const edge of edges) {
    if (ctx.claimedHints.has(edge.hintIndex)) continue;
    ctx.claimedHints.add(edge.hintIndex);
    ctx.pairedSchedules.add(edge.scheduleId);
    if (!ctx.explicitPaidIds.has(edge.scheduleId)) continue;
    ctx.matchedHints.add(edge.hintIndex);
    const hint = ctx.hints[edge.hintIndex];
    if (hint !== undefined) {
      const amounts = ctx.pairedAmounts.get(edge.scheduleId) ?? [];
      amounts.push(hint.amount);
      ctx.pairedAmounts.set(edge.scheduleId, amounts);
    }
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
    if (hint !== undefined) ctx.pairedAmounts.set(edge.scheduleId, [hint.amount]);
  }
}

function pairExplicitPaidSchedules(
  candidateSchedules: readonly { schedule: AnalyticsMortgageSchedule; due: string }[],
  explicitPaidIds: ReadonlySet<string>,
  allEnabledSchedules: readonly AnalyticsMortgageSchedule[],
  hints: readonly AnalyticsRecurringHint[],
  matchedHints: Set<number>,
  currency: string,
  futureMonths: readonly AnalyticsForecastMonth[],
): Map<string, string[]> {
  if (explicitPaidIds.size === 0) return new Map();
  const otherScheduleHashes = new Set(
    allEnabledSchedules.flatMap((schedule) => schedule.match_references?.map((ref) => ref.hash) ?? []),
  );
  const attributions = buildReferenceAttributions(hints, matchedHints, currency, futureMonths);
  const byTier: [PaidIdentityEdge[], PaidIdentityEdge[], PaidIdentityEdge[], PaidIdentityEdge[]] = [[], [], [], []];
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
    claimedHints: new Set(matchedHints),
    matchedHints,
    pairedSchedules: new Set<string>(),
    pairedAmounts: new Map<string, string[]>(),
    hints,
  };
  applyHashTierEdges(byTier[0], ctx);
  applyUniqueTierEdges(byTier[1], ctx);
  applyUniqueTierEdges(byTier[2], ctx);
  applyUniqueTierEdges(byTier[3], ctx);
  return ctx.pairedAmounts;
}

function activePeriodSchedules(
  mortgages: AnalyticsMortgages,
  currency: string,
  period: string,
): {
  enabledSchedules: AnalyticsMortgageSchedule[];
  enabledScheduleIds: Set<string>;
  schedules: Array<{ schedule: AnalyticsMortgageSchedule; due: string }>;
  activeScheduleIds: Set<string>;
} {
  const enabledSchedules: AnalyticsMortgageSchedule[] = [];
  const enabledScheduleIds = new Set<string>();
  const schedules: Array<{ schedule: AnalyticsMortgageSchedule; due: string }> = [];
  const activeScheduleIds = new Set<string>();
  for (const schedule of mortgages.schedules) {
    if (!schedule.enabled || schedule.currency !== currency) continue;
    enabledSchedules.push(schedule);
    enabledScheduleIds.add(schedule.id);
    const due = dueDate(schedule, period);
    if (due !== null) {
      schedules.push({ schedule, due });
      activeScheduleIds.add(schedule.id);
    }
  }
  return { enabledSchedules, enabledScheduleIds, schedules, activeScheduleIds };
}

function paidScheduledAmounts(budget: AnalyticsMonthlyBudget, data?: MonthPaceScheduleData): {
  mortgageAmounts: string[];
  recurringAmounts: string[];
  paidScheduleIds: ReadonlySet<string>;
} {
  if (data === undefined) return { mortgageAmounts: [], recurringAmounts: [], paidScheduleIds: new Set() };
  const { period, currency } = budget;
  const { enabledSchedules, enabledScheduleIds, schedules, activeScheduleIds } = activePeriodSchedules(
    data.mortgages, currency, period,
  );
  const hints = data.recurring.hints.filter((hint) => hint.currency === currency
    && hint.last_date.startsWith(`${period}-`)
    && hint.last_date <= budget.evaluation_date);
  const futureMonths = data.forecast.months.filter((month) => month.month > period);

  // Pass 1: reconcile loan-specific backend mortgage deduplications against verified expense hints.
  const { mortgageAmounts, matchedHints, paidScheduleIds, dedupCoveredSchedules } = reconcileForecastDeduplications(
    budget, data, enabledScheduleIds, activeScheduleIds, hints, futureMonths,
  );

  // Explicit paid_months schedules not already accounted for by Pass 1.
  const candidateSchedules = schedules.filter((entry) => !dedupCoveredSchedules.has(entry.schedule.id));
  const explicitPaidSchedules = schedules.filter((entry) => entry.schedule.paid_months.includes(period))
    .filter((entry) => {
      paidScheduleIds.add(entry.schedule.id);
      return !dedupCoveredSchedules.has(entry.schedule.id);
    });
  const explicitPaidIds = new Set(explicitPaidSchedules.map(({ schedule }) => schedule.id));

  // Pass 2: pair explicit paid_months schedules by unambiguous debit/loan identity across ALL
  // active schedules (marked and unmarked) so a late debit for a competing unmarked mortgage
  // cannot be merged into an explicitly marked schedule.
  const pairedAmounts = pairExplicitPaidSchedules(
    candidateSchedules, explicitPaidIds, enabledSchedules, hints, matchedHints, currency, futureMonths,
  );
  for (const { schedule } of explicitPaidSchedules) {
    const matched = pairedAmounts.get(schedule.id);
    mortgageAmounts.push(...(matched ?? [schedule.amount]));
  }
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
