// Synthetic data only: no real account, bank or amount.
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { currentLocale, loadLocale } from "../../i18n";
import type { BudgetApi, BudgetResult } from "../api";
import { MoneyPanel } from "./money";
import type { MoneyPanelProps } from "./money";
import type { AnalyticsMoney, AnalyticsMoneyAccount, AnalyticsMoneyTotal } from "./model";

const account = (changes: Partial<AnalyticsMoneyAccount> = {}): AnalyticsMoneyAccount => ({
  account_id: "a", kind: "current", bank_name: "Example Bank", product: "Synthetic", masked_suffix: "0001",
  currency: "PLN", status: "available", available: "90", booked: "100", held: "10", credit_limit: null, debt: null,
  fetched_at: 1, incomes: [], for_later: "0", left_now: "90", ...changes,
});
const total = (changes: Partial<AnalyticsMoneyTotal> = {}): AnalyticsMoneyTotal => ({
  currency: "PLN", status: "available", current: "90", savings: "0", other: "0", card_debt: "0", after_cards: "90", for_later: "0", left_now: "90", ...changes,
});
const moneyOf = (accounts: AnalyticsMoneyAccount[], totals = [total()]): AnalyticsMoney => ({
  evaluated_at: 1, evaluation_date: "2026-12-19", period: "2026-12", income_window: null, accounts, totals,
});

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

async function show(
  money: BudgetApi["money"],
  onAccessLoss: MoneyPanelProps["onAccessLoss"] = () => false,
  revision = 0,
  connections?: BudgetApi["connections"],
): Promise<void> {
  const api = connections === undefined ? { money } : { money, connections };
  await act(async () => {
    root.render(<MoneyPanel api={api} locale={currentLocale()} revision={revision} onAccessLoss={onAccessLoss} />);
    await Promise.resolve();
    await Promise.resolve();
  });
}
const ok = (data: AnalyticsMoney) => () => Promise.resolve<BudgetResult<AnalyticsMoney>>({ ok: true, data });
const rows = () => [...host.querySelectorAll("tbody tr")].map((row) => row.textContent);

describe("MoneyPanel", () => {
  it("groups accounts by kind and shows what is available, blocked, owed and came in", async () => {
    await show(ok(moneyOf([
      account({ for_later: "60", left_now: "30", incomes: [
        { category_id: "salary", name: "Salary", display_name: "Paycheck", source: "income", budget_period: "2026-12",
          currency: "PLN", amount: "50" },
        { category_id: "salary", name: "Salary", source: "income", budget_period: "2027-01", currency: "PLN", amount: "60" },
      ] }),
      account({ account_id: "b", kind: "credit_card", product: null, masked_suffix: null, available: "960", booked: null,
        held: null, credit_limit: "1000", debt: "40" }),
      account({ account_id: "c", kind: "unknown", status: "unavailable", available: null, held: null, currency: null, fetched_at: null }),
      account({ account_id: "d", kind: "savings", status: "stale", held: "0", debt: "0" }),
    ], [total({ card_debt: "40", savings: "90", other: "5", after_cards: "50", for_later: "60", left_now: "-10" })])));
    const text = rows();
    expect([text[0], text[2], text[4], text[6]]).toEqual(["Current accounts", "Credit cards", "Savings", "Other accounts"]);
    expect(text[1]).toContain("Example Bank · Synthetic …0001");
    expect(text[1]).toContain("90.00 PLN10.00 PLN blocked30.00 PLN without next month's income");
    expect(text[1]).toContain("Paycheck 50.00 PLNSalary 60.00 PLN (counts for January 2027)");
    expect(text[3]).toContain("Example Bank · Account960.00 PLN40.00 PLN owed—");
    expect(text[5]).toContain("Out of date");
    expect(text[5]).not.toMatch(/blocked|owed|without/);
    expect(text[7]).toContain("No balance from the bank——");
    expect(host.textContent).toContain("Current balances as of Dec 19, 2026 · income shown for December 2026");
    expect(host.textContent).not.toContain("2026-12-19");
    expect(host.querySelector("dl")?.textContent).toBe("Left, not counting next month's income−10.00 PLN"
      + "Current accounts90.00 PLNCard debt40.00 PLNIncome for the next month60.00 PLNSavings90.00 PLNOther accounts5.00 PLN");
  });

  it("shows the money on the way between own accounts and says which transfers aren't counted", async () => {
    const transfer = { from_account_id: "a", to_account_id: "b", currency: "PLN", date: "2026-12-18" };
    await show(ok({ ...moneyOf([account()], [total({ in_transit: "600", after_cards: "690", left_now: "690" })]),
      in_transit: [{ ...transfer, amount: "600", counted: true }, { ...transfer, amount: "25", counted: false }] }));
    expect(host.querySelector("dl")?.textContent).toBe("Left, not counting next month's income690.00 PLN"
      + "Current accounts90.00 PLNOn the way between own accounts600.00 PLN");
    const notes = [...host.querySelectorAll("p")].map((item) => item.textContent).filter((item) => item.includes("sent on"));
    expect(notes).toHaveLength(1);
    expect(notes[0]).toMatch(/^25\.00 PLN sent on .*Dec.* to your other account: not shown there yet and not counted here\.$/);
  });

  it("says when a total is incomplete, hides empty tables, and hides the panel when empty or unsupported", async () => {
    await show(ok(moneyOf([], [total({ status: "partial", after_cards: null, left_now: null })])));
    expect(host.textContent).toContain("Incomplete");
    expect(host.querySelector("table")).toBeNull();
    expect(host.querySelector("dl")?.textContent).toBe("Left, not counting next month's income"
      + "Unknown: an account balance, card limit, or up-to-date transaction list is missingCurrent accounts90.00 PLN");
    expect(host.querySelector("dl dd small")).toBeNull();

    await show(ok(moneyOf([], [])), () => false, 1);
    expect(host.textContent).toBe("");

    await show(() => Promise.resolve({ ok: false, status: 404, error: "budget_http_404" }), () => false, 2);
    expect(host.textContent).toBe("");

    await show(() => Promise.resolve({ ok: false, status: 404, error: "budget_analytics_disabled" }), () => false, 3);
    expect(host.querySelector('[role="alert"]')?.textContent).toBe("Account balances could not be loaded.");

    // Pre-0.109 server refuses unclassified /api/budget/analytics/money to a delegate with 403 while budget.view works.
    const barrierOnOldServer = vi.fn(() => true);
    const aliveConnections = vi.fn<BudgetApi["connections"]>(() => Promise.resolve({
      ok: true,
      data: { connections: [], capabilities: {
        stored_reads: true, account_controls: false, background_selection: false, consent: false,
        refresh: false, background_polling: false, analytics: true, receipt_transaction_search: false,
      } },
    }));
    await show(
      () => Promise.resolve({ ok: false, status: 403, error: "budget_forbidden" }),
      barrierOnOldServer, 4, aliveConnections,
    );
    expect(aliveConnections).toHaveBeenCalledOnce();
    expect(barrierOnOldServer).not.toHaveBeenCalled();
    expect(host.textContent).toBe("");

    // Real budget.view revocation fails the probe too and forwards access loss to the shared barrier.
    const barrierOnRevoke = vi.fn((res: { ok: boolean; status?: number }) => !res.ok && res.status === 403);
    const revokedConnections = vi.fn<BudgetApi["connections"]>(() =>
      Promise.resolve({ ok: false, status: 403, error: "budget_forbidden" }));
    await show(
      () => Promise.resolve({ ok: false, status: 403, error: "budget_forbidden" }),
      barrierOnRevoke, 5, revokedConnections,
    );
    expect(revokedConnections).toHaveBeenCalledOnce();
    expect(barrierOnRevoke).toHaveBeenCalledWith({ ok: false, status: 403, error: "budget_forbidden" });
  });

  it.each([
    ["en", "Current balance after card debt", "There’s not enough data to tell how much of this balance is for next month.",
      "Incomplete", "Unknown:", "Income for the next month", "."],
    ["pl", "Saldo po odjęciu zadłużenia kart", "Brakuje danych, by ustalić, ile z tego salda przypada na następny miesiąc.",
      "Niepełne", "Nie wiadomo:", "Wpływy na następny miesiąc", ","],
  ] as const)("shows the known balance after card debt while next month's income is unknown in %s",
    async (locale, title, explanation, partial, unknownLabel, futureIncome, decimal) => {
      await loadLocale(locale);
      await show(ok(moneyOf([
        account({ for_later: "6.25", left_now: "83.75", incomes: [
          { category_id: "salary", name: "Sample income", source: "income", budget_period: "2027-01",
            currency: "PLN", amount: "6.25" },
        ] }),
        account({ account_id: "b", kind: "credit_card", currency: "EUR", debt: "0" }),
      ], [
        total({ status: "partial", card_debt: "42.5", after_cards: "47.5", for_later: "6.25", left_now: null }),
        total({ currency: "EUR", status: "partial", card_debt: "90", after_cards: "0", for_later: "10", left_now: null }),
        total({ currency: "USD", status: "partial", card_debt: "93.75", after_cards: "-3.75", for_later: "5", left_now: null }),
        total({ currency: "GBP", status: "partial", after_cards: null, left_now: null }),
      ])));

      for (const [currency, expected] of [
        ["PLN", `47${decimal}50 PLN`], ["EUR", `0${decimal}00 EUR`], ["USD", `−3${decimal}75 USD`],
      ] as const) {
        const card = host.querySelector(`article[aria-label="${currency}"]`);
        expect(card?.querySelector("dt")?.textContent).toBe(title);
        expect(card?.querySelector("dd strong")?.textContent).toBe(expected);
        expect(card?.querySelector("dd small")?.textContent).toBe(explanation);
        expect(card?.querySelector(".budget-chip")).toBeNull();
        expect(card?.textContent).not.toContain(partial);
        expect(card?.textContent).not.toContain(unknownLabel);
        expect(card?.textContent).not.toContain(futureIncome);
      }
      const unknown = host.querySelector('article[aria-label="GBP"]');
      expect(unknown?.querySelector(".budget-chip")?.textContent).toBe(partial);
      expect(unknown?.querySelector("dd")?.textContent).toContain(unknownLabel);
      expect(unknown?.querySelector("dd small")).toBeNull();
      expect(rows()[1]).toContain(`Sample income 6${decimal}25 PLN`);
    });

  it.each([
    ["stale savings", account({ kind: "savings", status: "stale" })],
    ["unavailable current balance in another currency", account({ currency: "EUR", status: "unavailable" })],
    ["missing current balance", account({ available: null })],
    ["missing savings balance", account({ kind: "savings", available: null })],
    ["missing card debt", account({ kind: "credit_card", debt: null })],
    ["unknown currency", account({ currency: null })],
  ] as const)("retains the partial warning with %s", async (_issue, affectedAccount) => {
    await show(ok(moneyOf([account({ account_id: "b" }), affectedAccount],
      [total({ status: "partial", left_now: null })])));

    const card = host.querySelector('article[aria-label="PLN"]');
    expect(card?.querySelector(".budget-chip")?.textContent).toBe("Incomplete");
    expect(card?.querySelector("dt")?.textContent).toBe("Current balance after card debt");
    expect(card?.querySelector("dd strong")?.textContent).toBe("90.00 PLN");
    expect(card?.querySelector("dd small")?.textContent).toBe(
      "There’s not enough data to tell how much of this balance is for next month.",
    );
  });

  it("uses a known zero final balance and handles missing legacy amounts", async () => {
    const legacy = {
      currency: "EUR", status: "partial", current: "90", savings: "0", other: "0", card_debt: "0", for_later: "0",
    } as AnalyticsMoneyTotal;
    await show(ok(moneyOf([], [
      total({ status: "partial", after_cards: "90", for_later: "90", left_now: "0" }),
      legacy,
      { ...legacy, currency: "USD", after_cards: "90" },
    ])));

    const known = host.querySelector('article[aria-label="PLN"]');
    expect(known?.querySelector("dt")?.textContent).toBe("Left, not counting next month's income");
    expect(known?.querySelector("dd strong")?.textContent).toBe("0.00 PLN");
    expect(known?.querySelector("dd small")).toBeNull();
    expect(known?.querySelector(".budget-chip")?.textContent).toBe("Incomplete");
    expect(known?.textContent).toContain("Income for the next month90.00 PLN");

    const unknown = host.querySelector('article[aria-label="EUR"]');
    expect(unknown?.querySelector("dt")?.textContent).toBe("Left, not counting next month's income");
    expect(unknown?.querySelector("dd")?.textContent)
      .toBe("Unknown: an account balance, card limit, or up-to-date transaction list is missing");
    expect(unknown?.querySelector("dd small")).toBeNull();

    const fallback = host.querySelector('article[aria-label="USD"]');
    expect(fallback?.querySelector(".budget-chip")?.textContent).toBe("Incomplete");
    expect(fallback?.querySelector("dt")?.textContent).toBe("Current balance after card debt");
    expect(fallback?.querySelector("dd strong")?.textContent).toBe("90.00 USD");
  });

  it("shows the main currency before the others", async () => {
    await show(ok(moneyOf([account()], ["CHF", "EUR", "PLN", "USD"].map((currency) => total({ currency })))));
    const cards = [...host.querySelectorAll("article")].map((card) => card.getAttribute("aria-label"));
    expect(cards).toEqual(["PLN", "CHF", "EUR", "USD"]);
  });

  it("totals the money by person and keeps a joint account apart", async () => {
    const joint = { kind: "joint", name: null };
    const anna = { kind: "person", name: "anna" };
    const trust = { kind: "trust", name: "Family Trust" };
    await show(ok({ ...moneyOf([
      account({ holder: joint }),
      account({ account_id: "b", holder: anna }),
      account({ account_id: "c", holder: null }),
      account({ account_id: "d", holder: trust }),
    ]),
      holders: [
        { holder: joint, totals: [total()] },
        { holder: anna, totals: [
          total({ currency: "EUR", current: "0", savings: "12", other: "3" }),
          total({ current: "5", savings: "7", other: "4", card_debt: "2", status: "partial" }),
        ] },
        { holder: trust, totals: [total({ current: "15" })] },
        { holder: null, totals: [total({ current: "0" })] },
      ] }));
    const region = host.querySelector('[aria-label="Where the money is"]');
    expect([...region?.querySelectorAll("tbody tr") ?? []].map((row) => row.textContent)).toEqual([
      "Joint (PLN)90.00 PLN———",
      "anna (PLN) Incomplete5.00 PLN2.00 PLN7.00 PLN4.00 PLN",
      "anna (EUR)——12.00 EUR3.00 EUR",
      "Family Trust (PLN)15.00 PLN———",
      "Not set (PLN)————",
    ]);
    const accounts = [...host.querySelectorAll('[role="region"][aria-label="Money on accounts"] tbody th[scope="row"]')].map((cell) => cell.textContent);
    expect(accounts).toEqual([
      "Example Bank · Synthetic …0001Joint",
      "Example Bank · Synthetic …0001anna",
      "Example Bank · Synthetic …0001",
      "Example Bank · Synthetic …0001Family Trust",
    ]);
  });

  it.each([
    ["available", "Joint90.00 PLN———"],
    ["stale", "Joint Incomplete90.00 PLN———"],
  ] as const)("shows holder balances with %s account data and unknown next-month income", async (status, expected) => {
    const holder = { kind: "joint", name: null };
    const subtotal = total({ status: "partial", left_now: null });
    await show(ok({
      ...moneyOf([account({ holder, status, for_later: null, left_now: null })], [subtotal]),
      holders: [{ holder, totals: [subtotal] }],
    }));

    const row = host.querySelector('[aria-label="Where the money is"] tbody tr');
    expect(row?.textContent).toBe(expected);
  });

  it("shows no table by person until an account has a holder with totals", async () => {
    await show(ok({ ...moneyOf([account()]), holders: [] }));
    expect(host.querySelector('[aria-label="Where the money is"]')).toBeNull();
    await show(ok({ ...moneyOf([account({ holder: { kind: "joint", name: null } })]),
      holders: [{ holder: { kind: "joint", name: null }, totals: [] }] }), () => false, 1);
    expect(host.querySelector('[aria-label="Where the money is"]')).toBeNull();
  });

  it("reports loading and failure, and stops when access is lost", async () => {
    await show(() => new Promise(() => undefined));
    expect(host.querySelector('[role="status"]')?.textContent).toBe("Loading account balances…");
    const fail = () => Promise.resolve<BudgetResult<AnalyticsMoney>>({ ok: false, status: 500, error: "x" });
    const lost = vi.fn(() => true);
    await show(fail, lost);
    expect(lost).toHaveBeenCalledOnce();
    expect(host.querySelector('[role="alert"]')).toBeNull();
    await show(fail, () => false, 1);
    expect(host.querySelector('[role="alert"]')?.textContent).toBe("Account balances could not be loaded.");
    await show(ok({} as AnalyticsMoney), () => false, 2);
    expect(host.querySelector('[role="alert"]')?.textContent).toBe("Account balances could not be loaded.");
  });

  it("formats the period note date and names the Gregorian month in Persian", async () => {
    await loadLocale("fa");
    await show(ok({
      ...moneyOf([account({
        incomes: [{ category_id: "salary", name: "Salary", source: "income", budget_period: "2027-02", currency: "PLN", amount: "60" }],
      })]),
      evaluation_date: "2027-01-01",
      period: "2027-01",
    }));
    const note = host.querySelector("p.budget-muted")?.textContent ?? "";
    expect(note).not.toMatch(/\d{4}-\d{2}-\d{2}/);
    expect(note).toContain("ژانویه");
    expect(host.textContent).toContain("فوریه");
  });

  it("never replaces a newer answer with an older one", async () => {
    let finish: (value: BudgetResult<AnalyticsMoney>) => void = () => undefined;
    const money = vi.fn<BudgetApi["money"]>()
      .mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }))
      .mockImplementation(ok(moneyOf([account({ available: "2" })])));
    const barrier = () => false;
    await show(money, barrier);
    await show(money, barrier, 1);
    await act(async () => { finish({ ok: true, data: moneyOf([account({ available: "1" })]) }); await Promise.resolve(); });
    expect(rows()[1]).toContain("2.00 PLN");
  });
});
