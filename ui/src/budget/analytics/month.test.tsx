// Synthetic data only: no real account, transaction or bank values.
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadLocale } from "../../i18n";
import type { BudgetApi, BudgetResult } from "../api";
import { annotationOf, categoryList, entriesOf, entry, overviewOf, totals, transfersOf } from "./fixtures";
import type { UncategorisedGroup } from "./model";
import { MonthView } from "./month";

function ok<T>(data: T): Promise<BudgetResult<T>> { return Promise.resolve({ ok: true, data }); }

function fakeApi() {
  return {
    overview: vi.fn<BudgetApi["overview"]>((period) => ok(overviewOf(period, { currencies: [totals("EUR"), totals("PLN")] }))),
    analyticsTransactions: vi.fn<BudgetApi["analyticsTransactions"]>((period) => ok(entriesOf(period, [entry("e1")]))),
    analyticsTransactionsByKeys: vi.fn<BudgetApi["analyticsTransactionsByKeys"]>(() => ok(entriesOf("", [entry("e1")]))),
    categories: vi.fn<BudgetApi["categories"]>(() => ok({ categories: categoryList })),
    annotate: vi.fn<BudgetApi["annotate"]>(() => ok({ annotation: annotationOf() })),
    transfers: vi.fn<BudgetApi["transfers"]>((period) => ok(transfersOf(period))),
    decideTransfer: vi.fn<BudgetApi["decideTransfer"]>(),
  } satisfies Pick<BudgetApi,
    "overview" | "analyticsTransactions" | "analyticsTransactionsByKeys" | "categories" | "annotate" | "transfers"
    | "decideTransfer">;
}

function merchant(name: string, amounts: string[], source?: NonNullable<UncategorisedGroup["suggestion"]>["source"]): UncategorisedGroup {
  return {
    counterparty_key: name.toLowerCase(), counterparty_name: name,
    amounts: amounts.map((amount) => ({ amount, currency: "PLN" })),
    suggestion: source === undefined ? null : { category_id: "cat-food", source },
  };
}

function withRuleApi(groups: UncategorisedGroup[]) {
  return {
    ...fakeApi(),
    uncategorised: vi.fn<BudgetApi["uncategorised"]>(() => ok({ groups })),
    previewRules: vi.fn<BudgetApi["previewRules"]>(() => ok({
      ok: true, preview: { preview_id: "preview-1", affected_count: 8, expires_at: 100, rule_count: 1,
        examples: [{ account_id: "acc-1", entry_reference: "entry-1" }] },
    })),
    saveRules: vi.fn<BudgetApi["saveRules"]>(() => ok({ ok: true, batch: { changed: true, rules: [] } })),
  };
}

let host: HTMLElement;
let root: Root;
beforeEach(async () => {
  await loadLocale("en");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => { root.unmount(); await Promise.resolve(); });
  host.remove();
  await loadLocale("en");
});

async function settle(): Promise<void> {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
}
async function show(api: ReturnType<typeof fakeApi>, initialMonth?: string, canCreateRules?: boolean): Promise<void> {
  await act(async () => {
    root.render(<MonthView api={api} accounts={[]} locale="en" revision={0}
      onAccessLoss={() => false} initialMonth={initialMonth} canCreateRules={canCreateRules}
      today={() => new Date(2026, 10, 21, 12)} />);
    await Promise.resolve();
  });
  await settle();
}
function labelled(label: string): HTMLButtonElement {
  const found = host.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`);
  if (found === null) throw new Error(`button ${label} missing`);
  return found;
}
async function click(element: HTMLElement | null | undefined): Promise<void> {
  await act(async () => { element?.click(); await Promise.resolve(); });
  await settle();
}

function uncategorisedPanel(): HTMLElement {
  const panel = host.querySelector<HTMLElement>('section[aria-label="Uncategorised"]');
  if (panel === null) throw new Error("Uncategorised panel missing");
  return panel;
}

function groupButton(name: string, scope: ParentNode): HTMLButtonElement {
  const found = [...scope.querySelectorAll("button")].find((button) => button.textContent === name);
  if (found === undefined) throw new Error(`button ${name} missing`);
  return found;
}

async function chooseRuleOption(panel: HTMLElement, name: string, value: string): Promise<void> {
  const select = panel.querySelector<HTMLSelectElement>(`select[name="${name}"]`);
  if (select === null) throw new Error(`rule field ${name} missing`);
  await act(async () => {
    select.value = value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
    await Promise.resolve();
  });
}

async function editNeedle(panel: HTMLElement, value: string): Promise<void> {
  const input = panel.querySelector<HTMLTextAreaElement>('textarea[name="value"]');
  if (input === null) throw new Error("rule text missing");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    await Promise.resolve();
  });
}

describe("month view", () => {
  it("reads the current month's overview and entries and offers its currencies as a filter", async () => {
    const api = fakeApi();
    await show(api);
    expect(host.querySelector("h3")?.textContent).toBe("November 2026");
    expect(api.overview).toHaveBeenCalledWith("2026-11");
    expect(api.analyticsTransactions).toHaveBeenCalledWith("2026-11", expect.anything());
    const currency = [...host.querySelectorAll("label")].find((item) => item.textContent.startsWith("Currency"))?.querySelector("select");
    expect([...currency?.options ?? []].map((option) => option.value)).toEqual(["", "EUR", "PLN"]);
    expect(labelled("Next month").disabled).toBe(true);
  });

  it("moves both panels between months and never past the current one", async () => {
    const api = fakeApi();
    await show(api);
    await click(labelled("Previous month"));
    expect(host.querySelector("h3")?.textContent).toBe("October 2026");
    expect(api.overview).toHaveBeenLastCalledWith("2026-10");
    expect(api.analyticsTransactions).toHaveBeenLastCalledWith("2026-10", expect.anything());
    expect(labelled("Next month").disabled).toBe(false);
    await click(labelled("Next month"));
    expect(api.overview).toHaveBeenLastCalledWith("2026-11");
    expect(labelled("Next month").disabled).toBe(true);
  });

  it("opens on a month chosen elsewhere, but never on a future or invalid one", async () => {
    const api = fakeApi();
    await show(api, "2026-03");
    expect(api.overview).toHaveBeenLastCalledWith("2026-03");
    expect(host.querySelector("h3")?.textContent).toBe("March 2026");
    await act(async () => { root.unmount(); await Promise.resolve(); });
    root = createRoot(host);
    await show(api, "2027-01");
    expect(api.overview).toHaveBeenLastCalledWith("2026-11");
    await act(async () => { root.unmount(); await Promise.resolve(); });
    root = createRoot(host);
    await show(api, "nope");
    expect(api.overview).toHaveBeenLastCalledWith("2026-11");
  });

  it("shows uncategorised groups by count then total with suggestion sources and folded-away singles", async () => {
    const frequent = merchant("Synthetic Frequent", ["1", "2", "3"], "receipt");
    frequent.amounts.push({ amount: "0.25", currency: "EUR" });
    const smaller = merchant("Synthetic Smaller", ["0.1", "0.2"], "rule");
    const larger = merchant("Synthetic Larger", ["30.1", "20.1"], "history");
    const api = withRuleApi([smaller, merchant("Synthetic Single", ["100"]), larger, frequent]);

    await show(api);

    expect(api.uncategorised).toHaveBeenCalledExactlyOnceWith();
    const panel = uncategorisedPanel();
    expect(panel.textContent).toContain("Last 12 months");
    const repeated = [...panel.querySelectorAll(":scope > ul > li")];
    expect(repeated.map((row) => row.querySelector(".budget-entry-text > strong")?.textContent)).toEqual([
      "Synthetic Frequent", "Synthetic Larger", "Synthetic Smaller",
    ]);
    expect(repeated[0]?.textContent).toContain("Entries: 4");
    expect(repeated[0]?.textContent).toContain("6.00 PLN");
    expect(repeated[0]?.textContent).toContain("0.25 EUR");
    expect(repeated[0]?.textContent).toContain("Suggested category Synthetic Food");
    expect(repeated[0]?.querySelector("small")?.textContent).toBe("Linked receipt");
    expect(repeated[1]?.querySelector("small")?.textContent).toBe("Transaction history");
    expect(repeated[2]?.querySelector("small")?.textContent).toBe("Similar rule");
    expect(repeated[2]?.textContent).toContain("0.30 PLN");
    const others = panel.querySelector("details");
    expect(others?.open).toBe(false);
    expect(others?.querySelector("summary")?.textContent).toBe("Other (1)");
    expect(api.previewRules).not.toHaveBeenCalled();
    expect(api.saveRules).not.toHaveBeenCalled();
    expect(api.annotate).not.toHaveBeenCalled();

    await click(labelled("Previous month"));
    expect(api.analyticsTransactions).toHaveBeenLastCalledWith("2026-10", expect.anything());
    expect(api.uncategorised).toHaveBeenCalledExactlyOnceWith();
    expect(uncategorisedPanel()).toBe(panel);
  });

  it("prefills a suggested rule and applies it only after preview and explicit save", async () => {
    const api = withRuleApi([merchant("Synthetic Shop", ["2", "3"], "receipt")]);
    await show(api);
    const panel = uncategorisedPanel();

    await click(groupButton("Create rule", panel));

    expect(panel.querySelector<HTMLSelectElement>('select[name="field"]')?.value).toBe("counterparty_name");
    expect(panel.querySelector<HTMLTextAreaElement>('textarea[name="value"]')?.value).toBe("synthetic shop");
    expect(panel.querySelector<HTMLSelectElement>('select[name="category_id"]')?.value).toBe("cat-food");
    expect(api.previewRules).not.toHaveBeenCalled();
    await click(groupButton("Preview", panel));

    expect(api.previewRules).toHaveBeenCalledExactlyOnceWith([{
      rule_id: null, expected_version: 0, field: "counterparty_name", operator: "equals", value: "synthetic shop",
      category_id: "cat-food", kind: "auto", priority: 10000, enabled: true,
    }]);
    const preview = panel.querySelector('[role="region"][aria-label="Preview"]');
    expect(preview?.textContent).toContain("This rule would apply to 8 entries");
    expect(api.saveRules).not.toHaveBeenCalled();
    expect(api.annotate).not.toHaveBeenCalled();

    await click(groupButton("Change the rule", panel));
    await click(groupButton("Cancel", panel));
    expect(panel.querySelector('[role="region"][aria-label="Preview"]')).toBeNull();
    expect(api.saveRules).not.toHaveBeenCalled();

    await click(groupButton("Create rule", panel));
    await click(groupButton("Preview", panel));
    await click(groupButton("Save rule", panel));

    expect(api.saveRules).toHaveBeenCalledExactlyOnceWith("preview-1");
    expect(api.uncategorised).toHaveBeenCalledTimes(2);
    expect(api.analyticsTransactions).toHaveBeenCalledTimes(2);
    expect(api.annotate).not.toHaveBeenCalled();
  });

  it("opens description groups with the folded text and invalidates a preview when the draft changes", async () => {
    const description = "synthetic description\nsynthetic second line";
    const group = { ...merchant("", ["2", "3"], "history"), counterparty_key: description };
    const api = withRuleApi([group]);
    api.categories.mockImplementation(() => ok({ categories: [
      ...categoryList,
      { id: "cat-transport", name: "Synthetic Transport", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
    ] }));
    await show(api);
    const panel = uncategorisedPanel();
    expect(panel.querySelector(".budget-entry-text > strong")?.textContent).toBe(description);

    await click(groupButton("Create rule", panel));

    expect(panel.querySelector<HTMLSelectElement>('select[name="field"]')?.value).toBe("description");
    expect(panel.querySelector<HTMLTextAreaElement>('textarea[name="value"]')?.value).toBe(description);
    expect(groupButton("Preview", panel).disabled).toBe(true);
    expect(panel.textContent).toContain("without line breaks or control characters");
    expect(api.previewRules).not.toHaveBeenCalled();

    await editNeedle(panel, "synthetic description");
    await chooseRuleOption(panel, "operator", "contains");
    await click(groupButton("Preview", panel));
    expect(api.previewRules).toHaveBeenNthCalledWith(1, [expect.objectContaining({
      field: "description", operator: "contains", value: "synthetic description", category_id: "cat-food",
    })]);

    await chooseRuleOption(panel, "field", "mcc");
    expect(panel.querySelector('[role="region"][aria-label="Preview"]')).toBeNull();
    await editNeedle(panel, "5411");
    await chooseRuleOption(panel, "category_id", "cat-transport");
    expect(api.saveRules).not.toHaveBeenCalled();

    await click(groupButton("Preview", panel));
    expect(api.previewRules).toHaveBeenNthCalledWith(2, [expect.objectContaining({
      field: "mcc", operator: "contains", value: "5411", category_id: "cat-transport",
    })]);
    expect(panel.querySelector('[role="region"][aria-label="Preview"]')?.textContent).toContain("This rule would apply to 8 entries");
    expect(api.saveRules).not.toHaveBeenCalled();
    await click(groupButton("Save rule", panel));
    expect(api.saveRules).toHaveBeenCalledExactlyOnceWith("preview-1");
  });

  it("lets an owner choose a category for a single without evidence and keeps the other singles open after save", async () => {
    const api = withRuleApi([merchant("Synthetic Single", ["1"]), merchant("Synthetic Another", ["2"], "history")]);
    await show(api);
    const panel = uncategorisedPanel();
    const others = panel.querySelector("details");
    if (others === null) throw new Error("Other groups missing");
    await act(async () => {
      others.open = true;
      others.dispatchEvent(new Event("toggle"));
      await Promise.resolve();
    });
    const single = panel.querySelector<HTMLButtonElement>('button[aria-label="Create rule · Synthetic Single"]');
    await click(single);
    expect(panel.textContent).toContain("No category suggested");
    expect(api.previewRules).not.toHaveBeenCalled();

    await chooseRuleOption(panel, "category_id", "cat-food");
    await click(groupButton("Preview", panel));
    expect(api.previewRules).toHaveBeenCalledTimes(1);
    expect(api.saveRules).not.toHaveBeenCalled();
    await click(groupButton("Save rule", panel));
    expect(uncategorisedPanel().querySelector("details")?.open).toBe(true);
  });

  it("shows suggestions without rule controls when the owner has view access only", async () => {
    const api = withRuleApi([merchant("Synthetic Shop", ["2", "3"], "receipt")]);
    await show(api, undefined, false);
    expect(uncategorisedPanel().textContent).toContain("Linked receipt");
    expect(uncategorisedPanel().querySelector("button")).toBeNull();
    expect(api.previewRules).not.toHaveBeenCalled();
    expect(api.saveRules).not.toHaveBeenCalled();
  });

    it("re-reads the totals and the entries after a saved correction", async () => {
    const api = fakeApi();
    await show(api);
    expect(api.overview).toHaveBeenCalledTimes(1);
    await click(host.querySelector<HTMLButtonElement>(".budget-entry-category"));
    await act(async () => { host.querySelector<HTMLFormElement>(".budget-entry-editor")?.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.annotate).toHaveBeenCalledTimes(1);
    expect(api.overview).toHaveBeenCalledTimes(2);
    expect(api.analyticsTransactions).toHaveBeenCalledTimes(2);
    expect(api.transfers).toHaveBeenCalledTimes(2);
  });

  it("forwards initial currency and provisional keys to Transactions, scrolls into view, and drops them on month navigation", async () => {
    const scrollIntoView = vi.fn();
    const prevScroll = (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      const api = fakeApi();
      const pendingRow = entry("pending-1", { remittance_information: ["Synthetic Pending Item"] });
      const rows = [
        pendingRow,
        entry("explicit-1", {
          remittance_information: ["Synthetic Explicit Item"],
          annotation: { version: 1, mode: "manual", category_id: "cat-food", kind: "expense", stale: false },
          effective: { kind: "expense", category_id: "cat-food", source: "manual", rule_id: null },
        }),
      ];
      api.analyticsTransactions.mockImplementation((period) => ok(entriesOf(period, rows)));
      api.analyticsTransactionsByKeys.mockImplementation(() => ok(entriesOf("", [pendingRow])));
      await act(async () => {
        root.render(<MonthView api={api} accounts={[]} locale="en" revision={0}
          onAccessLoss={() => false} initialMonth="2026-03" initialCurrency="EUR"
          initialProvisionalKeys={["acc-1/pending-1"]} initialProvisionalTotal={505}
          initialProvisionalTruncated={true} today={() => new Date(2026, 10, 21, 12)} />);
        await Promise.resolve();
      });
      await settle();

      expect(api.analyticsTransactionsByKeys).toHaveBeenCalledWith({
        row_keys: ["acc-1/pending-1"], currency: "EUR",
      });
      const provisionalToggle = host.querySelector<HTMLInputElement>('input[name="provisional"]');
      expect(provisionalToggle?.checked).toBe(true);
      const currencySelect = [...host.querySelectorAll("label")].find((item) => item.textContent.startsWith("Currency"))?.querySelector("select");
      expect(currencySelect?.value).toBe("EUR");
      expect([...host.querySelectorAll(".budget-entry-text")].map((item) => item.textContent)).toEqual(["Synthetic Pending Item"]);
      expect(host.textContent).toContain("1 entries");
      expect(host.textContent).toContain("Showing first 1 of 505.");
      expect(scrollIntoView).toHaveBeenCalled();

      // Navigating to another month does not apply the originating month's provisional keys or truncation note.
      await click(host.querySelector<HTMLButtonElement>('button[aria-label="Previous month"]') ?? undefined);
      expect(api.analyticsTransactionsByKeys).toHaveBeenCalledTimes(1);
      expect(api.analyticsTransactions).toHaveBeenLastCalledWith("2026-02", { currency: "EUR", category: "", kind: "", query: "" });
      expect(host.querySelector<HTMLInputElement>('input[name="provisional"]')).toBeNull();
      expect(host.textContent).not.toContain("Showing first");
      expect([...host.querySelectorAll(".budget-entry-text")].map((item) => item.textContent)).toEqual([
        "Synthetic Pending Item",
        "Synthetic Explicit Item",
      ]);
    } finally {
      if (prevScroll === undefined) {
        delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
      } else {
        Element.prototype.scrollIntoView = prevScroll as typeof Element.prototype.scrollIntoView;
      }
    }
  });
});
