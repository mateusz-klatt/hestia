import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mountMcpConsent, takeMcpRequest } from "./mcp-consent";
import { q } from "./test-dom";

const consentUrl = "/oauth/authorize";
const consentApi = "/api/mcp-oauth/consent";
const requestId = "fixture-request-1";
const consentView = {
  client_name: "<img src=invalid> Synthetic assistant",
  redirect_host: "assistant.example.test",
  expires_at: 4_000_000_000,
  scopes: [
    { scope: "hestia.budget.read", description: "Budget read" },
    { scope: "hestia.home.read", description: "Home read" },
    { scope: "offline_access", description: "Keep access" },
  ],
};

let page: HTMLElement;
let login: HTMLElement;

beforeEach(() => {
  history.replaceState(null, "", `${consentUrl}#request=${requestId}`);
  const base = document.createElement("base");
  base.href = "../";
  document.head.append(base);
  page = document.createElement("main");
  login = document.createElement("div");
  login.hidden = true;
  document.body.replaceChildren(page, login);
});

afterEach(() => {
  document.body.replaceChildren();
  document.querySelector("base")?.remove();
  history.replaceState(null, "", "/");
  vi.unstubAllGlobals();
});

function action(label: string): HTMLButtonElement | undefined {
  return [...page.querySelectorAll("button")].find((item) => item.textContent === label);
}

describe("MCP consent", () => {
  it.each(["Approve", "Deny"])("clears the fragment and sends the %s decision only once", async (label) => {
    const decision = label.toLowerCase();
    const target = `https://assistant.example.test/callback?${decision === "approve" ? "code=synthetic-code" : "error=access_denied"}`;
    const navigate = vi.fn();
    const fetch = vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      expect(location.hash).toBe("");
      expect(url.search).toBe("");
      if (url.pathname === consentApi) {
        expect(new Headers(init?.headers).get("X-Hestia-MCP-Request")).toBe(requestId);
        return Promise.resolve(Response.json(consentView));
      }
      expect(url.pathname).toBe(`${consentApi}/${decision}`);
      expect(init?.method).toBe("POST");
      expect(new Headers(init?.headers).get("Content-Type")).toBe("application/json");
      expect(init?.body).toBe(JSON.stringify({ request: requestId }));
      return Promise.resolve(Response.json({ redirect_to: target }));
    });
    vi.stubGlobal("fetch", fetch);

    mountMcpConsent(page, login, takeMcpRequest(), navigate);
    expect(location.pathname).toBe(consentUrl);
    expect(location.hash).toBe("");
    await vi.waitFor(() => { expect(page.textContent).toContain(consentView.client_name); });
    expect(page.querySelector("img")).toBeNull();
    expect(page.textContent).toContain("assistant.example.test");
    expect(page.textContent).toContain("Read your budget");
    expect(page.textContent).toContain("household presence");
    expect(page.textContent).toContain("Stay connected");
    action(label)?.click();
    action(label === "Approve" ? "Deny" : "Approve")?.click();
    await vi.waitFor(() => { expect(navigate).toHaveBeenCalledExactlyOnceWith(target); });
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("uses the normal login form and resumes with the in-memory request", async () => {
    const fetch = vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      expect(location.hash).toBe("");
      if (url.pathname === "/api/login") {
        expect(init?.method).toBe("POST");
        expect(init?.body).toBe(JSON.stringify({ user: "fixture-member", password: "fixture-password" }));
        return Promise.resolve(Response.json({ ok: true }));
      }
      expect(url.pathname).toBe(consentApi);
      expect(new Headers(init?.headers).get("X-Hestia-MCP-Request")).toBe(requestId);
      return Promise.resolve(fetch.mock.calls.length === 1 ? new Response(null, { status: 401 }) : Response.json(consentView));
    });
    vi.stubGlobal("fetch", fetch);

    mountMcpConsent(page, login, takeMcpRequest());
    await vi.waitFor(() => { expect(login.hidden).toBe(false); });
    expect(page.hidden).toBe(true);
    q<HTMLInputElement>(login, "#login-user").value = "fixture-member";
    q<HTMLInputElement>(login, "#login-pass").value = "fixture-password";
    login.querySelector("form")?.requestSubmit();
    await vi.waitFor(() => { expect(action("Approve")).toBeDefined(); });
    expect(page.hidden).toBe(false);
    expect(login.hidden).toBe(true);
    expect(login.children.length).toBe(0);
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it.each(["", "#request=one&request=two"])("shows the expired message without fetching for fragment %s", (hash) => {
    history.replaceState(null, "", `${consentUrl}${hash}`);
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    mountMcpConsent(page, login, takeMcpRequest());
    expect(location.hash).toBe("");
    expect(page.textContent).toContain("unknown or has expired");
    expect(fetch).not.toHaveBeenCalled();
  });

  it("allows retry after a load error and handles expiry while deciding", async () => {
    const fetch = vi.fn()
      .mockRejectedValueOnce(new TypeError("fixture offline"))
      .mockResolvedValueOnce(Response.json(consentView))
      .mockResolvedValueOnce(Response.json({ error: "mcp_request_not_found" }, { status: 404 }));
    vi.stubGlobal("fetch", fetch);
    const navigate = vi.fn();

    mountMcpConsent(page, login, takeMcpRequest(), navigate);
    await vi.waitFor(() => { expect(page.textContent).toContain("Something went wrong"); });
    action("Refresh")?.click();
    await vi.waitFor(() => { expect(action("Approve")).toBeDefined(); });
    action("Approve")?.click();
    await vi.waitFor(() => { expect(page.textContent).toContain("unknown or has expired"); });
    expect(action("Deny")).toBeUndefined();
    expect(navigate).not.toHaveBeenCalled();
  });
});
