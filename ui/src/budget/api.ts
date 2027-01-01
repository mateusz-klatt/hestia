// Same-origin budget API calls use the HttpOnly session cookie and send JSON for mutations. Results are
// discriminated, never thrown, so a failed call cannot become an unhandled rejection. Nothing here persists
// financial data in the browser.
import { apiUrl } from "../api/client";
import { budgetAccess } from "./access";
import type { components } from "../api/openapi";
import type { BudgetAccount, BudgetCapabilities, BudgetConnection, BudgetConsent, BudgetConsentFlow,
  BudgetConsentReconcile, BudgetConsentRenewalReminders, BudgetCreditLimitValue, BudgetAccountHolderValue, BudgetJob, BudgetKind, BudgetBalances,
  BudgetLimit, BudgetOperation, BudgetTransactions, ConsentIntent } from "./model";
import { idempotencyKey } from "./model";
import type { AnalyticsCategory, AnalyticsForecast, AnalyticsInbox, AnalyticsInboxMarkRequest, AnalyticsInboxMarkSaved,
  AnalyticsMoney, AnalyticsMoneyFlow, AnalyticsMonthSettlement, AnalyticsMonthlyBudget, AnalyticsMonthlyBudgetCharts, AnalyticsMortgages, AnalyticsOverview, AnalyticsQuarantine,
  AnalyticsRecurring, AnalyticsRule, AnalyticsSpendingLimits, AnalyticsTransactions, AnalyticsTransactionsByKeysRequest,
  AnnotationRequest, AnnotationSaved, CategoryCreateRequest, CategorySaved, CategoryUpdateRequest, MonthSettledRequest, MortgagePaymentSaved,
  MortgagePaymentSetRequest, MortgageReferenceCandidates, MortgageSaveRequest, MortgageScheduleSaved, RuleCandidate, RulePreview, RuleSaved,
  SpendingLimitSaveRequest, SpendingLimitSaved, TransactionFilter, TransferDecisionRequest, TransferDecisionResult,
  TransferList, TransferQueue, UncategorisedGroups } from "./analytics/model";
import type {
  ReceiptAttachEvidenceRequest,
  ReceiptBulkPreviewResult,
  ReceiptConfirmRequest,
  ReceiptConfirmResult,
  ReceiptDeleteRequest,
  ReceiptDeleteResult,
  ReceiptDetailResult,
  ReceiptGmailStatus,
  ReceiptGmailSyncRequest,
  ReceiptGmailSyncResult,
  ReceiptGroupCandidatesResult,
  ReceiptGroupDetailResult,
  ReceiptGroupLinkRequest,
  ReceiptGroupLinkResult,
  ReceiptGroupUnlinkRequest,
  ReceiptGroupUnlinkResult,
  ReceiptListRequest,
  ReceiptListResult,
  ReceiptSearchRequest,
  ReceiptTransactionSearchRequest,
  ReceiptTransactionSearchResult,
} from "./receipts_model";
import type {
  PayslipConfirmRequest,
  PayslipDeleteResult,
  PayslipLinkCandidatesResult,
  PayslipLinkRequest,
  PayslipListRequest,
  PayslipListResult,
  PayslipParseResult,
  PayslipResult,
  PayslipVersionedRequest,
} from "./payslips_model";

const RECEIPT_CONTRACT_HEADER = "X-Hestia-Contract-Version";
export const RECEIPT_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.57.0" } as const;
const RECEIPT_GROUP_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.59.0" } as const;
const LINK_INDICATORS_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.60.0" } as const;
const UNCATEGORISED_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.72.0" } as const;
const RECEIPT_DISPLAY_NAME_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.61.0" } as const;
const QUARANTINE_CONTRACT_HEADERS = { "X-Hestia-Contract-Version": "0.63.0" } as const;
const MORTGAGE_REFERENCES_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.64.0" } as const;
const MORTGAGE_AUTO_PAID_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.88.0" } as const;
const FORECAST_LINK_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.78.0" } as const;
const MONTH_PACE_EVIDENCE_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.80.0" } as const;
const EXPECTED_RENT_PASS_THROUGH_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.89.0" } as const;
const RECEIPT_MULTI_STATUS_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.65.0" } as const;
const RECEIPTS_BY_ROW_KEYS_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.127.0" } as const;
const RECEIPT_TRANSACTION_SEARCH_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.67.0" } as const;
const RECEIPT_TRANSACTION_PICKER_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.77.0" } as const;
const RECEIPT_MATCH_RULE_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.68.0" } as const;
const RECEIPT_EVIDENCE_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.69.0" } as const;
const RECEIPT_FX_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.70.0" } as const;
const RECEIPT_BULK_PREVIEW_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.73.0" } as const;
const RECEIPT_SIMILAR_AMOUNT_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.75.0" } as const;
const RECEIPT_REVIEW_REASON_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.79.0" } as const;
const RECEIPT_CANDIDATE_TEXT_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.114.0" } as const;
const RECEIPT_DATE_ASSUMED_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.131.0" } as const;
const PAYSLIP_LIST_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.98.0" } as const;
const RECEIPT_DEVICE_REVOKE_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.96.0" } as const;
const RECEIPT_DEVICE_LIST_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.136.0" } as const;
/** Asks /api/me/capabilities for `delegated_budget` with `can_edit` (#432). A server older than this version
 *  refuses the header as unsupported and omits the key; the client then asks again at the #413 version. */
export const DELEGATED_BUDGET_CONTRACT_VERSION = "0.95.0";
/** The #413 read-only delegation, for servers from 0.87.0 up to 0.95.0. */
export const DELEGATED_READ_CONTRACT_VERSION = "0.87.0";
const DELEGATED_BUDGET_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: DELEGATED_BUDGET_CONTRACT_VERSION } as const;
const DELEGATED_READ_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: DELEGATED_READ_CONTRACT_VERSION } as const;
export const ACCOUNT_HOLDER_CONTRACT_VERSION = "0.110.0";
const MONEY_FLOW_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.119.0" } as const;
const ACCOUNT_HOLDER_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: ACCOUNT_HOLDER_CONTRACT_VERSION } as const;
/** Says which accounts no longer exist at the bank (#634). */
const ACCOUNT_CLOSED_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.130.0" } as const;
/** A change to an account asks for the same fields that the server has sent before. */
const accountHeaders = (account: BudgetAccount): Record<string, string> => account.closed !== undefined
  ? ACCOUNT_CLOSED_CONTRACT_HEADERS : account.holder === undefined ? {} : ACCOUNT_HOLDER_CONTRACT_HEADERS;
/** Adds the month-end forecast to the current month (#561). */
const MONTH_FORECAST_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.111.0" } as const;
const MONTH_RESULT_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.113.0" } as const;
/** Checks that the settled mark of an ended month has not changed since it was shown (#639). */
const MONTH_SETTLED_EXPECTED_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.135.0" } as const;
/** Adds the month that an income counts towards, and lets somebody change it (#562). */
/** The largest page the server gives. With its default of 50 a month needs four times as many requests, one after another. */
const TRANSACTION_PAGE_LIMIT = 200;
/** Adds the money that is on the way between own accounts (#758). */
const IN_TRANSIT_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.138.0" } as const;
/** Adds what the everyday pace of the month-end forecast doesn't count in full (#760). */
const LEFT_OUT_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.139.0" } as const;
/** Adds what is left of the month's budget after the fixed payments, per day and per week. */
const ALLOWANCE_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.140.0" } as const;
/** Adds the lowest dated balance and distinguishes it from the projection without deposits. */
const LIQUIDITY_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.141.0" } as const;
/** Adds for how many months the savings cover the recent spending (#772). */
const SAVINGS_RUNWAY_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.142.0" } as const;
const INCOME_MONTH_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.116.0" } as const;
/** Adds whether the check of the links between receipts and payments keeps failing (#620). */
const RECEIPT_LINK_CHECK_CONTRACT_HEADERS = { [RECEIPT_CONTRACT_HEADER]: "0.121.0" } as const;

export interface ReceiptDevice {
  token_id: string;
  device_name: string;
  created_at: number;
  last_used_at: number | null;
  expires_at: number;
  /** Its time is over; the device may have a newer entry. Absent from servers before 0.136.0. */
  ended?: boolean;
}

export interface ReceiptPair {
  code_id: string;
  code: string;
  expires_at: number;
  qr_payload: string;
}

export type BudgetResult<T> =
  | { ok: true; data: T }
  | { ok: false; status: number; error: string; current?: unknown };

type Query = Record<string, string | number | undefined>;

/** The newer of two contract versions. As plain text, "0.116.0" would sort before "0.95.0". */
function newerVersion(a: string, b: string): string {
  return a.localeCompare(b, "en", { numeric: true }) > 0 ? a : b;
}

function url(path: string, query: Query = {}): URL {
  const target = apiUrl(`budget/${path}`);
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined) continue;
    const text = String(value);
    if (text !== "") target.searchParams.set(key, text);
  }
  return target;
}

function parseErrorBody<T>(status: number, body: unknown): BudgetResult<T> {
  const record = (body ?? {}) as { error?: unknown; current?: unknown };
  const nested = typeof record.error === "object" && record.error !== null
    ? (record.error as { code?: unknown }).code : undefined;
  const error = typeof record.error === "string" ? record.error
    : typeof nested === "string" ? nested : `budget_http_${String(status)}`;
  return { ok: false, status, error, current: record.current };
}

async function request<T>(target: URL, init: RequestInit = {}): Promise<BudgetResult<T>> {
  let response: Response;
  try {
    response = await fetch(target, { credentials: "same-origin", cache: "no-store", ...init });
  } catch {
    return { ok: false, status: 0, error: "budget_network" };
  }
  // Middleware 401/403 bodies are empty, which is not JSON.
  const body = (await response.json().catch(() => null)) as unknown;
  if (response.ok) {
    if (body !== null && typeof body === "object") return { ok: true, data: body as T };
    // A 2xx whose body cannot be read leaves the outcome unknown (the write may have happened).
    return { ok: false, status: response.status, error: "budget_uncertain" };
  }
  return parseErrorBody(response.status, body);
}

export interface ConnectionsData {
  connections: BudgetConnection[];
  capabilities: BudgetCapabilities;
  /** Missing for a delegate and on servers before 0.121.0. */
  receipt_link_check_failing?: boolean;
}

export interface OwnBudgetAuthorization {
  permissions: string[]; can_view: boolean; can_use_receipts: boolean; can_manage_devices: boolean;
}
export interface AuthorizationCapabilities {
  user: string | null;
  actor_tag: string | null;
  installation_permissions: string[];
  own_budget: OwnBudgetAuthorization | null;
  delegated_receipts: { permissions: string[]; can_use: boolean } | null;
  household_available: boolean;
  /** Budget access delegated on the actor's sole target ledger; absent from servers before 0.87.0. It never
   *  names the owner. */
  delegated_budget?: DelegatedBudgetAuthorization | null;
}
export interface DelegatedBudgetAuthorization {
  permissions: string[];
  can_view: boolean;
  can_use_receipts: boolean;
  /** budget.edit on the shared ledger; sent only by servers that negotiated 0.95.0 (#432). */
  can_edit?: boolean;
}

export function createBudgetApi(expectedActor: string | null = null) {
  let authorizationLocked = false;
  let lockGeneration = 0;
  let verificationGeneration = 0;
  let capabilitiesInFlight: Promise<BudgetResult<AuthorizationCapabilities>> | null = null;
  let verified = false;
  let delegatedWrites = false;
  let snapshotUser: string | null | undefined;
  let snapshotTag: string | null | undefined;
  let denialError = "budget_server_changed";
  const pendingReads = new Set<AbortController>();

  function denial(error = denialError): BudgetResult<never> {
    return { ok: false, status: error === "budget_actor_changed" ? 409 : 503, error };
  }

  function unverify(error: string): void {
    verified = false;
    denialError = error;
    verificationGeneration += 1;
    for (const controller of pendingReads) controller.abort();
  }

  function capabilities(): Promise<BudgetResult<AuthorizationCapabilities>> {
    if (capabilitiesInFlight !== null) return capabilitiesInFlight;
    const pending = (async () => {
      let result = await request<AuthorizationCapabilities>(apiUrl("me/capabilities"),
        { headers: DELEGATED_BUDGET_CONTRACT_HEADERS });
      if (result.ok && result.data.own_budget?.can_view !== true && !("delegated_budget" in result.data)) {
        // A 0.87.0 to 0.94.x server treats 0.95.0 as unsupported and answers unversioned: keep its read-only grant.
        // Someone who can view their own ledger uses no delegation, so they never pay for this second request.
        result = await request<AuthorizationCapabilities>(apiUrl("me/capabilities"),
          { headers: DELEGATED_READ_CONTRACT_HEADERS });
      }
      if (!result.ok) {
        unverify("budget_server_changed");
        return result;
      }
      const { user, actor_tag: tag } = result.data;
      const validTag = user === null ? tag === null : typeof tag === "string" && /^[A-Za-z0-9_-]{43}$/.test(tag);
      const expected = expectedActor === null || user === expectedActor;
      const sameActor = snapshotUser === undefined || (snapshotUser === user && snapshotTag === tag);
      if (!validTag || !expected || !sameActor) {
        unverify("budget_actor_changed");
        return denial();
      }
      snapshotUser = user;
      snapshotTag = tag;
      delegatedWrites = budgetAccess(result.data)?.mode === "delegate";
      verified = true;
      denialError = "budget_server_changed";
      return result;
    })();
    capabilitiesInFlight = pending;
    const clear = () => { if (capabilitiesInFlight === pending) capabilitiesInFlight = null; };
    void pending.then(clear, clear);
    return pending;
  }

  async function runGated<T>(
    target: URL,
    init: RequestInit,
    mutation: boolean,
    executor: (finalTarget: URL, finalInit: RequestInit) => Promise<BudgetResult<T>>,
  ): Promise<BudgetResult<T>> {
    if (!verified) return denial();
    const verification = verificationGeneration;
    const lock = lockGeneration;
    const controller = mutation ? null : new AbortController();
    if (controller !== null) {
      pendingReads.add(controller);
      init = { ...init, signal: controller.signal };
    }
    if (snapshotTag != null) {
      const headers = new Headers(init.headers);
      headers.set("X-Hestia-Expected-Actor", snapshotTag);
      init = { ...init, headers };
    }
    if (mutation && (authorizationLocked || lock !== lockGeneration)) return denial("budget_server_changed");
    try {
      const result = await executor(target, init);
      if (verification !== verificationGeneration) return denial();
      if (mutation && lock !== lockGeneration) return denial("budget_server_changed");
      return result;
    } finally {
      if (controller !== null) pendingReads.delete(controller);
    }
  }

  function call<T>(target: URL, init: RequestInit = {}, mutation = false): Promise<BudgetResult<T>> {
    return runGated<T>(target, init, mutation, request);
  }

  function readReceipts<T>(
    target: URL,
    body?: object,
    version: Record<string, string> = RECEIPT_DISPLAY_NAME_CONTRACT_HEADERS,
  ): Promise<BudgetResult<T>> {
    const init: RequestInit = body === undefined
      ? { headers: version }
      : {
        method: "POST",
        headers: { "Content-Type": "application/json", ...version },
        body: JSON.stringify(body),
      };
    return runGated<T>(target, init, false, async (finalTarget, finalInit) => {
      let result = await request<T>(finalTarget, finalInit);
      for (const fallback of [
        ...(version === RECEIPT_DATE_ASSUMED_CONTRACT_HEADERS
          ? [
            RECEIPT_CANDIDATE_TEXT_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
            RECEIPT_REVIEW_REASON_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
            RECEIPT_SIMILAR_AMOUNT_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
            RECEIPT_FX_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
            RECEIPT_EVIDENCE_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
            RECEIPT_MATCH_RULE_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
            RECEIPT_DISPLAY_NAME_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
          ] : []),
        LINK_INDICATORS_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
        RECEIPT_GROUP_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
        RECEIPT_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      ]) {
        if (result.ok || result.status !== 400 || result.error !== "budget_receipt_contract_version_invalid"
          || finalInit.signal?.aborted) return result;
        // Older servers reject the newer version before handling these read-only requests.
        const headers = new Headers(finalInit.headers);
        headers.set(RECEIPT_CONTRACT_HEADER, fallback);
        result = await request<T>(finalTarget, { ...finalInit, headers });
      }
      return result;
    });
  }

  function readVersionedAnalytics<T>(target: URL, contractHeaders: Record<string, string>,
    body?: object, ...legacyVersions: string[]): Promise<BudgetResult<T>> {
    const init: RequestInit = body === undefined
      ? { headers: contractHeaders }
      : {
        method: "POST",
        headers: { "Content-Type": "application/json", ...contractHeaders },
        body: JSON.stringify(body),
      };
    return runGated<T>(target, init, false, async (finalTarget, finalInit) => {
      let result = await request<T>(finalTarget, finalInit);
      for (const version of [...legacyVersions, undefined]) {
        if (result.ok || result.status !== 400 || result.error !== "budget_analytics_contract_version_invalid"
          || finalInit.signal?.aborted) return result;
        // Older servers reject newer versions before handling these read-only requests.
        const headers = new Headers(finalInit.headers);
        if (version === undefined) headers.delete(RECEIPT_CONTRACT_HEADER);
        else headers.set(RECEIPT_CONTRACT_HEADER, version);
        result = await request<T>(finalTarget, { ...finalInit, headers });
      }
      return result;
    });
  }

  function callBinary(target: URL, fallbackType: string): Promise<BudgetResult<Blob>> {
    return runGated<Blob>(target, {}, false, async (finalTarget, finalInit) => {
      let response: Response;
      try {
        response = await fetch(finalTarget, { credentials: "same-origin", cache: "no-store", ...finalInit });
      } catch {
        return { ok: false, status: 0, error: "budget_network" };
      }
      if (response.ok) {
        try {
          const bytes = await response.arrayBuffer();
          const contentType = response.headers.get("content-type") || fallbackType;
          return { ok: true, data: new Blob([bytes], { type: contentType }) };
        } catch {
          return { ok: false, status: response.status, error: "budget_uncertain" };
        }
      }
      const body = (await response.json().catch(() => null)) as unknown;
      return parseErrorBody(response.status, body);
    });
  }

  function post<T>(path: string, body: object, headers: Record<string, string> = {},
    mutation = true): Promise<BudgetResult<T>> {
    if (mutation && authorizationLocked) {
      return Promise.resolve({ ok: false, status: 503, error: "budget_server_changed" });
    }
    // Edits on a shared ledger must negotiate the contract that allows them (#432) or a newer one; the owner's stay as
    // they were.
    const version = headers[RECEIPT_CONTRACT_HEADER] ?? "";
    const negotiated = mutation && delegatedWrites && path.startsWith("analytics/")
      ? { ...headers, [RECEIPT_CONTRACT_HEADER]: newerVersion(version, DELEGATED_BUDGET_CONTRACT_VERSION) } : headers;
    return call<T>(url(path), {
      method: "POST", headers: { "Content-Type": "application/json", ...negotiated }, body: JSON.stringify(body),
    }, mutation);
  }
  return {
  setAuthorizationLocked: (value: boolean) => {
    if (authorizationLocked !== value) {
      authorizationLocked = value;
      lockGeneration += 1;
    }
  },
  isAuthorizationLocked: () => authorizationLocked,
  capabilities,
  authFeatures: () => call<components["schemas"]["AuthFeatures"]>(apiUrl("auth/features")),
  issueQrLoginCode: (origin: string) => call<components["schemas"]["QrCodeResult"]>(apiUrl("auth/qr-code"), {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ origin }),
  }, true),
  connections: () => readVersionedAnalytics<ConnectionsData>(url("connections"), RECEIPT_LINK_CHECK_CONTRACT_HEADERS),
  accounts: (connectionId?: string) =>
    runGated<{ accounts: BudgetAccount[] }>(
      url("accounts", { connection_id: connectionId }),
      { headers: ACCOUNT_CLOSED_CONTRACT_HEADERS },
      false,
      async (finalTarget, finalInit) => {
        let result = await request<{ accounts: BudgetAccount[] }>(finalTarget, finalInit);
        for (const version of [ACCOUNT_HOLDER_CONTRACT_VERSION, undefined]) {
          if (result.ok || result.status !== 400 || finalInit.signal?.aborted) return result;
          const headers = new Headers(finalInit.headers);
          if (version === undefined) headers.delete(RECEIPT_CONTRACT_HEADER);
          else headers.set(RECEIPT_CONTRACT_HEADER, version);
          result = await request<{ accounts: BudgetAccount[] }>(finalTarget, { ...finalInit, headers });
        }
        return result;
      },
    ),
  transactions: (accountId: string,
    options: { cursor?: string | undefined; dateFrom?: string; dateTo?: string; limit?: number } = {}) =>
    call<BudgetTransactions>(url("transactions", {
      account_id: accountId, cursor: options.cursor, date_from: options.dateFrom, date_to: options.dateTo,
      limit: options.limit,
    })),
  balances: (accountId: string) => call<BudgetBalances>(url("balances", { account_id: accountId })),
  /** Stored limits only: no bank request, no way to lift a suspension or deadline from the browser. */
  limits: () => call<{ limits: BudgetLimit[] }>(url("limits")),
  consentStatus: () => call<{ consents: BudgetConsent[] }>(url("consent/status")),
  consentPending: () => call<{ pending: BudgetConsentFlow[] }>(url("consent/pending")),
  /** Read-only consent renewal reminders derived from stored valid_until and attention (no bank requests). */
  consentRenewalReminders: () => call<BudgetConsentRenewalReminders>(url("consent/renewal-reminders")),
  /** Read-only consent reconciliation summary and opaque classifications (zero actions, no bank requests). */
  consentReconcile: () => call<BudgetConsentReconcile>(url("consent/reconcile")),
  /** Starts a bank authorization; the browser then leaves for the returned URL. No bank data is read here. */
  consentStart: (connection: BudgetConnection, intent: ConsentIntent) =>
    post<{ flow_id: string; authorization_url: string; expires_at: number }>("consent/start",
      { connection_id: connection.id, expected_version: connection.control_version, intent }),
  consentCancel: (flowId: string) => post<{ flow_id: string; status: string }>("consent/cancel", { flow_id: flowId }),
  jobs: (connectionId?: string) => call<{ jobs: BudgetJob[] }>(url("jobs", { connection_id: connectionId })),
  /** Server-computed per-currency totals of one period ("YYYY-MM" or "YYYY") for the selected accounts. */
  overview: (period: string, currency?: string) =>
    call<AnalyticsOverview>(url("analytics/overview", { period, currency })),
  /** One server-bounded page of a period's entries; empty filter values are omitted. */
  analyticsTransactions: (period: string, filter: TransactionFilter, cursor?: string, limit = TRANSACTION_PAGE_LIMIT) =>
    readVersionedAnalytics<AnalyticsTransactions>(url("analytics/transactions", {
      period, currency: filter.currency, category_id: filter.category, kind: filter.kind, query: filter.query,
      cursor, limit,
    }), INCOME_MONTH_CONTRACT_HEADERS, undefined, LINK_INDICATORS_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER]),
  /** One server-bounded page matching 1..500 exact row keys across periods via JSON POST. */
  analyticsTransactionsByKeys: (request: AnalyticsTransactionsByKeysRequest) =>
    readVersionedAnalytics<AnalyticsTransactions>(url("analytics/transactions-by-keys"), INCOME_MONTH_CONTRACT_HEADERS,
      { limit: TRANSACTION_PAGE_LIMIT, ...request }, LINK_INDICATORS_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER]),
  uncategorised: () => call<UncategorisedGroups>(
    url("analytics/uncategorised"), { headers: UNCATEGORISED_CONTRACT_HEADERS }),
  categories: () => call<{ categories: AnalyticsCategory[] }>(url("analytics/categories")),
  /** The owner's explicit category/kind decision for one entry, versioned against concurrent edits. The month of an
   *  income needs a newer server, so only a request with one asks for it. */
  annotate: (request: AnnotationRequest) => post<{ annotation: AnnotationSaved }>("analytics/annotation", request,
    request.budget_period === undefined ? {} : INCOME_MONTH_CONTRACT_HEADERS),
  /** Own-transfer pairs of a period in one state; suggestions are never accepted without the owner. */
  transfers: (period: string, status: TransferQueue, cursor?: string) =>
    call<TransferList>(url("analytics/transfers", { period, status, cursor })),
  decideTransfer: (request: TransferDecisionRequest) =>
    post<{ decision: TransferDecisionResult }>("analytics/transfer-decision", request),
  createCategory: (request: CategoryCreateRequest) => post<{ category: CategorySaved }>("analytics/category-create", request),
  updateCategory: (request: CategoryUpdateRequest) => post<{ category: CategorySaved }>("analytics/category-update", request),
  spreadCategoryColors: () => post<{ categories: AnalyticsCategory[] }>("analytics/category-colors-spread", {}),
  rules: () => call<{ rules: AnalyticsRule[] }>(url("analytics/rules")),
  /** Shows what a rule would change; nothing is applied until the preview is saved. */
  previewRule: (candidate: RuleCandidate) => post<{ preview: RulePreview }>("analytics/rule-preview", candidate),
  saveRule: (previewId: string) => post<{ rule: RuleSaved }>("analytics/rule-save", { preview_id: previewId }),
  previewRules: (candidates: RuleCandidate[]) =>
    post<components["schemas"]["BudgetAnalyticsBatchPreviewResult"]>("analytics/rule-batch-preview", { rules: candidates }),
  saveRules: (previewId: string) =>
    post<components["schemas"]["BudgetAnalyticsRuleBatchResult"]>("analytics/rule-batch-save", { preview_id: previewId }),
  /** Read-only recurring-charge hints computed by the server across selected eligible expenses. */
  recurring: (currency?: string) => readVersionedAnalytics<AnalyticsRecurring>(
    url("analytics/recurring", { currency }), MONTH_PACE_EVIDENCE_CONTRACT_HEADERS),
  /** Exact quarantine counts and bounded safe metadata, optionally for one owned account. */
  quarantine: (accountId?: string) => call<AnalyticsQuarantine>(
    url("analytics/quarantine", { account_id: accountId }), { headers: QUARANTINE_CONTRACT_HEADERS }),
  dismissQuarantineItem: (key: components["schemas"]["BudgetAnalyticsQuarantineImportKey"]) =>
    post<components["schemas"]["BudgetAnalyticsQuarantineDismissResult"]>(
      "analytics/quarantine-dismiss", key, QUARANTINE_CONTRACT_HEADERS),
  dismissQuarantineBatch: (batchId: string) => post<components["schemas"]["BudgetAnalyticsQuarantineDismissResult"]>(
    "analytics/quarantine-dismiss-batch", { batch_id: batchId }, QUARANTINE_CONTRACT_HEADERS),
  /** Monthly category spending limits and server-evaluated statuses for one YYYY-MM period. */
  spendingLimits: (period: string, currency?: string) =>
    call<AnalyticsSpendingLimits>(url("analytics/spending-limits", { period, currency })),
  /** Creates (expected_version=0) or updates one monthly category spending limit with strict CAS. */
  saveSpendingLimit: (request: SpendingLimitSaveRequest) =>
    post<{ limit: SpendingLimitSaved }>("analytics/spending-limit-save", request),
  /** Owner-private mortgage schedules evaluated against server UTC today (evaluation-only). */
  mortgages: () => readVersionedAnalytics<AnalyticsMortgages>(url("analytics/mortgages"),
    MORTGAGE_AUTO_PAID_CONTRACT_HEADERS, undefined, MORTGAGE_REFERENCES_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER]),
  /** Masked references extracted from recurring debits that can be linked to a private schedule. */
  mortgageReferenceCandidates: () => call<MortgageReferenceCandidates>(url("analytics/mortgage-reference-candidates"),
    { headers: MORTGAGE_REFERENCES_CONTRACT_HEADERS }),
  /** Read-only estimate of scheduled and recurring commitments, with exact per-currency totals. */
  forecast: (months?: number, currency?: string) =>
    readVersionedAnalytics<AnalyticsForecast>(url("analytics/forecast", { months, currency }), MONTH_PACE_EVIDENCE_CONTRACT_HEADERS,
      undefined, FORECAST_LINK_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      MORTGAGE_REFERENCES_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER]),
  /** Balances, card debt and incomes on the selected accounts, from the last stored bank fetches. */
  money: () => readVersionedAnalytics<AnalyticsMoney>(
    url("analytics/money"), IN_TRANSIT_CONTRACT_HEADERS, undefined, ACCOUNT_HOLDER_CONTRACT_VERSION, "0.109.0"),
  /** What came into each account and each person's accounts in a month, and where it went. */
  moneyFlow: (period?: string) => call<AnalyticsMoneyFlow>(url("analytics/money-flow", { period }),
    { headers: MONEY_FLOW_CONTRACT_HEADERS }),
  /** Read-only owner-private monthly budget dashboard evaluated in Europe/Warsaw from one snapshot. */
  monthlyBudget: (period?: string, currency?: string) =>
    readVersionedAnalytics<AnalyticsMonthlyBudget>(
      url("analytics/monthly-budget", { period, currency }), SAVINGS_RUNWAY_CONTRACT_HEADERS,
      undefined, LIQUIDITY_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      ALLOWANCE_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER], LEFT_OUT_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      IN_TRANSIT_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER], INCOME_MONTH_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      MONTH_RESULT_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      MONTH_FORECAST_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      EXPECTED_RENT_PASS_THROUGH_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      MONTH_PACE_EVIDENCE_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER]),
  /** Read-only owner-private monthly budget dashboard and chart series evaluated from one snapshot. */
  monthlyBudgetCharts: (period?: string, currency?: string, history?: 6 | 12) =>
    readVersionedAnalytics<AnalyticsMonthlyBudgetCharts>(
      url("analytics/monthly-budget/charts", { period, currency, history }), SAVINGS_RUNWAY_CONTRACT_HEADERS,
      undefined, LIQUIDITY_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      ALLOWANCE_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER], LEFT_OUT_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      IN_TRANSIT_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER], INCOME_MONTH_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      MONTH_RESULT_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      MONTH_FORECAST_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      EXPECTED_RENT_PASS_THROUGH_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER],
      MONTH_PACE_EVIDENCE_CONTRACT_HEADERS[RECEIPT_CONTRACT_HEADER]),
  /** Marks an ended month as settled with savings, or takes the mark back (amount null). It moves no money. */
  settleMonth: (request: MonthSettledRequest) =>
    post<{ settlement: AnalyticsMonthSettlement }>("analytics/month-settled", request,
      request.expected_settled === undefined ? {} : MONTH_SETTLED_EXPECTED_CONTRACT_HEADERS),
  /** Creates (schedule_id=null, expected_version=0) or updates one private mortgage schedule. */
  saveMortgage: (request: MortgageSaveRequest) =>
    post<{ schedule: MortgageScheduleSaved }>("analytics/mortgage-save", request,
      request.match_references === undefined ? {} : MORTGAGE_REFERENCES_CONTRACT_HEADERS),
  /** Marks or unmarks one YYYY-MM installment paid on an owned mortgage schedule with strict CAS. */
  setMortgagePayment: (request: MortgagePaymentSetRequest) =>
    post<{ payment: MortgagePaymentSaved }>("analytics/mortgage-payment-set", request),
  /** Pure read-only single-snapshot evaluation of currently active owner inbox alerts. */
  inbox: () => call<AnalyticsInbox>(url("analytics/inbox")),
  /** Atomically marks or unmarks 1..100 owner inbox alert keys under anti-ABA reads_version CAS. */
  markInbox: (request: AnalyticsInboxMarkRequest) =>
    post<{ inbox: AnalyticsInboxMarkSaved }>("analytics/inbox-mark", request),
  /** Unrevoked receipts devices. A 404 means the receipts flag is off. */
  receiptDevices: () => post<ReceiptDevice[]>("receipts/device-token/list", {}, RECEIPT_DEVICE_LIST_CONTRACT_HEADERS, false),
  pairReceiptDevice: () => post<ReceiptPair>("receipts/device-token/pair-code", {}),
  cancelReceiptPairCode: (codeId: string) =>
    post<{ ok: true }>("receipts/device-token/pair-code-cancel", { code_id: codeId }),
  /** Cuts a device off from the budget; `presence_kept` when another member's presence for the alarm stays. */
  revokeReceiptDevice: (tokenId: string) =>
    post<components["schemas"]["BudgetReceiptDeviceRevokeResult"]>(
      "receipts/device-token/revoke", { token_id: tokenId }, RECEIPT_DEVICE_REVOKE_CONTRACT_HEADERS),
  /** Keyset-paged owner receipts and documents (POST JSON). A 404 means the receipts flag is off. */
  receiptsList: (body: ReceiptListRequest = {}) =>
    body.statuses === undefined
      ? readReceipts<ReceiptListResult>(url("receipts/list"), body,
        body.row_keys === undefined ? undefined : RECEIPTS_BY_ROW_KEYS_CONTRACT_HEADERS)
      : post<ReceiptListResult>("receipts/list", body, RECEIPT_MULTI_STATUS_CONTRACT_HEADERS, false),
  /** Searches owner receipts and line items via POST JSON (never GET query strings). */
  receiptsSearch: (body: ReceiptSearchRequest) =>
    readReceipts<ReceiptListResult>(url("receipts/search"), body),
  /** Reads one owned receipt, its line items, and needs_review link candidates when available. */
  receiptDetail: (receiptId: string) =>
    readReceipts<ReceiptDetailResult>(url("receipts/detail", { receipt_id: receiptId }),
      undefined, RECEIPT_DATE_ASSUMED_CONTRACT_HEADERS),
  /** Reads owner-scoped Gmail receipt import status (owner admin only). */
  receiptsGmailStatus: () => call<ReceiptGmailStatus>(url("receipts/gmail-status")),
  /** Schedules a Gmail receipt import sync / parse-failed retry (owner admin only). */
  receiptsGmailSync: (body: ReceiptGmailSyncRequest = {}) =>
    post<ReceiptGmailSyncResult>("receipts/gmail-sync", body, {}, true),
  /** Previews owner-private, conflict-free matches without changing any receipts. */
  receiptsBulkPreview: () =>
    post<ReceiptBulkPreviewResult>("receipts/bulk-preview", {}, RECEIPT_BULK_PREVIEW_CONTRACT_HEADERS, false),
  attachReceiptEvidence: (body: ReceiptAttachEvidenceRequest) =>
    post<ReceiptConfirmResult>("receipts/attach-evidence", body, RECEIPT_EVIDENCE_CONTRACT_HEADERS, true),
  searchReceiptTransactions: (body: ReceiptTransactionSearchRequest) =>
    post<ReceiptTransactionSearchResult>("receipts/transaction-search", body,
      RECEIPT_TRANSACTION_PICKER_CONTRACT_HEADERS, false),
  /** Reads the stored members and evidence of an owned receipt group. */
  fetchReceiptLinkGroupDetail: (groupId: string) =>
    call<ReceiptGroupDetailResult>(url("receipts/group/detail", { group_id: groupId }),
      { headers: RECEIPT_GROUP_CONTRACT_HEADERS }),
  /** Queries receipt-anchored M:1 group transaction candidates and eligible members via POST JSON (no legacy downgrade). */
  receiptGroupCandidates: (receiptId: string) =>
    post<ReceiptGroupCandidatesResult>("receipts/group/candidates", { receipt_id: receiptId },
      RECEIPT_GROUP_CONTRACT_HEADERS, false),
  /** Links 2..8 confirmed receipts (and optional standalone gateway evidence) to one bank transaction. */
  linkReceiptGroup: (body: ReceiptGroupLinkRequest) =>
    post<ReceiptGroupLinkResult>("receipts/group/link", body, RECEIPT_GROUP_CONTRACT_HEADERS, true),
  /** Unlinks an M:1 receipt group with group expected_version CAS, restoring members to confirmed unlinked. */
  unlinkReceiptGroup: (body: ReceiptGroupUnlinkRequest) =>
    post<ReceiptGroupUnlinkResult>("receipts/group/unlink", body, RECEIPT_GROUP_CONTRACT_HEADERS, true),
  /** Fetches the owner-private WebP receipt image only when image_available is true. */
  receiptImage: (receiptId: string) => callBinary(url("receipts/image", { receipt_id: receiptId }), "image/webp"),
  /** Confirms receipt metadata, line items, and optional transaction link with expected_version CAS. */
  confirmReceipt: async (body: ReceiptConfirmRequest) => {
    if (body.link !== null && "transaction_id" in body.link) {
      return post<ReceiptConfirmResult>("receipts/confirm", body, body.currency === "PLN"
        ? RECEIPT_TRANSACTION_SEARCH_CONTRACT_HEADERS : RECEIPT_TRANSACTION_PICKER_CONTRACT_HEADERS, true);
    }
    // Unsupported contract versions are rejected before the server processes the write.
    for (const version of [RECEIPT_SIMILAR_AMOUNT_CONTRACT_HEADERS, RECEIPT_FX_CONTRACT_HEADERS]) {
      const result = await post<ReceiptConfirmResult>("receipts/confirm", body, version, true);
      if (result.ok || result.status !== 400 || result.error !== "budget_receipt_contract_version_invalid") return result;
    }
    return post<ReceiptConfirmResult>("receipts/confirm", body, RECEIPT_CONTRACT_HEADERS, true);
  },
  /** Deletes an owned receipt with expected_version CAS (and optional group dissolution CAS). */
  deleteReceipt: (body: ReceiptDeleteRequest) =>
    post<ReceiptDeleteResult>("receipts/delete", body,
      body.dissolve_group ? RECEIPT_GROUP_CONTRACT_HEADERS : {}, true),
  /** Owner-only payslips (default-off: 404 budget_payslips_disabled). Pasted text and PDFs are parsed into an
   *  advisory draft only; nothing is stored as confirmed without an explicit confirm. */
  payslipParseText: (text: string) => post<PayslipParseResult>("payslips/parse-text", { text }),
  payslipParsePdf: (pdfBase64: string) => post<PayslipParseResult>("payslips/parse-pdf", { pdf_base64: pdfBase64 }),
  payslipConfirm: (body: PayslipConfirmRequest) => post<PayslipResult>("payslips/confirm", body),
  payslipsList: (body: PayslipListRequest = {}) => post<PayslipListResult>("payslips/list", body, PAYSLIP_LIST_CONTRACT_HEADERS, false),
  payslipDetail: (payslipId: string) => call<PayslipResult>(url("payslips/detail", { id: payslipId })),
  payslipDelete: (body: PayslipVersionedRequest) => post<PayslipDeleteResult>("payslips/delete", body),
  payslipLinkCandidates: (payslipId: string) =>
    post<PayslipLinkCandidatesResult>("payslips/link-candidates", { payslip_id: payslipId }, {}, false),
  payslipLink: (body: PayslipLinkRequest) => post<PayslipResult>("payslips/link", body),
  payslipUnlink: (body: PayslipVersionedRequest) => post<PayslipResult>("payslips/unlink", body),
  setSelected: (account: BudgetAccount, selected: boolean) =>
    post<{ account: BudgetAccount }>("account-selection",
      { account_id: account.id, selected, expected_version: account.control_version },
      accountHeaders(account)),
  setKind: (account: BudgetAccount, kind: BudgetKind) =>
    post<{ account: BudgetAccount }>("account-kind",
      { account_id: account.id, kind, expected_version: account.control_version },
      accountHeaders(account)),
  setCreditLimit: (account: BudgetAccount, creditLimit: BudgetCreditLimitValue | null) =>
    post<{ account: BudgetAccount }>("account-credit-limit",
      { account_id: account.id, credit_limit: creditLimit, expected_version: account.control_version },
      accountHeaders(account)),
  setHolder: (account: BudgetAccount, holder: BudgetAccountHolderValue | null) =>
    post<{ account: BudgetAccount }>("account-holder",
      { account_id: account.id, holder, expected_version: account.control_version },
      accountHeaders(account)),
  setPaused: (connection: BudgetConnection, paused: boolean) =>
    post<{ connection: BudgetConnection }>("connection-state",
      { connection_id: connection.id, paused, expected_version: connection.control_version }),
  setBackground: (connection: BudgetConnection, enabled: boolean) =>
    post<{ connection: BudgetConnection }>("background-selection",
      { connection_id: connection.id, enabled, expected_version: connection.control_version }),
  /** One key per user action: a retried or double-clicked request reuses it and gets the same job. */
  refresh: async (connection: BudgetConnection, target: { accountId?: string; operation?: BudgetOperation } = {},
    key: string = idempotencyKey()): Promise<BudgetResult<{ job: BudgetJob & { created: boolean } }>> => {
    const result = await post<{ job?: unknown }>("refresh", {
      connection_id: connection.id, expected_version: connection.control_version,
      ...(target.accountId === undefined ? {} : { account_id: target.accountId }),
      ...(target.operation === undefined ? {} : { operation: target.operation }),
    }, { "Idempotency-Key": key });
    if (!result.ok) return result;
    const job: unknown = result.data.job;
    const fields = (typeof job === "object" && job !== null ? job : {}) as Record<string, unknown>;
    if (typeof fields.id !== "string" || typeof fields.status !== "string" || typeof fields.connection_id !== "string") {
      return { ok: false, status: 202, error: "budget_uncertain" };
    }
    return { ok: true, data: { job: job as BudgetJob & { created: boolean } } };
  },
  };
}

export interface ReceiptGroupWriteApi {
  receiptGroupCandidates: (receiptId: string) => Promise<BudgetResult<ReceiptGroupCandidatesResult>>;
  linkReceiptGroup: (body: ReceiptGroupLinkRequest) => Promise<BudgetResult<ReceiptGroupLinkResult>>;
  unlinkReceiptGroup: (body: ReceiptGroupUnlinkRequest) => Promise<BudgetResult<ReceiptGroupUnlinkResult>>;
}

export const budgetApi = createBudgetApi();
export type BudgetGroupCapableApi = ReturnType<typeof createBudgetApi>;
/** Payslip routes are optional on the interface so callers (and test doubles) without them hide the view. */
export type PayslipApiKey = "payslipParseText" | "payslipParsePdf" | "payslipConfirm" | "payslipsList"
  | "payslipDetail" | "payslipDelete" | "payslipLinkCandidates" | "payslipLink" | "payslipUnlink";
type OptionalReceiptsApi = ReceiptGroupWriteApi
  & Pick<BudgetGroupCapableApi, "searchReceiptTransactions" | "attachReceiptEvidence" | "receiptsBulkPreview"
    | "receiptsGmailStatus" | "receiptsGmailSync" | PayslipApiKey>;
export type BudgetApi = Omit<BudgetGroupCapableApi, keyof OptionalReceiptsApi> & Partial<OptionalReceiptsApi>;
