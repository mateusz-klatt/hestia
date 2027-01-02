// Synthetic data only: no real account, category, amount or bank values.
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadLocale, t } from "../../i18n";
import type { BudgetApi, BudgetResult } from "../api";
import { account, connection } from "../fixtures";
import { formatAmount } from "../model";
import { annotationOf, categoryList, entryAnnotation, incomeSuggestionOf, monthResultOf, monthlyBudgetChartsOf } from "./fixtures";
import { ANALYTICS_ERROR } from "./model";
import type { AnalyticsIncomeSuggestion, AnalyticsMonthlyBudgetCharts, AnnotationSaved } from "./model";
import { MonthBudgetView } from "./month_budget";
import type { MonthBudgetViewProps } from "./month_budget";

type Annotated = BudgetResult<{ annotation: AnnotationSaved }>;
const SAVED: Annotated = { ok: true, data: { annotation: annotationOf() } };
const CARD_TITLE = "Is this income in the right month?";
const CHANGE = "Change to: December 2026";
const LEAVE = "Leave as it is";

const accounts = [account({ id: "acc-1", display: { product: "Synthetic Main", currency: "PLN", masked_suffix: "0001",
  source: "offline_import", observed_at: 1, imported_at: 2 } })];

function month(suggestions?: AnalyticsIncomeSuggestion[]): BudgetResult<AnalyticsMonthlyBudgetCharts> {
  return { ok: true, data: monthlyBudgetChartsOf({ month_result: monthResultOf(),
    ...(suggestions === undefined ? {} : { income_suggestions: suggestions }) }) };
}
function fail<T>(status: number, error: string): BudgetResult<T> { return { ok: false, status, error }; }
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve: (value: T) => void = () => undefined;
  const promise = new Promise<T>((settled) => { resolve = settled; });
  return { promise, resolve };
}

function fakeApi(suggestions: AnalyticsIncomeSuggestion[] | undefined = [incomeSuggestionOf()]) {
  return {
    monthlyBudgetCharts: vi.fn<BudgetApi["monthlyBudgetCharts"]>().mockResolvedValue(month([]))
      .mockResolvedValueOnce(month(suggestions)),
    categories: vi.fn<BudgetApi["categories"]>().mockResolvedValue({ ok: true, data: { categories: [...categoryList,
      { id: "cat-salary", name: "Synthetic Salary", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null }] } }),
    settleMonth: vi.fn<BudgetApi["settleMonth"]>(),
    annotate: vi.fn<BudgetApi["annotate"]>().mockResolvedValue(SAVED),
  } satisfies MonthBudgetViewProps["api"];
}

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
  await loadLocale("en");
});

async function settle(): Promise<void> {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
}
async function show(api: ReturnType<typeof fakeApi>, props: Partial<MonthBudgetViewProps> = {}) {
  const onChanged = vi.fn();
  const onAccessLoss = vi.fn(() => false);
  await act(async () => {
    root.render(<MonthBudgetView api={api} accounts={accounts} connections={[connection]} locale="en-US" revision={0}
      onAccessLoss={onAccessLoss} onOpenMonth={() => undefined} onChanged={onChanged} {...props} />);
    await Promise.resolve();
  });
  await settle();
  return { onChanged };
}
async function click(element: HTMLElement): Promise<void> {
  await act(async () => { element.click(); await Promise.resolve(); });
  await settle();
}
/** As with a keyboard: the pressed button has the focus. */
async function press(element: HTMLButtonElement): Promise<void> {
  element.focus();
  await click(element);
}
const cards = () => [...host.querySelectorAll<HTMLElement>(".budget-income-question")];
function button(text: string, scope: ParentNode = host): HTMLButtonElement {
  const found = [...scope.querySelectorAll("button")].find((item) => item.textContent === text);
  if (found === undefined) throw new Error(`button ${text} missing`);
  return found;
}
/** The line about the last answer. */
const message = () => host.querySelector<HTMLElement>('.budget-notice[tabindex="-1"]');

describe("asking about the month of an income", () => {
  it("shows the payment above the summary, with both months and what to decide", async () => {
    await show(fakeApi());
    const [card, ...others] = cards();
    if (card === undefined) throw new Error("card missing");
    expect(others).toEqual([]);
    expect(card.querySelector("h4")?.textContent).toBe(CARD_TITLE);
    expect([...card.querySelectorAll("dt")].map((term) => [term.textContent, term.nextElementSibling?.textContent])).toEqual([
      ["Date", "Nov 18"], ["Account", "Synthetic Bank · Synthetic Main ••0001"], ["Category", "Synthetic Salary"],
      ["Amount", "4,000.00 PLN"], ["Budget month", "November 2026"], ["Suggested month", "December 2026"]]);
    expect([...card.querySelectorAll("p")].map((text) => text.textContent)).toEqual([
      t("budget.monthBudget.incomeMonthWhy"), t("budget.monthBudget.incomeMonthHow")]);
    expect([...card.querySelectorAll("button")].map((item) => item.textContent)).toEqual([CHANGE, LEAVE]);
    expect(card.parentElement?.nextElementSibling?.className).toBe("budget-summary");
    expect(message()).toBeNull();
  });

  it("tells several payments apart by date and amount", async () => {
    const earlier = incomeSuggestionOf({ entry_reference: "salary-1", posted_on: "2026-11-02", amount: "3900", suggested_period: "2026-10" });
    await show(fakeApi([earlier, incomeSuggestionOf()]));
    expect(cards().map((card) => card.getAttribute("aria-label"))).toEqual([
      `${CARD_TITLE} Nov 2, 3,900.00 PLN`, `${CARD_TITLE} Nov 18, 4,000.00 PLN`]);
    expect(cards().flatMap((card) => [...card.querySelectorAll("button")].map((item) => item.getAttribute("aria-label")))).toEqual([
      "Change to: October 2026, Nov 2, 3,900.00 PLN", "Leave as it is, Nov 2, 3,900.00 PLN",
      `${CHANGE}, Nov 18, 4,000.00 PLN`, `${LEAVE}, Nov 18, 4,000.00 PLN`]);
  });

  it("uses general words for an account and a category that it doesn't know", async () => {
    await show(fakeApi([incomeSuggestionOf({ account_id: "acc-gone", category_id: "cat-gone" })]), { connections: undefined });
    const values = [...(cards()[0]?.querySelectorAll("dd") ?? [])].map((value) => value.textContent);
    expect(values.slice(1, 3)).toEqual(["Account", "Income category"]);
    expect(host.innerHTML).not.toContain("gone");
  });

  it("asks nothing when the server has no question or doesn't know this one", async () => {
    await show(fakeApi([]));
    expect(cards()).toEqual([]);
    const older = fakeApi();
    older.monthlyBudgetCharts.mockReset().mockResolvedValue(month());
    await show(older, { revision: 1 });
    expect(cards()).toEqual([]);
    expect(host.querySelector(".budget-summary")).not.toBeNull();
  });

  it("changes the month, reads the budget again and moves the focus to what was saved", async () => {
    const [answer, again] = [deferred<Annotated>(), deferred<BudgetResult<AnalyticsMonthlyBudgetCharts>>()];
    const api = fakeApi();
    api.annotate.mockReturnValueOnce(answer.promise);
    api.monthlyBudgetCharts.mockReturnValueOnce(again.promise);
    const { onChanged } = await show(api);
    await press(button(CHANGE));
    expect(api.annotate).toHaveBeenCalledWith({ account_id: "acc-1", entry_reference: "salary-2", mode: "auto", category_id: null,
      kind: "auto", expected_fingerprint: "fp-salary-2", expected_version: 0, budget_period: "2026-12" });
    // One save at a time, also between the question and the result of the last month.
    for (const text of [CHANGE, LEAVE, "Mark as settled"]) expect(button(text).disabled, text).toBe(true);
    expect(onChanged).not.toHaveBeenCalled();

    await act(async () => { answer.resolve(SAVED); await Promise.resolve(); });
    await settle();
    expect(message()?.textContent).toBe("Nov 18 · 4,000.00 PLN · Budget month: December 2026");
    expect(message()?.getAttribute("role")).toBe("status");
    expect(document.activeElement).toBe(message());
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(api.monthlyBudgetCharts).toHaveBeenCalledTimes(2);
    expect(button(LEAVE).disabled).toBe(true);

    await act(async () => { again.resolve(month([])); await Promise.resolve(); });
    await settle();
    expect(cards()).toEqual([]);
    expect(button("Mark as settled").disabled).toBe(false);
    expect(document.activeElement).toBe(message());
  });

  it("leaves the month as it is and keeps a manual choice of the category", async () => {
    const annotation = entryAnnotation({ version: 5, mode: "manual", category_id: "cat-salary", kind: "income" });
    const api = fakeApi([incomeSuggestionOf({ annotation })]);
    const { onChanged } = await show(api);
    await press(button(LEAVE));
    expect(api.annotate).toHaveBeenCalledWith({ account_id: "acc-1", entry_reference: "salary-2", mode: "manual",
      category_id: "cat-salary", kind: "income", expected_fingerprint: "fp-salary-2", expected_version: 5, budget_period: "2026-11" });
    expect(message()?.textContent).toBe("Nov 18 · 4,000.00 PLN · Budget month: November 2026");
    expect(cards()).toEqual([]);
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it.each([
    [409, ANALYTICS_ERROR.conflict, "budget.transactions.conflict"],
    [409, ANALYTICS_ERROR.sourceChanged, "budget.transactions.changed"],
    [400, ANALYTICS_ERROR.invalidRequest, "budget.transactions.conflict"],
  ] as const)("reads the budget again after %i %s and asks with the newest state", async (status, error, text) => {
    const api = fakeApi();
    api.annotate.mockResolvedValueOnce(fail(status, error));
    api.monthlyBudgetCharts.mockResolvedValueOnce(month([incomeSuggestionOf({
      fingerprint: "fp-new", annotation: entryAnnotation({ version: 2 }) })]));
    const { onChanged } = await show(api);
    await press(button(CHANGE));
    expect(message()?.textContent).toBe(t(text));
    expect(message()?.getAttribute("role")).toBe("alert");
    expect(document.activeElement).toBe(message());
    expect(api.monthlyBudgetCharts).toHaveBeenCalledTimes(2);
    expect(onChanged).not.toHaveBeenCalled();

    await press(button(CHANGE));
    expect(api.annotate).toHaveBeenLastCalledWith(expect.objectContaining({ expected_fingerprint: "fp-new", expected_version: 2 }));
    expect(message()?.getAttribute("role")).toBe("status");
  });

  it("keeps the question when the answer couldn't be saved", async () => {
    const api = fakeApi();
    api.annotate.mockResolvedValueOnce(fail(0, "budget_network"));
    const { onChanged } = await show(api);
    await press(button(CHANGE));
    expect(message()?.textContent).toBe(t("budget.transactions.saveError"));
    expect(message()?.getAttribute("role")).toBe("alert");
    expect(document.activeElement).toBe(message());
    expect(button(CHANGE).disabled).toBe(false);
    expect(api.monthlyBudgetCharts).toHaveBeenCalledTimes(1);
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("doesn't take the focus from a control that somebody has moved to", async () => {
    const answer = deferred<Annotated>();
    const api = fakeApi();
    api.annotate.mockReturnValueOnce(answer.promise);
    await show(api);
    await press(button(CHANGE));
    const currency = host.querySelector<HTMLSelectElement>('select[name="currency"]');
    currency?.focus();
    await act(async () => { answer.resolve(SAVED); await Promise.resolve(); });
    await settle();
    expect(message()?.getAttribute("role")).toBe("status");
    expect(document.activeElement).toBe(currency);
  });

  it("still says what was saved when the budget can't be read again, and forgets it in another month", async () => {
    const api = fakeApi();
    api.monthlyBudgetCharts.mockResolvedValueOnce(fail(500, "budget_internal_error"));
    await show(api);
    await press(button(CHANGE));
    expect(message()?.textContent).toContain("Budget month: December 2026");
    expect([...host.querySelectorAll('[role="alert"]')].map((item) => item.textContent)).toEqual([t("budget.monthBudget.error")]);
    expect(document.activeElement).toBe(message());

    await click(button("◀"));
    expect(message()).toBeNull();
  });

  it("says nothing in another month, but reads that one again and reports the change", async () => {
    const answer = deferred<Annotated>();
    const api = fakeApi();
    api.annotate.mockReturnValueOnce(answer.promise);
    const { onChanged } = await show(api);
    const october = { ok: true as const, data: monthlyBudgetChartsOf({ period: "2026-10", income_suggestions: [] }) };
    api.monthlyBudgetCharts.mockResolvedValue(october);
    await press(button(CHANGE));
    await click(button("◀"));
    await act(async () => { answer.resolve(SAVED); await Promise.resolve(); });
    await settle();
    expect(api.monthlyBudgetCharts.mock.calls.map(([period]) => period)).toEqual([undefined, "2026-10", "2026-10"]);
    expect(message()).toBeNull();
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it("names the payment in another month when the answer about it couldn't be saved", async () => {
    const answer = deferred<Annotated>();
    const api = fakeApi();
    api.annotate.mockReturnValueOnce(answer.promise);
    const { onChanged } = await show(api);
    api.monthlyBudgetCharts.mockResolvedValue({ ok: true, data: monthlyBudgetChartsOf({ period: "2026-10", income_suggestions: [] }) });
    await press(button(CHANGE));
    await click(button("◀"));
    await act(async () => { answer.resolve(fail(0, "budget_network")); await Promise.resolve(); });
    await settle();
    const alert = host.querySelector('[role="alert"]')?.textContent ?? "";
    expect(alert).toBe("Nov 18 · 4,000.00 PLN · Could not save. Try again.");
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("leaves everything to the access barrier when an answer shows that access is gone", async () => {
    const api = fakeApi();
    api.annotate.mockResolvedValueOnce(fail(403, "forbidden"));
    const onAccessLoss = vi.fn((result: { ok: boolean }) => !result.ok);
    const { onChanged } = await show(api, { onAccessLoss });
    await press(button(LEAVE));
    expect(onAccessLoss).toHaveBeenLastCalledWith(fail(403, "forbidden"));
    expect(message()).toBeNull();
    expect(api.monthlyBudgetCharts).toHaveBeenCalledTimes(1);
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("shows the question to a person who can only read, without buttons and without telling them to change it", async () => {
    await show(fakeApi(), { readOnly: true });
    expect(cards()).toHaveLength(1);
    expect(cards()[0]?.textContent).toContain("Suggested month");
    expect([...(cards()[0]?.querySelectorAll("p") ?? [])].map((text) => text.textContent)).toEqual([
      t("budget.monthBudget.incomeMonthWhy")]);
    expect(cards()[0]?.querySelector("button")).toBeNull();
  });

  it("works without a page around it that wants to know about changes", async () => {
    const api = fakeApi();
    await show(api, { onChanged: undefined });
    await press(button(CHANGE));
    expect(message()?.getAttribute("role")).toBe("status");
  });

  it("names the months in the chosen language", async () => {
    await loadLocale("pl");
    await show(fakeApi(), { locale: "pl" });
    const amount = formatAmount("4000", "PLN", "pl");
    expect(button("Zmień na: grudzień 2026").getAttribute("aria-label")).toBe(`Zmień na: grudzień 2026, 18 lis, ${amount}`);
    await press(button("Zostaw bez zmian"));
    expect(message()?.textContent).toBe(`18 lis · ${amount} · Miesiąc budżetu: listopad 2026`);
  });
});
