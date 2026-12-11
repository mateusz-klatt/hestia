// Synthetic data only: no real payslips, employers, accounts or amounts.
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadLocale } from "../../i18n";
import type { BudgetResult } from "../api";
import type { PayslipsApi } from "../payslips_api";
import type { PayslipDetail, PayslipSummary } from "../payslips_model";
import { entriesOf, entry } from "./fixtures";
import type { AnalyticsTransaction } from "./model";
import type { TransactionPayslips } from "./transaction_payslip";
import { TransactionsPanel } from "./transactions";

const ID = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa";
const OTHER = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb";
const LINK = { account_id: "acc-1", entry_reference: "salary", fingerprint: "fp-salary" };
const salary = entry("salary", { amount: "5800.00", credit_debit_indicator: "CRDT",
  effective: { kind: "income", category_id: null, source: "default", rule_id: null } });

function ok<T>(data: T): Promise<BudgetResult<T>> { return Promise.resolve({ ok: true, data }); }
function fail<T>(status: number, error: string): Promise<BudgetResult<T>> { return Promise.resolve({ ok: false, status, error }); }

function summary(changes: Partial<PayslipSummary> = {}): PayslipSummary {
  return {
    id: ID, status: "confirmed", source_kind: "paste", currency: "PLN", employer_name: "Synthetic Works", employer_nip: null,
    pay_period: "2026-10", payment_date: null, gross_amount: "8000.00", net_amount: "5800.00", pit_advance: "600.00",
    social_employee: "1096.80", health: null, linked: true, version: 3, draft_expires_at: null, created_at: 1, updated_at: 1,
    linked_transaction: LINK, ...changes,
  };
}
function detail(changes: Partial<PayslipDetail> = {}): PayslipDetail {
  return { ...summary(), components: [{ code: "ppk_employee", amount: "160.00" }], linked_transaction: LINK, ...changes };
}

function payslips() {
  return {
    api: {
      payslipsList: vi.fn<PayslipsApi["payslipsList"]>(() => ok({ payslips: [summary()], next_cursor: null })),
      payslipDetail: vi.fn<PayslipsApi["payslipDetail"]>(() => ok({ payslip: detail() })),
    },
    onAccessLoss: vi.fn<TransactionPayslips["onAccessLoss"]>(() => false),
  };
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
});

async function settle(): Promise<void> {
  for (let i = 0; i < 4; i += 1) await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
}
/** Opens the details of one transaction. */
async function open(source: ReturnType<typeof payslips> | undefined, row: AnalyticsTransaction = salary, revision = 0): Promise<void> {
  const api = {
    analyticsTransactions: () => ok(entriesOf("2026-11", [row])), analyticsTransactionsByKeys: () => ok(entriesOf("", [row])),
    categories: () => ok({ categories: [] }), annotate: () => fail<never>(500, "unused"), decideTransfer: () => fail<never>(500, "unused"),
  };
  await act(async () => {
    root.render(<TransactionsPanel api={api} payslips={source} period="2026-11" currencies={["PLN"]} accounts={[]} locale="en"
      revision={revision} onAccessLoss={() => false} onChanged={() => undefined} />);
    await Promise.resolve();
  });
  await settle();
  await act(async () => { host.querySelector<HTMLButtonElement>("button.budget-entry-open")?.click(); await Promise.resolve(); });
  await settle();
  expect(host.querySelector(".budget-entry-drawer")).not.toBeNull();
}
const section = () => host.querySelector(".budget-entry-payslip");

describe("the payslip of a salary transaction", () => {
  it("shows how gross became net", async () => {
    const source = payslips();
    await open(source);
    expect(source.api.payslipDetail).toHaveBeenCalledWith(ID);
    expect(section()?.querySelector("h4")?.textContent).toBe("Payslip for October 2026");
    const lines = [...section()?.querySelectorAll("dt") ?? []].map((term) => [term.textContent, term.nextElementSibling?.textContent]);
    expect(lines).toEqual([
      ["Gross pay", "8,000.00 PLN"], ["Income tax advance", "600.00 PLN"], ["Social security contributions (ZUS)", "1,096.80 PLN"],
      ["Health insurance contribution", "—"], ["PPK employee contribution", "160.00 PLN"], ["Net pay", "5,800.00 PLN"],
    ]);
  });

  it("finds it on a later page", async () => {
    const source = payslips();
    source.api.payslipsList.mockImplementation(({ cursor } = {}) => ok(cursor === OTHER
      ? { payslips: [summary({ pay_period: null })], next_cursor: null }
      : { payslips: [summary({ id: OTHER, linked_transaction: { ...LINK, account_id: "acc-2" } })], next_cursor: OTHER }));
    source.api.payslipDetail.mockImplementation(() => ok({ payslip: detail({ pay_period: null }) }));
    await open(source);
    expect(source.api.payslipDetail.mock.calls).toEqual([[ID]]);
    expect(section()?.querySelector("h4")?.textContent).toBe("Payslip details");
  });

  it.each([
    ["the credit has none", summary({ linked_transaction: null }), detail()],
    ["an older server sends no links", (() => { const row = summary(); delete row.linked_transaction; return row; })(), detail()],
    ["another reference has it", summary({ linked_transaction: { ...LINK, entry_reference: "bonus" } }), detail()],
    ["the bank has corrected the credit", summary({ linked_transaction: { ...LINK, fingerprint: "fp-old" } }), detail()],
    ["it was just unlinked", summary(), detail({ linked_transaction: null, version: 4 })],
  ])("shows nothing when %s", async (_case, listed, read) => {
    const source = payslips();
    source.api.payslipsList.mockImplementation(() => ok({ payslips: [listed], next_cursor: null }));
    source.api.payslipDetail.mockImplementation(() => ok({ payslip: read }));
    await open(source);
    expect(source.api.payslipsList).toHaveBeenCalledTimes(1);
    expect(section()).toBeNull();
  });

  it.each([
    ["a debit", entry("salary")],
    ["another currency", { ...salary, currency: "EUR" }],
  ])("never asks for %s", async (_case, row) => {
    const source = payslips();
    await open(source, row);
    expect(source.api.payslipsList).not.toHaveBeenCalled();
  });

  it("shows nothing without access to payslips", async () => {
    await open(undefined);
    expect(section()).toBeNull();
  });

  it.each(["payslipsList", "payslipDetail"] as const)("reports a failed %s, or leaves a lost access to the parent", async (call) => {
    const source = payslips();
    source.api[call].mockImplementation(() => fail<never>(500, "synthetic"));
    await open(source);
    expect(section()?.textContent).toBe("PayslipsThe operation failed. Try again.");
    source.onAccessLoss.mockReturnValue(true);
    await open({ ...source });
    expect(source.onAccessLoss).toHaveBeenLastCalledWith({ ok: false, status: 500, error: "synthetic" });
    expect(section()).toBeNull();
  });

  it("drops the breakdown when the bank corrects the open credit", async () => {
    const source = payslips();
    await open(source);
    expect(section()).not.toBeNull();
    await open(source, { ...salary, amount: "5900.00", fingerprint: "fp-corrected" }, 1);
    expect(section()).toBeNull();
  });

  it("shows nothing when the payslip was just deleted", async () => {
    const source = payslips();
    source.api.payslipDetail.mockImplementation(() => fail(404, "budget_payslip_not_found"));
    await open(source);
    expect(section()).toBeNull();
    expect(source.onAccessLoss).not.toHaveBeenCalled();
  });

  it("announces a late payslip without its amounts", async () => {
    const source = payslips();
    let answer: (() => void) | undefined;
    source.api.payslipDetail.mockImplementation(() => new Promise((resolve) => {
      answer = () => { resolve({ ok: true, data: { payslip: detail() } }); };
    }));
    await open(source);
    const status = host.querySelector('.budget-entry-drawer section [role="status"]');
    expect(status?.textContent).toBe("");
    answer?.();
    await settle();
    expect(status?.isConnected).toBe(true);
    expect(status?.textContent).toBe("Payslip for October 2026");
  });

  it("stops on a repeated cursor and on a thrown error", async () => {
    const source = payslips();
    source.api.payslipsList.mockImplementation(() => ok({ payslips: [], next_cursor: OTHER }));
    await open(source);
    expect(source.api.payslipsList).toHaveBeenCalledTimes(2);
    expect(section()?.textContent).toContain("The operation failed.");
    const thrown = payslips();
    thrown.api.payslipsList.mockRejectedValue(new Error("synthetic"));
    await open(thrown);
    expect(section()?.textContent).toContain("The operation failed.");
  });

  it("drops an answer that arrives after the details closed", async () => {
    const source = payslips();
    let answer: ((result: Awaited<ReturnType<PayslipsApi["payslipsList"]>>) => void) | undefined;
    source.api.payslipsList.mockImplementation(() => new Promise((resolve) => { answer = resolve; }));
    await open(source);
    await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" })); await Promise.resolve(); });
    answer?.({ ok: false, status: 403, error: "budget_forbidden" });
    await settle();
    expect(source.onAccessLoss).not.toHaveBeenCalled();
    expect(source.api.payslipDetail).not.toHaveBeenCalled();
  });
});
