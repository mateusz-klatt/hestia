// Synthetic data only: no real account, person, amount or bank values.
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadLocale } from "../../i18n";
import { monthAllowanceOf, monthForecastOf, monthForecastPayment, monthResultOf, monthlyBudgetExpectedIncome, monthlyBudgetOf,
  monthlyBudgetPassThrough, savingsRunwayOf, savingsTransfersOf } from "./fixtures";
import type { AnalyticsMonthForecast, AnalyticsMonthResult, AnalyticsMonthlyBudget, AnalyticsSavingsRunway } from "./model";
import { MonthSummary } from "./month_summary";
import type { MonthSettling } from "./month_summary";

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

async function show(data: AnalyticsMonthlyBudget, language: "en" | "pl" = "en", settling?: MonthSettling): Promise<void> {
  const { summary } = data;
  if (summary === null) throw new Error("Missing month summary");
  await loadLocale(language);
  await act(async () => {
    root.render(<MonthSummary data={data} summary={summary} locale={language === "pl" ? "pl-PL" : "en-US"} settling={settling} />);
    await Promise.resolve();
  });
}

const showForecast = (changes: Partial<AnalyticsMonthForecast>) => show(monthlyBudgetOf({ forecast: monthForecastOf(changes) }));
const RUNWAY = "Savings cover this many months of spending";
const showRunway = (changes: Partial<AnalyticsSavingsRunway> = {}, language: "en" | "pl" = "en") =>
  show(monthlyBudgetOf({ forecast: monthForecastOf({}), savings_runway: savingsRunwayOf(changes) }), language);
/** A result next to accounts that fit it: money that has to come from savings is missing on them. */
const showResult = (changes: Partial<AnalyticsMonthResult>, settling?: MonthSettling) => {
  const result = monthResultOf(changes);
  const missing = result.move?.direction === "from_savings" ? result.move.amount_now ?? "0" : "0";
  const savings = { status: "available", left_now: "500", still_to_pay: "800", spare: `-${missing}`, holders: [] } as const;
  const forecast = missing === "0" ? undefined : monthForecastOf({ savings: { ...savings, holders: [] } });
  return show(monthlyBudgetOf({ month_result: result, ...(forecast === undefined ? {} : { forecast }) }), "en", settling);
};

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
/** The sentences of a tile, without its large figure. */
const sentences = (title: string) => [...tile(title).querySelectorAll("p:not(.budget-headline)")].map(textOf);
const buttons = (title: string) => [...tile(title).querySelectorAll("button")];

/** Each term of a tile with its value. */
const lines = (title: string) => [...tile(title).querySelectorAll("dt")]
  .map((term) => [textOf(term), textOf(term.nextElementSibling)]);

describe("MonthSummary", () => {
  it("says at a glance what is left after the fixed payments, per day and per week", async () => {
    await showForecast({ allowance: monthAllowanceOf() });
    // Right after the month so far, before the details of the forecast.
    expect(titles()).toEqual(["Remaining now", "Left after fixed payments", "Forecast for the month end", "Available on accounts now"]);
    expect(headline("Left after fixed payments")).toEqual({ text: "4,679.50 PLN", alarm: false });
    expect(lines("Left after fixed payments")).toEqual([["You can spend per day", "519.94 PLN"], ["You can spend per week", "3,639.61 PLN"]]);
    expect(sentences("Left after fixed payments")).toEqual([
      "After fixed payments, loans, recurring bills and booked or blocked spending. Spread evenly over the rest of the month, "
      + "today included.",
    ]);
    expect(tile("Left after fixed payments").querySelector("details")).toBeNull();
  });

  it("says that a week is all that is left when fewer than 7 days of the month are left", async () => {
    const short = "Fewer than 7 days of the month are left, so the weekly amount is all that is left.";
    for (const [days, said] of [[7, false], [6, true], [1, true]] as const) {
      await showForecast({ allowance: monthAllowanceOf({ after_fixed: "600", days, daily: "100", weekly: "600" }) });
      expect(sentences("Left after fixed payments").includes(short)).toBe(said);
    }
  });

  it("says how much is missing when the fixed payments use up the budget, and allows nothing", async () => {
    await showForecast({ allowance: monthAllowanceOf({ after_fixed: "-300", daily: "0", weekly: "0" }) });
    expect(headline("Missing after fixed payments")).toEqual({ text: "⚠ 300.00 PLN", alarm: true });
    expect(lines("Missing after fixed payments")).toEqual([["You can spend per day", "0.00 PLN"], ["You can spend per week", "0.00 PLN"]]);
    expect(host.querySelector('article[aria-label="Left after fixed payments"]')).toBeNull();
  });

  it("has no such tile for an older server, a missing budget or a short history", async () => {
    await showForecast({});
    await showForecast({ status: "no_budget", allowance: monthAllowanceOf({ after_fixed: "-300", daily: "0", weekly: "0" }) });
    expect(titles()).toEqual(["Remaining now", "Forecast for the month end", "Available on accounts now"]);
    await show(monthlyBudgetOf({ forecast: null }));
    expect(titles()).toEqual(["Remaining now", "Forecast for the month end"]);
  });

  it("says how much of what is left is still on the way between own accounts", async () => {
    const savings = { status: "available", left_now: "1700", still_to_pay: "800", spare: "900", holders: [] } as const;
    await showForecast({ savings: { ...savings, holders: [], in_transit: "600" } });
    expect(headline("Available on accounts now").text).toBe("1,700.00 PLN");
    expect(sentences("Available on accounts now")).toContain("On the way between own accounts: 600.00 PLN");
    await showForecast({ savings: { ...savings, holders: [], in_transit: "0" } });
    expect(textOf(tile("Available on accounts now"))).not.toContain("On the way between own accounts");
  });

  it("shows what the daily average left out, so that it can be checked", async () => {
    const { everyday } = monthForecastOf();
    await showForecast({
      everyday: {
        ...everyday,
        left_out: {
          limit: "250",
          amount: "2000",
          items: [
            { reason: "large", date: "2026-10-25", label: "Synthetic Electronics", amount: "1200", counted: "250" },
            { reason: "large", date: "2026-10-30", label: "Synthetic Electronics", amount: "-1200", counted: "-250" },
            { reason: "one_off", date: "2026-11-04", label: null, amount: "2000", counted: "0" },
          ],
        },
      },
    });
    const forecast = tile("Forecast for the month end");
    expect(sentences("Forecast for the month end")).toEqual(expect.arrayContaining([
      "Purchases and refunds above 250.00 PLN count in the daily average only up to that amount.",
      "Not counted in full in the daily average: 2,000.00 PLN",
    ]));
    const list = forecast.querySelector('ul[aria-label="Not counted in full in the daily average: 2,000.00 PLN"]');
    expect([...(list?.querySelectorAll("li") ?? [])].map(textOf)).toEqual([
      "Oct 25 · Synthetic Electronics · 1,200.00 PLN · counted as 250.00 PLN",
      "Oct 30 · Synthetic Electronics · −1,200.00 PLN · counted as −250.00 PLN",
      "Nov 4 · no name · 2,000.00 PLN · one-off",
    ]);

    // Without a limit and without such payments there is nothing to say, and an older server says nothing either.
    await showForecast({ everyday: { ...everyday, left_out: { limit: null, amount: "0", items: [] } } });
    expect(sentences("Forecast for the month end").filter((text) => text.includes("daily average"))).toEqual([]);
    expect(tile("Forecast for the month end").querySelectorAll("li")).toHaveLength(0);
    await showForecast({ everyday: { ...everyday, left_out: { limit: "250", amount: "0", items: [] } } });
    expect(sentences("Forecast for the month end").filter((text) => text.includes("daily average"))).toEqual([
      "Purchases and refunds above 250.00 PLN count in the daily average only up to that amount."]);
    expect(tile("Forecast for the month end").querySelectorAll("li")).toHaveLength(0);
  });

  it("answers what is left, how the month ends and what can go to savings", async () => {
    await show(monthlyBudgetOf());
    expect(titles()).toEqual(["Remaining now", "Forecast for the month end", "Available on accounts now"]);
    expect(headline("Remaining now")).toEqual({ text: "4,679.50 PLN", alarm: false });
    expect(lines("Remaining now")).toEqual([["Budget received", "5,000.00 PLN"], ["Spent to date", "320.50 PLN"]]);
    expect(host.querySelector("progress")?.value).toBe(6);
    expect(headline("Forecast for the month end")).toEqual({ text: "3,879.50 PLN", alarm: false });
    // Nothing is expected, blocked or due, so those lines are left out.
    expect(lines("Forecast for the month end").map(([label]) => label))
      .toEqual(["Remaining now", "Everyday spending at this pace", "Forecast for the month end"]);
    expect(headline("Available on accounts now")).toEqual({ text: "6,000.00 PLN", alarm: false });
    expect(textOf(tile("Available on accounts now").querySelector(".budget-headline + p")))
      .toBe("Left, not counting next month's income");
    expect(lines("Available on accounts now")).toEqual([
      ["Expected spending", "800.00 PLN"],
      ["Forecast for Nov 30 without further income · You can move to savings", "5,200.00 PLN"],
    ]);
    expect(host.querySelector(".budget-chip")).toBeNull();

    await show(monthlyBudgetOf(), "pl");
    expect(titles()).toEqual(["Pozostało teraz", "Prognoza na koniec miesiąca", "Dostępne teraz na kontach"]);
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
    expect(lines("Available on accounts now")[0]?.[0])
      .toBe(`Expected spending${named ? " (including what rent covers)" : ""}`);
  });

  it("separates a projected shortfall from money available now and keeps holder estimates in details", async () => {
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
    expect(titles()).toEqual(["Remaining now", "Forecast for the month end", "Available on accounts now"]);
    expect(headline("Forecast for the month end")).toEqual({ text: "⚠ −2,700.00 PLN", alarm: true });
    expect(textOf(tile("Forecast for the month end"))).toContain("At this pace the budget runs out around day 27.");
    const accounts = tile("Available on accounts now");
    expect(headline("Available on accounts now")).toEqual({ text: "500.00 PLN", alarm: false });
    expect(accounts.querySelector('[data-alarm="true"]')).toBeNull();
    expect(accounts.querySelector("details:not([open]) .budget-holders")).not.toBeNull();
    expect(lines("Available on accounts now")).toEqual([
      ["Expected spending", "800.00 PLN"],
      ["Forecast for Nov 30 without further income", "−300.00 PLN"],
      ["Synthetic Ada", "−400.00 PLN100.00 PLN − 500.00 PLN"],
      ["Joint", "100.00 PLN400.00 PLN − 300.00 PLN"],
    ]);
  });

  it("dates the cash gap before a deposit even when the month-end budget is positive", async () => {
    await showForecast({
      expected_income: "450",
      unsettled: { amount: "20", complete: true },
      month_end: { spent: "5300", remaining: "150" },
      savings: {
        status: "available", left_now: "500", still_to_pay: "1000", spare: "-100", holders: [],
        at_pace: "-500", in_budget: "-100", lowest_on: "2026-11-22",
        expected_income: "450", rent_cover: "200", everyday_in_budget: "400",
      },
    });
    const title = "Available on accounts now";
    expect(lines("Remaining now")).toContainEqual(["Not booked yet", "20.00 PLN"]);
    expect(headline("Forecast for the month end")).toEqual({ text: "150.00 PLN", alarm: false });
    expect(headline(title)).toEqual({ text: "500.00 PLN", alarm: false });
    expect(textOf(tile(title).querySelector(":scope > .budget-warn")))
      .toBe("On Nov 22 you may be 100.00 PLN short even if you stay within budget.");
    expect(lines(title)).toEqual([
      ["Expected spending", "1,000.00 PLN"],
      ["Forecast for Nov 30 without further income", "−500.00 PLN"],
      ["Lowest projected balance with expected income · Nov 22", "−100.00 PLN"],
      ["Expected income", "450.00 PLN"],
      ["Covered by rent", "200.00 PLN"],
      ["Everyday spending within budget", "400.00 PLN"],
    ]);
    expect(tile(title).querySelector("details:not([open]) .budget-holders")).toBeNull();
    expect(tile(title).querySelectorAll("details:not([open]) dt")).toHaveLength(4);
  });

  it("keeps the conservative forecast visible when staying within budget needs no transfer", async () => {
    await show(monthlyBudgetOf({
      forecast: monthForecastOf({
        month_end: { spent: "5300", remaining: "-300" },
        savings: {
          status: "available", left_now: "500", still_to_pay: "800", spare: "0", holders: [],
          at_pace: "-300", in_budget: "0", lowest_on: "2026-11-30",
          expected_income: "0", rent_cover: "0", everyday_in_budget: "500",
        },
      }),
    }), "pl");
    const title = "Dostępne teraz na kontach";
    expect(headline(title)).toEqual({ text: "500,00 PLN", alarm: false });
    expect(lines(title)).toEqual([
      ["Przewidywane wydatki", "800,00 PLN"],
      ["Prognoza na 30 lis bez nowych wpływów", "−300,00 PLN"],
      ["Najniższe prognozowane saldo z oczekiwanymi wpływami · 30 lis", "0,00 PLN"],
      ["Codzienne wydatki w ramach budżetu", "500,00 PLN"],
    ]);
    expect(sentences(title)).toContain("Jeśli zmieścisz się w budżecie i wpływy dotrą na czas, przelew nie będzie potrzebny.");
    expect(tile(title).querySelector(".budget-warn")).toBeNull();
  });

  it("names the day of a shortfall in Polish without inventing omitted monthly totals", async () => {
    await show(monthlyBudgetOf({
      configuration: {
        status: "ready", source: "bootstrap",
        income_window: { start: "2026-10-20", end: "2026-11-19", start_day: 20 },
      },
      forecast: monthForecastOf({
        savings: {
          status: "available", left_now: "550", still_to_pay: "800", spare: "-25.5", holders: [],
          at_pace: "-250", in_budget: "-25.5", lowest_on: "2026-11-25",
        },
      }),
    }), "pl");
    expect(lines("Pozostało teraz")[0]?.[0]).toContain("20 paź – 19 lis");
    const title = "Dostępne teraz na kontach";
    expect(textOf(tile(title).querySelector(":scope > .budget-warn")))
      .toBe("25 lis może zabraknąć 25,50 PLN, nawet jeśli zmieścisz się w budżecie.");
    expect(lines(title).slice(2)).toEqual([
      ["Najniższe prognozowane saldo z oczekiwanymi wpływami · 25 lis", "−25,50 PLN"],
    ]);
  });

  it("keeps a small projected gap visible without an alarm when the fixed payments are covered", async () => {
    await showForecast({
      savings: {
        status: "available", left_now: "799.99", still_to_pay: "800", spare: "-0.01", holders: [],
        at_pace: "-0.01", in_budget: "-0.01", lowest_on: "2026-11-30", shortfall_is_minor: true,
      },
    });
    const accounts = tile("Available on accounts now");
    expect(textOf(accounts)).toContain("On Nov 30 you may be 0.01 PLN short even if you stay within budget.");
    expect(accounts.querySelector(".budget-warn")).toBeNull();
  });

  it("only offers the surplus that does not depend on future income", async () => {
    await showForecast({
      savings: {
        status: "available", left_now: "1000", still_to_pay: "800", spare: "200", holders: [],
        at_pace: "200", in_budget: "350", lowest_on: "2026-11-30",
        expected_income: "150", rent_cover: "0", everyday_in_budget: "800",
      },
    });
    expect(lines("Available on accounts now")[1])
      .toEqual(["Forecast for Nov 30 without further income · You can move to savings", "200.00 PLN"]);
    expect(tile("Available on accounts now").querySelector(".budget-warn")).toBeNull();
  });

  it("never substitutes a transfer amount for an explicitly unknown projection", async () => {
    await showForecast({
      savings: {
        status: "partial", left_now: null, still_to_pay: "800", spare: "0", holders: [],
        at_pace: null, in_budget: null, lowest_on: null,
        expected_income: "0", rent_cover: "0", everyday_in_budget: "0",
      },
    });
    const title = "Available on accounts now";
    expect(lines(title)).toEqual([["Expected spending", "800.00 PLN"]]);
    expect(textOf(tile(title))).not.toContain("transfer");
    expect(tile(title).querySelector(".budget-headline")).toBeNull();
  });

  it("uses the supplied month end for the no-income scenario even when the budget expects income", async () => {
    await show(monthlyBudgetOf({
      end: "2026-11-30",
      forecast: monthForecastOf({
        expected_income: "600",
        savings: { status: "available", left_now: "700", still_to_pay: "800", spare: "-100", holders: [] },
      }),
    }), "pl");
    expect(headline("Dostępne teraz na kontach")).toEqual({ text: "700,00 PLN", alarm: false });
    expect(lines("Dostępne teraz na kontach")).toEqual([
      ["Przewidywane wydatki", "800,00 PLN"],
      ["Prognoza na 30 lis bez nowych wpływów", "−100,00 PLN"],
    ]);
  });

  it("keeps a warning for an actual deficit and offers no transfer at break-even", async () => {
    const savings = { status: "available", left_now: "-25", still_to_pay: "0", spare: "-25", holders: [] } as const;
    await showForecast({ savings: { ...savings, holders: [] } });
    expect(headline("Available on accounts now")).toEqual({ text: "⚠ −25.00 PLN", alarm: true });
    await showForecast({ savings: { ...savings, left_now: "0", spare: "0", holders: [] } });
    expect(lines("Available on accounts now").at(-1)).toEqual(["Forecast for Nov 30 without further income", "0.00 PLN"]);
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
    expect(lines("Available on accounts now").at(-1)).toEqual(["Joint", "6,000.00 PLN6,000.00 PLN − 0.00 PLN"]);
  });

  it("says for how many months the savings cover the spending, without an alarm", async () => {
    await showRunway();
    // Next to the money on the accounts.
    expect(titles().slice(-2)).toEqual(["Available on accounts now", RUNWAY]);
    expect(headline(RUNWAY)).toEqual({ text: "3.0", alarm: false });
    expect(chips(RUNWAY)).toEqual([]);
    expect(lines(RUNWAY)).toEqual([
      ["Savings (Nov 21)", "6,000.00 PLN"],
      ["Average monthly spending (Aug 2026 – Oct 2026)", "2,000.00 PLN"],
    ]);
    expect(sentences(RUNWAY)).toEqual([
      "No income is counted, so no salary, rent or benefit. Loan instalments count in full.",
    ]);

    // Savings that are used up are no alarm either: this is a ratio, and the other tiles warn.
    await showRunway({ savings: "0", months: "0.0" });
    expect(headline(RUNWAY)).toEqual({ text: "0.0", alarm: false });
    expect(tile(RUNWAY).textContent).not.toContain("⚠");
    await showRunway({ savings: "250000", months: "1250.5", balance_date: null });
    expect(headline(RUNWAY).text).toBe("1,250.5");
    expect(lines(RUNWAY)[0]).toEqual(["Savings", "250,000.00 PLN"]);
  });

  it("writes the months and the period as the language of the page does", async () => {
    await showRunway({ from: "2026-11", to: "2027-01", months: "12.4" }, "pl");
    const title = "Oszczędności pokryją tyle miesięcy wydatków";
    expect(headline(title)).toEqual({ text: "12,4", alarm: false });
    expect(lines(title).map(([term]) => term)).toEqual([
      "Oszczędności (21 lis)", "Średnie miesięczne wydatki (lis 2026 – sty 2027)",
    ]);
    expect(sentences(title)).toEqual([
      "Bez żadnych wpływów, czyli bez pensji, czynszu i świadczeń. Raty kredytów są liczone w całości.",
    ]);
  });

  it("marks a figure from incomplete data and gives a sentence where there is no figure", async () => {
    await showRunway({ status: "partial" });
    expect(chips(RUNWAY)).toEqual(["Incomplete"]);
    expect(headline(RUNWAY).text).toBe("3.0");

    const note = "No income is counted, so no salary, rent or benefit. Loan instalments count in full.";
    const spending = ["Average monthly spending (Aug 2026 – Oct 2026)", "2,000.00 PLN"];
    // An unknown balance is never shown as zero.
    await showRunway({ status: "no_balance", savings: null, balance_date: null, months: null });
    expect(tile(RUNWAY).querySelector(".budget-headline")).toBeNull();
    expect(sentences(RUNWAY)).toEqual(["No balance from the bank", note]);
    expect(lines(RUNWAY)).toEqual([spending]);

    await showRunway({ status: "no_history", monthly_spending: null, months: null });
    expect(tile(RUNWAY).querySelector(".budget-headline")).toBeNull();
    expect(sentences(RUNWAY)).toEqual(["Not enough history: three complete months are needed.", note]);
    expect(lines(RUNWAY)).toEqual([["Savings (Nov 21)", "6,000.00 PLN"]]);

    await showRunway({ status: "no_spending", monthly_spending: "0", months: null });
    expect(tile(RUNWAY).querySelector(".budget-headline")).toBeNull();
    expect(sentences(RUNWAY)).toEqual(["Average spending after refunds is zero or lower.", note]);
    expect(lines(RUNWAY)).toEqual([
      ["Savings (Nov 21)", "6,000.00 PLN"], ["Average monthly spending (Aug 2026 – Oct 2026)", "0.00 PLN"],
    ]);
    expect(chips(RUNWAY)).toEqual([]);

    await showRunway({ status: "no_spending", monthly_spending: "-100", months: null });
    expect(tile(RUNWAY).querySelector(".budget-headline")).toBeNull();
    expect(sentences(RUNWAY)).toEqual(["Average spending after refunds is zero or lower.", note]);
    expect(lines(RUNWAY)).toEqual([
      ["Savings (Nov 21)", "6,000.00 PLN"], ["Average monthly spending (Aug 2026 – Oct 2026)", "−100.00 PLN"],
    ]);
    expect(chips(RUNWAY)).toEqual([]);

    // A newer server may know another reason. This page then shows what it has, and invents no sentence.
    await showRunway({ status: "later" as AnalyticsSavingsRunway["status"], months: null });
    expect(tile(RUNWAY).querySelector(".budget-headline")).toBeNull();
    expect(sentences(RUNWAY)).toEqual([note]);
    expect(lines(RUNWAY)).toEqual([["Savings (Nov 21)", "6,000.00 PLN"], spending]);
  });

  it("has no such tile when the server gives no figure", async () => {
    // An older server, and a month or a household without the figure.
    await show(monthlyBudgetOf({ forecast: monthForecastOf({}) }));
    expect(titles()).not.toContain(RUNWAY);
    await show(monthlyBudgetOf({ forecast: monthForecastOf({}), savings_runway: null }));
    expect(titles()).not.toContain(RUNWAY);
  });

  it("keeps an unknown balance unknown", async () => {
    await showForecast({
      savings: {
        status: "partial", left_now: null, still_to_pay: "800", spare: null,
        holders: [{ holder: null, left_now: null, still_to_pay: "800", spare: null }],
      },
    });
    const savings = tile("Available on accounts now");
    expect(savings.querySelector(".budget-headline")).toBeNull();
    expect(textOf(savings.querySelector(".budget-chip"))).toBe("Incomplete");
    expect(textOf(savings)).toContain("Unknown: an account balance, card limit, or up-to-date transaction list is missing");
    expect(lines("Available on accounts now")).toEqual([["Expected spending", "800.00 PLN"], ["Not set", "—"]]);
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

  it("says how the last month ended and only suggests what to move", async () => {
    await showResult({});
    expect(titles()).toEqual(["Remaining now", "Forecast for the month end", "Available on accounts now", "Result: October 2026"]);
    expect(headline("Result: October 2026")).toEqual({ text: "⚠ −350.00 PLN", alarm: true });
    expect(textOf(tile("Result: October 2026").querySelector(".budget-chip"))).toBe("Provisional totals");
    expect(sentences("Result: October 2026")).toEqual([
      "Suggestion: move 350.00 PLN from savings. Check first how much is free on the accounts.",
      "Hestia never moves money itself.",
      "The amount can still change until Nov 8, because banks book some purchases late.",
    ]);
    expect(buttons("Result: October 2026")).toEqual([]);

    await show(monthlyBudgetOf({ month_result: monthResultOf({ move: { direction: "from_savings", amount: "350", amount_now: "350" } }) }), "pl");
    expect(sentences("Wynik: październik 2026")).toEqual([
      "Propozycja: przelej 350,00 PLN z oszczędności.",
      "Hestia nigdy sama nie przelewa pieniędzy. Ta kwota jest już uwzględniona w „Dostępne teraz na kontach”.",
      "Kwota może się jeszcze zmienić do 8 lis, bo banki księgują część zakupów z opóźnieniem.",
    ]);
  });

  it.each<[string, Partial<AnalyticsMonthResult>, string, boolean, string[]]>([
    ["something is left", { amount: "120", move: { direction: "to_savings", amount: "120", amount_now: "120.00" } }, "120.00 PLN", false,
      ["Suggestion: move 120.00 PLN to savings.", "Hestia never moves money itself. Already counted in “Available on accounts now”."]],
    ["nothing is left", { amount: "0", move: null }, "0.00 PLN", false, ["Nothing to move."]],
    ["it is settled", { move: null, settled: { on: "2026-11-03", amount: "-350" } }, "−350.00 PLN", false, ["Settled on Nov 3."]],
    ["the result changed after that", {
      amount: "-370", move: { direction: "from_savings", amount: "20", amount_now: "20" }, settled: { on: "2026-11-03", amount: "-350" },
    }, "⚠ −370.00 PLN", true, [
      "Settled on Nov 3 with −350.00 PLN. The result has changed since then.",
      "Suggestion: move 20.00 PLN from savings.",
      "Hestia never moves money itself. Already counted in “Available on accounts now”.",
    ]],
    ["the accounts can pay for a bad month themselves", { move: { direction: "from_savings", amount: "350", amount_now: "0" } },
      "⚠ −350.00 PLN", true,
      ["Nothing has to come from savings: there is enough on the accounts.", "Already counted in “Available on accounts now”."]],
    ["the accounts can pay for a part of it", { move: { direction: "from_savings", amount: "350", amount_now: "269.5" } },
      "⚠ −350.00 PLN", true,
      ["Suggestion: move 269.50 PLN from savings. The rest is on the accounts already.",
        "Hestia never moves money itself. Already counted in “Available on accounts now”."]],
    ["the accounts have nothing left", { move: { direction: "from_savings", amount: "350", amount_now: "350" } }, "⚠ −350.00 PLN", true,
      ["Suggestion: move 350.00 PLN from savings.",
        "Hestia never moves money itself. Already counted in “Available on accounts now”."]],
    ["nobody has to settle it any more", { period: "2026-09", amount: "-80", move: null }, "−80.00 PLN", false, []],
  ])("shows the result when %s", async (_case, changes, amount, alarm, expected) => {
    await showResult({ status: "final", waiting_for: [], ...changes });
    const title = changes.period === undefined ? "Result: October 2026" : "Result: September 2026";
    expect(headline(title)).toEqual({ text: amount, alarm });
    expect(sentences(title)).toEqual(expected);
    expect(tile(title).querySelector(".budget-chip")).toBeNull();
  });

  it.each([
    ["a part of it is", "80.5", "Only 80.50 PLN of it is free on the accounts now.", " If you have already moved the money, mark the month as settled."],
    ["nothing is", "0", "None of it is free on the accounts now.", " If you have already moved the money, mark the month as settled."],
    ["nobody knows how much is", null, "Check first how much is free on the accounts.", ""],
  ])("says how much of the suggested amount is free when %s", async (_case, free, text, moved) => {
    const changes = { amount: "120", move: { direction: "to_savings", amount: "120", amount_now: free } } as const;
    const suggestion = `Suggestion: move 120.00 PLN to savings. ${text}`;
    await showResult(changes, { busy: false, notice: null, save: vi.fn() });
    expect(sentences("Result: October 2026").slice(0, 2)).toEqual([`${suggestion}${moved}`, "Hestia never moves money itself."]);
    await showResult(changes);
    expect(sentences("Result: October 2026")[0]).toBe(suggestion);
  });

  it("shows the result of an ended month in one tile with what remains of it", async () => {
    const save = vi.fn<MonthSettling["save"]>();
    const month = { period: "2026-10", forecast: null, summary: { start_budget: "1000", spent: "1350", remaining: "-350" } };
    await show(monthlyBudgetOf({ ...month, month_result: monthResultOf() }), "en", { busy: false, notice: null, save });
    expect(titles()).toEqual(["Remaining"]);
    expect(headline("Remaining")).toEqual({ text: "⚠ −350.00 PLN", alarm: true });
    expect(lines("Remaining")).toEqual([["Budget received", "1,000.00 PLN"], ["Spent", "1,350.00 PLN"]]);
    expect(sentences("Remaining")).toEqual([
      "Suggestion: move 350.00 PLN from savings. Check first how much is free on the accounts.", "Hestia never moves money itself.",
      "The amount can still change until Nov 8, because banks book some purchases late.",
    ]);
    expect(textOf(tile("Remaining").querySelector(".budget-chip"))).toBe("Provisional totals");
    act(() => { buttons("Remaining")[0]?.click(); });
    expect(save).toHaveBeenLastCalledWith(monthResultOf(), "-350");

    await show(monthlyBudgetOf({ ...month, month_result: monthResultOf({ status: "final", waiting_for: [], move: null }) }));
    expect(sentences("Remaining")).toEqual([]);
    expect(tile("Remaining").querySelector(".budget-chip")).toBeNull();
  });

  it("keeps the keyboard at the result when the pressed button goes away", async () => {
    const save = vi.fn<MonthSettling["save"]>();
    const title = "Result: October 2026";
    const settled = { move: null, settled: { on: "2026-11-03", amount: "-350" } };
    await showResult({}, { busy: false, notice: null, save });
    buttons(title)[0]?.focus();
    await showResult({}, { busy: true, notice: null, save });
    await showResult(settled, { busy: false, notice: null, save });
    expect(textOf(document.activeElement)).toBe("Undo");

    const elsewhere = document.body.appendChild(document.createElement("input"));
    await showResult(settled, { busy: true, notice: null, save });
    elsewhere.focus();
    await showResult({}, { busy: false, notice: null, save });
    expect(document.activeElement).toBe(elsewhere);
    elsewhere.remove();

    await showResult({}, { busy: true, notice: null, save });
    await showResult({ amount: "0", move: null }, { busy: false, notice: null, save });
    expect(document.activeElement).toBe(document.body);
  });

  it("names every reason why the result can still change", async () => {
    await showResult({ amount: "0", move: null, waiting_for: ["unread_accounts", "transfers_to_review"] });
    expect(sentences("Result: October 2026").slice(1)).toEqual([
      "The amount can still change, because not every account has been read since Nov 8.",
      "The amount can still change, because some payments of that month may be own transfers.",
    ]);
  });

  it("doesn't point to an amount for savings that isn't there", async () => {
    const only = "Hestia never moves money itself.";
    const result = monthResultOf({ move: { direction: "from_savings", amount: "350", amount_now: "350" } });
    await show(monthlyBudgetOf({ month_result: result, forecast: null }));
    expect(sentences("Result: October 2026")[1]).toBe(only);
    const unknown = { status: "partial", left_now: null, still_to_pay: "800", spare: null, holders: [] } as const;
    await show(monthlyBudgetOf({ month_result: result, forecast: monthForecastOf({ savings: { ...unknown, holders: [] } }) }));
    expect(sentences("Result: October 2026")[1]).toBe(only);
    const missing = { status: "available", left_now: "500", still_to_pay: "800", spare: "-300" } as const;
    await show(monthlyBudgetOf({ month_result: result, forecast: monthForecastOf({ savings: { ...missing, holders: [] } }) }));
    expect(sentences("Result: October 2026")[1]).toBe(`${only} Already counted in “Available on accounts now”.`);
  });

  it("lets a person with edit rights settle the month and take that back", async () => {
    const save = vi.fn<MonthSettling["save"]>();
    const settling = { busy: false, notice: null, save };
    const title = "Result: October 2026";
    await showResult({}, settling);
    expect(buttons(title).map(textOf)).toEqual(["Mark as settled"]);
    act(() => { buttons(title)[0]?.click(); });
    expect(save).toHaveBeenLastCalledWith(monthResultOf(), "-350");

    const settled = { move: null, settled: { on: "2026-11-03", amount: "-350" } };
    await showResult(settled, settling);
    expect(buttons(title).map(textOf)).toEqual(["Undo"]);
    act(() => { buttons(title)[0]?.click(); });
    expect(save).toHaveBeenLastCalledWith(monthResultOf(settled), null);

    await showResult({ ...settled, amount: "-370", move: { direction: "from_savings", amount: "20", amount_now: null } },
      { busy: true, notice: "Synthetic notice", save });
    expect(buttons(title).map((button) => [textOf(button), button.disabled])).toEqual([["Mark as settled", true], ["Undo", true]]);
    expect(textOf(tile(title).querySelector('[role="alert"]'))).toBe("Synthetic notice");

    await showResult({ amount: "0", move: null }, settling);
    expect(buttons(title)).toEqual([]);
  });

  it("lets a person mark an older month again after they took the mark back", async () => {
    const save = vi.fn<MonthSettling["save"]>();
    const settling = { busy: false, notice: null, save };
    const title = "Result: September 2026";
    const older: Partial<AnalyticsMonthResult> = { period: "2026-09", amount: "-80", move: null, status: "final", waiting_for: [] };
    await showResult({ ...older, settled: { on: "2026-10-03", amount: "-80" } }, settling);
    expect(buttons(title).map(textOf)).toEqual(["Undo"]);
    await showResult(older, settling);
    expect(buttons(title).map(textOf)).toEqual(["Mark as settled"]);
    act(() => { buttons(title)[0]?.click(); });
    expect(save).toHaveBeenLastCalledWith(monthResultOf(older), "-80");
  });

  it("stresses a suggestion only when some of the money is free", async () => {
    const stressed = async (free: string | null) => {
      await showResult({ amount: "120", move: { direction: "to_savings", amount: "120", amount_now: free } });
      return textOf(tile("Result: October 2026").querySelector("p strong"));
    };
    for (const free of ["120", "80.5", null]) expect(await stressed(free)).toBe("Suggestion: move 120.00 PLN to savings.");
    expect(await stressed("0")).toBe("");
  });

  it.each<[string, Parameters<typeof savingsTransfersOf>[0], string[][] | null, string]>([
    ["everything is known", {}, [["To savings", "2,000.00 PLN"], ["From savings", "500.00 PLN"], ["Difference", "1,500.00 PLN"]], ""],
    ["nothing came back and one account isn't known", {
      status: "partial", from_savings: "0", net: "2000", unknown: { outgoing: "300", incoming: "0" },
    }, [["To savings", "2,000.00 PLN"], ["From savings", "0.00 PLN"], ["To an unknown account", "300.00 PLN"]], "Incomplete"],
    ["no savings account is known", {
      status: "unavailable", to_savings: null, from_savings: null, net: null, unknown: { outgoing: "0", incoming: "40" },
    }, [["From an unknown account", "40.00 PLN"]], "Unknown: Hestia can't tell which payments went to savings."],
    ["there is nothing to say", { status: "unavailable", to_savings: null, from_savings: null, net: null }, null, ""],
  ])("shows the transfers to and from savings when %s", async (_case, changes, rows, text) => {
    await show(monthlyBudgetOf({ savings_transfers: savingsTransfersOf(changes) }));
    const title = "Transfers to and from savings";
    expect(titles().includes(title) ? lines(title) : null).toEqual(rows);
    expect(textOf(host.querySelector(`article[aria-label="${title}"]`))).toContain(text);
  });
});
