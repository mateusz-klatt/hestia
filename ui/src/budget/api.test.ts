import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { forecastOf, incomeEntry, monthlyBudgetChartsOf, monthlyBudgetOf } from "./analytics/fixtures";
import { annotationRequest, ruleCandidate } from "./analytics/model";
import { createBudgetApi } from "./api";
import type { BudgetApi, BudgetResult } from "./api";
import { account, connection } from "./fixtures";

const OWNER_TAG = "ZYtoux-yHqo-dVxLUe_uXkgvKgk2LWgJCV6VODecrlo";

function capabilitiesFor(user: string | null = "owner", tag = OWNER_TAG) {
  return {
    user, actor_tag: user === null ? null : tag, installation_permissions: [], own_budget: {
      permissions: ["budget.view"], can_view: true, can_use_receipts: true, can_manage_devices: true,
    }, delegated_receipts: null, household_available: false, delegated_budget: null,
  };
}

function respond(status: number, body: unknown) {
  const fetchMock = vi.fn((input: unknown) => {
    if ((input as URL).pathname.endsWith("/api/me/capabilities")) {
      return Promise.resolve(new Response(JSON.stringify(capabilitiesFor()), { status: 200 }));
    }
    return Promise.resolve(new Response(body === undefined ? "" : JSON.stringify(body), { status }));
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function sent(fetchMock: ReturnType<typeof respond>, index = 0): { url: URL; init: RequestInit } {
  const [url, init] = fetchMock.mock.calls[index] as unknown as [URL, RequestInit];
  return { url, init };
}

let budgetApi: BudgetApi;
beforeEach(async () => {
  budgetApi = createBudgetApi();
  respond(200, {});
  await budgetApi.capabilities();
});
afterEach(() => { vi.unstubAllGlobals(); });

describe("budget api", () => {
  it("echoes the server actor tag only on owner-budget requests", async () => {
    const fetchMock = respond(200, {});
    const scoped = createBudgetApi("owner");
    await scoped.capabilities();
    await scoped.accounts();
    await scoped.receiptDevices();
    expect(new Headers(sent(fetchMock, 0).init.headers).has("X-Hestia-Expected-Actor")).toBe(false);
    for (const index of [1, 2]) {
      expect(new Headers(sent(fetchMock, index).init.headers).get("X-Hestia-Expected-Actor")).toBe(OWNER_TAG);
    }
    for (const [actor, tag] of [
      ["Ági", "HLS-1f2FaYa82fa78nYm4ZQVdbWlCUOrqzBQ912Nfjw"],
      ["Łukasz", "5731GtQ6bT3BSlT8lkN8teIo4nASJDab5UivdlVnUCM"],
      ["😀".repeat(65), "wBIGWiX_jbx05eeaf39UUKfxurtuA6X9qYXtXk8vC4c"],
    ] as const) {
      const index = fetchMock.mock.calls.length;
      fetchMock.mockImplementationOnce(() => Promise.resolve(new Response(JSON.stringify(capabilitiesFor(actor, tag)), { status: 200 })));
      const bound = createBudgetApi(actor);
      await bound.capabilities();
      await bound.accounts();
      expect(new Headers(sent(fetchMock, index).init.headers).has("X-Hestia-Expected-Actor")).toBe(false);
      expect(new Headers(sent(fetchMock, index + 1).init.headers).get("X-Hestia-Expected-Actor")).toBe(tag);
    }
  });

  it("reads with the same-origin cookie and builds bounded queries", async () => {
    const fetchMock = respond(200, { account_id: "a", transactions: [], account_total: 0, uncertain_total: 0, next_cursor: null });
    const result = await budgetApi.transactions("local-a", { cursor: "opaque", dateFrom: "2026-11-01", dateTo: "" });
    expect(result.ok).toBe(true);
    const { url, init } = sent(fetchMock);
    expect(url.pathname).toMatch(/\/api\/budget\/transactions$/);
    expect(Object.fromEntries(url.searchParams)).toEqual({ account_id: "local-a", cursor: "opaque", date_from: "2026-11-01" });
    expect(init).toMatchObject({ credentials: "same-origin", cache: "no-store" });
  });

  it("posts receipt device management requests with the browser session", async () => {
    const fetchMock = respond(200, {});
    await budgetApi.receiptDevices();
    await budgetApi.pairReceiptDevice();
    await budgetApi.cancelReceiptPairCode("pair-code-id");
    await budgetApi.revokeReceiptDevice("paired-device");

    const requests = [
      { path: "list", body: {} },
      { path: "pair-code", body: {} },
      { path: "pair-code-cancel", body: { code_id: "pair-code-id" } },
      { path: "revoke", body: { token_id: "paired-device" } },
    ];
    requests.forEach(({ path, body }, index) => {
      const { url, init } = sent(fetchMock, index);
      expect(url.pathname).toBe(`/api/budget/receipts/device-token/${path}`);
      expect(init).toMatchObject({
        credentials: "same-origin", cache: "no-store", method: "POST", body: JSON.stringify(body),
      });
      expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
      expect(new Headers(init.headers).get("X-Hestia-Expected-Actor")).toBe(OWNER_TAG);
      expect(new Headers(init.headers).get("X-Hestia-Contract-Version")).toBe(
        { list: "0.136.0", revoke: "0.96.0" }[path] ?? null);
      if (path === "list") expect(init.signal).toBeInstanceOf(AbortSignal);
      else expect(init.signal).toBeUndefined();
    });
  });

  it("discovers QR login and posts the advertised origin using the browser session", async () => {
    const features = { auth_contract: 2, features: ["qr_login"], qr_origin: "https://home.example" };
    const fetchMock = respond(200, features);
    expect(await budgetApi.authFeatures()).toEqual({ ok: true, data: features });
    expect(sent(fetchMock).url.pathname).toBe("/api/auth/features");
    const payload = `hestia-login:${features.qr_origin}#1234567890123456789`;
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ qr_payload: payload })));
    expect(await budgetApi.issueQrLoginCode(features.qr_origin)).toEqual({
      ok: true, data: { qr_payload: payload },
    });
    const { url, init } = sent(fetchMock, 1);
    expect(url.pathname).toBe("/api/auth/qr-code");
    expect(init).toMatchObject({
      credentials: "same-origin", cache: "no-store", method: "POST",
      body: JSON.stringify({ origin: features.qr_origin }),
    });
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
  });

  it("posts the explicit category colour spread mutation", async () => {
    const fetchMock = respond(200, { ok: true, categories: [] });
    await budgetApi.spreadCategoryColors();
    const { url, init } = sent(fetchMock);
    expect(url.pathname).toBe("/api/budget/analytics/category-colors-spread");
    expect(init).toMatchObject({ credentials: "same-origin", cache: "no-store", method: "POST", body: "{}" });
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
    expect(new Headers(init.headers).get("X-Hestia-Expected-Actor")).toBe(OWNER_TAG);
  });

  it("asks for the largest page of transactions unless another limit is given", async () => {
    const fetchMock = respond(200, { period: "2026-11", transactions: [], filtered_total: 0, next_cursor: null });
    const filter = { currency: "PLN", category: "", kind: "", query: "" };
    await budgetApi.analyticsTransactions("2026-11", filter, "opaque", 20);
    expect(Object.fromEntries(sent(fetchMock).url.searchParams)).toEqual({ period: "2026-11", currency: "PLN", cursor: "opaque", limit: "20" });
    await budgetApi.analyticsTransactions("2026-11", filter);
    expect(Object.fromEntries(sent(fetchMock, 1).url.searchParams)).toEqual({ period: "2026-11", currency: "PLN", limit: "200" });
    await budgetApi.recurring();
    expect(sent(fetchMock, 2).url.pathname).toMatch(/\/api\/budget\/analytics\/recurring$/);
    expect(sent(fetchMock, 2).url.search).toBe("");
    expect(new Headers(sent(fetchMock, 2).init.headers).get("X-Hestia-Contract-Version")).toBe("0.80.0");
    await budgetApi.recurring("EUR");
    expect(Object.fromEntries(sent(fetchMock, 3).url.searchParams)).toEqual({ currency: "EUR" });
    await budgetApi.spendingLimits("2026-11");
    expect(sent(fetchMock, 4).url.pathname).toMatch(/\/api\/budget\/analytics\/spending-limits$/);
    expect(Object.fromEntries(sent(fetchMock, 4).url.searchParams)).toEqual({ period: "2026-11" });
    await budgetApi.spendingLimits("2026-11", "PLN");
    expect(Object.fromEntries(sent(fetchMock, 5).url.searchParams)).toEqual({ period: "2026-11", currency: "PLN" });
    await budgetApi.saveSpendingLimit({
      category_id: "cat-food", currency: "PLN", monthly_limit: "500.5", warning_percent: 80, enabled: true, expected_version: 0,
    });
    expect(sent(fetchMock, 6).url.pathname).toMatch(/\/api\/budget\/analytics\/spending-limit-save$/);
    expect(sent(fetchMock, 6).init.method).toBe("POST");
    expect(JSON.parse(sent(fetchMock, 6).init.body as string)).toEqual({
      category_id: "cat-food", currency: "PLN", monthly_limit: "500.5", warning_percent: 80, enabled: true, expected_version: 0,
    });
    await budgetApi.mortgages();
    expect(sent(fetchMock, 7).url.pathname).toMatch(/\/api\/budget\/analytics\/mortgages$/);
    expect(sent(fetchMock, 7).url.search).toBe("");
    await budgetApi.saveMortgage({
      schedule_id: null, label: "Synthetic Loan", amount: "2450.5", currency: "PLN", due_day: 10,
      start_date: "2026-01-01", end_date: null, remind_days_before: 5, destination_kind: "owner_inbox",
      enabled: true, expected_version: 0,
    });
    expect(sent(fetchMock, 8).url.pathname).toMatch(/\/api\/budget\/analytics\/mortgage-save$/);
    expect(sent(fetchMock, 8).init.method).toBe("POST");
    expect(JSON.parse(sent(fetchMock, 8).init.body as string)).toMatchObject({
      schedule_id: null, label: "Synthetic Loan", destination_kind: "owner_inbox", expected_version: 0,
    });
    await budgetApi.setMortgagePayment({ schedule_id: "mtg-1", month: "2026-11", paid: true, expected_version: 1 });
    expect(sent(fetchMock, 9).url.pathname).toMatch(/\/api\/budget\/analytics\/mortgage-payment-set$/);
    expect(JSON.parse(sent(fetchMock, 9).init.body as string)).toEqual({
      schedule_id: "mtg-1", month: "2026-11", paid: true, expected_version: 1,
    });
    await budgetApi.inbox();
    expect(sent(fetchMock, 10).url.pathname).toMatch(/\/api\/budget\/analytics\/inbox$/);
    expect(sent(fetchMock, 10).url.search).toBe("");
    await budgetApi.markInbox({
      items: [{ kind: "consent_renewal", subject_id: "a".repeat(64), milestone: "g1:exp1800000000:lead:7" }],
      read: true,
      expected_reads_version: "0".repeat(64),
    });
    expect(sent(fetchMock, 11).url.pathname).toMatch(/\/api\/budget\/analytics\/inbox-mark$/);
    expect(sent(fetchMock, 11).init.method).toBe("POST");
    expect(Object.keys(sent(fetchMock, 11).init.headers as Record<string, string>)).not.toContain("Authorization");
    expect(JSON.parse(sent(fetchMock, 11).init.body as string)).toEqual({
      items: [{ kind: "consent_renewal", subject_id: "a".repeat(64), milestone: "g1:exp1800000000:lead:7" }],
      read: true,
      expected_reads_version: "0".repeat(64),
    });
  });

  it("sends row_keys via JSON POST without Authorization header for transactions-by-keys", async () => {
    const fetchMock = respond(200, { period: "", start: "", end: "", snapshot_digest: "d", transactions: [], filtered_total: 0, next_cursor: null });
    await budgetApi.analyticsTransactionsByKeys({ row_keys: ["acc-1/r1", "acc-2/r2"], currency: "PLN" });
    const { url, init } = sent(fetchMock);
    expect(url.pathname).toMatch(/\/api\/budget\/analytics\/transactions-by-keys$/);
    expect(url.search).toBe("");
    expect(init.method).toBe("POST");
    expect(Object.keys(init.headers as Record<string, string>)).not.toContain("Authorization");
    expect(JSON.parse(init.body as string)).toEqual({ limit: 200, row_keys: ["acc-1/r1", "acc-2/r2"], currency: "PLN" });
  });

  it("requests uncategorised groups with contract opt-in and uses the existing rule batch operations", async () => {
    const fetchMock = respond(200, { groups: [] });
    expect(await budgetApi.uncategorised()).toEqual({ ok: true, data: { groups: [] } });
    const read = sent(fetchMock);
    expect(read.url.pathname).toBe("/api/budget/analytics/uncategorised");
    expect(read.url.search).toBe("");
    expect(new Headers(read.init.headers).get("X-Hestia-Contract-Version")).toBe("0.72.0");
    expect(new Headers(read.init.headers).get("X-Hestia-Expected-Actor")).toBe(OWNER_TAG);

    const candidate = { ...ruleCandidate(null), value: "synthetic shop", category_id: "synthetic-category" };
    await budgetApi.previewRules([candidate]);
    await budgetApi.saveRules("synthetic-preview");
    for (const [index, operation, body] of [
      [1, "rule-batch-preview", { rules: [candidate] }],
      [2, "rule-batch-save", { preview_id: "synthetic-preview" }],
    ] as const) {
      const { url, init } = sent(fetchMock, index);
      expect(url.pathname).toBe(`/api/budget/analytics/${operation}`);
      expect(init).toMatchObject({ method: "POST", body: JSON.stringify(body) });
      expect(new Headers(init.headers).get("X-Hestia-Expected-Actor")).toBe(OWNER_TAG);
    }
  });

  it("builds quarantine reads with and without an account filter", async () => {
    const fetchMock = respond(200, {});
    await budgetApi.quarantine();
    expect(sent(fetchMock).url.pathname).toMatch(/\/api\/budget\/analytics\/quarantine$/);
    expect(sent(fetchMock).url.search).toBe("");
    expect(sent(fetchMock).init.method).toBeUndefined();
    expect(new Headers(sent(fetchMock).init.headers).get("X-Hestia-Contract-Version")).toBe("0.63.0");
    await budgetApi.quarantine("acc-1");
    expect(sent(fetchMock, 1).url.pathname).toMatch(/\/api\/budget\/analytics\/quarantine$/);
    expect(Object.fromEntries(sent(fetchMock, 1).url.searchParams)).toEqual({ account_id: "acc-1" });
    expect(sent(fetchMock, 1).init.method).toBeUndefined();
  });

  it("posts quarantine dismissals with actor binding and contract opt-in", async () => {
    const fetchMock = respond(200, { ok: true, dismissal: { dismissed_count: 1 } });
    await budgetApi.dismissQuarantineItem({ batch_id: "synthetic-import", ordinal: 0 });
    await budgetApi.dismissQuarantineBatch("synthetic-import");
    for (const [index, operation] of ["quarantine-dismiss", "quarantine-dismiss-batch"].entries()) {
      const { url, init } = sent(fetchMock, index);
      expect(url.pathname).toBe(`/api/budget/analytics/${operation}`);
      expect(url.search).toBe("");
      expect(init.method).toBe("POST");
      const headers = new Headers(init.headers);
      expect(headers.get("X-Hestia-Contract-Version")).toBe("0.63.0");
      expect(headers.get("X-Hestia-Expected-Actor")).toBe(OWNER_TAG);
      expect(headers.get("Authorization")).toBeNull();
      expect(JSON.parse(init.body as string)).toEqual(
        index === 0 ? { batch_id: "synthetic-import", ordinal: 0 } : { batch_id: "synthetic-import" },
      );
    }
  });

  it("sends refresh with its idempotency key, JSON body and no Authorization header", async () => {
    const fetchMock = respond(202, { ok: true, job: { id: "job", created: true } });
    await budgetApi.refresh(connection, { accountId: "local-a", operation: "balances" }, "synthetic-key-0000001");
    const { url, init } = sent(fetchMock);
    expect(url.pathname).toMatch(/\/api\/budget\/refresh$/);
    const headers = new Headers(init.headers);
    expect(headers.get("Idempotency-Key")).toBe("synthetic-key-0000001");
    expect(headers.get("Content-Type")).toBe("application/json");
    expect(headers.get("X-Hestia-Expected-Actor")).toBe(OWNER_TAG);
    expect(headers.has("Authorization")).toBe(false);
    expect(JSON.parse(init.body as string)).toEqual({ connection_id: "bank", expected_version: 4,
      account_id: "local-a", operation: "balances" });
    await budgetApi.refresh(connection);
    expect(JSON.parse(sent(fetchMock, 1).init.body as string)).toEqual({ connection_id: "bank", expected_version: 4 });
  });

  it("reads the forecast with optional horizon and currency query parameters", async () => {
    const data = forecastOf();
    const fetchMock = respond(200, data);
    expect(await budgetApi.forecast()).toEqual({ ok: true, data });
    const { url, init } = sent(fetchMock);
    expect(url.pathname).toMatch(/\/api\/budget\/analytics\/forecast$/);
    expect(url.search).toBe("");
    expect(init).toMatchObject({ credentials: "same-origin", cache: "no-store" });
    expect(init.signal).toBeInstanceOf(AbortSignal);

    await budgetApi.forecast(6, "EUR");
    expect(Object.fromEntries(sent(fetchMock, 1).url.searchParams)).toEqual({ months: "6", currency: "EUR" });
    await budgetApi.forecast(12, "");
    expect(Object.fromEntries(sent(fetchMock, 2).url.searchParams)).toEqual({ months: "12" });
    await budgetApi.forecast(undefined, "PLN");
    expect(Object.fromEntries(sent(fetchMock, 3).url.searchParams)).toEqual({ currency: "PLN" });
  });

  it("reads the money flow of the running or of a given month", async () => {
    const fetchMock = respond(200, {});
    expect(await budgetApi.moneyFlow()).toEqual({ ok: true, data: {} });
    await budgetApi.moneyFlow("2026-10");
    const { url, init } = sent(fetchMock);
    expect(url.pathname + url.search).toMatch(/\/api\/budget\/analytics\/money-flow$/);
    expect(new Headers(init.headers).get("X-Hestia-Contract-Version")).toBe("0.119.0");
    expect(sent(fetchMock, 1).url.search).toBe("?period=2026-10");
  });

  it("reads the monthly budget with optional period and currency query parameters", async () => {
    const data = monthlyBudgetOf();
    const fetchMock = respond(200, data);
    expect(await budgetApi.monthlyBudget()).toEqual({ ok: true, data });
    const { url, init } = sent(fetchMock);
    expect(url.pathname).toMatch(/\/api\/budget\/analytics\/monthly-budget$/);
    expect(url.search).toBe("");
    expect(new Headers(init.headers).get("X-Hestia-Contract-Version")).toBe("0.140.0");
    expect(init).toMatchObject({ credentials: "same-origin", cache: "no-store" });
    expect(init.signal).toBeInstanceOf(AbortSignal);

    await budgetApi.monthlyBudget("2026-10", "EUR");
    expect(Object.fromEntries(sent(fetchMock, 1).url.searchParams)).toEqual({ period: "2026-10", currency: "EUR" });
    await budgetApi.monthlyBudget("2026-10", "");
    expect(Object.fromEntries(sent(fetchMock, 2).url.searchParams)).toEqual({ period: "2026-10" });
    await budgetApi.monthlyBudget(undefined, "PLN");
    expect(Object.fromEntries(sent(fetchMock, 3).url.searchParams)).toEqual({ currency: "PLN" });
  });

  it("reads monthly budget charts with optional period, currency, and history query parameters", async () => {
    const data = monthlyBudgetChartsOf();
    const fetchMock = respond(200, data);
    expect(await budgetApi.monthlyBudgetCharts()).toEqual({ ok: true, data });
    const { url, init } = sent(fetchMock);
    expect(url.pathname).toMatch(/\/api\/budget\/analytics\/monthly-budget\/charts$/);
    expect(url.search).toBe("");
    expect(new Headers(init.headers).get("X-Hestia-Contract-Version")).toBe("0.140.0");
    expect(init).toMatchObject({ credentials: "same-origin", cache: "no-store" });
    expect(init.signal).toBeInstanceOf(AbortSignal);

    await budgetApi.monthlyBudgetCharts("2026-10", "EUR", 12);
    expect(Object.fromEntries(sent(fetchMock, 1).url.searchParams)).toEqual({
      period: "2026-10", currency: "EUR", history: "12",
    });
    await budgetApi.monthlyBudgetCharts(undefined, "PLN", 6);
    expect(Object.fromEntries(sent(fetchMock, 2).url.searchParams)).toEqual({ currency: "PLN", history: "6" });
  });

  it("marks a month as settled and takes the mark back", async () => {
    const settlement = { period: "2026-10", currency: "PLN", settled: { on: "2026-11-03", amount: "-350" }, changed: true };
    const fetchMock = respond(200, { ok: true, settlement });
    expect(await budgetApi.settleMonth({ period: "2026-10", currency: "PLN", amount: "-350" }))
      .toEqual({ ok: true, data: { ok: true, settlement } });
    const { url, init } = sent(fetchMock);
    expect(url.pathname).toMatch(/\/api\/budget\/analytics\/month-settled$/);
    expect(new Headers(init.headers).get("X-Hestia-Contract-Version")).toBeNull();
    expect(init).toMatchObject({ method: "POST", body: '{"period":"2026-10","currency":"PLN","amount":"-350"}' });
    await budgetApi.settleMonth({ period: "2026-10", currency: "PLN", amount: null });
    expect(new Headers(sent(fetchMock, 1).init.headers).get("X-Hestia-Contract-Version")).toBeNull();
    expect(sent(fetchMock, 1).init.body).toBe('{"period":"2026-10","currency":"PLN","amount":null}');

    await budgetApi.settleMonth({ period: "2026-10", currency: "PLN", amount: "-350", expected_settled: null });
    expect(new Headers(sent(fetchMock, 2).init.headers).get("X-Hestia-Contract-Version")).toBe("0.135.0");
    expect(JSON.parse(sent(fetchMock, 2).init.body as string)).toEqual({
      period: "2026-10", currency: "PLN", amount: "-350", expected_settled: null,
    });
    const mark = { on: "2026-11-03", amount: "-350" };
    await budgetApi.settleMonth({ period: "2026-10", currency: "PLN", amount: null, expected_settled: mark });
    expect(new Headers(sent(fetchMock, 3).init.headers).get("X-Hestia-Contract-Version")).toBe("0.135.0");
    expect(JSON.parse(sent(fetchMock, 3).init.body as string)).toEqual({
      period: "2026-10", currency: "PLN", amount: null, expected_settled: mark,
    });
  });

  it("retries monthly budget reads from 0.140.0 down to 0.80.0 on older servers", async () => {
    const contractHeader = "X-Hestia-Contract-Version";
    const rejectVersion = () => Promise.resolve(
      new Response(JSON.stringify({ error: "budget_analytics_contract_version_invalid" }), { status: 400 }),
    );
    const fetchMock = respond(200, {});
    fetchMock.mockImplementationOnce(rejectVersion);
    expect(await budgetApi.monthlyBudget()).toEqual({ ok: true, data: {} });
    expect([0, 1].map((index) => new Headers(sent(fetchMock, index).init.headers).get(contractHeader)))
      .toEqual(["0.140.0", "0.139.0"]);

    fetchMock.mockImplementationOnce(rejectVersion).mockImplementationOnce(rejectVersion)
      .mockImplementationOnce(rejectVersion).mockImplementationOnce(rejectVersion).mockImplementationOnce(rejectVersion)
      .mockImplementationOnce(rejectVersion).mockImplementationOnce(rejectVersion).mockImplementationOnce(rejectVersion);
    expect(await budgetApi.monthlyBudgetCharts()).toEqual({ ok: true, data: {} });
    expect([2, 3, 4, 5, 6, 7, 8, 9, 10].map((index) => new Headers(sent(fetchMock, index).init.headers).get(contractHeader)))
      .toEqual(["0.140.0", "0.139.0", "0.138.0", "0.116.0", "0.113.0", "0.111.0", "0.89.0", "0.80.0", null]);

    fetchMock.mockImplementationOnce(rejectVersion).mockImplementationOnce(rejectVersion)
      .mockImplementationOnce(rejectVersion);
    expect(await budgetApi.money()).toEqual({ ok: true, data: {} });
    expect([11, 12, 13, 14].map((index) => new Headers(sent(fetchMock, index).init.headers).get(contractHeader)))
      .toEqual(["0.138.0", "0.110.0", "0.109.0", null]);

    const rejectAccounts = () => Promise.resolve(
      new Response(JSON.stringify({ error: "budget_contract_version_invalid" }), { status: 400 }),
    );
    fetchMock.mockImplementationOnce(rejectAccounts).mockImplementationOnce(rejectAccounts);
    expect(await budgetApi.accounts()).toEqual({ ok: true, data: {} });
    expect([15, 16, 17].map((index) => new Headers(sent(fetchMock, index).init.headers).get(contractHeader)))
      .toEqual(["0.130.0", "0.110.0", null]);

    fetchMock.mockImplementationOnce(rejectVersion);
    expect(await budgetApi.connections()).toEqual({ ok: true, data: {} });
    expect([18, 19].map((index) => new Headers(sent(fetchMock, index).init.headers).get(contractHeader)))
      .toEqual(["0.121.0", null]);

    // A change asks for what the server has sent before.
    await budgetApi.setKind(account({ closed: true }), "savings");
    await budgetApi.setKind(account({ holder: null }), "savings");
    await budgetApi.setKind(account(), "savings");
    expect([20, 21, 22].map((index) => new Headers(sent(fetchMock, index).init.headers).get(contractHeader)))
      .toEqual(["0.130.0", "0.110.0", null]);
  });

  it("sends every control with the entity's current version", async () => {
    const fetchMock = respond(200, { ok: true });
    await budgetApi.setSelected(account({ control_version: 7 }), false);
    await budgetApi.setKind(account({ control_version: 8 }), "savings");
    await budgetApi.setCreditLimit(account({ control_version: 9 }), { amount: "10000", currency: "PLN" });
    await budgetApi.setCreditLimit(account({ control_version: 10 }), null);
    await budgetApi.setHolder(account({ control_version: 11 }), { kind: "joint", name: null });
    await budgetApi.setPaused(connection, true);
    await budgetApi.setBackground(connection, true);
    const bodies = fetchMock.mock.calls.map((_, index) => JSON.parse(sent(fetchMock, index).init.body as string) as unknown);
    expect(bodies).toEqual([
      { account_id: "local-a", selected: false, expected_version: 7 },
      { account_id: "local-a", kind: "savings", expected_version: 8 },
      { account_id: "local-a", credit_limit: { amount: "10000", currency: "PLN" }, expected_version: 9 },
      { account_id: "local-a", credit_limit: null, expected_version: 10 },
      { account_id: "local-a", holder: { kind: "joint", name: null }, expected_version: 11 },
      { connection_id: "bank", paused: true, expected_version: 4 },
      { connection_id: "bank", enabled: true, expected_version: 4 },
    ]);
    await budgetApi.accounts("bank");
    await budgetApi.jobs();
    await budgetApi.balances("local-a");
    await budgetApi.limits();
    expect(sent(fetchMock, 10).url.pathname).toMatch(/\/api\/budget\/limits$/);
    await budgetApi.consentStatus();
    await budgetApi.consentPending();
    await budgetApi.consentRenewalReminders();
    await budgetApi.consentReconcile();
    await budgetApi.consentStart(connection, "renew");
    await budgetApi.consentCancel("flow-1");
    expect([11, 12, 13, 14, 15, 16].map((index) => sent(fetchMock, index).url.pathname.replace(/.*\/api\/budget\//, "")))
      .toEqual(["consent/status", "consent/pending", "consent/renewal-reminders", "consent/reconcile", "consent/start", "consent/cancel"]);
    expect(sent(fetchMock, 13).url.search).toBe("");
    expect(sent(fetchMock, 14).url.search).toBe("");
    expect(JSON.parse(sent(fetchMock, 15).init.body as string)).toEqual({ connection_id: "bank", expected_version: 4, intent: "renew" });
    expect(JSON.parse(sent(fetchMock, 16).init.body as string)).toEqual({ flow_id: "flow-1" });
    expect(sent(fetchMock, 7).url.searchParams.get("connection_id")).toBe("bank");
    expect(sent(fetchMock, 8).url.search).toBe("");
  });

  it("treats an unreadable or incomplete success as an unknown outcome", async () => {
    respond(202, {});
    expect(await budgetApi.refresh(connection)).toEqual({ ok: false, status: 202, error: "budget_uncertain" });
    respond(202, { ok: true, job: { id: "job" } });
    expect((await budgetApi.refresh(connection)).ok).toBe(false);
    respond(202, { ok: true, job: null });
    expect((await budgetApi.refresh(connection)).ok).toBe(false);
    respond(202, { ok: true, job: { id: "job", status: "queued", connection_id: "bank", created: true } });
    expect(await budgetApi.refresh(connection)).toMatchObject({ ok: true, data: { job: { id: "job", created: true } } });
    respond(409, { ok: false, error: "budget_refresh_in_progress" });
    expect(await budgetApi.refresh(connection)).toMatchObject({ ok: false, status: 409 });
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("not json", { status: 202 }))));
    expect(await budgetApi.refresh(connection)).toEqual({ ok: false, status: 202, error: "budget_uncertain" });
    const fetchMock = respond(200, {
      user: "owner", installation_permissions: [], own_budget: {
        permissions: ["budget.view"], can_view: true, can_use_receipts: true, can_manage_devices: true,
      }, delegated_receipts: null, household_available: false,
    });
    expect((await budgetApi.capabilities()).ok).toBe(true);
    expect(sent(fetchMock).url.pathname).toMatch(/\/api\/me\/capabilities$/);
  });

  it("parses nested actor errors", async () => {
    respond(409, { error: { code: "budget_actor_changed" } });
    expect(await budgetApi.connections()).toEqual({
      ok: false, status: 409, error: "budget_actor_changed", current: undefined,
    });
  });

  it("asks an older server again at the read-only delegation version, and keeps its answer or its failure", async () => {
    const older = (): Response => new Response(JSON.stringify({ ...capabilitiesFor(), own_budget: null, delegated_budget: undefined }));
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(older()));
    vi.stubGlobal("fetch", fetchMock);
    const versions = (): (string | null)[] => fetchMock.mock.calls
      .map(([, init]) => new Headers((init as RequestInit).headers).get("X-Hestia-Contract-Version"));
    const scoped = createBudgetApi("owner");
    const result = await scoped.capabilities();
    expect(versions()).toEqual(["0.95.0", "0.87.0"]);
    expect(result.ok && "delegated_budget" in result.data).toBe(false);

    fetchMock.mockImplementationOnce(() => Promise.resolve(older()))
      .mockImplementationOnce(() => Promise.resolve(new Response("", { status: 503 })));
    expect((await scoped.capabilities()).ok).toBe(false);

    fetchMock.mockClear();
    fetchMock.mockImplementation(() => Promise.resolve(new Response(JSON.stringify(capabilitiesFor()))));
    expect((await scoped.capabilities()).ok).toBe(true);
    expect(versions()).toEqual(["0.95.0"]);
  });

  it("negotiates the edit contract for a delegate's analytics writes only", async () => {
    const access = (own: boolean) => ({ ...capabilitiesFor(), ...(own ? {} : { own_budget: null, delegated_budget: {
      permissions: ["budget.edit", "budget.view"], can_view: true, can_use_receipts: false, can_edit: true } }) });
    for (const own of [false, true]) {
      const versions = new Map<string, string | null>();
      vi.stubGlobal("fetch", vi.fn((input: URL, init: RequestInit) => {
        versions.set(input.pathname.replace(/^.*\/api\//, ""), new Headers(init.headers).get("X-Hestia-Contract-Version"));
        return Promise.resolve(new Response(JSON.stringify(access(own))));
      }));
      const scoped = createBudgetApi("owner");
      await scoped.capabilities();
      await scoped.createCategory({ name: "Synthetic", parent_id: null });
      await scoped.spreadCategoryColors();
      await scoped.dismissQuarantineBatch("synthetic-batch");
      await scoped.receiptDevices();
      await scoped.analyticsTransactionsByKeys({ row_keys: ["synthetic/entry"] });
      const edit = own ? null : "0.95.0";
      expect(versions.get("budget/analytics/category-create")).toBe(edit);
      expect(versions.get("budget/analytics/category-colors-spread")).toBe(edit);
      expect(versions.get("budget/analytics/quarantine-dismiss-batch")).toBe(edit ?? "0.63.0");
      expect(versions.get("budget/receipts/device-token/list")).toBe("0.136.0");
      expect(versions.get("budget/analytics/transactions-by-keys")).toBe("0.116.0");

      // The month of an income needs a newer contract than an edit on a shared ledger, and must not lose it there.
      const row = incomeEntry("salary");
      const annotated = async (month?: string | null) => {
        await scoped.annotate(annotationRequest(row, { mode: "auto" }, "auto", null, month));
        return versions.get("budget/analytics/annotation");
      };
      expect(await annotated()).toBe(edit);
      expect(await annotated("2026-12")).toBe("0.116.0");
      expect(await annotated(null)).toBe("0.116.0");

      const settledVersion = async (expectedSettled?: { on: string; amount: string } | null) => {
        await scoped.settleMonth({
          period: "2026-10",
          currency: "PLN",
          amount: "-350",
          ...(expectedSettled === undefined ? {} : { expected_settled: expectedSettled }),
        });
        return versions.get("budget/analytics/month-settled");
      };
      expect(await settledVersion()).toBe(edit);
      expect(await settledVersion(null)).toBe("0.135.0");
      expect(await settledVersion({ on: "2026-11-03", amount: "-350" })).toBe("0.135.0");
    }
  });

  it("coalesces concurrent capabilities checks without caching the next one", async () => {
    let resolveCapabilities!: (response: Response) => void;
    const fetchMock = vi.fn(() => new Promise<Response>((resolve) => { resolveCapabilities = resolve; }));
    vi.stubGlobal("fetch", fetchMock);
    const scoped = createBudgetApi("owner");
    const first = scoped.capabilities();
    const second = scoped.capabilities();
    expect(second).toBe(first);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    resolveCapabilities(new Response(JSON.stringify(capabilitiesFor()), { status: 200 }));
    expect((await Promise.all([first, second])).every((result) => result.ok)).toBe(true);
    fetchMock.mockImplementation(() => Promise.resolve(new Response(JSON.stringify(capabilitiesFor()), { status: 200 })));
    expect((await scoped.capabilities()).ok).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("works when crypto.subtle is undefined", async () => {
    const fetchMock = respond(200, {});
    vi.stubGlobal("crypto", {});
    const scoped = createBudgetApi("owner");
    expect((await scoped.capabilities()).ok).toBe(true);
    expect((await scoped.accounts()).ok).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("locks every mutation without blocking read-only POST queries", async () => {
    const scoped = createBudgetApi("owner");
    const fetchMock = respond(200, {});
    await scoped.capabilities();
    fetchMock.mockClear();
    scoped.setAuthorizationLocked(true);
    expect(await scoped.setPaused(connection, true)).toEqual({
      ok: false, status: 503, error: "budget_server_changed",
    });
    expect(fetchMock).not.toHaveBeenCalled();
    expect((await scoped.receiptDevices()).ok).toBe(true);
    expect((await scoped.analyticsTransactionsByKeys({ row_keys: [], currency: "PLN" })).ok).toBe(true);
    expect((await scoped.receiptsList({ limit: 10 })).ok).toBe(true);
    expect((await scoped.receiptsSearch({ query: "Lidl", limit: 10 })).ok).toBe(true);
    expect((await scoped.receiptDetail("rec-1")).ok).toBe(true);
    expect((await scoped.receiptImage("rec-1")).ok).toBe(true);
    expect(await scoped.confirmReceipt({
      receipt_id: "rec-1",
      expected_version: 1,
      raw_shop_name: "Shop",
      raw_nip: null,
      receipt_date: "2026-11-14",
      receipt_time: null,
      total_amount: "10.00",
      currency: "PLN",
      receipt_kind: "purchase",
      payment_method: "card",
      lines: null,
      link: null,
    })).toEqual({ ok: false, status: 503, error: "budget_server_changed" });
    expect(await scoped.deleteReceipt({ receipt_id: "rec-1", expected_version: 1 })).toEqual({
      ok: false, status: 503, error: "budget_server_changed",
    });
    expect(scoped.isAuthorizationLocked()).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(6);
    scoped.setAuthorizationLocked(false);
    expect(scoped.isAuthorizationLocked()).toBe(false);
    await scoped.setPaused(connection, true);
    expect(fetchMock).toHaveBeenCalledTimes(7);
  });

  it("echoes X-Hestia-Expected-Actor on every receipt endpoint and aborts pending receipt reads on actor change", async () => {
    const fetchMock = respond(200, {});
    const scoped = createBudgetApi("owner");
    await scoped.capabilities();

    await scoped.receiptsList({ limit: 25 });
    await scoped.receiptsSearch({ query: "Lidl", limit: 10 });
    await scoped.receiptDetail("rec-42");
    await scoped.confirmReceipt({
      receipt_id: "rec-42",
      expected_version: 1,
      raw_shop_name: "Sklep",
      raw_nip: null,
      receipt_date: "2026-11-14",
      receipt_time: null,
      total_amount: "12.00",
      currency: "PLN",
      receipt_kind: "purchase",
      payment_method: "card",
      lines: null,
      link: null,
    });
    await scoped.deleteReceipt({ receipt_id: "rec-42", expected_version: 2 });
    for (const index of [1, 2, 3, 4, 5]) {
      expect(new Headers(sent(fetchMock, index).init.headers).get("X-Hestia-Expected-Actor")).toBe(OWNER_TAG);
    }

    let resolveDetail!: (response: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveDetail = resolve; }));
    const pendingDetail = scoped.receiptDetail("rec-stale");
    const detailSignal = sent(fetchMock, 6).init.signal;
    fetchMock.mockImplementationOnce(() =>
      Promise.resolve(new Response(JSON.stringify(capabilitiesFor("mallory", "B".repeat(43))), { status: 200 })));
    expect(await scoped.capabilities()).toEqual({ ok: false, status: 409, error: "budget_actor_changed" });
    resolveDetail(new Response(JSON.stringify({ receipt: { receipt_id: "rec-stale" }, candidates: [] }), { status: 200 }));
    expect(await pendingDetail).toEqual({ ok: false, status: 409, error: "budget_actor_changed" });
    expect(detailSignal?.aborted).toBe(true);
  });

  it("aborts and discards a pending read when capabilities return 404", async () => {
    const fetchMock = respond(200, {});
    const scoped = createBudgetApi("owner");
    await scoped.capabilities();
    let resolveRules!: (response: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveRules = resolve; }));
    const pending = scoped.rules();
    const signal = sent(fetchMock, 1).init.signal;
    fetchMock.mockImplementationOnce(() => Promise.resolve(new Response("", { status: 404 })));
    expect(await scoped.capabilities()).toMatchObject({ ok: false, status: 404 });
    resolveRules(new Response(JSON.stringify({ rules: [{ value: "other actor" }] }), { status: 200 }));
    expect(await pending).toEqual({ ok: false, status: 503, error: "budget_server_changed" });
    expect(signal?.aborted).toBe(true);
    const calls = fetchMock.mock.calls.length;
    expect(await scoped.rules()).toEqual({ ok: false, status: 503, error: "budget_server_changed" });
    expect(fetchMock).toHaveBeenCalledTimes(calls);
  });

  it("refuses every exported Budget read while unverified", async () => {
    const fetchMock = respond(200, {});
    const api = createBudgetApi("owner");
    const reads: Array<[string, () => Promise<BudgetResult<unknown>>]> = [
      ["authFeatures", () => api.authFeatures()],
      ["connections", () => api.connections()],
      ["accounts", () => api.accounts()],
      ["transactions", () => api.transactions("account")],
      ["balances", () => api.balances("account")],
      ["limits", () => api.limits()],
      ["consentStatus", () => api.consentStatus()],
      ["consentPending", () => api.consentPending()],
      ["consentRenewalReminders", () => api.consentRenewalReminders()],
      ["consentReconcile", () => api.consentReconcile()],
      ["jobs", () => api.jobs()],
      ["overview", () => api.overview("2026-11")],
      ["analyticsTransactions", () => api.analyticsTransactions("2026-11", {} as never)],
      ["analyticsTransactionsByKeys", () => api.analyticsTransactionsByKeys({ row_keys: [], currency: "PLN" })],
      ["categories", () => api.categories()],
      ["transfers", () => api.transfers("2026-11", "pending" as never)],
      ["rules", () => api.rules()],
      ["recurring", () => api.recurring()],
      ["quarantine", () => api.quarantine()],
      ["spendingLimits", () => api.spendingLimits("2026-11")],
      ["mortgages", () => api.mortgages()],
      ["mortgageReferenceCandidates", () => api.mortgageReferenceCandidates()],
      ["forecast", () => api.forecast()],
      ["monthlyBudget", () => api.monthlyBudget()],
      ["monthlyBudgetCharts", () => api.monthlyBudgetCharts()],
      ["inbox", () => api.inbox()],
      ["receiptDevices", () => api.receiptDevices()],
      ["receiptsList", () => api.receiptsList()],
      ["receiptsSearch", () => api.receiptsSearch({ query: "Lidl", limit: 10 })],
      ["receiptDetail", () => api.receiptDetail("rec-1")],
      ["receiptImage", () => api.receiptImage("rec-1")],
    ];
    for (const [name, read] of reads) {
      expect(await read(), name).toEqual({ ok: false, status: 503, error: "budget_server_changed" });
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("asks for the receipts of given entries with the version that knows them", async () => {
    const fetchMock = respond(200, { receipts: [], next_cursor: null });
    await budgetApi.receiptsList({ linked: true, row_keys: ["acc-1/entry"] });
    await budgetApi.receiptsList({ linked: true });
    expect([0, 1].map((index) => new Headers(sent(fetchMock, index).init.headers).get("X-Hestia-Contract-Version")))
      .toEqual(["0.127.0", "0.61.0"]);
  });

  it("asks for transactions with the month of an income, and older servers without it or without a version", async () => {
    const payload = { period: "2026-11", start: "2026-11-01", end: "2026-11-30", snapshot_digest: "d", transactions: [], filtered_total: 0, next_cursor: null };
    const fetchMock = respond(200, payload);
    const filter = { currency: "", category: "", kind: "", query: "" };
    const rejectVersion = () => Promise.resolve(
      new Response(JSON.stringify({ error: "budget_analytics_contract_version_invalid" }), { status: 400 }),
    );
    const versions = (...indexes: number[]) => indexes.map((index) =>
      new Headers(sent(fetchMock, index).init.headers).get("X-Hestia-Contract-Version"));
    fetchMock.mockImplementationOnce(rejectVersion);
    expect(await budgetApi.analyticsTransactions("2026-11", filter)).toEqual({ ok: true, data: payload });
    expect(versions(0, 1)).toEqual(["0.116.0", "0.60.0"]);

    fetchMock.mockImplementationOnce(rejectVersion).mockImplementationOnce(rejectVersion);
    expect(await budgetApi.analyticsTransactionsByKeys({ row_keys: ["acc-1/r1"] })).toEqual({ ok: true, data: payload });
    expect(versions(2, 3, 4)).toEqual(["0.116.0", "0.60.0", null]);
    expect(sent(fetchMock, 4).init.body).toBe('{"limit":200,"row_keys":["acc-1/r1"]}');
  });

  it("negotiates mortgage references and pace evidence with forecast fallbacks", async () => {
    const contractHeader = "X-Hestia-Contract-Version";
    const fetchMock = respond(200, {});
    await budgetApi.mortgages();
    await budgetApi.forecast();
    await budgetApi.mortgageReferenceCandidates();

    expect(sent(fetchMock, 2).url.pathname).toBe("/api/budget/analytics/mortgage-reference-candidates");
    expect(sent(fetchMock, 2).url.search).toBe("");
    expect([0, 1, 2].map((index) => new Headers(sent(fetchMock, index).init.headers).get(contractHeader)))
      .toEqual(["0.88.0", "0.80.0", "0.64.0"]);

    const schedule = {
      schedule_id: null, label: "Synthetic Loan", amount: "7.5", currency: "PLN", due_day: 5,
      start_date: "2026-01-01", end_date: null, remind_days_before: 5, destination_kind: "owner_inbox",
      enabled: true, expected_version: 0,
    } as const;
    await budgetApi.saveMortgage(schedule);
    expect(new Headers(sent(fetchMock, 3).init.headers).has(contractHeader)).toBe(false);
    const references = [{ hash: "a".repeat(64), last4: "Z001" }];
    await budgetApi.saveMortgage({ ...schedule, match_references: references });
    expect(new Headers(sent(fetchMock, 4).init.headers).get(contractHeader)).toBe("0.64.0");
    expect(JSON.parse(sent(fetchMock, 4).init.body as string)).toEqual({ ...schedule, match_references: references });

    const rejectVersion = () => Promise.resolve(
      new Response(JSON.stringify({ error: "budget_analytics_contract_version_invalid" }), { status: 400 }),
    );
    fetchMock.mockImplementationOnce(rejectVersion).mockImplementationOnce(rejectVersion);
    expect(await budgetApi.mortgages()).toEqual({ ok: true, data: {} });
    expect([5, 6, 7].map((index) => new Headers(sent(fetchMock, index).init.headers).get(contractHeader)))
      .toEqual(["0.88.0", "0.64.0", null]);

    fetchMock.mockImplementationOnce(rejectVersion);
    expect(await budgetApi.forecast()).toEqual({ ok: true, data: {} });
    expect([8, 9].map((index) => new Headers(sent(fetchMock, index).init.headers).get(contractHeader)))
      .toEqual(["0.80.0", "0.78.0"]);

    fetchMock.mockImplementationOnce(rejectVersion).mockImplementationOnce(rejectVersion).mockImplementationOnce(rejectVersion);
    expect(await budgetApi.forecast()).toEqual({ ok: true, data: {} });
    expect([10, 11, 12, 13].map((index) => new Headers(sent(fetchMock, index).init.headers).get(contractHeader)))
      .toEqual(["0.80.0", "0.78.0", "0.64.0", null]);
  });

  it("maps refusals, empty middleware bodies and network loss without throwing", async () => {
    respond(409, { ok: false, error: "budget_version_conflict", current: { id: "bank" } });
    expect(await budgetApi.connections()).toEqual({ ok: false, status: 409, error: "budget_version_conflict", current: { id: "bank" } });
    respond(401, undefined);
    expect(await budgetApi.connections()).toEqual({ ok: false, status: 401, error: "budget_http_401", current: undefined });
    respond(200, undefined);
    expect(await budgetApi.connections()).toEqual({ ok: false, status: 200, error: "budget_uncertain" });
    vi.stubGlobal("fetch", vi.fn(() => Promise.reject(new TypeError("offline"))));
    expect(await budgetApi.connections()).toEqual({ ok: false, status: 0, error: "budget_network" });
  });
});
