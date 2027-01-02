// @vitest-environment-options {"url":"https://home.example"}
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadLocale } from "../i18n";
import type { BudgetApi, BudgetResult } from "./api";
import { Budget } from "./budget";
import type { ReceiptsApi } from "./receipts_api";
import type { ReceiptBulkPreviewRow } from "./receipts_model";
import { account, componentLimit, connection, sharedLimit } from "./fixtures";
import type { BudgetAccount, BudgetBalances, BudgetJob, BudgetTransaction, BudgetTransactions } from "./model";
import { annotationOf, entriesOf, entry, forecastCurrencyTotal, forecastItem, forecastOf, inboxConsentItem, inboxMarkSaved,
  inboxMortgageItem, inboxOf, inboxSpendingLimitItem, incomeSuggestionOf, monthlyBudgetChartsOf, monthlyBudgetOf, mortgageReminder,
  mortgageSchedule, mortgagesOf, overviewOf, quarantineOf, recurringHint, recurringOf, spendingLimit,
  spendingLimitsOf, spendingLimitStatus, transfersOf } from "./analytics/fixtures";
import type { AnalyticsMonthlyBudgetCharts } from "./analytics/model";

type Settle<T> = (value: BudgetResult<T>) => void;

function ok<T>(data: T): Promise<BudgetResult<T>> { return Promise.resolve({ ok: true, data }); }
function fail<T>(status: number, error: string): Promise<BudgetResult<T>> { return Promise.resolve({ ok: false, status, error }); }
function deferred<T>(): { promise: Promise<BudgetResult<T>>; settle: Settle<T> } {
  let settle: Settle<T> = () => undefined;
  const promise = new Promise<BudgetResult<T>>((resolve) => { settle = resolve; });
  return { promise, settle };
}

const capabilities = { stored_reads: true, account_controls: true, refresh: true, background_selection: true,
  background_polling: false, consent: false, analytics: false };
const display = { product: "Synthetic Current", currency: "PLN", masked_suffix: "0001", source: "offline_import",
  observed_at: 1, imported_at: 2 };

function job(changes: Partial<BudgetJob> = {}): BudgetJob {
  return { id: "job-1", connection_id: "bank", account_id: null, operation: null, source: "manual", status: "queued",
    error: null, next_attempt: null, created_at: 1, started_at: null, finished_at: null, ...changes };
}
function tx(reference: string, amount = "1.00"): BudgetTransaction {
  return { entry_reference: reference, amount, currency: "PLN", credit_debit_indicator: "DBIT", status: "BOOK",
    booking_date: "2026-11-20", value_date: null, transaction_date: null, remittance_information: [`Synthetic ${reference}`],
    source: "api", observed_at: 1, api_observed_at: 1 };
}
function page(rows: BudgetTransaction[], cursor: string | null = null, accountId = "local-a"): BudgetTransactions {
  return { account_id: accountId, transactions: rows, account_total: rows.length, uncertain_total: 0, next_cursor: cursor };
}

const authorization = {
  user: "owner", actor_tag: "A".repeat(43), installation_permissions: [],
  // A real owner holds every self budget grant (store_sql._LEGACY_SELF_BUDGET_GRANTS).
  own_budget: { permissions: ["budget.edit", "budget.receipts.add", "budget.receipts.edit", "budget.receipts.match",
    "budget.receipts.view", "budget.view"], can_view: true, can_use_receipts: true, can_manage_devices: true },
  delegated_receipts: null, household_available: false,
};

const balancesData = {
  account_id: "local-a", balances: [] as BudgetBalances["balances"], balances_total: 0, balances_truncated: false,
  freshness: account().components.balances, archived_imports: [] as BudgetBalances["archived_imports"], archived_has_more: false,
};

function fakeApi(accounts: BudgetAccount[] = [account({ display })]) {
  let locked = false;
  return {
    setAuthorizationLocked: vi.fn((value: boolean) => { locked = value; }),
    isAuthorizationLocked: vi.fn(() => locked),
    capabilities: vi.fn<BudgetApi["capabilities"]>(() => ok(authorization)),
    connections: vi.fn<BudgetApi["connections"]>(() => ok({ connections: [connection], capabilities })),
    accounts: vi.fn<BudgetApi["accounts"]>(() => ok({ accounts })),
    jobs: vi.fn<BudgetApi["jobs"]>(() => ok({ jobs: [] })),
    transactions: vi.fn<BudgetApi["transactions"]>(() => ok(page([]))),
    balances: vi.fn<BudgetApi["balances"]>(() => ok(balancesData)),
    limits: vi.fn<BudgetApi["limits"]>(() => ok({ limits: [] })),
    consentStatus: vi.fn<BudgetApi["consentStatus"]>(() => ok({ consents: [] })),
    consentPending: vi.fn<BudgetApi["consentPending"]>(() => ok({ pending: [] })),
    consentRenewalReminders: vi.fn<BudgetApi["consentRenewalReminders"]>(() => ok({
      evaluated_at: 1_800_000_000, lead_days: [14, 7, 3, 1], rule_version: 1, reminders: [],
    })),
    consentReconcile: vi.fn<BudgetApi["consentReconcile"]>(() => ok({
      evaluated_at: 1_800_000_000, retention_days: 90, rule_version: 1,
      summary: { consents_total: 0, flows_total: 0, needs_owner_review: 0, remote_close_eligible: 0, local_retire_eligible: 0 },
      consents: [], flows: [],
    })),
    consentStart: vi.fn<BudgetApi["consentStart"]>(),
    consentCancel: vi.fn<BudgetApi["consentCancel"]>(),
    setSelected: vi.fn<BudgetApi["setSelected"]>(),
    setKind: vi.fn<BudgetApi["setKind"]>(),
    setCreditLimit: vi.fn<BudgetApi["setCreditLimit"]>(),
    setHolder: vi.fn<BudgetApi["setHolder"]>(),
    setPaused: vi.fn<BudgetApi["setPaused"]>(),
    setBackground: vi.fn<BudgetApi["setBackground"]>(),
    refresh: vi.fn<BudgetApi["refresh"]>(),
    overview: vi.fn<BudgetApi["overview"]>((period) => ok(overviewOf(period))),
    analyticsTransactions: vi.fn<BudgetApi["analyticsTransactions"]>((period) => ok(entriesOf(period))),
    analyticsTransactionsByKeys: vi.fn<BudgetApi["analyticsTransactionsByKeys"]>(() => ok(entriesOf(""))),
    uncategorised: vi.fn<BudgetApi["uncategorised"]>(() => ok({ groups: [] })),
    categories: vi.fn<BudgetApi["categories"]>(() => ok({ categories: [] })),
    annotate: vi.fn<BudgetApi["annotate"]>(),
    transfers: vi.fn<BudgetApi["transfers"]>((period) => ok(transfersOf(period))),
    decideTransfer: vi.fn<BudgetApi["decideTransfer"]>(),
    createCategory: vi.fn<BudgetApi["createCategory"]>(),
    updateCategory: vi.fn<BudgetApi["updateCategory"]>(),
    spreadCategoryColors: vi.fn<BudgetApi["spreadCategoryColors"]>(),
    rules: vi.fn<BudgetApi["rules"]>(() => ok({ rules: [] })),
    previewRule: vi.fn<BudgetApi["previewRule"]>(),
    saveRule: vi.fn<BudgetApi["saveRule"]>(),
    previewRules: vi.fn<BudgetApi["previewRules"]>(),
    saveRules: vi.fn<BudgetApi["saveRules"]>(),
    recurring: vi.fn<BudgetApi["recurring"]>(() => ok(recurringOf([]))),
    quarantine: vi.fn<BudgetApi["quarantine"]>(() => ok(quarantineOf([]))),
    dismissQuarantineItem: vi.fn<BudgetApi["dismissQuarantineItem"]>(),
    dismissQuarantineBatch: vi.fn<BudgetApi["dismissQuarantineBatch"]>(),
    spendingLimits: vi.fn<BudgetApi["spendingLimits"]>((period) => ok(spendingLimitsOf(period))),
    saveSpendingLimit: vi.fn<BudgetApi["saveSpendingLimit"]>(),
    mortgages: vi.fn<BudgetApi["mortgages"]>(() => ok(mortgagesOf())),
    mortgageReferenceCandidates: vi.fn<BudgetApi["mortgageReferenceCandidates"]>(() => ok({ candidates: [] })),
    forecast: vi.fn<BudgetApi["forecast"]>(() => ok(forecastOf())),
    monthlyBudget: vi.fn<BudgetApi["monthlyBudget"]>(() => ok(monthlyBudgetOf())),
    moneyFlow: vi.fn<BudgetApi["moneyFlow"]>(() => ok({ evaluated_at: 1, period: "2026-11", start: "2026-11-01", end: "2026-11-30",
      cutoff: "2026-11-21", transfer_scan_limited: false, accounts: [], holders: [] })),
    money: vi.fn(() => ok({ evaluated_at: 1, evaluation_date: "2026-11-21", period: "2026-11", income_window: null,
      accounts: [], totals: [] })),
    monthlyBudgetCharts: vi.fn<BudgetApi["monthlyBudgetCharts"]>(() => ok(monthlyBudgetChartsOf())),
    settleMonth: vi.fn<BudgetApi["settleMonth"]>(),
    saveMortgage: vi.fn<BudgetApi["saveMortgage"]>(),
    setMortgagePayment: vi.fn<BudgetApi["setMortgagePayment"]>(),
    inbox: vi.fn<BudgetApi["inbox"]>(() => ok(inboxOf())),
    markInbox: vi.fn<BudgetApi["markInbox"]>(() => ok({ inbox: inboxMarkSaved() })),
    authFeatures: vi.fn<BudgetApi["authFeatures"]>(() => ok({ auth_contract: 2, features: [], qr_origin: null })),
    issueQrLoginCode: vi.fn<BudgetApi["issueQrLoginCode"]>(),
    receiptDevices: vi.fn<BudgetApi["receiptDevices"]>(() => ok([])),
    pairReceiptDevice: vi.fn<BudgetApi["pairReceiptDevice"]>(),
    cancelReceiptPairCode: vi.fn<BudgetApi["cancelReceiptPairCode"]>(),
    revokeReceiptDevice: vi.fn<BudgetApi["revokeReceiptDevice"]>(),
    receiptsList: vi.fn<BudgetApi["receiptsList"]>(() => ok({ receipts: [], next_cursor: null })),
    receiptsSearch: vi.fn<BudgetApi["receiptsSearch"]>(() => ok({ receipts: [], next_cursor: null })),
    receiptDetail: vi.fn<BudgetApi["receiptDetail"]>(),
    fetchReceiptLinkGroupDetail: vi.fn<BudgetApi["fetchReceiptLinkGroupDetail"]>(),
    receiptImage: vi.fn<BudgetApi["receiptImage"]>(),
    confirmReceipt: vi.fn<BudgetApi["confirmReceipt"]>(),
    deleteReceipt: vi.fn<BudgetApi["deleteReceipt"]>(),
  } satisfies BudgetApi;
}

let host: HTMLElement;
let root: Root;

beforeEach(async () => {
  await loadLocale("en");
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  // jsdom does not implement scrolling; the detail panel scrolls itself into view when opened.
  Element.prototype.scrollIntoView = vi.fn();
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

async function render(api: ReturnType<typeof fakeApi>, active = true, principal?: string | null): Promise<void> {
  await act(async () => {
    root.render(principal === undefined ? <Budget active={active} api={api} pollMs={5} />
      : <Budget active={active} api={api} pollMs={5} principal={principal} />);
    await Promise.resolve();
  });
  await settle();
}
async function settle(ms = 0): Promise<void> {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });
}
function button(text: string): HTMLButtonElement {
  const buttons = [...host.querySelectorAll("button")];
  const found = buttons.find((item) => item.textContent === text) ?? buttons.find((item) => item.textContent.includes(text));
  if (found === undefined) throw new Error(`button ${text} missing`);
  return found;
}
async function click(element: HTMLElement): Promise<void> {
  await act(async () => { element.click(); await Promise.resolve(); });
  await settle();
}
function moreToggle(): HTMLButtonElement {
  const toggle = host.querySelector<HTMLButtonElement>(".budget-nav-more-toggle");
  if (toggle === null) throw new Error("more navigation toggle missing");
  return toggle;
}
async function openSecondaryView(text: string): Promise<void> {
  if (moreToggle().getAttribute("aria-expanded") !== "true") {
    await click(moreToggle());
  }
  await click(button(text));
}

describe("budget view states", () => {
  it.each([
    [404, "budget_disabled", "not enabled"],
    [403, "budget_http_403", "Only the budget's owner"],
    [401, "budget_http_401", "Only the budget's owner"],
    [500, "budget_internal_error", "could not be loaded"],
  ])("shows a plain message for %s without stale data", async (status, error, message) => {
    const api = fakeApi();
    await render(api);
    expect(host.textContent).toContain("Synthetic Current ••0001");
    api.connections.mockImplementation(() => fail(status, error));
    await click(button("Reload"));
    expect(host.textContent).toContain(message);
    expect(host.textContent).not.toContain("Synthetic Current");
  });

  it("says once that receipt links may be out of date, only while their check keeps failing", async () => {
    const api = fakeApi();
    const answer = (state: { receipt_link_check_failing?: boolean }) => api.connections.mockImplementation(() =>
      ok({ connections: [connection, { ...connection, id: "second" }], capabilities, ...state }));
    const warnings = () => [...host.querySelectorAll(".budget-warn")].map((item) => item.textContent);
    answer({});
    await render(api);
    expect(warnings()).toEqual([]);
    for (const healthy of [{ receipt_link_check_failing: false }, {}]) {
      answer({ receipt_link_check_failing: true });
      await click(button("Reload"));
      expect(warnings()).toEqual([
        "Hestia couldn’t check the links between receipts and payments. Some of them may be out of date."]);
      answer(healthy);
      await click(button("Reload"));
      expect(warnings()).toEqual([]);
    }
  });

  it("keeps the rest of the budget when a view can't be drawn, and tries again after a reload", async () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...capabilities, analytics: true } }));
    const charts = monthlyBudgetChartsOf();
    const broken = { ...charts, budget: { ...charts.budget, coverage: undefined } } as unknown as AnalyticsMonthlyBudgetCharts;
    api.monthlyBudgetCharts.mockImplementation(() => ok(broken));
    await render(api);
    await settle();
    const notice = () => host.querySelector('[role="alert"]')?.textContent;
    expect(notice()).toBe("The budget could not be loaded. Try again.");
    expect(host.querySelector('[aria-label="Monthly summary"]')).toBeNull();

    await click(button("Month"));
    expect(notice()).toBeUndefined();
    expect(api.overview).toHaveBeenCalled();
    await click(button("Monthly budget"));
    await settle();
    expect(notice()).toBe("The budget could not be loaded. Try again.");

    api.monthlyBudgetCharts.mockImplementation(() => ok(monthlyBudgetChartsOf()));
    await click(button("Reload"));
    await settle();
    expect(notice()).toBeUndefined();
    expect(host.querySelector('[aria-label="Monthly summary"]')).not.toBeNull();
    expect(logged).toHaveBeenCalled();
    logged.mockRestore();
  });

  it("shows the current month after an older month that can't be drawn", async () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...capabilities, analytics: true } }));
    api.monthlyBudgetCharts.mockImplementation((period) => {
      const charts = monthlyBudgetChartsOf({ period: period ?? "2026-11" });
      const broken = { ...charts, budget: { ...charts.budget, coverage: undefined } } as unknown as AnalyticsMonthlyBudgetCharts;
      return ok(period === undefined ? charts : broken);
    });
    await render(api);
    await settle();
    const notice = () => host.querySelector('[role="alert"]')?.textContent;
    expect(notice()).toBeUndefined();

    await click(button("Month"));
    await settle();
    await click(button("All categories and limits"));
    await settle();
    expect(notice()).toBe("The budget could not be loaded. Try again.");

    await click(button("Monthly budget"));
    await settle();
    expect(notice()).toBeUndefined();
    expect(host.querySelector('[aria-label="Monthly summary"]')).not.toBeNull();
    logged.mockRestore();
  });

  it("renders owner labels, declared and observed currencies and no raw identifiers", async () => {
    const api = fakeApi([account({ display, observed_balance_currencies: ["PLN", "EUR"] }), account({ id: "local-b" })]);
    await render(api);
    const text = host.textContent;
    expect(text).toContain("Synthetic Current ••0001");
    expect(text).toContain("balances seen in: EUR");
    expect(text).toContain("Account 2");
    expect(text).not.toContain("local-a");
    expect(text).not.toContain("local-b");
    expect(text).toContain("automatic refresh is disabled on the server");
  });

  it("renders nothing and fetches nothing while inactive, and reloads on every activation", async () => {
    const api = fakeApi();
    await render(api, false);
    expect(host.textContent).toBe("");
    expect(api.connections).not.toHaveBeenCalled();
    await render(api, true);
    await render(api, false);
    await render(api, true);
    expect(api.connections).toHaveBeenCalledTimes(2);
  });

  it("explains a server without a refresh executor instead of offering the action", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...capabilities, refresh: false } }));
    await render(api);
    expect(host.textContent).toContain("Refreshing is disabled on the server.");
    expect(host.textContent).not.toContain("Refresh from bank");
  });

  it("hides only the optional device panel when its request is forbidden", async () => {
    const api = fakeApi();
    await render(api, true, "owner");
    api.receiptDevices.mockImplementation(() => fail(403, "budget_forbidden"));
    api.capabilities.mockImplementationOnce(() => ok(authorization)).mockImplementation(() => ok({
      ...authorization,
      own_budget: { ...authorization.own_budget, can_manage_devices: false },
    }));
    await click(button("Reload"));
    expect(host.querySelector(".budget-devices")).toBeNull();
    expect(host.textContent).toContain("Synthetic Current");
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(api.capabilities.mock.calls.length).toBeGreaterThanOrEqual(3);
  });

  it("keeps device administration when refreshed capabilities still allow it", async () => {
    const api = fakeApi();
    await render(api, true, "owner");
    api.pairReceiptDevice.mockImplementation(() => fail(403, "budget_forbidden"));
    await click(button("Add device"));
    expect(host.querySelector(".budget-devices")).not.toBeNull();
    expect(host.textContent).toContain("Synthetic Current");
    expect(host.textContent).not.toContain("Only the budget's owner");
  });

  it("shows only a localized server-change notice and makes no Budget requests on a 404", async () => {
    const api = fakeApi();
    api.capabilities.mockImplementation(() => fail(404, "budget_http_404"));
    await loadLocale("pl");
    await render(api, true, "owner");
    expect(host.textContent).toBe("Serwer został zmieniony — odśwież stronę");
    expect(host.querySelector("button")).toBeNull();
    for (const request of [api.connections, api.accounts, api.jobs, api.receiptDevices]) {
      expect(request).not.toHaveBeenCalled();
    }
  });

  it.each(["focus", "visibilitychange"])("revalidates and clears private state on %s", async (eventName) => {
    const api = fakeApi();
    await render(api, true, "owner");
    const checks = api.capabilities.mock.calls.length;
    api.capabilities.mockImplementation(() => fail(404, "budget_http_404"));
    await act(async () => {
      (eventName === "focus" ? window : document).dispatchEvent(new Event(eventName));
      await Promise.resolve();
    });
    await settle();
    expect(api.capabilities).toHaveBeenCalledTimes(checks + 1);
    expect(host.textContent).toBe("The server has changed — refresh the page");
  });

  it.each([503, 0])("keeps mutations locked after a capability refresh fails with %s", async (status) => {
    const api = fakeApi();
    await render(api, true, "owner");
    api.pairReceiptDevice.mockImplementation(() => fail(403, "budget_forbidden"));
    api.capabilities.mockImplementation(() => fail(status, "budget_unavailable"));
    await click(button("Add device"));
    expect(api.setAuthorizationLocked).toHaveBeenLastCalledWith(true);
    await click(button("Pause"));
    expect(api.setPaused).not.toHaveBeenCalled();
    expect(host.textContent).toContain("The server has changed — refresh the page");

    api.capabilities.mockImplementation(() => ok(authorization));
    api.setPaused.mockImplementation(() => ok({ connection: { ...connection, paused: true } }));
    await click(button("Reload"));
    expect(api.setAuthorizationLocked).toHaveBeenLastCalledWith(false);
    await click(button("Pause"));
    expect(api.setPaused).toHaveBeenCalledTimes(1);
  });

  it("does not retry a forbidden device list until capabilities change", async () => {
    const api = fakeApi();
    await render(api, true, "owner");
    api.receiptDevices.mockImplementation(() => fail(403, "budget_origin_required"));
    await click(button("Reload"));
    await settle(20);
    expect(api.receiptDevices).toHaveBeenCalledTimes(2);
    expect(host.querySelector(".budget-devices")).toBeNull();
    await click(button("Reload"));
    await settle(20);
    expect(api.receiptDevices).toHaveBeenCalledTimes(2);
  });

  it("clears the ledger when an owner request reports an actor change", async () => {
    const api = fakeApi();
    await render(api, true, "owner");
    api.connections.mockImplementation(() => fail(409, "budget_actor_changed"));
    await click(button("Reload"));
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Synthetic Current");
  });
});

type Loaded<F extends (...args: never[]) => unknown> = Awaited<ReturnType<F>> extends BudgetResult<infer T> ? T : never;

describe("async lifecycle guards", () => {
  it("never lets an older successful load restore data after a newer unauthorized one", async () => {
    const api = fakeApi();
    await render(api);
    const old = { connections: deferred<Loaded<BudgetApi["connections"]>>(), accounts: deferred<Loaded<BudgetApi["accounts"]>>(),
      jobs: deferred<Loaded<BudgetApi["jobs"]>>() };
    api.connections.mockImplementationOnce(() => old.connections.promise).mockImplementationOnce(() => fail(401, "budget_http_401"));
    api.accounts.mockImplementationOnce(() => old.accounts.promise).mockImplementationOnce(() => fail(401, "budget_http_401"));
    api.jobs.mockImplementationOnce(() => old.jobs.promise).mockImplementationOnce(() => fail(401, "budget_http_401"));
    await click(button("Reload"));
    await click(button("Reload"));
    expect(host.textContent).toContain("Only the budget's owner");
    await act(async () => {
      old.connections.settle({ ok: true, data: { connections: [connection], capabilities } });
      old.accounts.settle({ ok: true, data: { accounts: [account({ display })] } });
      old.jobs.settle({ ok: true, data: { jobs: [] } });
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Synthetic Current");
  });

  it("keeps polling after a transient jobs failure and clears data on an unauthorized poll", async () => {
    const api = fakeApi();
    api.jobs.mockImplementationOnce(() => ok({ jobs: [job()] }))
      .mockImplementationOnce(() => fail(500, "budget_internal_error"))
      .mockImplementationOnce(() => ok({ jobs: [job({ status: "running" })] }))
      .mockImplementation(() => ok({ jobs: [job({ status: "updated" })] }));
    await render(api);
    for (let round = 0; round < 20 && !host.textContent.includes("Last refresh: updated"); round += 1) await settle(10);
    expect(host.textContent).toContain("Last refresh: updated");
    expect(api.jobs.mock.calls.length).toBeGreaterThanOrEqual(4);
    api.jobs.mockImplementation(() => ok({ jobs: [job({ id: "job-2" })] }));
    await click(button("Reload"));
    api.jobs.mockImplementation(() => fail(401, "budget_http_401"));
    api.connections.mockImplementation(() => fail(401, "budget_http_401"));
    for (let round = 0; round < 20 && !host.textContent.includes("Only the budget's owner"); round += 1) await settle(10);
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Synthetic Current");
  });

  it("starts no further reads when a pending poll settles after unmount", async () => {
    const api = fakeApi();
    const late = deferred<Loaded<BudgetApi["jobs"]>>();
    api.jobs.mockImplementationOnce(() => ok({ jobs: [job()] })).mockImplementationOnce(() => late.promise);
    await render(api);
    await settle(15);
    expect(api.jobs).toHaveBeenCalledTimes(2);
    await act(async () => { root.unmount(); await Promise.resolve(); });
    root = createRoot(host);
    await act(async () => { late.settle({ ok: true, data: { jobs: [job({ status: "updated" })] } }); await Promise.resolve(); });
    await settle(20);
    expect(api.connections).toHaveBeenCalledTimes(1);
    expect(api.accounts).toHaveBeenCalledTimes(1);
  });

  it("re-reads the opened account when stored data are reloaded", async () => {
    const api = fakeApi();
    api.transactions.mockImplementation(() => ok(page([tx("before-refresh")])));
    await render(api);
    await click(button("Synthetic Current"));
    expect(host.textContent).toContain("Synthetic before-refresh");
    api.transactions.mockImplementation(() => ok(page([tx("after-refresh")])));
    await click(button("Reload"));
    expect(host.textContent).toContain("Synthetic after-refresh");
    expect(host.textContent).not.toContain("before-refresh");
  });

  it("never overwrites a newer loaded version with an older save result", async () => {
    const api = fakeApi();
    const save = deferred<Loaded<BudgetApi["setSelected"]>>();
    api.setSelected.mockImplementation(() => save.promise);
    await render(api);
    const checkbox = () => host.querySelector<HTMLInputElement>(".budget-account input[type=checkbox]");
    await click(checkbox() ?? host);
    api.accounts.mockImplementation(() => ok({ accounts: [account({ display, selected: true, control_version: 3 })] }));
    await click(button("Reload"));
    await act(async () => {
      save.settle({ ok: true, data: { account: account({ display, selected: false, control_version: 2 }) } });
      await Promise.resolve();
    });
    await settle();
    expect(checkbox()?.checked).toBe(true);
  });

  it("drops a save result that arrives after the data were cleared", async () => {
    const api = fakeApi();
    const save = deferred<Loaded<BudgetApi["setSelected"]>>();
    api.setSelected.mockImplementation(() => save.promise);
    await render(api);
    await click(host.querySelector<HTMLInputElement>(".budget-account input[type=checkbox]") ?? host);
    api.connections.mockImplementation(() => fail(403, "budget_http_403"));
    await click(button("Reload"));
    await act(async () => {
      save.settle({ ok: true, data: { account: account({ display, selected: false, control_version: 2 }) } });
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Synthetic Current");
  });

  it("clears the view when the cookie no longer names the signed-in principal", async () => {
    const api = fakeApi();
    await render(api, true, "owner");
    expect(host.textContent).toContain("Synthetic Current");
    api.capabilities.mockImplementation(() => ok({ ...authorization, user: "someone-else" }));
    await click(button("Reload"));
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Synthetic Current");
    api.capabilities.mockImplementation(() => fail(401, "budget_http_401"));
    await click(button("Reload"));
    expect(host.textContent).toContain("Only the budget's owner");
    expect(api.capabilities).toHaveBeenCalledTimes(3);
  });
});

describe("access barrier and version-aware reads", () => {
  it("clears at once when any reload response, including jobs, reports lost access", async () => {
    const api = fakeApi();
    await render(api, true, "owner");
    api.jobs.mockImplementation(() => fail(401, "budget_http_401"));
    await click(button("Reload"));
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Synthetic Current");
  });

  it("clears on an unauthorized poll without waiting for a hanging reload", async () => {
    const api = fakeApi();
    api.jobs.mockImplementationOnce(() => ok({ jobs: [job()] })).mockImplementation(() => fail(401, "budget_http_401"));
    await render(api, true, "owner");
    const hanging = deferred<Loaded<BudgetApi["connections"]>>();
    api.connections.mockImplementation(() => hanging.promise);
    for (let round = 0; round < 20 && !host.textContent.includes("Only the budget's owner"); round += 1) await settle(10);
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Synthetic Current");
    await act(async () => { hanging.settle({ ok: true, data: { connections: [connection], capabilities } }); await Promise.resolve(); });
    await settle();
    expect(host.textContent).not.toContain("Synthetic Current");
  });

  it("clears every loaded balance and row when the detail pagination reports lost access", async () => {
    const api = fakeApi();
    api.transactions.mockImplementation((_id, options = {}) => (options.cursor === undefined
      ? ok(page([tx("loaded-before-401")], "opaque-page")) : fail(401, "budget_http_401")));
    api.balances.mockImplementation(() => ok({ ...balancesData, balances: [{ name: "Balance", balance_type: "CLBD",
      balance_amount: { amount: "123.45", currency: "PLN" }, reference_date: null }], balances_total: 1 }));
    await render(api, true, "owner");
    await click(button("Synthetic Current"));
    expect(host.textContent).toContain("123.45 PLN");
    await click(button("Load more"));
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("loaded-before-401");
    expect(host.textContent).not.toContain("123.45");
  });

  it.each([["someone-else", true], ["owner", false]])(
    "clears at once for actor %s with can_view=%s while another read still hangs", async (user, canView) => {
      const api = fakeApi();
      await render(api, true, "owner");
      const hanging = deferred<Loaded<BudgetApi["connections"]>>();
      api.connections.mockImplementation(() => hanging.promise);
      api.capabilities.mockImplementation(() => ok({
        ...authorization, user,
        own_budget: canView ? authorization.own_budget : { ...authorization.own_budget, can_view: false },
      }));
      await click(button("Reload"));
      expect(host.textContent).toContain("Only the budget's owner");
      expect(host.textContent).not.toContain("Synthetic Current");
      await act(async () => { hanging.settle({ ok: true, data: { connections: [connection], capabilities } }); await Promise.resolve(); });
      await settle();
      expect(host.textContent).not.toContain("Synthetic Current");
    });

  it("keeps ledger access when the actor still has own-budget view without a legacy role", async () => {
    const api = fakeApi();
    await render(api, true, "owner");
    await click(button("Reload"));
    expect(host.textContent).toContain("Synthetic Current");
    expect(host.textContent).not.toContain("Only the budget's owner");
  });

  it("never lets a delayed post-pause read roll back a newer selection", async () => {
    const api = fakeApi();
    api.setPaused.mockImplementation(() => ok({ connection: { ...connection, paused: true, control_version: 5 } }));
    api.setSelected.mockImplementation(() => ok({ account: account({ display, selected: false, control_version: 2 }) }));
    await render(api, true, "owner");
    const old = deferred<Loaded<BudgetApi["accounts"]>>();
    api.accounts.mockImplementationOnce(() => old.promise);
    await click(button("Pause"));
    await click(host.querySelector<HTMLInputElement>(".budget-account input[type=checkbox]") ?? host);
    expect(host.querySelector<HTMLInputElement>(".budget-account input[type=checkbox]")?.checked).toBe(false);
    await act(async () => {
      old.settle({ ok: true, data: { accounts: [account({ display, selected: true, paused: true, active: false, control_version: 1 })] } });
      await Promise.resolve();
    });
    await settle();
    expect(host.querySelector<HTMLInputElement>(".budget-account input[type=checkbox]")?.checked).toBe(false);
  });
});

describe("bank consent", () => {
  const consentCaps = { ...capabilities, consent: true };
  async function renderConsent(api: ReturnType<typeof fakeApi>, navigate = vi.fn<(url: string) => void>()) {
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: consentCaps }));
    await act(async () => {
      root.render(<Budget active api={api} pollMs={5} principal="owner" navigate={navigate} completeUrl="/synthetic/complete" />);
      await Promise.resolve();
    });
    await settle();
    return navigate;
  }
  function flowOf(id: string, status: string) {
    return { id, connection_id: "bank", intent: "renew" as const, status, error: null, created_at: 1, expires_at: 2,
      candidate_consent_id: null };
  }

  it("is absent until the server offers consent", async () => {
    const api = fakeApi();
    await render(api, true, "owner");
    expect(host.textContent).not.toContain("Connect bank");
    expect(api.consentStatus).not.toHaveBeenCalled();
  });

  it("starts a connect flow, then leaves only for the HTTPS authorization URL", async () => {
    const api = fakeApi();
    api.consentStart.mockImplementation(() => ok({ flow_id: "flow-1", authorization_url: "https://bank.example.test/auth?x=1", expires_at: 9 }));
    const navigate = await renderConsent(api);
    expect(host.textContent).toContain("Hestia never sees your banking password");
    await click(button("Connect bank"));
    expect(api.consentStart).toHaveBeenCalledWith(expect.objectContaining({ id: "bank", control_version: 4 }), "connect");
    expect(navigate).toHaveBeenCalledWith("https://bank.example.test/auth?x=1");
    expect(button("Opening the bank").disabled).toBe(true);
  });

  it("uses renew for a connection that has worked before and refuses a non-HTTPS URL", async () => {
    const api = fakeApi();
    api.consentStart.mockImplementation(() => ok({ flow_id: "flow-1", authorization_url: "javascript:alert(1)", expires_at: 9 }));
    api.connections.mockImplementation(() => ok({ connections: [{ ...connection, last_success: 5 }], capabilities: consentCaps }));
    const navigate = vi.fn<(url: string) => void>();
    await act(async () => { root.render(<Budget active api={api} pollMs={5} principal="owner" navigate={navigate} />); await Promise.resolve(); });
    await settle();
    await click(button("Renew bank consent"));
    expect(api.consentStart).toHaveBeenCalledWith(expect.anything(), "renew");
    expect(navigate).not.toHaveBeenCalled();
    expect(host.textContent).toContain("invalid address; nothing was opened");
    expect(button("Renew bank consent").disabled).toBe(false);
  });

  it.each([[409, "budget_version_conflict", "changed elsewhere"], [409, "budget_consent_in_progress", "already in progress"],
    [429, "budget_consent_rate_limited", "within an hour"], [409, "budget_consent_psu_context_required", "usual address"],
    [503, "budget_consent_unavailable", "Could not start"], [409, "budget_consent_something_new", "Could not start"]])(
    "explains a %s %s start refusal without leaving the page", async (status, error, text) => {
      const api = fakeApi();
      api.consentStart.mockImplementation(() => fail(status, error));
      const navigate = await renderConsent(api);
      await click(button("Connect bank"));
      expect(host.textContent).toContain(text);
      expect(navigate).not.toHaveBeenCalled();
    });

  it("reloads after an in-progress refusal so the unfinished flow's banner appears", async () => {
    const api = fakeApi();
    api.consentStart.mockImplementation(() => fail(409, "budget_consent_in_progress"));
    await renderConsent(api);
    expect(host.querySelector(".budget-pending")).toBeNull();
    api.consentPending.mockImplementation(() => ok({ pending: [flowOf("flow-open", "staged")] }));
    const before = api.connections.mock.calls.length;
    await click(button("Connect bank"));
    await settle();
    expect(api.connections.mock.calls.length).toBeGreaterThan(before);
    expect(host.querySelector(".budget-pending")?.textContent).toContain("Synthetic Bank");
    expect(host.textContent).toContain("already in progress");
  });

  it("lists a flow abandoned at the bank with cancel only, so a blocked start can be cleared", async () => {
    const api = fakeApi();
    api.consentPending.mockImplementation(() => ok({ pending: [flowOf("flow-left", "started"), flowOf("flow-new", "created"),
      flowOf("flow-done", "adopted"), flowOf("flow-gone", "canceled")] }));
    api.consentCancel.mockImplementation(() => ok({ flow_id: "flow-left", status: "canceled" }));
    await renderConsent(api);
    const banner = host.querySelector(".budget-pending");
    expect(banner?.querySelectorAll("li")).toHaveLength(2);
    expect(banner?.querySelector("a")).toBeNull();
    expect(banner?.textContent).toContain("started at the bank");
    const cancel = [...(banner?.querySelectorAll("button") ?? [])].find((item) => item.textContent === "Cancel");
    if (cancel === undefined) throw new Error("cancel missing");
    await click(cancel);
    expect(api.consentCancel).toHaveBeenCalledWith("flow-left");
    expect(host.querySelectorAll(".budget-pending li")).toHaveLength(1);
  });

  it("shows consent validity, a waiting candidate and unfinished flows with finish and cancel", async () => {
    const api = fakeApi();
    api.consentStatus.mockImplementation(() => ok({ consents: [
      { id: "c1", connection_id: "bank", provenance: "hestia_created", status: "ACTIVE", valid_until: 1_810_000_000, generation: 2, created_at: 1 },
      { id: "c2", connection_id: "bank", provenance: "hestia_created", status: "UNADOPTED", valid_until: null, generation: 3, created_at: 2 },
      { id: "c0", connection_id: "bank", provenance: "hestia_created", status: "RETIRED", valid_until: 1, generation: 1, created_at: 0 },
    ] }));
    api.consentPending.mockImplementation(() => ok({ pending: [flowOf("flow-ready", "staged"), flowOf("flow-old", "expired")] }));
    api.consentCancel.mockImplementation(() => ok({ flow_id: "flow-ready", status: "canceled" }));
    await renderConsent(api);
    expect(host.textContent).toContain("Consent from Hestia valid until");
    expect(host.textContent).toContain("A new consent is waiting to be finished");
    const banner = host.querySelector(".budget-pending");
    expect(banner?.textContent).toContain("Synthetic Bank");
    expect(banner?.querySelector("a")?.getAttribute("href")).toBe("/synthetic/complete");
    expect(banner?.querySelectorAll("li")).toHaveLength(1);
    expect(host.textContent).not.toContain("flow-ready");
    expect(host.textContent).not.toContain("generation");
    const cancel = [...(banner?.querySelectorAll("button") ?? [])].find((item) => item.textContent === "Cancel");
    if (cancel === undefined) throw new Error("cancel missing");
    await click(cancel);
    expect(api.consentCancel).toHaveBeenCalledWith("flow-ready");
    expect(host.querySelector(".budget-pending")).toBeNull();
  });

  it("clears everything when a consent read reports lost access", async () => {
    const api = fakeApi();
    api.consentPending.mockImplementation(() => fail(401, "budget_http_401"));
    await renderConsent(api);
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Synthetic Current");
  });

  it("opens consent health on demand only when consent is enabled and clears everything on 401", async () => {
    const api = fakeApi();
    await render(api);
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Consent status")).toBe(false);
    api.consentRenewalReminders.mockImplementation(() => ok({
      evaluated_at: 1_800_000_000, lead_days: [14, 7, 3, 1], rule_version: 1,
      reminders: [{ connection_id: "bank", bank_name: "Synthetic Bank", valid_until: 1_815_379_200,
        seconds_remaining: 178 * 86400, days_remaining: 178, status: "healthy", active_milestone: null,
        reminder_due: false, paused: false, attention: null, destination_kind: "owner_inbox", rule_version: 1 }],
    }));
    await renderConsent(api);
    expect(api.consentRenewalReminders).not.toHaveBeenCalled();
    await click(button("Consent status"));
    expect(api.consentRenewalReminders).toHaveBeenCalledTimes(1);
    expect(api.consentReconcile).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("External consents (imported): 1 · managed by Hestia: 0");
    await click(button("Hide consent status"));
    expect(host.querySelector(".budget-consent-health")).toBeNull();

    api.consentReconcile.mockImplementationOnce(() => fail(401, "budget_http_401"));
    await click(button("Consent status"));
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.querySelector(".budget-consent-health")).toBeNull();
  });
});

describe("consent lifecycle guards", () => {
  function enable(api: ReturnType<typeof fakeApi>) {
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...capabilities, consent: true } }));
  }
  async function scoped(api: ReturnType<typeof fakeApi>, navigate: (url: string) => void, principal = "owner", active = true) {
    await act(async () => { root.render(<Budget active={active} api={api} pollMs={5} principal={principal} navigate={navigate} />); await Promise.resolve(); });
    await settle();
  }
  const started = { ok: true as const, data: { flow_id: "flow-old", authorization_url: "https://bank.example.test/start?old", expires_at: 9 } };

  it.each(["status", "pending"])("clears at once on a %s 401 even while the sibling consent read hangs", async (failed) => {
    const api = fakeApi();
    enable(api);
    if (failed === "pending") {
      api.consentStatus.mockImplementation(() => new Promise(() => undefined));
      api.consentPending.mockImplementation(() => fail(401, "budget_http_401"));
    } else {
      api.consentStatus.mockImplementation(() => fail(401, "budget_http_401"));
      api.consentPending.mockImplementation(() => new Promise(() => undefined));
    }
    await scoped(api, vi.fn());
    expect(host.textContent).not.toContain("Synthetic Current");
    expect(host.textContent).toContain("Only the budget's owner");
  });

  it("does not navigate from a start answer that belongs to a previous principal", async () => {
    const api = fakeApi();
    enable(api);
    const navigate = vi.fn<(url: string) => void>();
    const late = deferred<Loaded<BudgetApi["consentStart"]>>();
    api.consentStart.mockImplementation(() => late.promise);
    await scoped(api, navigate);
    await click(button("Connect bank"));
    api.capabilities.mockImplementation(() => ok({ ...authorization, user: "new-owner" }));
    await scoped(api, navigate, "new-owner");
    await act(async () => { late.settle(started); await Promise.resolve(); });
    await settle();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("does not navigate after the owner leaves the budget tab while a start is pending", async () => {
    const api = fakeApi();
    enable(api);
    const navigate = vi.fn<(url: string) => void>();
    const late = deferred<Loaded<BudgetApi["consentStart"]>>();
    api.consentStart.mockImplementation(() => late.promise);
    await scoped(api, navigate);
    await click(button("Connect bank"));
    await scoped(api, navigate, "owner", false);
    expect(host.textContent).toBe("");
    await act(async () => { late.settle(started); await Promise.resolve(); });
    await settle();
    expect(navigate).not.toHaveBeenCalled();
    await scoped(api, navigate, "owner", true);
    await click(button("Connect bank"));
    expect(api.consentStart).toHaveBeenCalledTimes(2);
  });
});

describe("bank navigation commit timing", () => {
  it("blocks navigation as soon as the hidden view commits, before passive effects run", async () => {
    const api = fakeApi();
    const navigate = vi.fn<(url: string) => void>();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...capabilities, consent: true } }));
    const late = deferred<Loaded<BudgetApi["consentStart"]>>();
    api.consentStart.mockImplementation(() => late.promise);
    await act(async () => { root.render(<Budget active api={api} principal="owner" navigate={navigate} />); await Promise.resolve(); });
    await settle();
    await click(button("Connect bank"));
    await new Promise<void>((done, reject) => {
      const timer = setTimeout(() => { reject(new Error("hide commit not observed")); }, 2000);
      const observer = new MutationObserver(() => {
        if (host.textContent !== "") return;
        observer.disconnect();
        clearTimeout(timer);
        late.settle({ ok: true, data: { flow_id: "old", authorization_url: "https://bank.example.test/start?old", expires_at: 9 } });
        setTimeout(done, 20);
      });
      observer.observe(host, { childList: true, subtree: true });
      // A normal (non-act) render, as a real tab switch would schedule it.
      root.render(<Budget active={false} api={api} principal="owner" navigate={navigate} />);
    });
    expect(host.textContent).toBe("");
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe("download limits", () => {
  const soon = Date.now() / 1000 + 6 * 3600;
  function limitsFor(): Loaded<BudgetApi["limits"]> {
    return { limits: [
      sharedLimit("connection"), sharedLimit("application"), sharedLimit("provider", { retry_at: soon + 600, next_attempt: soon + 600 }),
      componentLimit("local-a", "transactions", { next_attempt: soon, last_attempt: 1_795_000_000 }),
      componentLimit("local-a", "balances", { suspended: true }),
      componentLimit("local-b", "transactions", { lease_until: Date.now() / 1000 + 300 }),
      componentLimit("local-b", "balances"),
      componentLimit("other-account", "balances", { connection: "other-bank" }),
    ] };
  }

  it("loads only on demand, shows readable states per account and offers no way to lift them", async () => {
    const api = fakeApi([account({ display }), account({ id: "local-b", selected: false,
      display: { ...display, product: "Synthetic Savings", masked_suffix: "0002" } })]);
    api.limits.mockImplementation(() => ok(limitsFor()));
    await render(api);
    expect(api.limits).not.toHaveBeenCalled();
    await click(button("Download limits"));
    expect(api.limits).toHaveBeenCalledTimes(1);
    const panel = host.querySelector(".budget-limits");
    expect(panel?.textContent).toContain("This bank: bank asked for a pause until");
    const rows = [...host.querySelectorAll(".budget-limits-table tbody tr")].map((row) => row.textContent);
    expect(rows[0]).toContain("Synthetic Current ••0001");
    expect(rows[0]).toContain("bank asked for a pause until");
    expect(rows[0]).toContain("suspended — needs the operator");
    expect(rows[0]).toContain("last attempt");
    expect(rows[1]).toContain("(excluded)");
    expect(rows[1]).toContain("download in progress");
    expect(host.textContent).not.toContain("local-a");
    expect(host.textContent).not.toContain("other-account");
    expect([...host.querySelectorAll(".budget-limits button")]).toHaveLength(0);
    await click(button("Reload"));
    expect(api.limits).toHaveBeenCalledTimes(2);
    await click(button("Hide limits"));
    expect(host.querySelector(".budget-limits")).toBeNull();
  });

  it("shows free shared limits, a load failure plainly, and clears everything on lost access", async () => {
    const api = fakeApi();
    api.limits.mockImplementation(() => fail(500, "budget_internal_error"));
    await render(api);
    await click(button("Download limits"));
    expect(host.textContent).toContain("Limits could not be loaded.");
    api.limits.mockImplementation(() => ok({ limits: [sharedLimit("connection"), componentLimit("local-a", "balances")] }));
    await click(button("Reload"));
    expect(host.textContent).toContain("Shared limits: no restriction");
    expect(host.textContent).toContain("available now");
    api.limits.mockImplementation(() => fail(401, "budget_http_401"));
    await click(button("Reload"));
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.querySelector(".budget-limits")).toBeNull();
  });
});

describe("lost access always wins over local discards", () => {
  const ledger = () => ok(page([tx("private-loaded-ledger")]));
  const balance = () => ok({ ...balancesData, balances: [{ name: "Balance", balance_type: "CLBD",
    balance_amount: { amount: "123.45", currency: "PLN" }, reference_date: null }], balances_total: 1 });

  it.each([[401, "budget_http_401"], [403, "budget_http_403"], [404, "budget_disabled"]])(
    "a late limits %s still clears loaded financial data after Hide limits", async (status, error) => {
      const api = fakeApi();
      const pending = deferred<Loaded<BudgetApi["limits"]>>();
      api.limits.mockImplementation(() => pending.promise);
      api.transactions.mockImplementation(ledger);
      api.balances.mockImplementation(balance);
      await render(api, true, "owner");
      await click(button("Synthetic Current"));
      expect(host.textContent).toContain("123.45 PLN");
      await click(button("Download limits"));
      await click(button("Hide limits"));
      await act(async () => { pending.settle({ ok: false, status, error }); await Promise.resolve(); });
      await settle();
      expect(host.textContent).not.toContain("private-loaded-ledger");
      expect(host.textContent).not.toContain("123.45");
      expect(host.textContent).not.toContain("Synthetic Current");
      expect(host.textContent).toContain(status === 404 ? "not enabled" : "Only the budget's owner");
    });

  it("a late 401 for a previously opened account still clears the view", async () => {
    const api = fakeApi([account({ display }), account({ id: "local-b", display: { ...display, product: "Synthetic Savings", masked_suffix: "0002" } })]);
    const late = deferred<Loaded<BudgetApi["transactions"]>>();
    api.transactions.mockImplementation((accountId) => (accountId === "local-a" ? late.promise : ledger()));
    await render(api, true, "owner");
    await click(button("Synthetic Current"));
    await click(button("Synthetic Savings"));
    expect(host.textContent).toContain("private-loaded-ledger");
    await act(async () => { late.settle({ ok: false, status: 401, error: "budget_http_401" }); await Promise.resolve(); });
    await settle();
    expect(host.textContent).not.toContain("private-loaded-ledger");
    expect(host.textContent).toContain("Only the budget's owner");
  });

  it("a late 401 from an older reload still clears the view", async () => {
    const api = fakeApi();
    await render(api, true, "owner");
    const old = deferred<Loaded<BudgetApi["jobs"]>>();
    api.jobs.mockImplementationOnce(() => old.promise);
    await click(button("Reload"));
    await click(button("Reload"));
    expect(host.textContent).toContain("Synthetic Current");
    await act(async () => { old.settle({ ok: false, status: 401, error: "budget_http_401" }); await Promise.resolve(); });
    await settle();
    expect(host.textContent).not.toContain("Synthetic Current");
    expect(host.textContent).toContain("Only the budget's owner");
  });
});

describe("refresh jobs", () => {
  it("keeps one key across a lost response, then polls until the job settles and reloads", async () => {
    const api = fakeApi();
    const keys: string[] = [];
    api.refresh.mockImplementation((_connection, _target, key) => {
      keys.push(key ?? "");
      return keys.length === 1 ? fail(0, "budget_network") : ok({ job: { ...job(), created: keys.length === 2 } });
    });
    let polls = 0;
    api.jobs.mockImplementation(() => {
      polls += 1;
      return ok({ jobs: polls < 3 ? [] : [job({ status: polls < 4 ? "running" : "deferred", next_attempt: 1_795_300_000 })] });
    });
    await render(api);
    await click(button("Refresh from bank"));
    expect(host.textContent).toContain("Could not save");
    await click(button("Refresh from bank"));
    expect(keys[1]).toBe(keys[0]);
    expect(host.textContent).toContain("Refresh queued…");
    for (let round = 0; round < 20 && !host.textContent.includes("not due yet"); round += 1) await settle(10);
    expect(polls).toBeGreaterThanOrEqual(4);
    expect(host.textContent).toContain("Last refresh: not due yet");
    expect(host.textContent).toContain("next possible");
    expect(api.connections.mock.calls.length).toBeGreaterThanOrEqual(2);
    await click(button("Refresh from bank"));
    expect(keys[2]).not.toBe(keys[1]);
  });

  it("keeps the key while the outcome is unknown and drops it only after a definitive answer", async () => {
    const api = fakeApi();
    const keys: string[] = [];
    type Refreshed = Loaded<BudgetApi["refresh"]>;
    const answers: [number, string][] = [[202, "budget_uncertain"], [500, "budget_internal_error"],
      [409, "budget_refresh_in_progress"], [503, "budget_refresh_unavailable"], [0, "budget_network"]];
    api.refresh.mockImplementation((_connection, _target, key) => {
      keys.push(key ?? "");
      const [status, error] = answers.shift() ?? [0, "budget_network"];
      return fail<Refreshed>(status, error);
    });
    await render(api);
    for (let index = 0; index < 5; index += 1) await click(button("Refresh from bank"));
    expect(keys[1]).toBe(keys[0]);
    expect(keys[2]).toBe(keys[0]);
    expect(keys[3]).not.toBe(keys[2]);
    expect(keys[4]).not.toBe(keys[3]);
  });

  it("explains busy and paused refusals without retrying silently", async () => {
    const api = fakeApi();
    api.refresh.mockImplementation(() => fail(409, "budget_refresh_in_progress"));
    await render(api);
    await click(button("Refresh from bank"));
    expect(host.textContent).toContain("already in progress");
    api.refresh.mockImplementation(() => fail(503, "budget_refresh_unavailable"));
    await click(button("Refresh from bank"));
    expect(host.textContent).toContain("unavailable right now");
    expect(api.refresh).toHaveBeenCalledTimes(2);
  });
});

describe("controls", () => {
  it("reloads and explains a version conflict instead of overwriting the other choice", async () => {
    const api = fakeApi();
    api.setSelected.mockImplementation(() => fail(409, "budget_version_conflict"));
    await render(api);
    api.accounts.mockImplementation(() => ok({ accounts: [account({ display, selected: false, control_version: 2 })] }));
    const checkbox = host.querySelector<HTMLInputElement>(".budget-account input[type=checkbox]");
    if (checkbox === null) throw new Error("selection missing");
    await click(checkbox);
    expect(host.textContent).toContain("changed elsewhere");
    expect(api.connections).toHaveBeenCalledTimes(2);
    expect(host.querySelector<HTMLInputElement>(".budget-account input[type=checkbox]")?.checked).toBe(false);
  });

  it("keeps selection, kind, pause and background as separate saved controls", async () => {
    const api = fakeApi();
    api.setSelected.mockImplementation(() => ok({ account: account({ display, selected: false, control_version: 2 }) }));
    api.setKind.mockImplementation(() => ok({ account: account({ display, selected: false, kind: "savings", kind_confirmed_at: 5, control_version: 3 }) }));
    api.setPaused.mockImplementation(() => ok({ connection: { ...connection, paused: true, control_version: 5 } }));
    api.setBackground.mockImplementation(() => ok({ connection: { ...connection, background_enabled: true, control_version: 6 } }));
    await render(api);
    const [selection, background] = [host.querySelector<HTMLInputElement>(".budget-account input[type=checkbox]"),
      host.querySelector<HTMLInputElement>(".budget-connection > .budget-toggle input")];
    if (selection === null || background === null) throw new Error("controls missing");
    await click(selection);
    expect(api.setSelected).toHaveBeenCalledWith(expect.objectContaining({ id: "local-a" }), false);
    const kind = host.querySelector("select");
    if (kind === null) throw new Error("kind missing");
    await act(async () => { kind.value = "savings"; kind.dispatchEvent(new Event("change", { bubbles: true })); await Promise.resolve(); });
    await settle();
    expect(api.setKind).toHaveBeenCalledWith(expect.objectContaining({ control_version: 2 }), "savings");
    await click(button("Pause"));
    expect(host.textContent).toContain("Paused");
    expect(button("Refresh from bank").disabled).toBe(true);
    await click(background);
    expect(api.setBackground).toHaveBeenCalledWith(expect.objectContaining({ control_version: 5 }), true);
    expect(api.setSelected).toHaveBeenCalledTimes(1);
  });

  it("marks an account that no longer exists at the bank", async () => {
    await render(fakeApi([account({ id: "local-a", closed: true }), account({ id: "local-b", closed: false }), account({ id: "local-c" })]));
    expect([...host.querySelectorAll(".budget-account")].map((row) => row.querySelector(".budget-chip")?.textContent))
      .toEqual(["Closed at the bank", undefined, undefined]);
  });

  it("saves whose account it is as joint, an existing name, or a typed one", async () => {
    const api = fakeApi([
      account({ id: "local-a", display, holder: { kind: "person", name: "Junior" } }),
      account({ id: "local-b", display, holder: { kind: "person", name: "Anna" } }),
      account({ id: "local-c", display, holder: { kind: "person", name: "anna" } }),
    ]);
    api.setHolder.mockImplementation((current, holder) =>
      ok({ account: account({ ...current, display, holder, control_version: current.control_version + 1 }) }));
    await render(api);
    const selects = [...host.querySelectorAll<HTMLSelectElement>('select[name="account_holder"]')];
    const select = selects[0];
    if (select === undefined) throw new Error("holder missing");
    expect([...select.options].map((option) => option.text))
      .toEqual(["Not set", "Joint", "Anna", "Junior", "Someone else…"]);
    expect(select.value).toBe("person:Junior");
    // A second account with a case-variant name still renders its exact saved casing as selected.
    expect(selects[2]?.value).toBe("person:anna");
    const choose = async (value: string) => {
      await act(async () => { select.value = value; select.dispatchEvent(new Event("change", { bubbles: true })); await Promise.resolve(); });
      await settle();
    };
    for (const [value, holder] of [["person:Anna", { kind: "person", name: "Anna" }],
      ["joint", { kind: "joint", name: null }], ["", null]] as const) {
      await choose(value);
      expect(api.setHolder).toHaveBeenLastCalledWith(expect.anything(), holder);
      expect(select.value).toBe(value);
    }
    await choose("other");
    expect(api.setHolder).toHaveBeenCalledTimes(3);
    expect(button("Save name").disabled).toBe(true);
    const name = host.querySelector<HTMLInputElement>('input[name="account_holder_name"]');
    if (name === null) throw new Error("name missing");
    const typeName = async (value: string) => {
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(name, value);
        name.dispatchEvent(new Event("input", { bubbles: true }));
        await Promise.resolve();
      });
    };
    await typeName("Anna  B");
    expect(button("Save name").disabled).toBe(true);
    await typeName(" Grandma ");
    expect(button("Save name").disabled).toBe(false);
    // A failed save keeps the typed draft mounted so the owner does not lose what they typed.
    api.setHolder.mockImplementationOnce(() => Promise.resolve({ ok: false, status: 409, error: "budget_version_conflict" }));
    await click(button("Save name"));
    expect(host.querySelector<HTMLInputElement>('input[name="account_holder_name"]')?.value).toBe(" Grandma ");
    await click(button("Save name"));
    expect(api.setHolder).toHaveBeenLastCalledWith(expect.objectContaining({ control_version: 4 }), { kind: "person", name: "Grandma" });
    expect(select.value).toBe("person:Grandma");
    expect(host.querySelector('input[name="account_holder_name"]')).toBeNull();
  });

  it("offers no holder on a server that can't store it, and shows read-only holder labels to delegates and unknown kinds", async () => {
    await render(fakeApi([account({ display })]));
    expect(host.querySelector('select[name="account_holder"]')).toBeNull();

    const unknownApi = fakeApi([account({ display, holder: { kind: "trust", name: "Family Trust" } })]);
    await render(unknownApi);
    const unknownSelect = host.querySelector<HTMLSelectElement>('select[name="account_holder"]');
    expect(unknownSelect?.value).toBe("unknown:trust:Family Trust");

    const delegateApi = fakeApi([account({ display, holder: { kind: "person", name: "Junior" } })]);
    delegateApi.capabilities.mockImplementation(() => ok({
      ...authorization,
      own_budget: null,
      delegated_budget: { permissions: ["budget.view"], can_view: true, can_use_receipts: false, can_edit: false },
    }));
    delegateApi.connections.mockImplementation(() => ok({
      connections: [connection],
      capabilities: { ...capabilities, account_controls: false },
    }));
    await render(delegateApi);
    expect(host.querySelector('select[name="account_holder"]')).toBeNull();
    expect(host.querySelector(".budget-account")?.textContent).toContain("Junior");
  });

  it("shows, validates, saves, and clears credit limit only for confirmed credit_card accounts", async () => {
    const api = fakeApi([
      account({ id: "acct-current", display, kind: "current", kind_confirmed_at: 5, control_version: 1 }),
      account({
        id: "acct-card",
        display: { ...display, product: "Synthetic Card", masked_suffix: "9999" },
        kind: "credit_card",
        kind_confirmed_at: 5,
        control_version: 2,
        observed_balance_currencies: ["PLN"],
        credit_limit: null,
      }),
    ]);
    api.setCreditLimit
      .mockImplementationOnce(() => ok({
        account: account({
          id: "acct-card",
          display: { ...display, product: "Synthetic Card", masked_suffix: "9999" },
          kind: "credit_card",
          kind_confirmed_at: 5,
          control_version: 3,
          observed_balance_currencies: ["PLN"],
          credit_limit: { amount: "10000", currency: "EUR" },
        }),
      }))
      .mockImplementationOnce(() => ok({
        account: account({
          id: "acct-card",
          display: { ...display, product: "Synthetic Card", masked_suffix: "9999" },
          kind: "credit_card",
          kind_confirmed_at: 5,
          control_version: 4,
          observed_balance_currencies: ["PLN"],
          credit_limit: null,
        }),
      }));

    await render(api);
    const inputs = host.querySelectorAll<HTMLInputElement>('input[name="credit_limit"]');
    expect(inputs).toHaveLength(1);
    const input = inputs[0];
    if (input === undefined) throw new Error("credit_limit input missing");
    const currencyInput = host.querySelector<HTMLInputElement>('input[name="credit_limit_currency"]');
    if (currencyInput === null) throw new Error("credit_limit_currency input missing");
    expect(currencyInput.value).toBe("PLN");

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, "0");
      input.dispatchEvent(new Event("input", { bubbles: true }));
      await Promise.resolve();
    });
    await click(button("Save limit"));
    expect(api.setCreditLimit).not.toHaveBeenCalled();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("greater than 0");

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, "10000,00");
      input.dispatchEvent(new Event("input", { bubbles: true }));
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(currencyInput, "eur");
      currencyInput.dispatchEvent(new Event("input", { bubbles: true }));
      await Promise.resolve();
    });
    await click(button("Save limit"));
    expect(api.setCreditLimit).toHaveBeenCalledWith(
      expect.objectContaining({ id: "acct-card", control_version: 2 }),
      { amount: "10000", currency: "EUR" },
    );

    await click(button("Clear"));
    expect(api.setCreditLimit).toHaveBeenLastCalledWith(expect.objectContaining({ id: "acct-card", control_version: 3 }), null);
  });
});

describe("account detail", () => {
  it("never lets a late response for the previous account replace the current one", async () => {
    const api = fakeApi([account({ display }), account({ id: "local-b", display: { ...display, product: "Synthetic Savings", masked_suffix: "0002" } })]);
    const late = deferred<BudgetTransactions>();
    api.transactions.mockImplementation((accountId) => (accountId === "local-a" ? late.promise
      : ok(page([tx("current-b")], null, "local-b"))));
    await render(api);
    await click(button("Synthetic Current"));
    await click(button("Synthetic Savings"));
    expect(host.textContent).toContain("Synthetic current-b");
    await act(async () => { late.settle({ ok: true, data: page([tx("stale-a")]) }); await Promise.resolve(); });
    await settle();
    expect(host.textContent).toContain("Synthetic current-b");
    expect(host.textContent).not.toContain("stale-a");
  });

  it("pages with the cursor, resets it on filter change and rejects an inverted range", async () => {
    const api = fakeApi();
    api.transactions.mockImplementation((_id, options = {}) =>
      options.cursor === "cursor-1" ? ok(page([tx("second", "98765432109876543210.123")]))
        : options.dateFrom ? ok(page([tx("filtered")])) : ok(page([tx("first")], "cursor-1")));
    await render(api);
    await click(button("Synthetic Current"));
    expect(host.textContent).toContain("Synthetic first");
    await click(button("Load more"));
    expect(host.textContent).toContain("Synthetic second");
    expect(host.textContent).toContain("−98,765,432,109,876,543,210.123 PLN");
    await click(button("Last 30 days"));
    const last = api.transactions.mock.lastCall;
    expect(last?.[0]).toBe("local-a");
    expect(last?.[1]?.dateTo).toMatch(/^\d{4}-\d{2}-\d{2}$/);
    expect(last?.[1]?.cursor).toBeUndefined();
    expect(host.textContent).toContain("Synthetic filtered");
    expect(host.textContent).not.toContain("Synthetic first");
    const [from, to] = [...host.querySelectorAll<HTMLInputElement>(".budget-range input")];
    if (from === undefined || to === undefined) throw new Error("range inputs missing");
    const calls = api.transactions.mock.calls.length;
    const setValue = (input: HTMLInputElement, value: string) => {
      // React tracks the prototype setter; an own-property assignment would not register as a change.
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    };
    await act(async () => {
      setValue(from, "2026-11-10");
      setValue(to, "2026-11-01");
      await Promise.resolve();
    });
    await click(button("Apply"));
    expect(host.textContent).toContain("must not be after");
    expect(api.transactions.mock.calls.length).toBe(calls);
  });

  it("shows archived imports only as labelled metadata and a failure plainly", async () => {
    const api = fakeApi();
    api.balances.mockImplementation(() => ok({ ...balancesData,
      balances: [{ name: "Booked", balance_type: "CLBD", balance_amount: { amount: "-15.001", currency: "PLN" }, reference_date: null }],
      balances_total: 1,
      archived_imports: [{ id: "batch", fetched_at: 1_795_000_000, imported_at: 1_795_000_100, balance_count: 2 }] }));
    api.transactions.mockImplementation(() => fail(500, "budget_internal_error"));
    await render(api);
    await click(button("Synthetic Current"));
    expect(host.textContent).toContain("−15.001 PLN");
    expect(host.textContent).toContain("Booked (closing)");
    expect(host.querySelector(".budget-balances span")?.getAttribute("title")).toBe("Booked");
    expect(host.textContent).toContain("metadata only, not current funds");
    expect(host.textContent).toContain("2 balances");
    expect(host.textContent).toContain("could not be loaded");
    await click(button("Close"));
    expect(host.querySelector(".budget-detail")).toBeNull();
  });
});

describe("analytics views", () => {
  const analysis = { ...capabilities, analytics: true };

  it("offers no month view until the server enables analytics", async () => {
    const api = fakeApi();
    await render(api);
    expect(host.textContent).toContain("Synthetic Current ••0001");
    expect(host.querySelector(".budget-views")).toBeNull();
    expect(api.overview).not.toHaveBeenCalled();
    expect(api.monthlyBudgetCharts).not.toHaveBeenCalled();
  });

  it("checks capabilities first when the actor changes and Rules opens after a rollback", async () => {
    const api = fakeApi();
    api.capabilities.mockImplementation(() => ok({ ...authorization, user: "alice" }));
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    await render(api, true, "alice");
    api.categories.mockClear();
    api.rules.mockClear();
    const checks = api.capabilities.mock.calls.length;
    api.capabilities.mockImplementation(() => fail(404, "budget_http_404"));
    await openSecondaryView("Categories and rules");
    expect(api.capabilities).toHaveBeenCalledTimes(checks + 1);
    expect(api.categories).not.toHaveBeenCalled();
    expect(api.rules).not.toHaveBeenCalled();
    expect(host.textContent).toBe("The server has changed — refresh the page");
  });

  it("opens Accounts from the header and scrolls to the devices panel", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    await render(api);
    expect(host.querySelector(".budget-devices")).toBeNull();
    const scrollSpy = vi.spyOn(Element.prototype, "scrollIntoView");
    scrollSpy.mockClear();
    await click(button("Devices (Vesta)"));
    expect(button("Accounts").getAttribute("aria-pressed")).toBe("true");
    expect(host.querySelector(".budget-devices")).not.toBeNull();
    expect(api.receiptDevices).toHaveBeenCalledTimes(1);
    expect(scrollSpy).toHaveBeenCalledWith({ behavior: "smooth", block: "start" });
  });

  it("renders the sign-in QR in Accounts when advertised, even without receipt device management", async () => {
    const api = fakeApi();
    const origin = "https://home.example";
    api.capabilities.mockImplementation(() => ok({
      ...authorization, own_budget: { ...authorization.own_budget, can_manage_devices: false },
    }));
    api.authFeatures.mockImplementation(() => ok({ auth_contract: 2, features: ["qr_login"], qr_origin: origin }));
    api.issueQrLoginCode.mockImplementation(() => ok({ qr_payload: `hestia-login:${origin}#1234567890123456789` }));
    await render(api);
    expect(api.receiptDevices).not.toHaveBeenCalled();
    expect(api.issueQrLoginCode).not.toHaveBeenCalled();
    await click(button("Show sign-in QR code"));
    expect(api.issueQrLoginCode).toHaveBeenCalledWith(origin);
    expect(host.querySelector('svg[aria-label="Sign-in QR code"]')?.getAttribute("viewBox")).toBe("-4 -4 41 41");
    await click(button("Close"));
    expect(host.querySelector('svg[aria-label="Sign-in QR code"]')).toBeNull();
  });

  it.each([
    { auth_contract: 2, features: ["device_exchange"], qr_origin: "https://home.example" },
    { auth_contract: 2, features: ["qr_login"], qr_origin: "https://alias.example" },
    { auth_contract: 1, features: ["qr_login"], qr_origin: "https://home.example" },
  ])("hides the sign-in control without a supported QR origin (%j)", async (features) => {
    const api = fakeApi();
    api.authFeatures.mockImplementation(() => ok(features));
    await render(api);
    expect(api.authFeatures).toHaveBeenCalled();
    expect(host.textContent).not.toContain("Show sign-in QR code");
    expect(api.issueQrLoginCode).not.toHaveBeenCalled();
  });

  it("clears Budget when QR issuance reports a different browser actor", async () => {
    const api = fakeApi();
    api.authFeatures.mockImplementation(() => ok({
      auth_contract: 2, features: ["qr_login"], qr_origin: "https://home.example",
    }));
    api.issueQrLoginCode.mockImplementation(() => fail(409, "budget_actor_changed"));
    await render(api);
    expect(host.textContent).toContain("Synthetic Current");
    await click(button("Show sign-in QR code"));
    expect(host.textContent).not.toContain("Synthetic Current");
    expect(host.textContent).not.toContain("Show sign-in QR code");
  });

  it("gates the quarantine tab on analytics, defaults to Monthly budget, and keeps Quarantine after Money flow", async () => {
    const api = fakeApi();
    await render(api);
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Quarantine")).toBe(false);
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Monthly budget")).toBe(false);
    expect(api.quarantine).not.toHaveBeenCalled();
    expect(api.monthlyBudgetCharts).not.toHaveBeenCalled();

    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    await click(button("Reload"));
    const primaryTabs = [...host.querySelectorAll(".budget-views button")].map((item) => item.textContent);
    expect(primaryTabs[0]).toBe("Monthly budget");
    expect(button("Monthly budget").getAttribute("aria-pressed")).toBe("true");
    expect(api.monthlyBudgetCharts).toHaveBeenCalledTimes(1);
    expect(primaryTabs).not.toContain("Quarantine");
    await click(moreToggle());
    const secondaryTabs = [...host.querySelectorAll(".budget-nav-more button")].map((item) => item.textContent);
    expect(secondaryTabs.indexOf("Quarantine")).toBe(secondaryTabs.indexOf("Money flow") + 1);
    expect(secondaryTabs.indexOf("Money flow")).toBe(secondaryTabs.indexOf("Forecast") + 1);
    expect(api.moneyFlow).not.toHaveBeenCalled();
    await click(button("Money flow"));
    expect(api.moneyFlow).toHaveBeenCalledWith(undefined);
    expect(button("Money flow").getAttribute("aria-pressed")).toBe("true");
    await click(moreToggle());
    await click(button("Quarantine"));
    expect(api.quarantine).toHaveBeenCalledWith(undefined);
    expect(host.textContent).toContain("All entries are included in totals.");
    expect(button("Quarantine").getAttribute("aria-pressed")).toBe("true");
    expect(moreToggle().getAttribute("aria-expanded")).toBe("false");

    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities }));
    await click(button("Reload"));
    expect(host.querySelector(".budget-views")).toBeNull();
    expect(host.textContent).not.toContain("All entries are included in totals.");
    expect(host.textContent).toContain("Synthetic Current ••0001");
  });

  it("opens Month transactions for the period and currency shown in Monthly budget", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.monthlyBudgetCharts.mockImplementation((_period, currency = "PLN") => ok(monthlyBudgetChartsOf({
      period: "2026-11",
      current_month: "2026-11",
      cutoff: "2026-11-22",
      currency,
      available_currencies: ["PLN", "EUR"],
      summary: { start_budget: "5000", spent: "320.5", remaining: "4679.5" },
    })));
    await render(api);
    expect(button("Monthly budget").getAttribute("aria-pressed")).toBe("true");
    expect(host.textContent).toContain("5,000.00 PLN");
    const currencySelect = host.querySelector<HTMLSelectElement>('.budget-month-dashboard select[name="currency"]');
    if (currencySelect === null) throw new Error("Monthly budget currency control missing");
    await act(async () => {
      currencySelect.value = "EUR";
      currencySelect.dispatchEvent(new Event("change", { bubbles: true }));
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).toContain("5,000.00 EUR");

    await click(button("View transactions"));
    expect(button("Month").getAttribute("aria-pressed")).toBe("true");
    expect(api.overview).toHaveBeenLastCalledWith("2026-11");
    expect(api.analyticsTransactions).toHaveBeenLastCalledWith("2026-11", { currency: "EUR", category: "", kind: "", query: "" });
    const transactionCurrency = host.querySelector<HTMLSelectElement>('select[name="currency"]');
    expect(transactionCurrency?.value).toBe("EUR");
    expect(transactionCurrency?.querySelectorAll('option[value="EUR"]')).toHaveLength(1);

    // Malformed server current_month falls back cleanly without breaking Month view navigation.
    await click(button("Monthly budget"));
    api.monthlyBudgetCharts.mockImplementation(() => ok(monthlyBudgetChartsOf({ period: "2026-10", cutoff: "2026-10-31", current_month: "invalid" })));
    await click(button("Reload"));
    await click(button("View transactions"));
    expect(button("Month").getAttribute("aria-pressed")).toBe("true");
  });

  it("asks about an income with the name of its bank, and reads the money again after the answer", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.monthlyBudgetCharts.mockImplementation(() => ok(monthlyBudgetChartsOf({
      income_suggestions: [incomeSuggestionOf({ account_id: "local-a" })] })));
    api.annotate.mockImplementation(() => ok({ annotation: annotationOf() }));
    await render(api);
    expect(host.querySelector(".budget-income-question")?.textContent).toContain("Synthetic Bank · Synthetic Current ••0001");
    const reads = () => ({ money: api.money.mock.calls.length, month: api.monthlyBudgetCharts.mock.calls.length,
      page: api.connections.mock.calls.length });
    const before = reads();
    await click(button("Leave as it is"));
    // Only these two show the change, so the rest of the page isn't read again.
    expect(reads()).toEqual({ money: before.money + 1, month: before.month + 1, page: before.page });
  });

  it("opens a closed month from Monthly budget with Next month enabled and without the in-progress notice", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.monthlyBudgetCharts.mockImplementation(() => ok(monthlyBudgetChartsOf({
      period: "2024-01",
      start: "2024-01-01",
      end: "2024-01-31",
      cutoff: "2024-01-31",
      current_month: "2024-02",
    })));
    await render(api);

    await click(button("View transactions"));
    expect(button("Month").getAttribute("aria-pressed")).toBe("true");
    expect(api.overview).toHaveBeenLastCalledWith("2024-01");
    expect(host.querySelector(".budget-month-nav h3")?.textContent).toBe("January 2024");
    const nextMonth = () => host.querySelector<HTMLButtonElement>('button[aria-label="Next month"]');
    expect(nextMonth()?.disabled).toBe(false);
    expect(host.textContent).not.toContain("This period is still in progress.");

    await click(nextMonth() as HTMLButtonElement);
    expect(api.overview).toHaveBeenLastCalledWith("2024-02");
    expect(host.querySelector(".budget-month-nav h3")?.textContent).toBe("February 2024");
    expect(nextMonth()?.disabled).toBe(true);
    expect(host.textContent).toContain("This period is still in progress.");
  });

  it("opens Month transactions filtered to the provisional rows when clicking View transactions on the provisional banner", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    const provRows = [
      entry("prov-1", { account_id: "acc-secret-a", booking_date: "2026-11-10", remittance_information: ["Synthetic Prov One"] }),
      entry("prov-2-dec", {
        account_id: "acc-secret-a",
        booking_date: "2026-12-02",
        transaction_date: "2026-11-29",
        remittance_information: ["Synthetic Prov Two Dec"],
        effective: { kind: "expense", category_id: "cat-food", source: "rule", rule_id: "rule-auto" },
      }),
      entry("prov-3-oct", {
        account_id: "acc-secret-a",
        booking_date: "2026-10-28",
        remittance_information: ["Synthetic Prov Three Oct"],
        transfer: { status: "review", decision_id: "d-1", candidate_count: 1, ambiguous: false },
      }),
      entry("prov-4", {
        account_id: "acc-secret-a",
        remittance_information: ["Synthetic Prov Four"],
        annotation: { version: 1, mode: "manual", category_id: null, kind: "excluded", stale: true },
      }),
    ];
    const novRows = [
      provRows[0] as typeof provRows[number],
      provRows[3] as typeof provRows[number],
      entry("clean-rule", { remittance_information: ["Synthetic Clean Rule"], effective: { kind: "expense", category_id: "cat-food", source: "rule", rule_id: "rule-exp" } }),
      entry("clean-manual", {
        remittance_information: ["Synthetic Clean Manual"],
        annotation: { version: 1, mode: "manual", category_id: "cat-food", kind: "expense", stale: false },
        effective: { kind: "expense", category_id: "cat-food", source: "manual", rule_id: null },
      }),
      entry("nov-extra-1", { remittance_information: ["Synthetic Nov Extra 1"] }),
      entry("nov-extra-2", { remittance_information: ["Synthetic Nov Extra 2"] }),
    ];
    const keys = [
      "acc-secret-a/prov-1",
      "acc-secret-a/prov-2-dec",
      "acc-secret-a/prov-3-oct",
      "acc-secret-a/prov-4",
    ];
    api.monthlyBudgetCharts.mockImplementation(() => ok(monthlyBudgetChartsOf({
      period: "2026-11",
      current_month: "2026-11",
      cutoff: "2026-11-22",
      currency: "PLN",
      coverage: {
        ledger_as_of: 1_795_345_200,
        stale_selected_accounts: 0,
        purchase_date_fallback_count: 0,
        pending_transfer_rows: 4,
        pending_row_keys: keys,
        pending_row_keys_truncated: false,
        transfer_scan_limited: false,
        provisional: true,
        has_activity: true,
      },
    })));
    api.transfers.mockImplementation((period) => ok(transfersOf(period, [])));
    api.analyticsTransactions.mockImplementation((period) => ok(entriesOf(period, novRows)));
    api.analyticsTransactionsByKeys.mockImplementation(() => ok(entriesOf("", provRows)));

    await render(api);
    for (const secret of [...keys, "acc-secret-a", "prov-2-dec", "prov-3-oct"]) {
      expect(host.textContent).not.toContain(secret);
    }
    const scrollSpy = vi.spyOn(Element.prototype, "scrollIntoView");
    const links = () => [...host.querySelectorAll("button")].filter((item) => item.textContent === "View transactions");
    expect(links()).toHaveLength(2);
    await click(links()[0] as HTMLButtonElement);

    expect(button("Month").getAttribute("aria-pressed")).toBe("true");
    expect(api.rules).not.toHaveBeenCalled();
    expect(api.analyticsTransactionsByKeys).toHaveBeenCalledWith({ row_keys: keys, currency: "PLN" });
    const provisionalToggle = host.querySelector<HTMLInputElement>('input[name="provisional"]');
    expect(provisionalToggle?.checked).toBe(true);
    expect(host.querySelector<HTMLSelectElement>('select[name="currency"]')?.value).toBe("PLN");
    expect(scrollSpy).toHaveBeenCalled();
    expect(scrollSpy.mock.instances).toContain(host.querySelector(".budget-entries"));

    const visibleTexts = () => [...host.querySelectorAll(".budget-entries .budget-entry-text")].map((item) => item.textContent);
    expect(visibleTexts()).toEqual([
      "Synthetic Prov One",
      "Synthetic Prov Two Dec",
      "Synthetic Prov Three Oct",
      "Synthetic Prov Four",
    ]);
    expect(host.querySelector(".budget-entries")?.textContent).toContain("4 entries");
    for (const secret of [...keys, "acc-secret-a", "prov-2-dec", "prov-3-oct"]) {
      expect(host.textContent).not.toContain(secret);
    }

    // Toggling the provisional checkbox loads all month entries via GET and re-enabling uses POST transactions-by-keys.
    if (provisionalToggle === null) throw new Error("missing provisional toggle");
    await click(provisionalToggle);
    expect(api.analyticsTransactions).toHaveBeenLastCalledWith("2026-11", { currency: "PLN", category: "", kind: "", query: "" });
    expect(visibleTexts()).toHaveLength(6);
    expect(host.querySelector(".budget-entries")?.textContent).toContain("6 entries");
    const toggledAgain = host.querySelector<HTMLInputElement>('input[name="provisional"]');
    if (toggledAgain === null) throw new Error("missing provisional toggle after uncheck");
    await click(toggledAgain);
    expect(api.analyticsTransactionsByKeys).toHaveBeenCalledTimes(2);
    expect(api.analyticsTransactionsByKeys).toHaveBeenLastCalledWith({ row_keys: keys, currency: "PLN" });
    expect(visibleTexts()).toHaveLength(4);

    // Returning to Monthly budget and opening the general View transactions link clears the provisional filter.
    await click(button("Monthly budget"));
    await click(links()[1] as HTMLButtonElement);
    expect(host.querySelector<HTMLInputElement>('input[name="provisional"]')).toBeNull();
    expect(host.querySelectorAll(".budget-transaction-table tbody tr")).toHaveLength(6);
  });

  it("offers Forecast after Mortgages only while analytics is enabled", async () => {
    const api = fakeApi();
    await render(api);
    expect(host.textContent).not.toContain("Forecast");
    expect(api.forecast).not.toHaveBeenCalled();

    api.connections.mockImplementationOnce(() => ok({ connections: [connection], capabilities: analysis }));
    await click(button("Reload"));
    await click(moreToggle());
    expect(button("Mortgages").nextElementSibling).toBe(button("Forecast"));
    // The month shows the server's own forecast, so it doesn't read this one.
    expect(api.forecast).not.toHaveBeenCalled();
    await click(button("Forecast"));
    expect(button("Forecast").getAttribute("aria-pressed")).toBe("true");
    expect(api.forecast).toHaveBeenCalledTimes(1);

    await click(button("Reload"));
    expect(host.textContent).not.toContain("Forecast");
    expect(host.textContent).toContain("Synthetic Current ••0001");
    expect(api.forecast).toHaveBeenCalledTimes(1);
  });

  it("opens a transaction's opaque account key in the rule editor", async () => {
    const api = fakeApi();
    const key = "d".repeat(64);
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.analyticsTransactions.mockImplementation((period) => ok(entriesOf(period, [
      entry("electricity", { account_id: "local-a", counterparty_account_key: key, counterparty_account: "PL** … 1234" }),
    ])));
    api.previewRule.mockImplementation(() => ok({ preview: {
      preview_id: "account-preview", affected_count: 1, expires_at: 2_000_000_000,
      examples: [{ account_id: "local-a", entry_reference: "electricity" }],
    } }));
    await render(api);
    await click(button("Month"));
    const details = host.querySelector<HTMLButtonElement>(".budget-entry-open");
    if (details === null) throw new Error("transaction details trigger missing");
    await click(details);
    await click(button("Create rule from recipient account"));
    expect(button("Categories and rules").getAttribute("aria-pressed")).toBe("true");
    const form = host.querySelector<HTMLFormElement>(".budget-rule-editor");
    expect(form?.querySelector<HTMLSelectElement>('select[name="field"]')?.value).toBe("counterparty_account");
    expect(form?.querySelector<HTMLSelectElement>('select[name="operator"]')?.value).toBe("equals");
    expect(form?.querySelector<HTMLInputElement>('input[name="value"]')?.value).toBe("PL** … 1234");
    await act(async () => { form?.requestSubmit(); await Promise.resolve(); });
    await settle();
    expect(api.previewRule).toHaveBeenCalledWith(expect.objectContaining({
      field: "counterparty_account", operator: "equals", value: "PL** … 1234", counterparty_account_key: key,
    }));
  });

  it("opens Spending and limits for the month selected in Month", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.monthlyBudgetCharts.mockImplementation((period) => ok(monthlyBudgetChartsOf({ period: period ?? "2026-11" })));

    await render(api);
    await click(button("View transactions"));
    const previousMonth = host.querySelector<HTMLButtonElement>('button[aria-label="Previous month"]');
    if (previousMonth === null) throw new Error("Previous month control missing");
    await click(previousMonth);
    expect(api.overview).toHaveBeenLastCalledWith("2026-10");

    await click(button("All categories and limits"));
    expect(button("Monthly budget").getAttribute("aria-pressed")).toBe("true");
    expect(api.monthlyBudgetCharts).toHaveBeenLastCalledWith("2026-10", "PLN", 6);
    expect(host.querySelector(".budget-month-dashboard h3")?.textContent).toBe("October 2026");
    expect(host.querySelector(".budget-month-dashboard")?.textContent).toContain("Spending and limits");
  });

  it("opens the uncategorised section from either overview chip and resets it on ordinary navigation", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.analyticsTransactions.mockImplementation((period) => ok(entriesOf(period, [entry("uncategorised")])));
    api.uncategorised.mockImplementation(() => ok({ groups: [{
      counterparty_key: "synthetic merchant", counterparty_name: "Synthetic Merchant",
      amounts: [{ amount: "2", currency: "PLN" }, { amount: "3", currency: "PLN" }], suggestion: null,
    }] }));
    const disclosure = () => [...host.querySelectorAll("summary")]
      .find((item) => item.textContent === "Uncategorised")?.closest("details");

    await render(api);
    await click(button("Month"));
    expect(api.uncategorised).not.toHaveBeenCalled();

    const chip = button("1 uncategorised transaction");
    expect(chip.textContent).toContain("Organise");
    await click(chip);
    expect(button("Categories and rules").getAttribute("aria-pressed")).toBe("true");
    expect(disclosure()?.open).toBe(true);
    expect(disclosure()?.textContent).toContain("Synthetic Merchant");
    expect(api.uncategorised).toHaveBeenCalledExactlyOnceWith();

    await click(button("Month"));
    await openSecondaryView("Categories and rules");
    expect(disclosure()?.open).toBe(false);
    expect(api.uncategorised).toHaveBeenCalledExactlyOnceWith();

    const transactionReads = api.analyticsTransactions.mock.calls.length;
    await openSecondaryView("Year");
    expect(api.analyticsTransactions).toHaveBeenCalledTimes(transactionReads);
    expect(api.uncategorised).toHaveBeenCalledExactlyOnceWith();
    await click(button("Organise uncategorised transactions"));
    expect(disclosure()?.open).toBe(true);
    expect(api.uncategorised).toHaveBeenCalledTimes(2);
  });

  it("switches between accounts and the month view", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    await render(api);
    await click(button("Month"));
    expect(api.overview).toHaveBeenCalledTimes(1);
    expect(host.querySelector(".budget-total")?.textContent).toContain("40.50 PLN");
    expect(host.textContent).not.toContain("Synthetic Current ••0001");
    expect(button("Month").getAttribute("aria-pressed")).toBe("true");
    await openSecondaryView("Categories and rules");
    expect(api.rules).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("No categories yet.");
    api.recurring.mockImplementation(() => ok(recurringOf([recurringHint({ label: "Synthetic Fiber" })])));
    await openSecondaryView("Recurring");
    expect(api.recurring).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("Synthetic Fiber");
    expect(button("Recurring").getAttribute("aria-pressed")).toBe("true");
    api.spendingLimits.mockImplementation((period) => ok(spendingLimitsOf(
      period, [spendingLimit()], [spendingLimitStatus({ period, name: "Synthetic Food" })])));
    await openSecondaryView("Spending limits");
    expect(api.spendingLimits).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("Synthetic Food");
    expect(button("Spending limits").getAttribute("aria-pressed")).toBe("true");
    await click(button("Open Categories and rules"));
    expect(button("Categories and rules").getAttribute("aria-pressed")).toBe("true");
    api.mortgages.mockImplementation(() => ok(mortgagesOf([mortgageSchedule()], [mortgageReminder()])));
    await openSecondaryView("Mortgages");
    expect(api.mortgages).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("Synthetic Home Loan");
    expect(button("Mortgages").getAttribute("aria-pressed")).toBe("true");
    api.inbox.mockImplementation(() => ok(inboxOf([inboxConsentItem()])));
    await click(button("Inbox"));
    expect(api.inbox).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("Synthetic Bank");
    expect(button("Inbox").getAttribute("aria-pressed")).toBe("true");
    await openSecondaryView("Accounts");
    expect(host.textContent).toContain("Synthetic Current ••0001");
    expect(host.querySelector(".budget-month")).toBeNull();
  });

  it.each([[401, "budget_http_401"], [403, "budget_forbidden"]])(
    "clears the whole budget when the quarantine read reports lost access (%s)", async (status, error) => {
      const api = fakeApi();
      api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
      api.quarantine.mockImplementation(() => fail(status, error));
      await render(api);
      expect(button("Monthly budget").getAttribute("aria-pressed")).toBe("true");
      await openSecondaryView("Quarantine");
      expect(host.textContent).toContain("Only the budget's owner");
      expect(host.querySelector(".budget-views")).toBeNull();
      expect(host.querySelector(".budget-entries")).toBeNull();
      expect(host.textContent).not.toContain("Synthetic Current");
    });

  it.each([[401, "budget_http_401"], [403, "budget_forbidden"]])(
    "clears loaded monthly budget data and the whole budget when monthlyBudgetCharts reports lost access (%s)", async (status, error) => {
      const api = fakeApi();
      api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
      api.monthlyBudgetCharts.mockImplementationOnce(() => ok(monthlyBudgetChartsOf({
        summary: { start_budget: "7777", spent: "111", remaining: "7666" },
      }))).mockImplementationOnce(() => fail(status, error));
      await render(api);
      expect(host.textContent).toContain("7,777.00 PLN");
      await click(button("Reload"));
      expect(host.textContent).toContain("Only the budget's owner");
      expect(host.textContent).not.toContain("7,777.00 PLN");
      expect(host.querySelector(".budget-views")).toBeNull();
    });

  it("clears the whole budget when the inbox read reports lost access", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.inbox.mockImplementation(() => fail(403, "budget_forbidden"));
    await render(api);
    await click(button("Inbox"));
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.querySelector(".budget-views")).toBeNull();
  });

  it("clears the whole budget when the mortgages read reports lost access", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.mortgages.mockImplementation(() => fail(403, "budget_forbidden"));
    await render(api);
    await openSecondaryView("Mortgages");
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.querySelector(".budget-views")).toBeNull();
  });

  it.each([[401, "budget_not_signed_in"], [403, "budget_forbidden"]])(
    "clears loaded forecast data and the whole budget when a forecast read returns %s", async (status, error) => {
      const api = fakeApi();
      const label = "Synthetic Forecast Commitment";
      const amount = "29.95";
      const total = forecastCurrencyTotal({ total: amount, scheduled_total: amount });
      const data = forecastOf();
      const months = data.months.map((month) => month.month === data.start_month ? {
        ...month, currencies: [total], items: [forecastItem({ label, amount })],
      } : month);
      api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
      api.forecast.mockImplementation(() => ok({ ...data, totals: [total], months }));
      await render(api);
      await openSecondaryView("Forecast");
      expect(host.textContent).toContain(label);
      expect(host.textContent).toContain(`${amount} PLN`);

      api.forecast.mockImplementationOnce(() => fail(status, error));
      await click(button("Reload"));
      expect(api.forecast).toHaveBeenCalledTimes(2);
      expect(host.textContent).toContain("Only the budget's owner");
      expect(host.textContent).not.toContain(label);
      expect(host.textContent).not.toContain(`${amount} PLN`);
      expect(host.querySelector(".budget-views")).toBeNull();
    },
  );

  it("clears the whole budget when the spending limits read reports lost access", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.spendingLimits.mockImplementation(() => fail(401, "budget_http_401"));
    await render(api);
    await openSecondaryView("Spending limits");
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.querySelector(".budget-views")).toBeNull();
  });

  it("clears the whole budget when the recurring read reports lost access", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.recurring.mockImplementation(() => fail(403, "budget_forbidden"));
    await render(api);
    await openSecondaryView("Recurring");
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.querySelector(".budget-views")).toBeNull();
  });

  it("clears everything when the month read reports lost access, and reopens on accounts", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    await render(api);
    api.overview.mockImplementation(() => fail(401, "budget_http_401"));
    await click(button("Month"));
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("PLN");
    api.overview.mockImplementation((period) => ok(overviewOf(period)));
    await click(button("Reload"));
    expect(host.textContent).toContain("Synthetic Current ••0001");
    expect(host.querySelector(".budget-month")).toBeNull();
  });

  it("opens a month chosen in the year view", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.overview.mockImplementation((period) => ok(period.length === 4
      ? overviewOf(period, { months: [{ month: `${period}-01`, currencies: overviewOf(period).currencies }] })
      : overviewOf(period)));
    await render(api);
    await openSecondaryView("Year");
    const year = String(new Date().getFullYear());
    expect(api.overview).toHaveBeenLastCalledWith(year);
    const open = host.querySelector<HTMLButtonElement>(".budget-year button");
    if (open === null) throw new Error("month link missing");
    await click(open);
    expect(api.overview).toHaveBeenLastCalledWith(`${year}-01`);
    expect(button("Month").getAttribute("aria-pressed")).toBe("true");
  });

  it("falls back to accounts when a reload withdraws the capability", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    await render(api);
    await click(button("Month"));
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities }));
    await click(button("Reload"));
    expect(host.querySelector(".budget-views")).toBeNull();
    expect(host.textContent).toContain("Synthetic Current ••0001");
  });
});

describe("receipts tab & capability gate", () => {
  const withAnalytics = { ...capabilities, analytics: true };

  function fakeReceiptsApi(): ReceiptsApi {
    return {
      receiptsList: vi.fn<ReceiptsApi["receiptsList"]>(() => ok({
        receipts: [{
          receipt_id: "11111111-1111-4111-8111-111111111111",
          status: "needs_review",
          document_kind: "receipt",
          source_kind: "local_ocr",
          receipt_kind: "purchase",
          receipt_date: "2026-11-14",
          receipt_time: null,
          raw_shop_name: "Tab Integration Market",
          raw_nip: null,
          shop_id: null,
          chain_key: null,
          total_amount: "19.50",
          currency: "PLN",
          payment_method: "card",
          math_delta: "0",
          linked: false,
          linked_account_id: null,
          linked_entry_ref: null,
          version: 1,
          image_available: false,
          image_expires_at: null,
          raw_text_expires_at: null,
          invoice_number: null,
          due_date: null,
          import_expires_at: null,
          forwarded_manually: false,
          forwarded_sender_domain: null,
          gateway: null,
          gateway_status: null,
          fee_amount: null,
          payee_host: null,
          evidence_for_receipt_id: null,
          has_document: true,
          card_last4: null,
          created_at: 1_700_000_000,
          updated_at: 1_700_000_000,
        }],
        next_cursor: null,
      })),
      receiptsSearch: vi.fn<ReceiptsApi["receiptsSearch"]>(() => ok({ receipts: [], next_cursor: null })),
      receiptDetail: vi.fn<ReceiptsApi["receiptDetail"]>(() => ok({
        receipt: {
          receipt_id: "11111111-1111-4111-8111-111111111111",
          status: "needs_review",
          document_kind: "receipt",
          source_kind: "local_ocr",
          receipt_kind: "purchase",
          receipt_date: "2026-11-14",
          receipt_time: null,
          raw_shop_name: "Tab Integration Market",
          raw_nip: null,
          shop_id: null,
          chain_key: null,
          total_amount: "19.50",
          currency: "PLN",
          payment_method: "card",
          math_delta: "0",
          linked: false,
          linked_account_id: null,
          linked_entry_ref: null,
          version: 1,
          image_available: false,
          image_expires_at: null,
          raw_text_expires_at: null,
          invoice_number: null,
          due_date: null,
          import_expires_at: null,
          forwarded_manually: false,
          forwarded_sender_domain: null,
          gateway: null,
          gateway_status: null,
          fee_amount: null,
          payee_host: null,
          evidence_for_receipt_id: null,
          has_document: true,
          card_last4: null,
          created_at: 1_700_000_000,
          updated_at: 1_700_000_000,
          payment_evidence: [],
          lines: [{
            line_no: 1,
            line_kind: "item",
            raw_name: "Synthetic Grocery",
            raw_name_key: "synthetic grocery",
            ptu_code: "A",
            quantity: "1",
            raw_unit: "szt",
            unit_price_raw: "19.50",
            gross_line_total: "19.50",
            discount_amount: "0",
            net_line_total: "19.50",
          }],
        },
        candidates: [],
      })),
      receiptImage: vi.fn<ReceiptsApi["receiptImage"]>(),
      confirmReceipt: vi.fn<ReceiptsApi["confirmReceipt"]>(),
      deleteReceipt: vi.fn<ReceiptsApi["deleteReceipt"]>(),
    };
  }

  async function renderWithReceipts(
    api: ReturnType<typeof fakeApi>,
    rApi: ReceiptsApi,
    principal?: string | null,
  ): Promise<void> {
    await act(async () => {
      root.render(principal === undefined
        ? <Budget active api={api} receiptsApi={rApi} pollMs={5} />
        : <Budget active api={api} receiptsApi={rApi} pollMs={5} principal={principal} />);
      await Promise.resolve();
    });
    await settle();
  }

  it("gates Receipts independently of analytics, hiding only on stored_reads=false or receipts=false", async () => {
    const api = fakeApi();
    const rApi = fakeReceiptsApi();

    // 1. analytics=false, stored_reads=true -> analytics tabs remain absent, but Receipts header toggle works.
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities }));
    await renderWithReceipts(api, rApi);
    expect(host.querySelector(".budget-views")).toBeNull();
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Receipts and documents")).toBe(true);
    await click(button("Receipts and documents"));
    expect(rApi.receiptsList).toHaveBeenCalledWith({
      limit: 50,
      statuses: ["imported", "needs_review", "draft"],
    });
    expect(host.textContent).toContain("Tab Integration Market");

    // 2. receipts=false (or stored_reads=false) hides Receipts even when analytics=true.
    api.connections.mockImplementation(() => ok({
      connections: [connection],
      capabilities: { ...withAnalytics, receipts: false } as never,
    }));
    await click(button("Reload"));
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Receipts and documents")).toBe(false);
    expect(host.textContent).not.toContain("Tab Integration Market");

    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...withAnalytics, stored_reads: false } }));
    await click(button("Reload"));
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Receipts and documents")).toBe(false);

    // 3. own_budget.can_use_receipts=false hides Receipts even when analytics=true and stored_reads=true.
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));
    api.capabilities.mockImplementation(() => ok({
      ...authorization,
      own_budget: { ...authorization.own_budget, can_use_receipts: false },
    }));
    await click(button("Reload"));
    expect(host.querySelector(".budget-views")).not.toBeNull();
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Receipts and documents")).toBe(false);

    // 4. analytics=true, stored_reads=true, can_use_receipts=true restores Receipts inside .budget-views.
    api.capabilities.mockImplementation(() => ok(authorization));
    await click(button("Reload"));
    expect(host.querySelector(".budget-views")).not.toBeNull();
    await click(button("Receipts and documents"));
    expect(host.textContent).toContain("Tab Integration Market");
  });

  it.each([true, false])("opens a linked expense document only with current receipt access (%s)", async (keepMatch) => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));
    api.analyticsTransactions.mockImplementation((period) => ok(entriesOf(period, [entry("linked-receipt", { account_id: "local-a" })])));
    const caps = (match: boolean) => ok({
      ...authorization,
      own_budget: {
        ...authorization.own_budget,
        permissions: ["budget.view", "budget.receipts.view", ...(match ? ["budget.receipts.match"] : [])],
      },
    });
    api.capabilities.mockImplementation(() => caps(true));
    const rApi = fakeReceiptsApi();
    const fixture = await rApi.receiptDetail("seed");
    if (!fixture.ok) throw new Error("receipt fixture unavailable");
    const receipt = {
      ...fixture.data.receipt, status: "confirmed", linked: true,
      linked_account_id: "local-a", linked_entry_ref: "ab".repeat(32),
    } as const;
    vi.mocked(rApi.receiptsList).mockImplementation((request) => ok({
      receipts: request?.linked === true ? [receipt] : [],
      next_cursor: null,
    }));
    vi.mocked(rApi.receiptDetail).mockImplementation(() => ok({ receipt, candidates: [] }));
    vi.mocked(rApi.receiptDetail).mockClear();
    vi.stubGlobal("crypto", { subtle: { digest: () => Promise.resolve(new Uint8Array(32).fill(0xab).buffer) } });
    try {
      await renderWithReceipts(api, rApi, "owner");
      await click(button("Month"));
      const expense = host.querySelector<HTMLButtonElement>(".budget-entry-open");
      if (expense === null) throw new Error("missing expense details button");
      await click(expense);
      const open = host.querySelector<HTMLButtonElement>(".budget-entry-documents button");
      if (open === null) throw new Error("missing receipt details button");

      api.capabilities.mockImplementation(() => caps(keepMatch));
      await click(open);
      expect(button("Receipts and documents").getAttribute("aria-pressed")).toBe("true");
      if (keepMatch) {
        expect(rApi.receiptDetail).toHaveBeenCalledWith(receipt.receipt_id);
        expect(host.querySelector('[role="dialog"]')?.textContent).toContain("Synthetic Grocery");
        await click(button("Close"));
      } else {
        expect(rApi.receiptDetail).not.toHaveBeenCalled();
      }
      expect(host.querySelector('[role="dialog"]')).toBeNull();
      api.capabilities.mockImplementation(() => caps(true));
      await click(button("Month"));
      vi.mocked(rApi.receiptDetail).mockClear();
      await click(button("Receipts and documents"));
      expect(rApi.receiptDetail).not.toHaveBeenCalled();
      expect(host.querySelector('[role="dialog"]')).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it.each([true, false])("gates the owner bulk-preview action on the match grant (%s)", async (match) => {
    const preview = vi.fn<Required<BudgetApi>["receiptsBulkPreview"]>(() => ok({ rows: [], truncated: false }));
    const api = { ...fakeApi(), receiptsBulkPreview: preview };
    api.capabilities.mockImplementation(() => ok({
      ...authorization,
      own_budget: {
        ...authorization.own_budget,
        permissions: ["budget.receipts.view", "budget.receipts.add", ...(match ? ["budget.receipts.match"] : [])],
      },
    }));

    await render(api, true, "owner");
    await click(button("Receipts and documents"));
    expect(preview).not.toHaveBeenCalled();
    if (match) {
      await click(button("Confirm certain matches"));
      expect(preview).toHaveBeenCalledOnce();
      expect(host.querySelector('[role="dialog"]')?.textContent).toContain("No certain matches to confirm.");
    } else {
      expect(host.textContent).not.toContain("Confirm certain matches");
    }
    expect(api.confirmReceipt).not.toHaveBeenCalled();
  });

  it("loads a receipt group and submits its unlink request through the Budget receipt adapter", async () => {
    const api = { ...fakeApi(), unlinkReceiptGroup: vi.fn<Required<BudgetApi>["unlinkReceiptGroup"]>() };
    const receiptId = "11111111-1111-4111-8111-111111111111";
    const seed = await fakeReceiptsApi().receiptDetail(receiptId);
    if (!seed.ok) throw new Error("receipt fixture unavailable");
    const group = {
      group_id: "22222222-2222-4222-8222-222222222222",
      group_status: "confirmed",
      group_version: 3,
      member_count: 2,
      fee_amount: null,
      evidence_receipt_id: null,
    } as const;
    const receipt = { ...seed.data.receipt, status: "confirmed", linked: true, link_group: group } as const;
    const sibling = { ...receipt, receipt_id: "33333333-3333-4333-8333-333333333333", raw_shop_name: "Synthetic Group Peer" };
    api.receiptsList.mockResolvedValue({ ok: true, data: { receipts: [receipt], next_cursor: null } });
    api.receiptDetail.mockResolvedValue({ ok: true, data: { receipt, candidates: [] } });
    api.fetchReceiptLinkGroupDetail.mockResolvedValue({
      ok: true,
      data: { group, members: [receipt, sibling], evidence: null, linked_account_id: null, linked_entry_ref: null },
    });
    api.unlinkReceiptGroup.mockImplementation(() => fail(409, "budget_receipt_conflict"));

    await render(api, true, "owner");
    await click(button("Receipts and documents"));
    expect(host.textContent).toContain("Grouped (2)");
    expect(api.fetchReceiptLinkGroupDetail).not.toHaveBeenCalled();
    await click(button("Details"));
    expect(api.fetchReceiptLinkGroupDetail).toHaveBeenCalledExactlyOnceWith(group.group_id);
    expect(host.querySelector('[aria-label="Documents in group"]')?.textContent).toContain("Synthetic Group Peer");
    await click(button("Unlink group"));
    expect(api.unlinkReceiptGroup).toHaveBeenCalledExactlyOnceWith({ group_id: group.group_id, expected_version: 3 });
    expect(host.textContent).toContain("This document was modified elsewhere.");
  });

  it("opens and submits the receipt group builder from the allowed Budget receipts screen", async () => {
    const api = {
      ...fakeApi(),
      receiptGroupCandidates: vi.fn<Required<BudgetApi>["receiptGroupCandidates"]>(),
      linkReceiptGroup: vi.fn<Required<BudgetApi>["linkReceiptGroup"]>(),
    };
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));
    const receiptId = "11111111-1111-4111-8111-111111111111";
    const seed = await fakeReceiptsApi().receiptDetail(receiptId);
    if (!seed.ok) throw new Error("receipt fixture unavailable");
    const receipt = { ...seed.data.receipt, status: "confirmed" } as const;
    const sibling = { ...receipt, receipt_id: "22222222-2222-4222-8222-222222222222", raw_shop_name: "Synthetic Group Peer" };
    const transaction = {
      account_id: "local-a", entry_reference: "b".repeat(64), candidate_token: "synthetic-token",
      amount: "39.00", currency: "PLN", credit_debit_indicator: "DBIT",
      booking_date: receipt.receipt_date, value_date: null, transaction_date: null,
      merchant_token_hit: false, match_strength: "none", date_distance: 0, evidence_fingerprint: "synthetic-fingerprint",
    } as const;
    api.receiptsList.mockResolvedValue({ ok: true, data: { receipts: [receipt, sibling], next_cursor: null } });
    api.receiptDetail.mockResolvedValue({ ok: true, data: { receipt, candidates: [] } });
    api.receiptGroupCandidates.mockImplementation(() => ok({
      anchor_receipt_id: receiptId, transactions: [transaction], proposals: [],
      eligible_receipts: [receipt, sibling], eligible_evidence: [],
    }));
    api.linkReceiptGroup.mockImplementation(() => ok({
      ok: true,
      group: { group_id: "33333333-3333-4333-8333-333333333333", group_version: 1, group_status: "confirmed",
        member_count: 2, fee_amount: null, evidence_receipt_id: null },
      members: [receipt, sibling], evidence: null,
      linked_account_id: transaction.account_id, linked_entry_ref: transaction.entry_reference,
    }));

    await render(api, true, "owner");
    await click(button("Receipts and documents"));
    await click(button("Details"));
    await click(button("Group with other receipts"));
    expect(api.receiptGroupCandidates).toHaveBeenCalledExactlyOnceWith(receiptId);

    const builder = host.querySelector('[role="dialog"].budget-receipt-group-modal');
    const choice = builder?.querySelector<HTMLInputElement>('input[name="group_tx_choice"]');
    if (builder == null || choice == null) throw new Error("receipt group transaction choice missing");
    await click(choice);
    const members = [...builder.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
    expect(members).toHaveLength(2);
    for (const member of members) await click(member);
    await click(button("Confirm group link"));
    expect(api.linkReceiptGroup).toHaveBeenCalledExactlyOnceWith({
      link: { account_id: transaction.account_id, entry_reference: transaction.entry_reference,
        candidate_token: transaction.candidate_token },
      members: [
        { receipt_id: receiptId, expected_version: receipt.version },
        { receipt_id: sibling.receipt_id, expected_version: sibling.version },
      ],
    });
    expect(host.textContent).toContain("Receipt group linked.");
  });

  it("keeps Budget intact on 404 disabled, but clears all Budget on unmounted 401/403 from a receipt read", async () => {
    const api = fakeApi();
    const rApi = fakeReceiptsApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));
    vi.mocked(rApi.receiptsList).mockImplementationOnce(() => fail(404, "budget_receipts_disabled"));

    await renderWithReceipts(api, rApi);
    await click(button("Receipts and documents"));
    expect(host.textContent).toContain("Receipts are disabled on this server");
    expect(host.querySelector(".budget-views")).not.toBeNull();

    // Start slow receipt read, switch to Accounts before it returns 401, and verify barrier still clears Budget.
    const slowRead = deferred<Loaded<ReceiptsApi["receiptsList"]>>();
    vi.mocked(rApi.receiptsList).mockImplementationOnce(() => slowRead.promise);
    await openSecondaryView("Accounts");
    await click(button("Receipts and documents"));
    await openSecondaryView("Accounts");
    expect(host.textContent).toContain("Synthetic Current");

    await act(async () => {
      slowRead.settle({ ok: false, status: 401, error: "budget_http_401" });
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Synthetic Current");
    expect(host.querySelector(".budget-views")).toBeNull();
  });

  it("keeps Budget and Receipts intact on 403 budget_receipt_gmail_mailbox_mismatch from Gmail retry", async () => {
    const api = fakeApi();
    const rApi = fakeReceiptsApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));
    rApi.receiptsGmailStatus = vi.fn(() => ok({
      enabled: true, configured: true, grant_status: "active" as const, grant_generation: 1, version: 1,
      sync_phase: "idle" as const, attention: null, last_sync_at: 1_700_000_000, next_sync_at: 1_700_003_600,
      backoff_until: 0, failures: 0, last_http_status: null, last_error: null, pending_imported_count: 1,
      batch_processed_count: 0, parse_failed_reasons: { other: 1 },
      google_revoke_url: "https://myaccount.google.com/linkedapps" as const,
      google_revoke_affects_calendar_sync: true as const,
    }));
    rApi.receiptsGmailSync = vi.fn(() => Promise.resolve({ ok: false as const, status: 403, error: "budget_receipt_gmail_mailbox_mismatch" }));

    await renderWithReceipts(api, rApi, "owner");
    await click(button("Receipts and documents"));
    expect(host.textContent).toContain("Tab Integration Market");
    await click(button("Retry parsing"));
    await settle();
    expect(host.textContent).toContain("Tab Integration Market");
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(host.querySelector(".budget-views")).not.toBeNull();
  });

  it("hides only Receipts and refreshes capabilities on receipt 403 while keeping ledger intact for budget.view, and restores when capabilities recover", async () => {
    const api = fakeApi();
    const rApi = fakeReceiptsApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));
    await renderWithReceipts(api, rApi, "owner");
    await click(button("Receipts and documents"));
    expect(host.textContent).toContain("Tab Integration Market");

    // 1. Listing 403 when capability refresh now revokes can_use_receipts hides only Receipts; ledger stays intact.
    await openSecondaryView("Accounts");
    const listCallsBefore403 = vi.mocked(rApi.receiptsList).mock.calls.length;
    vi.mocked(rApi.receiptsList).mockImplementationOnce(() => fail(403, "budget_forbidden"));
    api.capabilities
      .mockImplementationOnce(() => ok(authorization))
      .mockImplementation(() => ok({
        ...authorization,
        own_budget: { ...authorization.own_budget, can_use_receipts: false },
      }));
    await click(button("Receipts and documents"));
    expect(host.textContent).toContain("Synthetic Current");
    expect(host.textContent).not.toContain("Tab Integration Market");
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Receipts and documents")).toBe(false);
    expect(vi.mocked(rApi.receiptsList).mock.calls).toHaveLength(listCallsBefore403 + 1);

    // 2. Subsequent capability refresh on focus restores Receipts based on new capabilities.
    api.capabilities.mockImplementation(() => ok(authorization));
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      await Promise.resolve();
    });
    await settle();
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Receipts and documents")).toBe(true);
    expect(host.textContent).toContain("Tab Integration Market");

    // 3. Transient listing 403 when capabilities still report can_use_receipts=true marks receipts unavailable without looping,
    //    then Reload (confirming can_use_receipts=true even with unchanged capabilities) clears receiptUnavailable & remounts panel.
    await openSecondaryView("Accounts");
    const callsBeforeForbiddenLoop = vi.mocked(rApi.receiptsList).mock.calls.length;
    vi.mocked(rApi.receiptsList).mockImplementationOnce(() => fail(403, "budget_origin_required"));
    await click(button("Receipts and documents"));
    await settle(20);
    expect(vi.mocked(rApi.receiptsList).mock.calls).toHaveLength(callsBeforeForbiddenLoop + 1);
    expect(host.textContent).toContain("Synthetic Current");
    expect(host.textContent).not.toContain("Tab Integration Market");
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Receipts and documents")).toBe(false);

    // Reload with unchanged can_use_receipts=true clears receiptUnavailable and remounts Receipts panel immediately.
    await click(button("Reload"));
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Receipts and documents")).toBe(true);
    expect(host.textContent).toContain("Tab Integration Market");

    // Search 403 is recovered by focus capability refresh with unchanged can_use_receipts=true too.
    const setSearchInput = (text: string) => {
      const searchQuery = host.querySelector<HTMLInputElement>('input[name="query"]');
      if (searchQuery === null) throw new Error("receipt search input missing");
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(searchQuery, text);
      searchQuery.dispatchEvent(new Event("input", { bubbles: true }));
    };
    vi.mocked(rApi.receiptsSearch).mockImplementationOnce(() => fail(403, "budget_forbidden"));
    await act(async () => {
      setSearchInput("Tab");
      await Promise.resolve();
    });
    await act(async () => {
      host.querySelector<HTMLFormElement>(".budget-range")?.requestSubmit();
      await Promise.resolve();
    });
    await settle();
    expect(rApi.receiptsSearch).toHaveBeenCalledTimes(1);
    expect(host.textContent).not.toContain("Tab Integration Market");
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).toContain("Tab Integration Market");

    // 4. Delayed 403 from an earlier receipt panel epoch is ignored after the panel recovers.
    const delayedOldRead = deferred<Loaded<ReceiptsApi["receiptDetail"]>>();
    vi.mocked(rApi.receiptDetail).mockImplementationOnce(() => delayedOldRead.promise);
    await click(button("Details"));
    // Trigger search 403 -> focus recovery while delayedOldRead is still in flight.
    vi.mocked(rApi.receiptsSearch).mockImplementationOnce(() => fail(403, "budget_forbidden"));
    await act(async () => {
      setSearchInput("Tab");
      await Promise.resolve();
    });
    await act(async () => {
      host.querySelector<HTMLFormElement>(".budget-range")?.requestSubmit();
      await Promise.resolve();
    });
    await settle();
    expect(rApi.receiptsSearch).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain("Tab Integration Market");
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).toContain("Tab Integration Market");
    await act(async () => {
      delayedOldRead.settle({ ok: false, status: 403, error: "budget_forbidden" });
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).toContain("Tab Integration Market");
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Receipts and documents")).toBe(true);

    // 5. Non-listing receipt 403 (confirm) keeps Receipts accessible if refreshed capabilities still allow can_use_receipts=true,
    //    and clears the entire ledger if refreshed capabilities now deny can_view / return 401.
    await click(button("Details"));
    vi.mocked(rApi.confirmReceipt).mockImplementationOnce(() => fail(403, "budget_forbidden"));
    await click(button("Confirm receipt"));
    expect(host.textContent).toContain("Tab Integration Market");
    expect(host.textContent).not.toContain("Only the budget's owner");

    vi.mocked(rApi.confirmReceipt).mockImplementationOnce(() => fail(403, "budget_forbidden"));
    api.capabilities.mockImplementationOnce(() => fail(401, "budget_http_401"));
    await click(button("Details"));
    await click(button("Confirm receipt"));
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.querySelector(".budget-views")).toBeNull();
  });

  it("unmounts previous actor drawer on principal switch, re-authorizes view opening via capabilities, and clears receipt state on focus/visibilitychange", async () => {
    const api = fakeApi();
    const rApi = fakeReceiptsApi();
    api.capabilities.mockImplementation(() => ok({ ...authorization, user: "alice" }));
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));

    await renderWithReceipts(api, rApi, "alice");
    const capCallsBeforeOpen = api.capabilities.mock.calls.length;
    await click(button("Receipts and documents"));
    expect(api.capabilities.mock.calls.length).toBeGreaterThan(capCallsBeforeOpen);
    await click(button("Details"));
    expect(host.querySelector('[role="dialog"]')).not.toBeNull();

    // Switching principal prop unmounts alice's drawer and resets cleanly to bob before issuing receipt requests.
    const listCallsBeforeBob = vi.mocked(rApi.receiptsList).mock.calls.length;
    api.capabilities.mockImplementation(() => ok({ ...authorization, user: "bob" }));
    await renderWithReceipts(api, rApi, "bob");
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(host.textContent).toContain("Synthetic Current");
    expect(vi.mocked(rApi.receiptsList).mock.calls).toHaveLength(listCallsBeforeBob);

    // If authorizeView sees revoked can_use_receipts on clicking Receipts, Receipts never opens or fetches.
    api.capabilities.mockImplementationOnce(() => ok({
      ...authorization,
      user: "bob",
      own_budget: { ...authorization.own_budget, can_use_receipts: false },
    }));
    await click(button("Receipts and documents"));
    expect(vi.mocked(rApi.receiptsList).mock.calls).toHaveLength(listCallsBeforeBob);
    expect([...host.querySelectorAll("button")].some((item) => item.textContent === "Receipts and documents")).toBe(false);

    // Restore capability; if authorizeView sees actor change on opening Receipts, Budget clears and never fetches receipts.
    api.capabilities.mockImplementation(() => ok({ ...authorization, user: "owner" }));
    await renderWithReceipts(api, rApi, "owner");
    const listCallsBeforeDenied = vi.mocked(rApi.receiptsList).mock.calls.length;
    api.capabilities.mockImplementationOnce(() => fail(409, "budget_actor_changed"));
    await click(button("Receipts and documents"));
    expect(vi.mocked(rApi.receiptsList).mock.calls).toHaveLength(listCallsBeforeDenied);
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.querySelector(".budget-views")).toBeNull();

    // Focus and visibilitychange revalidate capabilities and clear receipt state at once if actor changed.
    api.capabilities.mockImplementation(() => ok({ ...authorization, user: "owner" }));
    await click(button("Reload"));
    vi.mocked(rApi.receiptsList).mockImplementationOnce(() => ok({
      receipts: [{
        receipt_id: "33333333-3333-4333-8333-333333333333",
        status: "needs_review",
        document_kind: "receipt",
        source_kind: "local_ocr",
        receipt_kind: "purchase",
        receipt_date: "2026-11-14",
        receipt_time: null,
        raw_shop_name: "Focus Check Store",
        raw_nip: null,
        shop_id: null,
        chain_key: null,
        total_amount: "11.00",
        currency: "PLN",
        payment_method: "card",
        math_delta: "0",
        linked: false,
        linked_account_id: null,
        linked_entry_ref: null,
        version: 1,
        image_available: false,
        image_expires_at: null,
        raw_text_expires_at: null,
        invoice_number: null,
        due_date: null,
        import_expires_at: null,
        forwarded_manually: false,
        forwarded_sender_domain: null,
        gateway: null,
        gateway_status: null,
        fee_amount: null,
        payee_host: null,
        evidence_for_receipt_id: null,
        has_document: true,
        card_last4: null,
        created_at: 1_700_000_000,
        updated_at: 1_700_000_000,
      }],
      next_cursor: "owner-cur-focus",
    }));
    await click(button("Receipts and documents"));
    expect(host.textContent).toContain("Focus Check Store");

    api.capabilities.mockImplementationOnce(() => fail(409, "budget_actor_changed"));
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).not.toContain("Focus Check Store");
    expect(host.textContent).toContain("Only the budget's owner");

    // visibilitychange clears when becoming visible with denied actor, ignores hidden transitions.
    api.capabilities.mockImplementation(() => ok({ ...authorization, user: "owner" }));
    await click(button("Reload"));
    await click(button("Receipts and documents"));
    const capCallsBeforeHidden = api.capabilities.mock.calls.length;
    const visSpy = vi.spyOn(document, "visibilityState", "get");
    try {
      visSpy.mockReturnValue("hidden");
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
        await Promise.resolve();
      });
      expect(api.capabilities.mock.calls).toHaveLength(capCallsBeforeHidden);

      visSpy.mockReturnValue("visible");
      api.capabilities.mockImplementationOnce(() => fail(401, "budget_http_401"));
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
        await Promise.resolve();
      });
      await settle();
      expect(host.textContent).toContain("Only the budget's owner");
      expect(host.querySelector(".budget-views")).toBeNull();
    } finally {
      visSpy.mockRestore();
    }
  });

  it("keeps receipt mutation locks across Accounts <-> Receipts switches until settled", async () => {
    const api = fakeApi();
    const rApi = fakeReceiptsApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));
    const pendingConfirm = deferred<Loaded<ReceiptsApi["confirmReceipt"]>>();
    vi.mocked(rApi.confirmReceipt).mockImplementationOnce(() => pendingConfirm.promise);

    await renderWithReceipts(api, rApi);
    await click(button("Receipts and documents"));
    await click(button("Details"));
    await click(button("Confirm receipt"));
    expect(rApi.confirmReceipt).toHaveBeenCalledTimes(1);

    // Leave Receipts to Accounts, then return -> lock survives unmount and still blocks re-submit.
    await openSecondaryView("Accounts");
    await click(button("Receipts and documents"));
    expect(host.textContent).toContain("Confirming…");
    await click(button("Details"));
    expect(button("Confirming…").disabled).toBe(true);
    const form = host.querySelector<HTMLFormElement>("form.budget-receipt-confirm");
    await act(async () => {
      form?.requestSubmit();
      await Promise.resolve();
    });
    expect(rApi.confirmReceipt).toHaveBeenCalledTimes(1);

    await act(async () => {
      pendingConfirm.settle({
        ok: true,
        data: {
          ok: true,
          receipt: {
            receipt_id: "11111111-1111-4111-8111-111111111111",
            status: "confirmed",
            document_kind: "receipt",
            source_kind: "local_ocr",
            receipt_kind: "purchase",
            receipt_date: "2026-11-14",
            receipt_time: null,
            raw_shop_name: "Tab Integration Market",
            raw_nip: null,
            shop_id: null,
            chain_key: null,
            total_amount: "19.50",
            currency: "PLN",
            payment_method: "card",
            math_delta: "0",
            linked: false,
            linked_account_id: null,
            linked_entry_ref: null,
            version: 2,
            image_available: false,
            image_expires_at: null,
            raw_text_expires_at: null,
            invoice_number: null,
            due_date: null,
            import_expires_at: null,
            forwarded_manually: false,
            forwarded_sender_domain: null,
            gateway: null,
            gateway_status: null,
            fee_amount: null,
            payee_host: null,
            evidence_for_receipt_id: null,
            has_document: true,
            card_last4: null,
            created_at: 1_700_000_000,
            updated_at: 1_700_000_000,
            lines: [],
            payment_evidence: [],
          },
        },
      });
      await Promise.resolve();
    });
    await settle();
    expect(button("Confirm receipt").disabled).toBe(false);
  });

  it("delivers in-flight confirm settlement and reloads list on recovered panel when a concurrent read 403 bumps receiptEpoch", async () => {
    const api = fakeApi();
    const rApi = fakeReceiptsApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));
    const baseRow = {
      receipt_id: "11111111-1111-4111-8111-111111111111",
      status: "needs_review" as const,
      document_kind: "receipt" as const,
      source_kind: "local_ocr" as const,
      receipt_kind: "purchase" as const,
      receipt_date: "2026-11-14",
      receipt_time: null,
      raw_shop_name: "Tab Integration Market",
      raw_nip: null,
      shop_id: null,
      chain_key: null,
      total_amount: "19.50",
      currency: "PLN",
      payment_method: "card",
      math_delta: "0",
      linked: false,
      linked_account_id: null,
      linked_entry_ref: null,
      version: 1,
      image_available: false,
      image_expires_at: null,
      raw_text_expires_at: null,
      invoice_number: null,
      due_date: null,
      import_expires_at: null,
      forwarded_manually: false,
      forwarded_sender_domain: null,
      gateway: null,
      gateway_status: null,
      fee_amount: null,
      payee_host: null,
      evidence_for_receipt_id: null,
      has_document: true,
      card_last4: null,
      created_at: 1_700_000_000,
      updated_at: 1_700_000_000,
    };

    const pendingConfirm = deferred<Loaded<ReceiptsApi["confirmReceipt"]>>();
    vi.mocked(rApi.confirmReceipt).mockImplementationOnce(() => pendingConfirm.promise);

    await renderWithReceipts(api, rApi);
    await click(button("Receipts and documents"));
    expect(host.textContent).toContain("Needs review");
    await click(button("Details"));
    await click(button("Confirm receipt"));
    expect(rApi.confirmReceipt).toHaveBeenCalledTimes(1);

    // Concurrent read returns 403 -> bumps receiptEpoch and temporarily hides panel while capabilities refresh.
    vi.mocked(rApi.receiptsSearch).mockImplementationOnce(() => fail(403, "budget_forbidden"));
    await act(async () => {
      const searchQuery = host.querySelector<HTMLInputElement>('input[name="query"]');
      if (searchQuery === null) throw new Error("receipt search input missing");
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(searchQuery, "Tab");
      searchQuery.dispatchEvent(new Event("input", { bubbles: true }));
      await Promise.resolve();
    });
    await act(async () => {
      host.querySelector<HTMLFormElement>(".budget-range")?.requestSubmit();
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).not.toContain("Tab Integration Market");

    // Panel recovers in the new epoch (Reload confirms can_use_receipts=true) before confirm resolves.
    await click(button("Reload"));
    expect(host.textContent).toContain("Tab Integration Market");
    expect(host.textContent).toContain("Confirming…");

    // Server list now reflects confirmed status; settling the original confirm triggers a reload on the recovered panel.
    const confirmedRow = { ...baseRow, status: "confirmed" as const, version: 2 };
    vi.mocked(rApi.receiptsList).mockImplementation(() => ok({ receipts: [confirmedRow], next_cursor: null }));
    const listCallsBeforeResolve = vi.mocked(rApi.receiptsList).mock.calls.length;
    await act(async () => {
      pendingConfirm.settle({ ok: true, data: { ok: true, receipt: { ...confirmedRow, payment_evidence: [], lines: [] } } });
      await Promise.resolve();
    });
    await settle();

    expect(vi.mocked(rApi.receiptsList).mock.calls.length).toBeGreaterThan(listCallsBeforeResolve);
    const listSection = host.querySelector(".budget-receipts");
    expect(listSection?.textContent).toContain("Confirmed");
    expect(listSection?.textContent).not.toContain("Confirming…");
  });

  it("reloads receipts list on recovered panel when in-flight confirm or delete settles with network or unknown error", async () => {
    const api = fakeApi();
    const rApi = fakeReceiptsApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));
    const baseRow = {
      receipt_id: "11111111-1111-4111-8111-111111111111",
      status: "needs_review" as const,
      document_kind: "receipt" as const,
      source_kind: "local_ocr" as const,
      receipt_kind: "purchase" as const,
      receipt_date: "2026-11-14",
      receipt_time: null,
      raw_shop_name: "Tab Integration Market",
      raw_nip: null,
      shop_id: null,
      chain_key: null,
      total_amount: "19.50",
      currency: "PLN",
      payment_method: "card",
      math_delta: "0",
      linked: false,
      linked_account_id: null,
      linked_entry_ref: null,
      version: 1,
      image_available: false,
      image_expires_at: null,
      raw_text_expires_at: null,
      invoice_number: null,
      due_date: null,
      import_expires_at: null,
      forwarded_manually: false,
      forwarded_sender_domain: null,
      gateway: null,
      gateway_status: null,
      fee_amount: null,
      payee_host: null,
      evidence_for_receipt_id: null,
      has_document: true,
      card_last4: null,
      created_at: 1_700_000_000,
      updated_at: 1_700_000_000,
    };

    const pendingConfirm = deferred<Loaded<ReceiptsApi["confirmReceipt"]>>();
    vi.mocked(rApi.confirmReceipt).mockImplementationOnce(() => pendingConfirm.promise);

    await renderWithReceipts(api, rApi);
    await click(button("Receipts and documents"));
    await click(button("Details"));
    await click(button("Confirm receipt"));
    expect(rApi.confirmReceipt).toHaveBeenCalledTimes(1);

    // Concurrent read 403 bumps receiptEpoch and temporarily hides panel while capabilities refresh.
    vi.mocked(rApi.receiptsSearch).mockImplementationOnce(() => fail(403, "budget_forbidden"));
    await act(async () => {
      const searchQuery = host.querySelector<HTMLInputElement>('input[name="query"]');
      if (searchQuery === null) throw new Error("receipt search input missing");
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(searchQuery, "Tab");
      searchQuery.dispatchEvent(new Event("input", { bubbles: true }));
      await Promise.resolve();
    });
    await act(async () => {
      host.querySelector<HTMLFormElement>(".budget-range")?.requestSubmit();
      await Promise.resolve();
    });
    await settle();
    await click(button("Reload"));
    expect(host.textContent).toContain("Confirming…");

    // Server committed the confirm even though the HTTP response was lost; recovered list must reload on error settlement.
    const confirmedRow = { ...baseRow, status: "confirmed" as const, version: 2 };
    vi.mocked(rApi.receiptsList).mockImplementation(() => ok({ receipts: [confirmedRow], next_cursor: null }));
    const listCallsBeforeConfirmError = vi.mocked(rApi.receiptsList).mock.calls.length;
    await act(async () => {
      pendingConfirm.settle({ ok: false, status: 0, error: "budget_network_error" });
      await Promise.resolve();
    });
    await settle();

    expect(vi.mocked(rApi.receiptsList).mock.calls.length).toBeGreaterThan(listCallsBeforeConfirmError);
    expect(host.querySelector(".budget-receipts")?.textContent).toContain("Confirmed");
    expect(host.querySelector(".budget-receipts")?.textContent).not.toContain("Confirming…");

    // Same across a lost-response delete (budget_unknown_outcome) after an epoch bump.
    vi.mocked(rApi.receiptDetail).mockImplementation(() => ok({ receipt: { ...confirmedRow, payment_evidence: [], lines: [] }, candidates: [] }));
    const pendingDelete = deferred<Loaded<ReceiptsApi["deleteReceipt"]>>();
    vi.mocked(rApi.deleteReceipt).mockImplementationOnce(() => pendingDelete.promise);

    await click(button("Details"));
    await click(button("Delete document"));
    await click(button("Confirm deletion"));
    expect(rApi.deleteReceipt).toHaveBeenCalledTimes(1);

    vi.mocked(rApi.receiptsSearch).mockImplementationOnce(() => fail(403, "budget_forbidden"));
    await act(async () => {
      const searchQuery = host.querySelector<HTMLInputElement>('input[name="query"]');
      if (searchQuery === null) throw new Error("receipt search input missing");
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(searchQuery, "Tab");
      searchQuery.dispatchEvent(new Event("input", { bubbles: true }));
      await Promise.resolve();
    });
    await act(async () => {
      host.querySelector<HTMLFormElement>(".budget-range")?.requestSubmit();
      await Promise.resolve();
    });
    await settle();
    await click(button("Reload"));
    expect(host.textContent).toContain("Deleting…");

    vi.mocked(rApi.receiptsList).mockImplementation(() => ok({ receipts: [], next_cursor: null }));
    const listCallsBeforeDeleteError = vi.mocked(rApi.receiptsList).mock.calls.length;
    await act(async () => {
      pendingDelete.settle({ ok: false, status: 200, error: "budget_unknown_outcome" });
      await Promise.resolve();
    });
    await settle();

    expect(vi.mocked(rApi.receiptsList).mock.calls.length).toBeGreaterThan(listCallsBeforeDeleteError);
    expect(host.querySelector(".budget-receipts")?.textContent).not.toContain("Tab Integration Market");
    expect(host.querySelector(".budget-receipts")?.textContent).not.toContain("Deleting…");
  });

  it("aborts later rows in the certain matches dialog on principal switch, authorization lock, or actor change", async () => {
    const api = fakeApi();
    const rApi = {
      ...fakeReceiptsApi(),
      receiptsBulkPreview: vi.fn<Required<ReceiptsApi>["receiptsBulkPreview"]>(),
    };
    const ownerAuthorization = (user: string) => ok({
      ...authorization,
      user,
      own_budget: {
        ...authorization.own_budget,
        permissions: ["budget.view", "budget.receipts.view", "budget.receipts.add", "budget.receipts.match"],
      },
    });
    api.capabilities.mockImplementation(() => ownerAuthorization("alice"));
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));

    const item1 = {
      receipt_id: "bbbbbbbb-1111-4111-8111-111111111111",
      status: "imported" as const,
      document_kind: "payment_confirmation" as const,
      source_kind: "email" as const,
      receipt_kind: "purchase" as const,
      receipt_date: "2026-11-14",
      receipt_time: null,
      raw_shop_name: "Bulk Merchant",
      raw_nip: null,
      shop_id: null,
      chain_key: null,
      total_amount: "19.50",
      currency: "PLN",
      payment_method: null,
      math_delta: null,
      linked: false,
      linked_account_id: null,
      linked_entry_ref: null,
      version: 1,
      image_available: false,
      image_expires_at: null,
      raw_text_expires_at: null,
      invoice_number: null,
      due_date: null,
      import_expires_at: null,
      forwarded_manually: false,
      forwarded_sender_domain: null,
      gateway: null,
      gateway_status: null,
      fee_amount: null,
      payee_host: null,
      evidence_for_receipt_id: null,
      has_document: true,
      card_last4: null,
      created_at: 1_700_000_000,
      updated_at: 1_700_000_000,
    };
    const item2 = { ...item1, receipt_id: "bbbbbbbb-2222-4222-8222-222222222222", total_amount: "20.50", version: 2 };
    vi.mocked(rApi.receiptsList).mockImplementation(() => ok({ receipts: [item1, item2], next_cursor: null }));
    const rows: ReceiptBulkPreviewRow[] = [item1, item2].map((receipt, index) => ({
      receipt,
      candidate: {
        account_id: "local-a", entry_reference: String(index + 1).repeat(64),
        amount: receipt.total_amount, currency: "PLN", credit_debit_indicator: "DBIT",
        transaction_date: "2026-11-14", booking_date: "2026-11-14", value_date: null, date_distance: 0,
        merchant_token_hit: true, match_strength: "distinctive", candidate_token: `token-${String(index)}`,
      },
      counterparty: "Synthetic Bulk Merchant",
      amount_delta: "0",
    }));
    rApi.receiptsBulkPreview.mockImplementation(() => ok({ rows, truncated: false }));
    const startBatch = async () => {
      await vi.waitFor(() => { expect(button("Confirm certain matches").disabled).toBe(false); });
      await click(button("Confirm certain matches"));
      await vi.waitFor(() => { expect(button("Confirm selected matches").disabled).toBe(false); });
      await click(button("Confirm selected matches"));
      await vi.waitFor(() => {
        expect(rApi.confirmReceipt).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
          receipt_id: item1.receipt_id,
          link: { account_id: "local-a", entry_reference: "1".repeat(64), candidate_token: "token-0" },
        }));
      });
    };
    const confirmedFirst = { ...item1, status: "confirmed" as const, version: 2, payment_evidence: [], lines: [] };
    const pendingFirstConfirm = deferred<Loaded<ReceiptsApi["confirmReceipt"]>>();
    vi.mocked(rApi.confirmReceipt).mockImplementationOnce(() => pendingFirstConfirm.promise);

    await renderWithReceipts(api, rApi, "alice");
    await click(button("Receipts and documents"));
    await startBatch();

    // Switching principal lets the in-flight request settle but aborts the second row.
    api.capabilities.mockImplementation(() => ownerAuthorization("bob"));
    await renderWithReceipts(api, rApi, "bob");
    await act(async () => {
      pendingFirstConfirm.settle({ ok: true, data: { ok: true, receipt: confirmedFirst } });
      await Promise.resolve();
    });
    await settle();
    expect(rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    expect(host.querySelector('[role="dialog"]')).toBeNull();

    // A failed capability refresh locks writes before the second row.
    vi.mocked(rApi.receiptDetail).mockClear();
    vi.mocked(rApi.confirmReceipt).mockClear();
    const lockFirstConfirm = deferred<Loaded<ReceiptsApi["confirmReceipt"]>>();
    vi.mocked(rApi.confirmReceipt).mockImplementationOnce(() => lockFirstConfirm.promise);
    await click(button("Receipts and documents"));
    await startBatch();

    api.capabilities.mockImplementationOnce(() => fail(503, "budget_unavailable"));
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      await Promise.resolve();
    });
    await settle();
    expect(api.isAuthorizationLocked()).toBe(true);
    await act(async () => {
      lockFirstConfirm.settle({ ok: true, data: { ok: true, receipt: confirmedFirst } });
      await Promise.resolve();
    });
    await settle();
    expect(rApi.receiptDetail).not.toHaveBeenCalled();
    expect(rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    const outcomes = [...host.querySelectorAll('[role="dialog"] tbody tr')].map((row) => row.lastElementChild?.textContent);
    expect(outcomes[0]).toBe("Confirmed");
    expect(outcomes[1]).toContain("Skipped");

    // The actor-change error clears the Budget view without sending the second row.
    await click(button("Close"));
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    api.capabilities.mockImplementation(() => ownerAuthorization("bob"));
    await click(button("Reload"));
    await click(button("Receipts and documents"));
    vi.mocked(rApi.receiptDetail).mockClear();
    vi.mocked(rApi.confirmReceipt).mockClear();
    vi.mocked(rApi.confirmReceipt).mockImplementationOnce(() => fail(409, "budget_actor_changed"));
    await startBatch();
    expect(rApi.receiptDetail).not.toHaveBeenCalled();
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.querySelector(".budget-views")).toBeNull();
  });

  it("keeps current view mounted with filters and unsaved edits during failed or superseded view switches", async () => {
    const api = fakeApi();
    const rApi = fakeReceiptsApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: withAnalytics }));
    await renderWithReceipts(api, rApi, "owner");

    await click(button("Receipts and documents"));
    expect(button("Receipts and documents").getAttribute("aria-pressed")).toBe("true");

    // Set a filter query and open the review drawer with an unsaved merchant edit.
    const filterInput = host.querySelector<HTMLInputElement>('input[name="query"]');
    expect(filterInput).not.toBeNull();
    if (!filterInput) throw new Error("missing query input");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(filterInput, "Tab");
      filterInput.dispatchEvent(new Event("input", { bubbles: true }));
      await Promise.resolve();
    });
    await settle();

    await click(button("Details"));
    const shopInput = host.querySelector<HTMLInputElement>('input[name="raw_shop_name"]');
    expect(shopInput).not.toBeNull();
    if (!shopInput) throw new Error("missing raw_shop_name input");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(shopInput, "Edited Unsaved Shop");
      shopInput.dispatchEvent(new Event("input", { bubbles: true }));
      await Promise.resolve();
    });

    // 1. Failed authorization switch (500): current tab stays active, target shows aria-busy, and edits survive failure.
    const failedCap = deferred<Loaded<BudgetApi["capabilities"]>>();
    api.capabilities.mockReturnValueOnce(failedCap.promise);
    if (moreToggle().getAttribute("aria-expanded") !== "true") {
      await click(moreToggle());
    }
    await act(async () => {
      button("Recurring").click();
      await Promise.resolve();
    });

    expect(button("Receipts and documents").getAttribute("aria-pressed")).toBe("true");
    expect(button("Recurring").getAttribute("aria-pressed")).toBe("false");
    expect(button("Recurring").getAttribute("aria-busy")).toBe("true");
    expect(host.querySelector('.budget-status[role="status"]')?.textContent).toBe("Loading budget…");
    expect(host.querySelector<HTMLElement>("[data-budget-view-body]")?.hidden).toBe(true);
    expect(host.querySelector<HTMLInputElement>('input[name="query"]')?.value).toBe("Tab");
    expect(host.querySelector<HTMLInputElement>('input[name="raw_shop_name"]')?.value).toBe("Edited Unsaved Shop");

    await act(async () => {
      failedCap.settle({ ok: false, status: 500, error: "budget_unavailable" });
      await Promise.resolve();
    });
    await settle();

    expect(button("Receipts and documents").getAttribute("aria-pressed")).toBe("true");
    expect(host.querySelector(".budget-nav button[aria-busy=\"true\"]")).toBeNull();
    expect(host.querySelector<HTMLElement>("[data-budget-view-body]")?.hidden).toBe(false);
    expect(host.querySelector<HTMLInputElement>('input[name="query"]')?.value).toBe("Tab");
    expect(host.querySelector<HTMLInputElement>('input[name="raw_shop_name"]')?.value).toBe("Edited Unsaved Shop");

    // 2. Superseded switch (start Recurring, supersede with Month that fails 500; stale Recurring ok response is ignored).
    const staleCap = deferred<Loaded<BudgetApi["capabilities"]>>();
    const supersedingFailCap = deferred<Loaded<BudgetApi["capabilities"]>>();
    api.capabilities
      .mockReturnValueOnce(staleCap.promise)
      .mockReturnValueOnce(supersedingFailCap.promise);
    if (moreToggle().getAttribute("aria-expanded") !== "true") {
      await click(moreToggle());
    }
    await act(async () => {
      button("Recurring").click();
      await Promise.resolve();
    });
    expect(button("Recurring").getAttribute("aria-busy")).toBe("true");

    await act(async () => {
      button("Month").click();
      await Promise.resolve();
    });
    expect(
      [...host.querySelectorAll('.budget-nav button[aria-busy="true"]')].map((btn) => btn.textContent),
    ).toEqual(["Month"]);

    await act(async () => {
      supersedingFailCap.settle({ ok: false, status: 500, error: "budget_unavailable" });
      await Promise.resolve();
    });
    await settle();
    await act(async () => {
      staleCap.settle({ ok: true, data: authorization });
      await Promise.resolve();
    });
    await settle();

    expect(button("Receipts and documents").getAttribute("aria-pressed")).toBe("true");
    expect(host.querySelector(".budget-nav button[aria-busy=\"true\"]")).toBeNull();
    expect(host.querySelector<HTMLInputElement>('input[name="query"]')?.value).toBe("Tab");
    expect(host.querySelector<HTMLInputElement>('input[name="raw_shop_name"]')?.value).toBe("Edited Unsaved Shop");
  });
});

describe("session upgrade prompt", () => {
  const consentCaps = { ...capabilities, consent: true };

  it("shows the session-upgrade banner instead of denied on consent/status upgrade error with can_view=true, keeping loaded data", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...consentCaps, analytics: true } }));
    api.monthlyBudgetCharts.mockImplementation(() => ok(monthlyBudgetChartsOf({
      summary: { start_budget: "5000", spent: "200", remaining: "4800" },
    })));
    api.consentStatus.mockImplementation(() => fail(401, "budget_browser_session_upgrade_required"));
    api.consentPending.mockImplementation(() => fail(401, "budget_browser_session_upgrade_required"));

    await render(api, true, "owner");
    const banner = host.querySelector(".budget-session-upgrade");
    expect(banner?.textContent).toContain("Your session needs a refresh — please sign in again.");
    expect(banner?.querySelector("button")?.textContent).toBe("Sign in again");
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(host.textContent).toContain("5,000.00 PLN");

    await loadLocale("pl");
    await render(api, true, "owner");
    const plBanner = host.querySelector(".budget-session-upgrade");
    expect(plBanner?.textContent).toContain("Twoja sesja wymaga odświeżenia — zaloguj się ponownie.");
    expect(plBanner?.querySelector("button")?.textContent).toBe("Zaloguj się ponownie");
    expect(host.textContent).not.toContain("Budżet widzi tylko jego właściciel.");
    expect(host.textContent.replace(/\s/g, " ")).toContain("5 000,00 PLN");
  });

  it("keeps loaded Accounts and sibling consent data when only consent/status requires session upgrade", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: consentCaps }));
    api.consentStatus.mockImplementation(() => fail(401, "budget_browser_session_upgrade_required"));
    api.consentPending.mockImplementation(() => ok({
      pending: [{
        id: "flow-1", connection_id: "bank", intent: "connect", status: "staged", error: null,
        created_at: 1, expires_at: 2, candidate_consent_id: null,
      }],
    }));

    await render(api, true, "owner");
    expect(host.querySelector(".budget-session-upgrade")?.textContent).toContain("Your session needs a refresh");
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(host.textContent).toContain("Synthetic Current ••0001");
    expect(host.querySelector(".budget-pending")?.textContent).toContain("Synthetic Bank");
  });

  it.each([
    { own_budget: { ...authorization.own_budget, can_view: false } },
    { own_budget: null },
  ])("still shows denied when capabilities deny can_view (%j)", async (override) => {
    const api = fakeApi();
    api.capabilities.mockImplementation(() => ok({ ...authorization, ...override }));
    await render(api, true, "owner");
    expect(host.textContent).toContain("Only the budget's owner");
    expect(host.querySelector(".budget-session-upgrade")).toBeNull();
    expect(api.connections).not.toHaveBeenCalled();
  });

  it("maps budget_browser_session_upgrade_required from connections, capabilities, mutations, analytics, limits, and QR to sessionUpgrade without denied", async () => {
    const api = fakeApi();
    api.connections.mockImplementationOnce(() => fail(401, "budget_browser_session_upgrade_required"));
    await render(api, true, "owner");
    expect(host.querySelector(".budget-session-upgrade")?.textContent).toContain("Your session needs a refresh");
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("could not be loaded");

    // Recover on reload, then hit upgrade error on a mutation (Pause) -> keeps data and clears busy state.
    await click(button("Reload"));
    expect(host.querySelector(".budget-session-upgrade")).toBeNull();
    expect(host.textContent).toContain("Synthetic Current ••0001");

    api.setPaused.mockImplementationOnce(() => fail(401, "budget_browser_session_upgrade_required"));
    await click(button("Pause"));
    expect(host.querySelector(".budget-session-upgrade")).not.toBeNull();
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Could not save");
    expect(host.textContent).toContain("Synthetic Current ••0001");
    expect(button("Pause").disabled).toBe(false);

    // Limits route upgrade error keeps accounts intact and shows banner.
    await click(button("Reload"));
    expect(host.querySelector(".budget-session-upgrade")).toBeNull();
    api.limits.mockImplementationOnce(() => fail(401, "budget_browser_session_upgrade_required"));
    await click(button("Download limits"));
    expect(host.querySelector(".budget-session-upgrade")).not.toBeNull();
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(host.textContent).toContain("Synthetic Current ••0001");

    // Capabilities route upgrade error clears data into sessionUpgrade (never denied).
    api.capabilities.mockImplementationOnce(() => fail(401, "budget_browser_session_upgrade_required"));
    await click(button("Reload"));
    expect(host.querySelector(".budget-session-upgrade")).not.toBeNull();
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(host.textContent).not.toContain("Synthetic Current");

    // Monthly budget charts upgrade error shows banner without denied.
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...capabilities, analytics: true } }));
    api.monthlyBudgetCharts.mockImplementationOnce(() => fail(401, "budget_browser_session_upgrade_required"));
    await click(button("Reload"));
    await click(button("Monthly budget"));
    expect(host.querySelector(".budget-session-upgrade")).not.toBeNull();
    expect(host.textContent).not.toContain("Only the budget's owner");

    // LoginQr upgrade error (browser_session_upgrade_required) also shows banner without denied.
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities }));
    api.authFeatures.mockImplementation(() => ok({
      auth_contract: 2, features: ["qr_login"], qr_origin: "https://home.example",
    }));
    api.issueQrLoginCode.mockImplementationOnce(() => fail(401, "browser_session_upgrade_required"));
    await click(button("Reload"));
    await click(button("Show sign-in QR code"));
    expect(host.querySelector(".budget-session-upgrade")).not.toBeNull();
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(button("Show sign-in QR code").disabled).toBe(false);
  });

  it("shows session-upgrade banner instead of denied when receiptsList returns budget_browser_session_upgrade_required", async () => {
    const api = fakeApi();
    const rApi: ReceiptsApi = {
      receiptsList: vi.fn<ReceiptsApi["receiptsList"]>(() => fail(401, "budget_browser_session_upgrade_required")),
      receiptsSearch: vi.fn<ReceiptsApi["receiptsSearch"]>(() => ok({ receipts: [], next_cursor: null })),
      receiptDetail: vi.fn<ReceiptsApi["receiptDetail"]>(),
      receiptImage: vi.fn<ReceiptsApi["receiptImage"]>(),
      confirmReceipt: vi.fn<ReceiptsApi["confirmReceipt"]>(),
      deleteReceipt: vi.fn<ReceiptsApi["deleteReceipt"]>(),
    };
    await act(async () => {
      root.render(<Budget active api={api} receiptsApi={rApi} pollMs={5} principal="owner" />);
      await Promise.resolve();
    });
    await settle();
    await click(button("Receipts and documents"));
    expect(host.querySelector(".budget-session-upgrade")).not.toBeNull();
    expect(host.textContent).not.toContain("Only the budget's owner");
    expect(host.textContent).toContain("Receipts could not be loaded.");
  });

  it("calls the logout path (POST /api/logout) and onLogout when clicking the re-login button", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: consentCaps }));
    api.consentStatus.mockImplementation(() => fail(401, "budget_browser_session_upgrade_required"));

    let resolveLogout!: (response: Response) => void;
    const fetchMock = vi.fn(() => new Promise<Response>((resolve) => { resolveLogout = resolve; }));
    vi.stubGlobal("fetch", fetchMock);
    const onLogout = vi.fn();

    await act(async () => {
      root.render(<Budget active api={api} pollMs={5} principal="owner" onLogout={onLogout} />);
      await Promise.resolve();
    });
    await settle();

    const reloginBtn = button("Sign in again");
    await act(async () => {
      reloginBtn.click();
      await Promise.resolve();
    });

    expect(reloginBtn.disabled).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [target, init] = fetchMock.mock.calls[0] as unknown as [URL, RequestInit];
    expect(target.pathname).toBe("/api/logout");
    expect(init.method).toBe("POST");
    expect(onLogout).not.toHaveBeenCalled();

    await act(async () => {
      resolveLogout(new Response(JSON.stringify({ ok: true }), { status: 200 }));
      await Promise.resolve();
    });
    await settle();
    expect(onLogout).toHaveBeenCalledTimes(1);
  });

  it("stays signed in with a visible error when the re-login logout returns 503 logout_unavailable", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: consentCaps }));
    api.consentStatus.mockImplementation(() => fail(401, "budget_browser_session_upgrade_required"));
    const fetchMock = vi.fn(() => Promise.resolve(new Response(
      JSON.stringify({ ok: false, error: "logout_unavailable" }), { status: 503 },
    )));
    vi.stubGlobal("fetch", fetchMock);
    const onLogout = vi.fn();

    await act(async () => {
      root.render(<Budget active api={api} pollMs={5} principal="owner" onLogout={onLogout} />);
      await Promise.resolve();
    });
    await settle();

    const reloginBtn = button("Sign in again");
    await act(async () => {
      reloginBtn.click();
      await Promise.resolve();
    });
    await settle();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(onLogout).not.toHaveBeenCalled();
    expect(reloginBtn.disabled).toBe(false);
    expect(host.querySelector(".budget-session-upgrade")?.textContent)
      .toContain("Could not log out. You are still signed in, try again.");
  });
});

describe("simple everyday navigation", () => {
  const analysis = { ...capabilities, analytics: true };

  async function keyDown(target: EventTarget, key: string): Promise<KeyboardEvent> {
    const event = new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true });
    await act(async () => {
      target.dispatchEvent(event);
      await Promise.resolve();
    });
    await settle();
    return event;
  }

  it("shows only the four primary screens and More by default, gating Receipts on authorization", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    await render(api, true, "owner");

    const toggle = moreToggle();
    expect(toggle.textContent).toBe("More");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    const panelId = toggle.getAttribute("aria-controls");
    expect(panelId).toBeTruthy();
    expect(document.getElementById(panelId ?? "")).toBeNull();

    expect([...host.querySelectorAll(".budget-views button")].map((item) => item.textContent)).toEqual([
      "Monthly budget",
      "Month",
      "Inbox",
      "Receipts and documents",
      "More",
    ]);
    for (const secondary of [
      "Accounts", "Year", "Spending limits", "Recurring",
      "Mortgages", "Forecast", "Money flow", "Quarantine", "Categories and rules",
    ]) {
      expect([...host.querySelectorAll("button")].some((item) => item.textContent === secondary)).toBe(false);
    }

    // Revoking receipts removes Receipts from primary tabs without pulling secondary views into the bar.
    api.capabilities.mockImplementation(() => ok({
      ...authorization,
      own_budget: { ...authorization.own_budget, can_use_receipts: false },
    }));
    await click(button("Reload"));
    expect([...host.querySelectorAll(".budget-views button")].map((item) => item.textContent)).toEqual([
      "Monthly budget",
      "Month",
      "Inbox",
      "More",
    ]);

    // The disclosure uses the dedicated options label in Polish.
    api.capabilities.mockImplementation(() => ok(authorization));
    await loadLocale("pl");
    await render(api, true, "owner");
    await click(button("Wczytaj ponownie"));
    expect([...host.querySelectorAll(".budget-views button")].map((item) => item.textContent)).toEqual([
      "Budżet miesiąca",
      "Miesiąc",
      "Skrzynka",
      "Paragony i dowody",
      "Więcej",
    ]);
    await click(moreToggle());
    expect([...host.querySelectorAll(".budget-nav-more button")].map((item) => item.textContent)).toEqual([
      "Konta",
      "Rok",
      "Limity wydatków",
      "Cykliczne",
      "Hipoteka",
      "Prognoza",
      "Przepływ pieniędzy", "Kwarantanna",
      "Kategorie i reguły",
    ]);
  });

  it("places the nine secondary views under More, keeps the active secondary screen apparent and reachable without duplicates, and preserves drill-downs", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...analysis, consent: true } }));
    const data = forecastOf();
    api.forecast.mockImplementation(() => ok({
      ...data,
      summary: { ...data.summary, overdue_mortgage_schedule_count: 1 },
    }));
    api.inbox.mockImplementation(() => ok(inboxOf([
      inboxConsentItem(),
      inboxMortgageItem(),
      inboxSpendingLimitItem(),
    ])));
    await render(api, true, "owner");

    await click(moreToggle());
    expect(moreToggle().getAttribute("aria-expanded")).toBe("true");
    const panelId = moreToggle().getAttribute("aria-controls");
    const panel = panelId === null ? null : document.getElementById(panelId);
    expect(panel).not.toBeNull();
    expect([...(panel?.querySelectorAll("button") ?? [])].map((item) => item.textContent)).toEqual([
      "Accounts",
      "Year",
      "Spending limits",
      "Recurring",
      "Mortgages",
      "Forecast",
      "Money flow", "Quarantine",
      "Categories and rules",
    ]);

    // Selecting Forecast closes More and surfaces Forecast in the nav bar with aria-pressed="true".
    await click(button("Forecast"));
    expect(moreToggle().getAttribute("aria-expanded")).toBe("false");
    expect(host.querySelector(".budget-nav-more")).toBeNull();
    expect(host.querySelectorAll(".budget-nav-current")).toHaveLength(1);
    expect(button("Forecast").getAttribute("aria-pressed")).toBe("true");

    // Re-opening More highlights Forecast inside the panel without rendering a duplicate button.
    await click(moreToggle());
    expect(host.querySelectorAll(".budget-nav-current")).toHaveLength(0);
    expect([...host.querySelectorAll(".budget-views button")].filter((item) => item.textContent === "Forecast")).toHaveLength(1);
    expect(button("Forecast").getAttribute("aria-pressed")).toBe("true");

    // Forecast -> Mortgages drill-down closes More and keeps Mortgages apparent and reachable.
    await click(button("Open mortgage reminders"));
    expect(moreToggle().getAttribute("aria-expanded")).toBe("false");
    expect(button("Mortgages").getAttribute("aria-pressed")).toBe("true");
    expect(host.querySelector(".budget-nav-current")?.textContent).toBe("Mortgages");

    // Inbox -> Accounts (with Consent status), Mortgages, and Spending limits links stay intact.
    await click(button("Inbox"));
    expect(host.querySelector(".budget-nav-current")).toBeNull();
    await click(button("Open Consent status"));
    expect(button("Accounts").getAttribute("aria-pressed")).toBe("true");
    expect(host.querySelector(".budget-consent-health")).not.toBeNull();

    await click(button("Inbox"));
    await click(button("Open Mortgages"));
    expect(button("Mortgages").getAttribute("aria-pressed")).toBe("true");
    expect(host.querySelector(".budget-nav-current")?.textContent).toBe("Mortgages");

    await click(button("Inbox"));
    await click(button("Open Spending limits"));
    expect(button("Spending limits").getAttribute("aria-pressed")).toBe("true");
    await click(button("Open Categories and rules"));
    expect(button("Categories and rules").getAttribute("aria-pressed")).toBe("true");
  });

  it("resets rule prefill when opening Rules via navigation after a Month transaction drill-down", async () => {
    const api = fakeApi();
    const key = "c".repeat(64);
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    api.analyticsTransactions.mockImplementation((period) => ok(entriesOf(period, [
      entry("rent", { account_id: "local-a", counterparty_account_key: key, counterparty_account: "PL** … 5678" }),
    ])));
    await render(api, true, "owner");

    await click(button("Month"));
    const details = host.querySelector<HTMLButtonElement>(".budget-entry-open");
    if (details === null) throw new Error("transaction details trigger missing");
    await click(details);
    await click(button("Create rule from recipient account"));
    expect(button("Categories and rules").getAttribute("aria-pressed")).toBe("true");
    expect(host.querySelector<HTMLInputElement>('.budget-rule-editor input[name="value"]')?.value).toBe("PL** … 5678");

    // Leaving Rules and returning via More navigation resets focusRule cleanly.
    await click(button("Monthly budget"));
    await openSecondaryView("Categories and rules");
    expect(host.querySelector(".budget-rule-editor")).toBeNull();
  });

  it("supports keyboard navigation, Escape focus restoration, outside click, and session/capability resets", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    await render(api, true, "owner");

    const toggle = moreToggle();
    toggle.focus();
    expect(document.activeElement).toBe(toggle);

    // ArrowDown on collapsed More opens the panel and moves focus to the first secondary item.
    await keyDown(toggle, "ArrowDown");
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    const panelButtons = [...host.querySelectorAll<HTMLButtonElement>(".budget-nav-more button")];
    expect(panelButtons).toHaveLength(9);
    expect(document.activeElement).toBe(panelButtons[0]);

    // ArrowRight / ArrowDown / ArrowLeft / Home / End navigate within the secondary disclosure.
    await keyDown(panelButtons[0] as HTMLButtonElement, "ArrowRight");
    expect(document.activeElement).toBe(panelButtons[1]);
    await keyDown(panelButtons[1] as HTMLButtonElement, "ArrowDown");
    expect(document.activeElement).toBe(panelButtons[2]);
    await keyDown(panelButtons[2] as HTMLButtonElement, "ArrowLeft");
    expect(document.activeElement).toBe(panelButtons[1]);
    await keyDown(panelButtons[1] as HTMLButtonElement, "End");
    expect(document.activeElement).toBe(panelButtons[8]);
    await keyDown(panelButtons[8] as HTMLButtonElement, "ArrowRight");
    expect(document.activeElement).toBe(panelButtons[0]);
    await keyDown(panelButtons[0] as HTMLButtonElement, "ArrowUp");
    expect(document.activeElement).toBe(panelButtons[8]);
    await keyDown(panelButtons[8] as HTMLButtonElement, "Home");
    expect(document.activeElement).toBe(panelButtons[0]);

    // Escape inside the panel closes it and restores focus to More.
    await keyDown(panelButtons[0] as HTMLButtonElement, "Escape");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(host.querySelector(".budget-nav-more")).toBeNull();
    expect(document.activeElement).toBe(toggle);

    // Keyboard activation (focus inside panel + detail=0 click) closes More and returns focus to More.
    await keyDown(toggle, "ArrowDown");
    const reopenedButtons = [...host.querySelectorAll<HTMLButtonElement>(".budget-nav-more button")];
    const yearBtn = reopenedButtons[1] as HTMLButtonElement;
    yearBtn.focus();
    await click(yearBtn);
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(button("Year").getAttribute("aria-pressed")).toBe("true");
    expect(document.activeElement).toBe(toggle);

    // RTL reverses ArrowLeft/ArrowRight direction inside the panel.
    const navEl = host.querySelector<HTMLElement>(".budget-nav");
    if (navEl !== null) navEl.style.direction = "rtl";
    await click(toggle);
    const rtlButtons = [...host.querySelectorAll<HTMLButtonElement>(".budget-nav-more button")];
    rtlButtons[0]?.focus();
    await keyDown(rtlButtons[0] as HTMLButtonElement, "ArrowLeft");
    expect(document.activeElement).toBe(rtlButtons[1]);
    await keyDown(rtlButtons[1] as HTMLButtonElement, "ArrowRight");
    expect(document.activeElement).toBe(rtlButtons[0]);
    if (navEl !== null) navEl.style.direction = "";

    // Escape while focus is outside the nav closes More without stealing focus from an external button.
    const reloadBtn = button("Reload");
    reloadBtn.focus();
    await keyDown(document, "Escape");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(reloadBtn);

    // Outside click closes More.
    await click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    await click(host);
    expect(toggle.getAttribute("aria-expanded")).toBe("false");

    // Switching principal closes an open More disclosure cleanly.
    await click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    api.capabilities.mockImplementation(() => ok({ ...authorization, user: "partner" }));
    await render(api, true, "partner");
    expect(moreToggle().getAttribute("aria-expanded")).toBe("false");
  });

  it("enforces 44px touch targets, line wrapping, and no truncation or horizontal overflow rules in navigation.css", async () => {
    const fsModule = "node:fs";
    const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
      readFileSync: (path: string, encoding: "utf8") => string;
    };
    const css = readFileSync("src/budget/navigation.css", "utf8");
    expect(css).toMatch(/\.budget-app\s+\.budget-nav\s+button\s*\{[^}]*min-height:\s*2\.75rem/);
    expect(css).toMatch(/\.budget-app\s+\.budget-nav\s+button\s*\{[^}]*min-width:\s*2\.75rem/);
    expect(css).toMatch(/\.budget-app\s+\.budget-nav\s+button\s*\{[^}]*max-width:\s*100%/);
    expect(css).toMatch(/\.budget-app\s+\.budget-nav\s+button\s*\{[^}]*white-space:\s*normal/);
    expect(css).toMatch(/\.budget-app\s+\.budget-nav\s+button\s*\{[^}]*overflow-wrap:\s*anywhere/);
    expect(css).toMatch(/\.budget-nav-bar\s*\{[^}]*flex-wrap:\s*wrap/);
    expect(css).toMatch(/\.budget-nav-more\s*\{[^}]*flex-wrap:\s*wrap/);
    expect(css).toMatch(/@media\s*\(max-width:\s*640px\)/);
    expect(css).toMatch(/@media\s*\(max-width:\s*360px\)/);
    expect(css).not.toMatch(/text-overflow:\s*ellipsis/);
    expect(css).not.toMatch(/white-space:\s*nowrap/);
  });

  it("keeps current tab active and marks pending target busy while switching to a More sub-view and during loading", async () => {
    const api = fakeApi();
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: analysis }));
    await loadLocale("pl");
    await render(api, true, "owner");

    const pressedTabs = () => [...host.querySelectorAll<HTMLButtonElement>(".budget-nav button")]
      .filter((btn) => btn.getAttribute("aria-pressed") === "true");
    const busyTabs = () => [...host.querySelectorAll<HTMLButtonElement>(".budget-nav button")]
      .filter((btn) => btn.getAttribute("aria-busy") === "true");

    await click(button("Paragony i dowody"));
    expect(pressedTabs().map((btn) => btn.textContent)).toEqual(["Paragony i dowody"]);

    // Hold capabilities() and recurring() pending while selecting Cykliczne from Więcej.
    const capPending = deferred<Awaited<ReturnType<BudgetApi["capabilities"]>> extends BudgetResult<infer T> ? T : never>();
    const recPending = deferred<Awaited<ReturnType<BudgetApi["recurring"]>> extends BudgetResult<infer T> ? T : never>();
    api.capabilities.mockReturnValueOnce(capPending.promise);
    api.recurring.mockReturnValueOnce(recPending.promise);

    await click(moreToggle());
    await act(async () => {
      button("Cykliczne").click();
      await Promise.resolve();
    });

    // While authorization is pending, Paragony i dowody stays active/pressed, its stale body is hidden behind a loading state,
    // and Cykliczne is busy (not pressed) without fetching recurring data before capabilities resolve (#750).
    expect(button("Paragony i dowody").getAttribute("aria-pressed")).toBe("true");
    expect(button("Cykliczne").getAttribute("aria-pressed")).toBe("false");
    expect(button("Cykliczne").getAttribute("aria-busy")).toBe("true");
    expect(pressedTabs().map((btn) => btn.textContent)).toEqual(["Paragony i dowody"]);
    expect(busyTabs().map((btn) => btn.textContent)).toEqual(["Cykliczne"]);
    expect(host.querySelector('.budget-status[role="status"]')?.textContent).toBe("Wczytywanie budżetu…");
    expect(host.querySelector<HTMLElement>("[data-budget-view-body]")?.hidden).toBe(true);
    expect(api.recurring).not.toHaveBeenCalled();

    await act(async () => {
      capPending.settle({ ok: true, data: authorization });
      await Promise.resolve();
    });
    await settle();

    // Once authorized, only Cykliczne is pressed (and no longer busy), the view body is shown, and recurring data loads.
    expect(button("Paragony i dowody").getAttribute("aria-pressed")).toBe("false");
    expect(pressedTabs().map((btn) => btn.textContent)).toEqual(["Cykliczne"]);
    expect(busyTabs()).toEqual([]);
    expect(host.querySelector<HTMLElement>("[data-budget-view-body]")?.hidden).toBe(false);
    expect(api.recurring).toHaveBeenCalledTimes(1);
    expect(host.querySelector('[role="status"]')?.textContent).toBe("Wczytywanie powtarzalnych wydatków…");

    await act(async () => {
      recPending.settle({ ok: true, data: recurringOf([recurringHint({ label: "Synthetic Fiber" })]) });
      await Promise.resolve();
    });
    await settle();

    expect(pressedTabs().map((btn) => btn.textContent)).toEqual(["Cykliczne"]);
    expect(host.textContent).toContain("Synthetic Fiber");

    // Clicking a newer tab before an older capabilities check finishes moves the busy marker and ignores the stale transition.
    await click(button("Paragony i dowody"));
    expect(pressedTabs().map((btn) => btn.textContent)).toEqual(["Paragony i dowody"]);

    const slowRecurringCap = deferred<Awaited<ReturnType<BudgetApi["capabilities"]>> extends BudgetResult<infer T> ? T : never>();
    const fastMonthCap = deferred<Awaited<ReturnType<BudgetApi["capabilities"]>> extends BudgetResult<infer T> ? T : never>();
    api.capabilities
      .mockReturnValueOnce(slowRecurringCap.promise)
      .mockReturnValueOnce(fastMonthCap.promise);
    if (moreToggle().getAttribute("aria-expanded") !== "true") {
      await click(moreToggle());
    }
    await act(async () => { button("Cykliczne").click(); await Promise.resolve(); });
    expect(pressedTabs().map((btn) => btn.textContent)).toEqual(["Paragony i dowody"]);
    expect(busyTabs().map((btn) => btn.textContent)).toEqual(["Cykliczne"]);
    await act(async () => { button("Miesiąc").click(); await Promise.resolve(); });
    expect(pressedTabs().map((btn) => btn.textContent)).toEqual(["Paragony i dowody"]);
    expect(busyTabs().map((btn) => btn.textContent)).toEqual(["Miesiąc"]);
    await act(async () => { fastMonthCap.settle({ ok: true, data: authorization }); await Promise.resolve(); });
    await settle();
    expect(pressedTabs().map((btn) => btn.textContent)).toEqual(["Miesiąc"]);
    expect(busyTabs()).toEqual([]);
    await act(async () => { slowRecurringCap.settle({ ok: true, data: authorization }); await Promise.resolve(); });
    await settle();
    expect(pressedTabs().map((btn) => btn.textContent)).toEqual(["Miesiąc"]);
    expect(busyTabs()).toEqual([]);

    // Confirm More toggle itself has no secondary-active background fill competing with the active tab pill.
    const fsModule = "node:fs";
    const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
      readFileSync: (path: string, encoding: "utf8") => string;
    };
    const budgetCss = readFileSync("src/budget/budget.css", "utf8");
    expect(budgetCss).not.toMatch(/\.budget-nav-more-toggle\[data-secondary-active="true"\]/);
  });
});

describe("payslips view gating", () => {
  function withPayslips(list: BudgetApi["payslipsList"]) {
    const api = fakeApi();
    const missing = () => fail<never>(500, "unexpected");
    return Object.assign(api, {
      payslipsList: vi.fn<NonNullable<BudgetApi["payslipsList"]>>(list),
      payslipParseText: vi.fn<NonNullable<BudgetApi["payslipParseText"]>>(missing),
      payslipParsePdf: vi.fn<NonNullable<BudgetApi["payslipParsePdf"]>>(missing),
      payslipConfirm: vi.fn<NonNullable<BudgetApi["payslipConfirm"]>>(missing),
      payslipDetail: vi.fn<NonNullable<BudgetApi["payslipDetail"]>>(missing),
      payslipDelete: vi.fn<NonNullable<BudgetApi["payslipDelete"]>>(missing),
      payslipLinkCandidates: vi.fn<NonNullable<BudgetApi["payslipLinkCandidates"]>>(missing),
      payslipLink: vi.fn<NonNullable<BudgetApi["payslipLink"]>>(missing),
      payslipUnlink: vi.fn<NonNullable<BudgetApi["payslipUnlink"]>>(missing),
    });
  }
  const payslipsButton = () => [...host.querySelectorAll("button")].find((item) => item.textContent === "Payslips");

  it("hides the view without any error when the flag returns 404, probing once per session", async () => {
    const api = withPayslips(() => fail(404, "budget_payslips_disabled"));
    await render(api);
    expect(api.payslipsList).toHaveBeenCalledTimes(1);
    expect(api.payslipsList).toHaveBeenCalledWith({ limit: 1 });
    expect(payslipsButton()).toBeUndefined();
    expect(host.querySelector("[role=alert]")).toBeNull();
    expect(host.textContent).toContain("Synthetic Current ••0001");
    await click(button("Reload"));
    expect(api.payslipsList).toHaveBeenCalledTimes(1);
  });

  it("hides the view for a non-owner 403 without invalidating the budget", async () => {
    const api = withPayslips(() => fail(403, "budget_forbidden"));
    await render(api);
    expect(payslipsButton()).toBeUndefined();
    expect(host.textContent).toContain("Synthetic Current ••0001");
  });

  it("offers the view when the probe succeeds and hides it again when the flag turns off", async () => {
    const api = withPayslips(() => ok({ payslips: [], next_cursor: null }));
    await render(api);
    const open = payslipsButton();
    expect(open).toBeDefined();
    await click(open as HTMLButtonElement);
    expect(host.textContent).toContain("No payslips yet.");
    api.payslipsList.mockImplementation(() => fail(404, "budget_payslips_disabled"));
    await click(button("Reload"));
    expect(host.textContent).not.toContain("No payslips yet.");
    expect(host.querySelector("[role=alert]")).toBeNull();
  });

  it("re-probes after a failed probe on Reload", async () => {
    const api = withPayslips(() => fail(500, "budget_internal_error"));
    await render(api);
    expect(payslipsButton()).toBeUndefined();
    api.payslipsList.mockImplementation(() => ok({ payslips: [], next_cursor: null }));
    await click(button("Reload"));
    expect(api.payslipsList).toHaveBeenCalledTimes(2);
    expect(payslipsButton()).toBeDefined();
  });

  it("never re-probes after a 404, however often Budget reloads", async () => {
    const disabled = withPayslips(() => fail(404, "budget_payslips_disabled"));
    await render(disabled);
    await click(button("Reload"));
    await click(button("Reload"));
    expect(disabled.payslipsList).toHaveBeenCalledTimes(1);
  });

  it.each([true, false])("looks up the payslip of a credit only when payslips are on (%s)", async (on) => {
    const api = withPayslips(() => on ? ok({ payslips: [], next_cursor: null }) : fail(404, "budget_payslips_disabled"));
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...capabilities, analytics: true } }));
    api.analyticsTransactions.mockImplementation((period) => ok(entriesOf(period, [entry("salary", { credit_debit_indicator: "CRDT" })])));
    await render(api);
    await click(button("Month"));
    await click(host.querySelector<HTMLButtonElement>(".budget-entry-open") as HTMLButtonElement);
    expect(api.payslipsList.mock.calls).toEqual([[{ limit: 1 }], ...(on ? [[{ limit: 100, cursor: null }]] : [])]);
  });

  it("takes a payslip off the screen until its owner is confirmed again", async () => {
    const pay = { id: "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa", status: "confirmed", source_kind: "paste", currency: "PLN",
      employer_name: null, employer_nip: null, pay_period: "2026-10", payment_date: null, gross_amount: "8000.00",
      net_amount: "5800.00", pit_advance: null, social_employee: null, health: null, linked: true, version: 2,
      draft_expires_at: null, created_at: 1, updated_at: 1, linked_transaction: {
        account_id: "acc-1", entry_reference: "salary", fingerprint: "fp-salary" } } as const;
    const api = withPayslips(() => ok({ payslips: [pay], next_cursor: null }));
    api.payslipDetail.mockImplementation(() => ok({ payslip: { ...pay, components: [] } }));
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...capabilities, analytics: true } }));
    api.analyticsTransactions.mockImplementation((period) => ok(entriesOf(period, [entry("salary", { credit_debit_indicator: "CRDT" })])));
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    const fire = async (target: EventTarget, name: string) => {
      await act(async () => { target.dispatchEvent(new Event(name)); await Promise.resolve(); });
    };
    const shown = () => host.querySelector(".budget-entry-payslip") !== null;
    try {
      await render(api);
      await click(button("Month"));
      await click(host.querySelector<HTMLButtonElement>(".budget-entry-open") as HTMLButtonElement);
      await settle();
      expect(shown()).toBe(true);

      const grant = api.capabilities.getMockImplementation() as NonNullable<ReturnType<typeof api.capabilities.getMockImplementation>>;
      const pending: (() => void)[] = [];
      api.capabilities.mockImplementation(() => new Promise((resolve) => { pending.push(() => { void grant().then(resolve); }); }));
      await fire(window, "focus");
      expect(shown()).toBe(false);
      // Hidden before the check answered: the answer alone must not bring it back.
      visibility.mockReturnValue("hidden");
      await fire(document, "visibilitychange");
      pending.shift()?.();
      await settle();
      expect(shown()).toBe(false);
      // Nor does a check that starts while hidden.
      await fire(window, "focus");
      pending.shift()?.();
      await settle();
      expect(shown()).toBe(false);
      visibility.mockReturnValue("visible");
      await fire(document, "visibilitychange");
      expect(shown()).toBe(false);
      pending.shift()?.();
      await settle();
      expect(shown()).toBe(true);

      api.capabilities.mockImplementation(() => fail(503, "synthetic"));
      await fire(window, "focus");
      await settle();
      expect(host.querySelector(".budget-entry-drawer")).not.toBeNull();
      expect(shown()).toBe(false);
      api.capabilities.mockImplementation(grant);
      await fire(window, "focus");
      await settle();
      expect(shown()).toBe(true);
    } finally {
      visibility.mockRestore();
    }
  });

  it("lists payslips in the More menu when analytics navigation is shown", async () => {
    const api = withPayslips(() => ok({ payslips: [], next_cursor: null }));
    api.connections.mockImplementation(() => ok({ connections: [connection], capabilities: { ...capabilities, analytics: true } }));
    await render(api);
    await openSecondaryView("Payslips");
    expect(host.textContent).toContain("No payslips yet.");
  });
});
