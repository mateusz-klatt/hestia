import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mountMcpConsent, takeMcpRequest } from "./mcp-consent";
import { q } from "./test-dom";

const consentUrl = "/oauth/authorize";
const consentApi = "/api/mcp-oauth/consent";
const requestId = "fixture-request-1";
const member = "fixture-member";
const consentView = {
  client_name: "<img src=invalid> Synthetic assistant",
  redirect_host: "assistant.example.test",
  expires_at: 4_000_000_000,
  scopes: [
    { scope: "hestia.budget.read", description: "Budget read" },
    { scope: "hestia.home.read", description: "Home read" },
    { scope: "hestia.receipts.read", description: "Receipt read" },
    { scope: "hestia.receipts.write", description: "Receipt write" },
    { scope: "hestia.devices.read", description: "Devices read" },
    { scope: "hestia.devices.write", description: "Devices write" },
    { scope: "hestia.automations.read", description: "Automations read" },
    { scope: "hestia.automations.write", description: "Automations write" },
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

function sessionResponse(user = member): Response {
  return Response.json({ user, role: "viewer" });
}

function signInAgainResponse(): Response {
  return Response.json({ ok: false, error: "mcp_sign_in_again" }, { status: 403 });
}

function submitLogin(user = member): void {
  q<HTMLInputElement>(login, "#login-user").value = user;
  q<HTMLInputElement>(login, "#login-pass").value = "fixture-password";
  q<HTMLFormElement>(login, "form").requestSubmit();
}

describe("MCP consent", () => {
  it.each(["Approve", "Deny"])("clears the fragment and sends the %s decision only once", async (label) => {
    const decision = label.toLowerCase();
    const target = `https://assistant.example.test/callback?${decision === "approve" ? "code=synthetic-code" : "error=access_denied"}`;
    const navigate = vi.fn();
    const fetch = vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      expect(location.hash).toBe("");
      expect(url.search).toBe("");
      if (url.pathname === "/api/whoami") return Promise.resolve(sessionResponse());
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
    expect(page.textContent).toContain("Read your receipts and invoices");
    expect(page.textContent).toContain("Write to Hestia: add receipts");
    expect(page.textContent).toContain("Read the state of your home’s devices");
    expect(page.textContent).toContain("Write to Hestia: control the devices");
    expect(page.textContent).toContain("Read your home automations");
    expect(page.textContent).toContain("Write to Hestia: change your home automations");
    expect(page.textContent).toContain("Stay connected");
    expect(page.textContent).toContain(`Signed in as \u2068${member}\u2069`);
    action(label)?.click();
    action(label === "Approve" ? "Deny" : "Approve")?.click();
    await vi.waitFor(() => { expect(navigate).toHaveBeenCalledExactlyOnceWith(target); });
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it("uses the normal login form and resumes with the in-memory request", async () => {
    const fetch = vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      expect(location.hash).toBe("");
      if (url.pathname === "/api/login") {
        expect(init?.method).toBe("POST");
        expect(init?.body).toBe(JSON.stringify({ user: "fixture-member", password: "fixture-password" }));
        return Promise.resolve(Response.json({ ok: true }));
      }
      if (url.pathname === "/api/whoami") return Promise.resolve(sessionResponse());
      expect(url.pathname).toBe(consentApi);
      expect(new Headers(init?.headers).get("X-Hestia-MCP-Request")).toBe(requestId);
      return Promise.resolve(fetch.mock.calls.length === 1 ? new Response(null, { status: 401 }) : Response.json(consentView));
    });
    vi.stubGlobal("fetch", fetch);

    mountMcpConsent(page, login, takeMcpRequest());
    await vi.waitFor(() => { expect(login.hidden).toBe(false); });
    expect(page.hidden).toBe(true);
    submitLogin();
    await vi.waitFor(() => { expect(action("Approve")).toBeDefined(); });
    expect(page.hidden).toBe(false);
    expect(login.hidden).toBe(true);
    expect(login.children.length).toBe(0);
    expect(fetch).toHaveBeenCalledTimes(4);
  });

  it("signs in again after a consent load is refused and reloads the same request", async () => {
    const fetch = vi.fn<(url: URL, init?: RequestInit) => Promise<Response>>()
      .mockResolvedValueOnce(signInAgainResponse())
      .mockResolvedValueOnce(new Response(null, { status: 200 }))
      .mockResolvedValueOnce(Response.json({ ok: true }))
      .mockResolvedValueOnce(Response.json(consentView))
      .mockResolvedValueOnce(sessionResponse());
    vi.stubGlobal("fetch", fetch);

    mountMcpConsent(page, login, takeMcpRequest());
    await vi.waitFor(() => {
      expect(page.textContent).toContain("For your security, sign in again to connect an AI app.");
    });
    expect(action("Refresh")).toBeUndefined();
    expect(login.hidden).toBe(true);
    const signInAgain = action("Sign in again");
    signInAgain?.click();
    expect(signInAgain?.disabled).toBe(true);
    await vi.waitFor(() => { expect(login.hidden).toBe(false); });
    expect(page.hidden).toBe(true);
    submitLogin();
    await vi.waitFor(() => { expect(action("Approve")?.disabled).toBe(false); });
    expect(login.hidden).toBe(true);
    expect(page.hidden).toBe(false);
    expect(location.hash).toBe("");
    expect(fetch.mock.calls.map(([url, init]) => [url.pathname, init?.method ?? "GET"])).toEqual([
      [consentApi, "GET"],
      ["/api/logout", "POST"],
      ["/api/login", "POST"],
      [consentApi, "GET"],
      ["/api/whoami", "GET"],
    ]);
    expect(new Headers(fetch.mock.calls[0]?.[1]?.headers).get("X-Hestia-MCP-Request")).toBe(requestId);
    expect(new Headers(fetch.mock.calls[3]?.[1]?.headers).get("X-Hestia-MCP-Request")).toBe(requestId);
  });

  it.each(["Approve", "Deny"])("offers sign-in again when %s is refused", async (label) => {
    const fetch = vi.fn<(url: URL, init?: RequestInit) => Promise<Response>>()
      .mockResolvedValueOnce(Response.json(consentView))
      .mockResolvedValueOnce(sessionResponse())
      .mockResolvedValueOnce(signInAgainResponse());
    vi.stubGlobal("fetch", fetch);
    const navigate = vi.fn();

    mountMcpConsent(page, login, takeMcpRequest(), navigate);
    await vi.waitFor(() => { expect(action(label)).toBeDefined(); });
    action(label)?.click();
    await vi.waitFor(() => { expect(action("Sign in again")?.disabled).toBe(false); });
    expect(page.textContent).toContain("For your security, sign in again to connect an AI app.");
    expect(page.textContent).not.toContain(consentView.client_name);
    expect(page.querySelectorAll("button")).toHaveLength(1);
    expect(fetch.mock.calls[2]?.[0].pathname).toBe(`${consentApi}/${label.toLowerCase()}`);
    expect(fetch.mock.calls[2]?.[1]?.method).toBe("POST");
    expect(login.hidden).toBe(true);
    expect(navigate).not.toHaveBeenCalled();
  });

  it("sends anybody but the owner of a private client to the sign-in", async () => {
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(Response.json({ ok: false, error: "mcp_client_owner_only" }, { status: 403 }))
      .mockResolvedValueOnce(Response.json({ ok: true })));

    mountMcpConsent(page, login, takeMcpRequest());
    await vi.waitFor(() => { expect(page.textContent).toContain("Only the person who created this client can approve it."); });
    action("Sign in again")?.click();
    await vi.waitFor(() => { expect(login.hidden).toBe(false); });
  });

  it("re-enables sign-in again when logout fails", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(signInAgainResponse())
      .mockResolvedValueOnce(new Response(null, { status: 503 }));
    vi.stubGlobal("fetch", fetch);

    mountMcpConsent(page, login, takeMcpRequest());
    await vi.waitFor(() => { expect(action("Sign in again")).toBeDefined(); });
    action("Sign in again")?.click();
    await vi.waitFor(() => { expect(page.textContent).toContain("Could not log out"); });
    expect(action("Sign in again")?.disabled).toBe(false);
    expect(action("Refresh")).toBeUndefined();
    expect(login.hidden).toBe(true);
    expect(page.hidden).toBe(false);
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("signs out and shows the same request for the newly signed-in account", async () => {
    const otherMember = "fixture-other";
    let signedInUser = member;
    let logoutAttempts = 0;
    const fetch = vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      expect(location.hash).toBe("");
      switch (url.pathname) {
        case consentApi:
          expect(new Headers(init?.headers).get("X-Hestia-MCP-Request")).toBe(requestId);
          return Promise.resolve(Response.json(consentView));
        case "/api/whoami":
          return Promise.resolve(sessionResponse(signedInUser));
        case "/api/logout":
          expect(init?.method).toBe("POST");
          logoutAttempts++;
          return Promise.resolve(new Response(null, { status: logoutAttempts === 1 ? 503 : 200 }));
        default:
          expect(url.pathname).toBe("/api/login");
          expect(init?.body).toBe(JSON.stringify({ user: otherMember, password: "fixture-password" }));
          signedInUser = otherMember;
          return Promise.resolve(Response.json({ ok: true }));
      }
    });
    vi.stubGlobal("fetch", fetch);

    mountMcpConsent(page, login, takeMcpRequest());
    await vi.waitFor(() => { expect(page.textContent).toContain(`Signed in as \u2068${member}\u2069`); });
    const signOut = action("Not you? Sign out");
    expect(signOut).toBeDefined();
    signOut?.click();
    expect(action("Approve")?.disabled).toBe(true);
    await vi.waitFor(() => { expect(page.textContent).toContain("Could not log out"); });
    expect(login.hidden).toBe(true);
    expect(signOut?.disabled).toBe(false);
    signOut?.click();
    await vi.waitFor(() => { expect(login.hidden).toBe(false); });
    expect(page.hidden).toBe(true);
    submitLogin(otherMember);
    await vi.waitFor(() => { expect(page.textContent).toContain(`Signed in as \u2068${otherMember}\u2069`); });
    expect(action("Approve")?.disabled).toBe(false);
    expect(login.hidden).toBe(true);
    expect(fetch).toHaveBeenCalledTimes(7);
  });

  it.each(["", "#request=one&request=two"])("offers restart guidance without fetching for fragment %s", (hash) => {
    history.replaceState(null, "", `${consentUrl}${hash}`);
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    mountMcpConsent(page, login, takeMcpRequest());
    expect(location.hash).toBe("");
    expect(page.textContent).toContain("Start the connection again from your AI app.");
    expect(fetch).not.toHaveBeenCalled();
  });

  it("allows retry after a load error and handles expiry while deciding", async () => {
    const fetch = vi.fn()
      .mockRejectedValueOnce(new TypeError("fixture offline"))
      .mockResolvedValueOnce(Response.json(consentView))
      .mockResolvedValueOnce(sessionResponse())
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

  it.each([
    ["bücher.example.test", "xn--bcher-kva.example.test"],
    ["2001:db8::1", "[2001:db8::1]"],
  ])("displays %s using the browser's canonical hostname", async (host, expected) => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(Response.json({ ...consentView, redirect_host: host }))
      .mockResolvedValueOnce(sessionResponse());
    vi.stubGlobal("fetch", fetch);

    mountMcpConsent(page, login, takeMcpRequest());
    await vi.waitFor(() => { expect(page.textContent).toContain(`\u2068${expected}\u2069`); });
    expect(page.textContent).not.toContain(`\u2068${host}\u2069`);
  });

  it("refuses a non-HTTPS decision redirect and leaves both decisions disabled", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(Response.json(consentView))
      .mockResolvedValueOnce(sessionResponse())
      .mockResolvedValueOnce(Response.json({ redirect_to: "http://assistant.example.test/callback" }));
    vi.stubGlobal("fetch", fetch);
    const navigate = vi.fn();

    mountMcpConsent(page, login, takeMcpRequest(), navigate);
    await vi.waitFor(() => { expect(action("Approve")).toBeDefined(); });
    action("Approve")?.click();
    await vi.waitFor(() => { expect(page.textContent).toContain("Something went wrong"); });
    expect(action("Approve")?.disabled).toBe(true);
    expect(action("Deny")?.disabled).toBe(true);
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each(["Approve", "Deny"])("returns to login after a 401 during %s and requests a fresh decision", async (label) => {
    const fetch = vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      if (url.pathname === "/api/login") return Promise.resolve(Response.json({ ok: true }));
      if (url.pathname === "/api/whoami") return Promise.resolve(sessionResponse());
      if (url.pathname === consentApi) {
        expect(new Headers(init?.headers).get("X-Hestia-MCP-Request")).toBe(requestId);
        return Promise.resolve(Response.json(consentView));
      }
      expect(url.pathname).toBe(`${consentApi}/${label.toLowerCase()}`);
      return Promise.resolve(new Response(null, { status: 401 }));
    });
    vi.stubGlobal("fetch", fetch);
    const navigate = vi.fn();

    mountMcpConsent(page, login, takeMcpRequest(), navigate);
    await vi.waitFor(() => { expect(action(label)).toBeDefined(); });
    action(label)?.click();
    await vi.waitFor(() => { expect(login.hidden).toBe(false); });
    expect(page.hidden).toBe(true);
    submitLogin();
    await vi.waitFor(() => { expect(action(label)?.disabled).toBe(false); });
    expect(fetch).toHaveBeenCalledTimes(6);
    expect(page.hidden).toBe(false);
    expect(location.hash).toBe("");
    expect(navigate).not.toHaveBeenCalled();
  });
});
