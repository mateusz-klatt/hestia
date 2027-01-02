// A period's entries with the owner's category/kind corrections (2D). Rows come from the server one bounded page
// at a time; a correction is an explicit, versioned decision, and a conflict reloads instead of overwriting.
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { t, tPlural } from "../../i18n";
import type { BudgetApi } from "../api";
import type { BudgetAccount, BudgetConnection } from "../model";
import { formatAmount, transactionDate, transactionText } from "../model";
import type { ReceiptsApi } from "../receipts_api";
import { isRedactedValue } from "../receipts_model";
import type { ReceiptSummary } from "../receipts_model";
import { CategoryBadge } from "./category_badge";
import { buildCategoryColors } from "./category_colors";
import { ExportMenu } from "./export_menu";
import { exportBasename } from "./export_rows";
import { ANALYTICS_ERROR, EFFECTIVE_KINDS, NO_FILTER, RELOAD_ERRORS, TRANSACTION_KIND_KEYS,
  TRANSACTION_TRANSFER_STATUS_KEYS, UNCATEGORISED, annotationRequest, canPair, canonicalAmount, compareCanonical,
  counterparty, counterpartyRuleCandidate, accountName as nameOf, currentChoice, daysBetween, kindChoice, kindChoicesFor, labelOf, manualPairRequest,
  monthLabel, pairCandidates, pairDate, pairPeriods, transactionRowKey } from "./model";
import { KIND_FILTER_EXCLUDE_SKIPPED, isSkipInBudgetKind, readKindFilterPreference, writeKindFilterPreference } from "./kind_filter";
import type { AnalyticsCategory, AnalyticsCountsTowards, AnalyticsTransaction, AnalyticsTransactionReceipt,
  AnalyticsTransactionsByKeysRequest, CategoryChoice, KindChoice, RuleCandidate, TransactionFilter } from "./model";
import { useTransactionDocuments } from "./transaction_documents";
import { EntryPayslip, canCarryPayslip } from "./transaction_payslip";
import type { TransactionPayslips } from "./transaction_payslip";

/** Background pagination stops once this many rows are in memory; remaining pages load on demand. */
export const TRANSACTION_ROW_CAP = 5000;
const MAX_STALE_RELOADS = 2;

export type TransactionSortKey = "date" | "category" | "amount";
export type TransactionSortDirection = "asc" | "desc";
export interface TransactionSort { key: TransactionSortKey; direction: TransactionSortDirection }

const SORT_KEYS: readonly TransactionSortKey[] = ["date", "category", "amount"];

function sortLabel(key: TransactionSortKey): string {
  if (key === "date") return t("budget.transactions.date");
  if (key === "category") return t("budget.transactions.category");
  return t("budget.transactions.amount");
}

export function nextSort(current: TransactionSort | null, key: TransactionSortKey): TransactionSort {
  if (current?.key !== key) return { key, direction: "asc" };
  return { key, direction: current.direction === "asc" ? "desc" : "asc" };
}

function absoluteAmount(amount: string): string | null {
  return canonicalAmount(amount.trim().replace(/^-/, ""));
}

function directed(diff: number, direction: TransactionSortDirection): number {
  if (diff === 0) return 0;
  return direction === "asc" ? diff : -diff;
}

/** Missing dates and unparseable amounts stay last in both directions. Other ties keep the previous order. */
export function compareTransactions(a: AnalyticsTransaction, b: AnalyticsTransaction, sort: TransactionSort,
  categoryName: (id: string | null) => string, locale: string): number {
  if (sort.key === "date") {
    const left = transactionDate(a);
    const right = transactionDate(b);
    if (left === null && right === null) return 0;
    if (left === null) return 1;
    if (right === null) return -1;
    if (left === right) return 0;
    return directed(left < right ? -1 : 1, sort.direction);
  }
  if (sort.key === "category") {
    const diff = categoryName(a.effective.category_id).localeCompare(categoryName(b.effective.category_id), locale,
      { sensitivity: "base", numeric: true });
    return directed(diff, sort.direction);
  }
  const left = absoluteAmount(a.amount);
  const right = absoluteAmount(b.amount);
  if (left === null && right === null) return 0;
  if (left === null) return 1;
  if (right === null) return -1;
  return directed(compareCanonical(left, right), sort.direction);
}

export function sortTransactions(rows: readonly AnalyticsTransaction[], sort: TransactionSort,
  categoryName: (id: string | null) => string, locale: string): AnalyticsTransaction[] {
  return rows.map((row, index) => ({ row, index }))
    .sort((a, b) => compareTransactions(a.row, b.row, sort, categoryName, locale) || a.index - b.index)
    .map((item) => item.row);
}

interface Page { rows: AnalyticsTransaction[]; cursor: string | null; total: number; loading: boolean; failed: boolean; staleError: boolean }
const LOADING: Page = { rows: [], cursor: null, total: 0, loading: true, failed: false, staleError: false };
interface PairPage { rows: AnalyticsTransaction[]; loading: boolean; failed: boolean; limited: boolean }
const PAIR_LOADING: PairPage = { rows: [], loading: true, failed: false, limited: false };

export interface TransactionsProps {
  api: Pick<BudgetApi, "analyticsTransactions" | "analyticsTransactionsByKeys" | "categories" | "annotate" | "decideTransfer">;
  receiptsList?: ReceiptsApi["receiptsList"] | undefined;
  payslips?: TransactionPayslips | undefined;
  period: string;
  currencies: readonly string[];
  accounts: readonly BudgetAccount[];
  connections?: readonly BudgetConnection[] | undefined;
  locale: string;
  revision: number;
  onAccessLoss: (result: { ok: boolean; status?: number; error?: string }) => boolean;
  /** A saved decision changes totals; the owner of this panel re-reads the period. */
  onChanged: () => void;
  /** Stops the background page walk. Defaults to {@link TRANSACTION_ROW_CAP}. */
  rowCap?: number | undefined;
  /** Initial currency filter when opened from another view (e.g. Monthly budget). */
  initialCurrency?: string | undefined;
  /** Server-computed `coverage.pending_row_keys` to fetch and filter entries when opened from the provisional banner. */
  initialProvisionalKeys?: readonly string[] | undefined;
  /** Server-reported total pending count (`coverage.pending_transfer_rows`) for truncation notes. */
  initialProvisionalTotal?: number | undefined;
  /** Whether `initialProvisionalKeys` was capped below `initialProvisionalTotal`. */
  initialProvisionalTruncated?: boolean | undefined;
  /** Scroll this section into view when mounted (e.g. opened from the provisional banner link). */
  focusOnMount?: boolean | undefined;
  onCreateRule?: ((candidate: RuleCandidate) => void) | undefined;
  onOpenReceipt?: ((receiptId: string) => void) | undefined;
  /** Shows entries without category, kind or pairing edits for a viewer without budget.edit (#413). */
  readOnly?: boolean | undefined;
  /** Reports an exact month-wide count, or null when the available rows cannot establish one. */
  onUncategorisedCount?: ((period: string, revision: number, count: number | null) => void) | undefined;
}

const rowKey = transactionRowKey;

function mergeRows(existing: readonly AnalyticsTransaction[], incoming: readonly AnalyticsTransaction[]): AnalyticsTransaction[] {
  const seen = new Set(existing.map(rowKey));
  const next = [...existing];
  for (const row of incoming) {
    const key = rowKey(row);
    if (seen.has(key)) continue;
    seen.add(key);
    next.push(row);
  }
  return next;
}

function orderRows(
  rows: readonly AnalyticsTransaction[],
  sort: TransactionSort | null,
  frozenOrder: readonly string[] | null,
  categoryName: (id: string | null) => string,
  locale: string,
): AnalyticsTransaction[] {
  if (frozenOrder !== null) {
    const byKey = new Map(rows.map((row) => [rowKey(row), row]));
    const ordered: AnalyticsTransaction[] = [];
    const used = new Set<string>();
    for (const key of frozenOrder) {
      const row = byKey.get(key);
      if (row === undefined || used.has(key)) continue;
      used.add(key);
      ordered.push(row);
    }
    for (const row of rows) {
      const key = rowKey(row);
      if (!used.has(key)) {
        used.add(key);
        ordered.push(row);
      }
    }
    return ordered;
  }
  return sort === null ? [...rows] : sortTransactions(rows, sort, categoryName, locale);
}

export function TransactionsPanel({ api, receiptsList, payslips, period, currencies, accounts, connections = [], locale, revision, onAccessLoss,
  onChanged, rowCap = TRANSACTION_ROW_CAP, initialCurrency, initialProvisionalKeys, initialProvisionalTotal,
  initialProvisionalTruncated, focusOnMount = false, onCreateRule: offeredCreateRule, onOpenReceipt, onUncategorisedCount,
  readOnly = false }: TransactionsProps) {
  const onCreateRule = readOnly ? undefined : offeredCreateRule;
  const [filter, setFilter] = useState<TransactionFilter>(() => ({
    ...NO_FILTER,
    currency: initialCurrency ?? "",
    kind: readKindFilterPreference(),
  }));
  const [draft, setDraft] = useState<TransactionFilter>(() => filter);
  const excludeSkipped = filter.kind === KIND_FILTER_EXCLUDE_SKIPPED;
  const serverKind = excludeSkipped ? "" : filter.kind;
  const serverFilter = useMemo<TransactionFilter>(
    () => ({ currency: filter.currency, category: filter.category, kind: serverKind, query: filter.query }),
    [filter.currency, filter.category, serverKind, filter.query],
  );
  const canCountUncategorised = serverFilter.currency === ""
    && (serverFilter.category === "" || serverFilter.category === UNCATEGORISED)
    && serverFilter.kind === "" && serverFilter.query === "";
  const [provisionalFilter, setProvisionalFilter] = useState<{
    period: string;
    keys: readonly string[] | undefined;
    checked: boolean;
  }>(() => ({ period, keys: initialProvisionalKeys, checked: initialProvisionalKeys !== undefined }));
  const provisionalChecked = provisionalFilter.period === period && provisionalFilter.keys === initialProvisionalKeys
    ? provisionalFilter.checked
    : true;
  const activeProvisionalKeys = provisionalChecked && initialProvisionalKeys !== undefined ? initialProvisionalKeys : undefined;
  const [page, setPage] = useState<Page>(LOADING);
  const [categories, setCategories] = useState<AnalyticsCategory[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [frozenOrder, setFrozenOrder] = useState<readonly string[] | null>(null);
  const [pairing, setPairing] = useState<string | null>(null);
  const [pairPage, setPairPage] = useState<PairPage>(PAIR_LOADING);
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [reloads, setReloads] = useState(0);
  const [sort, setSort] = useState<TransactionSort | null>(null);
  const sectionRef = useRef<HTMLElement>(null);
  const entryTrigger = useRef<HTMLButtonElement | null>(null);
  const didScrollOnLoad = useRef(false);
  // Every period, filter or reload change takes a new generation; late pages and saves of an older one are dropped.
  const generation = useRef(0);
  const walkToken = useRef(0);
  const staleReloads = useRef(0);
  const picker = useRef(0);

  const walkPages = useCallback(async (
    genToken: number,
    runToken: number,
    startCursor: string | undefined,
    initialRows: readonly AnalyticsTransaction[],
    stopAfterOne: boolean,
    rowKeys: readonly string[] | undefined,
  ) => {
    let cursor = startCursor;
    let rows = [...initialRows];
    let first = rows.length === 0;
    let fetchedAny = false;
    while (!fetchedAny || (!stopAfterOne && rows.length < rowCap)) {
      const result = rowKeys !== undefined
        ? await api.analyticsTransactionsByKeys({
          row_keys: [...rowKeys],
          ...(cursor === undefined ? {} : { cursor }),
          ...(serverFilter.currency === "" ? {} : { currency: serverFilter.currency }),
          ...(serverFilter.category === "" ? {} : { category_id: serverFilter.category }),
          ...(serverFilter.kind === "" ? {} : { kind: serverFilter.kind as NonNullable<AnalyticsTransactionsByKeysRequest["kind"]> }),
          ...(serverFilter.query === "" ? {} : { query: serverFilter.query }),
        })
        : cursor === undefined
          ? await api.analyticsTransactions(period, serverFilter)
          : await api.analyticsTransactions(period, serverFilter, cursor);
      const accessLost = onAccessLoss(result);
      if (genToken !== generation.current || runToken !== walkToken.current) return;
      if (accessLost) {
        if (!first) setPage((current) => ({ ...current, loading: false }));
        return;
      }
      if (!result.ok) {
        if (cursor !== undefined && result.error === ANALYTICS_ERROR.staleCursor && staleReloads.current < MAX_STALE_RELOADS) {
          staleReloads.current += 1;
          setReloads((current) => current + 1);
          return;
        }
        const staleError = cursor !== undefined && result.error === ANALYTICS_ERROR.staleCursor;
        setPage((current) => (first
          ? { ...LOADING, loading: false, failed: true, staleError }
          : { ...current, cursor: cursor ?? null, loading: false, failed: true, staleError }));
        onUncategorisedCount?.(period, revision, null);
        return;
      }
      fetchedAny = true;
      const merged = mergeRows(rows, result.data.transactions);
      const added = merged.length - rows.length;
      rows = merged;
      const total = result.data.filtered_total;
      const next = result.data.next_cursor;
      const exhausted = next === null || added === 0 || next === cursor;
      const nextCursor = exhausted ? null : next;
      const stopHere = exhausted || stopAfterOne || rows.length >= rowCap;
      setPage({ rows, cursor: nextCursor, total, loading: !stopHere, failed: false, staleError: false });
      if (stopHere) {
        if (onUncategorisedCount !== undefined) {
          // Reuse a complete walk and match the uncategorised endpoint's eligible outflows.
          const count = canCountUncategorised && rowKeys === undefined && next === null && rows.length === total
            ? rows.filter((row) => row.credit_debit_indicator === "DBIT" && row.effective.category_id === null
              && !isSkipInBudgetKind(row.effective.kind)).length
            : null;
          onUncategorisedCount(period, revision, count);
        }
        return;
      }
      cursor = next;
      first = false;
    }
  }, [api, period, serverFilter, onAccessLoss, rowCap, canCountUncategorised, revision, onUncategorisedCount]);

  useEffect(() => {
    staleReloads.current = 0;
  }, [api, period, serverFilter, revision, activeProvisionalKeys]);

  useEffect(() => {
    const token = ++generation.current;
    const runToken = ++walkToken.current;
    picker.current += 1;
    setPage(LOADING);
    setSelected(null);
    setEditing(null);
    setFrozenOrder(null);
    setPairing(null);
    setBusy(null);
    void api.categories().then((result) => {
      if (onAccessLoss(result) || token !== generation.current) return;
      if (result.ok) setCategories(result.data.categories);
    });
    if (activeProvisionalKeys !== undefined && activeProvisionalKeys.length === 0) {
      setPage({ rows: [], cursor: null, total: 0, loading: false, failed: false, staleError: false });
      onUncategorisedCount?.(period, revision, null);
      return;
    }
    // The first page paints immediately. Later pages follow the cursor until the cap, the period changes,
    // or the access barrier rejects an answer. A stale cursor restarts from the first page (up to the retry cap).
    void walkPages(token, runToken, undefined, [], false, activeProvisionalKeys);
  }, [api, period, serverFilter, revision, reloads, onAccessLoss, walkPages, activeProvisionalKeys, onUncategorisedCount]);
  useEffect(() => () => { generation.current += 1; walkToken.current += 1; picker.current += 1; }, []);

  const more = useCallback(() => {
    if (page.loading || page.cursor === null) return;
    if (activeProvisionalKeys !== undefined && activeProvisionalKeys.length === 0) return;
    const runToken = ++walkToken.current;
    const cursor = page.cursor;
    const rows = page.rows;
    setPage((current) => ({ ...current, loading: true, failed: false, staleError: false }));
    void walkPages(generation.current, runToken, cursor, rows, true, activeProvisionalKeys);
  }, [page.cursor, page.loading, page.rows, walkPages, activeProvisionalKeys]);

  const retry = useCallback(() => {
    if (page.loading) return;
    if (page.staleError) {
      staleReloads.current = 0;
      setReloads((current) => current + 1);
      return;
    }
    if (activeProvisionalKeys !== undefined && activeProvisionalKeys.length === 0) return;
    const runToken = ++walkToken.current;
    const cursor = page.cursor ?? undefined;
    const rows = page.rows;
    const stopAfterOne = rows.length >= rowCap;
    setPage((current) => ({ ...current, loading: true, failed: false, staleError: false }));
    void walkPages(generation.current, runToken, cursor, rows, stopAfterOne, activeProvisionalKeys);
  }, [page.cursor, page.loading, page.rows, page.staleError, rowCap, walkPages, activeProvisionalKeys]);

  const loadPairs = useCallback(async (debit: AnalyticsTransaction, pickerToken: number, generationToken: number) => {
    const date = pairDate(debit);
    if (date === null) return;
    for (let attempt = 0; attempt < 2; attempt += 1) {
      if (generationToken !== generation.current || pickerToken !== picker.current) return;
      setPairPage(PAIR_LOADING);
      const rows: AnalyticsTransaction[] = [];
      let limited = false;
      let restart = false;
      for (const month of pairPeriods(date)) {
        let cursor: string | undefined;
        for (let pageNumber = 0; pageNumber < 10; pageNumber += 1) {
          const result = await api.analyticsTransactions(month,
            { currency: debit.currency, category: "", kind: "", query: "" }, cursor, 200);
          if (onAccessLoss(result) || generationToken !== generation.current || pickerToken !== picker.current) return;
          if (!result.ok) {
            if (result.error === ANALYTICS_ERROR.staleCursor && attempt === 0) { restart = true; break; }
            setPairPage({ rows: [], loading: false, failed: true, limited: false });
            return;
          }
          rows.push(...result.data.transactions);
          cursor = result.data.next_cursor ?? undefined;
          if (cursor === undefined) break;
          if (pageNumber === 9) limited = true;
        }
        if (restart) break;
      }
      if (restart) continue;
      setPairPage({ rows, loading: false, failed: false, limited });
      return;
    }
  }, [api, onAccessLoss]);

  const provisionalKeySet = useMemo(
    () => (activeProvisionalKeys === undefined ? null : new Set(activeProvisionalKeys)),
    [activeProvisionalKeys],
  );
  const provisionalOnly = provisionalKeySet !== null;
  const currencyOptions = useMemo(() => {
    const extras = [...new Set([draft.currency, filter.currency])]
      .filter((code) => code !== "" && !currencies.includes(code));
    return extras.length === 0 ? currencies : [...currencies, ...extras].sort((a, b) => a.localeCompare(b));
  }, [currencies, draft.currency, filter.currency]);
  const categoryNames = useMemo(() => new Map(categories.map((item) => [item.id, item.name])), [categories]);
  const categoryColors = useMemo(() => buildCategoryColors(categories), [categories]);
  const categoryName = useCallback(
    (id: string | null) => (id === null ? t("budget.transactions.uncategorised") : (categoryNames.get(id) ?? t("budget.transactions.uncategorised"))),
    [categoryNames],
  );
  const accountName = (id: string) => nameOf(accounts, connections, id, t("budget.transactions.account"));
  const kindText = (kind: string) => labelOf(TRANSACTION_KIND_KEYS, kind);
  const baseRows = useMemo(() => {
    if (provisionalKeySet === null) return page.rows;
    return page.rows.filter((row) => provisionalKeySet.has(rowKey(row)));
  }, [page.rows, provisionalKeySet]);
  const hiddenSkipCount = useMemo(
    () => (excludeSkipped ? baseRows.filter((row) => isSkipInBudgetKind(row.effective.kind)).length : 0),
    [baseRows, excludeSkipped],
  );
  const matchingRows = useMemo(
    () => (excludeSkipped ? baseRows.filter((row) => !isSkipInBudgetKind(row.effective.kind)) : baseRows),
    [baseRows, excludeSkipped],
  );
  const shownRows = useMemo(
    () => orderRows(matchingRows, sort, frozenOrder, categoryName, locale),
    [matchingRows, sort, frozenOrder, categoryName, locale],
  );
  const shownTotal = provisionalOnly
    ? matchingRows.length
    : excludeSkipped
      ? (page.cursor === null && !page.loading ? matchingRows.length : Math.max(matchingRows.length, page.total - hiddenSkipCount))
      : page.total;
  const expenses = useMemo(() => page.rows.filter(isExpense), [page.rows]);
  const documents = useTransactionDocuments(receiptsList, expenses, revision);
  const selectedRow = selected === null ? undefined : shownRows.find((row) => rowKey(row) === selected);

  const showAllKinds = useCallback(() => {
    writeKindFilterPreference("");
    setFilter((current) => (current.kind === "" ? current : { ...current, kind: "" }));
    setDraft((current) => (current.kind === "" ? current : { ...current, kind: "" }));
  }, []);

  const closePairs = useCallback(() => {
    picker.current += 1;
    setPairing(null);
    setFrozenOrder(null);
  }, []);

  const closeEntry = useCallback(() => {
    setSelected(null);
    setEditing(null);
    closePairs();
  }, [closePairs]);

  const openPairs = useCallback((row: AnalyticsTransaction) => {
    if (!canPair(row)) return;
    const pickerToken = ++picker.current;
    setPairing(rowKey(row));
    setPairPage(PAIR_LOADING);
    setEditing(null);
    setFrozenOrder(shownRows.map(rowKey));
    setNotice(null);
    void loadPairs(row, pickerToken, generation.current);
  }, [loadPairs, shownRows]);

  const save = useCallback(async (row: AnalyticsTransaction, category: CategoryChoice, kind: KindChoice, label: string,
    month: string | null | undefined) => {
    const token = generation.current;
    setBusy(rowKey(row));
    setNotice(null);
    const result = await api.annotate(annotationRequest(row, category, kind, label, month));
    // The access barrier runs first, so a lost session clears even when the list moved on meanwhile.
    const accessLost = onAccessLoss(result);
    if (!accessLost && result.ok) onChanged();
    if (token !== generation.current) return;
    setBusy(null);
    if (accessLost) return;
    if (!result.ok) {
      // A stale row may no longer be income when a budget month is sent, which the server refuses with invalid_request (#726).
      const shouldReload = RELOAD_ERRORS.has(result.error)
        || (month !== undefined && result.error === ANALYTICS_ERROR.invalidRequest);
      setNotice(result.error === ANALYTICS_ERROR.sourceChanged ? t("budget.transactions.changed")
        : shouldReload ? t("budget.transactions.conflict") : t("budget.transactions.saveError"));
      if (shouldReload) {
        staleReloads.current = 0;
        setReloads((current) => current + 1);
      }
      return;
    }
    setEditing(null);
    setFrozenOrder(null);
  }, [api, onAccessLoss, onChanged]);

  const confirmPair = useCallback(async (debit: AnalyticsTransaction, credit: AnalyticsTransaction) => {
    const generationToken = generation.current;
    const pickerToken = picker.current;
    setBusy(`${rowKey(debit)}>${rowKey(credit)}`);
    setNotice(null);
    const result = await api.decideTransfer(manualPairRequest(debit, credit));
    const accessLost = onAccessLoss(result);
    if (!accessLost && result.ok) onChanged();
    if (generationToken !== generation.current || pickerToken !== picker.current) return;
    setBusy(null);
    if (accessLost) return;
    if (!result.ok) {
      const reserved = result.error === ANALYTICS_ERROR.legReserved;
      const existing = result.error === ANALYTICS_ERROR.conflict;
      setNotice(result.error === ANALYTICS_ERROR.sourceChanged ? t("budget.transactions.changed")
        : reserved ? t("budget.transactions.pairReserved") : existing ? t("budget.transactions.pairExisting")
          : result.error === ANALYTICS_ERROR.invalidRequest ? t("budget.transactions.pairInvalid")
            : RELOAD_ERRORS.has(result.error) ? t("budget.transactions.conflict") : t("budget.transactions.saveError"));
      if (RELOAD_ERRORS.has(result.error)) {
        staleReloads.current = 0;
        setReloads((current) => current + 1);
      }
      return;
    }
    picker.current += 1;
    setPairing(null);
    setFrozenOrder(null);
  }, [api, onAccessLoss, onChanged]);

  useEffect(() => {
    if (!focusOnMount) return;
    const target: { scrollIntoView?: (options?: ScrollIntoViewOptions) => void } | null = sectionRef.current;
    target?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  }, [focusOnMount]);

  useEffect(() => {
    if (!focusOnMount || didScrollOnLoad.current || page.loading) return;
    didScrollOnLoad.current = true;
    const target: { scrollIntoView?: (options?: ScrollIntoViewOptions) => void } | null = sectionRef.current;
    target?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  }, [focusOnMount, page.loading]);

  const startEditing = (key: string) => {
    if (readOnly) return;
    closePairs();
    setFrozenOrder(shownRows.map(rowKey));
    setEditing(key);
    setNotice(null);
  };
  const stopEditing = () => {
    setEditing(null);
    setFrozenOrder(null);
  };
  const openEntry = (key: string, trigger: HTMLButtonElement, edit: boolean) => {
    if (busy !== null) return;
    entryTrigger.current = trigger;
    setSelected(key);
    if (edit) startEditing(key);
    else {
      closePairs();
      setEditing(null);
      setNotice(null);
    }
  };
  const categoryButton = (row: AnalyticsTransaction, onClick: (button: HTMLButtonElement) => void) => {
    const category = row.effective.category_id;
    const label = categoryName(category);
    if (readOnly) {
      return (
        <span className="budget-entry-category" title={label}>
          <CategoryBadge color={categoryColors.get(category !== null && categoryNames.has(category) ? category : null)} label={label} />
        </span>
      );
    }
    return (
      <button type="button" className="budget-entry-category" disabled={busy !== null}
        aria-label={`${t("budget.transactions.category")}, ${label}`} aria-haspopup="dialog" title={label}
        onClick={(event) => { onClick(event.currentTarget); }}>
        <CategoryBadge color={categoryColors.get(category !== null && categoryNames.has(category) ? category : null)} label={label} />
        <span aria-hidden="true">⌄</span>
      </button>
    );
  };
  const documentsFor = (row: AnalyticsTransaction) => documents.byRow.get(rowKey(row)) ?? [];
  const detailsTitle = t("budget.receipts.open");
  const changeSort = (key: TransactionSortKey) => {
    const next = nextSort(sort, key);
    setSort(next);
    if (editing !== null || pairing !== null) {
      setFrozenOrder(sortTransactions(matchingRows, next, categoryName, locale).map(rowKey));
    } else {
      setFrozenOrder(null);
    }
  };
  const truncatedNotice = !page.loading && !page.failed && page.cursor !== null ? (
    <div className="budget-notice budget-entries-action" role="note">
      <span>{t("budget.transactions.truncated", { shown: page.rows.length, total: page.total })}</span>
      <button type="button" onClick={more}>{t("budget.transactions.more")}</button>
    </div>
  ) : null;

  const selectedDocuments = selectedRow === undefined ? [] : documentsFor(selectedRow);
  const selectedRule = selectedRow === undefined ? null : counterpartyRuleCandidate(selectedRow);
  const selectedEditing = selectedRow !== undefined && editing === rowKey(selectedRow);
  const selectedPairing = selectedRow !== undefined && pairing === rowKey(selectedRow);

  return (
    <>
    <section className="budget-entries" aria-label={t("budget.transactions.title")} ref={sectionRef}
      inert={selectedRow !== undefined} tabIndex={-1}>
      <header className="budget-entries-head">
        <h4>{t("budget.transactions.title")}</h4>
        <ExportMenu filename={exportBasename(period)} periods={[period]} filter={filter}
          rowKeys={activeProvisionalKeys} accounts={accounts} connections={connections} api={api} onAccessLoss={onAccessLoss} />
      </header>
      <form className="budget-range" onSubmit={(event) => {
        event.preventDefault();
        writeKindFilterPreference(draft.kind);
        setFilter(draft);
      }}>
        <label>{t("budget.transactions.currency")}
          <select name="currency" value={draft.currency} onChange={(event) => { setDraft({ ...draft, currency: event.currentTarget.value }); }}>
            <option value="">{t("budget.transactions.all")}</option>
            {currencyOptions.map((currency) => <option key={currency} value={currency}>{currency}</option>)}
          </select>
        </label>
        <label>{t("budget.transactions.category")}
          <select name="category" value={draft.category} onChange={(event) => { setDraft({ ...draft, category: event.currentTarget.value }); }}>
            <option value="">{t("budget.transactions.all")}</option>
            <option value={UNCATEGORISED}>{t("budget.transactions.uncategorised")}</option>
            {categories.filter((item) => !item.archived).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
        </label>
        <label>{t("budget.transactions.kind")}
          <select name="kind" value={draft.kind} onChange={(event) => { setDraft({ ...draft, kind: event.currentTarget.value }); }}>
            <option value={KIND_FILTER_EXCLUDE_SKIPPED}>{t("budget.transactions.excludeSkipped")}</option>
            <option value="">{t("budget.transactions.all")}</option>
            {EFFECTIVE_KINDS.map((kind) => <option key={kind} value={kind}>{kindText(kind)}</option>)}
          </select>
        </label>
        <label>{t("budget.transactions.search")}
          <input name="query" type="search" maxLength={100} value={draft.query}
            onChange={(event) => { setDraft({ ...draft, query: event.currentTarget.value }); }} />
        </label>
        {initialProvisionalKeys === undefined ? null : (
          <label className="budget-toggle">
            <input name="provisional" type="checkbox" checked={provisionalOnly}
              onChange={(event) => {
                setProvisionalFilter({ period, keys: initialProvisionalKeys, checked: event.currentTarget.checked });
                closeEntry();
              }} />
            {t("budget.transactions.provisionalOnly")}
          </label>
        )}
        <button type="submit">{t("budget.transactions.apply")}</button>
      </form>
      {notice === null || selectedRow !== undefined ? null : <p className="budget-notice" role="alert">{notice}</p>}
      {activeProvisionalKeys !== undefined && initialProvisionalTruncated === true ? (
        <div className="budget-notice budget-entries-action" role="note">
          <span>{t("budget.transactions.provisionalTruncated", {
            shown: activeProvisionalKeys.length,
            total: initialProvisionalTotal ?? activeProvisionalKeys.length,
          })}</span>
        </div>
      ) : null}
      {page.failed ? (
        <div className="budget-notice budget-entries-action" role="alert">
          <span>{t("budget.transactions.error")}</span>
          <button type="button" onClick={retry}>{t("budget.transactions.retry")}</button>
        </div>
      ) : null}
      {excludeSkipped && !page.failed && hiddenSkipCount > 0 ? (
        <div className="budget-entries-action">
          <span className="budget-chip">
            <span>{t("budget.transactions.hiddenSkipped", { count: hiddenSkipCount })}</span>
            <span aria-hidden="true">{" · "}</span>
            <button type="button" className="budget-link" onClick={showAllKinds}>
              {t("budget.transactions.showAll")}
            </button>
          </span>
        </div>
      ) : null}
      {page.loading && shownRows.length === 0 ? <p className="budget-muted" role="status">{t("budget.transactions.loading")}</p> : null}
      {!page.loading && !page.failed && shownRows.length === 0 ? (
        <>
          <p className="budget-muted">{t("budget.transactions.empty")}</p>
          {truncatedNotice}
        </>
      ) : null}
      {shownRows.length === 0 ? null : (
        <>
          <p className="budget-muted">{t("budget.transactions.total", { count: shownTotal })}</p>
          {page.loading ? <p className="budget-muted" role="status">{t("budget.transactions.loadingMore", { count: page.rows.length })}</p> : null}
          {truncatedNotice}
          <table className="budget-transaction-table" aria-label={t("budget.transactions.title")}>
            <thead>
              <tr>
                {SORT_KEYS.map((key) => {
                  const direction = sort?.key === key ? sort.direction : undefined;
                  const ariaSort = direction === "asc" ? "ascending" : direction === "desc" ? "descending" : undefined;
                  return (
                    <th scope="col" key={key} aria-sort={ariaSort}>
                      <button type="button" onClick={() => { changeSort(key); }}>
                        <span>{sortLabel(key)}</span>
                        <span className="budget-transaction-sort-arrow" aria-hidden="true">
                          {direction === "asc" ? "↑" : direction === "desc" ? "↓" : ""}
                        </span>
                      </button>
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody>
              {shownRows.map((row) => {
                const key = rowKey(row);
                const transferKey = TRANSACTION_TRANSFER_STATUS_KEYS[row.transfer.status];
                const transfer = transferKey === undefined ? "" : t(transferKey);
                const title = entryTitle(row);
                return (
                  <tr key={key} className="budget-entry--interactive"
                    onClick={(event) => {
                      if (event.target instanceof Element && event.target.closest("button") !== null) return;
                      const trigger = event.currentTarget.querySelector<HTMLButtonElement>(".budget-entry-open");
                      if (trigger !== null) openEntry(key, trigger, false);
                    }}>
                    <td>
                      <button type="button" className="budget-entry-open" disabled={busy !== null}
                        aria-label={`${detailsTitle}, ${title}`} aria-haspopup="dialog"
                        onClick={(event) => { openEntry(key, event.currentTarget, false); }}>
                        <span className="budget-entry-date">{transactionDate(row)}</span>
                        <span className="budget-entry-text">{title}</span>
                      </button>
                      <div className="budget-entry-facts">
                        <span>{accountName(row.account_id)}</span>
                        {row.receipt != null ? <TransactionReceiptLink receipt={row.receipt} locale={locale} /> : null}
                        {row.effective.kind === "expense" || row.effective.kind === "income" ? null
                          : <span className="budget-chip">{kindText(row.effective.kind)}</span>}
                        <ChosenMonth months={row.counts_towards} locale={locale} />
                        {transfer === "" ? null : <span className="budget-chip">{transfer}</span>}
                        {row.transfer.ambiguous ? <span className="budget-warn">{t("budget.transactions.ambiguous")}</span> : null}
                        {oneOffLabel(row) === "" ? null : <span className="budget-chip budget-one-off">{oneOffLabel(row)}</span>}
                        {row.annotation.stale ? <span className="budget-warn">{t("budget.transactions.stale")}</span> : null}
                      </div>
                    </td>
                    <td>
                      {categoryButton(row, (trigger) => { openEntry(key, trigger, true); })}
                    </td>
                    <td>
                      <div className="budget-transaction-amount">
                        <EntryDocumentIndicator enabled={receiptsList !== undefined && isExpense(row)}
                          state={documents.state} rows={documentsFor(row)} />
                        <strong className={row.credit_debit_indicator === "DBIT" ? "is-debit" : "is-credit"}>
                          {formatAmount(row.amount, row.currency, locale, row.credit_debit_indicator)}
                        </strong>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </>
      )}
    </section>
    {selectedRow === undefined ? null : (
      <EntryDrawer title={detailsTitle} trigger={entryTrigger.current} focusFallback={sectionRef.current} busy={busy !== null}
        mode={selectedEditing ? "edit" : selectedPairing ? "pair" : "details"} onClose={closeEntry}>
        <div className="budget-entry-drawer-hero">
          <h4>{entryTitle(selectedRow)}</h4>
          <strong className={selectedRow.credit_debit_indicator === "DBIT" ? "is-debit" : "is-credit"}>
            {formatAmount(selectedRow.amount, selectedRow.currency, locale, selectedRow.credit_debit_indicator)}
          </strong>
        </div>
        <dl className="budget-entry-details">
          <div><dt>{t("budget.transactions.date")}</dt><dd>{transactionDate(selectedRow) ?? t("budget.receipts.noDate")}</dd></div>
          <div><dt>{t("budget.transactions.account")}</dt><dd>{accountName(selectedRow.account_id)}</dd></div>
          <div><dt>{t("budget.transactions.category")}</dt><dd>
            {categoryButton(selectedRow, () => { startEditing(rowKey(selectedRow)); })}
            {selectedRow.effective.source === "manual" ? <span className="budget-muted"> {t("budget.transactions.manual")}</span> : null}
            {selectedRow.effective.source === "rule" ? <span className="budget-muted"> {t("budget.transactions.rule")}</span> : null}
          </dd></div>
          <div><dt>{t("budget.transactions.kind")}</dt><dd>{kindText(selectedRow.effective.kind)}</dd></div>
          {selectedRow.counts_towards == null ? null : (
            <div><dt>{t("budget.transactions.budgetMonth")}</dt><dd>
              {budgetMonthText(selectedRow.counts_towards.period, selectedRow.counts_towards, locale)}
            </dd></div>
          )}
          {transactionText(selectedRow) !== "" && transactionText(selectedRow) !== entryTitle(selectedRow) ? (
            <div><dt>{t("budget.recurring.sources.description")}</dt><dd>{transactionText(selectedRow)}</dd></div>
          ) : null}
        </dl>
        {receiptsList !== undefined && isExpense(selectedRow) ? (
          <EntryDocuments state={documents.state} rows={selectedDocuments} locale={locale}
            onOpenReceipt={selectedEditing || selectedPairing || busy !== null ? undefined : onOpenReceipt} />
        ) : null}
        {payslips !== undefined && canCarryPayslip(selectedRow) ? (
          <EntryPayslip key={`${rowKey(selectedRow)} ${selectedRow.fingerprint}`} payslips={payslips} accountId={selectedRow.account_id}
            entryReference={selectedRow.entry_reference} fingerprint={selectedRow.fingerprint} locale={locale} />
        ) : null}
        {notice === null ? null : <p className="budget-notice" role="alert">{notice}</p>}
        <div className="budget-entry-drawer-actions">
          {!readOnly && canPair(selectedRow) && !selectedPairing ? (
            <button type="button" disabled={busy !== null} onClick={() => { openPairs(selectedRow); }}>{t("budget.transactions.pair")}</button>
          ) : null}
          {selectedEditing || onCreateRule === undefined || selectedRule === null ? null : (
            <button type="button" disabled={busy !== null} title={selectedRow.counterparty_account ?? undefined}
              onClick={() => { onCreateRule(selectedRule); }}>{t("budget.transactions.accountRule")}</button>
          )}
        </div>
        {selectedEditing ? (
          <Editor row={selectedRow} categories={categories} kindText={kindText} locale={locale} saving={busy === rowKey(selectedRow)}
            onSave={(category, kind, label, month) => { void save(selectedRow, category, kind, label, month); }}
            onCancel={stopEditing} onCreateRule={onCreateRule} />
        ) : null}
        {selectedPairing ? (
          <PairPicker debit={selectedRow} page={pairPage} accounts={accounts} connections={connections} locale={locale}
            disabled={busy !== null} onConfirm={(credit) => { void confirmPair(selectedRow, credit); }} onCancel={closePairs} />
        ) : null}
      </EntryDrawer>
    )}
    </>
  );
}

function isExpense(row: AnalyticsTransaction): boolean {
  return row.credit_debit_indicator === "DBIT" && row.effective.kind === "expense";
}

/** The month that the date gives is marked, so that a chosen one stands out. */
function budgetMonthText(month: string, months: AnalyticsCountsTowards, locale: string): string {
  const label = monthLabel(month, locale);
  return month === months.automatic ? t("budget.transactions.budgetMonthAutomatic", { month: label }) : label;
}

/** In the list, only an income that counts towards another month than that of its date says so. */
function ChosenMonth({ months, locale }: { months: AnalyticsCountsTowards | null | undefined; locale: string }) {
  if (months == null || months.period === months.automatic) return null;
  return (
    <span className="budget-chip">
      {t("budget.transactions.budgetMonthValue", { month: monthLabel(months.period, locale) })}
    </span>
  );
}

function entryTitle(row: AnalyticsTransaction): string {
  return counterparty(row) || transactionText(row) || t("budget.receipts.unknownMerchant");
}

function documentKind(row: ReceiptSummary): string {
  return t(`budget.receipts.documentKind.${row.document_kind ?? "receipt"}`);
}

function TransactionReceiptLink({ receipt, locale }: {
  receipt: AnalyticsTransactionReceipt;
  locale: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const shopText = receipt.shop_name === null || receipt.shop_name === ""
    ? t("budget.receipts.unknownMerchant")
    : isRedactedValue(receipt.shop_name)
      ? t("budget.receipts.redactedLabel")
      : receipt.shop_name;
  const amountText = receipt.total !== null && receipt.currency !== null
    ? formatAmount(receipt.total, receipt.currency, locale)
    : null;
  const details = amountText === null ? shopText : `${shopText} · ${amountText}`;
  const label = t("budget.transactions.linkedReceipt", { details });
  return (
    <button
      type="button"
      className="budget-chip budget-link-indicator budget-tx-receipt-link"
      data-receipt-status={receipt.status}
      aria-expanded={expanded}
      title={label}
      aria-label={label}
      onClick={() => { setExpanded((current) => !current); }}
    >
      <span className="budget-link-icon" aria-hidden="true">🧾</span>
      <span className="budget-link-detail">
        <span className="budget-link-primary">{shopText}</span>
        {expanded && amountText !== null ? <span className="budget-link-meta">{" · "}{amountText}</span> : null}
      </span>
    </button>
  );
}

type DocumentIndexState = ReturnType<typeof useTransactionDocuments>["state"];

function EntryDocumentIndicator({ enabled, state, rows }: {
  enabled: boolean;
  state: DocumentIndexState;
  rows: readonly ReceiptSummary[];
}) {
  if (!enabled) return <span className="budget-entry-document" aria-hidden="true" />;
  const document = rows.find((row) => row.status === "confirmed" && row.document_kind !== "payment_confirmation");
  let kind = "unknown";
  let label = state === "loading" ? t("budget.receipts.loading") : t("budget.receipts.detailError");
  if (state === "ready") {
    if (document !== undefined) {
      kind = "present";
      label = documentKind(document);
    } else if (rows.some((row) => row.status === "needs_review")) {
      kind = "review";
      label = t("budget.receipts.statuses.needs_review");
    } else if (rows.some((row) => row.document_kind === "payment_confirmation")) {
      kind = "payment";
      label = t("budget.receipts.documentKind.payment_confirmation");
    } else {
      kind = "missing";
      label = `${t("budget.receipts.title")} · ${t("budget.receipts.unlinkedState")}`;
    }
  }
  return <span className="budget-entry-document" data-document-state={kind} role="img" aria-label={label} title={label} />;
}

function EntryDocuments({ state, rows, locale, onOpenReceipt }: {
  state: DocumentIndexState;
  rows: readonly ReceiptSummary[];
  locale: string;
  onOpenReceipt: TransactionsProps["onOpenReceipt"];
}) {
  return (
    <section className="budget-entry-documents">
      <h4>{t("budget.receipts.title")}</h4>
      {state === "loading" ? <p className="budget-muted" role="status">{t("budget.receipts.loading")}</p>
        : state === "unavailable" ? <p className="budget-muted">{t("budget.receipts.detailError")}</p>
          : rows.length === 0 ? <p className="budget-muted">{t("budget.receipts.unlinkedState")}</p> : (
            <ul>
              {rows.map((row) => {
                const kind = documentKind(row);
                const description = [row.raw_shop_name, row.invoice_number, row.receipt_date].filter(Boolean).join(" · ");
                const label = t("budget.receipts.open");
                return (
                  <li key={row.receipt_id}>
                    <div className="budget-entry-document-summary">
                      <strong>{kind}</strong>
                      <span className="budget-muted">{description}</span>
                      {row.status === "needs_review" ? <span className="budget-warn">{t("budget.receipts.statuses.needs_review")}</span> : null}
                      {onOpenReceipt === undefined ? null : (
                        <span><button type="button" aria-haspopup="dialog"
                          aria-label={[label, kind, description].filter(Boolean).join(" · ")}
                          onClick={() => { onOpenReceipt(row.receipt_id); }}>{label}</button></span>
                      )}
                    </div>
                    {row.total_amount && row.currency ? (
                      <span className="budget-entry-document-amount">{formatAmount(row.total_amount, row.currency, locale)}</span>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          )}
    </section>
  );
}

function EntryDrawer({ title, trigger, focusFallback, busy, mode, onClose, children }: {
  title: string;
  trigger: HTMLButtonElement | null;
  focusFallback: HTMLElement | null;
  busy: boolean;
  mode: "details" | "edit" | "pair";
  onClose: () => void;
  children: ReactNode;
}) {
  const heading = useId();
  const drawerRef = useRef<HTMLElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  useEffect(() => () => {
    if (trigger?.isConnected) trigger.focus();
    else if (focusFallback?.isConnected) focusFallback.focus();
  }, [trigger, focusFallback]);
  useEffect(() => {
    const field = mode === "edit" ? drawerRef.current?.querySelector<HTMLSelectElement>('select[name="category_id"]') : null;
    (field ?? closeRef.current)?.focus();
  }, [mode]);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key !== "Tab" || drawerRef.current === null) return;
      const drawer = drawerRef.current;
      const controls = [...drawer.querySelectorAll<HTMLElement>(
        "button:not(:disabled), input:not(:disabled), select:not(:disabled), a[href]",
      )];
      const first = controls[0];
      const last = controls.at(-1);
      if (first === undefined || !drawer.contains(document.activeElement)
        || (event.shiftKey ? document.activeElement === first : document.activeElement === last)) {
        event.preventDefault();
        (event.shiftKey ? last ?? drawer : first ?? drawer).focus();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("keydown", onKey); };
  }, [busy, onClose]);

  return (
    <div className="modal-overlay budget-receipt-overlay" onClick={(event) => {
      if (event.target === event.currentTarget && !busy) onClose();
    }}>
      <aside ref={drawerRef} className="modal-card budget-entry-drawer" role="dialog" aria-modal="true"
        aria-labelledby={heading} tabIndex={-1}>
        <header className="budget-entry-drawer-head">
          <h3 id={heading}>{title}</h3>
          <button ref={closeRef} type="button" disabled={busy} onClick={onClose}>{t("budget.main.close")}</button>
        </header>
        <div className="budget-entry-drawer-body">{children}</div>
      </aside>
    </div>
  );
}

interface PairPickerProps {
  debit: AnalyticsTransaction;
  page: PairPage;
  accounts: readonly BudgetAccount[];
  connections: readonly BudgetConnection[];
  locale: string;
  disabled: boolean;
  onConfirm: (credit: AnalyticsTransaction) => void;
  onCancel: () => void;
}

function PairPicker({ debit, page, accounts, connections, locale, disabled, onConfirm, onCancel }: PairPickerProps) {
  const candidates = pairCandidates(debit, page.rows);
  const debitDate = pairDate(debit);
  return (
    <div className="budget-pair-picker" aria-label={t("budget.transactions.pairTitle")}>
      <p className="budget-muted">{t("budget.transactions.pairTitle")}</p>
      {page.limited ? <p className="budget-notice" role="note">{t("budget.transactions.pairLimited")}</p> : null}
      {page.loading ? <p className="budget-muted" role="status">{t("budget.transactions.pairLoading")}</p> : null}
      {page.failed ? <p className="budget-notice" role="alert">{t("budget.transactions.pairError")}</p> : null}
      {!page.loading && !page.failed && candidates.length === 0 ? <p className="budget-muted">{t("budget.transactions.pairEmpty")}</p> : null}
      {!page.loading && !page.failed && candidates.length > 0 ? (
        <ul className="budget-entry-list">
          {candidates.map((credit) => {
            const creditDate = pairDate(credit);
            if (debitDate === null || creditDate === null) return null;
            const days = daysBetween(debitDate, creditDate);
            return (
              <li key={rowKey(credit)} className="budget-entry">
                <div className="budget-entry-main">
                  <span className="budget-muted">{creditDate}</span>
                  <span className="budget-entry-text">{counterparty(credit) ?? transactionText(credit)}</span>
                  <strong className="is-credit">{formatAmount(credit.amount, credit.currency, locale, credit.credit_debit_indicator)}</strong>
                </div>
                <div className="budget-entry-facts">
                  <span>{nameOf(accounts, connections, credit.account_id, t("budget.transactions.account"))}</span>
                  <span>{days === 0 ? t("budget.transactions.pairDaysSame") : tPlural("budget.transactions.pairDays", days)}</span>
                  <button type="button" className="budget-primary" disabled={disabled} onClick={() => { onConfirm(credit); }}>{t("budget.transactions.pairConfirm")}</button>
                </div>
              </li>
            );
          })}
        </ul>
      ) : null}
      <div><button type="button" disabled={disabled} onClick={onCancel}>{t("budget.transactions.cancel")}</button></div>
    </div>
  );
}

interface EditorProps {
  row: AnalyticsTransaction;
  categories: readonly AnalyticsCategory[];
  kindText: (kind: string) => string;
  locale: string;
  saving: boolean;
  /** The month of an income: null returns to the month of its date, undefined changes nothing. */
  onSave: (category: CategoryChoice, kind: KindChoice, label: string, month: string | null | undefined) => void;
  onCancel: () => void;
  onCreateRule?: ((candidate: RuleCandidate) => void) | undefined;
}

function oneOffLabel(row: AnalyticsTransaction): string {
  const value = (row.annotation as { label?: string | null }).label;
  return typeof value === "string" ? value : "";
}

/** Select values: "auto" (rules decide), "none" (explicitly uncategorised) or "cat:<id>". */
function encode(choice: CategoryChoice): string {
  if (choice.mode === "auto") return "auto";
  return choice.category_id === null ? "none" : `cat:${choice.category_id}`;
}
function decode(value: string): CategoryChoice {
  if (value === "auto") return { mode: "auto" };
  return { mode: "manual", category_id: value.startsWith("cat:") ? value.slice(4) : null };
}

/** The months to choose from, or null when there is nothing to choose. Only the server knows which categories are income
 *  of the budget. So they are offered while the entry surely stays such an income: the rules still decide about it, or it
 *  keeps the category that it has now. */
function offeredMonths(row: AnalyticsTransaction, choice: CategoryChoice, kind: KindChoice): AnalyticsCountsTowards | null {
  const staysIncome = choice.mode === "auto" ? row.effective.source !== "manual"
    : kind === "income" && choice.category_id === row.effective.category_id;
  return staysIncome ? row.counts_towards ?? null : null;
}

/** What a save says about the month: null returns to the month of the date, undefined changes nothing. When the bank
 *  changes an entry, a month chosen before stops counting, but a save that doesn't mention it would bring it back.
 *  Switching to another configured income category keeps the stored month; reclassifying out of budget income clears it
 *  on the server without failing (#726). */
function monthToSend(row: AnalyticsTransaction, months: AnalyticsCountsTowards | null, month: string | undefined): string | null | undefined {
  const { stale, budget_period: chosenBefore } = row.annotation;
  if (months === null) return stale && chosenBefore != null ? null : undefined;
  if (month === months.period && !stale) return undefined;
  return month === months.automatic ? null : month;
}

function MonthField({ months, month, locale, disabled, onChange }: {
  months: AnalyticsCountsTowards; month: string | undefined; locale: string; disabled: boolean; onChange: (month: string) => void;
}) {
  const hint = useId();
  return (
    <>
      <label>{t("budget.transactions.budgetMonth")}
        <select name="budget_period" value={month} disabled={disabled} aria-describedby={hint}
          onChange={(event) => { onChange(event.currentTarget.value); }}>
          {months.choices.map((item) => <option key={item} value={item}>{budgetMonthText(item, months, locale)}</option>)}
        </select>
      </label>
      <p className="budget-muted" id={hint}>{t("budget.transactions.budgetMonthHint")}</p>
    </>
  );
}

function Editor({ row, categories, kindText, locale, saving, onSave, onCancel, onCreateRule }: EditorProps) {
  const [category, setCategory] = useState(encode(currentChoice(row)));
  const kinds = kindChoicesFor(row.credit_debit_indicator);
  const [kind, setKind] = useState<KindChoice>(row.annotation.mode === "manual"
    ? kindChoice(row.annotation.kind, row.credit_debit_indicator) : "auto");
  const [month, setMonth] = useState(row.counts_towards?.period);
  const [label, setLabel] = useState(oneOffLabel(row));
  const accountCandidate = counterpartyRuleCandidate(row);
  // An archived category stays selectable only as this entry's current classification: the category it shows now,
  // or its own manual choice unless the bank changed the entry since. Assigning any other archived category is refused.
  const manual = row.annotation.mode === "manual" && !row.annotation.stale ? row.annotation.category_id : null;
  const kept = new Set([manual, row.effective.category_id]);
  const offered = categories.filter((item) => !item.archived || kept.has(item.id));
  // "Automatic" hands both category and type back to rules. Choosing a type is a manual decision, so the category
  // visibly becomes the one the entry shows now (or explicitly none) instead of a hidden automatic state.
  const chooseKind = (value: KindChoice) => {
    setKind(value);
    if (value !== "auto" && category === "auto") setCategory(encode({ mode: "manual", category_id: row.effective.category_id }));
  };
  const chooseCategory = (value: string) => {
    setCategory(value);
    if (value === "auto") setKind("auto");
  };
  const choice = decode(category);
  const months = offeredMonths(row, choice, kind);
  return (
    <form className="budget-entry-editor"
      onSubmit={(event) => { event.preventDefault(); onSave(choice, kind, label, monthToSend(row, months, month)); }}>
      <label>{t("budget.transactions.category")}
        <select name="category_id" value={category} disabled={saving} onChange={(event) => { chooseCategory(event.currentTarget.value); }}>
          <option value="auto">{t("budget.transactions.automatic")}</option>
          <option value="none">{t("budget.transactions.uncategorised")}</option>
          {offered.map((item) => (
            <option key={item.id} value={`cat:${item.id}`}>{item.archived ? `${item.name} (${t("budget.transactions.archived")})` : item.name}</option>
          ))}
        </select>
      </label>
      <label>{t("budget.transactions.kind")}
        <select name="kind" value={kind} disabled={saving}
          onChange={(event) => { chooseKind(kindChoice(event.currentTarget.value, row.credit_debit_indicator)); }}>
          {kinds.map((item) => <option key={item} value={item}>{kindText(item)}</option>)}
        </select>
      </label>
      {months === null ? null : (
        <MonthField months={months} month={month} locale={locale} disabled={saving} onChange={setMonth} />
      )}
      <label>{t("budget.transactions.oneOffLabel")}
        <input name="one_off_label" type="text" maxLength={80} value={label} disabled={saving}
          onChange={(event) => { setLabel(event.currentTarget.value); }} />
      </label>
      <p className="budget-muted">{t("budget.transactions.oneOffHint")}</p>
      {onCreateRule === undefined || accountCandidate === null ? null : (
        <button type="button" disabled={saving} title={row.counterparty_account ?? undefined}
          onClick={() => { onCreateRule(accountCandidate); }}>{t("budget.transactions.accountRule")}</button>
      )}
      <button type="submit" className="budget-primary" disabled={saving}>{t("budget.transactions.save")}</button>
      <button type="button" disabled={saving} onClick={onCancel}>{t("budget.transactions.cancel")}</button>
    </form>
  );
}
