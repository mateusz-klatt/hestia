// Pure payslip model: wire types, the advisory-draft → confirm-form mapping, client-side checks and error
// keys. Parsed values are suggestions only: a field the parser could not read or verify starts empty and is
// marked for review, and nothing becomes a confirm request until the owner submits the form.
import type { components } from "../api/openapi";
import type { MessageKey } from "../i18n/locales/en";

type Schemas = components["schemas"];
export type PayslipSummary = Schemas["BudgetPayslipSummary"];
export type PayslipDetail = Schemas["BudgetPayslipDetail"];
export type PayslipDraft = Schemas["BudgetPayslipDraft"];
export type PayslipParseResult = Schemas["BudgetPayslipParseResult"];
export type PayslipResult = Schemas["BudgetPayslipResult"];
export type PayslipListResult = Schemas["BudgetPayslipListResult"];
export type PayslipDeleteResult = Schemas["BudgetPayslipDeleteResult"];
export type PayslipLinkCandidate = Schemas["BudgetPayslipLinkCandidate"];
export type PayslipLinkCandidatesResult = Schemas["BudgetPayslipLinkCandidatesResult"];
export type PayslipConfirmRequest = Schemas["BudgetPayslipConfirmRequest"];
export type PayslipLinkRequest = Schemas["BudgetPayslipLinkRequest"];
export type PayslipComponentCode = Schemas["BudgetPayslipComponentInput"]["code"];
export interface PayslipListRequest { limit?: number; cursor?: string | null }
export interface PayslipVersionedRequest { payslip_id: string; expected_version: number }

/** The documented decoded PDF cap (api_contract.PAYSLIP_PDF_MAX_BYTES); checked before any upload. */
export const PAYSLIP_PDF_MAX_MB = 5;
export const PAYSLIP_PDF_MAX_BYTES = PAYSLIP_PDF_MAX_MB * 1024 * 1024;
export const PAYSLIP_PDF_MAX_PAGES = 10;
export const PAYSLIP_TEXT_MAX_CHARS = 65536;
export const PAYSLIP_PAGE_LIMIT = 50;
export const PAYSLIP_CURRENCY = "PLN";
export const PAYSLIPS_DISABLED = "budget_payslips_disabled";

export const PAYSLIP_HEADLINE_FIELDS = [
  "employer_name", "employer_nip", "pay_period", "payment_date", "gross_amount",
  "net_amount", "pit_advance", "social_employee", "health",
] as const;
export type PayslipField = typeof PAYSLIP_HEADLINE_FIELDS[number];
export const PAYSLIP_MONEY_FIELDS = ["gross_amount", "net_amount", "pit_advance", "social_employee", "health"] as const;
const REQUIRED_FIELDS: readonly PayslipField[] = ["pay_period", "gross_amount", "net_amount"];

export const PAYSLIP_COMPONENT_CODES: readonly PayslipComponentCode[] = [
  "ppk_employee", "benefit_package", "union_fee", "employee_loan", "non_cash_benefit", "other_deduction",
];

export const PAYSLIP_FIELD_KEYS: Readonly<Record<PayslipField, MessageKey>> = {
  employer_name: "budget.payslips.employerName",
  employer_nip: "budget.payslips.employerNip",
  pay_period: "budget.payslips.period",
  payment_date: "budget.payslips.paymentDate",
  gross_amount: "budget.payslips.gross",
  net_amount: "budget.payslips.net",
  pit_advance: "budget.payslips.pitAdvance",
  social_employee: "budget.payslips.social",
  health: "budget.payslips.health",
};

export const PAYSLIP_COMPONENT_KEYS: Readonly<Record<PayslipComponentCode, MessageKey>> = {
  ppk_employee: "budget.payslips.components.ppk_employee",
  benefit_package: "budget.payslips.components.benefit_package",
  union_fee: "budget.payslips.components.union_fee",
  employee_loan: "budget.payslips.components.employee_loan",
  non_cash_benefit: "budget.payslips.components.non_cash_benefit",
  other_deduction: "budget.payslips.components.other_deduction",
};

export const PAYSLIP_STATUS_KEYS: Readonly<Record<PayslipSummary["status"], MessageKey>> = {
  draft: "budget.payslips.statuses.draft",
  confirmed: "budget.payslips.statuses.confirmed",
};

/** Draft-level review hints with their own explanation. `<field>_invalid` flags mark single fields instead. */
const FLAG_MESSAGES: Readonly<Record<string, MessageKey>> = {
  net_mismatch: "budget.payslips.flags.net_mismatch",
  social_parts_mismatch: "budget.payslips.flags.social_parts_mismatch",
  payment_date_unverified: "budget.payslips.flags.payment_date_unverified",
};
/** Fields a draft-level flag puts in doubt: their values stay, but each one is marked for review. */
const FLAG_FIELDS: Readonly<Record<string, readonly PayslipField[]>> = {
  net_mismatch: PAYSLIP_MONEY_FIELDS,
  social_parts_mismatch: ["social_employee"],
  payment_date_unverified: ["payment_date"],
};
/** Flags whose field must never be prefilled, even if a value came back with it. */
const UNTRUSTED_FIELD_FLAGS: Readonly<Record<string, PayslipField>> = {
  payment_date_unverified: "payment_date",
};

export interface PayslipComponentRow { code: PayslipComponentCode; amount: string }

export interface PayslipForm {
  payslipId: string;
  version: number;
  status: PayslipSummary["status"];
  fields: Record<PayslipField, string>;
  components: PayslipComponentRow[];
  /** Fields marked "needs review"; a mark clears once the owner edits that field. */
  review: ReadonlySet<PayslipField>;
  /** Message keys for the draft-level hints the parser returned. */
  notes: MessageKey[];
  draftExpiresAt: number | null;
}

function isField(name: string): name is PayslipField {
  return (PAYSLIP_HEADLINE_FIELDS as readonly string[]).includes(name);
}

function isComponentCode(code: string): code is PayslipComponentCode {
  return (PAYSLIP_COMPONENT_CODES as readonly string[]).includes(code);
}

function fieldValues(source: Pick<PayslipDetail, PayslipField>, untrusted: ReadonlySet<PayslipField>): Record<PayslipField, string> {
  const fields = {} as Record<PayslipField, string>;
  for (const name of PAYSLIP_HEADLINE_FIELDS) {
    fields[name] = untrusted.has(name) ? "" : (source[name] ?? "");
  }
  return fields;
}

/** The confirm form for a freshly parsed advisory draft. Every empty, missing or flagged field is marked. */
export function formFromDraft(draft: PayslipDraft): PayslipForm {
  const untrusted = new Set<PayslipField>();
  const review = new Set<PayslipField>();
  const invalidComponents = new Set<string>();
  const notes: MessageKey[] = [];
  let unreadable = false;
  for (const flag of draft.flags) {
    const message = FLAG_MESSAGES[flag];
    if (message !== undefined && !notes.includes(message)) notes.push(message);
    for (const name of FLAG_FIELDS[flag] ?? []) review.add(name);
    const blocked = UNTRUSTED_FIELD_FLAGS[flag];
    if (blocked !== undefined) untrusted.add(blocked);
    const invalid = /^(.+)_invalid$/.exec(flag)?.[1];
    if (invalid !== undefined) {
      unreadable = true;
      if (isField(invalid)) {
        untrusted.add(invalid);
        review.add(invalid);
      } else {
        invalidComponents.add(invalid);
      }
    }
  }
  if (unreadable) notes.push("budget.payslips.flags.unreadable");
  for (const name of draft.missing) if (isField(name)) review.add(name);
  const fields = fieldValues(draft, untrusted);
  for (const name of PAYSLIP_HEADLINE_FIELDS) if (fields[name] === "") review.add(name);
  return {
    payslipId: draft.id,
    version: draft.version,
    status: draft.status,
    fields,
    components: draft.components
      .filter((part) => isComponentCode(part.code) && !invalidComponents.has(part.code))
      .map((part) => ({ code: part.code, amount: part.amount })),
    review,
    notes,
    draftExpiresAt: draft.draft_expires_at,
  };
}

/** Review hints from a draft's original parse, kept in memory for the session: a stored draft read back from
 *  detail has no flags, so these restore its warnings when it is reopened. */
export interface DraftReview { notes: readonly MessageKey[] }
export interface DraftReviewStore {
  get: (payslipId: string) => DraftReview | undefined;
  remember: (form: PayslipForm) => void;
  forget: (payslipId: string) => void;
}

export function createDraftReviewStore(): DraftReviewStore {
  const drafts = new Map<string, DraftReview>();
  return {
    get: (payslipId) => drafts.get(payslipId),
    remember: (form) => { drafts.set(form.payslipId, { notes: [...form.notes] }); },
    forget: (payslipId) => { drafts.delete(payslipId); },
  };
}

/** The form for reviewing a stored payslip again (a draft from the list, or an unlinked confirmed one).
 *  A draft's values are still unconfirmed parser output, so every headline field is marked for review. */
export function formFromDetail(detail: PayslipDetail, remembered?: DraftReview): PayslipForm {
  const fields = fieldValues(detail, new Set());
  const draft = detail.status === "draft";
  const review = new Set<PayslipField>(draft ? PAYSLIP_HEADLINE_FIELDS : []);
  return {
    payslipId: detail.id,
    version: detail.version,
    status: detail.status,
    fields,
    components: detail.components.map((part) => ({ code: part.code, amount: part.amount })),
    review,
    notes: draft && remembered !== undefined ? [...remembered.notes] : [],
    draftExpiresAt: detail.draft_expires_at,
  };
}

export function editFormField(form: PayslipForm, name: PayslipField, value: string): PayslipForm {
  const review = new Set(form.review);
  review.delete(name);
  return { ...form, fields: { ...form.fields, [name]: value }, review };
}

const MONEY = /^(?:0|[1-9][0-9]{0,6})\.[0-9]{2}$/;
const PERIOD = /^[0-9]{4}-(?:0[1-9]|1[0-2])$/;
const DAY = /^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])$/;
const NIP_WEIGHTS = [6, 5, 7, 2, 3, 4, 5, 6, 7];

/** "1 234,5" → "1234.50". Returns null when the text is not a plain non-negative amount. */
export function normalizeMoney(text: string): string | null {
  const compact = text.replace(/[\s\u00a0\u202f]/g, "").replace(",", ".");
  const match = /^([0-9]+)(?:\.([0-9]{0,2}))?$/.exec(compact);
  if (match === null) return null;
  const whole = (match[1] ?? "").replace(/^0+(?=\d)/, "");
  const value = `${whole}.${(match[2] ?? "").padEnd(2, "0")}`;
  return MONEY.test(value) ? value : null;
}

export function validNip(text: string): boolean {
  if (!/^[0-9]{10}$/.test(text)) return false;
  const digits = Array.from(text, Number);
  const sum = NIP_WEIGHTS.reduce((total, weight, index) => total + weight * (digits[index] ?? 0), 0);
  const check = sum % 11;
  return check !== 10 && check === digits[9];
}

export type ConfirmBuild =
  | { ok: true; request: PayslipConfirmRequest }
  | { ok: false; error: "missingRequired" | "duplicateComponent" }
  | { ok: false; error: "invalidFields"; fields: PayslipField[]; components: number[] };

/** Builds the explicit confirm request from exactly what the form shows; nothing is taken from the draft. */
export function buildConfirmRequest(form: PayslipForm): ConfirmBuild {
  const values = {} as Record<PayslipField, string | null>;
  const invalid: PayslipField[] = [];
  for (const name of PAYSLIP_HEADLINE_FIELDS) {
    const raw = form.fields[name].trim();
    if (raw === "") {
      values[name] = null;
      continue;
    }
    let value: string | null = raw;
    if ((PAYSLIP_MONEY_FIELDS as readonly string[]).includes(name)) value = normalizeMoney(raw);
    else if (name === "pay_period") value = PERIOD.test(raw) ? raw : null;
    else if (name === "payment_date") value = DAY.test(raw) ? raw : null;
    else if (name === "employer_nip") {
      const digits = raw.replace(/[\s-]/g, "");
      value = validNip(digits) ? digits : null;
    } else if (raw.length > 128 || /[\p{Cc}\u2028\u2029]/u.test(raw)) value = null;
    if (value === null) invalid.push(name);
    values[name] = value;
  }
  const badComponents: number[] = [];
  const components = form.components.map((part, index) => {
    const amount = normalizeMoney(part.amount);
    if (amount === null) badComponents.push(index);
    return { code: part.code, amount: amount ?? "" };
  });
  if (REQUIRED_FIELDS.some((name) => form.fields[name].trim() === "")) return { ok: false, error: "missingRequired" };
  if (invalid.length > 0 || badComponents.length > 0) {
    return { ok: false, error: "invalidFields", fields: invalid, components: badComponents };
  }
  if (new Set(components.map((part) => part.code)).size !== components.length) {
    return { ok: false, error: "duplicateComponent" };
  }
  return {
    ok: true,
    request: {
      payslip_id: form.payslipId,
      expected_version: form.version,
      employer_name: values.employer_name,
      employer_nip: values.employer_nip,
      pay_period: values.pay_period,
      payment_date: values.payment_date,
      gross_amount: values.gross_amount,
      net_amount: values.net_amount,
      pit_advance: values.pit_advance,
      social_employee: values.social_employee,
      health: values.health,
      components,
    },
  };
}

/** The first component code not already used, so "add deduction" never creates a duplicate row. */
export function nextComponentCode(rows: readonly PayslipComponentRow[]): PayslipComponentCode | null {
  return PAYSLIP_COMPONENT_CODES.find((code) => !rows.some((row) => row.code === code)) ?? null;
}

export function isPayslipsDisabled(result: { ok: boolean; status?: number; error?: string }): boolean {
  return !result.ok && result.status === 404 && result.error === PAYSLIPS_DISABLED;
}

const ERROR_KEYS: Readonly<Record<string, MessageKey>> = {
  budget_payslip_text_invalid: "budget.payslips.errors.text_invalid",
  budget_payslip_text_too_large: "budget.payslips.errors.text_too_large",
  budget_payslip_not_a_payslip: "budget.payslips.errors.not_a_payslip",
  budget_payslip_unsupported_document: "budget.payslips.errors.unsupported_document",
  budget_payslip_ambiguous: "budget.payslips.errors.ambiguous",
  budget_payslip_multi_period: "budget.payslips.errors.multi_period",
  budget_payslip_unsupported_currency: "budget.payslips.errors.unsupported_currency",
  budget_payslip_amount_out_of_range: "budget.payslips.errors.amount_out_of_range",
  budget_payslip_no_totals: "budget.payslips.errors.no_totals",
  budget_payslip_negative_amount: "budget.payslips.errors.negative_amount",
  budget_payslip_amount_invalid: "budget.payslips.errors.amount_invalid",
  budget_payslip_invalid_request: "budget.payslips.errors.invalid_request",
  budget_payslip_sensitive_field: "budget.payslips.errors.sensitive_field",
  budget_payslip_not_found: "budget.payslips.errors.not_found",
  budget_payslip_conflict: "budget.payslips.errors.conflict",
  budget_payslip_stale_link: "budget.payslips.errors.stale_link",
  budget_payslip_quota_exceeded: "budget.payslips.errors.quota_exceeded",
  budget_payslip_invalid_pdf: "budget.payslips.errors.invalid_pdf",
  budget_payslip_encrypted_pdf: "budget.payslips.errors.encrypted_pdf",
  budget_payslip_pdf_too_large: "budget.payslips.errors.pdf_too_large",
  budget_payslip_pdf_too_many_pages: "budget.payslips.errors.pdf_too_many_pages",
  budget_payslip_pdf_no_text: "budget.payslips.errors.pdf_no_text",
  budget_payslip_parser_unavailable: "budget.payslips.errors.parser_unavailable",
  budget_payslip_pdf_parse_timeout: "budget.payslips.errors.pdf_parse_timeout",
  budget_forbidden: "budget.payslips.errors.forbidden",
  budget_network: "budget.payslips.errors.network",
};

/** A localized message key for any payslip error code; unknown codes get the generic message. */
export function payslipErrorKey(error: string): MessageKey {
  return ERROR_KEYS[error] ?? "budget.payslips.errors.generic";
}

/** Standard padded base64 of the bytes, built in chunks so large files never overflow the call stack. */
export function encodeBase64(bytes: Uint8Array): string {
  const chunk = 0x8000;
  let binary = "";
  for (let start = 0; start < bytes.length; start += chunk) {
    binary += String.fromCharCode(...bytes.subarray(start, start + chunk));
  }
  return btoa(binary);
}

/** Reads a local file with FileReader and returns its base64; the bytes stay in memory only. */
export function readFileBase64(file: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const { result } = reader;
      if (result instanceof ArrayBuffer) resolve(encodeBase64(new Uint8Array(result)));
      else reject(new Error("unreadable"));
    };
    reader.onerror = () => { reject(new Error("unreadable")); };
    reader.readAsArrayBuffer(file);
  });
}

/** "2026-11" → "November 2026" in the UI locale; anything else is shown as stored. */
export function formatPeriod(period: string | null, locale: string): string | null {
  if (period === null) return null;
  const match = /^(\d{4})-(\d{2})$/.exec(period);
  if (match === null) return period;
  const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, 1));
  return new Intl.DateTimeFormat(locale, { calendar: "gregory", month: "long", year: "numeric", timeZone: "UTC" }).format(date);
}

/** "2026-11-28" → a medium locale date; anything else is shown as stored. */
export function formatDay(day: string, locale: string): string;
export function formatDay(day: string | null, locale: string): string | null;
export function formatDay(day: string | null, locale: string): string | null {
  if (day === null) return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(day);
  if (match === null) return day;
  const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
  return new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeZone: "UTC" }).format(date);
}
