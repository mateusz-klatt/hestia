// Synthetic data only.
import { afterEach, describe, expect, it, vi } from "vitest";
import { createBudgetApi } from "./api";
import { payslipsApi, payslipsApiOf, probePayslips } from "./payslips_api";

const OWNER_TAG = "ZYtoux-yHqo-dVxLUe_uXkgvKgk2LWgJCV6VODecrlo";
const ID = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa";

function stub(status: number, body: unknown) {
  const fetchMock = vi.fn((input: unknown) => {
    if ((input as URL).pathname.endsWith("/api/me/capabilities")) {
      return Promise.resolve(new Response(JSON.stringify({
        user: "owner", actor_tag: OWNER_TAG, installation_permissions: [],
        own_budget: { permissions: ["budget.view"], can_view: true, can_use_receipts: false, can_manage_devices: false },
        delegated_receipts: null, household_available: false,
      }), { status: 200 }));
    }
    return Promise.resolve(new Response(JSON.stringify(body), { status }));
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

async function ready() {
  const api = createBudgetApi("owner");
  await api.capabilities();
  api.setAuthorizationLocked(false);
  return api;
}

function lastCall(fetchMock: ReturnType<typeof stub>): { url: URL; init: RequestInit } {
  const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [URL, RequestInit];
  return { url, init };
}

afterEach(() => { vi.unstubAllGlobals(); });

describe("payslip API client", () => {
  it.each([
    ["payslipParseText", (api: Awaited<ReturnType<typeof ready>>) => api.payslipParseText("synthetic"), "parse-text", { text: "synthetic" }],
    ["payslipParsePdf", (api: Awaited<ReturnType<typeof ready>>) => api.payslipParsePdf("JVBERg=="), "parse-pdf", { pdf_base64: "JVBERg==" }],
    ["payslipsList", (api: Awaited<ReturnType<typeof ready>>) => api.payslipsList({ limit: 1 }), "list", { limit: 1 }],
    ["payslipLinkCandidates", (api: Awaited<ReturnType<typeof ready>>) => api.payslipLinkCandidates(ID), "link-candidates", { payslip_id: ID }],
    ["payslipDelete", (api: Awaited<ReturnType<typeof ready>>) => api.payslipDelete({ payslip_id: ID, expected_version: 2 }), "delete",
      { payslip_id: ID, expected_version: 2 }],
    ["payslipUnlink", (api: Awaited<ReturnType<typeof ready>>) => api.payslipUnlink({ payslip_id: ID, expected_version: 3 }), "unlink",
      { payslip_id: ID, expected_version: 3 }],
  ])("%s posts JSON with the expected actor", async (_name, run, path, body) => {
    const fetchMock = stub(200, { ok: true });
    const api = await ready();
    const result = await run(api);
    expect(result.ok).toBe(true);
    const { url, init } = lastCall(fetchMock);
    expect(url.pathname).toBe(`/api/budget/payslips/${path}`);
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual(body);
    expect(new Headers(init.headers).get("X-Hestia-Expected-Actor")).toBe(OWNER_TAG);
    expect(new Headers(init.headers).get("X-Hestia-Contract-Version")).toBe(path === "list" ? "0.98.0" : null);
  });

  it("reads one payslip by id with a GET", async () => {
    const fetchMock = stub(200, { payslip: { id: ID } });
    const api = await ready();
    await api.payslipDetail(ID);
    const { url, init } = lastCall(fetchMock);
    expect(url.pathname).toBe("/api/budget/payslips/detail");
    expect(url.searchParams.get("id")).toBe(ID);
    expect(init.method).toBeUndefined();
  });

  it("sends confirm and link bodies unchanged", async () => {
    const fetchMock = stub(200, { payslip: {} });
    const api = await ready();
    const link = { payslip_id: ID, expected_version: 2, account_id: "local-a", entry_reference: "ref-1", fingerprint: "f".repeat(64) };
    await api.payslipLink(link);
    expect(JSON.parse(lastCall(fetchMock).init.body as string)).toEqual(link);
    const confirm = { payslip_id: ID, expected_version: 1, employer_name: null, employer_nip: null, pay_period: "2026-10",
      payment_date: null, gross_amount: "1.00", net_amount: "1.00", pit_advance: null, social_employee: null, health: null,
      components: [] };
    await api.payslipConfirm(confirm);
    expect(lastCall(fetchMock).url.pathname).toBe("/api/budget/payslips/confirm");
    expect(JSON.parse(lastCall(fetchMock).init.body as string)).toEqual(confirm);
  });

  it("refuses writes while authorization is locked, but still lists", async () => {
    const fetchMock = stub(200, { payslips: [], next_cursor: null });
    const api = await ready();
    api.setAuthorizationLocked(true);
    const calls = fetchMock.mock.calls.length;
    expect(await api.payslipParseText("x")).toEqual({ ok: false, status: 503, error: "budget_server_changed" });
    expect(fetchMock.mock.calls.length).toBe(calls);
    expect((await api.payslipsList()).ok).toBe(true);
  });

  it("surfaces error codes", async () => {
    stub(404, { error: "budget_payslips_disabled" });
    const api = await ready();
    expect(await api.payslipsList()).toEqual({ ok: false, status: 404, error: "budget_payslips_disabled", current: undefined });
  });
});

describe("payslipsApiOf and probePayslips", () => {
  it("needs every route", () => {
    expect(payslipsApi).not.toBeNull();
    expect(payslipsApiOf({})).toBeNull();
  });

  it("classifies the probe", async () => {
    const list = vi.fn();
    list.mockResolvedValueOnce({ ok: true, data: { payslips: [], next_cursor: null } });
    expect(await probePayslips({ payslipsList: list })).toBe("available");
    expect(list).toHaveBeenCalledWith({ limit: 1 });
    list.mockResolvedValueOnce({ ok: false, status: 404, error: "budget_payslips_disabled" });
    expect(await probePayslips({ payslipsList: list })).toBe("disabled");
    list.mockResolvedValueOnce({ ok: false, status: 403, error: "budget_forbidden" });
    expect(await probePayslips({ payslipsList: list })).toBe("forbidden");
    list.mockResolvedValueOnce({ ok: false, status: 0, error: "budget_network" });
    expect(await probePayslips({ payslipsList: list })).toBe("failed");
  });
});
