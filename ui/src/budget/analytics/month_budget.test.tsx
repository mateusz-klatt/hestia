// Synthetic data only: no real account, category, amount or bank values.
import { act } from "react";
import type { ReactNode } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadLocale, tPlural } from "../../i18n";
import en from "../../i18n/locales/en";
import pl from "../../i18n/locales/pl";
import type { BudgetApi, BudgetResult } from "../api";
import { account } from "../fixtures";
import { categoryList, monthForecastDays, monthForecastOf, monthForecastPayment, monthlyBudgetCategoryLimit,
  monthlyBudgetCategorySpend, monthlyBudgetChartsOf, monthlyBudgetExpectedIncome, monthlyBudgetPace,
  monthResultOf, monthlyBudgetPassThrough, monthlyBudgetSeriesOf } from "./fixtures";
import { ANALYTICS_ERROR, MONTH_BUDGET_CARD_STATUS_KEYS, MONTH_BUDGET_LIMIT_STATUS_KEYS } from "./model";
import type { AnalyticsCategory, AnalyticsMonthSettlement, AnalyticsMonthlyBudgetCharts } from "./model";
import { MonthBudgetView } from "./month_budget";
import type { MonthBudgetViewProps } from "./month_budget";
import { alignDecimals, buildCategoryChartModel, buildYScale, formatTickDecimal } from "./month_budget_charts";

const accounts = [account({
  id: "acc-1",
  display: { product: "Synthetic Main", currency: "PLN", masked_suffix: "0001", source: "offline_import", observed_at: 1, imported_at: 2 },
  observed_balance_currencies: ["EUR"],
})];

type AccessResult = { ok: boolean; status?: number; error?: string };

function ok<T>(data: T): BudgetResult<T> { return { ok: true, data }; }
function fail<T>(status: number, error: string): BudgetResult<T> { return { ok: false, status, error }; }
function deferred<T>(): { promise: Promise<BudgetResult<T>>; resolve: (result: BudgetResult<T>) => void } {
  let resolve: (result: BudgetResult<T>) => void = () => undefined;
  const promise = new Promise<BudgetResult<T>>((settle) => { resolve = settle; });
  return { promise, resolve };
}

function fakeApi() {
  return {
    monthlyBudgetCharts: vi.fn<BudgetApi["monthlyBudgetCharts"]>().mockResolvedValue(ok(monthlyBudgetChartsOf())),
    categories: vi.fn<BudgetApi["categories"]>().mockResolvedValue(ok({ categories: [
      ...categoryList,
      { id: "cat-salary", name: "Synthetic Salary", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
      { id: "cat-rent", name: "Synthetic Rent", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
      { id: "cat-mortgage", name: "Synthetic Mortgage", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
      { id: "cat-lookup", name: "Synthetic Lookup", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
    ] })),
    settleMonth: vi.fn<BudgetApi["settleMonth"]>(),
    annotate: vi.fn<BudgetApi["annotate"]>(),
  } satisfies MonthBudgetViewProps["api"];
}

let host: HTMLElement;
let root: Root;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => { root.unmount(); await Promise.resolve(); });
  host.remove();
  await loadLocale("en");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function settle(): Promise<void> {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
}

async function show(
  api: MonthBudgetViewProps["api"],
  options: {
    readOnly?: boolean;
    locale?: string;
    revision?: number;
    onAccessLoss?: (result: AccessResult) => boolean;
    onOpenMonth?: (month: string, cutoff?: string) => void;
    children?: ReactNode;
  } = {},
): Promise<void> {
  const locale = options.locale ?? "en-US";
  await loadLocale(locale.toLowerCase().startsWith("pl") ? "pl" : "en");
  await act(async () => {
    root.render(
      <MonthBudgetView
        api={api}
        accounts={accounts}
        locale={locale}
        revision={options.revision ?? 0}
        onAccessLoss={options.onAccessLoss ?? (() => false)}
        onOpenMonth={options.onOpenMonth ?? (() => undefined)}
        readOnly={options.readOnly}
      >
        {options.children}
      </MonthBudgetView>,
    );
    await Promise.resolve();
  });
  await settle();
}

function currencySelect(): HTMLSelectElement {
  const element = host.querySelector<HTMLSelectElement>('select[name="currency"]');
  if (element === null) throw new Error("Missing currency select");
  return element;
}

function historySelect(): HTMLSelectElement {
  const element = host.querySelector<HTMLSelectElement>('select[name="history"]');
  if (element === null) throw new Error("Missing history select");
  return element;
}

function button(label: string): HTMLButtonElement {
  const found = [...host.querySelectorAll("button")].find((item) => item.textContent === label);
  if (found === undefined) throw new Error(`Missing button ${label}`);
  return found;
}

function labelledButton(label: string): HTMLButtonElement {
  const found = host.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`);
  if (found === null) throw new Error(`Missing button aria-label=${label}`);
  return found;
}

function textButton(text: string): HTMLButtonElement {
  const found = [...host.querySelectorAll("button")].find((button) => button.textContent === text);
  if (found === undefined) throw new Error(`Missing button ${text}`);
  return found;
}

async function click(element: HTMLElement): Promise<void> {
  await act(async () => { element.click(); await Promise.resolve(); });
  await settle();
}

async function chooseCurrency(code: string): Promise<void> {
  const select = currencySelect();
  await act(async () => {
    select.value = code;
    select.dispatchEvent(new Event("change", { bubbles: true }));
    await Promise.resolve();
  });
  await settle();
}

async function chooseHistory(value: "6" | "12"): Promise<void> {
  const select = historySelect();
  await act(async () => {
    select.value = value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
    await Promise.resolve();
  });
  await settle();
}

function assertBoundedSvgCoordinates(svg: SVGSVGElement): void {
  const viewBox = svg.getAttribute("viewBox")?.split(" ").map(Number) ?? [];
  expect(viewBox).toHaveLength(4);
  const maxX = viewBox[2] ?? 0;
  const maxY = viewBox[3] ?? 0;
  for (const el of svg.querySelectorAll("rect, line, circle")) {
    for (const attr of ["x", "x1", "x2", "cx", "width"]) {
      const raw = el.getAttribute(attr);
      if (raw !== null) {
        const val = Number(raw);
        expect(Number.isFinite(val)).toBe(true);
        expect(val).toBeGreaterThanOrEqual(0);
        expect(val).toBeLessThanOrEqual(maxX);
      }
    }
    for (const attr of ["y", "y1", "y2", "cy", "height"]) {
      const raw = el.getAttribute(attr);
      if (raw !== null) {
        const val = Number(raw);
        expect(Number.isFinite(val)).toBe(true);
        expect(val).toBeGreaterThanOrEqual(0);
        expect(val).toBeLessThanOrEqual(maxY);
      }
    }
  }
  for (const poly of svg.querySelectorAll("polyline")) {
    const pts = (poly.getAttribute("points") ?? "").trim().split(/\s+/);
    for (const pair of pts) {
      const [xs, ys] = pair.split(",").map(Number);
      expect(Number.isFinite(xs)).toBe(true);
      expect(Number.isFinite(ys)).toBe(true);
      expect(xs).toBeGreaterThanOrEqual(0);
      expect(xs).toBeLessThanOrEqual(maxX);
      expect(ys).toBeGreaterThanOrEqual(0);
      expect(ys).toBeLessThanOrEqual(maxY);
    }
  }
}

describe("MonthBudgetView", () => {
  it("keeps identical i18n keys in English and Polish and pluralizes Polish counts", async () => {
    const budgetEnKeys = Object.keys(en).filter((k) => k.startsWith("budget.monthBudget.")).sort();
    const budgetPlKeys = Object.keys(pl).filter((k) => k.startsWith("budget.monthBudget.")).sort();
    expect(budgetPlKeys).toEqual(budgetEnKeys);
    expect(Object.values(MONTH_BUDGET_LIMIT_STATUS_KEYS).every((k) => k in pl)).toBe(true);
    expect(Object.values(MONTH_BUDGET_CARD_STATUS_KEYS).every((k) => k in pl)).toBe(true);

    await loadLocale("en");
    expect(tPlural("budget.monthBudget.staleAccounts", 1)).toBe("1 stale account");
    expect(tPlural("budget.monthBudget.staleAccounts", 2)).toBe("2 stale accounts");
    expect(tPlural("budget.monthBudget.pendingTransfers", 1)).toContain("1 entry with uncertain classification is included");
    expect(tPlural("budget.monthBudget.pendingTransfers", 2)).toContain("2 entries with uncertain classification are included");
    expect(tPlural("budget.monthBudget.purchaseDateFallback", 1)).toBe("1 debit used posting date because purchase date was absent.");
    expect(tPlural("budget.monthBudget.purchaseDateFallback", 3)).toBe("3 debits used posting date because purchase date was absent.");
    expect(tPlural("budget.monthBudget.historyMonths", 6)).toBe("6 months");

    await loadLocale("pl");
    expect(tPlural("budget.monthBudget.staleAccounts", 1)).toBe("1 nieaktualne konto");
    expect(tPlural("budget.monthBudget.staleAccounts", 2)).toBe("2 nieaktualne konta");
    expect(tPlural("budget.monthBudget.staleAccounts", 5)).toBe("5 nieaktualnych kont");
    expect(tPlural("budget.monthBudget.staleAccounts", 12)).toBe("12 nieaktualnych kont");
    expect(tPlural("budget.monthBudget.staleAccounts", 22)).toBe("22 nieaktualne konta");
    expect(tPlural("budget.monthBudget.pendingTransfers", 1)).toContain("1 pozycję o niepewnej klasyfikacji");
    expect(tPlural("budget.monthBudget.pendingTransfers", 2)).toContain("2 pozycje o niepewnej klasyfikacji");
    expect(tPlural("budget.monthBudget.pendingTransfers", 5)).toContain("5 pozycji o niepewnej klasyfikacji");
    expect(tPlural("budget.monthBudget.purchaseDateFallback", 1)).toContain("1 wydatku");
    expect(tPlural("budget.monthBudget.purchaseDateFallback", 2)).toContain("2 wydatków");
    expect(tPlural("budget.monthBudget.historyMonths", 6)).toBe("6 miesięcy");
    expect(tPlural("budget.monthBudget.historyMonths", 12)).toBe("12 miesięcy");
  });

  it.each([
    { locale: "pl-PL", label: "Budżet z wpływów", window: "20 paź – 19 lis" },
    { locale: "en-US", label: "Budget received", window: "20 Oct – 19 Nov" },
  ])("shows the configured income window in the $locale budget label", async ({ locale, label, window }) => {
    const api = fakeApi();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      configuration: {
        status: "ready", source: "bootstrap",
        income_window: { start: "2026-10-20", end: "2026-11-19", start_day: 20 },
      },
    })));
    await show(api, { locale });

    const term = [...host.querySelectorAll("dt")].find((item) => item.textContent.startsWith(label));
    expect(term?.textContent).toBe(`${label} (${window})`);
  });

  it("omits the income window from the budget label when it is not configured", async () => {
    const api = fakeApi();
    await show(api, { locale: "pl-PL" });

    const term = [...host.querySelectorAll("dt")].find((item) => item.textContent.startsWith("Budżet z wpływów"));
    expect(term?.textContent).toBe("Budżet z wpływów");
    expect(term?.querySelector("small")).toBeNull();
  });

  it("shows loading state initially and hides month navigation until server current_month arrives", async () => {
    const pending = deferred<AnalyticsMonthlyBudgetCharts>();
    const api = fakeApi();
    api.monthlyBudgetCharts.mockReturnValueOnce(pending.promise);
    await act(async () => {
      root.render(
        <MonthBudgetView api={api} accounts={accounts} locale="en-US"
          revision={0} onAccessLoss={() => false} onOpenMonth={() => undefined} />,
      );
      await Promise.resolve();
    });
    expect(host.querySelector('[role="status"]')?.textContent).toBe("Loading monthly budget…");
    expect(host.querySelector(".budget-month-nav")).toBeNull();
    expect(api.monthlyBudgetCharts).toHaveBeenCalledWith(undefined, "PLN", 6);

    await act(async () => { pending.resolve(ok(monthlyBudgetChartsOf())); await Promise.resolve(); });
    await settle();
    expect(host.querySelector('[role="status"]')).toBeNull();
    expect(host.querySelector(".budget-month-nav h3")?.textContent).toBe("November 2026");
  });

  it("keeps the accounts between the summary and the details, also while a month loads", async () => {
    const pending = deferred<AnalyticsMonthlyBudgetCharts>();
    const api = fakeApi();
    api.monthlyBudgetCharts.mockReturnValueOnce(pending.promise);
    await act(async () => {
      root.render(
        <MonthBudgetView api={api} accounts={accounts} locale="en-US"
          revision={0} onAccessLoss={() => false} onOpenMonth={() => undefined}>
          <p id="where">Synthetic accounts</p>
        </MonthBudgetView>,
      );
      await Promise.resolve();
    });
    const where = host.querySelector("#where");
    expect(where).not.toBeNull();
    expect(host.querySelector(".budget-summary")).toBeNull();

    await act(async () => { pending.resolve(ok(monthlyBudgetChartsOf())); await Promise.resolve(); });
    await settle();
    expect(host.querySelector("#where")).toBe(where);
    expect(where?.previousElementSibling?.className).toBe("budget-summary");
    expect(where?.nextElementSibling?.className).toBe("budget-facts");
  });

  it("renders unconfigured state without summary, pace, category tables, or charts, and handles missing ledger timestamp", async () => {
    const api = fakeApi();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      configuration: { status: "unconfigured", source: "none" },
      coverage: {
        ledger_as_of: null,
        stale_selected_accounts: 1,
        purchase_date_fallback_count: 0,
        pending_transfer_rows: 0,
        transfer_scan_limited: false,
        provisional: false,
        has_activity: false,
      },
      summary: null,
      expected_income: null,
      pace: null,
      category_spend: [],
      pass_through: null,
    }, null)));
    await show(api);

    expect(api.categories).not.toHaveBeenCalled();
    expect(host.textContent).toContain("Monthly budget is not configured yet");
    expect(host.textContent).toContain("No synced ledger data yet");
    expect(host.textContent).toContain("Data may be out of date · 1 stale account");
    expect(host.textContent).not.toContain("No stored data");
    expect(host.textContent).not.toContain("Budget received");
    expect(host.querySelector("table")).toBeNull();
    expect(host.querySelector("svg")).toBeNull();

    // Defensive check if ready configuration arrives with missing sections or null series.
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      configuration: { status: "ready", source: "bootstrap" },
      summary: null,
      expected_income: null,
      pace: null,
    }, null)));
    await show(api, { revision: 1 });
    expect(host.textContent).toContain("Monthly budget is not configured yet");

    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      configuration: { status: "ready", source: "bootstrap" },
      expected_income: null,
      pace: null,
    }, null)));
    await show(api, { revision: 2 });
    expect(host.textContent).toContain("Monthly budget is not configured yet");

    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      configuration: { status: "ready", source: "bootstrap" },
      pace: null,
    }, null)));
    await show(api, { revision: 3 });
    expect(host.textContent).toContain("Monthly budget is not configured yet");

    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({}, null)));
    await show(api, { revision: 4 });
    expect(host.querySelector(".budget-month-charts")).toBeNull();
  });

  it("distinguishes no stored rows from observed zero", async () => {
    const api = fakeApi();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      coverage: {
        ledger_as_of: 1_795_345_200,
        stale_selected_accounts: 0,
        purchase_date_fallback_count: 0,
        pending_transfer_rows: 0,
        transfer_scan_limited: false,
        provisional: false,
        has_activity: false,
      },
      summary: { start_budget: "0", spent: "0", remaining: "0" },
      pace: monthlyBudgetPace({ status: "no_budget", budget: "0", daily_rate: null, projected_month_spend: null }),
      category_spend: [],
    }, {
      daily: [{ date: "2026-11-01", cumulative_spent: "0" }],
      months: [
        { period: "2026-11", has_activity: false, is_current_month: true, income_estimate_partial: false,
          provisional: false, start_budget: "0", spent: "0", categories: [] },
      ],
      category_labels: [],
    })));
    await show(api);

    expect(host.textContent).toContain("No stored data");
    expect(host.textContent).not.toContain("zero net budget impact");
    expect(host.querySelectorAll("svg")).toHaveLength(3);
    for (const svg of host.querySelectorAll("svg")) assertBoundedSvgCoordinates(svg);

    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      coverage: {
        ledger_as_of: 1_795_345_200,
        stale_selected_accounts: 0,
        purchase_date_fallback_count: 0,
        pending_transfer_rows: 0,
        transfer_scan_limited: false,
        provisional: false,
        has_activity: true,
      },
      summary: { start_budget: "0", spent: "0", remaining: "0" },
      pace: monthlyBudgetPace({ status: "no_budget", budget: "0", daily_rate: null, projected_month_spend: null }),
      category_spend: [],
    }, {
      daily: [{ date: "2026-11-01", cumulative_spent: "0" }],
      months: [
        { period: "2026-11", has_activity: true, is_current_month: true, income_estimate_partial: false,
          provisional: false, start_budget: "0", spent: "0", categories: [] },
      ],
      category_labels: [],
    })));
    await show(api, { revision: 1 });

    expect(host.textContent).toContain("Transactions are stored for this month with zero net budget impact.");
    expect(host.textContent).toContain("No category spending recorded in this month.");
    expect(host.textContent).toContain("0.00 PLN");
  });

  it("does not show no stored data when early window income funds a month with no category rows", async () => {
    const api = fakeApi();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      configuration: {
        status: "ready", source: "bootstrap",
        income_window: { start: "2026-10-20", end: "2026-11-19", start_day: 20 },
      },
      coverage: {
        ledger_as_of: 1_795_345_200,
        stale_selected_accounts: 0,
        purchase_date_fallback_count: 0,
        pending_transfer_rows: 0,
        transfer_scan_limited: false,
        provisional: false,
        has_activity: true,
      },
      summary: { start_budget: "5000", spent: "0", remaining: "5000" },
      pace: monthlyBudgetPace({
        status: "no_positive_pace", budget: "5000", daily_rate: null, projected_month_spend: null,
      }),
      category_spend: [],
    }, {
      daily: [{ date: "2026-11-01", cumulative_spent: "0" }],
      months: [
        { period: "2026-11", has_activity: true, is_current_month: true, income_estimate_partial: false,
          provisional: false, start_budget: "5000", spent: "0", categories: [] },
      ],
      category_labels: [],
    })));
    await show(api);

    expect(host.textContent).not.toContain("No stored data");
    expect(host.textContent).toContain("5,000.00 PLN");
    expect(host.textContent).toContain("No category spending recorded in this month.");
  });

  it.each([
    { status: 400, error: ANALYTICS_ERROR.invalidRequest, alert: en["budget.monthBudget.badRequest"] },
    { status: 404, error: "budget_analytics_disabled", alert: en["budget.monthBudget.error"] },
    { status: 409, error: "budget_requires_sqlite_users", alert: en["budget.monthBudget.error"] },
    { status: 413, error: ANALYTICS_ERROR.limit, alert: en["budget.monthBudget.limit"] },
    { status: 500, error: "budget_internal_error", alert: en["budget.monthBudget.error"] },
    { status: 503, error: "budget_unavailable", alert: en["budget.monthBudget.error"] },
  ])("clears stale loaded data and shows fixed alert on $status ($error)", async ({ status, error, alert }) => {
    const api = fakeApi();
    api.monthlyBudgetCharts
      .mockResolvedValueOnce(ok(monthlyBudgetChartsOf({
        available_currencies: ["PLN", "EUR"],
        summary: { start_budget: "8888", spent: "1234", remaining: "7654" },
        pass_through: monthlyBudgetPassThrough(),
      })))
      .mockResolvedValueOnce({ ok: false, status, error });
    await show(api);

    expect(host.textContent).toContain("8,888.00 PLN");
    expect(host.textContent).toContain("Synthetic Food");
    expect(host.textContent).toContain("Rent and mortgage");
    expect(host.querySelectorAll("svg")).toHaveLength(3);

    await chooseCurrency("EUR");
    expect(api.monthlyBudgetCharts).toHaveBeenLastCalledWith(undefined, "EUR", 6);
    expect(host.querySelector('[role="alert"]')?.textContent).toBe(alert);
    expect(host.textContent).not.toContain(error);
    expect(host.textContent).not.toContain("8,888.00");
    expect(host.textContent).not.toContain("Synthetic Food");
    expect(host.textContent).not.toContain("Rent and mortgage");
    expect(host.querySelector("table")).toBeNull();
    expect(host.querySelector("svg")).toBeNull();
  });

  it("handles 404 budget_analytics_disabled, 409 conflict, and 503 unavailable on initial load", async () => {
    for (const [status, error] of [
      [404, "budget_analytics_disabled"],
      [409, "budget_requires_sqlite_users"],
      [503, "budget_analytics_unavailable"],
    ] as const) {
      const api = fakeApi();
      api.monthlyBudgetCharts.mockResolvedValueOnce({ ok: false, status, error });
      await show(api);
      expect(host.querySelector('[role="alert"]')?.textContent).toBe(en["budget.monthBudget.error"]);
      expect(host.textContent).not.toContain(error);
      expect(host.querySelector("table")).toBeNull();
    }
  });

  it("recovers from 413 using manual currency code or history toggle and rejects invalid manual submits", async () => {
    const api = fakeApi();
    api.monthlyBudgetCharts
      .mockResolvedValueOnce({ ok: false, status: 413, error: ANALYTICS_ERROR.limit })
      .mockResolvedValueOnce(ok(monthlyBudgetChartsOf({ currency: "CHF", available_currencies: ["PLN", "CHF"] })))
      .mockResolvedValueOnce({ ok: false, status: 413, error: ANALYTICS_ERROR.limit })
      .mockResolvedValueOnce(ok(monthlyBudgetChartsOf({ currency: "CHF", available_currencies: ["PLN", "CHF"] })));
    await show(api);

    expect(host.querySelector('[role="alert"]')?.textContent).toBe(en["budget.monthBudget.limit"]);
    const form = host.querySelector<HTMLFormElement>("form.budget-rule-editor");
    const input = host.querySelector<HTMLInputElement>('input[name="manual_currency"]');
    if (form === null || input === null) throw new Error("Missing manual currency form");

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, "12");
      input.dispatchEvent(new Event("input", { bubbles: true }));
      await Promise.resolve();
    });
    await act(async () => { form.requestSubmit(); await Promise.resolve(); });
    expect(api.monthlyBudgetCharts).toHaveBeenCalledTimes(1);

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, "chf");
      input.dispatchEvent(new Event("input", { bubbles: true }));
      await Promise.resolve();
    });
    await click(button("Apply currency"));
    expect(api.monthlyBudgetCharts).toHaveBeenLastCalledWith(undefined, "CHF", 6);
    expect(host.textContent).toContain("5,000.00 CHF");

    // Switching to 12 months hits 413 -> switching back to 6 recovers.
    await chooseHistory("12");
    expect(host.querySelector('[role="alert"]')?.textContent).toBe(en["budget.monthBudget.limit"]);
    await chooseHistory("6");
    expect(api.monthlyBudgetCharts).toHaveBeenLastCalledWith(undefined, "CHF", 6);
    expect(host.querySelector('[role="alert"]')).toBeNull();
  });

  it("renders booked vs expected income, provisional warnings, partial income warnings, the forecast and charts", async () => {
    const api = fakeApi();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      available_currencies: ["PLN", "EUR"],
      coverage: {
        ledger_as_of: 1_795_345_200,
        stale_selected_accounts: 2,
        purchase_date_fallback_count: 1,
        pending_transfer_rows: 2,
        transfer_scan_limited: true,
        provisional: true,
        has_activity: true,
      },
      summary: { start_budget: "5000", spent: "3500", remaining: "1500" },
      expected_income: monthlyBudgetExpectedIncome({
        status: "partial",
        total: "2500",
        items: [
          { category_id: "cat-salary", amount: "1500", expected_date: "2026-11-15", source: "previous_month" },
          { category_id: "cat-unknown-inc", amount: "1000", expected_date: null, source: "previous_month" },
        ],
      }),
      pace: monthlyBudgetPace({ basis: "received_plus_expected", budget: "7500" }),
      forecast: monthForecastOf({
        status: "runs_out",
        budget: "7500",
        expected_income: "2500",
        spent: "3500",
        month_end: { spent: "11500", remaining: "-4000" },
        runs_out_on: "2026-11-26",
        days: monthForecastDays(3500, 1000),
      }),
    }, {
      daily: Array.from({ length: 22 }, (_, i) => ({
        date: `2026-11-${String(i + 1).padStart(2, "0")}`,
        cumulative_spent: i === 2 ? "-50" : i === 21 ? "3500" : String(i * 100),
      })),
    })));
    await show(api, { children: "Synthetic accounts panel" });

    expect(host.textContent).toContain("1 debit used posting date because purchase date was absent.");
    // The warnings stand directly below the figures they are about.
    const order = [
      "Available on accounts now",
      "Data may be out of date · 2 stale accounts",
      "Provisional totals. 2 entries with uncertain classification are included.",
      "Own-transfer detection reached its scan limit",
      "Synthetic accounts panel",
    ].map((text) => host.textContent.indexOf(text));
    expect(order).not.toContain(-1);
    expect(order).toEqual([...order].sort((a, b) => a - b));
    const remaining = host.querySelector('[aria-label="Remaining now"]');
    expect(remaining?.querySelector(".budget-chip")?.textContent).toBe("Provisional totals");
    expect(remaining?.textContent).toContain("1,500.00 PLN");
    expect(remaining?.textContent).toContain("Budget received5,000.00 PLN");
    expect(remaining?.textContent).toContain("Spent to date3,500.00 PLN");
    expect(host.querySelector("progress")?.value).toBe(70);

    const expectedCard = host.querySelector('[aria-label="Expected income"]');
    expect(expectedCard?.textContent).toContain("Partial income evidence");
    expect(expectedCard?.textContent).toContain("2,500.00 PLN");
    expect(expectedCard?.textContent).toContain("Synthetic Salary");
    expect(expectedCard?.textContent).toContain("Income category");
    expect(expectedCard?.textContent).toContain("Expected 2026-11-15");
    expect(expectedCard?.textContent).toContain("Delayed");
    expect(expectedCard?.textContent).toContain("Combined estimate (no expected date)");

    const forecast = host.querySelector('[aria-label="Forecast for the month end"]');
    expect([...(forecast?.querySelectorAll(".budget-chip") ?? [])].map((chip) => chip.textContent))
      .toEqual(["Provisional totals", "Partial income evidence"]);
    expect(forecast?.querySelector(".budget-headline")?.textContent).toBe("⚠ −4,000.00 PLN");
    expect(forecast?.textContent).toContain("At this pace the budget runs out around day 26.");

    // Chart 1 renders booked budget line, expected-inclusive budget line, pace extension, exhaustion marker, and refund dip!
    const dailyChart = host.querySelector('[aria-label="Cumulative spending · PLN"]');
    expect(dailyChart?.querySelector(".budget-chart-booked-line")).not.toBeNull();
    expect(dailyChart?.querySelector(".budget-chart-expected-line")).not.toBeNull();
    expect(dailyChart?.querySelector(".budget-chart-pace-line")).not.toBeNull();
    const runsOut = dailyChart?.querySelector(".budget-chart-exhaustion");
    expect(runsOut?.textContent).toContain("26");
    // It is reached where the spending meets the budget with the expected income, not the one received so far.
    const budgetLine = dailyChart?.querySelector(".budget-chart-expected-line")?.getAttribute("y1");
    expect(runsOut?.querySelector("circle")?.getAttribute("cy")).toBe(budgetLine);
    expect(dailyChart?.querySelector(".budget-chart-booked-line")?.getAttribute("y1")).not.toBe(budgetLine);
    expect(dailyChart?.textContent).toContain("Budget + expected: 7,500.00 PLN");
    expect(dailyChart?.textContent).toContain("Pace projection: 11,500.00 PLN");
    expect(dailyChart?.textContent).toContain("Exhaustion ~day 26");
    expect(dailyChart?.textContent).toContain("-50.00 PLN".replace("-", "−"));
    for (const svg of host.querySelectorAll("svg")) assertBoundedSvgCoordinates(svg);

    // Chart 3 renders expected income bar segment on current month!
    const incomeChart = host.querySelector('[aria-label="Income and spending · PLN"]');
    expect(incomeChart?.querySelector(".budget-chart-expected-bar")).not.toBeNull();
    expect(incomeChart?.textContent).toContain("Expected income: 2,500.00 PLN");
  });

  it("leaves expected rent out of both charts, as the forecast does", async () => {
    const api = fakeApi();
    const [month] = monthlyBudgetSeriesOf().months;
    if (month === undefined) throw new Error("Missing month");
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      summary: { start_budget: "8000", spent: "320.5", remaining: "7679.5" },
      // A salary of 1,000 and rent of 2,500 are expected. The older figures count both.
      expected_income: monthlyBudgetExpectedIncome({ status: "estimated", total: "3500" }),
      pace: monthlyBudgetPace({ basis: "received_plus_expected", budget: "11500" }),
      pass_through: monthlyBudgetPassThrough({ expected_rent: "2500", unapplied_rent: "2500" }),
      forecast: monthForecastOf({ budget: "9000", expected_income: "1000" }),
    }, { months: [{ ...month, period: "2026-11", is_current_month: true, start_budget: "8000" }] })));
    await show(api);

    expect(host.querySelector('[aria-label="Cumulative spending · PLN"]')?.textContent).toContain("Budget + expected: 9,000.00 PLN");
    const chart = host.querySelector('[aria-label="Income and spending · PLN"]');
    expect(chart?.textContent).toContain("Expected income: 1,000.00 PLN");
    const height = (bar: string) => Number(chart?.querySelector(`.budget-chart-${bar}-bar`)?.getAttribute("height"));
    expect(height("income") / height("expected")).toBeCloseTo(8, 0);
  });

  it("adds purchases that are not booked yet to today", async () => {
    const api = fakeApi();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      forecast: monthForecastOf({ unsettled: { amount: "400", complete: true }, days: monthForecastDays(720.5, 100) }),
    })));
    await show(api);
    const [booked, today] = (host.querySelector(".budget-chart-pace-line")?.getAttribute("points") ?? "").split(" ")
      .map((point) => point.split(",").map(Number));
    if (booked?.[1] === undefined || today?.[1] === undefined) throw new Error("Missing line");
    expect(today[0]).toBe(booked[0]);
    expect(today[1]).toBeLessThan(booked[1]);
    // No income is expected, so there is only the budget that was received.
    expect(host.querySelector(".budget-chart-expected-line")).toBeNull();
    expect(host.querySelector(".budget-chart-expected-bar")).toBeNull();
  });

  it("draws the older figures while there is no forecast", async () => {
    const api = fakeApi();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      expected_income: monthlyBudgetExpectedIncome({ status: "estimated", total: "1000" }),
      pace: monthlyBudgetPace({ basis: "received_plus_expected", budget: "6000" }),
      forecast: null,
    })));
    await show(api);
    expect(host.querySelector('[aria-label="Cumulative spending · PLN"]')?.textContent).toContain("Budget + expected: 6,000.00 PLN");
    expect(host.querySelector('[aria-label="Income and spending · PLN"]')?.textContent).toContain("Expected income: 1,000.00 PLN");
    expect(host.querySelector(".budget-chart-expected-bar")).not.toBeNull();
  });

  it("draws the fixed payments of the forecast as steps, an overdue one today", async () => {
    const api = fakeApi();
    const overdue = monthForecastPayment({
      label: "Overdue Loan", amount: "1200", budget_amount: "1200", expected_date: "2026-11-20", overdue: true,
    });
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      forecast: monthForecastOf({
        fixed: {
          amount: "1300",
          budget_amount: "1300",
          items: [overdue, monthForecastPayment({
            source: "recurring", schedule_id: null, label: "Upcoming Fiber", amount: "100", budget_amount: "100",
            expected_date: "2026-11-28",
          })],
        },
        month_end: { spent: "2420.5", remaining: "2579.5" },
        days: monthForecastDays(320.5, 100, { "2026-11-22": 1200, "2026-11-28": 100 }),
      }),
    })));
    await show(api);

    const chart = host.querySelector('[aria-label="Cumulative spending · PLN"]');
    // From the last booked day, then the start and the end of each of the nine days.
    expect(chart?.querySelector(".budget-chart-pace-line")?.getAttribute("points")?.split(" ")).toHaveLength(19);
    const markers = [...(chart?.querySelectorAll(".budget-chart-scheduled-step") ?? [])];
    expect(markers.map((marker) => marker.getAttribute("data-overdue"))).toEqual(["true", "false"]);
    expect(markers.map((marker) => marker.textContent.includes("!"))).toEqual([true, false]);
    const labels = ["Nov 20 · Overdue Loan · 1,200.00 PLN · overdue", "Nov 28 · Upcoming Fiber · 100.00 PLN"];
    expect(markers.map((marker) => marker.querySelector("title")?.textContent)).toEqual(labels);
    const swatches = [...(chart?.querySelectorAll(".budget-chart-step-swatch") ?? [])];
    expect(swatches.map((swatch) => [swatch.getAttribute("data-overdue"), swatch.textContent]))
      .toEqual([["true", "!"], ["false", ""]]);
    expect(chart?.querySelector(".budget-chart-exhaustion")).toBeNull();

    const table = chart?.querySelector("table");
    expect([...(table?.querySelectorAll("thead th") ?? [])].map((cell) => cell.textContent))
      .toEqual(["Date", "Cumulative spending", "Pace projection", "Scheduled payments"]);
    const row = (date: string) => [...(table?.querySelectorAll("tbody tr") ?? [])]
      .map((item) => [...item.children].map((cell) => cell.textContent)).find(([first]) => first === date);
    expect(row("2026-11-10")).toEqual(["2026-11-10", "320.50 PLN", "—", "—"]);
    expect(row("2026-11-22")).toEqual(["2026-11-22", "—", "1,520.50 PLN", labels[0]]);
    expect(row("2026-11-30")).toEqual(["2026-11-30", "—", "2,420.50 PLN", "—"]);
    for (const svg of host.querySelectorAll("svg")) assertBoundedSvgCoordinates(svg);

    // On the last day of the month with no steps, no zero-length extension line is drawn.
    const lastDay = (after: string, items = [overdue]) => ok(monthlyBudgetChartsOf({
      cutoff: "2026-11-30",
      evaluation_date: "2026-11-30",
      summary: { start_budget: "5000", spent: "1500", remaining: "3500" },
      forecast: monthForecastOf({
        fixed: { amount: "0", budget_amount: "0", items },
        month_end: { spent: after, remaining: "3500" },
        days: [{ date: "2026-11-30", before: "1500", after }],
      }),
    }, {
      daily: Array.from({ length: 30 }, (_, i) => ({
        date: `2026-11-${String(i + 1).padStart(2, "0")}`,
        cumulative_spent: String((i + 1) * 50),
      })),
    }));
    api.monthlyBudgetCharts.mockResolvedValue(lastDay("1500", []));
    await show(api, { revision: 1 });
    expect(host.querySelector(".budget-chart-pace-line")).toBeNull();

    // On the last day with an overdue payment, the vertical step line and marker do render.
    api.monthlyBudgetCharts.mockResolvedValue(lastDay("2700"));
    await show(api, { revision: 2 });
    expect(host.querySelector(".budget-chart-pace-line")).not.toBeNull();
    expect(host.querySelector(".budget-chart-scheduled-step")?.getAttribute("data-overdue")).toBe("true");
    for (const svg of host.querySelectorAll("svg")) assertBoundedSvgCoordinates(svg);
  });

  it("rounds recurring estimates to grosze, marks approximate ones and keeps mortgages exact", async () => {
    const api = fakeApi();
    const recurring = { source: "recurring", schedule_id: null } as const;
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      forecast: monthForecastOf({
        fixed: {
          amount: "1701.406",
          budget_amount: "1701.406",
          items: [
            monthForecastPayment({ label: "Exact Loan", amount: "1234.567", budget_amount: "1234.567" }),
            monthForecastPayment({
              ...recurring, label: "Regular Fiber", amount: "54.335", budget_amount: "54.335", expected_date: "2026-11-26",
            }),
            monthForecastPayment({
              ...recurring, label: "GridPower Utility", amount: "412.504", budget_amount: "412.504",
              expected_date: "2026-11-28", approximate: true,
            }),
          ],
        },
      }),
    })));
    const normalize = (value: string | null | undefined) => (value ?? "").replace(/\s+/g, " ");

    for (const [index, { locale, title, labels }] of [
      {
        locale: "pl-PL",
        title: "Wydatki narastająco · PLN",
        labels: [
          "25 lis · Exact Loan · 1 234,567 PLN",
          "26 lis · Regular Fiber · 54,34 PLN",
          "28 lis · GridPower Utility · 412,50 PLN · szacunkowo",
        ],
      },
      {
        locale: "en-US",
        title: "Cumulative spending · PLN",
        labels: [
          "Nov 25 · Exact Loan · 1,234.567 PLN",
          "Nov 26 · Regular Fiber · 54.34 PLN",
          "Nov 28 · GridPower Utility · 412.50 PLN · estimated",
        ],
      },
    ].entries()) {
      await show(api, { locale, revision: index });
      const chart = host.querySelector(`[aria-label="${title}"]`);
      const markers = [...(chart?.querySelectorAll(".budget-chart-scheduled-step title") ?? [])];
      expect(markers.map((marker) => normalize(marker.textContent))).toEqual(labels);
      for (const label of labels) {
        expect(normalize(chart?.querySelector(".budget-chart-legend")?.textContent)).toContain(label);
        expect(normalize(chart?.querySelector("table")?.textContent)).toContain(label);
      }
    }
  });

  it("renders all expected income variants", async () => {
    const api = fakeApi();
    const showIncome = async (income: Parameters<typeof monthlyBudgetExpectedIncome>[0], revision: number) => {
      api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
        summary: { start_budget: "100", spent: "200", remaining: "-100" },
        expected_income: monthlyBudgetExpectedIncome(income),
      })));
      await show(api, { revision });
      return host.querySelector('[aria-label="Expected income"]')?.textContent;
    };

    expect(await showIncome({ status: "partial", total: null }, 0))
      .toContain("Partial income evidence — remaining expected income could not be estimated reliably.");
    expect(host.querySelector("progress")?.value).toBe(100);
    expect(host.textContent).toContain("Spent compared to budget received: 200%");

    const estimated = await showIncome({
      status: "estimated", total: "1000",
      items: [{ category_id: "cat-salary", amount: "1000", expected_date: "2026-11-28", source: "previous_month" }],
    }, 1);
    expect(estimated).toContain("1,000.00 PLN");
    expect(estimated).not.toContain("Delayed");

    expect(await showIncome({ status: "unavailable", total: null }, 2)).toContain("Unavailable (no prior-month income data).");
    expect(await showIncome({ status: "none", total: null }, 3)).toContain("No additional income expected this month.");
  });

  it("renders closed / historical months with Wydano / Spent and omits pace extension and exhaustion on Chart 1", async () => {
    const api = fakeApi();
    const closedSeries = monthlyBudgetSeriesOf({
      daily: Array.from({ length: 31 }, (_, i) => ({
        date: `2026-10-${String(i + 1).padStart(2, "0")}`,
        cumulative_spent: "320.5",
      })),
      months: [
        {
          period: "2026-10", has_activity: true, is_current_month: false, income_estimate_partial: false,
          provisional: false, start_budget: "5000", spent: "320.5",
          categories: [{ category_id: "cat-food", net_spending: "320.5" }],
        },
      ],
    });
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      period: "2026-10",
      start: "2026-10-01",
      end: "2026-10-31",
      cutoff: "2026-10-31",
      current_month: "2026-11",
      expected_income: monthlyBudgetExpectedIncome({ status: "historical", total: null, items: [] }),
      pace: monthlyBudgetPace({ status: "historical", basis: "received", daily_rate: null, projected_month_spend: null }),
      forecast: null,
    }, closedSeries)));
    await show(api, { locale: "pl-PL" });

    expect(host.querySelector(".budget-month-nav h3")?.textContent).toBe("październik 2026");
    expect(host.textContent).toContain("Wydano320,50 PLN");
    expect(host.textContent).not.toContain("Wydano do dziś");
    expect(host.textContent).toContain("Zamknięty miesiąc — tylko zaksięgowane wpływy.");
    expect(host.textContent).not.toContain("Prognoza na koniec miesiąca");
    expect(host.querySelector(".budget-chart-pace-line")).toBeNull();
    expect(host.querySelector(".budget-chart-exhaustion")).toBeNull();
    expect(host.querySelector(".budget-chart-expected-line")).toBeNull();
    expect(host.textContent).toContain("Wydatki narastająco · PLN");
    expect(host.textContent).toContain("Wydatki według kategorii · PLN");
    expect(host.textContent).toContain("Wpływy i wydatki · PLN");

    await show(api, { locale: "en-US", revision: 1 });
    expect(host.querySelector(".budget-month-nav h3")?.textContent).toBe("October 2026");
    expect(host.textContent).toContain("Spent320.50 PLN");
    expect(host.textContent).not.toContain("Spent to date");
    expect(host.textContent).toContain("Closed month — booked income only.");
    expect(host.textContent).not.toContain("Forecast for the month end");
    expect(host.querySelector(".budget-chart-pace-line")).toBeNull();
    expect(host.querySelector(".budget-chart-exhaustion")).toBeNull();
  });

  it("ranks top-8 categories with stable ID ties, separates positive and negative Other slices, and marks provisional/current/gap buckets across 12 months", async () => {
    const series12 = monthlyBudgetSeriesOf({
      daily: [{ date: "2026-11-01", cumulative_spent: "99999999999999999999" }],
      months: [
        // 12 months oldest -> newest
        ...["2025-12", "2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06", "2026-07"].map((p, idx) => ({
          period: p, has_activity: idx > 0, is_current_month: false, income_estimate_partial: false,
          provisional: idx === 2, start_budget: idx === 0 ? "0" : "4000", spent: idx === 0 ? "0" : "100",
          categories: idx === 0 ? [] : [{ category_id: "cat-top1", net_spending: "100" }],
        })),
        {
          period: "2026-08", has_activity: true, is_current_month: false, income_estimate_partial: false,
          provisional: false, start_budget: "5000", spent: "200",
          categories: [
            { category_id: "cat-top1", net_spending: "100" },
            { category_id: "cat-signed", net_spending: "100" }, // +100 in Aug and -100 in Sep => abs sum = 200!
          ],
        },
        {
          period: "2026-09", has_activity: true, is_current_month: false, income_estimate_partial: false,
          provisional: false, start_budget: "5000", spent: "200",
          categories: [
            { category_id: "cat-top1", net_spending: "300" },
            { category_id: "cat-signed", net_spending: "-100" },
          ],
        },
        {
          period: "2026-10", has_activity: true, is_current_month: false, income_estimate_partial: false,
          provisional: true, start_budget: "5000", spent: "830",
          categories: [
            { category_id: "cat-tie-b", net_spending: "200" }, // tie 200 with cat-tie-a & cat-signed
            { category_id: "cat-tie-a", net_spending: "200" }, // tie 200, ID a < b
            { category_id: "cat-5th", net_spending: "150" },   // rank 6 (150)
            { category_id: "cat-other-pos", net_spending: "80" },
            { category_id: "cat-other-neg", net_spending: "-50" }, // abs 100, still inside the top 8
            { category_id: "cat-ninth", net_spending: "40" }, // rank 9 -> Pozostałe
            { category_id: null, net_spending: "250" }, // uncategorised = 250 -> ranks #2!
          ],
        },
        {
          period: "2026-11", has_activity: true, is_current_month: true, income_estimate_partial: true,
          provisional: true, start_budget: "0", spent: "-50",
          categories: [{ category_id: "cat-other-neg", net_spending: "-50" }],
        },
      ],
      category_labels: [
        { category_id: "cat-top1", name: "Top One", archived: false },
        { category_id: "cat-signed", name: "Signed Swings", archived: false },
        { category_id: "cat-tie-a", name: "Tie Alpha", archived: true },
        { category_id: "cat-tie-b", name: "Tie Beta", archived: false },
        { category_id: "cat-5th", name: "Fifth Rank", archived: false },
        { category_id: "cat-other-pos", name: "Other Pos", archived: false },
        { category_id: "cat-other-neg", name: "Other Neg", archived: false },
        { category_id: "cat-ninth", name: "Ninth Rank", archived: false },
      ],
    });
    const huge = "9".repeat(80);
    const tiny = "0." + "0".repeat(77) + "1";
    const api = fakeApi();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      summary: { start_budget: huge, spent: "-50", remaining: huge },
      expected_income: monthlyBudgetExpectedIncome({ status: "partial", total: tiny, items: [] }),
      pace: monthlyBudgetPace({ basis: "received_plus_expected", budget: huge, status: "no_positive_pace", daily_rate: null, projected_month_spend: null }),
    }, series12)));

    await show(api, { locale: "pl-PL" });
    await chooseHistory("12");
    expect(api.monthlyBudgetCharts).toHaveBeenLastCalledWith(undefined, "PLN", 12);

    const catChart = host.querySelector('[aria-label="Wydatki według kategorii · PLN"]');
    expect(catChart?.textContent).toContain("Pozostałe");
    expect(catChart?.textContent).toContain("Tie Alpha (archiwalna)");
    // Ranking abs totals:
    // cat-top1: 7*100 + 100 + 300 = 1100 (#1)
    // null (Uncategorised): 250 (#2)
    // cat-signed: 100 + 100 = 200 (#3, "cat-signed" < "cat-tie-a")
    // cat-tie-a: 200 (#4, "cat-tie-a" < "cat-tie-b")
    // cat-tie-b: 200 (#5)
    // cat-5th: 150 (#6)
    // cat-other-neg: |-50| + |-50| = 100 (#7)
    // cat-other-pos: 80 (#8)
    // cat-ninth: 40 -> Pozostałe
    const catLegendText = catChart?.querySelector(".budget-chart-legend")?.textContent ?? "";
    expect(catLegendText).toContain("Top One");
    expect(catLegendText).toContain("Bez kategorii");
    expect(catLegendText).toContain("Signed Swings");
    expect(catLegendText).toContain("Tie Alpha (archiwalna)");
    expect(catLegendText).toContain("Tie Beta");
    expect(catLegendText).toContain("Fifth Rank");
    expect(catLegendText).toContain("Other Pos");
    expect(catLegendText).toContain("Other Neg");
    expect(catLegendText).toContain("Pozostałe");
    expect(catLegendText).not.toContain("Ninth Rank");

    // Exact HTML table in Chart 2 includes ALL categories + current/provisional bucket markers!
    const catTable = catChart?.querySelector("table");
    expect(catTable?.textContent).toContain("Fifth Rank");
    expect(catTable?.textContent).toContain("Other Pos");
    expect(catTable?.textContent).toContain("Other Neg");
    expect(catTable?.textContent).toContain("Ninth Rank");
    expect(catTable?.textContent).toContain("Bieżący miesiąc");
    expect(catTable?.textContent).toContain("Wynik wstępny");
    expect(catTable?.textContent).toContain("100,00 PLN");

    // Chart 3 shows gap for 2025-12, incomplete + provisional + partial markers, and negative spend!
    const incChart = host.querySelector('[aria-label="Wpływy i wydatki · PLN"]');
    expect(incChart?.querySelector(".budget-chart-gap")).not.toBeNull();
    expect(incChart?.textContent).toContain("Brak zapisanych danych");
    expect(incChart?.textContent).toContain("Niepełny miesiąc");
    expect(incChart?.textContent).toContain("Niepełne dane o wpływach");
    expect(incChart?.textContent).toContain("Wynik wstępny");

    // All SVG coordinates are strictly finite & bounded inside viewBox even with 80-digit BigInt values!
    for (const svg of host.querySelectorAll("svg")) assertBoundedSvgCoordinates(svg);
    expect(host.querySelector('[aria-label="Wydatki narastająco · PLN"] svg')?.textContent).toContain("9.9e79");
  });

  it("tests pure BigInt chart math helpers for ranking ties, separate Other +/-, and zero-span scaling", () => {
    expect(alignDecimals(["10", "bad", "-2.55"])).toEqual({ scale: 2, coeffs: [1000n, 0n, -255n] });
    const zeroScale = buildYScale([0n, 0n], 16, 172);
    expect(zeroScale.toY(0n)).toBe(94);
    expect(formatTickDecimal("0", "en-US")).toBe("0");
    expect(formatTickDecimal("-123456.789", "en-US")).toBe("−123,456.78");
    expect(formatTickDecimal("9876543210123", "en-US")).toBe("9.8e12");

    const catModel = buildCategoryChartModel(
      [
        {
          period: "2026-10", has_activity: true, is_current_month: false, income_estimate_partial: false,
          provisional: false, start_budget: "0", spent: "30",
          categories: [
            { category_id: "c1", net_spending: "100" },
            { category_id: "c2", net_spending: "100" },
            { category_id: "c3", net_spending: "100" },
            { category_id: "c4", net_spending: "100" },
            { category_id: "c5", net_spending: "100" },
            { category_id: "c8", net_spending: "90" },
            { category_id: "c6", net_spending: "50" },
            { category_id: "c7", net_spending: "-70" },
            { category_id: "c9", net_spending: "40" },
            { category_id: "c10", net_spending: "-15" },
            { category_id: "c0-zero", net_spending: "0" },
          ],
        },
      ],
      [
        { category_id: "c1", name: "C1", archived: false },
        { category_id: "c2", name: "C2", archived: false },
      ],
      { uncategorised: "Uncategorised", unknownCategory: "Category", otherCategory: "Other" },
    );
    expect(catModel.displayed.map((c) => c.id)).toEqual(["c1", "c2", "c3", "c4", "c5", "c8", "c7", "c6"]);
    expect(catModel.hasOtherPositive).toBe(true);
    expect(catModel.hasOtherNegative).toBe(true);
    expect(catModel.stacks[0]?.posTotal).toBe(680n);
    expect(catModel.stacks[0]?.negTotal).toBe(-85n);
    expect(catModel.allCategories.map((c) => c.id)).toContain("c0-zero");

    const tied = buildCategoryChartModel(
      [{
        period: "2026-10", has_activity: true, is_current_month: false, income_estimate_partial: false,
        provisional: false, start_budget: "0", spent: "20",
        categories: [
          { category_id: "c1", net_spending: "10" },
          { category_id: null, net_spending: "10" },
        ],
      }],
      [],
      { uncategorised: "Uncategorised", unknownCategory: "Category", otherCategory: "Other" },
    );
    expect(tied.allCategories.map((item) => item.id)).toEqual(["c1", null]);
  });

  it("rolls chart categories up to the top level when parents exist", () => {
    const rolled = buildCategoryChartModel(
      [{
        period: "2026-10", has_activity: true, is_current_month: false, income_estimate_partial: false,
        provisional: false, start_budget: "0", spent: "55",
        categories: [
          { category_id: "transport", net_spending: "10" },
          { category_id: "fuel", net_spending: "40" },
          { category_id: "food", net_spending: "5" },
        ],
      }],
      [{ category_id: "fuel", name: "Synthetic Fuel", archived: false }],
      { uncategorised: "Uncategorised", unknownCategory: "Category", otherCategory: "Other" },
      [
        { id: "transport", name: "Synthetic Transport", archived: false, parent_id: null },
        { id: "fuel", name: "Synthetic Fuel", archived: false, parent_id: "transport" },
        { id: "food", name: "Synthetic Food", archived: false, parent_id: null },
      ],
    );
    expect(rolled.displayed.map((item) => item.id)).toEqual(["transport", "food"]);
    expect(rolled.displayed[0]?.name).toBe("Synthetic Transport");
    expect(rolled.byMonthAndCategory.get("2026-10")?.get("transport")).toBe("50");
    expect(rolled.byMonthAndCategory.get("2026-10")?.has("fuel")).toBe(false);
  });

  it("rolls the month category list up, indents the child, and keeps the parent's limit", async () => {
    const api = fakeApi();
    api.categories.mockResolvedValue(ok({ categories: [
      { id: "transport", name: "Synthetic Transport", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
      { id: "fuel", name: "Synthetic Fuel", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: "transport" },
    ] }));
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      category_spend: [
        monthlyBudgetCategorySpend({
          category_id: "transport", name: "Synthetic Transport", expenses: "0", refunds: "0", net_spending: "0",
          limit: monthlyBudgetCategoryLimit({
            monthly_limit: "30", remaining: "0", over_by: "10", percent_used_floor: "133", status: "exceeded",
          }),
        }),
        monthlyBudgetCategorySpend({
          category_id: "fuel", name: "Synthetic Fuel", expenses: "40", refunds: "0", net_spending: "40", limit: null,
        }),
      ],
    })));
    await show(api);
    const rows = [...host.querySelectorAll('section[aria-label="Spending and limits"] tbody tr')];
    expect(rows.map((row) => row.getAttribute("data-depth"))).toEqual(["0", "1"]);
    expect(rows[0]?.textContent).toContain("40.00 PLN");
    expect(rows[0]?.textContent).toContain("of 30.00 PLN (133%)");
    expect(rows[1]?.textContent).toContain("Synthetic Fuel");
    await click(labelledButton("Collapse Synthetic Transport"));
    const after = [...host.querySelectorAll('section[aria-label="Spending and limits"] tbody tr')];
    expect(after).toHaveLength(1);
    expect(after[0]?.textContent).toContain("40.00 PLN");
    expect(after[0]?.textContent).not.toContain("Synthetic Fuel");
  });

  it("hides spending and charts until categories load, then shows the rolled parent", async () => {
    const pending = deferred<{ categories: AnalyticsCategory[] }>();
    const api = fakeApi();
    api.categories.mockReturnValueOnce(pending.promise);
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      category_spend: [
        monthlyBudgetCategorySpend({
          category_id: "transport", name: "Synthetic Transport", expenses: "0", refunds: "0", net_spending: "0",
          limit: monthlyBudgetCategoryLimit({
            monthly_limit: "30", remaining: "0", over_by: "10", percent_used_floor: "133", status: "exceeded",
          }),
        }),
        monthlyBudgetCategorySpend({
          category_id: "fuel", name: "Synthetic Fuel", expenses: "40", refunds: "0", net_spending: "40", limit: null,
        }),
      ],
    })));
    await show(api);
    const spending = host.querySelector('section[aria-label="Spending and limits"]');
    expect(spending?.textContent).toContain(en["budget.monthBudget.categoriesLoading"]);
    expect(spending?.querySelector("tbody")).toBeNull();
    expect(spending?.textContent).not.toContain("Synthetic Fuel");
    expect(spending?.textContent).not.toContain("Exceeded");
    expect(host.querySelector('[aria-label="Charts"]')).toBeNull();
    expect(host.querySelector('[aria-label="Monthly summary"]')).not.toBeNull();

    await act(async () => {
      pending.resolve(ok({ categories: [
        { id: "transport", name: "Synthetic Transport", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
        { id: "fuel", name: "Synthetic Fuel", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: "transport" },
      ] }));
      await Promise.resolve();
    });
    await settle();
    const rows = [...host.querySelectorAll('section[aria-label="Spending and limits"] tbody tr')];
    expect(rows.map((row) => row.getAttribute("data-depth"))).toEqual(["0", "1"]);
    expect(rows[0]?.textContent).toContain("40.00 PLN");
    expect(rows[0]?.textContent).toContain("Exceeded");
    expect(host.querySelector('[aria-label="Charts"]')).not.toBeNull();
  });

  it("shows an error instead of direct spend when categories fail to load", async () => {
    const api = fakeApi();
    api.categories.mockResolvedValue(fail(500, "budget_internal_error"));
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      category_spend: [
        monthlyBudgetCategorySpend({
          category_id: "transport", name: "Synthetic Transport", expenses: "0", refunds: "0", net_spending: "0",
          limit: monthlyBudgetCategoryLimit({
            monthly_limit: "30", remaining: "0", over_by: "10", percent_used_floor: "133", status: "exceeded",
          }),
        }),
        monthlyBudgetCategorySpend({
          category_id: "fuel", name: "Synthetic Fuel", expenses: "40", refunds: "0", net_spending: "40", limit: null,
        }),
      ],
    })));
    await show(api);
    const spending = host.querySelector('section[aria-label="Spending and limits"]');
    expect(spending?.textContent).toContain(en["budget.monthBudget.categoriesError"]);
    expect(spending?.querySelector("tbody")).toBeNull();
    expect(spending?.textContent).not.toContain("Synthetic Fuel");
    expect(spending?.textContent).not.toContain("0.00 PLN");
    expect(host.querySelector('[aria-label="Charts"]')).toBeNull();
    expect(host.querySelector('[aria-label="Monthly summary"]')).not.toBeNull();
  });

  it.each<[string, string | undefined, boolean]>([
    ["is still expected", "2500", true], ["has arrived", undefined, false], ["is unknown", "0", false],
  ])("explains why the forecast has less income than this card while rent %s", async (_case, rent, explained) => {
    const api = fakeApi();
    const passThrough = monthlyBudgetPassThrough(rent === undefined ? {} : { expected_rent: rent });
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({ pass_through: passThrough })));
    await show(api);
    const card = host.querySelector('[aria-label="Expected income"]')?.textContent ?? "";
    expect(card.includes("Includes rent. The forecast leaves it out, because rent covers the mortgage.")).toBe(explained);
  });

  it("renders pass-through legs, uncovered mortgage, category limits table, and Unavailable card exposure in Polish and English", async () => {
    const api = fakeApi();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      pass_through: monthlyBudgetPassThrough({
        rent_received: "2500",
        expected_rent: "400",
        mortgage_debits: "3200",
        mortgage_refunds: "150",
        unapplied_mortgage_refunds: "50",
        matched: "2500",
        unapplied_rent: "0",
        uncovered_mortgage: "600",
      }),
      category_spend: [
        monthlyBudgetCategorySpend({
          category_id: "cat-mortgage",
          name: "Synthetic Mortgage",
          expenses: "700",
          refunds: "100",
          net_spending: "600",
          limit: monthlyBudgetCategoryLimit({
            monthly_limit: "500",
            remaining: "0",
            over_by: "100",
            percent_used_floor: "99999999999999999999999",
            warning_percent: 80,
            status: "exceeded",
          }),
        }),
        monthlyBudgetCategorySpend({
          category_id: "cat-lookup",
          name: null,
          archived: true,
          expenses: "200",
          refunds: "0",
          net_spending: "200",
          limit: monthlyBudgetCategoryLimit({
            monthly_limit: "500",
            remaining: "300",
            over_by: "0",
            percent_used_floor: "40",
            warning_percent: 80,
            status: "within",
          }),
        }),
        monthlyBudgetCategorySpend({
          category_id: "cat-missing",
          name: null,
          expenses: "10",
          refunds: "0",
          net_spending: "10",
          limit: monthlyBudgetCategoryLimit({
            monthly_limit: "12",
            remaining: "2",
            over_by: "0",
            percent_used_floor: "83",
            warning_percent: 80,
            status: "approaching",
          }),
        }),
        monthlyBudgetCategorySpend({
          category_id: "cat-exact",
          name: "Synthetic Exact",
          expenses: "100",
          refunds: "0",
          net_spending: "100",
          limit: monthlyBudgetCategoryLimit({
            monthly_limit: "100",
            remaining: "0",
            over_by: "0",
            percent_used_floor: "100",
            warning_percent: 80,
            status: "at_limit",
          }),
        }),
        monthlyBudgetCategorySpend({
          category_id: null,
          name: null,
          expenses: "50",
          refunds: "0",
          net_spending: "50",
          limit: null,
        }),
      ],
      card_exposure: { status: "unavailable", amount: null, as_of_date: null },
      card_debt: { status: "unavailable", amount: null, currency: "PLN", as_of_date: null, accounts: [] },
    })));
    await show(api, { locale: "pl-PL" });

    const passThroughPl = host.querySelector('[aria-label="Najem i rata"]');
    expect(passThroughPl?.textContent).toContain("Synthetic Rent → Synthetic Mortgage");
    expect(passThroughPl?.textContent).toContain("2\u00a0500,00 PLN");
    expect(passThroughPl?.textContent).toContain("Oczekiwane wpływy z najmu");
    expect(passThroughPl?.textContent).toContain("400,00 PLN");
    expect(passThroughPl?.textContent).toContain("3\u00a0200,00 PLN");
    expect(passThroughPl?.textContent).toContain("150,00 PLN");
    expect(passThroughPl?.textContent).toContain("50,00 PLN");
    expect(passThroughPl?.textContent).toContain("Niepokryta część raty600,00 PLN");

    const cardPl = host.querySelector('[aria-label="Zadłużenie na kartach"]');
    expect(cardPl?.textContent).toContain("Niedostępne");

    const tableRegion = host.querySelector('[role="region"][aria-label="Wydatki i limity"]');
    expect(tableRegion?.getAttribute("tabindex")).toBe("0");
    expect(tableRegion?.textContent).toContain("Synthetic Mortgage");
    expect(tableRegion?.textContent).toContain("99999999999999999999999%");
    expect(tableRegion?.textContent).toContain("Przekroczony");
    expect(tableRegion?.textContent).toContain("Synthetic Lookup (archiwalna)");
    expect(tableRegion?.textContent).toContain("Kategoria");
    expect(tableRegion?.textContent).toContain("Bez kategorii");
    const progressBars = [...(tableRegion?.querySelectorAll("progress") ?? [])];
    expect(progressBars[0]?.value).toBe(100);
    expect(progressBars[1]?.value).toBe(40);

    // Pass-through still renders when categories() fails. Spending and charts stay hidden.
    api.categories.mockResolvedValue(fail(500, "budget_internal_error"));
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      pass_through: monthlyBudgetPassThrough(),
      category_spend: [monthlyBudgetCategorySpend()],
    })));
    await show(api, { locale: "en-US", revision: 1 });
    const passThroughEn = host.querySelector('[aria-label="Rent and mortgage"]');
    expect(passThroughEn?.textContent).toContain("Rent → Mortgage");
    expect(passThroughEn?.textContent).toContain("2,000.00 PLN");
    expect(passThroughEn?.textContent).toContain("3,200.00 PLN");
    expect(passThroughEn?.textContent).toContain("Uncovered mortgage1,200.00 PLN");
    expect(passThroughEn?.textContent).not.toContain("Mortgage refunds");
    expect(host.querySelector('[aria-label="Card debt"]')?.textContent).toContain("Unavailable");
    expect(host.querySelector('section[aria-label="Spending and limits"] tbody')).toBeNull();
    expect(host.querySelector('[aria-label="Charts"]')).toBeNull();
    expect(host.textContent).toContain(en["budget.monthBudget.categoriesError"]);
  });

  it("renders available and partial card_debt with formatted amount and balance date even when unconfigured", async () => {
    const api = fakeApi();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      card_exposure: { status: "unavailable", amount: null, as_of_date: null },
      card_debt: {
        status: "available",
        amount: "900",
        currency: "PLN",
        as_of_date: "2026-11-21",
        accounts: [{ account_id: "card-a", debt: "900", limit: "10000", available: "9100", currency: "PLN", as_of: "2026-11-21" }],
      },
    })));
    await show(api, { locale: "pl-PL" });
    const plCard = host.querySelector('[aria-label="Zadłużenie na kartach"]');
    expect(plCard?.textContent).toContain("900,00 PLN");
    expect(plCard?.textContent).toContain("Stan na");
    expect(plCard?.textContent).toContain("2026-11-21");

    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      configuration: { status: "unconfigured", source: "none" },
      summary: null,
      expected_income: null,
      pace: null,
      category_spend: [],
      pass_through: null,
      card_exposure: { status: "unavailable", amount: null, as_of_date: null },
      card_debt: {
        status: "partial",
        amount: "100",
        currency: "PLN",
        as_of_date: "2026-11-20",
        accounts: [{ account_id: "card-a", debt: "100", limit: "5000", available: "4900", currency: "PLN", as_of: "2026-11-20" }],
      },
    }, null)));
    await show(api, { locale: "en-US", revision: 1 });
    const unconfiguredCard = host.querySelector('[aria-label="Card debt"]');
    expect(unconfiguredCard?.textContent).toContain("100.00 PLN");
    expect(unconfiguredCard?.textContent).toContain("Partial");
    expect(unconfiguredCard?.textContent).toContain("2026-11-20");

    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      card_debt: { status: "partial", amount: null, currency: "PLN", as_of_date: null, accounts: [] },
    })));
    await show(api, { locale: "en-US", revision: 2 });
    const emptyPartial = host.querySelector('[aria-label="Card debt"]');
    expect(emptyPartial?.textContent).toContain("Partial");
    expect(emptyPartial?.textContent).not.toContain("Balance date");
  });

  it("shows a labelled amount on its own row beside the category, with the one-off tag", async () => {
    const api = fakeApi();
    const key = "ef".repeat(32);
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      category_spend: [
        monthlyBudgetCategorySpend({
          category_id: "cat-food", name: "Synthetic Food", expenses: "10", refunds: "0", net_spending: "10",
        }),
        monthlyBudgetCategorySpend({
          category_id: "cat-food", name: "Remont lazienki", expenses: "40", refunds: "0", net_spending: "40",
          one_off: true, one_off_key: key,
        }),
      ],
    })));
    await show(api);
    const table = host.querySelector(".budget-month-dashboard-table");
    const rows = [...(table?.querySelectorAll("tbody tr") ?? [])];
    expect(rows).toHaveLength(2);
    expect(rows[0]?.textContent).toContain("Synthetic Food");
    expect(rows[0]?.classList.contains("budget-one-off")).toBe(false);
    expect(rows[1]?.textContent).toContain("Remont lazienki");
    expect(rows[1]?.textContent).toContain("one-off");
    expect(rows[1]?.classList.contains("budget-one-off")).toBe(true);
    expect(rows[1]?.textContent).not.toContain(key);
  });

  it("navigates months using server current_month, switches currencies and history, and links to Month view", async () => {
    const api = fakeApi();
    api.monthlyBudgetCharts.mockImplementation((period, currency = "PLN") => {
      const active = period ?? "2026-11";
      return Promise.resolve(ok(monthlyBudgetChartsOf({
        period: active,
        current_month: "2026-11",
        cutoff: active === "2026-11" ? "2026-11-22" : "2026-10-31",
        currency,
        available_currencies: ["PLN", "EUR"],
      })));
    });
    const onOpenMonth = vi.fn();
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    const pushState = vi.spyOn(History.prototype, "pushState");
    const replaceState = vi.spyOn(History.prototype, "replaceState");

    await show(api, { onOpenMonth });
    expect(labelledButton("Next month").disabled).toBe(true);
    expect([...currencySelect().options].map((option) => option.value)).toEqual(["PLN", "EUR"]);
    expect(historySelect().value).toBe("6");

    await click(labelledButton("Previous month"));
    expect(api.monthlyBudgetCharts).toHaveBeenLastCalledWith("2026-10", "PLN", 6);
    expect(host.querySelector(".budget-month-nav h3")?.textContent).toBe("October 2026");
    expect(labelledButton("Next month").disabled).toBe(false);

    await chooseCurrency("EUR");
    expect(api.monthlyBudgetCharts).toHaveBeenLastCalledWith("2026-10", "EUR", 6);
    // Categories only fetched once for the same revision.
    expect(api.categories).toHaveBeenCalledTimes(1);

    await chooseHistory("12");
    expect(api.monthlyBudgetCharts).toHaveBeenLastCalledWith("2026-10", "EUR", 12);

    await click(button("View transactions"));
    expect(onOpenMonth).toHaveBeenCalledWith("2026-10", "2026-11", { currency: "EUR" });

    await click(labelledButton("Next month"));
    expect(api.monthlyBudgetCharts).toHaveBeenLastCalledWith("2026-11", "EUR", 12);
    expect(labelledButton("Next month").disabled).toBe(true);
    expect(setItem).not.toHaveBeenCalled();
    expect(pushState).not.toHaveBeenCalled();
    expect(replaceState).not.toHaveBeenCalled();
  });

  it("opens Month view filtered to provisional entries from the provisional pending-transfers review link", async () => {
    const api = fakeApi();
    const onOpenMonth = vi.fn();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      period: "2026-10",
      current_month: "2026-11",
      cutoff: "2026-10-31",
      currency: "EUR",
      coverage: {
        ledger_as_of: 1_795_345_200,
        stale_selected_accounts: 0,
        purchase_date_fallback_count: 0,
        pending_transfer_rows: 4,
        pending_row_keys: ["acc-1/p1", "acc-1/p2", "acc-1/p3", "acc-1/p4"],
        transfer_scan_limited: false,
        provisional: true,
        has_activity: true,
      },
    })));
    await show(api, { onOpenMonth });
    const [review, all, ...others] = [...host.querySelectorAll("button")].filter((item) => item.textContent === "View transactions");
    expect(others).toEqual([]);
    await click(all as HTMLButtonElement);
    expect(onOpenMonth).toHaveBeenNthCalledWith(1, "2026-10", "2026-11", { currency: "EUR" });
    await click(review as HTMLButtonElement);
    expect(onOpenMonth).toHaveBeenNthCalledWith(2, "2026-10", "2026-11", {
      currency: "EUR",
      provisionalKeys: ["acc-1/p1", "acc-1/p2", "acc-1/p3", "acc-1/p4"],
      provisionalTotal: 4,
      provisionalTruncated: false,
    });
    expect(host.textContent).not.toContain("Showing first");
  });

  it("shows a truncation note without leaking row keys when pending_row_keys is capped at 500", async () => {
    const keys = Array.from({ length: 500 }, (_, idx) => `acc-secret-id/ref-secret-${String(idx)}`);
    const api = fakeApi();
    const onOpenMonth = vi.fn();
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      period: "2026-11",
      current_month: "2026-11",
      currency: "PLN",
      coverage: {
        ledger_as_of: 1_795_345_200,
        stale_selected_accounts: 0,
        purchase_date_fallback_count: 0,
        pending_transfer_rows: 505,
        pending_row_keys: keys,
        pending_row_keys_truncated: true,
        transfer_scan_limited: false,
        provisional: true,
        has_activity: true,
      },
    })));
    await show(api, { locale: "pl-PL", onOpenMonth });
    expect(host.textContent).toContain("Pokazano pierwsze 500 z 505.");
    expect(host.textContent).not.toContain("acc-secret-id");
    expect(host.textContent).not.toContain("ref-secret-0");

    const review = [...host.querySelectorAll("button")].find((item) => item.textContent === "Zobacz transakcje");
    await click(review as HTMLButtonElement);
    expect(onOpenMonth).toHaveBeenNthCalledWith(1, "2026-11", "2026-11", {
      currency: "PLN",
      provisionalKeys: keys,
      provisionalTotal: 505,
      provisionalTruncated: true,
    });
  });

  it("drops stale responses and refuses mismatched period responses", async () => {
    const slow = deferred<AnalyticsMonthlyBudgetCharts>();
    const api = fakeApi();
    api.monthlyBudgetCharts
      .mockReturnValueOnce(slow.promise)
      .mockResolvedValueOnce(ok(monthlyBudgetChartsOf({
        currency: "EUR",
        summary: { start_budget: "999", spent: "100", remaining: "899" },
      })));
    await act(async () => {
      root.render(
        <MonthBudgetView api={api} accounts={accounts} locale="en-US"
          revision={0} onAccessLoss={() => false} onOpenMonth={() => undefined} />,
      );
      await Promise.resolve();
    });
    await chooseCurrency("EUR");
    expect(host.textContent).toContain("999.00 EUR");

    await act(async () => {
      slow.resolve(ok(monthlyBudgetChartsOf({ summary: { start_budget: "111", spent: "10", remaining: "101" } })));
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).toContain("999.00 EUR");
    expect(host.textContent).not.toContain("111.00 PLN");

    // Mismatched period response is treated as error.
    api.monthlyBudgetCharts.mockResolvedValueOnce(ok(monthlyBudgetChartsOf({ period: "2026-11", current_month: "2026-11" })));
    await click(labelledButton("Previous month"));
    expect(host.querySelector('[role="alert"]')?.textContent).toBe(en["budget.monthBudget.error"]);
    expect(host.textContent).not.toContain("999.00 EUR");
  });

  it("runs access-loss barrier on superseded monthlyBudgetCharts and categories responses", async () => {
    const slowBudget = deferred<AnalyticsMonthlyBudgetCharts>();
    const slowCats = deferred<{ categories: AnalyticsCategory[] }>();
    const api = fakeApi();
    api.monthlyBudgetCharts
      .mockReturnValueOnce(slowBudget.promise)
      .mockResolvedValueOnce(ok(monthlyBudgetChartsOf({ currency: "EUR" })));
    api.categories.mockReturnValueOnce(slowCats.promise);

    const barrier = vi.fn((result: AccessResult) => !result.ok && result.status === 401);
    await act(async () => {
      root.render(
        <MonthBudgetView api={api} accounts={accounts} locale="en-US"
          revision={0} onAccessLoss={barrier} onOpenMonth={() => undefined} />,
      );
      await Promise.resolve();
    });
    await chooseCurrency("EUR");

    const denied = { ok: false as const, status: 401, error: "budget_http_401" };
    await act(async () => { slowBudget.resolve(denied); await Promise.resolve(); });
    await settle();
    expect(barrier).toHaveBeenCalledWith(denied);

    // Revision bump supersedes in-flight categories read, yet 401 still passes through barrier.
    await show(api, { revision: 1, onAccessLoss: barrier });
    await act(async () => { slowCats.resolve(denied); await Promise.resolve(); });
    await settle();
    expect(barrier).toHaveBeenCalledWith(denied);

    // Unmounting while categories is in-flight ignores late non-access-loss response.
    const lateCats = deferred<{ categories: AnalyticsCategory[] }>();
    api.categories.mockReturnValueOnce(lateCats.promise);
    await show(api, { revision: 2, onAccessLoss: barrier });
    await act(async () => { root.unmount(); await Promise.resolve(); });
    root = createRoot(host);
    await act(async () => { lateCats.resolve(ok({ categories: categoryList })); await Promise.resolve(); });
    await settle();
  });

  it("never exposes category IDs or remittance text anywhere in the DOM or chart SVG", async () => {
    const secretRentId = "cat-secret-rent-id-9a1b";
    const secretMortgageId = "cat-secret-mortgage-id-8c2d";
    const secretSalaryId = "cat-secret-salary-id-7e3f";
    const secretSpendId = "cat-secret-spend-id-6g4h";
    const api = fakeApi();
    api.categories.mockResolvedValue(ok({
      categories: [
        { id: secretRentId, name: "Synthetic Rent Name", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
        { id: secretMortgageId, name: "Synthetic Mortgage Name", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
        { id: secretSalaryId, name: "Synthetic Salary Name", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
        { id: secretSpendId, name: "Synthetic Spend Name", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
      ],
    }));
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      expected_income: monthlyBudgetExpectedIncome({
        status: "estimated",
        total: "5000",
        items: [{ category_id: secretSalaryId, amount: "5000", expected_date: "2026-11-28", source: "previous_month" }],
      }),
      pass_through: monthlyBudgetPassThrough({
        rent_category_id: secretRentId,
        mortgage_category_id: secretMortgageId,
      }),
      category_spend: [
        monthlyBudgetCategorySpend({ category_id: secretSpendId, name: "Synthetic Spend Name" }),
      ],
    }, {
      months: [
        {
          period: "2026-11", has_activity: true, is_current_month: true, income_estimate_partial: false,
          provisional: false, start_budget: "5000", spent: "320.5",
          categories: [{ category_id: secretSpendId, net_spending: "320.5" }],
        },
      ],
      category_labels: [{ category_id: secretSpendId, name: "Synthetic Spend Name", archived: false }],
    })));
    await show(api);

    for (const secret of [secretRentId, secretMortgageId, secretSalaryId, secretSpendId]) {
      expect(host.textContent).not.toContain(secret);
      expect(host.innerHTML).not.toContain(secret);
    }
    expect(host.textContent).toContain("Synthetic Rent Name");
    expect(host.textContent).toContain("Synthetic Mortgage Name");
    expect(host.textContent).toContain("Synthetic Salary Name");
    expect(host.textContent).toContain("Synthetic Spend Name");
  });

  it("wraps all three chart data tables in scrollable min-width-safe containers with sticky first column only on chart tables and scalable SVGs", async () => {
    const api = fakeApi();
    await show(api, { locale: "pl-PL" });

    const fsModule = "node:fs";
    const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
      readFileSync: (path: string, encoding: "utf8") => string;
    };
    const css = readFileSync("src/budget/budget.css", "utf8");
    const styleEl = document.createElement("style");
    styleEl.textContent = css;
    document.head.append(styleEl);
    try {
      const charts = [...host.querySelectorAll<HTMLElement>(".budget-month-chart")];
      expect(charts).toHaveLength(3);
      for (const chart of charts) {
        const svg = chart.querySelector("svg");
        expect(svg).not.toBeNull();
        expect(svg?.getAttribute("viewBox")).toBe("0 0 360 210");
        expect(svg?.hasAttribute("width")).toBe(false);
        expect(svg?.hasAttribute("height")).toBe(false);

        const details = chart.querySelector<HTMLDetailsElement>("details.budget-recurring-evidence");
        expect(details).not.toBeNull();
        if (details !== null) details.open = true;
        const wrap = details?.querySelector<HTMLElement>(".budget-table-wrap.budget-chart-data-wrap");
        expect(wrap).not.toBeNull();
        expect(wrap?.getAttribute("role")).toBe("region");
        expect(wrap?.getAttribute("tabindex")).toBe("0");

        const table = wrap?.querySelector<HTMLTableElement>("table.budget-month-dashboard-table.budget-chart-data-table");
        expect(table).not.toBeNull();
        const theadFirst = table?.querySelector<HTMLElement>("thead th:first-child");
        const tbodyFirst = table?.querySelector<HTMLElement>('tbody th[scope="row"]');
        expect(theadFirst).not.toBeNull();
        expect(tbodyFirst).not.toBeNull();

        // Computed styles confirm min-width safety, scrollability, SVG containment, and sticky col 1 on chart tables.
        const chartStyle = getComputedStyle(chart);
        expect(chartStyle.minWidth).toMatch(/^0(px)?$/);
        expect(chartStyle.maxWidth).toBe("100%");
        expect(chartStyle.gridTemplateColumns.replace(/\b0px\b/g, "0")).toBe("minmax(0, 1fr)");
        if (details !== null) {
          expect(getComputedStyle(details).minWidth).toMatch(/^0(px)?$/);
          expect(getComputedStyle(details).maxWidth).toBe("100%");
        }
        if (wrap !== null && wrap !== undefined) {
          expect(getComputedStyle(wrap).overflowX).toBe("auto");
          expect(getComputedStyle(wrap).maxWidth).toBe("100%");
        }
        if (svg !== null) {
          expect(getComputedStyle(svg).width).toBe("100%");
          expect(getComputedStyle(svg).height).toBe("auto");
        }
        if (theadFirst !== null && theadFirst !== undefined) {
          expect(getComputedStyle(theadFirst).position).toBe("sticky");
        }
        if (tbodyFirst !== null && tbodyFirst !== undefined) {
          expect(getComputedStyle(tbodyFirst).position).toBe("sticky");
        }
      }

      // Sticky first column must NOT apply to the "Wydatki i limity" table.
      const limitsTable = host.querySelector<HTMLTableElement>('section[aria-label="Wydatki i limity"] table');
      expect(limitsTable).not.toBeNull();
      expect(limitsTable?.classList.contains("budget-chart-data-table")).toBe(false);
      const limitsHeadFirst = limitsTable?.querySelector<HTMLElement>("thead th:first-child");
      const limitsRowFirst = limitsTable?.querySelector<HTMLElement>('tbody th[scope="row"]');
      expect(limitsHeadFirst).not.toBeNull();
      expect(limitsRowFirst).not.toBeNull();
      if (limitsHeadFirst !== null && limitsHeadFirst !== undefined) {
        expect(getComputedStyle(limitsHeadFirst).position).toBe("static");
      }
      if (limitsRowFirst !== null && limitsRowFirst !== undefined) {
        expect(getComputedStyle(limitsRowFirst).position).toBe("static");
      }
    } finally {
      styleEl.remove();
    }
  });

  it("assigns tree depth classes and aligns parent vs sibling top-level rows in Wydatki i limity without colour or tint overrides", async () => {
    const api = fakeApi();
    api.categories.mockResolvedValue(ok({ categories: [
      { id: "personal", name: "Wydatki osobiste", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
      { id: "wardrobe", name: "Ubrania", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: "personal" },
      { id: "shoes", name: "Buty", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: "wardrobe" },
      { id: "shop-card", name: "Zakupy (karta/BLIK)", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
      { id: "health", name: "Zdrowie", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
    ] }));
    api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
      category_spend: [
        monthlyBudgetCategorySpend({ category_id: "shoes", name: "Buty", expenses: "120", refunds: "0", net_spending: "120", limit: null }),
        monthlyBudgetCategorySpend({ category_id: "shop-card", name: "Zakupy (karta/BLIK)", expenses: "200", refunds: "0", net_spending: "200", limit: null }),
        monthlyBudgetCategorySpend({ category_id: "health", name: "Zdrowie", expenses: "90", refunds: "0", net_spending: "90", limit: null }),
        monthlyBudgetCategorySpend({ category_id: null, name: null, expenses: "30", refunds: "0", net_spending: "30", limit: null }),
      ],
    })));
    await show(api, { locale: "pl-PL" });

    const rows = [...host.querySelectorAll<HTMLTableRowElement>('section[aria-label="Wydatki i limity"] tbody tr')];
    expect(rows.map((row) => [
      row.querySelector(".budget-tree-label")?.textContent,
      row.getAttribute("data-depth"),
      [...row.classList].filter((cls) => cls.startsWith("budget-tree-depth-") || cls === "is-uncategorised"),
    ])).toEqual([
      ["Wydatki osobiste", "0", ["budget-tree-depth-0"]],
      ["Ubrania", "1", ["budget-tree-depth-1"]],
      ["Buty", "2", ["budget-tree-depth-2"]],
      ["Zakupy (karta/BLIK)", "0", ["budget-tree-depth-0"]],
      ["Zdrowie", "0", ["budget-tree-depth-0"]],
      ["Bez kategorii", "0", ["budget-tree-depth-0", "is-uncategorised"]],
    ]);

    expect(rows[0]?.querySelector(".budget-tree-toggle")).not.toBeNull();
    expect(rows[1]?.querySelector(".budget-tree-toggle")).not.toBeNull();
    expect(rows[2]?.querySelector(".budget-tree-spacer")).not.toBeNull();
    expect(rows[3]?.querySelector(".budget-tree-spacer")).not.toBeNull();
    expect(rows[4]?.querySelector(".budget-tree-spacer")).not.toBeNull();

    const fsModule = "node:fs";
    const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
      readFileSync: (path: string, encoding: "utf8") => string;
    };
    const css = readFileSync("src/budget/budget.css", "utf8");
    const styleEl = document.createElement("style");
    styleEl.textContent = css;
    document.head.append(styleEl);
    try {
      const th0 = rows[0]?.querySelector<HTMLElement>('th[scope="row"]');
      const th1 = rows[1]?.querySelector<HTMLElement>('th[scope="row"]');
      const th2 = rows[2]?.querySelector<HTMLElement>('th[scope="row"]');
      const thSibling0 = rows[3]?.querySelector<HTMLElement>('th[scope="row"]');
      if (th0 == null || th1 == null || th2 == null || thSibling0 == null) throw new Error("missing tree row header");

      const toPx = (value: string): number => (
        value.endsWith("rem") ? Number.parseFloat(value) * 16 : Number.parseFloat(value)
      );
      expect(getComputedStyle(th0).fontWeight).toBe("650");
      expect(getComputedStyle(thSibling0).fontWeight).toBe("650");
      expect(getComputedStyle(th1).fontWeight).toBe("400");
      expect(getComputedStyle(th2).fontWeight).toBe("400");
      expect(toPx(getComputedStyle(th1).paddingInlineStart)).toBeCloseTo(1.85 * 16, 2);
      expect(toPx(getComputedStyle(th2).paddingInlineStart)).toBeCloseTo(3.1 * 16, 2);

      // Hierarchy uses indentation and font weight only — no depth-0 tint or border colour override.
      expect(getComputedStyle(rows[0] as HTMLElement).backgroundColor).toBe(
        getComputedStyle(rows[1] as HTMLElement).backgroundColor,
      );
      expect(getComputedStyle(th0).backgroundColor).toBe(getComputedStyle(th1).backgroundColor);
    } finally {
      styleEl.remove();
    }
  });

  describe("settling the last month", () => {
    const october = (changes: Parameters<typeof monthResultOf>[0] = {}) =>
      ok(monthlyBudgetChartsOf({ month_result: monthResultOf(changes) }));
    const mark = { on: "2026-11-22", amount: "-350" };
    const saved = ok({ settlement: { period: "2026-10", currency: "PLN", settled: mark, changed: true } });
    const result = (title = "Result: October 2026") => host.querySelector(`article[aria-label="${title}"]`)?.textContent ?? "";

    it("saves the shown amount and reads the month again without hiding it", async () => {
      const [answer, again] = [deferred<{ settlement: AnalyticsMonthSettlement }>(), deferred<AnalyticsMonthlyBudgetCharts>()];
      const api = fakeApi();
      api.monthlyBudgetCharts.mockResolvedValueOnce(october()).mockReturnValueOnce(again.promise);
      api.settleMonth.mockReturnValueOnce(answer.promise);
      await show(api);
      expect(host.querySelector(".budget-chip")?.textContent).not.toBe("Read only");

      await click(textButton("Mark as settled"));
      expect(api.settleMonth).toHaveBeenCalledWith({
        period: "2026-10", currency: "PLN", amount: "-350", expected_settled: null,
      });
      expect(textButton("Mark as settled").disabled).toBe(true);
      await act(async () => { answer.resolve(saved); await Promise.resolve(); });
      await settle();
      expect(api.monthlyBudgetCharts).toHaveBeenCalledTimes(2);
      expect(textButton("Mark as settled").disabled).toBe(true);
      expect(host.querySelector('[role="status"]')).toBeNull();

      await act(async () => { again.resolve(october({ move: null, settled: mark })); await Promise.resolve(); });
      await settle();
      expect(result()).toContain("Settled on Nov 22.");
      expect(textButton("Undo").disabled).toBe(false);

      api.settleMonth.mockResolvedValueOnce(saved);
      api.monthlyBudgetCharts.mockResolvedValueOnce(october());
      await click(textButton("Undo"));
      expect(api.settleMonth).toHaveBeenLastCalledWith({
        period: "2026-10", currency: "PLN", amount: null, expected_settled: mark,
      });
      expect(result()).toContain("Suggestion: move 350.00 PLN from savings.");
    });

    it("shows the new amount when the result has changed in the meantime", async () => {
      const api = fakeApi();
      api.monthlyBudgetCharts.mockResolvedValueOnce(october())
        .mockResolvedValueOnce(october({ amount: "-370", move: { direction: "from_savings", amount: "370", amount_now: null } }));
      api.settleMonth.mockResolvedValueOnce(fail(409, "budget_analytics_conflict"));
      await show(api);
      await click(textButton("Mark as settled"));
      expect(host.querySelector('[role="alert"]')?.textContent).toBe("The result has changed. This is the new amount.");
      expect(result()).toContain("−370.00 PLN");
      expect(textButton("Mark as settled").disabled).toBe(false);

      await click(labelledButton("Previous month"));
      expect(host.querySelector('[role="alert"]')?.textContent).not.toBe("The result has changed. This is the new amount.");
    });

    it("reloads and reports an external change when another tab changed the settled mark", async () => {
      const api = fakeApi();
      const reload = deferred<AnalyticsMonthlyBudgetCharts>();
      api.monthlyBudgetCharts
        .mockResolvedValueOnce(october())
        .mockReturnValueOnce(reload.promise)
        .mockResolvedValueOnce(october());
      api.settleMonth
        .mockResolvedValueOnce(fail(409, ANALYTICS_ERROR.conflict))
        .mockResolvedValueOnce(fail(409, ANALYTICS_ERROR.conflict));
      await show(api);

      await click(textButton("Mark as settled"));
      expect(api.settleMonth).toHaveBeenNthCalledWith(1, {
        period: "2026-10", currency: "PLN", amount: "-350", expected_settled: null,
      });
      // Do not flash resultConflict while the reload is still in flight (#724).
      expect(host.querySelector('[role="alert"]')?.textContent).toBe(en["budget.main.conflict"]);
      await act(async () => {
        reload.resolve(october({ move: null, settled: mark }));
        await reload.promise;
      });
      expect(host.querySelector('[role="alert"]')?.textContent).toBe(en["budget.main.conflict"]);
      expect(result()).toContain("Settled on Nov 22.");
      expect(textButton("Undo").disabled).toBe(false);

      await click(textButton("Undo"));
      expect(api.settleMonth).toHaveBeenNthCalledWith(2, {
        period: "2026-10", currency: "PLN", amount: null, expected_settled: mark,
      });
      expect(host.querySelector('[role="alert"]')?.textContent).toBe(en["budget.main.conflict"]);
      expect(result()).toContain("Suggestion: move 350.00 PLN from savings.");
      expect(textButton("Mark as settled").disabled).toBe(false);
    });

    it("keeps the screen when the change couldn't be saved", async () => {
      const api = fakeApi();
      api.monthlyBudgetCharts.mockResolvedValueOnce(october());
      api.settleMonth.mockResolvedValueOnce(fail(0, "budget_network"));
      await show(api);
      await click(textButton("Mark as settled"));
      expect(host.querySelector('[role="alert"]')?.textContent).toBe("Could not save. Try again.");
      expect(textButton("Mark as settled").disabled).toBe(false);
      expect(api.monthlyBudgetCharts).toHaveBeenCalledTimes(1);
    });

    it("reads another month again if the answer comes after the person went there", async () => {
      const answer = deferred<{ settlement: AnalyticsMonthSettlement }>();
      const api = fakeApi();
      const past = { period: "2026-10", summary: { start_budget: "1000", spent: "1350", remaining: "-350" }, forecast: null };
      api.monthlyBudgetCharts.mockResolvedValueOnce(october())
        .mockResolvedValueOnce(ok(monthlyBudgetChartsOf({ ...past, month_result: monthResultOf() })))
        .mockResolvedValueOnce(ok(monthlyBudgetChartsOf({ ...past, month_result: monthResultOf({ move: null, settled: mark }) })));
      api.settleMonth.mockReturnValueOnce(answer.promise);
      await show(api);
      await click(textButton("Mark as settled"));
      await click(labelledButton("Previous month"));
      expect(textButton("Mark as settled").disabled).toBe(false);
      await act(async () => { answer.resolve(saved); await Promise.resolve(); });
      await settle();
      expect(api.monthlyBudgetCharts.mock.calls.map(([period]) => period)).toEqual([undefined, "2026-10", "2026-10"]);
      expect(result("Remaining")).toContain("Settled on Nov 22.");
      expect(host.querySelector('[role="alert"]')).toBeNull();
    });

    it("says in another month that the save failed, until the next save", async () => {
      const answer = deferred<{ settlement: AnalyticsMonthSettlement }>();
      const api = fakeApi();
      const past = { period: "2026-10", summary: { start_budget: "1000", spent: "1350", remaining: "-350" }, forecast: null };
      api.monthlyBudgetCharts.mockResolvedValueOnce(october())
        .mockResolvedValue(ok(monthlyBudgetChartsOf({ ...past, month_result: monthResultOf() })));
      api.settleMonth.mockReturnValueOnce(answer.promise);
      await show(api);
      await click(textButton("Mark as settled"));
      await click(labelledButton("Previous month"));
      await act(async () => { answer.resolve(fail(0, "budget_network")); await Promise.resolve(); });
      await settle();
      expect(host.querySelector('[role="alert"]')?.textContent).toBe("October 2026 · Could not save. Try again.");
      expect(textButton("Mark as settled").disabled).toBe(false);

      api.settleMonth.mockResolvedValueOnce(saved);
      await click(textButton("Mark as settled"));
      expect(host.querySelector('[role="alert"]')).toBeNull();
    });

    it("doesn't explain a changed result in another month, but reads that month again", async () => {
      const answer = deferred<{ settlement: AnalyticsMonthSettlement }>();
      const api = fakeApi();
      const past = { period: "2026-10", summary: { start_budget: "1000", spent: "1350", remaining: "-350" }, forecast: null };
      api.monthlyBudgetCharts.mockResolvedValueOnce(october())
        .mockResolvedValue(ok(monthlyBudgetChartsOf({ ...past, month_result: monthResultOf() })));
      api.settleMonth.mockReturnValueOnce(answer.promise);
      await show(api);
      await click(textButton("Mark as settled"));
      await click(labelledButton("Previous month"));
      await act(async () => { answer.resolve(fail(409, "budget_analytics_conflict")); await Promise.resolve(); });
      await settle();
      expect([...host.querySelectorAll('[role="alert"]')].map((alert) => alert.textContent))
        .toEqual(["October 2026 · Could not save. Try again."]);
      expect(api.monthlyBudgetCharts).toHaveBeenCalledTimes(3);
    });

    it("settles the month in the currency on the screen", async () => {
      const api = fakeApi();
      api.monthlyBudgetCharts.mockResolvedValue(ok(monthlyBudgetChartsOf({
        currency: "EUR", available_currencies: ["EUR", "PLN"], month_result: monthResultOf(),
      })));
      api.settleMonth.mockResolvedValueOnce(saved);
      await show(api);
      await act(async () => {
        const select = host.querySelector<HTMLSelectElement>('select[name="currency"]');
        if (select === null) throw new Error("no currency");
        select.value = "EUR";
        select.dispatchEvent(new Event("change", { bubbles: true }));
        await Promise.resolve();
      });
      await settle();
      await click(textButton("Mark as settled"));
      expect(api.settleMonth).toHaveBeenCalledWith({
        period: "2026-10", currency: "EUR", amount: "-350", expected_settled: null,
      });
    });

    it("leaves the budget when saving shows that access is gone", async () => {
      const api = fakeApi();
      api.monthlyBudgetCharts.mockResolvedValueOnce(october());
      api.settleMonth.mockResolvedValueOnce(fail(403, "forbidden"));
      const onAccessLoss = vi.fn((answer: AccessResult) => !answer.ok);
      await show(api, { onAccessLoss });
      await click(textButton("Mark as settled"));
      expect(onAccessLoss).toHaveBeenLastCalledWith(fail(403, "forbidden"));
      expect(api.monthlyBudgetCharts).toHaveBeenCalledTimes(1);
      expect(host.querySelector('[role="alert"]')).toBeNull();
    });

    it("shows the result without buttons to a person who can only read", async () => {
      const api = fakeApi();
      api.monthlyBudgetCharts.mockResolvedValueOnce(october());
      await show(api, { readOnly: true });
      expect(host.querySelector(".budget-chip")?.textContent).toBe("Read only");
      expect(result()).toContain("Suggestion: move 350.00 PLN from savings.");
      expect([...host.querySelectorAll("button")].map((button) => button.textContent)).not.toContain("Mark as settled");
    });
  });
});
