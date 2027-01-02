// Synthetic data only: no real payslips, employers, NIPs or amounts.
import { describe, expect, it } from "vitest";
import {
  PAYSLIP_HEADLINE_FIELDS,
  buildConfirmRequest,
  createDraftReviewStore,
  editFormField,
  encodeBase64,
  formFromDetail,
  formFromDraft,
  formatDay,
  formatPeriod,
  isPayslipsDisabled,
  nextComponentCode,
  normalizeMoney,
  payslipErrorKey,
  readFileBase64,
  validNip,
} from "./payslips_model";
import type { PayslipDetail, PayslipDraft } from "./payslips_model";

const ID = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa";

function payslipDetail(overrides: Partial<PayslipDetail> = {}): PayslipDetail {
  return {
    id: ID, status: "confirmed", source_kind: "paste", currency: "PLN",
    employer_name: "Synthetic Works", employer_nip: "1234563218", pay_period: "2026-10", payment_date: "2026-10-28",
    gross_amount: "8000.00", net_amount: "5800.00", pit_advance: "600.00", social_employee: "1096.80", health: "503.20",
    linked: false, version: 2, draft_expires_at: null, created_at: 1_800_000_000, updated_at: 1_800_000_000,
    components: [], linked_transaction: null, ...overrides,
  };
}

function draft(overrides: Partial<PayslipDraft> = {}): PayslipDraft {
  return {
    ...payslipDetail({ status: "draft", version: 1, employer_name: null, employer_nip: null, draft_expires_at: 1_800_086_400 }),
    missing: [], flags: [], ...overrides,
  };
}

describe("formFromDraft", () => {
  it("copies parsed values into editable fields and marks every empty field for review", () => {
    const form = formFromDraft(draft({ components: [{ code: "ppk_employee", amount: "160.00" }] }));
    expect(form.fields.gross_amount).toBe("8000.00");
    expect(form.fields.employer_name).toBe("");
    expect([...form.review].sort()).toEqual(["employer_name", "employer_nip"]);
    expect(form.components).toEqual([{ code: "ppk_employee", amount: "160.00" }]);
    expect(form.notes).toEqual([]);
    expect(form.version).toBe(1);
  });

  it("never prefills a flagged field, even when a value came back with the flag", () => {
    const form = formFromDraft(draft({
      flags: ["payment_date_unverified", "health_invalid", "union_fee_invalid"],
      components: [{ code: "union_fee", amount: "20.00" }, { code: "ppk_employee", amount: "160.00" }],
    }));
    expect(form.fields.payment_date).toBe("");
    expect(form.fields.health).toBe("");
    expect(form.review.has("payment_date")).toBe(true);
    expect(form.review.has("health")).toBe(true);
    expect(form.components).toEqual([{ code: "ppk_employee", amount: "160.00" }]);
    expect(form.notes).toEqual(["budget.payslips.flags.payment_date_unverified", "budget.payslips.flags.unreadable"]);
  });

  it("keeps cross-check values but marks the fields they put in doubt", () => {
    const form = formFromDraft(draft({ flags: ["net_mismatch", "social_parts_mismatch", "net_mismatch"], missing: ["pay_period"] }));
    expect(form.fields.net_amount).toBe("5800.00");
    for (const name of ["gross_amount", "net_amount", "pit_advance", "social_employee", "health", "pay_period"] as const) {
      expect(form.review.has(name), name).toBe(true);
    }
    expect(form.notes).toEqual(["budget.payslips.flags.net_mismatch", "budget.payslips.flags.social_parts_mismatch"]);
  });

  it("produces a confirm request only from what the form shows", () => {
    const form = formFromDraft(draft({ flags: ["payment_date_unverified"] }));
    const built = buildConfirmRequest(form);
    expect(built).toEqual({ ok: true, request: expect.objectContaining({ payment_date: null, employer_name: null }) as unknown });
  });
});

describe("formFromDetail and editing", () => {
  it("marks every field of a stored draft for review but nothing on a confirmed payslip", () => {
    const reopened = formFromDetail(payslipDetail({ status: "draft" }));
    expect([...reopened.review].sort()).toEqual([...PAYSLIP_HEADLINE_FIELDS].sort());
    expect(reopened.fields.gross_amount).toBe("8000.00");
    expect(reopened.notes).toEqual([]);
    expect(formFromDetail(payslipDetail({ health: null })).review.size).toBe(0);
  });

  it("restores a draft's parse notes from the session store, never for confirmed payslips", () => {
    const store = createDraftReviewStore();
    store.remember(formFromDraft(draft({ flags: ["net_mismatch"] })));
    expect(formFromDetail(payslipDetail({ status: "draft" }), store.get(ID)).notes)
      .toEqual(["budget.payslips.flags.net_mismatch"]);
    expect(formFromDetail(payslipDetail(), store.get(ID)).notes).toEqual([]);
    store.forget(ID);
    expect(store.get(ID)).toBeUndefined();
  });

  it("clears the review mark of an edited field", () => {
    const form = editFormField(formFromDraft(draft()), "employer_name", "Synthetic Works");
    expect(form.review.has("employer_name")).toBe(false);
    expect(form.fields.employer_name).toBe("Synthetic Works");
  });
});

describe("buildConfirmRequest", () => {
  it("sends every headline field explicitly, normalising amounts and the NIP", () => {
    let form = formFromDetail(payslipDetail({ components: [{ code: "union_fee", amount: "20" }] }));
    form = editFormField(form, "gross_amount", "8 000,5");
    form = editFormField(form, "employer_nip", "123-456-32-18");
    form = editFormField(form, "pit_advance", " ");
    const built = buildConfirmRequest(form);
    if (!built.ok) throw new Error(built.error);
    expect(Object.keys(built.request).sort()).toEqual(
      [...PAYSLIP_HEADLINE_FIELDS, "components", "expected_version", "payslip_id"].sort());
    expect(built.request.gross_amount).toBe("8000.50");
    expect(built.request.employer_nip).toBe("1234563218");
    expect(built.request.pit_advance).toBeNull();
    expect(built.request.components).toEqual([{ code: "union_fee", amount: "20.00" }]);
    expect(built.request.expected_version).toBe(2);
  });

  it("requires the pay period, gross and net pay", () => {
    expect(buildConfirmRequest(editFormField(formFromDetail(payslipDetail()), "net_amount", ""))).toEqual(
      { ok: false, error: "missingRequired" });
  });

  it("names invalid fields and component rows", () => {
    let form = formFromDetail(payslipDetail({ components: [{ code: "union_fee", amount: "abc" }] }));
    form = editFormField(form, "employer_nip", "1234567890");
    form = editFormField(form, "pay_period", "2026-13");
    form = editFormField(form, "payment_date", "2026-02-30x");
    form = editFormField(form, "employer_name", "x".repeat(129));
    expect(buildConfirmRequest(form)).toEqual({
      ok: false, error: "invalidFields", fields: ["employer_name", "employer_nip", "pay_period", "payment_date"], components: [0],
    });
  });

  it("refuses duplicate component codes", () => {
    const form = formFromDetail(payslipDetail({ components: [
      { code: "union_fee", amount: "1.00" }, { code: "union_fee", amount: "2.00" }] }));
    expect(buildConfirmRequest(form)).toEqual({ ok: false, error: "duplicateComponent" });
  });
});

describe("helpers", () => {
  it("normalises money strictly", () => {
    expect(normalizeMoney("0")).toBe("0.00");
    expect(normalizeMoney("007,5")).toBe("7.50");
    expect(normalizeMoney("12345678")).toBeNull();
    expect(normalizeMoney("-1")).toBeNull();
    expect(normalizeMoney("1.234")).toBeNull();
  });

  it("checks the NIP checksum", () => {
    expect(validNip("1234563218")).toBe(true);
    expect(validNip("1234563219")).toBe(false);
    expect(validNip("123456321")).toBe(false);
  });

  it("offers the next unused component code", () => {
    expect(nextComponentCode([])).toBe("ppk_employee");
    expect(nextComponentCode([{ code: "ppk_employee", amount: "" }])).toBe("benefit_package");
    expect(nextComponentCode(["ppk_employee", "benefit_package", "union_fee", "employee_loan", "non_cash_benefit",
      "other_deduction"].map((code) => ({ code: code as "union_fee", amount: "" })))).toBeNull();
  });

  it("recognises only the flag-off 404", () => {
    expect(isPayslipsDisabled({ ok: false, status: 404, error: "budget_payslips_disabled" })).toBe(true);
    expect(isPayslipsDisabled({ ok: false, status: 404, error: "budget_payslip_not_found" })).toBe(false);
    expect(isPayslipsDisabled({ ok: true })).toBe(false);
  });

  it.each([
    ["budget_payslip_encrypted_pdf", "budget.payslips.errors.encrypted_pdf"],
    ["budget_payslip_pdf_too_many_pages", "budget.payslips.errors.pdf_too_many_pages"],
    ["budget_payslip_invalid_pdf", "budget.payslips.errors.invalid_pdf"],
    ["budget_payslip_pdf_no_text", "budget.payslips.errors.pdf_no_text"],
    ["budget_payslip_pdf_too_large", "budget.payslips.errors.pdf_too_large"],
    ["budget_payslip_parser_unavailable", "budget.payslips.errors.parser_unavailable"],
    ["budget_payslip_pdf_parse_timeout", "budget.payslips.errors.pdf_parse_timeout"],
    ["budget_payslip_quota_exceeded", "budget.payslips.errors.quota_exceeded"],
    ["budget_payslip_not_a_payslip", "budget.payslips.errors.not_a_payslip"],
    ["budget_payslip_stale_link", "budget.payslips.errors.stale_link"],
    ["budget_something_new", "budget.payslips.errors.generic"],
  ])("maps %s", (code, key) => {
    expect(payslipErrorKey(code)).toBe(key);
  });

  it("encodes standard padded base64 and reads files", async () => {
    expect(encodeBase64(new Uint8Array([0x25, 0x50, 0x44, 0x46, 0x2d]))).toBe("JVBERi0=");
    const big = new Uint8Array(70_000).fill(65);
    expect(atob(encodeBase64(big))).toHaveLength(70_000);
    await expect(readFileBase64(new Blob([new Uint8Array([0x25, 0x50, 0x44, 0x46])]))).resolves.toBe("JVBERg==");
  });

  it("formats periods and days, passing other text through", () => {
    expect(formatPeriod("2026-10", "en")).toBe("October 2026");
    expect(formatPeriod("2027-01", "fa")).toContain("ژانویه");
    expect(formatPeriod("2027-01", "fa")).not.toContain("دی");
    expect(formatPeriod(null, "en")).toBeNull();
    expect(formatPeriod("bad", "en")).toBe("bad");
    expect(formatDay("2026-10-28", "en")).toBe("Oct 28, 2026");
    expect(formatDay(null, "en")).toBeNull();
    expect(formatDay("bad", "en")).toBe("bad");
  });
});
