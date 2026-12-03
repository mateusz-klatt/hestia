// jsdom tests for the standalone bank-consent completion bridge served at /budget/connect/complete.
// The script under test lives outside the React app (hestia/budget/static/complete.js); it is loaded from
// the repository and evaluated against the same static HTML, with fetch replaced by synthetic responses.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";

// The bridge is outside the Vite root, so read it from disk (Node's fs is untyped here: no @types/node).
const fsModule = "node:fs";
const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
  readFileSync: (path: string, encoding: "utf8") => string;
};
const pathModule = "node:path";
const { resolve } = (await import(/* @vite-ignore */ pathModule)) as {
  resolve: (path: string) => string;
};
const vmModule = "node:vm";
const { Script } = (await import(/* @vite-ignore */ vmModule)) as {
  Script: new (source: string, options?: { filename: string }) => {
    runInContext(context: object): unknown;
  };
};
// Vitest runs from ui/. Use the shipped filename so V8 attributes hits to the real bridge.
const html = readFileSync("../hestia/budget/static/complete.html", "utf8");
const bridgePath = resolve("../hestia/budget/static/complete.js");
const bridge = new Script(readFileSync(bridgePath, "utf8"), { filename: bridgePath });

type Reply = { status: number; body?: unknown } | Error;
interface Call { url: string; init: RequestInit }
type Fetch = (url: string, init?: RequestInit) => Promise<Response>;
type BrowserWindow = Window & { Storage: typeof Storage; fetch: Fetch };
interface Browser {
  window: BrowserWindow;
  getInternalVMContext: () => object;
}
const jsdomModule = "jsdom";
const { JSDOM } = (await import(/* @vite-ignore */ jsdomModule)) as {
  JSDOM: new (html: string, options: { url: string; runScripts: "outside-only" }) => Browser;
};
const callbackUrl = "https://hestia.example.test/budget/connect/complete?code=SYNTHETIC-CODE-123&state=SYNTHETIC-STATE-456";

function sentBody(call: Call | undefined): unknown {
  return JSON.parse(typeof call?.init.body === "string" ? call.init.body : "null");
}

let calls: Call[];
let replies: Map<string, Reply[]>;
let mockFetch: Mock<Fetch>;
let browser: Browser | undefined;

function flow(id: string, status = "staged", connection = "bank") {
  return { id, connection_id: connection, intent: "connect", status, error: null, created_at: 1, expires_at: 2,
    candidate_consent_id: null };
}

function reply(operation: string, ...queue: Reply[]) {
  replies.set(operation, queue);
}

async function settle(): Promise<void> {
  for (let round = 0; round < 10; round += 1) await new Promise((done) => setTimeout(done, 0));
}

function prepareBrowser(): Browser {
  browser?.window.close();
  browser = new JSDOM(html, { url: callbackUrl, runScripts: "outside-only" });
  browser.window.fetch = mockFetch;
  return browser;
}

async function load(fixture = prepareBrowser()): Promise<void> {
  // Run the shipped script once in a fresh browser realm with access to the actual fixture URL and storage.
  bridge.runInContext(fixture.getInternalVMContext());
  await settle();
}

function pageDocument(): Document {
  if (browser === undefined) throw new Error("Bridge has not loaded");
  return browser.window.document;
}

function message(): string {
  return pageDocument().getElementById("message")?.textContent ?? "";
}

function buttons(): HTMLButtonElement[] {
  return [...pageDocument().querySelectorAll<HTMLButtonElement>("#flows button")];
}

beforeEach(() => {
  calls = [];
  replies = new Map();
  mockFetch = vi.fn<Fetch>((url, init = {}) => {
    calls.push({ url, init });
    const operation = url.replace("/api/budget/consent/", "");
    const next = replies.get(operation)?.shift();
    if (next === undefined) return Promise.reject(new Error(`unexpected request ${url}`));
    if (next instanceof Error) return Promise.reject(next);
    return Promise.resolve(new Response(JSON.stringify(next.body ?? {}), { status: next.status }));
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  browser?.window.close();
  browser = undefined;
});

describe("static consent completion bridge", () => {
  it("never puts the callback code or state into requests, the document or browser storage", async () => {
    reply("pending", { status: 200, body: { pending: [flow("flow-1")] } });
    reply("complete", { status: 200, body: { ok: true, flow_id: "flow-1", status: "adopted" } });
    const fixture = prepareBrowser();
    const { window } = fixture;
    const browserGlobals = new Script(`({
      href: location.href,
      available: window === globalThis && window.document === document && window.location === location
        && window.history === history && window.fetch === fetch && window.Storage === Storage
        && window.localStorage === localStorage && localStorage instanceof Storage
        && window.sessionStorage === sessionStorage && sessionStorage instanceof Storage,
    })`);
    expect(browserGlobals.runInContext(fixture.getInternalVMContext())).toEqual({ href: callbackUrl, available: true });
    const setItem = vi.spyOn(window.Storage.prototype, "setItem");
    await load(fixture);
    expect(calls.map((call) => call.url)).toEqual(["/api/budget/consent/pending", "/api/budget/consent/complete"]);
    const sent = calls.map(({ url, init }) => [url, init.body ?? null, [...new Headers(init.headers)]]);
    expect(JSON.stringify(sent)).not.toMatch(/SYNTHETIC-(?:CODE|STATE)/);
    expect(window.location.href).toBe(callbackUrl);
    expect(window.document.documentElement.innerHTML).not.toContain("SYNTHETIC");
    expect(setItem).not.toHaveBeenCalled();
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
    expect(window.document.querySelector('meta[name="referrer"]')?.getAttribute("content")).toBe("no-referrer");
    for (const call of calls) {
      expect(call.init).toMatchObject({ credentials: "same-origin", cache: "no-store" });
      expect(new Headers(call.init.headers).has("Authorization")).toBe(false);
    }
  });

  it("completes exactly one ready flow automatically with a single exchange", async () => {
    reply("pending", { status: 200, body: { pending: [flow("flow-1"), flow("flow-2", "expired"), flow("flow-3", "adopted")] } });
    reply("complete", { status: 200, body: { ok: true, flow_id: "flow-1", status: "adopted" } });
    await load();
    expect(calls.map((call) => call.url)).toEqual(["/api/budget/consent/pending", "/api/budget/consent/complete"]);
    expect(sentBody(calls[1])).toEqual({ flow_id: "flow-1" });
    expect(calls[1]?.init.method).toBe("POST");
    expect(message()).toContain("Bank został połączony");
    expect(buttons()).toHaveLength(0);
  });

  it("asks the owner to choose among several ready flows and never auto-picks", async () => {
    reply("pending", { status: 200, body: { pending: [flow("flow-1", "staged", "bank-a"), flow("flow-2", "candidate", "bank-b")] } });
    reply("complete", { status: 202, body: { ok: true, flow_id: "flow-2", status: "in_progress" } },
      { status: 200, body: { ok: true, flow_id: "flow-2", status: "adopted" } });
    await load();
    expect(calls).toHaveLength(1);
    expect(message()).toContain("Wybierz połączenie");
    expect(buttons().map((button) => button.textContent)).toEqual(["Dokończ: bank-a", "Dokończ: bank-b"]);
    buttons()[1]?.click();
    await settle();
    expect(sentBody(calls[1])).toEqual({ flow_id: "flow-2" });
    expect(message()).toContain("Hestia nie wymieni kodu drugi raz");
    expect(buttons().map((button) => button.textContent)).toEqual(["Dokończ weryfikację"]);
    buttons()[0]?.click();
    await settle();
    expect(calls).toHaveLength(3);
    expect(message()).toContain("Bank został połączony");
  });

  it("shows an uncertain exchange honestly and offers no automatic or manual re-exchange", async () => {
    reply("pending", { status: 200, body: { pending: [flow("flow-1", "exchanging")] } });
    reply("complete", { status: 202, body: { ok: true, flow_id: "flow-1", status: "exchange_uncertain" } });
    await load();
    expect(message()).toContain("Hestia nie powtórzy tej operacji");
    expect(buttons()).toHaveLength(0);
    expect(calls).toHaveLength(2);
  });

  it("ignores a double click while a completion is in flight", async () => {
    reply("pending", { status: 200, body: { pending: [flow("flow-1"), flow("flow-2")] } });
    let finish: (value: Response) => void = () => undefined;
    replies.set("complete", []);
    await load();
    mockFetch.mockImplementationOnce((url, init = {}) => {
      calls.push({ url, init });
      return new Promise<Response>((done) => { finish = done; });
    });
    const [first] = buttons();
    first?.click();
    first?.click();
    await settle();
    expect(calls.filter((call) => call.url.endsWith("/complete"))).toHaveLength(1);
    finish(new Response(JSON.stringify({ ok: true, flow_id: "flow-1", status: "adopted" }), { status: 200 }));
    await settle();
    expect(message()).toContain("Bank został połączony");
  });

  function respondOnce(response: () => Promise<Response>): void {
    mockFetch.mockImplementationOnce((url, init = {}) => {
      calls.push({ url, init });
      return response();
    });
  }

  it.each([
    ["a rejected request", () => Promise.reject(new TypeError("Failed to fetch: synthetic network detail"))],
    ["a body that is not JSON", () => Promise.resolve(new Response("<html>not json</html>", { status: 200 }))],
    ["a response without a pending list", () => Promise.resolve(new Response('{"unexpected":true}', { status: 200 }))],
  ])("shows a fixed Polish message for %s instead of raw error text", async (_name, response) => {
    respondOnce(response);
    await load();
    expect(message()).toBe("Nie udało się połączyć z Hestią. Wróć do budżetu i spróbuj ponownie.");
    expect(message()).not.toMatch(/fetch|JSON|undefined|synthetic/i);
    expect(buttons()).toHaveLength(0);
  });

  it.each(["canceled", "expired", "failed", "something-new"])(
    "shows a fixed terminal message and offers no retry for a %s completion", async (status) => {
      reply("pending", { status: 200, body: { pending: [flow("flow-old")] } });
      reply("complete", { status: 202, body: { ok: true, flow_id: "flow-old", status } });
      await load();
      expect(buttons()).toHaveLength(0);
      expect(message()).not.toContain("Zgoda czeka na dokończenie weryfikacji");
      expect(message()).not.toContain(status);
      expect(calls.filter((call) => call.url.endsWith("/complete"))).toHaveLength(1);
    });

  it("keeps a manual retry only for reconciliation_required", async () => {
    reply("pending", { status: 200, body: { pending: [flow("flow-1", "candidate")] } });
    reply("complete", { status: 202, body: { ok: true, flow_id: "flow-1", status: "reconciliation_required" } });
    await load();
    expect(buttons().map((button) => button.textContent)).toEqual(["Dokończ weryfikację"]);
  });

  it("explains no pending flow, a lost session and other failures without exposing details", async () => {
    reply("pending", { status: 200, body: { pending: [] } });
    await load();
    expect(message()).toContain("Brak oczekującego połączenia");
    expect(buttons()).toHaveLength(0);

    reply("pending", { status: 401, body: { ok: false, error: "budget_not_signed_in" } });
    await load();
    expect(message()).toContain("Zaloguj się ponownie");

    reply("pending", { status: 200, body: { pending: [flow("flow-1")] } });
    reply("complete", { status: 409, body: { ok: false, error: "PRIVATE detail must not be shown" } });
    await load();
    expect(message()).toContain("Nie udało się zakończyć połączenia");
    expect(message()).not.toContain("PRIVATE");
  });
});
