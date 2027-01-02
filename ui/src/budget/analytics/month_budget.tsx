// Owner-private monthly budget dashboard and charts (P1 & P2, OpenAPI 0.29.0). Only two things can be changed here:
// whether the ended month is settled with savings (#560), and the month of an income that came early or late (#562).
// Evaluates in Europe/Warsaw from one snapshot on the server; all amounts stay decimal strings end to end,
// ratios divide via BigInt half-even rounding, and no raw IDs or remittance text ever enter the DOM.
import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { t, tPlural } from "../../i18n";
import type { BudgetApi, BudgetResult } from "../api";
import { formatAmount, when } from "../model";
import type { BudgetAccount, BudgetConnection } from "../model";
import { CategorySwatch } from "./category_badge";
import { buildCategoryColors, oneOffCategoryColor } from "./category_colors";
import type { CategoryColorResolver } from "./category_colors";
import { groupCategoryTotals, hasCategoryParents, visibleCategoryRows } from "./category_tree";
import { IncomeSuggestions } from "./income_month";
import type { IncomeAnswer } from "./income_month";
import { ANALYTICS_ERROR, MONTH_BUDGET_CARD_STATUS_KEYS, MONTH_BUDGET_LIMIT_STATUS_KEYS, RELOAD_ERRORS, clampPercentString, formatShortDate,
  incomeMonthRequest, isPositiveDecimal, isZero, labelOf, monthLabel, monthlyBudgetCurrencies, oneOffRowKey, shiftMonth,
  validCurrency } from "./model";
import type { AnalyticsCategory, AnalyticsIncomeSuggestion, AnalyticsMonthResult, AnalyticsMonthlyBudget, AnalyticsMonthlyBudgetCardDebt,
  AnalyticsMonthlyBudgetCharts, AnalyticsMonthlyBudgetExpectedIncome, AnalyticsMonthlyBudgetPassThrough,
  AnalyticsMonthlyBudgetSeries } from "./model";
import { MonthBudgetCharts } from "./month_budget_charts";
import { MonthSummary } from "./month_summary";

type Shown =
  | { state: "loading" | "badRequest" | "limit" | "error" }
  | { state: "ready"; data: AnalyticsMonthlyBudgetCharts };

/** Whether something is being saved, and what became of the last save: a notice for the result, or an answer about an
 *  income. */
interface Saving {
  busy: boolean;
  notice: string | null;
  answer: IncomeAnswer | null;
  conflictAmount: string | null;
}
const NOT_SAVING: Saving = { busy: false, notice: null, answer: null, conflictAmount: null };

export interface OpenMonthOptions {
  currency?: string;
  provisionalKeys?: readonly string[];
  provisionalTotal?: number;
  provisionalTruncated?: boolean;
}

export interface MonthBudgetViewProps {
  api: Pick<BudgetApi, "monthlyBudgetCharts" | "categories" | "settleMonth" | "annotate">;
  accounts: readonly BudgetAccount[];
  /** Adds the bank to the name of an account. */
  connections?: readonly BudgetConnection[] | undefined;
  locale: string;
  revision: number;
  onAccessLoss: (result: { ok: boolean; status?: number; error?: string }) => boolean;
  onOpenMonth: (month: string, serverCurrentMonth: string, options?: OpenMonthOptions) => void;
  /** Somebody has decided about the month of an income. Other parts of the page may show that, too. */
  onChanged?: (() => void) | undefined;
  /** Hides the buttons that save something (no budget.edit). */
  readOnly?: boolean | undefined;
  /** The month to open first, or the server's current month when absent. */
  initialMonth?: string | undefined;
  /** Where the money is. It follows the summary and stays while a month loads. */
  children?: ReactNode;
}

function ExpectedIncomeCard({ income, includesRent, currency, evaluationDate, categoryMap, categoryColors, locale }: {
  income: AnalyticsMonthlyBudgetExpectedIncome;
  /** Expected rent is part of the total here, but not of the forecast: it pays for the mortgage. */
  includesRent: boolean;
  currency: string;
  evaluationDate: string;
  categoryMap: ReadonlyMap<string, string>;
  categoryColors: CategoryColorResolver;
  locale: string;
}) {
  const money = (amount: string) => formatAmount(amount, currency, locale);
  const title = t("budget.monthBudget.expectedIncomeTitle");
  const totalLabel = t("budget.monthBudget.expectedIncomeTotal");
  const fallbackCategory = t("budget.monthBudget.incomeCategoryFallback");
  const previousMonthLabel = t("budget.monthBudget.expectedSourcePreviousMonth");
  const delayedLabel = t("budget.monthBudget.expectedDelayed");

  return (
    <article className="budget-total" aria-label={title}>
      <div className="budget-limit-main">
        <h4>{title}</h4>
        {income.status === "partial" ? <span className="budget-chip budget-warn">{t("budget.monthBudget.partialIncome")}</span> : null}
      </div>
      {income.status === "historical" ? (
        <p className="budget-muted">{t("budget.monthBudget.expectedIncomeHistorical")}</p>
      ) : income.status === "unavailable" ? (
        <p className="budget-muted">{t("budget.monthBudget.expectedIncomeUnavailable")}</p>
      ) : income.status === "none" ? (
        <>
          <dl>
            <dt>{totalLabel}</dt>
            <dd>{money(income.total ?? "0")}</dd>
          </dl>
          <p className="budget-muted">{t("budget.monthBudget.expectedIncomeNone")}</p>
        </>
      ) : (
        <>
          {income.total !== null ? (
            <dl>
              <dt>{totalLabel}</dt>
              <dd><strong>{money(income.total)}</strong></dd>
            </dl>
          ) : (
            <p className="budget-muted">{t("budget.monthBudget.partialIncomeMissing")}</p>
          )}
          {income.items.length === 0 ? null : (
            <ul className="budget-entry-list">
              {income.items.map((item, index) => {
                const delayed = item.expected_date !== null && item.expected_date < evaluationDate;
                return (
                  <li key={`${String(index)}-${item.expected_date ?? "none"}`} className="budget-entry">
                    <div className="budget-recurring-main">
                      <span className="budget-entry-text">
                        <CategorySwatch color={categoryColors.get(item.category_id)} />
                        {categoryMap.get(item.category_id) ?? fallbackCategory}
                      </span>
                      <strong className="budget-recurring-amount">{money(item.amount)}</strong>
                    </div>
                    <div className="budget-entry-facts">
                      <span>
                        {item.expected_date === null
                          ? t("budget.monthBudget.expectedDateEmpty")
                          : t("budget.monthBudget.expectedDateOn", { date: item.expected_date })}
                      </span>
                      <span className="budget-chip">{previousMonthLabel}</span>
                      {delayed ? <span className="budget-chip budget-warn">{delayedLabel}</span> : null}
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </>
      )}
      {includesRent ? <p className="budget-muted">{t("budget.monthBudget.expectedIncomeRent")}</p> : null}
    </article>
  );
}

function PassThroughCard({ passThrough, currency, categoryMap, locale }: {
  passThrough: AnalyticsMonthlyBudgetPassThrough;
  currency: string;
  categoryMap: ReadonlyMap<string, string>;
  locale: string;
}) {
  const money = (amount: string) => formatAmount(amount, currency, locale);
  const rentName = categoryMap.get(passThrough.rent_category_id) ?? t("budget.monthBudget.rentLabel");
  const mortgageName = categoryMap.get(passThrough.mortgage_category_id) ?? t("budget.monthBudget.mortgageLabel");
  const title = t("budget.monthBudget.passThroughTitle");
  const expectedRent = passThrough.expected_rent;

  return (
    <article className="budget-total" aria-label={title}>
      <h4>{title}</h4>
      <p className="budget-muted">{rentName} → {mortgageName}</p>
      <dl>
        <dt>{t("budget.monthBudget.rentReceived")}</dt>
        <dd>{money(passThrough.rent_received)}</dd>
        {expectedRent == null || isZero(expectedRent) ? null : (
          <>
            <dt>{t("budget.monthBudget.expectedRent")}</dt>
            <dd>{money(expectedRent)}</dd>
          </>
        )}
        <dt>{t("budget.monthBudget.mortgageDebits")}</dt>
        <dd>{money(passThrough.mortgage_debits)}</dd>
        {isZero(passThrough.mortgage_refunds) ? null : (
          <>
            <dt>{t("budget.monthBudget.mortgageRefunds")}</dt>
            <dd>{money(passThrough.mortgage_refunds)}</dd>
          </>
        )}
        <dt>{t("budget.monthBudget.matchedRent")}</dt>
        <dd>{money(passThrough.matched)}</dd>
        <dt>{t("budget.monthBudget.unappliedRent")}</dt>
        <dd>{money(passThrough.unapplied_rent)}</dd>
        {isZero(passThrough.unapplied_mortgage_refunds) ? null : (
          <>
            <dt>{t("budget.monthBudget.unappliedMortgageRefunds")}</dt>
            <dd>{money(passThrough.unapplied_mortgage_refunds)}</dd>
          </>
        )}
        <dt><strong>{t("budget.monthBudget.uncoveredMortgage")}</strong></dt>
        <dd><strong>{money(passThrough.uncovered_mortgage)}</strong></dd>
      </dl>
      <p className="budget-muted">{t("budget.monthBudget.passThroughNote")}</p>
    </article>
  );
}

type CategorySpend = AnalyticsMonthlyBudget["category_spend"][number];
type LoadedCategories = "pending" | "error" | readonly AnalyticsCategory[];

function isCategoryList(value: LoadedCategories): value is readonly AnalyticsCategory[] {
  return Array.isArray(value);
}

function shownCategorySpend(
  rows: readonly CategorySpend[],
  categories: readonly AnalyticsCategory[],
  locale: string,
  collapsed: ReadonlySet<string>,
): {
  key: string; category_id: string | null; name: string | null; archived: boolean; depth: number;
  has_children: boolean; expenses: string; refunds: string; net_spending: string;
  limit: CategorySpend["limit"]; tree: boolean; one_off: boolean;
}[] {
  const oneOffs = rows.filter((row) => row.one_off === true).map((row, index) => ({
    key: oneOffRowKey(row, index),
    category_id: row.category_id, name: row.name, archived: row.archived, depth: 0, has_children: false,
    expenses: row.expenses, refunds: row.refunds, net_spending: row.net_spending, limit: null,
    tree: false, one_off: true,
  }));
  const regular = rows.filter((row) => row.one_off !== true);
  if (!hasCategoryParents(categories)) {
    return [
      ...regular.map((row, index) => ({
        key: oneOffRowKey(row, index),
        category_id: row.category_id, name: row.name, archived: row.archived, depth: 0, has_children: false,
        expenses: row.expenses, refunds: row.refunds, net_spending: row.net_spending, limit: row.limit,
        tree: false, one_off: false,
      })),
      ...oneOffs,
    ];
  }
  const limits = new Map(regular.map((row) => [row.category_id, row.limit]));
  const treeRows = visibleCategoryRows(groupCategoryTotals(regular, categories, locale), collapsed).map((row) => ({
    key: row.category_id ?? "uncategorised",
    category_id: row.category_id, name: row.name, archived: row.archived, depth: row.depth,
    has_children: row.has_children, expenses: row.expenses, refunds: row.refunds, net_spending: row.net_spending,
    limit: limits.get(row.category_id) ?? null, tree: true, one_off: false,
  }));
  return [...treeRows, ...oneOffs];
}

export function MonthBudgetView({ api, accounts, connections = [], locale, revision, onAccessLoss, onOpenMonth, onChanged,
  readOnly = false, initialMonth, children }: MonthBudgetViewProps) {
  const [period, setPeriod] = useState(initialMonth);
  const [currency, setCurrency] = useState("PLN");
  const [history, setHistory] = useState<6 | 12>(6);
  const [discoveredCurrencies, setDiscoveredCurrencies] = useState<string[]>([]);
  const [serverCurrentMonth, setServerCurrentMonth] = useState<string | null>(null);
  const [manualCode, setManualCode] = useState("");
  const [shown, setShown] = useState<Shown>({ state: "loading" });
  const [categories, setCategories] = useState<LoadedCategories>("pending");
  const [saving, setSaving] = useState(NOT_SAVING);
  // What a failed save was about, if the person had opened something else before the answer came.
  const [missed, setMissed] = useState<string | null>(null);
  const [changes, setChanges] = useState(0);
  const mounted = useRef(true);
  const generation = useRef(0);
  const changesRef = useRef(changes);
  const revisionRef = useRef(revision);
  const categoriesLoadedRev = useRef(-1);
  const categoriesRequest = useRef(0);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    const token = ++generation.current;
    const prevRevision = revisionRef.current;
    revisionRef.current = revision;
    if (prevRevision !== revision) {
      categoriesLoadedRev.current = -1;
      setCategories("pending");
    }
    // After a change made here the month is read again, and what is on the screen stays until then.
    const readAgain = changesRef.current !== changes;
    changesRef.current = changes;
    if (!readAgain) {
      setShown({ state: "loading" });
      setSaving(NOT_SAVING);
    }
    void api.monthlyBudgetCharts(period, currency, history).then((result) => {
      // Run the access barrier before dropping superseded answers so a 401/403/disabled always clears the view.
      if (onAccessLoss(result) || token !== generation.current) return;
      setSaving((current) => {
        const amountChanged = result.ok && current.conflictAmount !== null
          && result.data.budget.month_result?.amount !== current.conflictAmount;
        return {
          ...current,
          busy: false,
          conflictAmount: null,
          notice: amountChanged ? t("budget.monthBudget.resultConflict") : current.notice,
        };
      });
      if (!result.ok) {
        const state = result.status === 400 ? "badRequest" : result.status === 413 ? "limit" : "error";
        setShown({ state });
        return;
      }
      const { budget } = result.data;
      if (period !== undefined && budget.period !== period) {
        setShown({ state: "error" });
        return;
      }
      setServerCurrentMonth(budget.current_month);
      setDiscoveredCurrencies((previous) => monthlyBudgetCurrencies([...budget.available_currencies, ...previous]));
      setShown({ state: "ready", data: result.data });
      // Parent limits already include the subtree. Drawing the table or the charts before the
      // category list arrives would pair that rolled limit with direct spend, or plot leaves as roots.
      if (budget.configuration.status === "ready" && categoriesLoadedRev.current !== revision) {
        const request = ++categoriesRequest.current;
        setCategories("pending");
        void api.categories().then((catResult) => {
          if (onAccessLoss(catResult) || !mounted.current || revision !== revisionRef.current) return;
          if (request !== categoriesRequest.current) return;
          if (!catResult.ok) {
            setCategories("error");
            return;
          }
          categoriesLoadedRev.current = revision;
          setCategories(catResult.data.categories);
        });
      }
    });
    return () => { generation.current += 1; };
  }, [api, period, currency, history, revision, changes, onAccessLoss]);

  // The month is read again after a change, and also when the server knows something newer. Nothing else can be saved
  // until then. What to say about a save belongs to the month where it was made. Only a failure is told in another month,
  // too, with the name of what it is about.
  const save = (request: Promise<BudgetResult<unknown>>, about: string, report: (error: string | null) => Partial<Saving>,
    onSaved?: () => void, reloadOnInvalid = false) => {
    const token = generation.current;
    setSaving({ ...NOT_SAVING, busy: true });
    setMissed(null);
    void request.then((result) => {
      if (onAccessLoss(result) || !mounted.current) return;
      const readAgain = result.ok || RELOAD_ERRORS.has(result.error)
        || (reloadOnInvalid && result.error === ANALYTICS_ERROR.invalidRequest);
      if (token === generation.current) setSaving({ ...NOT_SAVING, busy: readAgain, ...report(result.ok ? null : result.error) });
      else if (!result.ok) setMissed(about);
      if (readAgain) setChanges((count) => count + 1);
      if (result.ok) onSaved?.();
    });
  };
  const saveSettled = (result: AnalyticsMonthResult, amount: string | null) => {
    save(
      api.settleMonth({ period: result.period, currency, amount, expected_settled: result.settled }),
      monthLabel(result.period, locale),
      (error) => {
        if (error === null) return { notice: null };
        if (!RELOAD_ERRORS.has(error)) return { notice: t("budget.main.saveError") };
        return { notice: t("budget.main.conflict"), conflictAmount: amount };
      },
    );
  };
  const saveIncomeMonth = (income: AnalyticsIncomeSuggestion, month: string) => {
    const about = `${formatShortDate(income.posted_on, locale)} · ${formatAmount(income.amount, currency, locale)}`;
    save(api.annotate(incomeMonthRequest(income, month)), about, (error) => ({ answer: { income, month, error } }), onChanged, true);
  };

  const readyPayload = shown.state === "ready" ? shown.data : null;
  const data = readyPayload?.budget ?? null;
  const series = readyPayload?.series ?? null;
  const nav = serverCurrentMonth === null
    ? null
    : { current: serverCurrentMonth, active: data === null ? (period ?? serverCurrentMonth) : data.period };
  const currencies = monthlyBudgetCurrencies(
    [...(data?.available_currencies ?? []), ...discoveredCurrencies, currency],
    accounts,
  );
  const categoryMap = new Map(isCategoryList(categories) ? categories.map((item) => [item.id, item.name]) : []);

  const title = t("budget.monthBudget.title");
  return (
    <section className="budget-month budget-month-dashboard" aria-label={title}>
      <div className="budget-limit-main">
        <h4>{title}</h4>
        {readOnly ? <span className="budget-chip">{t("budget.monthBudget.readOnly")}</span> : null}
      </div>
      <div className="budget-month-dashboard-controls">
        {nav === null ? null : (
          <nav className="budget-month-nav" aria-label={t("budget.monthBudget.month")}>
            <button type="button" aria-label={t("budget.monthBudget.previousMonth")}
              onClick={() => { setPeriod(shiftMonth(nav.active, -1)); }}>◀</button>
            <h3>{monthLabel(nav.active, locale)}</h3>
            <button type="button" aria-label={t("budget.monthBudget.nextMonth")} disabled={nav.active >= nav.current}
              onClick={() => { setPeriod(shiftMonth(nav.active, 1)); }}>▶</button>
          </nav>
        )}
        <div className="budget-range">
          <label>{t("budget.monthBudget.currency")}
            <select name="currency" value={currency} onChange={(event) => { setCurrency(event.currentTarget.value); }}>
              {currencies.map((code) => <option key={code} value={code}>{code}</option>)}
            </select>
          </label>
          <label>{t("budget.monthBudget.chartHistory")}
            <select name="history" value={String(history)} onChange={(event) => {
              setHistory(event.currentTarget.value === "12" ? 12 : 6);
            }}>
              <option value="6">{tPlural("budget.monthBudget.historyMonths", 6)}</option>
              <option value="12">{tPlural("budget.monthBudget.historyMonths", 12)}</option>
            </select>
          </label>
        </div>
      </div>

      {missed === null ? null : <p className="budget-notice" role="alert">{missed} · {t("budget.main.saveError")}</p>}
      {shown.state === "loading" ? <p className="budget-muted" role="status">{t("budget.monthBudget.loading")}</p> : null}
      {shown.state === "badRequest" ? <p className="budget-notice" role="alert">{t("budget.monthBudget.badRequest")}</p> : null}
      {shown.state === "limit" ? (
        <>
          <p className="budget-notice" role="alert">{t("budget.monthBudget.limit")}</p>
          <form className="budget-rule-editor" onSubmit={(event) => {
            event.preventDefault();
            if (validCurrency(manualCode)) setCurrency(manualCode.trim().toUpperCase());
          }}>
            <label>{t("budget.monthBudget.currencyCode")}
              <input type="text" name="manual_currency" autoComplete="off" maxLength={3} value={manualCode}
                onChange={(event) => { setManualCode(event.currentTarget.value); }} />
            </label>
            <button type="submit" disabled={!validCurrency(manualCode)}>{t("budget.monthBudget.applyCurrency")}</button>
          </form>
        </>
      ) : null}
      {shown.state === "error" ? <p className="budget-notice" role="alert">{t("budget.monthBudget.error")}</p> : null}

      <IncomeSuggestions suggestions={data?.income_suggestions ?? []} answer={saving.answer} busy={saving.busy}
        currency={currency} accounts={accounts} connections={connections} categoryMap={categoryMap} locale={locale}
        onAnswer={readOnly ? undefined : saveIncomeMonth} />
      {data === null ? null : (
        <>
          {data.summary === null ? null : (
            <MonthSummary data={data} summary={data.summary} locale={locale}
              settling={readOnly ? undefined : { busy: saving.busy, notice: saving.notice, save: saveSettled }} />
          )}
          <MonthNotices data={data} onOpenMonth={onOpenMonth} />
        </>
      )}
      {children}
      {data === null ? null : (
        <ReadyDashboard data={data} series={series} categoryMap={categoryMap}
          categories={categories} locale={locale} onOpenMonth={onOpenMonth} />
      )}
    </section>
  );
}

/** What can make the figures of the summary incomplete or wrong. It stands directly below them. */
function MonthNotices({ data: { coverage, summary, ...data }, onOpenMonth }: {
  data: AnalyticsMonthlyBudget;
  onOpenMonth: MonthBudgetViewProps["onOpenMonth"];
}) {
  const uncertain = coverage.pending_transfer_rows;
  const truncated = coverage.pending_row_keys_truncated === true;
  return (
    <>
      {coverage.stale_selected_accounts > 0 ? (
        <p className="budget-notice" role="note">
          {t("budget.monthBudget.staleData")} · {tPlural("budget.monthBudget.staleAccounts", coverage.stale_selected_accounts)}
        </p>
      ) : null}
      {summary === null ? null : (
        <>
          {!coverage.has_activity ? (
            <p className="budget-notice" role="status">
              <strong>{t("budget.monthBudget.noStoredData")}</strong> · {t("budget.monthBudget.noStoredDataDetail")}
            </p>
          ) : isZero(summary.start_budget) && isZero(summary.spent) && isZero(summary.remaining) ? (
            <p className="budget-muted" role="status">{t("budget.monthBudget.observedZero")}</p>
          ) : null}
          {uncertain > 0 ? (
            <p className="budget-notice" role="note">
              {tPlural("budget.monthBudget.pendingTransfers", uncertain)}
              {truncated
                ? ` ${t("budget.monthBudget.provisionalTruncated", {
                    shown: coverage.pending_row_keys?.length ?? 500, total: uncertain,
                  })}`
                : ""}
              {" "}
              <button type="button" className="budget-link"
                onClick={() => {
                  onOpenMonth(data.period, data.current_month, {
                    currency: data.currency,
                    provisionalKeys: coverage.pending_row_keys ?? [],
                    provisionalTotal: uncertain,
                    provisionalTruncated: truncated,
                  });
                }}>
                {t("budget.monthBudget.viewTransactions")}
              </button>
            </p>
          ) : null}
          {coverage.transfer_scan_limited ? (
            <p className="budget-notice" role="note">{t("budget.monthBudget.transferScanLimited")}</p>
          ) : null}
        </>
      )}
    </>
  );
}

function CardDebtCard({ cardDebt, locale }: {
  cardDebt: AnalyticsMonthlyBudgetCardDebt;
  locale: string;
}) {
  const cardExposureTitle = t("budget.monthBudget.cardExposureTitle");
  return (
    <article className="budget-total" aria-label={cardExposureTitle}>
      <h4>{cardExposureTitle}</h4>
      <dl>
        <dt>{cardExposureTitle}</dt>
        <dd>
          <strong>
            {cardDebt.amount === null
              ? labelOf(MONTH_BUDGET_CARD_STATUS_KEYS, cardDebt.status)
              : formatAmount(cardDebt.amount, cardDebt.currency, locale)}
          </strong>
          {cardDebt.amount !== null && cardDebt.status === "partial" ? (
            <span className="budget-muted">
              {" · "}
              {labelOf(MONTH_BUDGET_CARD_STATUS_KEYS, cardDebt.status)}
            </span>
          ) : null}
        </dd>
        {cardDebt.as_of_date !== null ? (
          <>
            <dt>{t("budget.monthBudget.cardExposureAsOfLabel")}</dt>
            <dd>{cardDebt.as_of_date}</dd>
          </>
        ) : null}
      </dl>
      <p className="budget-muted">
        {cardDebt.status === "available"
          ? t("budget.monthBudget.cardExposureCalculatedNote")
          : cardDebt.status === "partial"
            ? t("budget.monthBudget.cardExposurePartialNote")
            : t("budget.monthBudget.cardExposureNote")}
      </p>
    </article>
  );
}

function ReadyDashboard({ data, series, categoryMap, categories, locale, onOpenMonth }: {
  data: AnalyticsMonthlyBudget;
  series: AnalyticsMonthlyBudgetSeries | null;
  categoryMap: ReadonlyMap<string, string>;
  categories: LoadedCategories;
  locale: string;
  onOpenMonth: (month: string, serverCurrentMonth: string, options?: OpenMonthOptions) => void;
}) {
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(() => new Set());
  const toggleCategory = (id: string) => {
    setCollapsed((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };
  const money = (amount: string) => formatAmount(amount, data.currency, locale);
  const ledgerStamp = when(data.coverage.ledger_as_of, locale);
  const categoryColors = buildCategoryColors(isCategoryList(categories) ? categories : []);
  const spendingAndLimitsTitle = t("budget.monthBudget.spendingAndLimits");
  const cardDebt: AnalyticsMonthlyBudgetCardDebt = data.card_debt ?? {
    status: data.card_exposure.status,
    amount: data.card_exposure.amount,
    currency: data.currency,
    as_of_date: data.card_exposure.as_of_date,
  };
  const uncategorisedLabel = t("budget.monthBudget.uncategorised");
  const unknownCategoryLabel = t("budget.monthBudget.unknownCategory");
  const archivedText = t("budget.monthBudget.archived");
  const oneOffTagText = t("budget.monthBudget.oneOffTag");
  const noLimitText = t("budget.monthBudget.noLimit");

  return (
    <>
      <ul className="budget-facts">
        <li>{t("budget.monthBudget.evaluatedFor", { date: data.evaluation_date, timezone: data.evaluation_timezone })}</li>
        <li>
          {ledgerStamp === null
            ? t("budget.monthBudget.ledgerAsOfEmpty")
            : t("budget.monthBudget.ledgerAsOfDate", { date: ledgerStamp })}
        </li>
      </ul>
      <div className="budget-month-basis">
        <span>{t("budget.monthBudget.purchaseDateBasis", { cutoff: data.cutoff })}</span>
        {" · "}
        <button type="button" className="budget-link"
          onClick={() => { onOpenMonth(data.period, data.current_month, { currency: data.currency }); }}>
          {t("budget.monthBudget.viewTransactions")}
        </button>
        {data.coverage.purchase_date_fallback_count > 0 ? (
          <span className="budget-muted">
            {" · "}
            {tPlural("budget.monthBudget.purchaseDateFallback", data.coverage.purchase_date_fallback_count)}
          </span>
        ) : null}
      </div>

      {data.configuration.status === "unconfigured" || data.summary === null || data.expected_income === null || data.pace === null ? (
        <>
          <p className="budget-notice" role="status">{t("budget.monthBudget.unconfigured")}</p>
          <div className="budget-totals">
            <CardDebtCard cardDebt={cardDebt} locale={locale} />
          </div>
        </>
      ) : (
        <>
          <div className="budget-totals">
            <ExpectedIncomeCard income={data.expected_income} includesRent={isPositiveDecimal(data.pass_through?.expected_rent ?? "0")}
              currency={data.currency}
              evaluationDate={data.evaluation_date} categoryMap={categoryMap} categoryColors={categoryColors}
              locale={locale} />

            {data.pass_through === null ? null : (
              <PassThroughCard passThrough={data.pass_through} currency={data.currency}
                categoryMap={categoryMap} locale={locale} />
            )}

            <CardDebtCard cardDebt={cardDebt} locale={locale} />
          </div>

          <section className="budget-entries" aria-label={spendingAndLimitsTitle}>
            <h4>{spendingAndLimitsTitle}</h4>
            {categories === "pending" ? <p className="budget-muted" role="status">{t("budget.monthBudget.categoriesLoading")}</p> : null}
            {categories === "error" ? <p className="budget-notice" role="alert">{t("budget.monthBudget.categoriesError")}</p> : null}
            {isCategoryList(categories) && data.category_spend.length === 0 ? (
              <p className="budget-muted">{t("budget.monthBudget.noExpenses")}</p>
            ) : null}
            {isCategoryList(categories) && data.category_spend.length > 0 ? (
              <div className="budget-table-wrap" role="region" aria-label={spendingAndLimitsTitle} tabIndex={0}>
                <table className="budget-month-dashboard-table">
                  <thead>
                    <tr>
                      <th scope="col">{t("budget.monthBudget.category")}</th>
                      <th scope="col">{t("budget.monthBudget.expenses")}</th>
                      <th scope="col">{t("budget.monthBudget.refunds")}</th>
                      <th scope="col">{t("budget.monthBudget.netSpending")}</th>
                      <th scope="col">{t("budget.monthBudget.limitColumn")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {shownCategorySpend(data.category_spend, categories, locale, collapsed).map((row) => {
                      const oneOff = row.one_off;
                      const label = oneOff
                        ? (row.name ?? uncategorisedLabel)
                        : row.category_id === null
                          ? uncategorisedLabel
                          : (row.name ?? categoryMap.get(row.category_id) ?? unknownCategoryLabel);
                      const categoryId = row.category_id;
                      const closed = categoryId !== null && collapsed.has(categoryId);
                      const rowClass = [
                        row.tree ? `budget-tree-depth-${String(row.depth)}` : "",
                        oneOff ? "budget-one-off" : categoryId === null ? "is-uncategorised" : "",
                      ].filter(Boolean).join(" ") || undefined;
                      return (
                        <tr key={row.key} data-depth={row.tree ? row.depth : undefined} className={rowClass}>
                          <th scope="row">
                            <span className="budget-tree-cell">
                              {row.tree ? (
                                row.has_children && categoryId !== null ? (
                                  <button type="button" className="budget-tree-toggle" aria-expanded={!closed}
                                    aria-label={closed
                                      ? t("budget.monthBudget.expandCategory", { name: label })
                                      : t("budget.monthBudget.collapseCategory", { name: label })}
                                    onClick={() => { toggleCategory(categoryId); }}>
                                    {closed ? "▸" : "▾"}
                                  </button>
                                ) : (
                                  <span className="budget-tree-spacer" aria-hidden="true" />
                                )
                              ) : null}
                              <CategorySwatch color={oneOff ? oneOffCategoryColor(categoryColors, categoryId) : categoryColors.get(categoryId)} />
                              <span className="budget-tree-label">
                                {label}
                                {oneOff ? <small className="budget-one-off-tag">{oneOffTagText}</small> : null}
                                {row.archived ? <small className="budget-muted"> ({archivedText})</small> : null}
                              </span>
                            </span>
                          </th>
                          <td>{money(row.expenses)}</td>
                          <td>{money(row.refunds)}</td>
                          <td><strong>{money(row.net_spending)}</strong></td>
                          <td>
                            {row.limit === null ? noLimitText : (
                              <div className="budget-month-limit-cell">
                                <span className="budget-chip budget-limit-status" data-status={row.limit.status}>
                                  {labelOf(MONTH_BUDGET_LIMIT_STATUS_KEYS, row.limit.status)}
                                </span>
                                <div className="budget-limit-meter">
                                  <progress value={clampPercentString(row.limit.percent_used_floor)} max={100} aria-label={label} />
                                  <span>
                                    {t("budget.monthBudget.limitUsed", {
                                      limit: money(row.limit.monthly_limit),
                                      percent: row.limit.percent_used_floor,
                                    })}
                                  </span>
                                </div>
                                <div className="budget-entry-facts">
                                  {isZero(row.limit.over_by) ? (
                                    <span>{t("budget.monthBudget.limitRemaining", { amount: money(row.limit.remaining) })}</span>
                                  ) : (
                                    <span className="budget-warn">
                                      {t("budget.monthBudget.limitOverBy", { amount: money(row.limit.over_by) })}
                                    </span>
                                  )}
                                  <span>{t("budget.monthBudget.warningAt", { percent: row.limit.warning_percent })}</span>
                                </div>
                              </div>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ) : null}
          </section>

          {series === null || !isCategoryList(categories) ? null : (
            <MonthBudgetCharts budget={data} series={series} categories={categories} locale={locale} />
          )}
        </>
      )}
    </>
  );
}
