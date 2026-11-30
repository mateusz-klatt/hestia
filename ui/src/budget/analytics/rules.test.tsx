// Synthetic data only: no real account, transaction or bank values.
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createBudgetApi } from "../api";
import type { BudgetApi, BudgetResult } from "../api";
import { buildCategoryColors, contrastRatio, parseHexColor } from "./category_colors";
import { categoryList } from "./fixtures";
import type { AnalyticsCategory, AnalyticsRule, RuleCandidate, RulePreview, RuleSaved, UncategorisedGroup } from "./model";
import { loadLocale, t } from "../../i18n";
import { account } from "../fixtures";
import { CategoriesView } from "./rules";

function ok<T>(data: T): Promise<BudgetResult<T>> { return Promise.resolve({ ok: true, data }); }
function fail<T>(status: number, error: string): Promise<BudgetResult<T>> { return Promise.resolve({ ok: false, status, error }); }

const rule: AnalyticsRule = { id: "rule-1", version: 2, field: "counterparty_name", operator: "contains", value: "Synthetic Grocer",
  category_id: "cat-food", kind: "expense", priority: 50, enabled: false, created_at: 1, updated_at: 2 };
const saved: RuleSaved = { ...rule, changed: true };
const preview: RulePreview = { preview_id: "preview-1", affected_count: 23, expires_at: 2_000_000_000, examples: [
  { account_id: "acc-1", entry_reference: "synthetic-ref-1" }, { account_id: "gone", entry_reference: "synthetic-ref-2" }] };
const accounts = [account({ id: "acc-1", display: { product: "Synthetic Current", currency: "PLN", masked_suffix: "0001",
  source: "offline_import", observed_at: 1, imported_at: 2 } })];
const category = { id: "cat-new", name: "Synthetic New", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null, changed: true };

function fakeApi() {
  return {
    categories: vi.fn<BudgetApi["categories"]>(() => ok({ categories: categoryList })),
    createCategory: vi.fn<BudgetApi["createCategory"]>(() => ok({ category })),
    updateCategory: vi.fn<BudgetApi["updateCategory"]>(() => ok({ category: { ...category, id: "cat-food", version: 2 } })),
    spreadCategoryColors: vi.fn<BudgetApi["spreadCategoryColors"]>(() => ok({ categories: categoryList })),
    rules: vi.fn<BudgetApi["rules"]>(() => ok({ rules: [rule] })),
    previewRule: vi.fn<BudgetApi["previewRule"]>(() => ok({ preview })),
    saveRule: vi.fn<BudgetApi["saveRule"]>(() => ok({ rule: saved })),
    uncategorised: vi.fn<BudgetApi["uncategorised"]>(() => ok({ groups: [] })),
    previewRules: vi.fn<BudgetApi["previewRules"]>(() => ok({
      ok: true, preview: { preview_id: "preview-1", affected_count: 8, expires_at: 100, rule_count: 1,
        examples: [{ account_id: "acc-1", entry_reference: "entry-1" }] },
    })),
    saveRules: vi.fn<BudgetApi["saveRules"]>(() => ok({ ok: true, batch: { changed: true, rules: [] } })),
  } satisfies Pick<BudgetApi, "categories" | "createCategory" | "updateCategory" | "spreadCategoryColors" | "rules" | "previewRule" | "saveRule"
    | "uncategorised" | "previewRules" | "saveRules">;
}

function merchant(name: string, amounts: string[], source?: NonNullable<UncategorisedGroup["suggestion"]>["source"]): UncategorisedGroup {
  return {
    counterparty_key: name.toLowerCase(), counterparty_name: name,
    amounts: amounts.map((amount) => ({ amount, currency: "PLN" })),
    suggestion: source === undefined ? null : { category_id: "cat-food", source },
  };
}

function withUncategorised(groups: UncategorisedGroup[]) {
  const api = fakeApi();
  api.uncategorised.mockImplementation(() => ok({ groups }));
  return api;
}

let host: HTMLElement;
let root: Root;
beforeEach(() => {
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
async function show(api: ReturnType<typeof fakeApi>, options: { revision?: number; lost?: boolean;
  locale?: string; initialRule?: RuleCandidate | null; canCreateRules?: boolean } = {}) {
  const onAccessLoss = vi.fn((result: { ok: boolean }) => options.lost === true && !result.ok);
  const locale = options.locale ?? "en";
  await loadLocale(locale.startsWith("pl") ? "pl" : "en");
  await act(async () => {
    root.render(<CategoriesView api={api} accounts={accounts} locale={locale}
      revision={options.revision ?? 0} onAccessLoss={onAccessLoss} initialRule={options.initialRule}
      canCreateRules={options.canCreateRules ?? true} />);
    await Promise.resolve();
  });
  await settle();
  return onAccessLoss;
}
function section(label: string): HTMLElement {
  const found = host.querySelector<HTMLElement>(`section[aria-label="${label}"]`);
  if (found === null) throw new Error(`section ${label} missing`);
  return found;
}
function button(text: string, scope: ParentNode = host): HTMLButtonElement {
  const found = [...scope.querySelectorAll("button")].find((item) => item.textContent === text);
  if (found === undefined) throw new Error(`button ${text} missing`);
  return found;
}
function categoryRow(name: string, scope: ParentNode = section("Categories")): HTMLButtonElement {
  const found = [...scope.querySelectorAll<HTMLButtonElement>("button.budget-category-row")]
    .find((item) => item.textContent.includes(name));
  if (found === undefined) throw new Error(`category row ${name} missing`);
  return found;
}
async function click(element: HTMLElement): Promise<void> {
  await act(async () => { element.click(); await Promise.resolve(); });
  await settle();
}
async function type(input: HTMLInputElement | null | undefined, value: string): Promise<void> {
  await act(async () => {
    if (input === null || input === undefined) throw new Error("input missing");
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    await Promise.resolve();
  });
}
async function choose(select: HTMLSelectElement | null | undefined, value: string): Promise<void> {
  await act(async () => {
    if (select === null || select === undefined) throw new Error("select missing");
    select.value = value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
    await Promise.resolve();
  });
}
function field(scope: ParentNode, label: string): HTMLInputElement | HTMLSelectElement | null {
  return [...scope.querySelectorAll("label")].find((item) => item.textContent.startsWith(label))?.querySelector("input, select") ?? null;
}

function uncategorisedSummary(): HTMLElement {
  const summary = [...host.querySelectorAll("summary")].find((item) => item.textContent === "Uncategorised");
  if (summary === undefined) throw new Error("Uncategorised disclosure missing");
  return summary;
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

describe("categories", () => {
  it("lists categories with swatches without repeated row actions and adds a trimmed new name", async () => {
    const api = fakeApi();
    await show(api);
    const panel = section("Categories");
    expect(panel.textContent).toContain("Synthetic Food");
    expect(panel.textContent).toContain("Synthetic Old (archived)");
    const rows = [...panel.querySelectorAll<HTMLButtonElement>("li button.budget-category-row")];
    expect(rows).toHaveLength(2);
    expect(rows.every((row) => row.type === "button")).toBe(true);
    expect([...panel.querySelectorAll("li button")].map((item) => item.textContent)).not.toContain("Rename");
    expect([...panel.querySelectorAll("li button")].map((item) => item.textContent)).not.toContain("Archive");
    expect([...panel.querySelectorAll("li button")].map((item) => item.textContent)).not.toContain("Restore");
    const add = [...panel.querySelectorAll("form")].at(-1);
    const name = add?.querySelector("input");
    expect(button("Add category", panel).disabled).toBe(true);
    await type(name, "  Synthetic New  ");
    await act(async () => { add?.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.createCategory).toHaveBeenCalledWith({ name: "Synthetic New", parent_id: null });
    expect(api.categories).toHaveBeenCalledTimes(2);
    expect(name?.value).toBe("");
  });

  it("opens the editor from a row with keyboard support, renames, archives, and restores inside it", async () => {
    const api = fakeApi();
    await show(api);
    const panel = section("Categories");
    await click(categoryRow("Synthetic Food", panel));
    const form = panel.querySelector("li form");
    const nameInput = form?.querySelector<HTMLInputElement>('input[name="category_name"]');
    expect(document.activeElement).toBe(nameInput);
    await act(async () => {
      form?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await Promise.resolve();
    });
    expect(panel.querySelector("li form")).toBeNull();
    expect(document.activeElement).toBe(categoryRow("Synthetic Food", panel));

    await click(categoryRow("Synthetic Food", panel));
    const renameForm = panel.querySelector("li form");
    await type(renameForm?.querySelector('input[name="category_name"]'), "Synthetic Groceries");
    await act(async () => { (renameForm as HTMLFormElement | null)?.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.updateCategory).toHaveBeenCalledWith({ category_id: "cat-food", name: "Synthetic Groceries", archived: false, expected_version: 1, parent_id: null });
    expect(panel.querySelector("li form")).toBeNull();

    await click(categoryRow("Synthetic Food", panel));
    await click(button("Archive", panel.querySelector("li form") as HTMLElement));
    expect(api.updateCategory).toHaveBeenCalledWith({ category_id: "cat-food", name: "Synthetic Food", archived: true, expected_version: 1, parent_id: null });
    expect(panel.querySelector("li form")).toBeNull();

    await click(categoryRow("Synthetic Old", panel));
    await click(button("Restore", panel.querySelector("li form") as HTMLElement));
    expect(api.updateCategory).toHaveBeenLastCalledWith({ category_id: "cat-old", name: "Synthetic Old", archived: false, expected_version: 3, parent_id: null });
    expect(panel.querySelector("li form")).toBeNull();

    // Switching directly from one open row to another moves focus to the newly opened editor.
    await click(categoryRow("Synthetic Food", panel));
    await click(categoryRow("Synthetic Old", panel));
    const switchedForm = panel.querySelector("li form");
    expect(document.activeElement).toBe(switchedForm?.querySelector('input[name="category_name"]'));
    expect((switchedForm?.querySelector('input[name="category_name"]') as HTMLInputElement | null)?.value).toBe("Synthetic Old");
  });

  it("sets a root hue with a live preview and clears it back to automatic", async () => {
    const api = fakeApi();
    await show(api);
    const panel = section("Categories");
    await click(categoryRow("Synthetic Food", panel));
    const editor = panel.querySelector("li form");
    const hue = field(editor as HTMLElement, "Colour hue") as HTMLInputElement;
    expect(hue.type).toBe("range");
    await type(hue, "123");
    expect(hue.value).toBe("123");
    expect(editor?.textContent).toContain("123°");
    await act(async () => { (editor as HTMLFormElement).requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.updateCategory).toHaveBeenCalledWith({
      category_id: "cat-food", name: "Synthetic Food", archived: false, expected_version: 1, parent_id: null, color_hue: 123,
    });

    await click(categoryRow("Synthetic Food", panel));
    const clearing = panel.querySelector("li form");
    await click(button("Automatic colour", clearing as HTMLElement));
    expect(button("Automatic colour", clearing as HTMLElement).disabled).toBe(true);
    await act(async () => { (clearing as HTMLFormElement).requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.updateCategory).toHaveBeenLastCalledWith({
      category_id: "cat-food", name: "Synthetic Food", archived: false, expected_version: 1, parent_id: null, color_hue: null,
    });
  });

  it("hides spread colours under More disclosure, explains its impact, and reloads on request", async () => {
    const api = fakeApi();
    await show(api);
    const panel = section("Categories");
    const details = panel.querySelector("details");
    expect(details).not.toBeNull();
    expect(details?.open).toBe(false);
    expect(details?.querySelector("summary")?.textContent).toBe("More");
    await click(details?.querySelector("summary") as HTMLElement);
    expect(details?.open).toBe(true);
    expect(details?.textContent).toContain(t("budget.rules.spreadColorsHint"));
    expect(details?.textContent).toContain("Synthetic Food");
    expect(details?.textContent).not.toContain("Synthetic Old");
    const spread = button("Spread colours evenly", details as ParentNode);
    expect(spread.disabled).toBe(false);
    await click(spread);
    expect(api.spreadCategoryColors).toHaveBeenCalledTimes(1);
    expect(api.categories).toHaveBeenCalledTimes(2);
  });

  it("reloads after a conflict and refuses an empty rename", async () => {
    const api = fakeApi();
    await show(api);
    const panel = section("Categories");
    await click(categoryRow("Synthetic Food", panel));
    api.updateCategory.mockImplementationOnce(() => fail(409, "budget_analytics_conflict"));
    await click(button("Archive", panel.querySelector("li form") as HTMLElement));
    expect(host.textContent).toContain("changed elsewhere");
    expect(api.categories).toHaveBeenCalledTimes(2);
    await type(panel.querySelector("li form input"), "   ");
    expect(button("Save", panel).disabled).toBe(true);
    await click(button("Cancel", panel));
    expect(panel.querySelector("li form")).toBeNull();
    expect(document.activeElement).toBe(categoryRow("Synthetic Food", panel));
  });

  it("indents a subcategory, keeps hue top-level only, and enforces archived-parent protections", async () => {
    const transport = { id: "cat-transport", name: "Synthetic Transport", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null };
    const fuel = { id: "cat-fuel", name: "Synthetic Fuel", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: "cat-transport" };
    const archived = { id: "cat-old", name: "Synthetic Old", archived: true, version: 3, created_at: 1, updated_at: 2, parent_id: null };
    const api = fakeApi();
    api.categories.mockImplementation(() => ok({ categories: [fuel, transport, archived] }));
    await show(api);
    const panel = section("Categories");
    const items = [...panel.querySelectorAll("ul.budget-category-list > li")];
    const oldRow = items[0];
    const parent = items[1];
    const child = items[2];
    if (oldRow === undefined || parent === undefined || child === undefined) throw new Error("category rows missing");
    expect(items.map((item) => item.getAttribute("data-depth"))).toEqual(["0", "0", "1"]);
    expect(parent.textContent).toContain("Synthetic Transport");
    const expectedColors = buildCategoryColors([fuel, transport, archived]);
    const parentSwatch = parent.querySelector<HTMLElement>(".budget-cat-swatch");
    const childSwatch = child.querySelector<HTMLElement>(".budget-cat-swatch");
    expect(parentSwatch?.style.backgroundColor).toBeTruthy();
    expect(childSwatch?.style.backgroundColor).toBeTruthy();
    expect(parentSwatch?.style.backgroundColor).not.toBe(childSwatch?.style.backgroundColor);
    expect(expectedColors.get("cat-fuel").oklch.l).toBeGreaterThan(expectedColors.get("cat-transport").oklch.l);

    await click(categoryRow("Synthetic Transport", panel));
    const parentEditor = panel.querySelector("li form") as HTMLElement;
    expect(button("Archive", parentEditor).disabled).toBe(true);
    expect(button("Archive", parentEditor).title).toBe(t("budget.rules.archiveBlocked"));
    expect(parentEditor.textContent).toContain(t("budget.rules.archiveBlocked"));
    expect(field(parentEditor, "Colour hue")).not.toBeNull();
    await click(button("Cancel", parentEditor));

    const add = [...panel.querySelectorAll("form")].at(-1);
    if (add === undefined) throw new Error("form missing");
    const addParentSelect = field(add, "Parent category") as HTMLSelectElement;
    expect([...addParentSelect.options].map((option) => option.value)).toEqual(["", "cat-fuel", "cat-transport"]);
    await choose(addParentSelect, "cat-transport");
    await type(add.querySelector("input"), "Synthetic Wash");
    await act(async () => { add.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.createCategory).toHaveBeenCalledWith({ name: "Synthetic Wash", parent_id: "cat-transport" });

    await click(categoryRow("Synthetic Fuel", panel));
    const editor = section("Categories").querySelector("li form");
    if (!(editor instanceof HTMLFormElement)) throw new Error("editor missing");
    expect(button("Archive", editor).disabled).toBe(false);
    expect(field(editor, "Colour hue")).toBeNull();
    const editParentSelect = field(editor, "Parent category") as HTMLSelectElement;
    expect([...editParentSelect.options].map((option) => option.value)).toEqual(["", "cat-transport"]);
    await choose(editParentSelect, "");
    expect(field(editor, "Colour hue")).not.toBeNull();
    await act(async () => { editor.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.updateCategory).toHaveBeenCalledWith({
      category_id: "cat-fuel", name: "Synthetic Fuel", archived: false, expected_version: 1, parent_id: null,
    });
  });

  it("labels the parent field, disclosure, and spread hint in Polish", async () => {
    await show(fakeApi(), { locale: "pl" });
    const panel = section("Kategorie");
    expect(panel.textContent).toContain("Kategoria nadrzędna");
    expect(panel.textContent).toContain("Najwyższy poziom");
    expect(panel.querySelector("details summary")?.textContent).toBe("Więcej");
    expect(panel.textContent).toContain("Rozłóż kolory równomiernie");
    expect(panel.textContent).toContain(t("budget.rules.spreadColorsHint"));
    expect(t("budget.rules.archiveBlocked")).toBe("Najpierw przenieś jej podkategorie. Zarchiwizowane też trzeba przenieść.");
  });

  it("preserves create parent across a pending reload, blocks submit during loading or error, and recovers when parent stays valid", async () => {
    const transport = { id: "cat-transport", name: "Synthetic Transport", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null };
    const food = { id: "cat-food", name: "Synthetic Food", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null };
    const api = fakeApi();
    api.categories.mockImplementation(() => ok({ categories: [transport, food] }));
    await show(api);

    const panel = section("Categories");
    const add = [...panel.querySelectorAll("form")].at(-1) as HTMLFormElement;
    await choose(field(add, "Parent category") as HTMLSelectElement, "cat-transport");
    await type(add.querySelector('input[name="category_name"]'), "Synthetic Wash");

    let resolveReload: (value: BudgetResult<{ categories: AnalyticsCategory[] }>) => void = () => undefined;
    api.categories.mockImplementationOnce(() => new Promise((resolve) => { resolveReload = resolve; }));
    await act(async () => {
      root.render(<CategoriesView api={api} accounts={accounts} locale="en" revision={1} onAccessLoss={() => false} />);
      await Promise.resolve();
    });

    const pendingSelect = field(add, "Parent category") as HTMLSelectElement;
    expect(pendingSelect.value).toBe("cat-transport");
    expect(pendingSelect.selectedOptions[0]?.textContent).toBe("Synthetic Transport");
    expect(pendingSelect.disabled).toBe(true);
    expect(button("Add category", add).disabled).toBe(true);
    await act(async () => { add.requestSubmit(); await Promise.resolve(); });
    expect(api.createCategory).not.toHaveBeenCalled();

    await act(async () => { resolveReload({ ok: true, data: { categories: [transport, food] } }); await Promise.resolve(); });
    await settle();
    expect((field(add, "Parent category") as HTMLSelectElement).value).toBe("cat-transport");
    expect(button("Add category", add).disabled).toBe(false);
    await act(async () => { add.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.createCategory).toHaveBeenCalledWith({ name: "Synthetic Wash", parent_id: "cat-transport" });

    // Failed category load also blocks submitting even at top level.
    api.categories.mockImplementationOnce(() => fail(500, "budget_internal_error"));
    await show(api, { revision: 2 });
    await type(add.querySelector('input[name="category_name"]'), "Synthetic Blocked");
    expect(button("Add category", add).disabled).toBe(true);
    await act(async () => { add.requestSubmit(); await Promise.resolve(); });
    expect(api.createCategory).toHaveBeenCalledTimes(1);
  });

  it("blocks create submit if the chosen parent is archived during reload until an explicit new choice is made", async () => {
    const transport = { id: "cat-transport", name: "Synthetic Transport", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null };
    const food = { id: "cat-food", name: "Synthetic Food", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null };
    const api = fakeApi();
    api.categories.mockImplementation(() => ok({ categories: [transport, food] }));
    await show(api);

    const panel = section("Categories");
    const add = [...panel.querySelectorAll("form")].at(-1) as HTMLFormElement;
    await choose(field(add, "Parent category") as HTMLSelectElement, "cat-transport");
    await type(add.querySelector('input[name="category_name"]'), "Synthetic Wash");

    let resolveReload: (value: BudgetResult<{ categories: AnalyticsCategory[] }>) => void = () => undefined;
    api.categories.mockImplementationOnce(() => new Promise((resolve) => { resolveReload = resolve; }));
    await act(async () => {
      root.render(<CategoriesView api={api} accounts={accounts} locale="en" revision={1} onAccessLoss={() => false} />);
      await Promise.resolve();
    });
    expect(button("Add category", add).disabled).toBe(true);

    await act(async () => {
      resolveReload({ ok: true, data: { categories: [{ ...transport, archived: true, version: 2 }, food] } });
      await Promise.resolve();
    });
    await settle();

    const parentSelect = field(add, "Parent category") as HTMLSelectElement;
    expect(parentSelect.value).toBe("cat-transport");
    expect(parentSelect.selectedOptions[0]?.textContent).toBe("Synthetic Transport (archived)");
    expect(parentSelect.selectedOptions[0]?.disabled).toBe(true);
    expect(panel.textContent).toContain("Parent category (archived): This changed elsewhere; the latest state was loaded.");
    expect(button("Add category", add).disabled).toBe(true);
    await act(async () => { add.requestSubmit(); await Promise.resolve(); });
    expect(api.createCategory).not.toHaveBeenCalled();

    // Choosing Top level explicitly clears the stale block and allows submit.
    await choose(parentSelect, "");
    expect(panel.textContent).not.toContain("Parent category (archived):");
    expect(button("Add category", add).disabled).toBe(false);
    await act(async () => { add.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.createCategory).toHaveBeenCalledWith({ name: "Synthetic Wash", parent_id: null });
  });

  it("blocks edit submit when the chosen parent becomes archived or disappears until the owner chooses a valid parent or root", async () => {
    const transport = { id: "cat-transport", name: "Synthetic Transport", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null };
    const fuel = { id: "cat-fuel", name: "Synthetic Fuel", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: "cat-transport" };
    const food = { id: "cat-food", name: "Synthetic Food", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null };
    const api = fakeApi();
    api.categories.mockImplementation(() => ok({ categories: [transport, fuel, food] }));
    await show(api);

    const panel = section("Categories");
    await click(categoryRow("Synthetic Fuel", panel));

    let resolveReload: (value: BudgetResult<{ categories: AnalyticsCategory[] }>) => void = () => undefined;
    api.categories.mockImplementationOnce(() => new Promise((resolve) => { resolveReload = resolve; }));
    await act(async () => {
      root.render(<CategoriesView api={api} accounts={accounts} locale="en" revision={1} onAccessLoss={() => false} />);
      await Promise.resolve();
    });
    await act(async () => {
      resolveReload({ ok: true, data: { categories: [{ ...transport, archived: true, version: 2 }, fuel, food] } });
      await Promise.resolve();
    });
    await settle();

    const editor = panel.querySelector("li form") as HTMLFormElement;
    const editParentSelect = field(editor, "Parent category") as HTMLSelectElement;
    expect(editParentSelect.value).toBe("cat-transport");
    expect(editParentSelect.selectedOptions[0]?.textContent).toBe("Synthetic Transport (archived)");
    expect(field(editor, "Colour hue")).toBeNull();
    expect(editor.textContent).toContain("Parent category (archived): This changed elsewhere; the latest state was loaded.");
    expect(button("Save", editor).disabled).toBe(true);
    await act(async () => { editor.requestSubmit(); await Promise.resolve(); });
    expect(api.updateCategory).not.toHaveBeenCalled();

    // Choosing a valid active parent clears the error and submits with that parent.
    await choose(editParentSelect, "cat-food");
    expect(button("Save", editor).disabled).toBe(false);
    await act(async () => { editor.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.updateCategory).toHaveBeenCalledWith({
      category_id: "cat-fuel", name: "Synthetic Fuel", archived: false, expected_version: 1, parent_id: "cat-food",
    });

    // If a chosen parent disappears entirely on reload, the remembered name stays visible and submit is blocked until Top level is chosen.
    api.categories.mockImplementation(() => ok({ categories: [transport, fuel, food] }));
    await show(api, { revision: 2 });
    await click(categoryRow("Synthetic Food", panel));
    const foodEditor = panel.querySelector("li form") as HTMLFormElement;
    await choose(field(foodEditor, "Parent category") as HTMLSelectElement, "cat-transport");
    api.categories.mockImplementation(() => ok({ categories: [food] }));
    await show(api, { revision: 3 });

    const reopenedFoodEditor = panel.querySelector("li form") as HTMLFormElement;
    const missingParentSelect = field(reopenedFoodEditor, "Parent category") as HTMLSelectElement;
    expect(missingParentSelect.value).toBe("cat-transport");
    expect(missingParentSelect.selectedOptions[0]?.textContent).toBe("Synthetic Transport");
    expect(reopenedFoodEditor.textContent).toContain("Parent category: This changed elsewhere; the latest state was loaded.");
    expect(button("Save", reopenedFoodEditor).disabled).toBe(true);
    await act(async () => { reopenedFoodEditor.requestSubmit(); await Promise.resolve(); });
    expect(api.updateCategory).toHaveBeenCalledTimes(1);

    await choose(missingParentSelect, "");
    expect(field(reopenedFoodEditor, "Colour hue")).not.toBeNull();
    expect(button("Save", reopenedFoodEditor).disabled).toBe(false);
    await act(async () => { reopenedFoodEditor.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.updateCategory).toHaveBeenLastCalledWith({
      category_id: "cat-food", name: "Synthetic Food", archived: false, expected_version: 1, parent_id: null,
    });
  });
});

describe("rules", () => {
  it("shows a Polish note when an account rule key is missing or rotated", async () => {
    const api = fakeApi();
    api.rules.mockImplementation(() => ok({ rules: [
      { ...rule, id: "plain", field: "description", operator: "contains", value: "Synthetic Shop", enabled: true },
      { ...rule, id: "missing", field: "counterparty_account", operator: "equals", value: "PL** … 1234", enabled: true,
        inactive_reason: "rule_key_unavailable" },
      { ...rule, id: "rotated", field: "counterparty_account", operator: "equals", value: "PL** … 5678", enabled: true,
        inactive_reason: "rule_key_rotated" },
    ] }));
    await show(api, { locale: "pl" });
    const panel = section("Reguły");
    expect(panel.textContent).toContain("Nieaktywna: brak klucza");
    expect(panel.textContent).toContain("Nieaktywna: zmieniony klucz – utwórz regułę ponownie");
    expect(panel.textContent.match(/Nieaktywna/g)).toHaveLength(2);
    await loadLocale("en");
    expect(t("budget.rules.inactiveKeyMissing")).toBe("Inactive: missing key");
    expect(t("budget.rules.inactiveKeyRotated")).toBe("Inactive: key changed – create the rule again");
  });

  it("describes each rule and says manual choices win", async () => {
    await show(fakeApi());
    const panel = section("Rules");
    expect(panel.textContent).toContain("Your own choice on an entry always wins");
    expect(panel.querySelector("li")?.textContent).toContain("counterparty contains “Synthetic Grocer”→Synthetic FoodExpensePriority 50disabled");
    const badge = panel.querySelector<HTMLElement>(".budget-cat-badge");
    expect(badge?.textContent).toBe("Synthetic Food");
    const rgb = (value: string) => {
      const m = /^rgb\(\s*(\d+),\s*(\d+),\s*(\d+)\s*\)$/i.exec(value.trim());
      if (m !== null) return `#${[m[1], m[2], m[3]].map((n) => Number(n).toString(16).padStart(2, "0")).join("")}`;
      return parseHexColor(value)?.hex ?? value;
    };
    expect(contrastRatio(rgb(badge?.style.backgroundColor ?? ""), rgb(badge?.style.color ?? ""))).toBeGreaterThanOrEqual(4.5);
  });

  it("offers equals only for a manually typed counterparty account", async () => {
    const api = fakeApi();
    await show(api);
    await click(button("New rule"));
    const form = section("Rules").querySelector("form");
    if (form === null) throw new Error("editor missing");
    await choose(field(form, "When") as HTMLSelectElement, "counterparty_account");
    const operator = form.querySelector<HTMLSelectElement>('select[name="operator"]');
    expect(operator?.disabled).toBe(true);
    expect([...operator?.options ?? []].map((option) => option.value)).toEqual(["equals"]);
    const syntheticIban = ` pl ${"0 ".repeat(22)}1234 `;
    await type(form.querySelector('input[name="value"]'), syntheticIban);
    await choose(field(form, "Category") as HTMLSelectElement, "cat-food");
    await act(async () => { form.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.previewRule).toHaveBeenCalledWith({
      rule_id: null, expected_version: 0, field: "counterparty_account", operator: "equals", value: syntheticIban.trim(),
      category_id: "cat-food", kind: "auto", priority: 100, enabled: true,
    });
  });

  it("keeps an opaque account key until the masked value is edited", async () => {
    const api = fakeApi();
    const key = "b".repeat(64);
    const initialRule: RuleCandidate = {
      rule_id: null, expected_version: 0, field: "counterparty_account", operator: "equals", value: "PL** … 1234",
      counterparty_account_key: key, category_id: "cat-food", kind: "auto", priority: 100, enabled: true,
    };
    await show(api, { initialRule });
    const form = section("Rules").querySelector("form");
    if (form === null) throw new Error("editor missing");
    await act(async () => { form.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.previewRule).toHaveBeenCalledWith(initialRule);
    const replacement = `PL${"0".repeat(22)}5678`;
    await type(form.querySelector('input[name="value"]'), replacement);
    await act(async () => { form.requestSubmit(); await Promise.resolve(); });
    await settle();
    const edited = api.previewRule.mock.calls[1]?.[0];
    expect(edited?.value).toBe(replacement);
    expect(edited).not.toHaveProperty("counterparty_account_key");
  });

  it("saves only a fresh preview and drops it when the rule changes", async () => {
    const api = fakeApi();
    await show(api);
    await click(button("New rule"));
    const form = section("Rules").querySelector("form");
    if (form === null) throw new Error("editor missing");
    expect(button("Preview", form).disabled).toBe(true);
    await type(field(form, "text") as HTMLInputElement, " Synthetic Shop ");
    expect(host.textContent).toContain("Choose a category or a type");
    await choose(field(form, "Category") as HTMLSelectElement, "cat-food");
    await act(async () => { form.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.previewRule).toHaveBeenCalledWith({ rule_id: null, expected_version: 0, field: "description", operator: "contains",
      value: "Synthetic Shop", category_id: "cat-food", kind: "auto", priority: 100, enabled: true });
    const region = host.querySelector('[role="region"]');
    expect(region?.textContent).toContain("apply to 23 entries");
    expect([...region?.querySelectorAll("li") ?? []].map((item) => item.textContent)).toEqual([
      "Synthetic Current ••0001 · entry synthetic-ref-1", "Account · entry synthetic-ref-2"]);
    await choose(field(form, "Type") as HTMLSelectElement, "expense");
    expect(host.querySelector('[role="region"]')).toBeNull();
    await act(async () => { form.requestSubmit(); await Promise.resolve(); });
    await settle();
    await click(button("Save rule"));
    expect(api.saveRule).toHaveBeenCalledWith("preview-1");
    expect(api.rules).toHaveBeenCalledTimes(2);
    expect(section("Rules").querySelector("form")).toBeNull();
  });

  it("edits an existing rule against its version and redoes an expired preview", async () => {
    const api = fakeApi();
    await show(api);
    await click(button("Edit"));
    const form = section("Rules").querySelector("form");
    if (form === null) throw new Error("editor missing");
    expect((field(form, "text") as HTMLInputElement).value).toBe("Synthetic Grocer");
    await act(async () => { form.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.previewRule).toHaveBeenCalledWith(expect.objectContaining({ rule_id: "rule-1", expected_version: 2, enabled: false }));
    api.saveRule.mockImplementationOnce(() => fail(409, "budget_analytics_preview_expired"));
    await click(button("Save rule"));
    expect(host.textContent).toContain("preview the rule again");
    expect(host.querySelector('[role="region"]')).toBeNull();
    api.previewRule.mockImplementationOnce(() => fail(409, "budget_analytics_conflict"));
    await act(async () => { form.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(host.textContent).toContain("changed elsewhere");
    expect(api.rules).toHaveBeenCalledTimes(2);
  });

  it("shows empty and failed lists plainly and passes answers to the access barrier", async () => {
    const api = fakeApi();
    api.rules.mockImplementation(() => ok({ rules: [] }));
    api.categories.mockImplementation(() => fail(500, "budget_internal_error"));
    await show(api);
    expect(section("Rules").textContent).toContain("No rules yet.");
    expect(section("Categories").textContent).toContain("Could not be loaded.");
    const okApi = fakeApi();
    okApi.updateCategory.mockImplementationOnce(() => fail(403, "budget_forbidden"));
    const onSaveAccessLoss = await show(okApi, { lost: true });
    await click(categoryRow("Synthetic Food"));
    await click(button("Archive", section("Categories").querySelector("li form") as HTMLElement));
    expect(onSaveAccessLoss).toHaveBeenCalledWith({ ok: false, status: 403, error: "budget_forbidden" });
    api.rules.mockImplementation(() => fail(401, "budget_http_401"));
    const onAccessLoss = await show(api, { revision: 1, lost: true });
    expect(onAccessLoss).toHaveBeenCalledWith({ ok: false, status: 401, error: "budget_http_401" });
  });

  it("lets a rule on an archived category only be turned off until another category is chosen", async () => {
    const api = fakeApi();
    api.rules.mockImplementation(() => ok({ rules: [{ ...rule, category_id: "cat-old", enabled: true }] }));
    await show(api);
    await click(button("Edit"));
    const form = section("Rules").querySelector("form");
    if (form === null) throw new Error("editor missing");
    expect((field(form, "Category") as HTMLSelectElement).selectedOptions[0]?.textContent).toBe("Synthetic Old (archived)");
    expect(form.querySelector('[role="alert"]')?.textContent).toContain("can only be turned off");
    expect(button("Preview", form).disabled).toBe(true);
    // Turning the rule off keeps its archived category and may be previewed and saved.
    const enabled = [...form.querySelectorAll("label")].find((item) => item.textContent.includes("Enabled"))?.querySelector("input");
    await act(async () => { enabled?.click(); await Promise.resolve(); });
    expect(button("Preview", form).disabled).toBe(false);
    expect(form.querySelector('[role="alert"]')).toBeNull();
    await act(async () => { form.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.previewRule).toHaveBeenLastCalledWith(expect.objectContaining({ category_id: "cat-old", enabled: false }));
    // Turning it back on needs an active category.
    await act(async () => { enabled?.click(); await Promise.resolve(); });
    expect(button("Preview", form).disabled).toBe(true);
    await choose(field(form, "Category") as HTMLSelectElement, "cat-food");
    expect(form.querySelector('[role="alert"]')).toBeNull();
    expect(button("Preview", form).disabled).toBe(false);
    expect([...(field(form, "Category") as HTMLSelectElement).options].map((option) => option.value)).toEqual(["", "cat-food"]);
  });

  it("locks the rule form while a preview is asked for and drops an answer that arrives after a reload", async () => {
    let late: (value: BudgetResult<{ preview: RulePreview }>) => void = () => undefined;
    const api = fakeApi();
    await show(api);
    await click(button("Edit"));
    const form = section("Rules").querySelector("form");
    if (form === null) throw new Error("editor missing");
    api.previewRule.mockImplementationOnce(() => new Promise((resolve) => { late = resolve; }));
    await act(async () => { form.requestSubmit(); await Promise.resolve(); });
    await settle();
    // While the preview is pending the rule cannot be edited, so the answer always matches the form.
    expect((field(form, "text") as HTMLInputElement).disabled).toBe(true);
    expect((field(form, "Category") as HTMLSelectElement).disabled).toBe(true);
    expect(button("Cancel", form).disabled).toBe(true);
    await show(api, { revision: 1 });
    await act(async () => { late({ ok: true, data: { preview } }); await Promise.resolve(); });
    await settle();
    expect(host.querySelector('[role="region"]')).toBeNull();
    expect(button("Preview").disabled).toBe(false);
    expect((field(section("Rules"), "text") as HTMLInputElement).disabled).toBe(false);
  });

  it("releases a category save that was pending when the view reloaded", async () => {
    let late: (value: BudgetResult<{ category: typeof category }>) => void = () => undefined;
    const api = fakeApi();
    await show(api);
    api.createCategory.mockImplementationOnce(() => new Promise((resolve) => { late = resolve; }));
    const add = [...section("Categories").querySelectorAll("form")].at(-1);
    await type(add?.querySelector("input"), "Synthetic Pending");
    await act(async () => { add?.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(categoryRow("Synthetic Food").disabled).toBe(true);
    await show(api, { revision: 1 });
    await act(async () => { late({ ok: true, data: { category } }); await Promise.resolve(); });
    await settle();
    expect(categoryRow("Synthetic Food").disabled).toBe(false);
    expect(button("Add category", section("Categories")).disabled).toBe(false);
    expect(api.categories).toHaveBeenCalledTimes(2);
  });

  it("drops a save that finishes after the view reloaded", async () => {
    let late: (value: BudgetResult<{ rule: RuleSaved }>) => void = () => undefined;
    const api = fakeApi();
    await show(api);
    await click(button("Edit"));
    const form = section("Rules").querySelector("form");
    await act(async () => { form?.requestSubmit(); await Promise.resolve(); });
    await settle();
    api.saveRule.mockImplementationOnce(() => new Promise((resolve) => { late = resolve; }));
    await click(button("Save rule"));
    await show(api, { revision: 1 });
    await act(async () => { late({ ok: true, data: { rule: saved } }); await Promise.resolve(); });
    await settle();
    expect(api.rules).toHaveBeenCalledTimes(2);
    // The reload discarded the preview the save belonged to; the form is usable again and nothing was reloaded twice.
    expect(host.querySelector('[role="region"]')).toBeNull();
    expect(button("Preview").disabled).toBe(false);
  });

  it("aborts pending reads and discards another actor's late categories and rules", async () => {
    const tags = { alice: "A".repeat(43), bob: "B".repeat(43) };
    let actor: "alice" | "bob" = "alice";
    const pending = new Map<string, { resolve: (response: Response) => void; signal: AbortSignal }>();
    const fetchMock = vi.fn((input: unknown, init?: RequestInit) => {
      const path = (input as URL).pathname;
      if (path.endsWith("/api/me/capabilities")) {
        return Promise.resolve(new Response(JSON.stringify({
          user: actor, actor_tag: tags[actor], installation_permissions: [], own_budget: {
            permissions: ["budget.view"], can_view: true, can_use_receipts: true, can_manage_devices: true,
          }, delegated_receipts: null, household_available: false,
        }), { status: 200 }));
      }
      if (actor === "bob") {
        return new Promise<Response>((resolve) => {
          pending.set(path, { resolve, signal: init?.signal as AbortSignal });
        });
      }
      if (path.endsWith("/categories")) return Promise.resolve(new Response(JSON.stringify({ categories: categoryList }), { status: 200 }));
      if (path.endsWith("/rules")) return Promise.resolve(new Response(JSON.stringify({ rules: [rule] }), { status: 200 }));
      throw new Error(`unexpected request ${path}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const api = createBudgetApi("alice");
    expect((await api.capabilities()).ok).toBe(true);
    const onAccessLoss = vi.fn((result: { ok: boolean }) => !result.ok);
    const render = async (revision: number) => {
      await act(async () => {
        root.render(<CategoriesView api={api} accounts={accounts} revision={revision} onAccessLoss={onAccessLoss} />);
        await Promise.resolve();
      });
    };
    await render(0);
    await settle();
    expect(host.textContent).toContain("Synthetic Food");
    expect(host.textContent).toContain("Synthetic Grocer");

    actor = "bob";
    await render(1);
    await settle();
    expect(pending.size).toBe(2);
    expect(await api.capabilities()).toEqual({ ok: false, status: 409, error: "budget_actor_changed" });
    for (const [path, request] of pending) {
      const body = path.endsWith("/categories")
        ? { categories: [{ ...category, id: "cat-bob", name: "Bob Private Category" }] }
        : { rules: [{ ...rule, id: "rule-bob", value: "Bob Private Rule" }] };
      request.resolve(new Response(JSON.stringify(body), { status: 200 }));
    }
    await settle();
    expect([...pending.values()].every(({ signal }) => signal.aborted)).toBe(true);
    expect(host.textContent).not.toContain("Bob Private");
    expect(host.textContent).not.toContain("Synthetic Food");
    const calls = fetchMock.mock.calls.length;
    expect(await api.rules()).toEqual({ ok: false, status: 409, error: "budget_actor_changed" });
    expect(fetchMock).toHaveBeenCalledTimes(calls);
  });
});

describe("uncategorised transactions in categories and rules", () => {
  it("keeps the disclosure collapsed and fetches the groups only after expanding it", async () => {
    const api = withUncategorised([merchant("Synthetic Shop", ["2", "3"])]);
    await show(api);

    const summary = uncategorisedSummary();
    const disclosure = summary.closest("details");
    expect(disclosure?.open).toBe(false);
    expect(host.querySelector('section[aria-label="Uncategorised"]')).toBeNull();
    expect(api.uncategorised).not.toHaveBeenCalled();

    await click(summary);
    expect(disclosure?.open).toBe(true);
    expect(api.uncategorised).toHaveBeenCalledExactlyOnceWith();
    expect(section("Uncategorised").textContent).toContain("Synthetic Shop");

    await click(summary);
    expect(disclosure?.open).toBe(false);
    expect(api.uncategorised).toHaveBeenCalledExactlyOnceWith();

    await show(api, { revision: 1 });
    expect(disclosure?.open).toBe(false);
    expect(api.uncategorised).toHaveBeenCalledExactlyOnceWith();
    await click(summary);
    expect(disclosure?.open).toBe(true);
    expect(api.uncategorised).toHaveBeenCalledTimes(2);
  });

  it("shows uncategorised groups by count then total with suggestion sources and folded-away singles", async () => {
    const frequent = merchant("Synthetic Frequent", ["1", "2", "3"], "receipt");
    frequent.amounts.push({ amount: "0.25", currency: "EUR" });
    const smaller = merchant("Synthetic Smaller", ["0.1", "0.2"], "rule");
    const larger = merchant("Synthetic Larger", ["30.1", "20.1"], "history");
    const api = withUncategorised([smaller, merchant("Synthetic Single", ["100"]), larger, frequent]);

    await show(api);
    await click(uncategorisedSummary());

    expect(api.uncategorised).toHaveBeenCalledExactlyOnceWith();
    const panel = section("Uncategorised");
    expect(panel.textContent).toContain("Last 12 months");
    const repeated = [...panel.querySelectorAll(":scope > ul > li")];
    expect(repeated.map((row) => row.querySelector(".budget-entry-text > strong")?.textContent)).toEqual([
      "Synthetic Frequent", "Synthetic Larger", "Synthetic Smaller",
    ]);
    expect(repeated[0]?.textContent).toContain("Entries: 3");
    expect(repeated[0]?.textContent).toContain("6.00 PLN");
    expect(repeated[0]?.textContent).not.toContain("EUR");
    expect(repeated[0]?.textContent).toContain("Suggested category Synthetic Food");
    expect(repeated[0]?.querySelector("small")?.textContent).toBe("Linked receipt");
    expect(repeated[1]?.querySelector("small")?.textContent).toBe("Transaction history");
    expect(repeated[2]?.querySelector("small")?.textContent).toBe("Similar rule");
    expect(repeated[2]?.textContent).toContain("0.30 PLN");
    const others = panel.querySelector("details");
    expect(others?.open).toBe(false);
    expect(others?.querySelector("summary")?.textContent).toBe("Other (2)");
    expect(others?.textContent).toContain("0.25 EUR");
    expect(api.previewRules).not.toHaveBeenCalled();
    expect(api.saveRules).not.toHaveBeenCalled();
  });

  it("keeps currency groups independent and shows generic debits without a rule action", async () => {
    const eur = merchant("Synthetic Shop", ["2", "3"], "receipt");
    eur.amounts = eur.amounts.map((item) => ({ ...item, currency: "EUR" }));
    const pln = merchant("Synthetic Shop", ["4", "5"], "receipt");
    const other = merchant("", ["7"]);
    const api = withUncategorised([eur, pln, other]);

    await show(api);
    await click(uncategorisedSummary());
    const panel = section("Uncategorised");
    const rows = [...panel.querySelectorAll(":scope > ul > li")];
    expect(rows.map((row) => row.querySelector(".budget-uncategorised-amount")?.textContent)).toEqual([
      "5.00 EUR", "9.00 PLN", "7.00 PLN",
    ]);
    const [eurRow, plnRow, otherRow] = rows;
    if (eurRow === undefined || plnRow === undefined || otherRow === undefined) throw new Error("Group rows missing");
    expect(otherRow.querySelector(".budget-entry-text strong")?.textContent).toBe("Other");
    expect(otherRow.textContent).toContain("No category suggested");
    expect(otherRow.querySelector("button")).toBeNull();

    await click(button("Create rule", plnRow));
    expect(eurRow.querySelector("form")).toBeNull();
    expect(plnRow.querySelector<HTMLTextAreaElement>("textarea")?.value).toBe("synthetic shop");
    await click(button("Preview", plnRow));
    expect(api.previewRules).toHaveBeenCalledExactlyOnceWith([expect.objectContaining({ value: "synthetic shop" })]);
  });

  it("prefills a suggested rule and applies it only after preview and explicit save", async () => {
    const api = withUncategorised([merchant("Synthetic Shop", ["2", "3"], "receipt")]);
    await show(api);
    await click(uncategorisedSummary());
    const panel = section("Uncategorised");

    await click(button("Create rule", panel));

    expect(panel.querySelector<HTMLSelectElement>('select[name="field"]')?.value).toBe("counterparty_name");
    expect(panel.querySelector<HTMLTextAreaElement>('textarea[name="value"]')?.value).toBe("synthetic shop");
    expect(panel.querySelector<HTMLSelectElement>('select[name="category_id"]')?.value).toBe("cat-food");
    expect(api.previewRules).not.toHaveBeenCalled();
    await click(button("Preview", panel));

    expect(api.previewRules).toHaveBeenCalledExactlyOnceWith([{
      rule_id: null, expected_version: 0, field: "counterparty_name", operator: "equals", value: "synthetic shop",
      category_id: "cat-food", kind: "auto", priority: 10000, enabled: true,
    }]);
    const preview = panel.querySelector('[role="region"][aria-label="Preview"]');
    expect(preview?.textContent).toContain("This rule would apply to 8 entries");
    expect(api.saveRules).not.toHaveBeenCalled();

    await click(button("Change the rule", panel));
    await click(button("Cancel", panel));
    expect(panel.querySelector('[role="region"][aria-label="Preview"]')).toBeNull();
    expect(api.saveRules).not.toHaveBeenCalled();

    await click(button("Create rule", panel));
    await click(button("Preview", panel));
    await click(button("Save rule", panel));

    expect(api.saveRules).toHaveBeenCalledExactlyOnceWith("preview-1");
    expect(api.uncategorised).toHaveBeenCalledTimes(2);
    expect(api.rules).toHaveBeenCalledTimes(2);
    expect(api.categories).toHaveBeenCalledTimes(2);
  });

  it("opens description groups with the folded text and invalidates a preview when the draft changes", async () => {
    const description = "synthetic description\nsynthetic second line";
    const group = { ...merchant("", ["2", "3"], "history"), counterparty_key: description };
    const api = withUncategorised([group]);
    api.categories.mockImplementation(() => ok({ categories: [
      ...categoryList,
      { id: "cat-transport", name: "Synthetic Transport", archived: false, version: 1, created_at: 1, updated_at: 1, parent_id: null },
    ] }));
    await show(api);
    await click(uncategorisedSummary());
    const panel = section("Uncategorised");
    expect(panel.querySelector(".budget-entry-text > strong")?.textContent).toBe(description);

    await click(button("Create rule", panel));

    expect(panel.querySelector<HTMLSelectElement>('select[name="field"]')?.value).toBe("description");
    expect(panel.querySelector<HTMLTextAreaElement>('textarea[name="value"]')?.value).toBe(description);
    expect(button("Preview", panel).disabled).toBe(true);
    expect(panel.textContent).toContain("without line breaks or control characters");
    expect(api.previewRules).not.toHaveBeenCalled();

    await editNeedle(panel, "synthetic description");
    await choose(panel.querySelector<HTMLSelectElement>('select[name="operator"]'), "contains");
    await click(button("Preview", panel));
    expect(api.previewRules).toHaveBeenNthCalledWith(1, [expect.objectContaining({
      field: "description", operator: "contains", value: "synthetic description", category_id: "cat-food",
    })]);

    await choose(panel.querySelector<HTMLSelectElement>('select[name="field"]'), "mcc");
    expect(panel.querySelector('[role="region"][aria-label="Preview"]')).toBeNull();
    await editNeedle(panel, "5411");
    await choose(panel.querySelector<HTMLSelectElement>('select[name="category_id"]'), "cat-transport");
    expect(api.saveRules).not.toHaveBeenCalled();

    await click(button("Preview", panel));
    expect(api.previewRules).toHaveBeenNthCalledWith(2, [expect.objectContaining({
      field: "mcc", operator: "contains", value: "5411", category_id: "cat-transport",
    })]);
    expect(panel.querySelector('[role="region"][aria-label="Preview"]')?.textContent).toContain("This rule would apply to 8 entries");
    expect(api.saveRules).not.toHaveBeenCalled();
    await click(button("Save rule", panel));
    expect(api.saveRules).toHaveBeenCalledExactlyOnceWith("preview-1");
  });

  it("lets an owner choose a category for a single without evidence and keeps the other singles open after save", async () => {
    const api = withUncategorised([merchant("Synthetic Single", ["1"]), merchant("Synthetic Another", ["2"], "history")]);
    await show(api);
    await click(uncategorisedSummary());
    const panel = section("Uncategorised");
    const others = panel.querySelector("details");
    if (others === null) throw new Error("Other groups missing");
    await act(async () => {
      others.open = true;
      others.dispatchEvent(new Event("toggle"));
      await Promise.resolve();
    });
    const single = panel.querySelector<HTMLButtonElement>('button[aria-label="Create rule · Synthetic Single"]');
    if (single === null) throw new Error("Single transaction rule button missing");
    await click(single);
    expect(panel.textContent).toContain("No category suggested");
    expect(api.previewRules).not.toHaveBeenCalled();

    await choose(panel.querySelector<HTMLSelectElement>('select[name="category_id"]'), "cat-food");
    await click(button("Preview", panel));
    expect(api.previewRules).toHaveBeenCalledTimes(1);
    expect(api.saveRules).not.toHaveBeenCalled();
    await click(button("Save rule", panel));
    expect(section("Uncategorised").querySelector("details")?.open).toBe(true);
  });

  it("shows suggestions without rule controls when the owner has view access only", async () => {
    const api = withUncategorised([merchant("Synthetic Shop", ["2", "3"], "receipt")]);
    await show(api, { canCreateRules: false });
    await click(uncategorisedSummary());
    expect(section("Uncategorised").textContent).toContain("Linked receipt");
    expect(section("Uncategorised").querySelector("button")).toBeNull();
    expect(api.previewRules).not.toHaveBeenCalled();
    expect(api.saveRules).not.toHaveBeenCalled();
  });
});
