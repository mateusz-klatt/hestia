// Synthetic data only: no real account, person, amount or bank values.
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadLocale } from "../../i18n";
import { monthForecastOf, monthForecastPayment, monthlyBudgetExpectedIncome, monthlyBudgetOf,
  monthlyBudgetPassThrough } from "./fixtures";
import type { AnalyticsMonthForecast, AnalyticsMonthlyBudget } from "./model";
import { MonthSummary } from "./month_summary";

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
  vi.unstubAllGlobals();
});

async function show(data: AnalyticsMonthlyBudget, language: "en" | "pl" = "en"): Promise<void> {
  const { summary } = data;
  if (summary === null) throw new Error("Missing month summary");
  await loadLocale(language);
  await act(async () => {
    root.render(<MonthSummary data={data} summary={summary} locale={language === "pl" ? "pl-PL" : "en-US"} />);
    await Promise.resolve();
  });
}

const showForecast = (changes: Partial<AnalyticsMonthForecast>) => show(monthlyBudgetOf({ forecast: monthForecastOf(changes) }));

const textOf = (element: Element | null | undefined) => (element?.textContent ?? "").replace(/\s+/g, " ").trim();
const titles = () => [...host.querySelectorAll("article")].map((item) => item.getAttribute("aria-label"));

function tile(title: string): Element {
  const found = host.querySelector(`article[aria-label="${title}"]`);
  if (found === null) throw new Error(`Missing tile ${title}`);
  return found;
}

function headline(title: string): { text: string; alarm: boolean } {
  const element = tile(title).querySelector(".budget-headline");
  return { text: textOf(element), alarm: element?.getAttribute("data-alarm") === "true" };
}

const chips = (title: string) => [...tile(title).querySelectorAll(".budget-chip")].map(textOf);

/** Each term of a tile with its value. */
const lines = (title: string) => [...tile(title).querySelectorAll("dt")]
  .map((term) => [textOf(term), textOf(term.nextElementSibling)]);

describe("MonthSummary", () => {
  it("answers what is left, how the month ends and what can go to savings", async () => {
    await show(monthlyBudgetOf());
    expect(titles()).toEqual(["Remaining now", "Forecast for the month end", "You can move to savings"]);
    expect(headline("Remaining now")).toEqual({ text: "4,679.50 PLN", alarm: false });
    expect(lines("Remaining now")).toEqual([["Budget received", "5,000.00 PLN"], ["Spent to date", "320.50 PLN"]]);
    expect(host.querySelector("progress")?.value).toBe(6);
    expect(headline("Forecast for the month end")).toEqual({ text: "3,879.50 PLN", alarm: false });
    // Nothing is expected, blocked or due, so those lines are left out.
    expect(lines("Forecast for the month end").map(([label]) => label))
      .toEqual(["Remaining now", "Everyday spending at this pace", "Forecast for the month end"]);
    expect(headline("You can move to savings")).toEqual({ text: "5,200.00 PLN", alarm: false });
    expect(lines("You can move to savings"))
      .toEqual([["Left without next month's income", "6,000.00 PLN"], ["Still to pay this month", "800.00 PLN"]]);
    expect(host.querySelector(".budget-chip")).toBeNull();

    await show(monthlyBudgetOf(), "pl");
    expect(titles()).toEqual(["Pozostało teraz", "Prognoza na koniec miesiąca", "Możesz przelać na oszczędności"]);
  });

  it("shows how the forecast adds up, with each fixed payment", async () => {
    const data = monthlyBudgetOf({
      expected_income: monthlyBudgetExpectedIncome({ status: "partial", total: "1000" }),
      forecast: monthForecastOf({
        budget: "6000",
        expected_income: "1000",
        unsettled: { amount: "50", complete: false },
        fixed: {
          amount: "1280",
          budget_amount: "280",
          items: [
            monthForecastPayment({
              source: "recurring", schedule_id: null, label: "Synthetic Power", amount: "80", budget_amount: "80",
              expected_date: "2026-11-20", overdue: true, approximate: true,
            }),
            monthForecastPayment({ budget_amount: "200" }),
          ],
        },
        month_end: { spent: "1450.5", remaining: "4549.5" },
      }),
    });
    data.coverage.provisional = true;
    await show(data);
    expect(lines("Forecast for the month end")).toEqual([
      ["Remaining now", "4,679.50 PLN"],
      ["Expected income", "1,000.00 PLN"],
      ["Not booked yet", "−50.00 PLN"],
      ["Fixed payments still due", "−280.00 PLN"],
      ["Everyday spending at this pace", "−800.00 PLN"],
      ["Forecast for the month end", "4,549.50 PLN"],
    ]);
    const forecast = tile("Forecast for the month end");
    expect(forecast.querySelector("details")?.open).toBe(false);
    expect(chips("Forecast for the month end")).toEqual(["Provisional totals", "Partial income evidence"]);
    expect(chips("Remaining now")).toEqual(["Provisional totals"]);
    expect(textOf(forecast)).toContain(
      "100.00 PLN per day on average from Oct 23 to Nov 21, without fixed payments and one-off purchases.");
    expect([...forecast.querySelectorAll("li")].map((item) => [textOf(item), item.className])).toEqual([
      ["Nov 20 · Synthetic Power · 80.00 PLN · estimated · overdue", "budget-warn"],
      ["Nov 25 · Synthetic Loan · 1,200.00 PLN · 200.00 PLN from the budget", ""],
    ]);
    expect(lines("Remaining now").at(-1)).toEqual(["Not booked yet (not every account reports this)", "50.00 PLN"]);
  });

  it.each([
    ["rent covers a part of the mortgage", { unapplied_rent: "1000" }, { budget_amount: "200" }, true],
    ["rent covers the whole mortgage", { unapplied_rent: "1500" }, { budget_amount: "0" }, true],
    ["there is rent, but no mortgage left", { unapplied_rent: "1000" }, { source: "recurring", budget_amount: "0" }, false],
    ["the mortgage is kept out of the budget", {}, { budget_amount: "0" }, false],
    ["nothing is covered", { unapplied_rent: "1000" }, {}, false],
  ] as const)("names the rent in what is still to pay if %s: %#", async (_case, rent, payment, named) => {
    // The account pays the whole amount in each case, so what is still to pay can be more than the budget loses.
    const item = monthForecastPayment(payment);
    await show(monthlyBudgetOf({
      pass_through: monthlyBudgetPassThrough(rent),
      forecast: monthForecastOf({ fixed: { amount: item.amount, budget_amount: item.budget_amount, items: [item] } }),
    }));
    expect(lines("You can move to savings").at(-1)?.[0])
      .toBe(`Still to pay this month${named ? " (including what rent covers)" : ""}`);
  });

  it("says when the budget runs out and how much is missing on whose accounts", async () => {
    await showForecast({
      status: "runs_out",
      month_end: { spent: "7700", remaining: "-2700" },
      runs_out_on: "2026-11-27",
      savings: {
        status: "available", left_now: "500", still_to_pay: "800", spare: "-300",
        holders: [
          { holder: { kind: "person", name: "Synthetic Ada" }, left_now: "100", still_to_pay: "500", spare: "-400" },
          { holder: { kind: "joint", name: null }, left_now: "400", still_to_pay: "300", spare: "100" },
        ],
      },
    });
    expect(titles()).toEqual(["Remaining now", "Forecast for the month end", "Missing on the accounts"]);
    expect(headline("Forecast for the month end")).toEqual({ text: "⚠ −2,700.00 PLN", alarm: true });
    expect(textOf(tile("Forecast for the month end"))).toContain("At this pace the budget runs out around day 27.");
    expect(headline("Missing on the accounts")).toEqual({ text: "⚠ 300.00 PLN", alarm: true });
    expect(lines("Missing on the accounts").slice(2)).toEqual([
      ["Synthetic Ada", "−400.00 PLN100.00 PLN − 500.00 PLN"],
      ["Joint", "+100.00 PLN400.00 PLN − 300.00 PLN"],
    ]);
    expect([...host.querySelectorAll(".budget-holders dd")].map((item) => item.getAttribute("data-alarm")))
      .toEqual(["true", "false"]);
  });

  it.each([
    ["no_budget", null, "No funded budget yet to calculate pace.", true],
    ["already_reached", null, "Spending has already reached the budget.", true],
    ["runs_out", "2026-11-27", "At this pace the budget runs out around day 27.", true],
    ["within_budget", null, "At this pace spending stays within the budget.", false],
  ] as const)("puts the status %s into words and warns about all but the last", async (status, runsOutOn, sentence, warns) => {
    await showForecast({ status, runs_out_on: runsOutOn });
    const line = tile("Forecast for the month end").querySelector("p:not(.budget-headline)");
    expect(textOf(line)).toBe(sentence);
    expect(line?.classList.contains("budget-warn")).toBe(warns);
  });

  it("says that nothing more is spent every day, and marks no spare money with a plus", async () => {
    const { everyday } = monthForecastOf();
    await showForecast({
      everyday: { ...everyday, spent: "0", daily: "0", expected: "0" },
      month_end: { spent: "320.5", remaining: "4679.5" },
      savings: {
        status: "available", left_now: "6000", still_to_pay: "0", spare: "6000",
        holders: [{ holder: { kind: "joint", name: null }, left_now: "6000", still_to_pay: "0", spare: "6000" }],
      },
    });
    expect(lines("Forecast for the month end")).toContainEqual(["Everyday spending at this pace", "0.00 PLN"]);
    expect(lines("You can move to savings").at(-1)).toEqual(["Joint", "6,000.00 PLN6,000.00 PLN − 0.00 PLN"]);
  });

  it("keeps an unknown balance unknown", async () => {
    await showForecast({
      savings: {
        status: "partial", left_now: null, still_to_pay: "800", spare: null,
        holders: [{ holder: null, left_now: null, still_to_pay: "800", spare: null }],
      },
    });
    const savings = tile("You can move to savings");
    expect(savings.querySelector(".budget-headline")).toBeNull();
    expect(textOf(savings.querySelector(".budget-chip"))).toBe("Incomplete");
    expect(textOf(savings)).toContain("Unknown: an account balance, card limit, or up-to-date transaction list is missing");
    expect(lines("You can move to savings")).toEqual([["Still to pay this month", "800.00 PLN"], ["Not set", "—"]]);
  });

  it("shows only what the server knows about the month", async () => {
    await show(monthlyBudgetOf({ forecast: null }));
    expect(titles()).toEqual(["Remaining now", "Forecast for the month end"]);
    expect(textOf(tile("Forecast for the month end"))).toContain("Too little history for a forecast");

    await showForecast({ savings: null });
    expect(titles()).toEqual(["Remaining now", "Forecast for the month end"]);

    const older = monthlyBudgetOf();
    delete older.forecast;
    await show(older);
    expect(titles()).toEqual(["Remaining now"]);

    // A past month has no forecast, even if an answer contained one.
    await show(monthlyBudgetOf({ period: "2026-10", summary: { start_budget: "0", spent: "20", remaining: "-20" } }));
    expect(titles()).toEqual(["Remaining"]);
    expect(headline("Remaining")).toEqual({ text: "⚠ −20.00 PLN", alarm: true });
    expect(lines("Remaining")).toEqual([["Budget received", "0.00 PLN"], ["Spent", "20.00 PLN"]]);
    expect(host.querySelector("progress")).toBeNull();
  });
});
