// Synthetic data only: no real payslips, employers, NIPs, accounts or amounts.
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadLocale } from "../i18n";
import type { BudgetResult } from "./api";
import { account } from "./fixtures";
import { PayslipsView } from "./payslips";
import type { PayslipsApi } from "./payslips_api";
import { PAYSLIP_PDF_MAX_BYTES } from "./payslips_model";
import type { PayslipDetail, PayslipDraft, PayslipLinkCandidate, PayslipSummary } from "./payslips_model";

const ID = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa";
const ID2 = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb";

function ok<T>(data: T): Promise<BudgetResult<T>> { return Promise.resolve({ ok: true, data }); }
function fail<T>(status: number, error: string): Promise<BudgetResult<T>> { return Promise.resolve({ ok: false, status, error }); }

function detail(overrides: Partial<PayslipDetail> = {}): PayslipDetail {
  return {
    id: ID, status: "confirmed", source_kind: "paste", currency: "PLN",
    employer_name: "Synthetic Works", employer_nip: "1234563218", pay_period: "2026-10", payment_date: "2026-10-28",
    gross_amount: "8000.00", net_amount: "5800.00", pit_advance: "600.00", social_employee: "1096.80", health: "503.20",
    linked: false, version: 2, draft_expires_at: null, created_at: 1_800_000_000, updated_at: 1_800_000_000,
    components: [{ code: "ppk_employee", amount: "160.00" }], linked_transaction: null, ...overrides,
  };
}
function summary(overrides: Partial<PayslipSummary> = {}): PayslipSummary {
  const full: Partial<PayslipDetail> = detail();
  delete full.components;
  delete full.linked_transaction;
  return { ...(full as PayslipSummary), ...overrides };
}
function draft(overrides: Partial<PayslipDraft> = {}): PayslipDraft {
  return {
    ...detail({ status: "draft", version: 1, employer_name: null, employer_nip: null, payment_date: null,
      draft_expires_at: 1_800_086_400, components: [] }),
    missing: [], flags: ["payment_date_unverified"], ...overrides,
  };
}
function candidate(overrides: Partial<PayslipLinkCandidate> = {}): PayslipLinkCandidate {
  return { account_id: "local-a", entry_reference: "synthetic-ref-1", booking_date: "2026-10-28", amount: "5800.00",
    currency: "PLN", fingerprint: "a".repeat(64), account_label: "•• 0001", ...overrides };
}

function fakeApi() {
  return {
    payslipParseText: vi.fn<PayslipsApi["payslipParseText"]>(() => ok({ payslip_id: ID, version: 1, draft: draft() })),
    payslipParsePdf: vi.fn<PayslipsApi["payslipParsePdf"]>(() => ok({ payslip_id: ID, version: 1, draft: draft({ source_kind: "pdf" }) })),
    payslipConfirm: vi.fn<PayslipsApi["payslipConfirm"]>(() => ok({ payslip: detail() })),
    payslipsList: vi.fn<PayslipsApi["payslipsList"]>(() => ok({ payslips: [summary()], next_cursor: null })),
    payslipDetail: vi.fn<PayslipsApi["payslipDetail"]>(() => ok({ payslip: detail() })),
    payslipDelete: vi.fn<PayslipsApi["payslipDelete"]>(() => ok({ deleted: true as const })),
    payslipLinkCandidates: vi.fn<PayslipsApi["payslipLinkCandidates"]>(() => ok({ payslip_id: ID, version: 2, candidates: [candidate()] })),
    payslipLink: vi.fn<PayslipsApi["payslipLink"]>(() => ok({ payslip: detail({
      linked: true, version: 3, linked_transaction: { account_id: "local-a", entry_reference: "synthetic-ref-1" } }) })),
    payslipUnlink: vi.fn<PayslipsApi["payslipUnlink"]>(() => ok({ payslip: detail({ version: 4 }) })),
  } satisfies PayslipsApi;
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
  for (let index = 0; index < 4; index += 1) {
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  }
}
async function render(api: ReturnType<typeof fakeApi>, onAccessLoss = vi.fn(() => false)): Promise<void> {
  await act(async () => {
    root.render(<PayslipsView api={api} accounts={[account({ display: null })]} locale="en" onAccessLoss={onAccessLoss} />);
    await Promise.resolve();
  });
  await settle();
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
async function type(element: HTMLInputElement | HTMLTextAreaElement, value: string): Promise<void> {
  const prototype = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  await act(async () => {
    Object.getOwnPropertyDescriptor(prototype, "value")?.set?.call(element, value);
    element.dispatchEvent(new Event("input", { bubbles: true }));
    await Promise.resolve();
  });
}
function field(name: string): HTMLInputElement {
  const found = host.querySelector<HTMLInputElement>(`[name="${name}"]`);
  if (found === null) throw new Error(`field ${name} missing`);
  return found;
}
function textArea(): HTMLTextAreaElement {
  const found = host.querySelector<HTMLTextAreaElement>("textarea[name=payslip_text]");
  if (found === null) throw new Error("payslip text missing");
  return found;
}
async function pickFile(file: File): Promise<void> {
  const input = field("payslip_pdf");
  await act(async () => {
    Object.defineProperty(input, "files", { value: [file], configurable: true });
    input.dispatchEvent(new Event("change", { bubbles: true }));
    await Promise.resolve();
  });
}

describe("payslips list", () => {
  it("shows period, amounts, status and the linked badge, and pages with the cursor", async () => {
    const api = fakeApi();
    api.payslipsList.mockImplementationOnce(() => ok({ payslips: [summary(), summary({ id: ID2, status: "draft", linked: false,
      pay_period: null })], next_cursor: ID2 }));
    api.payslipsList.mockImplementationOnce(() => ok({ payslips: [summary({ id: "cccccccc-3333-4333-8333-cccccccccccc",
      pay_period: "2026-09", linked: true })], next_cursor: null }));
    await render(api);
    expect(host.querySelectorAll(".budget-status-region:empty")).toHaveLength(1);
    const text = host.textContent;
    expect(text).toContain("October 2026");
    expect(text).toContain("5,800.00 PLN");
    expect(text).toContain("8,000.00 PLN");
    expect(text).toContain("Confirmed");
    expect(text).toContain("Draft");
    expect(text).toContain("Pay period not set");
    expect(api.payslipsList).toHaveBeenCalledWith({ limit: 50 });
    await click(button("Load more payslips"));
    expect(api.payslipsList).toHaveBeenLastCalledWith({ limit: 50, cursor: ID2 });
    expect(host.textContent).toContain("September 2026");
    expect(host.querySelectorAll(".budget-payslip-badge")).toHaveLength(1);
    expect(host.textContent).not.toContain("Load more payslips");
  });

  it("shows the empty state", async () => {
    const api = fakeApi();
    api.payslipsList.mockImplementation(() => ok({ payslips: [], next_cursor: null }));
    await render(api);
    expect(host.textContent).toContain("No payslips yet.");
  });

  it("hands access loss to the parent without its own message", async () => {
    const api = fakeApi();
    api.payslipsList.mockImplementation(() => fail(403, "budget_forbidden"));
    const onAccessLoss = vi.fn(() => true);
    await render(api, onAccessLoss);
    expect(onAccessLoss).toHaveBeenCalledWith({ ok: false, status: 403, error: "budget_forbidden" });
    expect(host.querySelector("[role=alert]")).toBeNull();
  });
});

describe("adding a payslip", () => {
  it("parses pasted text into a confirm form that submits only on Confirm", async () => {
    const api = fakeApi();
    await render(api);
    await click(button("Add payslip"));
    await type(textArea(), "Synthetic payslip text");
    await click(button("Read pasted text"));
    expect(api.payslipParseText).toHaveBeenCalledWith("Synthetic payslip text");
    const dialog = host.querySelector("[role=dialog]");
    expect(dialog?.getAttribute("aria-label")).toBe("Check and confirm the payslip");
    expect(host.textContent).toContain("may be wrong or incomplete");
    expect(host.textContent).toContain("did not match the pay period");
    expect(field("gross_amount").value).toBe("8000.00");
    expect(field("payment_date").value).toBe("");
    const review = [...host.querySelectorAll("[data-needs-review=true]")].map((item) => item.getAttribute("data-field")).sort();
    expect(review).toEqual(["employer_name", "employer_nip", "payment_date"]);
    expect(api.payslipConfirm).not.toHaveBeenCalled();

    await type(field("employer_name"), "Synthetic Works");
    expect(host.querySelector("[data-field=employer_name]")?.getAttribute("data-needs-review")).toBeNull();
    await type(field("net_amount"), "5 800,00");
    await click(button("Add deduction"));
    await type(field("component_amount_0"), "160");
    await click(button("Confirm payslip"));
    expect(api.payslipConfirm).toHaveBeenCalledWith({
      payslip_id: ID, expected_version: 1, employer_name: "Synthetic Works", employer_nip: null, pay_period: "2026-10",
      payment_date: null, gross_amount: "8000.00", net_amount: "5800.00", pit_advance: "600.00",
      social_employee: "1096.80", health: "503.20", components: [{ code: "ppk_employee", amount: "160.00" }],
    });
    expect(host.textContent).toContain("The payslip was confirmed.");
    expect(api.payslipDetail).toHaveBeenCalledWith(ID);
    expect(host.querySelector("[role=dialog]")?.getAttribute("aria-label")).toBe("Payslip for October 2026");
  });

  it("checks required and malformed fields locally", async () => {
    const api = fakeApi();
    api.payslipParseText.mockImplementation(() => ok({ payslip_id: ID, version: 1, draft: draft({
      net_amount: null, missing: ["net_amount"], flags: ["net_amount_invalid"] }) }));
    await render(api);
    await click(button("Add payslip"));
    await type(textArea(), "Synthetic");
    await click(button("Read pasted text"));
    expect(host.textContent).toContain("Some lines could not be read");
    await click(button("Confirm payslip"));
    expect(host.textContent).toContain("Pay period, gross pay and net pay are required.");
    await type(field("net_amount"), "12.345");
    await click(button("Confirm payslip"));
    expect(host.textContent).toContain("Check these fields: Net pay");
    expect(api.payslipConfirm).not.toHaveBeenCalled();
  });

  it("maps a confirm-time error and keeps the form open", async () => {
    const api = fakeApi();
    api.payslipConfirm.mockImplementation(() => fail(422, "budget_payslip_sensitive_field"));
    await render(api);
    await click(button("Add payslip"));
    await type(textArea(), "Synthetic");
    await click(button("Read pasted text"));
    await click(button("Confirm payslip"));
    expect(host.textContent).toContain("The employer name looks like personal data");
    expect(host.querySelector("[role=dialog]")).not.toBeNull();
  });

  it("refuses an oversized PDF before reading or uploading it", async () => {
    const api = fakeApi();
    const readSpy = vi.spyOn(FileReader.prototype, "readAsArrayBuffer");
    await render(api);
    await click(button("Add payslip"));
    await pickFile(new File([new Uint8Array(PAYSLIP_PDF_MAX_BYTES + 1)], "synthetic.pdf", { type: "application/pdf" }));
    expect(host.textContent).toContain("This PDF is larger than 5 MB.");
    expect(button("Read PDF file").disabled).toBe(true);
    expect(readSpy).not.toHaveBeenCalled();
    expect(api.payslipParsePdf).not.toHaveBeenCalled();
    readSpy.mockRestore();
  });

  it("uploads a small PDF as base64 and opens the draft", async () => {
    const api = fakeApi();
    await render(api);
    await click(button("Add payslip"));
    await pickFile(new File([new Uint8Array([0x25, 0x50, 0x44, 0x46])], "synthetic.pdf", { type: "application/pdf" }));
    await click(button("Read PDF file"));
    await settle();
    expect(api.payslipParsePdf).toHaveBeenCalledWith("JVBERg==");
    expect(host.querySelector("[role=dialog]")?.getAttribute("aria-label")).toBe("Check and confirm the payslip");
  });

  it.each([
    ["budget_payslip_encrypted_pdf", 422, "password-protected"],
    ["budget_payslip_pdf_too_many_pages", 422, "more than 10 pages"],
    ["budget_payslip_invalid_pdf", 422, "not a valid PDF"],
    ["budget_payslip_pdf_no_text", 422, "no readable text"],
    ["budget_payslip_pdf_too_large", 413, "too large or too complex"],
    ["budget_payslip_parser_unavailable", 503, "PDF reader is unavailable"],
    ["budget_payslip_pdf_parse_timeout", 503, "took too long"],
    ["budget_payslip_quota_exceeded", 413, "too many unconfirmed drafts"],
    ["budget_internal_error", 500, "The operation failed"],
  ])("maps the PDF error %s", async (code, status, message) => {
    const api = fakeApi();
    api.payslipParsePdf.mockImplementation(() => fail(status, code));
    await render(api);
    await click(button("Add payslip"));
    await pickFile(new File([new Uint8Array([1, 2, 3])], "synthetic.pdf"));
    await click(button("Read PDF file"));
    await settle();
    expect(host.querySelector(".budget-payslip-add [role=alert]")?.textContent).toContain(message);
    expect(host.querySelector("[role=dialog]")).toBeNull();
  });

  it("maps a text parse error", async () => {
    const api = fakeApi();
    api.payslipParseText.mockImplementation(() => fail(422, "budget_payslip_not_a_payslip"));
    await render(api);
    await click(button("Add payslip"));
    await type(textArea(), "Synthetic");
    await click(button("Read pasted text"));
    expect(host.textContent).toContain("This does not look like a payslip.");
  });
});

describe("payslip detail", () => {
  async function openFirst(api: ReturnType<typeof fakeApi>) {
    await render(api);
    await click(button("Open payslip"));
  }

  it("shows the breakdown", async () => {
    const api = fakeApi();
    await openFirst(api);
    const text = host.querySelector("[role=dialog]")?.textContent ?? "";
    for (const part of ["Gross pay", "8,000.00 PLN", "Income tax advance", "600.00 PLN", "Social security contributions (ZUS)",
      "1,096.80 PLN", "Health insurance contribution", "503.20 PLN", "PPK employee contribution", "160.00 PLN", "Net pay",
      "5,800.00 PLN", "Synthetic Works"]) {
      expect(text).toContain(part);
    }
  });

  it("deletes only after the confirmation step", async () => {
    const api = fakeApi();
    await openFirst(api);
    await click(button("Delete payslip"));
    expect(api.payslipDelete).not.toHaveBeenCalled();
    expect(host.querySelector("[role=alertdialog]")?.textContent).toContain("Delete this payslip?");
    await click(button("Yes, delete payslip"));
    expect(api.payslipDelete).toHaveBeenCalledWith({ payslip_id: ID, expected_version: 2 });
    expect(host.querySelector("[role=dialog]")).toBeNull();
    expect(host.textContent).toContain("The payslip was deleted.");
  });

  it("lets the owner pick a salary credit and links it with its fingerprint", async () => {
    const api = fakeApi();
    await openFirst(api);
    await click(button("Find salary credit"));
    expect(api.payslipLinkCandidates).toHaveBeenCalledWith(ID);
    expect(api.payslipLink).not.toHaveBeenCalled();
    const text = host.textContent;
    expect(text).toContain("Oct 28, 2026");
    expect(text).toContain("•• 0001");
    await click(button("Link this credit"));
    expect(api.payslipLink).toHaveBeenCalledWith({ payslip_id: ID, expected_version: 2, account_id: "local-a",
      entry_reference: "synthetic-ref-1", fingerprint: "a".repeat(64) });
    expect(host.textContent).toContain("The payslip was linked to the salary credit.");
    expect(host.textContent).toContain("Linked to a credit on Account 1.");
    expect(host.textContent).toContain("Bank reference: synthetic-ref-1");
  });

  it("refreshes the candidates after a stale 409", async () => {
    const api = fakeApi();
    api.payslipLink.mockImplementation(() => fail(409, "budget_payslip_stale_link"));
    await openFirst(api);
    await click(button("Find salary credit"));
    api.payslipLinkCandidates.mockImplementation(() => ok({ payslip_id: ID, version: 2, candidates: [] }));
    await click(button("Link this credit"));
    expect(host.textContent).toContain("This credit can no longer be linked.");
    expect(api.payslipLinkCandidates).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("No booked credit equal to the net pay");
    expect(api.payslipDetail).toHaveBeenCalledTimes(2);
  });

  it("reloads the payslip after a version conflict", async () => {
    const api = fakeApi();
    api.payslipLink.mockImplementation(() => fail(409, "budget_payslip_conflict"));
    await openFirst(api);
    await click(button("Find salary credit"));
    await click(button("Link this credit"));
    expect(host.textContent).toContain("The payslip was changed in the meantime.");
    expect(api.payslipDetail).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain("Link this credit");
  });

  it("unlinks a linked payslip", async () => {
    const api = fakeApi();
    api.payslipDetail.mockImplementation(() => ok({ payslip: detail({ linked: true, version: 3,
      linked_transaction: { account_id: "local-z", entry_reference: "synthetic-ref-9" } }) }));
    await openFirst(api);
    expect(host.textContent).toContain("Linked to a credit on an unknown account.");
    expect(host.textContent).not.toContain("Edit figures");
    await click(button("Unlink credit"));
    expect(api.payslipUnlink).toHaveBeenCalledWith({ payslip_id: ID, expected_version: 3 });
    expect(host.textContent).toContain("The link to the salary credit was removed.");
    expect(host.textContent).toContain("Find salary credit");
  });

  it("re-checks that it is mounted after each await of a stale 409", async () => {
    const api = fakeApi();
    let settleLink: (value: BudgetResult<{ payslip: PayslipDetail }>) => void = () => undefined;
    api.payslipLink.mockImplementation(() => new Promise((resolve) => { settleLink = resolve; }));
    let settleCandidates: (value: BudgetResult<{ payslip_id: string; version: number; candidates: PayslipLinkCandidate[] }>) => void
      = () => undefined;
    await openFirst(api);
    await click(button("Find salary credit"));
    api.payslipLinkCandidates.mockImplementation(() => new Promise((resolve) => { settleCandidates = resolve; }));
    await click(button("Link this credit"));
    await act(async () => { settleLink({ ok: false, status: 409, error: "budget_payslip_stale_link" }); await Promise.resolve(); });
    await settle();
    expect(api.payslipLinkCandidates).toHaveBeenCalledTimes(2);
    await act(async () => { root.unmount(); await Promise.resolve(); });
    await act(async () => { settleCandidates({ ok: true, data: { payslip_id: ID, version: 2, candidates: [] } }); await Promise.resolve(); });
    await settle();
    // Unmounted: no follow-up detail reload.
    expect(api.payslipDetail).toHaveBeenCalledTimes(1);
    root = createRoot(host);
  });

  it("keeps the parse warning and review marks when a draft is reopened in the same session", async () => {
    const api = fakeApi();
    api.payslipParseText.mockImplementation(() => ok({ payslip_id: ID, version: 1, draft: draft({ flags: ["net_mismatch"],
      payment_date: "2026-10-28" }) }));
    api.payslipsList.mockImplementation(() => ok({ payslips: [summary({ status: "draft", version: 1 })], next_cursor: null }));
    api.payslipDetail.mockImplementation(() => ok({ payslip: detail({ status: "draft", version: 1 }) }));
    await render(api);
    await click(button("Add payslip"));
    await type(textArea(), "Synthetic");
    await click(button("Read pasted text"));
    expect(host.textContent).toContain("Gross pay minus the deductions does not equal net pay.");
    await click(button("Close without confirming"));
    await click(button("Open payslip"));
    await click(button("Review and confirm"));
    expect(host.textContent).toContain("Gross pay minus the deductions does not equal net pay.");
    for (const name of ["gross_amount", "net_amount", "pit_advance", "social_employee", "health", "pay_period"]) {
      expect(host.querySelector(`[data-field=${name}]`)?.getAttribute("data-needs-review"), name).toBe("true");
    }
  });

  it("asks to confirm a draft before linking and reopens it in the form", async () => {
    const api = fakeApi();
    api.payslipDetail.mockImplementation(() => ok({ payslip: detail({ status: "draft", version: 1, health: null }) }));
    await openFirst(api);
    expect(host.textContent).toContain("Confirm the payslip before linking it");
    await click(button("Review and confirm"));
    expect(host.querySelector("[role=dialog]")?.getAttribute("aria-label")).toBe("Check and confirm the payslip");
    expect(host.querySelector("[data-field=health]")?.getAttribute("data-needs-review")).toBe("true");
  });
});
