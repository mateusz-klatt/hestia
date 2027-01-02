import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadLocale } from "../../i18n";
import type { BudgetApi, BudgetResult } from "../api";
import { account } from "../fixtures";
import { formatDay } from "../payslips_model";
import { categoryList, forecastCurrencyTotal, forecastDeduplication, forecastItem, forecastOf, mortgageSaved,
  mortgageSchedule, mortgagesOf } from "./fixtures";
import { ForecastView } from "./forecast";
import { ANALYTICS_ERROR } from "./model";
import type { AnalyticsForecast, AnalyticsMortgages } from "./model";

const accounts = [account({
  id: "acc-1",
  display: { product: "Synthetic Main", currency: "PLN", masked_suffix: "0001", source: "offline_import", observed_at: 1, imported_at: 2 },
  observed_balance_currencies: ["EUR"],
})];

const limit = { ok: false, status: 413, error: ANALYTICS_ERROR.limit } as const;
const exact = "12345678901234567890.05";

type AccessResult = { ok: boolean; status?: number; error?: string };

function ok<T>(data: T): BudgetResult<T> { return { ok: true, data }; }

function deferred<T>(): { promise: Promise<BudgetResult<T>>; resolve: (result: BudgetResult<T>) => void } {
  let resolve: (result: BudgetResult<T>) => void = () => undefined;
  const promise = new Promise<BudgetResult<T>>((settle) => { resolve = settle; });
  return { promise, resolve };
}

function fakeApi() {
  return {
    forecast: vi.fn<BudgetApi["forecast"]>().mockResolvedValue(ok(forecastOf())),
    mortgages: vi.fn<BudgetApi["mortgages"]>().mockResolvedValue(ok(mortgagesOf())),
    saveMortgage: vi.fn<BudgetApi["saveMortgage"]>().mockResolvedValue(ok({ schedule: mortgageSaved() })),
    categories: vi.fn<BudgetApi["categories"]>().mockResolvedValue(ok({ categories: categoryList })),
  };
}

function withItem(label: string, currency: string): AnalyticsForecast {
  const base = forecastOf();
  const total = forecastCurrencyTotal({ currency });
  return {
    ...base,
    totals: [total],
    months: base.months.map((month) => month.month === base.start_month
      ? { ...month, items: [forecastItem({ label, currency })], currencies: [total] }
      : month),
  };
}

function populatedForecast(): AnalyticsForecast {
  const base = forecastOf();
  const loan = forecastItem({ amount: exact, expected_date: "2026-11-15" });
  const recurring = forecastItem({ source: "recurring", confidence: "high", schedule_id: null, label: "Synthetic Stream",
    currency: "EUR", amount: "49.99", expected_date: "2026-11-25", past_due: false, account_stale: true });
  const pln = forecastCurrencyTotal({ currency: "PLN", total: exact, scheduled_total: exact, estimated_total: "0" });
  const eur = forecastCurrencyTotal({ currency: "EUR", total: "49.99", scheduled_total: "0", estimated_total: "49.99" });
  return {
    ...base,
    ledger_as_of: "2026-11-08",
    freshness_stale: true,
    stale_account_ids: ["acc-1"],
    stale_account_ids_truncated: true,
    summary: { ...base.summary, selected_accounts: 3, stale_accounts: 3, overdue_mortgage_schedule_count: 1,
      lapsed_recurring_count: 1, stale_recurring_count: 2, deduped_recurring_count: 1 },
    totals: [eur, pln],
    deduplications: [forecastDeduplication({ amount: exact, matched_due_date: "2026-10-15", last_observed_date: "2026-10-16" })],
    months: base.months.map((month) => month.month === base.start_month
      ? { ...month, items: [loan, recurring], currencies: [eur, pln] }
      : month),
  };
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
  await update(() => { root.unmount(); });
  host.remove();
  await loadLocale("en");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function update(change: () => void): Promise<void> {
  await act(async () => {
    change();
    await Promise.resolve();
  });
}

async function show(api: ReturnType<typeof fakeApi>, locale = "en-US", onAccessLoss: (result: AccessResult) => boolean = () => false,
  onOpenMortgages: () => void = () => undefined, canLinkSchedules = true): Promise<void> {
  await loadLocale(locale.startsWith("pl") ? "pl" : "en");
  await update(() => {
    root.render(<ForecastView api={api} accounts={accounts} locale={locale} revision={0} canLinkSchedules={canLinkSchedules}
      onAccessLoss={onAccessLoss} onOpenMortgages={onOpenMortgages} />);
  });
}

function requireElement<T extends Element>(element: T | null, name: string): T {
  if (element === null) throw new Error(`Missing ${name}`);
  return element;
}

function select(label: string): HTMLSelectElement {
  const element = [...host.querySelectorAll("select")].find((control) =>
    [...control.labels].some((associated) => associated.textContent.startsWith(label)));
  if (element === undefined) throw new Error(`Missing select ${label}`);
  return element;
}

const horizon = () => select("Forecast horizon");
const currency = () => select("Filter forecast by currency");
const currencyOptions = () => [...currency().options].map((option) => option.value);

async function choose(select: HTMLSelectElement, value: string): Promise<void> {
  await update(() => {
    select.value = value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
}

function button(label: string): HTMLButtonElement {
  const found = [...host.querySelectorAll("button")].find((item) => item.textContent === label);
  if (found === undefined) throw new Error(`Missing button ${label}`);
  return found;
}

describe("ForecastView", () => {
  it.each([
    {
      locale: "en-US",
      disclaimer: "Estimated upcoming commitments based on your mortgage schedules and monthly recurring expense patterns (at least three occurrences). This is an estimate only — not a guarantee, cashflow balance forecast, or prediction of variable spending.",
      scheduled: "Scheduled", estimated: "Estimated", unmarked: "Unmarked", stale: "Account not up to date",
      merged: "Merged with instalment", covered: "Covered by loan schedule",
    },
    {
      locale: "pl-PL",
      disclaimer: "Szacunek nadchodzących zobowiązań na podstawie Twoich harmonogramów hipotecznych i powtarzalnych wydatków miesięcznych (co najmniej trzy wystąpienia). To wyłącznie szacunek — nie gwarancja, prognoza salda ani przewidywanie wydatków zmiennych.",
      scheduled: "Zaplanowana", estimated: "Szacowana", unmarked: "Nieoznaczona", stale: "Konto nieaktualne",
      merged: "Połączono z ratą", covered: "pokryte przez harmonogram kredytu",
    },
  ])("renders the estimate disclaimer and each status chip in $locale", async ({ locale, disclaimer, scheduled, estimated, unmarked, stale, merged, covered }) => {
    const api = fakeApi();
    api.forecast.mockResolvedValue(ok(populatedForecast()));
    await show(api, locale);

    expect(host.textContent).toContain(disclaimer);
    expect(host.textContent).toContain("Synthetic Home Loan");
    expect(host.textContent).toContain("Synthetic Stream");
    const details = [...host.querySelectorAll("details")].find((item) => item.querySelector("summary")?.textContent === merged);
    if (details === undefined) throw new Error(`Missing details ${merged}`);
    const itemChips = [...host.querySelectorAll(".budget-chip")].filter((chip) => !details.contains(chip));
    expect(itemChips.map((chip) => chip.textContent)).toEqual(expect.arrayContaining([scheduled, estimated, unmarked, stale]));

    expect(details.open).toBe(false);
    await update(() => { requireElement(details.querySelector("summary"), merged).click(); });
    expect(details.open).toBe(true);
    expect(details.textContent).toContain("Synthetic Bank Mortgage");
    expect(details.textContent).toContain("Synthetic Home Loan");
    expect(details.textContent).toContain(covered);
    expect(details.textContent).toContain(formatDay("2026-10-15", locale));
    expect(details.textContent).toContain(formatDay("2026-10-16", locale));
    expect(details.querySelector(".budget-chip")?.textContent).toBe(stale);
    expect(details.querySelector("button, input, select")).toBeNull();
  });

  it("shows linked split debits and identifies inferred matches in the audit", async () => {
    const api = fakeApi();
    const installment = forecastDeduplication({ match_type: "linked", amount_delta: "-12.50" });
    api.forecast.mockResolvedValue(ok(forecastOf({ deduplications: [
      installment,
      { ...installment, recurring_label: "Synthetic insurance", amount_delta: "-100.00" },
      forecastDeduplication({ schedule_id: "mtg-2", match_type: "inferred", amount_delta: "0.50" }),
    ] })));
    await show(api);
    expect(host.querySelectorAll(".budget-status-region:empty")).toHaveLength(1);
    const audit = host.querySelector("details.budget-recurring-evidence");
    expect(audit?.querySelectorAll("li")).toHaveLength(3);
    expect(audit?.textContent).toContain("Synthetic insurance");
    expect(audit?.textContent).toContain("Amount difference −12.50 PLN");
    expect(audit?.textContent).toContain("Amount difference 0.50 PLN");
    expect(audit?.textContent).toContain("Inferred match");
  });

  it("links a recurring debit to an enabled schedule in the same currency and refreshes the forecast", async () => {
    const api = fakeApi();
    const reference = { hash: "a".repeat(64), last4: "0001" };
    const oldReference = { hash: "b".repeat(64), last4: "0002" };
    const recurring = forecastItem({
      source: "recurring", schedule_id: null, confidence: "high", label: "RATA KREDYTU NR ••••0001",
      match_references: [reference],
    });
    const base = withItem("Kredyt syntetyczny", "PLN");
    const unlinked = {
      ...base,
      months: base.months.map((month) => month.month === base.start_month ? { ...month, items: [recurring] } : month),
    };
    api.forecast.mockResolvedValueOnce(ok(unlinked)).mockResolvedValueOnce(ok({
      ...base,
      deduplications: [forecastDeduplication({ recurring_label: recurring.label, match_type: "linked" })],
    }));
    api.mortgages.mockResolvedValue(ok(mortgagesOf([
      mortgageSchedule({ version: 7, match_references: [oldReference] }),
      mortgageSchedule({ id: "foreign", currency: "EUR" }),
      mortgageSchedule({ id: "disabled", enabled: false }),
    ], [], { match_references_supported: true })));
    await show(api, "pl-PL");

    expect(api.mortgages).not.toHaveBeenCalled();
    await update(() => { button("Powiąż z harmonogramem").click(); });
    const picker = select("Wybierz harmonogram");
    expect([...picker.options].map((option) => option.value)).toEqual(["", "mtg-1"]);
    expect(button("Zapisz harmonogram").disabled).toBe(true);
    await choose(picker, "mtg-1");
    await update(() => { button("Zapisz harmonogram").click(); });

    expect(api.saveMortgage).toHaveBeenCalledExactlyOnceWith({
      schedule_id: "mtg-1", label: "Synthetic Home Loan", amount: "2450.5", currency: "PLN", due_day: 10,
      start_date: "2026-01-01", end_date: null, remind_days_before: 5, destination_kind: "owner_inbox",
      enabled: true, expected_version: 7, match_references: [oldReference, reference],
    });
    expect(api.forecast).toHaveBeenCalledTimes(2);
    expect(host.querySelector("section.budget-month")?.textContent).not.toContain(recurring.label);
    expect(host.textContent).toContain("Powiązano płatność z harmonogramem.");
    expect(host.textContent).toContain("pokryte przez harmonogram kredytu");
  });

  it("lets owners pin an inferred audit match with an explicit reference", async () => {
    const api = fakeApi();
    const references = [{ hash: "c".repeat(64), last4: "0003" }, { hash: "d".repeat(64), last4: "0004" }];
    api.forecast.mockResolvedValueOnce(ok(forecastOf({ deduplications: [
      forecastDeduplication({ match_type: "inferred", match_references: references }),
      forecastDeduplication({ match_type: "linked", match_references: references }),
    ] })));
    api.mortgages.mockResolvedValue(ok(mortgagesOf([mortgageSchedule()], [], { match_references_supported: true })));
    await show(api);
    const audit = requireElement(host.querySelector("details"), "audit");
    await update(() => { requireElement(audit.querySelector("summary"), "audit summary").click(); });

    expect(audit.querySelectorAll("button")).toHaveLength(1);
    await update(() => { button("Link to schedule").click(); });
    expect(select("Choose a schedule").value).toBe("mtg-1");
    expect(button("Save schedule").disabled).toBe(true);
    const referencePicker = select("Choose a loan reference");
    expect([...referencePicker.options].map((option) => option.text)).toEqual(["—", "••••0003", "••••0004"]);
    await choose(referencePicker, "1");
    await update(() => { button("Save schedule").click(); });
    expect(api.saveMortgage).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      schedule_id: "mtg-1", match_references: [references[1]],
    }));
  });

  it("keeps the audit read-only without budget edit permission", async () => {
    const api = fakeApi();
    api.forecast.mockResolvedValue(ok(forecastOf({ deduplications: [
      forecastDeduplication({ match_type: "inferred", match_references: [{ hash: "a".repeat(64), last4: "A001" }] }),
    ] })));
    await show(api, "en-US", undefined, undefined, false);

    expect(host.querySelector("details button")).toBeNull();
    expect(host.textContent).toContain("Covered by loan schedule");
  });

  it.each([
    { locale: "en-US", badge: "≈ estimated", merged: "Merged with instalment" },
    { locale: "pl-PL", badge: "≈ szacowane", merged: "Połączono z ratą" },
  ])("shows a category baseline estimate badge in $locale", async ({ locale, badge, merged }) => {
    const api = fakeApi();
    const base = forecastOf();
    const estimate = {
      ...forecastItem({
        schedule_id: null, label: "Electricity", amount: "180.5", currency: "PLN",
        expected_date: "2026-11-28", past_due: false, account_stale: false,
      }),
      source: "category_baseline",
      confidence: "estimated",
    } as unknown as ReturnType<typeof forecastItem>;
    const total = forecastCurrencyTotal({ currency: "PLN", total: "180.5", scheduled_total: "0", estimated_total: "180.5" });
    api.forecast.mockResolvedValue(ok({
      ...base,
      totals: [total],
      deduplications: [forecastDeduplication()],
      months: base.months.map((month) => month.month === base.start_month
        ? { ...month, items: [estimate], currencies: [total] }
        : month),
    }));
    await show(api, locale);

    const month = requireElement(host.querySelector("section.budget-month"), "month");
    expect([...month.querySelectorAll(".budget-chip")].map((chip) => chip.textContent)).toEqual([badge]);
    expect(month.textContent).toContain("Electricity");
    expect(month.textContent).toContain(formatDay("2026-11-28", locale));
    expect(host.textContent).not.toContain(locale === "pl-PL" ? "Korekty szacunku" : "Category estimate adjustments");
    expect(host.textContent).not.toContain(locale === "pl-PL" ? "Uwzględniono" : "Counted on");

    const mergedDetails = [...host.querySelectorAll("details")].find((item) => item.querySelector("summary")?.textContent === merged);
    if (mergedDetails === undefined) throw new Error("Missing forecast details");
    await update(() => { requireElement(mergedDetails.querySelector("summary"), merged).click(); });
    expect(mergedDetails.open).toBe(true);
    expect(mergedDetails.textContent).toContain("→");
    expect(mergedDetails.textContent).toContain(locale === "pl-PL" ? "Termin raty" : "Instalment due");
  });

  it("renders the owner's forecast example rounded to grosze in Polish and preserves unrounded scheduled amounts", async () => {
    const api = fakeApi();
    const base = forecastOf();
    const scheduledNov = forecastItem({
      source: "mortgage", confidence: "scheduled", schedule_id: "mtg-1", label: "Kredyt hipoteczny",
      amount: "10355.74", currency: "PLN", expected_date: "2026-11-10", past_due: false, account_stale: false,
    });
    const electricity = forecastItem({
      source: "category_baseline", confidence: "estimated", schedule_id: null, label: "Prąd",
      amount: "54.335", currency: "PLN", expected_date: "2026-11-28", past_due: false, account_stale: false,
    });
    const groceries = forecastItem({
      source: "category_baseline", confidence: "estimated", schedule_id: null, label: "Zakupy",
      amount: "3669.6875", currency: "PLN", expected_date: "2026-11-29", past_due: false, account_stale: false,
    });
    const novTotal = forecastCurrencyTotal({
      currency: "PLN", total: "14079.7625", scheduled_total: "10355.74", estimated_total: "3724.0225",
    });
    const scheduledDec = forecastItem({
      source: "mortgage", confidence: "scheduled", schedule_id: "mtg-2", label: "Exact Schedule",
      amount: "1234.567", currency: "PLN", expected_date: "2026-12-10", past_due: false, account_stale: false,
    });
    const decTotal = forecastCurrencyTotal({
      currency: "PLN", total: "1234.567", scheduled_total: "1234.567", estimated_total: "0",
    });
    const mixedPrecisionJan = forecastItem({
      source: "mortgage", confidence: "scheduled", schedule_id: "mtg-3", label: "Scheduled Part",
      amount: "100.004", currency: "PLN", expected_date: "2027-01-10", past_due: false, account_stale: false,
    });
    const estimatedJan = forecastItem({
      source: "category_baseline", confidence: "estimated", schedule_id: null, label: "Estimated Part",
      amount: "50.004", currency: "PLN", expected_date: "2027-01-20", past_due: false, account_stale: false,
    });
    const janTotal = forecastCurrencyTotal({
      currency: "PLN", total: "150.008", scheduled_total: "100.004", estimated_total: "50.004",
    });
    api.forecast.mockResolvedValue(ok({
      ...base,
      totals: [novTotal],
      months: [
        { month: "2026-11", currencies: [novTotal], items: [scheduledNov, electricity, groceries] },
        { month: "2026-12", currencies: [decTotal], items: [scheduledDec] },
        { month: "2027-01", currencies: [janTotal], items: [mixedPrecisionJan, estimatedJan] },
      ],
    }));
    await show(api, "pl-PL");

    const normalize = (value: string | null | undefined) => (value ?? "").replace(/\s+/g, " ");
    const sections = [...host.querySelectorAll("section.budget-month")];
    const novSection = normalize(sections[0]?.textContent);
    expect(novSection).toContain("Razem14 079,76 PLN");
    expect(novSection).toContain("Zaplanowane10 355,74 PLN");
    expect(novSection).toContain("Szacowane3 724,02 PLN");
    expect(novSection).toContain("Prąd54,34 PLN");
    expect(novSection).toContain("≈ szacowane");
    expect(novSection).not.toContain("14 079,7625");
    expect(novSection).not.toContain("3 724,0225");
    expect(novSection).not.toContain("54,335");

    // Purely scheduled month preserves every fractional digit.
    const decSection = normalize(sections[1]?.textContent);
    expect(decSection).toContain("Razem1 234,567 PLN");
    expect(decSection).toContain("Zaplanowane1 234,567 PLN");
    expect(decSection).toContain("Exact Schedule1 234,567 PLN");

    // Mixed total sums the rounded parts (100.00 + 50.00 = 150.00, not 150.01), including the mixed scheduled subtotal.
    const janSection = normalize(sections[2]?.textContent);
    expect(janSection).toContain("Razem150,00 PLN");
    expect(janSection).toContain("Zaplanowane100,00 PLN");
    expect(janSection).toContain("Szacowane50,00 PLN");
    expect(janSection).toContain("Scheduled Part100,004 PLN");
    expect(janSection).toContain("Estimated Part50,00 PLN");

    const table = requireElement(host.querySelector("table"), "monthly totals table");
    const rowCells = [...table.querySelectorAll("tbody td")].map((cell) => normalize(cell.textContent));
    expect(rowCells).toEqual(["14 079,76 PLN", "1 234,567 PLN", "150,00 PLN"]);
  });

  it("scales forecast chart bars from the same rounded totals shown in the table", async () => {
    const api = fakeApi();
    const base = forecastOf();
    const tinyItem = forecastItem({
      source: "category_baseline", confidence: "estimated", schedule_id: null, label: "Tiny Estimate",
      amount: "0.004", currency: "PLN", expected_date: "2026-11-28", past_due: false, account_stale: false,
    });
    const tinyTotal = forecastCurrencyTotal({
      currency: "PLN", total: "0.004", scheduled_total: "0", estimated_total: "0.004",
    });
    api.forecast.mockResolvedValueOnce(ok({
      ...base,
      totals: [tinyTotal],
      months: [{ month: "2026-11", currencies: [tinyTotal], items: [tinyItem] }],
    }));
    await show(api, "en-US");

    const svg = requireElement(host.querySelector('svg[role="img"][aria-label="Monthly forecast totals in PLN"]'), "chart");
    const accentBars = [...svg.querySelectorAll('rect[fill="var(--accent)"]')];
    expect(accentBars).toHaveLength(1);
    expect(accentBars[0]?.getAttribute("width")).toBe("0");
    expect(host.querySelector("table tbody td")?.textContent).toBe("0.00 PLN");

    // When one month rounds to 0.00 and another has 100.00, only the nonzero rounded month gets bar width.
    const halfItem = forecastItem({
      source: "category_baseline", confidence: "estimated", schedule_id: null, label: "Half Estimate",
      amount: "50.004", currency: "PLN", expected_date: "2026-12-28", past_due: false, account_stale: false,
    });
    const halfTotal = forecastCurrencyTotal({
      currency: "PLN", total: "50.004", scheduled_total: "0", estimated_total: "50.004",
    });
    const fullItem = forecastItem({
      source: "category_baseline", confidence: "estimated", schedule_id: null, label: "Full Estimate",
      amount: "100.00", currency: "PLN", expected_date: "2027-01-28", past_due: false, account_stale: false,
    });
    const fullTotal = forecastCurrencyTotal({
      currency: "PLN", total: "100.00", scheduled_total: "0", estimated_total: "100.00",
    });
    api.forecast.mockResolvedValueOnce(ok({
      ...base,
      totals: [fullTotal],
      months: [
        { month: "2026-11", currencies: [tinyTotal], items: [tinyItem] },
        { month: "2026-12", currencies: [halfTotal], items: [halfItem] },
        { month: "2027-01", currencies: [fullTotal], items: [fullItem] },
      ],
    }));
    await choose(horizon(), "6");
    const updatedSvg = requireElement(host.querySelector('svg[role="img"][aria-label="Monthly forecast totals in PLN"]'), "chart");
    const widths = [...updatedSvg.querySelectorAll('rect[fill="var(--accent)"]')].map((bar) => bar.getAttribute("width"));
    expect(widths).toEqual(["0", "124", "248"]);
  });

  it("labels each currency chart and shows exact monthly totals in text tables", async () => {
    const api = fakeApi();
    api.forecast.mockResolvedValue(ok(populatedForecast()));
    await show(api);

    for (const code of ["PLN", "EUR"]) {
      const chart = host.querySelector(`svg[role="img"][aria-label="Monthly forecast totals in ${code}"]`);
      expect(chart?.querySelector("rect")).toBeInstanceOf(SVGElement);
    }
    const tables = [...host.querySelectorAll("table")];
    const pln = tables.find((table) => table.caption?.textContent === "Monthly totals · PLN");
    const eur = tables.find((table) => table.caption?.textContent === "Monthly totals · EUR");
    expect(pln?.textContent).toContain("12,345,678,901,234,567,890.05 PLN");
    expect(eur?.textContent).toContain("49.99 EUR");
    expect(pln?.textContent).not.toContain("EUR");
    expect(eur?.textContent).not.toContain("PLN");
  });

  it.each([
    { locale: "en-US", months: ["November 2026", "December 2026", "January 2027"] },
    { locale: "pl-PL", months: ["listopad 2026", "grudzień 2026", "styczeń 2027"] },
  ])("localizes the month sections and table row headers in $locale", async ({ locale, months }) => {
    const api = fakeApi();
    api.forecast.mockResolvedValue(ok(populatedForecast()));
    await show(api, locale);

    const sections = [...host.querySelectorAll("section.budget-month")];
    expect(sections.map((section) => section.getAttribute("aria-label"))).toEqual(months);
    expect(sections.map((section) => section.querySelector("h4")?.textContent)).toEqual(months);
    const tables = host.querySelectorAll("table");
    expect(tables).toHaveLength(2);
    for (const table of tables) {
      expect([...table.querySelectorAll('th[scope="row"]')].map((header) => header.textContent)).toEqual(months);
    }
  });

  it("refetches for horizons and currencies without writing storage or the URL", async () => {
    const api = fakeApi();
    api.forecast.mockResolvedValueOnce(ok({
      ...withItem("Synthetic GBP loan", "GBP"), deduplications: [forecastDeduplication({ currency: "CAD" })],
    }));
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    const pushState = vi.spyOn(History.prototype, "pushState");
    const replaceState = vi.spyOn(History.prototype, "replaceState");
    await show(api);

    expect(horizon().value).toBe("3");
    expect(api.forecast).toHaveBeenLastCalledWith(3, undefined);
    expect(currencyOptions()).toEqual(["", "CAD", "EUR", "GBP", "PLN"]);
    await choose(horizon(), "6");
    expect(api.forecast).toHaveBeenLastCalledWith(6, undefined);
    await choose(currency(), "PLN");
    expect(api.forecast).toHaveBeenLastCalledWith(6, "PLN");
    await choose(horizon(), "12");
    expect(api.forecast).toHaveBeenLastCalledWith(12, "PLN");
    await choose(currency(), "");
    expect(api.forecast).toHaveBeenLastCalledWith(12, undefined);
    expect(setItem).not.toHaveBeenCalled();
    expect(pushState).not.toHaveBeenCalled();
    expect(replaceState).not.toHaveBeenCalled();
  });

  it("discards a successful forecast after a newer request has rendered", async () => {
    const old = deferred<AnalyticsForecast>();
    const api = fakeApi();
    api.forecast.mockReturnValueOnce(old.promise).mockResolvedValueOnce(ok(withItem("Fresh EUR", "EUR")));
    await show(api);

    await choose(currency(), "EUR");
    expect(host.textContent).toContain("Fresh EUR");
    await update(() => { old.resolve(ok(withItem("Stale PLN", "PLN"))); });
    expect(host.textContent).toContain("Fresh EUR");
    expect(host.textContent).not.toContain("Stale PLN");
  });

  it.each([
    { status: 400, error: ANALYTICS_ERROR.invalidRequest },
    { status: 500, error: "budget_internal_error" },
  ])("shows an alert and clears loaded data when the current request returns $status", async ({ status, error }) => {
    const api = fakeApi();
    api.forecast.mockResolvedValueOnce(ok(populatedForecast())).mockResolvedValueOnce({ ok: false, status, error });
    await show(api);
    expect(host.textContent).toContain("Synthetic Home Loan");
    expect(host.textContent).toContain("Synthetic Bank Mortgage");
    expect(host.querySelector('svg[role="img"]')).not.toBeNull();

    await choose(currency(), "EUR");

    expect(api.forecast).toHaveBeenLastCalledWith(3, "EUR");
    expect(host.querySelector('[role="alert"]')?.textContent).toBe("The forecast could not be loaded. Try again.");
    expect(host.querySelector('svg[role="img"]')).toBeNull();
    expect(host.querySelector("details")).toBeNull();
    expect(host.textContent).not.toContain("Synthetic Home Loan");
    expect(host.textContent).not.toContain("Synthetic Bank Mortgage");
  });

  it.each([401, 403])("passes a superseded %i to the access barrier before dropping it", async (status) => {
    const old = deferred<AnalyticsForecast>();
    const api = fakeApi();
    api.forecast.mockReturnValueOnce(old.promise).mockResolvedValueOnce(ok(withItem("Fresh EUR", "EUR")));
    const barrier = vi.fn((result: AccessResult) => !result.ok && result.status === status);
    await show(api, "en-US", barrier);
    await choose(currency(), "EUR");
    expect(host.textContent).toContain("Fresh EUR");

    const refusal = { ok: false, status, error: status === 401 ? "budget_not_signed_in" : "budget_forbidden" } as const;
    await update(() => { old.resolve(refusal); });
    expect(barrier).toHaveBeenLastCalledWith(refusal);
    expect(host.textContent).toContain("Fresh EUR");
  });

  it("recovers from an initial 413 with account currencies, mortgage currencies, and a manual code", async () => {
    const schedules = deferred<AnalyticsMortgages>();
    const api = fakeApi();
    api.forecast.mockResolvedValueOnce(limit).mockResolvedValueOnce(ok(withItem("Synthetic CHF loan", "CHF")))
      .mockResolvedValueOnce(ok(withItem("Synthetic CAD loan", "CAD")));
    api.mortgages.mockReturnValueOnce(schedules.promise);
    await show(api);

    expect(host.querySelector('[role="alert"]')?.textContent).toMatch(/currency.*horizon/i);
    expect(currency().disabled).toBe(false);
    expect(currencyOptions()).toEqual(["", "EUR", "PLN"]);
    expect(api.mortgages).toHaveBeenCalledTimes(1);
    await update(() => { schedules.resolve(ok(mortgagesOf([mortgageSchedule({ currency: "CHF" })]))); });
    expect(currencyOptions()).toEqual(["", "CHF", "EUR", "PLN"]);

    await choose(currency(), "CHF");
    expect(api.forecast).toHaveBeenLastCalledWith(3, "CHF");
    expect(host.textContent).toContain("Synthetic CHF loan");

    const input = requireElement(host.querySelector<HTMLInputElement>("form input"), "currency code field");
    await update(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, "cad");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await update(() => { button("Apply currency").click(); });
    expect(api.forecast).toHaveBeenLastCalledWith(3, "CAD");
    expect(host.textContent).toContain("Synthetic CAD loan");
    expect(currency().value).toBe("CAD");
  });

  it("lets the user shorten the default horizon to 1 month after a 413", async () => {
    const oneMonth = withItem("Synthetic one-month loan", "PLN");
    const api = fakeApi();
    api.forecast.mockResolvedValueOnce(limit).mockResolvedValueOnce(ok({
      ...oneMonth, horizon_months: 1, end_month: oneMonth.start_month, months: oneMonth.months.slice(0, 1),
    }));
    await show(api);

    expect(api.forecast).toHaveBeenNthCalledWith(1, 3, undefined);
    expect(horizon().value).toBe("3");
    expect([...horizon().options].map(({ value, text }) => [value, text])).toEqual([
      ["1", "1 month"], ["3", "3 months"], ["6", "6 months"], ["12", "12 months"],
    ]);
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("choose a shorter horizon");

    await choose(horizon(), "1");

    expect(api.forecast).toHaveBeenNthCalledWith(2, 1, undefined);
    expect(horizon().value).toBe("1");
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.textContent).toContain("Synthetic one-month loan");
  });

  it("checks access loss from a superseded mortgage fallback", async () => {
    const schedules = deferred<AnalyticsMortgages>();
    const api = fakeApi();
    api.forecast.mockResolvedValueOnce(limit).mockResolvedValueOnce(ok(withItem("Fresh EUR", "EUR")));
    api.mortgages.mockReturnValueOnce(schedules.promise);
    const barrier = vi.fn((result: AccessResult) => !result.ok && result.status === 403);
    await show(api, "en-US", barrier);
    await choose(currency(), "EUR");

    const refusal = { ok: false, status: 403, error: "budget_forbidden" } as const;
    await update(() => { schedules.resolve(refusal); });
    expect(barrier).toHaveBeenLastCalledWith(refusal);
    expect(host.textContent).toContain("Fresh EUR");
  });

  it.each([
    {
      locale: "en-US",
      note: "Skipped the estimate for: another category, Synthetic Food (already forecast as a fixed payment)",
    },
    {
      locale: "pl-PL",
      note: "Pominięto szacunek dla: inna kategoria, Synthetic Food (już prognozowane jako stała płatność)",
    },
  ])("names a skipped category baseline in $locale", async ({ locale, note }) => {
    const api = fakeApi();
    const base = forecastOf();
    api.forecast.mockResolvedValue(ok(forecastOf({
      summary: {
        ...base.summary,
        baseline_conflicts: [
          { category_id: "cat-food", reason: "recurring" },
          { category_id: "cat-food", reason: "mortgage" },
          { category_id: "cat-missing", reason: "recurring" },
        ],
      },
    })));
    await show(api, locale);

    expect(api.categories).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain(note);
    expect(host.textContent).not.toContain("cat-food");
    expect(host.textContent).not.toContain("cat-missing");
    expect(host.textContent).not.toContain("Synthetic Old");
  });

  it("keeps an unrecognised category in the note as a generic entry", async () => {
    const api = fakeApi();
    const base = forecastOf();
    api.forecast.mockResolvedValue(ok(forecastOf({
      summary: { ...base.summary, baseline_conflicts: [{ category_id: "cat-missing", reason: "mortgage" }] },
    })));
    await show(api);

    expect(host.textContent).toContain(
      "Skipped the estimate for: another category (already forecast as a fixed payment)",
    );
    expect(host.textContent).not.toContain("cat-missing");
  });

  it("treats a missing baseline_conflicts list as empty", async () => {
    const api = fakeApi();
    const base = forecastOf();
    const summary = { ...base.summary };
    delete summary.baseline_conflicts;
    api.forecast.mockResolvedValue(ok(forecastOf({ summary })));
    await show(api);

    expect(api.categories).not.toHaveBeenCalled();
    expect(host.textContent).not.toContain("Skipped the estimate");
    expect(host.textContent).not.toContain("Pominięto szacunek");
  });

  it("notes a skipped baseline without a category id when names cannot be loaded", async () => {
    const api = fakeApi();
    const base = forecastOf();
    api.forecast.mockResolvedValue(ok(forecastOf({
      summary: { ...base.summary, baseline_conflicts: [{ category_id: "cat-food", reason: "recurring" }] },
    })));
    api.categories.mockResolvedValue({ ok: false, status: 500, error: "budget_internal_error" });
    await show(api);

    expect(host.textContent).toContain("Skipped an estimate for a category that is already forecast as a fixed payment");
    expect(host.textContent).not.toContain("cat-food");
  });

  it("does not mention a skipped baseline when every configured category is estimated", async () => {
    const api = fakeApi();
    await show(api);
    expect(api.categories).not.toHaveBeenCalled();
    expect(host.textContent).not.toContain("Skipped the estimate");
    expect(host.textContent).not.toContain("Pominięto szacunek");
  });

  it("offers mortgage reminders and shows dates and stale account names", async () => {
    const api = fakeApi();
    const openMortgages = vi.fn();
    api.forecast.mockResolvedValue(ok(populatedForecast()));
    await show(api, "en-US", () => false, openMortgages);

    expect(host.textContent).toContain("Ledger data as of Nov 8, 2026");
    expect(host.textContent).toContain("1 mortgage schedule overdue from prior months");
    expect(host.textContent).toContain("2 recurring hints from stale accounts");
    expect(host.textContent).toContain("3 stale accounts");
    expect(host.textContent).toContain("2 more stale accounts omitted from this list.");
    expect(host.textContent).toContain("Synthetic Main ••0001");
    expect(host.textContent).not.toContain("acc-1");
    await update(() => { button("Open mortgage reminders").click(); });
    expect(openMortgages).toHaveBeenCalledOnce();
  });

  it("names no problem when there is none, and labels the chart with month names", async () => {
    const api = fakeApi();
    const { stale_accounts, stale_recurring_count, overdue_mortgage_schedule_count, ...summary } = populatedForecast().summary;
    expect([stale_accounts, stale_recurring_count, overdue_mortgage_schedule_count]).not.toContain(0);
    api.forecast.mockResolvedValue(ok({ ...populatedForecast(), freshness_stale: false, stale_account_ids: [],
      stale_account_ids_truncated: false,
      summary: { ...summary, stale_accounts: 0, stale_recurring_count: 0, overdue_mortgage_schedule_count: 0 } }));
    await show(api);

    expect(host.querySelector(".budget-facts, .budget-warn, .budget-notice")).toBeNull();
    const chart = requireElement(host.querySelector('svg[role="img"]'), "chart");
    expect(chart.querySelector("text")?.textContent).toBe("Nov");

    await show(api, "fa");
    const faChart = requireElement(host.querySelector('svg[role="img"]'), "chart");
    expect(faChart.querySelector("text")?.textContent).toContain("نوامبر");
  });

  it("shows an empty state for both all-currency and filtered responses", async () => {
    const api = fakeApi();
    await show(api);

    expect(host.textContent).toContain("No upcoming commitments in this period.");
    expect(host.querySelector('svg[role="img"]')).toBeNull();
    await choose(currency(), "EUR");
    expect(host.textContent).toContain("No upcoming commitments in EUR in this period.");
  });
});
