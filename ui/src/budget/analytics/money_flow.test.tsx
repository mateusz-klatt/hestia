// Synthetic data only: no real person, account, bank or amount.
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { currentLocale, loadLocale } from "../../i18n";
import type { BudgetApi, BudgetResult } from "../api";
import { MoneyFlowView } from "./money_flow";
import type { MoneyFlowViewProps } from "./money_flow";
import type { AnalyticsMoneyFlow, AnalyticsMoneyFlowLine, AnalyticsMoneyFlowTotal } from "./model";

const line = (changes: Partial<AnalyticsMoneyFlowLine>): AnalyticsMoneyFlowLine => ({
  direction: "out", kind: "spending", category_id: null, name: null, account_id: null, account_kind: null, amount: "10",
  count: 1, ...changes,
});
const change = { since: "2026-11-01", current: null, savings: null, other: null, card_debt: null, complete: true };
const total = (changes: Partial<AnalyticsMoneyFlowTotal> = {}): AnalyticsMoneyFlowTotal => ({
  currency: "PLN", money_in: "5000", money_out: "10", unexplained: "0", lines: [line({ name: "Food" })],
  month: change, year: change, ...changes,
});
const account: AnalyticsMoneyFlow["accounts"][number] = {
  account_id: "savings", kind: "savings", bank_name: "Example Bank", product: "Synthetic Savings", masked_suffix: "0002",
  holder: null, currency: "PLN", opening: null, closing: null, check: "not_possible", unexplained: null, known_from: null,
  money_in: "0", money_out: "0", lines: [],
};
const flow = (changes: Partial<AnalyticsMoneyFlow> = {}): AnalyticsMoneyFlow => ({
  evaluated_at: 1, period: "2026-11", start: "2026-11-01", end: "2026-11-30", cutoff: "2026-11-21",
  transfer_scan_limited: false, accounts: [account],
  holders: [{ holder: { kind: "person", name: "Anna Example" }, totals: [total()] }], ...changes,
});
const ok = (data: AnalyticsMoneyFlow): BudgetResult<AnalyticsMoneyFlow> => ({ ok: true, data });
const failed: BudgetResult<AnalyticsMoneyFlow> = { ok: false, status: 503, error: "budget_unavailable" };

let host: HTMLElement;
let root: Root;
beforeEach(async () => {
  await loadLocale("en");
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => { root.unmount(); await Promise.resolve(); });
  host.remove();
  vi.unstubAllGlobals();
});

const reader = (...answers: BudgetResult<AnalyticsMoneyFlow>[]) => {
  const read = vi.fn<BudgetApi["moneyFlow"]>(() => Promise.resolve(answers[answers.length - 1] ?? failed));
  for (const answer of answers) read.mockResolvedValueOnce(answer);
  return read;
};
async function show(moneyFlow: BudgetApi["moneyFlow"], onAccessLoss: MoneyFlowViewProps["onAccessLoss"] = () => false) {
  const api = { moneyFlow };
  await act(async () => {
    root.render(<MoneyFlowView api={api} locale={currentLocale()} revision={0} onAccessLoss={onAccessLoss} />);
    await Promise.resolve();
  });
}
const press = async (label: string) => {
  await act(async () => { host.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`)?.click(); await Promise.resolve(); });
};
const cards = () => [...host.querySelectorAll("article")].map((card) => card.getAttribute("aria-label"));
const rows = (label: string) => [...host.querySelectorAll(`article[aria-label="${label}"] dt`)]
  .map((name) => [name.textContent, name.nextElementSibling?.textContent]);
const alert = () => host.querySelector('[role="alert"]')?.textContent;

describe("MoneyFlowView", () => {
  it("names every line of a person's money in and out", async () => {
    const partnerAccount = {
      ...account, account_id: "partner-current", kind: "current" as const, product: "Synthetic Current",
      masked_suffix: "0003", holder: { kind: "person" as const, name: "Jan Example" },
    };
    const jointAccount = {
      ...account, account_id: "joint-current", kind: "current" as const, product: "Synthetic Current",
      masked_suffix: "0004", holder: { kind: "joint" as const, name: null },
    };
    const ownSavings = {
      ...account, account_id: "own-savings", product: "Own Savings", masked_suffix: "0005",
      holder: { kind: "person" as const, name: "Anna Example" },
    };
    await show(reader(ok(flow({
      accounts: [account, partnerAccount, jointAccount, ownSavings],
      holders: [{ holder: { kind: "person", name: "Anna Example" }, totals: [total({
        money_in: "5150", money_out: "2190", unexplained: "-30", lines: [
          line({ direction: "in", kind: "income", name: "Salary", amount: "5000" }),
          line({ direction: "in", kind: "refund", name: "Food", display_name: "Groceries", amount: "50" }),
          line({ direction: "in", kind: "unclassified", amount: "40" }),
          line({ direction: "in", kind: "own_transfer", account_id: "savings", account_kind: "savings", amount: "60" }),
          line({ kind: "own_transfer", account_id: "own-savings", account_kind: "savings", amount: "1000" }),
          line({ kind: "own_transfer", account_kind: "credit_card", amount: "500" }),
          line({ kind: "own_transfer", account_id: "partner-current", account_kind: "current", amount: "200" }),
          line({ kind: "own_transfer", account_id: "joint-current", account_kind: "current", amount: "100" }),
          line({ kind: "own_transfer", account_kind: "current", amount: "95" }),
          line({ kind: "own_transfer", account_kind: "savings", amount: "90" }),
          line({ kind: "own_transfer", amount: "85" }),
          line({ kind: "set_aside", amount: "80" }),
          line({ name: "Loan", amount: "70" }),
          line({ amount: "50" }),
        ],
      })] }],
    }))));
    expect(rows("Anna Example (PLN)")).toEqual([
      ["Money in", "5,150.00 PLN"], ["Salary", "5,000.00 PLN"], ["Refund: Groceries", "50.00 PLN"], ["To classify", "40.00 PLN"],
      ["From: Example Bank Synthetic Savings ••0002", "60.00 PLN"],
      ["Money out", "2,190.00 PLN"],
      ["To: Example Bank Own Savings ••0005", "1,000.00 PLN"],
      ["To: Credit card", "500.00 PLN"],
      ["To: Example Bank Synthetic Current ••0003 (Jan Example)", "200.00 PLN"],
      ["To: Example Bank Synthetic Current ••0004 (Joint)", "100.00 PLN"],
      ["To: another current account", "95.00 PLN"],
      ["To: Savings", "90.00 PLN"],
      ["To: another own account", "85.00 PLN"],
      ["Left out of the budget", "80.00 PLN"],
      ["Loan", "70.00 PLN"], ["Uncategorised", "50.00 PLN"],
      ["Not explained by the payments", "−30.00 PLN"],
    ]);
  });

  it("has a card for each person and currency with something to show", async () => {
    const nothing = total({ currency: "USD", money_in: "0", money_out: "0", lines: [] });
    await show(reader(ok(flow({ transfer_scan_limited: true, holders: [
      { holder: { kind: "joint", name: null }, totals: [total({ currency: "EUR" }), nothing, total()] },
      { holder: null, totals: [{ ...nothing, unexplained: "5" }] },
    ] }))));
    expect(cards()).toEqual(["Joint (PLN)", "Joint (EUR)", "Not set (USD)"]);
    expect(rows("Joint (PLN)").map(([name]) => name)).toEqual(["Money in", "Money out", "Food"]);
    expect(host.textContent).toContain("some possible pairs may be missing");
  });

  it("shows how much each kind of account changed since the month and the year started", async () => {
    const month = { ...change, current: "-200", savings: "1000.5", card_debt: "300" };
    const year = { ...month, since: "2026-01-01", current: "0", other: "-7", card_debt: "-40", complete: false };
    const quiet = { lines: [], money_in: "0", money_out: "0" };
    await show(reader(ok(flow({ holders: [
      { holder: { kind: "person", name: "Anna Example" }, totals: [total({ month, year })] },
      { holder: { kind: "person", name: "Only savings" }, totals: [total({ ...quiet, year: { ...year, current: null } })] },
      { holder: { kind: "person", name: "Nothing new" }, totals: [total({ ...quiet, month: { ...change, current: "0" }, year: change })] },
    ] }))));
    expect(cards()).toEqual(["Anna Example (PLN)", "Only savings (PLN)"]);
    const inYear = [["Savings accounts", "+1,000.50 PLN"], ["Other accounts", "−7.00 PLN"], ["Card debt", "−40.00 PLN"]];
    expect(rows("Anna Example (PLN)").slice(3)).toEqual([
      ["Current accounts", "−200.00 PLN"], ["Savings accounts", "+1,000.50 PLN"], ["Card debt", "+300.00 PLN"],
      ["Current accounts", "0.00 PLN"], ...inYear,
    ]);
    expect(rows("Only savings (PLN)")).toEqual(inYear);
    const notes = (label: string) => [...host.querySelectorAll(`article[aria-label="${label}"] p`)].map((note) => note.textContent);
    const ofYear = [
      "Change from Jan 1 to Nov 21",
      "Incomplete: payments since then can be missing.",
      "On card debt, + means more debt.",
    ];
    expect(notes("Anna Example (PLN)")).toEqual(["Change from Nov 1 to Nov 21", ...ofYear]);
    expect(notes("Only savings (PLN)")).toEqual(ofYear);
  });

  it("shows the change once in January, when the month and the year start together", async () => {
    const january = { ...change, since: "2026-01-01", current: "12" };
    await show(reader(ok(flow({ period: "2026-01", cutoff: "2026-01-31", holders: [
      { holder: null, totals: [total({ lines: [], month: january, year: january })] },
    ] }))));
    expect(rows("Not set (PLN)")).toEqual([["Current accounts", "+12.00 PLN"]]);
    expect(host.textContent).not.toContain("On card debt, + means more debt.");
  });

  it("shows each account from its opening to its closing balance, and whether that adds up", async () => {
    const texts = (label: string) => [...host.querySelectorAll(`article[aria-label="${label}"] :is(.budget-chip, p)`)]
      .map((item) => item.textContent);
    const spent = { lines: [line({ name: "Food" })], money_out: "10" };
    const problems = vi.spyOn(console, "error");
    await show(reader(ok(flow({ holders: [], accounts: [
      { ...account, account_id: "a", product: "Checked", kind: "current", holder: { kind: "joint", name: null }, opening: "100",
        closing: "90", check: "matches", unexplained: "0", ...spent },
      { ...account, account_id: "a", product: "Checked", currency: "EUR", kind: "current", opening: "100", closing: "85",
        check: "differs", unexplained: "-5", ...spent },
      { ...account, account_id: "b", product: null, masked_suffix: null, closing: "90", known_from: "2026-11-05" },
      { ...account, account_id: "c", product: "Card", kind: "credit_card", known_from: "2026-11-06", ...spent },
      { ...account, account_id: "d", product: "Empty" },
      { ...account, account_id: "e", product: "No currency", currency: null, ...spent },
      { ...account, account_id: "f", product: "Opening only", opening: "7" },
    ] }))));
    const [pln, eur, card] = ["Checked ••0002 (PLN)", "Checked ••0002 (EUR)", "Card ••0002 (PLN)"].map((name) => `Example Bank ${name}`);
    expect(problems).not.toHaveBeenCalled();  // React complains about two cards with the same key.
    expect(cards()).toEqual([pln, eur, "Example Bank (PLN)", card, "Example Bank Opening only ••0002 (PLN)"]);
    const flows = [["Money in", "0.00 PLN"], ["Money out", "10.00 PLN"], ["Food", "10.00 PLN"]];
    expect(rows(pln ?? "")).toEqual([["Balance at the start", "100.00 PLN"], ...flows, ["Balance at the end", "90.00 PLN"]]);
    expect(texts(pln ?? "")).toEqual(["Adds up", "Joint"]);
    expect(rows(eur ?? "").slice(-2)).toEqual([["Not explained by the payments", "−5.00 EUR"], ["Balance at the end", "85.00 EUR"]]);
    expect(texts(eur ?? "")).toEqual(["Doesn't add up", "A payment is missing here, or the bank booked it later."]);
    expect(rows("Example Bank (PLN)")[0]).toEqual(["Balance at the start", "Unknown"]);
    expect(texts("Example Bank (PLN)")).toEqual(["Not checked", "Payments before Nov 5 can be missing."]);
    expect(rows(card ?? "")).toEqual(flows);
    expect(texts(card ?? "")).toEqual(["Payments before Nov 6 can be missing."]);
  });

  it("leads from a card repayment to what was bought with the card", async () => {
    const scroll = vi.fn();
    HTMLElement.prototype.scrollIntoView = scroll;  // jsdom has none.
    const repayment = line({ kind: "own_transfer", account_id: "card", account_kind: "credit_card", amount: "500" });
    const card = { ...account, account_id: "card", product: "Card", kind: "credit_card" as const, money_out: "10", lines: [line({ name: "Food" })] };
    await show(reader(ok(flow({
      holders: [{ holder: null, totals: [total({ lines: [
        repayment, line({ kind: "own_transfer", account_id: "savings", account_kind: "savings" }), line({ name: "Food" })] })] }],
      // The savings account has nothing to show, and the other card is in another currency.
      accounts: [account, { ...card, currency: "EUR" }, card],
    }))));
    const links = [...host.querySelectorAll<HTMLButtonElement>("dt button")];
    expect(links.map((link) => link.textContent)).toEqual(["To: Example Bank Card ••0002"]);
    await act(async () => { links[0]?.click(); await Promise.resolve(); });
    expect(document.activeElement?.getAttribute("aria-label")).toBe("Example Bank Card ••0002 (PLN)");
    expect(scroll.mock.contexts).toEqual([document.activeElement]);
  });

  it("keeps a person apart who has the same name as the joint accounts", async () => {
    const problems = vi.spyOn(console, "error");
    await show(reader(ok(flow({ holders: [
      { holder: { kind: "joint", name: null }, totals: [total()] }, { holder: { kind: "person", name: "Joint" }, totals: [total()] },
    ] }))));
    expect(problems).not.toHaveBeenCalled();
    expect(cards()).toEqual(["Joint (PLN)", "Joint (PLN)"]);
  });

  it("goes back from the month of the server, and not past it", async () => {
    const read = reader(ok(flow()), ok(flow({ period: "2026-10", holders: [] })));
    await show(read);
    const next = () => host.querySelector<HTMLButtonElement>('button[aria-label="Next month"]')?.disabled;
    expect([host.querySelector("h3")?.textContent, next()]).toEqual(["November 2026", true]);
    await press("Previous month");
    expect(read).toHaveBeenLastCalledWith("2026-10");
    expect([host.querySelector("h3")?.textContent, next()]).toEqual(["October 2026", false]);
    expect(host.textContent).toContain("No payments on current accounts in this month.");
    expect(host.textContent).not.toContain("some possible pairs");
    await press("Next month");
    expect(read).toHaveBeenLastCalledWith("2026-11");
    expect(next()).toBe(true);
  });

  it("ignores the late answer of a month that was left", async () => {
    let late: (answer: BudgetResult<AnalyticsMoneyFlow>) => void = () => undefined;
    const read = reader(ok(flow()));
    await show(read);
    read.mockReturnValueOnce(new Promise((resolve) => { late = resolve; }));
    await press("Previous month");
    expect(host.querySelector('[role="status"]')?.textContent).toBe("Loading the money flow…");
    expect(cards()).toEqual([]);
    await press("Next month");
    await act(async () => { late(failed); await Promise.resolve(); });
    expect([cards(), alert()]).toEqual([["Anna Example (PLN)"], undefined]);
  });

  it("says that it couldn't be loaded, and leaves lost access to the budget", async () => {
    await show(reader(failed));
    expect(alert()).toBe("The money flow could not be loaded.");
    const onAccessLoss = vi.fn(() => true);
    await show(reader({ ok: false, status: 401, error: "unauthorized" }), onAccessLoss);
    expect(onAccessLoss).toHaveBeenCalledTimes(1);
    expect(alert()).toBeUndefined();
  });
});
