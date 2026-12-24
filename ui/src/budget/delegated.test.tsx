// @vitest-environment-options {"url":"https://hestia.example"}
// Delegated full budget access: a household member reads the owner's Budget (#413) and, with budget.edit, edits it
// (#432). Every request goes through the real budget API client into a fetch spy, so the test sees exactly which
// routes the page calls. Synthetic data only.
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadLocale } from "../i18n";
import { budgetAccess } from "./access";
import { DELEGATED_BUDGET_CONTRACT_VERSION, createBudgetApi } from "./api";
import type { AuthorizationCapabilities } from "./api";
import { Budget } from "./budget";
import { account, connection } from "./fixtures";
import { annotationOf, categoryList, entriesOf, entry, forecastOf, inboxOf, incomeSuggestionOf, monthResultOf, monthlyBudgetChartsOf,
  monthlyBudgetOf, mortgageReminder, mortgageSchedule, mortgagesOf, overviewOf, pair, quarantineOf, recurringOf, spendingLimit,
  spendingLimitStatus, spendingLimitsOf, transfersOf } from "./analytics/fixtures";

const MEMBER = "member-synthetic";
const OWNER = "owner-synthetic";
const TAG = "M".repeat(43);
const MATCHING = ["budget.receipts.add", "budget.receipts.edit", "budget.receipts.match", "budget.receipts.view", "budget.view"];
const NO_MATCH = ["budget.receipts.add", "budget.receipts.edit", "budget.receipts.view", "budget.view"];
const OWNER_PERMISSIONS = ["budget.edit", ...MATCHING];

function delegateCapabilities(permissions: string[] = MATCHING, householdAvailable = false): AuthorizationCapabilities {
  return {
    user: MEMBER, actor_tag: TAG, installation_permissions: ["calendar.view"], own_budget: null,
    delegated_receipts: { permissions: permissions.filter((item) => item.startsWith("budget.receipts.")), can_use: true },
    household_available: householdAvailable,
    delegated_budget: { permissions, can_view: true, can_use_receipts: true },
  };
}

/** A 0.95.0 server's answer for a delegate who also holds budget.edit (#432). */
function editorCapabilities(): AuthorizationCapabilities {
  return { ...delegateCapabilities(), delegated_budget: {
    permissions: ["budget.edit", ...MATCHING], can_view: true, can_use_receipts: true, can_edit: true } };
}

function ownerCapabilities(): AuthorizationCapabilities {
  return {
    user: OWNER, actor_tag: "O".repeat(43), installation_permissions: [],
    own_budget: { permissions: OWNER_PERMISSIONS, can_view: true, can_use_receipts: true, can_manage_devices: true },
    delegated_receipts: null, household_available: false,
  };
}

/** Routes that only the ledger owner may call (web._ROUTE_REQUIREMENTS owner-only, payslips, household, devices). */
const OWNER_ONLY = [
  /\/api\/budget\/jobs$/, /\/api\/budget\/limits$/, /\/api\/budget\/consent\//, /\/api\/budget\/analytics\/inbox/,
  /\/api\/budget\/receipts\/gmail-/, /\/api\/budget\/payslips\//, /\/api\/budget\/household\//,
  /\/api\/budget\/receipts\/device-token\//, /\/api\/budget\/refresh$/, /\/api\/budget\/account-/,
  /\/api\/budget\/connection-state$/, /\/api\/budget\/background-selection$/,
];
/** POST routes that only read; every other budget POST is a write. */
const READ_POSTS = new Set([
  "/api/budget/receipts/list", "/api/budget/receipts/search", "/api/budget/analytics/transactions-by-keys",
  "/api/budget/receipts/transaction-search", "/api/budget/receipts/bulk-preview", "/api/budget/receipts/group/candidates",
]);

interface Harness {
  calls: { method: string; path: string; url: string; headers: Headers }[];
  capabilities: AuthorizationCapabilities;
  override: Map<string, (url: URL) => Response>;
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

function install(capabilities: AuthorizationCapabilities): Harness {
  const harness: Harness = { calls: [], capabilities, override: new Map() };
  vi.stubGlobal("fetch", vi.fn((input: URL, init: RequestInit = {}) => {
    const url = new URL(input);
    const path = url.pathname;
    const method = init.method ?? "GET";
    harness.calls.push({ method, path, url: url.href, headers: new Headers(init.headers) });
    const period = url.searchParams.get("period") ?? "2026-11";
    const special = harness.override.get(path);
    if (special !== undefined) return Promise.resolve(special(url));
    const routes: Record<string, () => unknown> = {
      "/api/me/capabilities": () => harness.capabilities,
      "/api/auth/features": () => ({ auth_contract: 2, features: [], qr_origin: null }),
      "/api/budget/connections": () => ({ connections: [connection], capabilities: {
        stored_reads: true, analytics: true, receipt_transaction_search: true, account_controls: harness.capabilities.own_budget !== null,
        background_selection: harness.capabilities.own_budget !== null, consent: false,
        refresh: harness.capabilities.own_budget !== null, background_polling: false } }),
      "/api/budget/accounts": () => ({ accounts: [account({ display: { product: "Synthetic Current", currency: "PLN",
        masked_suffix: "0001", source: "offline_import", observed_at: 1, imported_at: 2 } })] }),
      "/api/budget/jobs": () => ({ jobs: [] }),
      "/api/budget/limits": () => ({ limits: [] }),
      "/api/budget/analytics/overview": () => overviewOf(period),
      "/api/budget/analytics/transactions": () => entriesOf(period, [entry("e1")]),
      "/api/budget/analytics/transfers": () => transfersOf(period, [pair()]),
      "/api/budget/analytics/categories": () => ({ categories: categoryList }),
      "/api/budget/analytics/rules": () => ({ rules: [{ id: "rule-1", field: "description", operator: "contains",
        value: "synthetic", category_id: "cat-food", kind: "auto", priority: 1, enabled: true, version: 1,
        created_at: 1, updated_at: 1 }] }),
      "/api/budget/analytics/uncategorised": () => ({ groups: [] }),
      "/api/budget/analytics/recurring": () => recurringOf([]),
      "/api/budget/analytics/quarantine": () => quarantineOf([]),
      "/api/budget/analytics/spending-limits": () => spendingLimitsOf(period, [spendingLimit()],
        [spendingLimitStatus({ period })]),
      "/api/budget/analytics/mortgages": () => mortgagesOf([mortgageSchedule()], [mortgageReminder()]),
      "/api/budget/analytics/mortgage-reference-candidates": () => ({ candidates: [] }),
      "/api/budget/analytics/forecast": () => forecastOf(),
      "/api/budget/analytics/monthly-budget": () => monthlyBudgetOf(),
      "/api/budget/analytics/monthly-budget/charts": () => monthlyBudgetChartsOf({ month_result: monthResultOf(),
        income_suggestions: [incomeSuggestionOf()] }),
      "/api/budget/analytics/money": () => ({ evaluated_at: 1, evaluation_date: `${period}-01`, period, income_window: null,
        accounts: [], totals: [] }),
      "/api/budget/analytics/inbox": () => inboxOf(),
      "/api/budget/analytics/money-flow": () => ({ evaluated_at: 1, period, start: `${period}-01`, end: `${period}-28`,
        cutoff: `${period}-28`, transfer_scan_limited: false, accounts: [], holders: [] }),
      "/api/budget/receipts/list": () => ({ receipts: [], next_cursor: null }),
      "/api/budget/receipts/device-token/list": () => [],
    };
    const route = routes[path];
    return Promise.resolve(route === undefined ? new Response(null, { status: 404 }) : json(route()));
  }));
  return harness;
}

let host: HTMLElement;
let root: Root;

beforeEach(async () => {
  await loadLocale("en");
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  Element.prototype.scrollIntoView = vi.fn();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => { root.unmount(); await Promise.resolve(); });
  host.remove();
  vi.unstubAllGlobals();
});

async function settle(ms = 0): Promise<void> {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });
}
async function render(principal: string): Promise<void> {
  const api = createBudgetApi(principal);
  await act(async () => {
    root.render(<Budget active api={api} principal={principal} pollMs={5} />);
    await Promise.resolve();
  });
  for (let index = 0; index < 5; index += 1) await settle();
}
function buttons(): HTMLButtonElement[] { return [...host.querySelectorAll("button")]; }
function findButton(text: string): HTMLButtonElement | undefined {
  return buttons().find((item) => item.textContent === text);
}
function button(text: string): HTMLButtonElement {
  const found = findButton(text) ?? buttons().find((item) => item.textContent.includes(text));
  if (found === undefined) throw new Error(`button ${text} missing`);
  return found;
}
async function click(element: HTMLElement): Promise<void> {
  await act(async () => { element.click(); await Promise.resolve(); });
  for (let index = 0; index < 3; index += 1) await settle();
}
/** The names of the pages under "More". */
async function morePages(): Promise<(string | null)[]> {
  const toggle = host.querySelector<HTMLButtonElement>(".budget-nav-more-toggle");
  if (toggle === null) throw new Error("more navigation toggle missing");
  if (toggle.getAttribute("aria-expanded") !== "true") await click(toggle);
  return [...host.querySelectorAll(".budget-nav-more button")].map((item) => item.textContent);
}
async function openView(text: string): Promise<void> {
  const direct = findButton(text);
  if (direct !== undefined && direct.closest(".budget-nav-more") === null && direct.closest(".budget-nav-bar") !== null) {
    await click(direct);
    return;
  }
  const toggle = host.querySelector<HTMLButtonElement>(".budget-nav-more-toggle");
  if (toggle === null) throw new Error("more navigation toggle missing");
  if (toggle.getAttribute("aria-expanded") !== "true") await click(toggle);
  const item = [...host.querySelectorAll<HTMLButtonElement>(".budget-nav-more button")]
    .find((candidate) => candidate.textContent === text);
  if (item === undefined) throw new Error(`view ${text} missing`);
  await click(item);
}

const EVERY_VIEW = ["Month", "Accounts", "Year", "Spending limits", "Recurring", "Mortgages", "Forecast", "Quarantine",
  "Categories and rules", "Receipts and documents", "Monthly budget"];

/** Text of every edit affordance the owner sees across the views (each one is a budget.edit or owner-only write). */
const BOOKKEEPING_CONTROLS = ["New limit", "New schedule", "New rule", "Add category", "Spread colours evenly",
  "Confirm transfer", "Mark paid", "Unmark", "Mark as settled", "Leave as it is"];
const OWNER_CONTROLS = ["Pause", "Refresh from bank", "Download limits", "Devices (Vesta)"];
const EDIT_CONTROLS = [...BOOKKEEPING_CONTROLS, ...OWNER_CONTROLS];

async function visitEveryView(seen: Set<string>, views: readonly string[] = EVERY_VIEW): Promise<void> {
  const record = () => { for (const item of buttons()) seen.add(item.textContent); };
  record();
  for (const view of views) {
    await openView(view);
    record();
    if (view === "Mortgages") {
      for (const summary of host.querySelectorAll("details")) summary.open = true;
      await settle();
      record();
    }
  }
}

describe("delegated budget capability", () => {
  it("is resolved by one helper: owner, read-only delegate, or nothing", () => {
    expect(budgetAccess(ownerCapabilities())).toMatchObject({ mode: "owner", canEdit: true, ownerPanels: true });
    expect(budgetAccess(delegateCapabilities())).toEqual({
      mode: "delegate", canEdit: false, ownerPanels: false, canUseReceipts: true, permissions: MATCHING,
      canManageDevices: false,
    });
    // Editing needs both the negotiated can_edit and the permission: an older server reports neither.
    expect(budgetAccess(delegateCapabilities([...MATCHING, "budget.edit"]))?.canEdit).toBe(false);
    expect(budgetAccess(editorCapabilities())).toMatchObject({ mode: "delegate", canEdit: true, ownerPanels: false,
      canManageDevices: false });
    const withoutGrant = editorCapabilities();
    if (withoutGrant.delegated_budget) withoutGrant.delegated_budget.permissions = MATCHING;
    expect(budgetAccess(withoutGrant)?.canEdit).toBe(false);
    const refused = editorCapabilities();
    if (refused.delegated_budget) refused.delegated_budget.can_edit = false;
    expect(budgetAccess(refused)?.canEdit).toBe(false);
    expect(budgetAccess({ ...delegateCapabilities(), delegated_budget: { permissions: NO_MATCH, can_view: false,
      can_use_receipts: true } })).toBeNull();
    expect(budgetAccess(null)).toBeNull();
  });

  it("keeps today's gate for a server that omits delegated_budget", () => {
    const old = { ...delegateCapabilities() } as Partial<AuthorizationCapabilities>;
    delete old.delegated_budget;
    expect(budgetAccess(old as AuthorizationCapabilities)).toBeNull();
    const oldOwner = ownerCapabilities();
    expect(budgetAccess(oldOwner)).toEqual(budgetAccess({ ...oldOwner, delegated_budget: null }));
  });

  it("sends the delegated contract version with every capabilities read", async () => {
    const harness = install(delegateCapabilities());
    await render(MEMBER);
    const reads = harness.calls.filter((call) => call.path === "/api/me/capabilities");
    expect(reads.length).toBeGreaterThan(0);
    for (const read of reads) {
      expect(read.headers.get("X-Hestia-Contract-Version")).toBe(DELEGATED_BUDGET_CONTRACT_VERSION);
    }
    expect(DELEGATED_BUDGET_CONTRACT_VERSION).toBe("0.95.0");
  });

  it("falls back to the read-only delegation on a server older than 0.95.0", async () => {
    const versions: (string | null)[] = [];
    vi.stubGlobal("fetch", (_url: URL, init: RequestInit = {}) => {
      const version = new Headers(init.headers).get("X-Hestia-Contract-Version");
      versions.push(version);
      const { delegated_budget: delegated, ...unversioned } = delegateCapabilities();
      return Promise.resolve(json(version === "0.87.0" ? { ...unversioned, delegated_budget: delegated } : unversioned));
    });
    const result = await createBudgetApi(MEMBER).capabilities();
    expect(versions).toEqual(["0.95.0", "0.87.0"]);
    expect(result.ok && budgetAccess(result.data)).toMatchObject({ mode: "delegate", canEdit: false });
  });
});

describe("delegate with budget.edit", () => {
  it("offers every bookkeeping control, sends the write, and still has no owner panels", async () => {
    const harness = install(editorCapabilities());
    await render(MEMBER);
    expect(host.querySelector(".budget-shared-indicator")?.textContent).toBe("Viewing a shared budget (editing allowed)");
    const seen = new Set<string>();
    await visitEveryView(seen);
    for (const control of BOOKKEEPING_CONTROLS) expect(seen, control).toContain(control);
    for (const control of [...OWNER_CONTROLS, "Inbox"]) expect(seen, control).not.toContain(control);
    await openView("Mortgages");
    await click(button("Unmark"));
    expect(harness.calls.filter((call) => call.method === "POST").map((call) => call.path))
      .toContain("/api/budget/analytics/mortgage-payment-set");
    expect(harness.calls.filter((call) => OWNER_ONLY.some((pattern) => pattern.test(call.path)))).toEqual([]);
    await openView("Month");
    expect(host.querySelector("button.budget-entry-category")).not.toBeNull();
  });

  it("answers the question about an income with the contract that knows the month", async () => {
    const harness = install(editorCapabilities());
    harness.override.set("/api/budget/analytics/annotation", () => json({ annotation: annotationOf() }));
    await render(MEMBER);
    await click(button("Leave as it is"));
    expect(harness.calls.filter((call) => call.path === "/api/budget/analytics/annotation")
      .map((call) => [call.method, call.headers.get("X-Hestia-Contract-Version")])).toEqual([["POST", "0.116.0"]]);
    expect(host.textContent).toContain("Budget month: November 2026");
  });

  it("turns read-only when the re-read after a refusal no longer grants edit", async () => {
    const harness = install(editorCapabilities());
    await render(MEMBER);
    harness.capabilities = delegateCapabilities();
    await click(button("Reload"));
    expect(host.textContent).toContain("Viewing a shared budget (read-only)");
    await openView("Month");
    expect(host.querySelector("button.budget-entry-category")).toBeNull();
  });
});

describe("delegate Budget view", () => {
  it("shows the owner's full Budget read-only and never calls an owner-only or write route", async () => {
    const harness = install(delegateCapabilities());
    await render(MEMBER);
    expect(host.textContent).toContain("Viewing a shared budget (read-only)");
    const seen = new Set<string>();
    await visitEveryView(seen);
    expect(host.textContent).not.toContain("could not be loaded");
    // The views were really read.
    const paths = new Set(harness.calls.map((call) => call.path));
    for (const read of ["/api/budget/connections", "/api/budget/accounts", "/api/budget/analytics/monthly-budget/charts",
      "/api/budget/analytics/money",
      "/api/budget/analytics/transactions", "/api/budget/analytics/transfers", "/api/budget/analytics/spending-limits",
      "/api/budget/analytics/mortgages", "/api/budget/analytics/rules", "/api/budget/analytics/forecast",
      "/api/budget/receipts/list"]) {
      expect(paths, read).toContain(read);
    }
    const forbidden = harness.calls.filter((call) => OWNER_ONLY.some((pattern) => pattern.test(call.path)));
    expect(forbidden).toEqual([]);
    const writes = harness.calls.filter((call) => call.method !== "GET" && call.path.startsWith("/api/budget/")
      && !READ_POSTS.has(call.path));
    expect(writes).toEqual([]);
    for (const control of EDIT_CONTROLS) expect(seen, control).not.toContain(control);
    expect(seen).not.toContain("Inbox");
    expect(await morePages()).toContain("Forecast");
    expect(await morePages()).not.toContain("Money flow");
    expect(host.querySelector('select[name="account_kind"], input[name="selected"], input[name="background_enabled"]'))
      .toBeNull();
  });

  it("has no category, pairing or rule controls on the month's entries", async () => {
    install(delegateCapabilities());
    await render(MEMBER);
    await openView("Month");
    expect(host.textContent).toContain("Synthetic shop e1");
    expect(host.querySelector("button.budget-entry-category")).toBeNull();
    expect(host.querySelector("span.budget-entry-category")).not.toBeNull();
    await click(button("Synthetic shop e1"));
    expect(findButton("Pair as own transfer")).toBeUndefined();
    expect(findButton("Create rule from recipient account")).toBeUndefined();
    expect(host.querySelector('select[name="category_id"]')).toBeNull();
  });

  it("shows the read-only indicator without naming the owner", async () => {
    const harness = install(delegateCapabilities());
    await render(MEMBER);
    const indicator = host.querySelector(".budget-shared-indicator");
    expect(indicator?.textContent).toBe("Viewing a shared budget (read-only)");
    expect(indicator?.getAttribute("role")).toBe("note");
    expect(host.textContent).not.toContain(OWNER);
    expect(host.textContent).not.toContain("Your private household finances.");
    expect(JSON.stringify(harness.capabilities)).not.toContain(OWNER);
  });

  it("opens the full Budget, not a household summary, when household access is also available", async () => {
    install(delegateCapabilities(MATCHING, true));
    await render(MEMBER);
    expect(host.querySelector(".budget-nav")).not.toBeNull();
    expect(findButton("Monthly budget")?.getAttribute("aria-pressed")).toBe("true");
  });

  it("offers receipt matching only with budget.receipts.match", async () => {
    const matching = install(delegateCapabilities(MATCHING));
    await render(MEMBER);
    await openView("Receipts and documents");
    expect(findButton("Confirm certain matches")).toBeDefined();
    expect(matching.calls.some((call) => call.path === "/api/budget/receipts/gmail-status")).toBe(false);

    await act(async () => { root.unmount(); await Promise.resolve(); });
    root = createRoot(host);
    const viewOnly = install(delegateCapabilities(NO_MATCH));
    await render(MEMBER);
    await openView("Receipts and documents");
    expect(host.textContent).toContain("Receipts and documents");
    expect(findButton("Confirm certain matches")).toBeUndefined();
    expect(viewOnly.calls.filter((call) => /bulk-preview|transaction-search|group\/(candidates|link|unlink)|attach-evidence/
      .test(call.path))).toEqual([]);
  });

  it("re-reads capabilities on an unexpected 403 instead of dropping the shared Budget", async () => {
    const harness = install(delegateCapabilities());
    let refusals = 1;
    harness.override.set("/api/budget/analytics/monthly-budget/charts", () => {
      if (refusals > 0) {
        refusals -= 1;
        return json({ error: "budget_forbidden" }, 403);
      }
      return json(monthlyBudgetChartsOf());
    });
    await render(MEMBER);
    for (let index = 0; index < 5; index += 1) await settle();
    expect(harness.calls.filter((call) => call.path === "/api/me/capabilities").length).toBeGreaterThanOrEqual(2);
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(host.textContent).toContain("Viewing a shared budget (read-only)");
    expect(host.querySelector(".budget-nav")).not.toBeNull();
  });

  it("survives several reads refused at once while the bound ledger changes", async () => {
    const harness = install(delegateCapabilities());
    const refused = new Set(["/api/budget/connections", "/api/budget/accounts"]);
    for (const path of refused) {
      let once = true;
      const original = path === "/api/budget/connections"
        ? () => json({ connections: [connection], capabilities: { stored_reads: true, analytics: true,
          receipt_transaction_search: true, account_controls: false, background_selection: false, consent: false,
          refresh: false, background_polling: false } })
        : () => json({ accounts: [account()] });
      harness.override.set(path, () => {
        if (once) {
          once = false;
          return json({ error: "budget_forbidden" }, 403);
        }
        return original();
      });
    }
    await render(MEMBER);
    for (let index = 0; index < 5; index += 1) await settle();
    expect(harness.calls.filter((call) => call.path === "/api/me/capabilities").length).toBeGreaterThanOrEqual(2);
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(host.textContent).toContain("Synthetic Bank");
  });

  it("does not loop when the refusal persists, and still clears the page when access is really gone", async () => {
    const harness = install(delegateCapabilities());
    harness.override.set("/api/budget/analytics/monthly-budget/charts", () => json({ error: "budget_forbidden" }, 403));
    await render(MEMBER);
    for (let index = 0; index < 5; index += 1) await settle();
    const reads = harness.calls.filter((call) => call.path === "/api/me/capabilities").length;
    for (let index = 0; index < 5; index += 1) await settle();
    expect(harness.calls.filter((call) => call.path === "/api/me/capabilities").length).toBe(reads);
    expect(host.textContent).toContain("Viewing a shared budget (read-only)");

    harness.capabilities = { ...delegateCapabilities(), delegated_budget: null };
    await click(button("Reload"));
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Synthetic Bank");
  });
});

describe("delegate pagination conflicts", () => {
  it("leaves a stale analytics cursor (409) to the panel's own retry without re-reading capabilities", async () => {
    const harness = install(delegateCapabilities());
    let staleOnce = true;
    harness.override.set("/api/budget/analytics/transactions", (url) => {
      const period = url.searchParams.get("period") ?? "2026-11";
      if (url.searchParams.get("cursor") === null) return json(entriesOf(period, [entry("e1")], "cursor-2"));
      if (staleOnce) {
        staleOnce = false;
        return json({ error: "budget_analytics_stale_cursor" }, 409);
      }
      return json(entriesOf(period, [entry("e2")]));
    });
    await render(MEMBER);
    await openView("Month");
    for (let index = 0; index < 5; index += 1) await settle();
    const capabilityReads = (): number => harness.calls.filter((call) => call.path === "/api/me/capabilities").length;
    const before = capabilityReads();
    for (let index = 0; index < 5; index += 1) await settle();
    expect(staleOnce).toBe(false);
    // The panel restarted its walk from the first page and then completed it.
    const firstPages = harness.calls.filter((call) => call.path === "/api/budget/analytics/transactions"
      && !call.url.includes("cursor="));
    expect(firstPages.length).toBeGreaterThanOrEqual(2);
    expect(host.textContent).toContain("Synthetic shop e2");
    expect(capabilityReads()).toBe(before);
    expect(findButton("Month")?.getAttribute("aria-pressed")).toBe("true");
    expect(host.textContent).not.toContain("Only the budget's owner");
  });
});

describe("owner Budget view", () => {
  it("leaves the money flow when the person may only see a shared budget from now on", async () => {
    const harness = install(ownerCapabilities());
    await render(OWNER);
    await openView("Money flow");
    expect(host.textContent).toContain("No payments on current accounts in this month.");
    harness.capabilities = { ...editorCapabilities(), user: OWNER, actor_tag: ownerCapabilities().actor_tag };
    harness.calls.length = 0;
    await click(button("Reload"));
    expect(host.querySelector(".budget-shared-indicator")).not.toBeNull();
    expect(host.querySelector('section[aria-label="Money flow"]')).toBeNull();
    expect(harness.calls.map((call) => call.path)).not.toContain("/api/budget/analytics/money-flow");
  });

  it("still offers every control and owner panel", async () => {
    const harness = install(ownerCapabilities());
    await render(OWNER);
    expect(host.querySelector(".budget-shared-indicator")).toBeNull();
    expect(host.textContent).toContain("Your private household finances.");
    const seen = new Set<string>();
    await visitEveryView(seen);
    for (const control of EDIT_CONTROLS) expect(seen, control).toContain(control);
    expect(seen).toContain("Inbox");
    expect(await morePages()).toContain("Money flow");
    expect(harness.calls.some((call) => call.path === "/api/budget/jobs")).toBe(true);
    // The owner-only payslips probe does run for the owner (and never for a delegate, see OWNER_ONLY above).
    expect(harness.calls.some((call) => call.path.startsWith("/api/budget/payslips/"))).toBe(true);
  });

  it("keeps the owner panels but no edit controls for an owner without budget.edit", async () => {
    install({ ...ownerCapabilities(), own_budget: { permissions: ["budget.view"], can_view: true, can_use_receipts: false,
      can_manage_devices: true } });
    await render(OWNER);
    expect(host.querySelector(".budget-shared-indicator")).toBeNull();
    const seen = new Set<string>();
    await visitEveryView(seen, EVERY_VIEW.filter((view) => view !== "Receipts and documents"));
    for (const panel of ["Pause", "Refresh from bank", "Download limits", "Devices (Vesta)", "Inbox"]) {
      expect(seen, panel).toContain(panel);
    }
    for (const control of ["New rule", "Confirm transfer", "New limit", "New schedule", "Add category", "Mark paid"]) {
      expect(seen, control).not.toContain(control);
    }
    await openView("Month");
    expect(host.querySelector("button.budget-entry-category")).toBeNull();
  });
});
