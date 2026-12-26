import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { McpClient, McpGrant } from "./api/mcp";
import { t } from "./i18n";
import { mountConnectedAiApps, mountMcpPanel } from "./mcp-admin";
import { mcpScopeDescription } from "./mcp-consent";
import { nth, q } from "./test-dom";

const endpoint = "/api/mcp-oauth/";
const redirect = "https://assistant.example.test/callback";
const fixtureClient: McpClient = {
  client_id: "fixture-client",
  name: "Synthetic AI app",
  auth_method: "client_secret_basic",
  redirect_uris: [redirect],
  scopes: ["hestia.budget.read", "offline_access"],
  created_by: "fixture-admin",
  created_at: 1,
  revoked_at: null,
};
const revokedClient: McpClient = {
  ...fixtureClient,
  client_id: "fixture-revoked-client",
  name: "Former synthetic app",
  revoked_at: 2,
};
const fixtureGrant: McpGrant = {
  id: "fixture-grant",
  client_id: fixtureClient.client_id,
  client_name: fixtureClient.name,
  username: "fixture-member",
  scopes: fixtureClient.scopes,
  created_at: 1,
  last_used_at: null,
};

let root: HTMLElement;
beforeEach(() => {
  root = document.createElement("section");
  document.body.replaceChildren(root);
});

afterEach(() => {
  document.body.replaceChildren();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function actions(label: string, scope = root): HTMLButtonElement[] {
  return [...scope.querySelectorAll("button")].filter((item) => item.textContent === label);
}

function expectMutation(init: RequestInit | undefined): void {
  expect(init?.method).toBe("POST");
  expect(new Headers(init?.headers).get("Content-Type")).toBe("application/json");
}

function stubClients(clients: McpClient[]): void {
  vi.stubGlobal("fetch", vi.fn((url: URL) => Promise.resolve(Response.json(
    url.pathname === endpoint + "grants" ? { grants: [] } : { clients },
  ))));
}

describe("MCP administration", () => {
  it.each([
    { option: "allow_receipts", index: 0, label: "add receipts as drafts" },
    { option: "allow_automations", index: 1, label: "change home automations" },
    { option: "allow_devices", index: 2, label: "control the devices" },
  ])("asks for $option only when its box is checked", async ({ option, index, label }) => {
    const bodies: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      if (init?.method === "POST") {
        expect(new Headers(init.headers).get("X-Hestia-Contract-Version")).toBe("0.134.0");
        bodies.push(JSON.parse(init.body as string));
        return Promise.resolve(Response.json({ client: fixtureClient, client_secret: "fixture-secret" }));
      }
      return Promise.resolve(Response.json(url.pathname === endpoint + "grants" ? { grants: [] } : { clients: [] }));
    }));
    mountMcpPanel(root, { admin: true });
    const form = q<HTMLFormElement>(root, "form");
    const box = nth<HTMLInputElement>(form, "input[type=checkbox]", index);
    expect(box.closest("label")?.textContent).toContain(label);
    expect(form.querySelectorAll("input:checked")).toHaveLength(0);
    q<HTMLInputElement>(form, "input").value = fixtureClient.name;
    box.checked = true;
    form.requestSubmit();
    await vi.waitFor(() => { expect(root.textContent).toContain("fixture-secret"); });
    expect(bodies).toEqual([{
      name: fixtureClient.name, preset: "claude", auth_method: "client_secret_post", [option]: true,
    }]);
    expect(box.checked).toBe(false);
  });

  it("keeps devices separated from receipts by default and allows explicit combined opt-in with a warning", async () => {
    const bodies: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      if (init?.method === "POST") {
        expect(new Headers(init.headers).get("X-Hestia-Contract-Version")).toBe("0.134.0");
        bodies.push(JSON.parse(init.body as string));
        return Promise.resolve(Response.json({ client: fixtureClient, client_secret: "fixture-secret" }));
      }
      return Promise.resolve(Response.json(url.pathname === endpoint + "grants" ? { grants: [] } : { clients: [] }));
    }));
    mountMcpPanel(root, { admin: true });
    const form = q<HTMLFormElement>(root, "form");
    const receipts = nth<HTMLInputElement>(form, "input[type=checkbox]", 0);
    const automations = nth<HTMLInputElement>(form, "input[type=checkbox]", 1);
    const devices = nth<HTMLInputElement>(form, "input[type=checkbox]", 2);
    const combined = nth<HTMLInputElement>(form, "input[type=checkbox]", 3);
    const combinedLabel = combined.closest("label");
    expect(combinedLabel).not.toBeNull();
    expect(combinedLabel?.hidden).toBe(true);
    expect(combined.disabled).toBe(true);
    expect(combinedLabel?.textContent).toContain("Risk: text in a bank transfer or receipt");

    const fsModule = "node:fs";
    const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
      readFileSync: (path: string, encoding: "utf8") => string;
    };
    const css = readFileSync("src/style.css", "utf8");
    expect(css).toContain(".mcp-fields label:not([hidden]) {");
    expect(css).not.toMatch(/\.mcp-fields label\s*\{/);
    const styleEl = document.createElement("style");
    styleEl.textContent = `[hidden] { display: none; }\n${css.slice(css.indexOf(".mcp-fields:not([hidden])"))}`;
    document.head.append(styleEl);
    try {
      expect(combinedLabel ? getComputedStyle(combinedLabel).display : "").toBe("none");

      receipts.checked = true;
      devices.checked = true;
      devices.dispatchEvent(new Event("change"));
      expect(combinedLabel?.hidden).toBe(false);
      expect(combinedLabel ? getComputedStyle(combinedLabel).display : "").toBe("grid");
      expect(combined.disabled).toBe(false);
      expect(combined.checked).toBe(false);
      expect(receipts.disabled).toBe(true);
      expect(receipts.checked).toBe(false);

      combined.checked = true;
      combined.dispatchEvent(new Event("change"));
      expect(receipts.disabled).toBe(false);
      receipts.checked = true;
      automations.checked = true;
      q<HTMLInputElement>(form, "input").value = fixtureClient.name;
      form.requestSubmit();
      await vi.waitFor(() => { expect(root.textContent).toContain("fixture-secret"); });
      expect(bodies).toEqual([{
        name: fixtureClient.name, preset: "claude", auth_method: "client_secret_post",
        allow_receipts: true, allow_automations: true, allow_devices: true, allow_devices_with_budget: true,
      }]);
      expect(combinedLabel?.hidden).toBe(true);
      expect(combinedLabel ? getComputedStyle(combinedLabel).display : "").toBe("none");
      expect(combined.checked).toBe(false);
      expect(receipts.disabled).toBe(false);
    } finally {
      styleEl.remove();
    }
  });

  it.each([
    { preset: "claude", method: "client_secret_post" },
    { preset: "chatgpt", method: "client_secret_basic" },
    { preset: "custom", method: "client_secret_post" },
  ])("creates a $preset client and shows the secret only in the dismissible panel", async ({ preset, method }) => {
    const secret = "fixture-one-time-secret";
    const clients: McpClient[] = [];
    const fetch = vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      if (url.pathname === endpoint + "grants") return Promise.resolve(Response.json({ grants: [] }));
      expect(url.pathname).toBe(endpoint + "clients");
      if (init?.method !== "POST") return Promise.resolve(Response.json({ clients }));
      expectMutation(init);
      expect(init.body).toBe(JSON.stringify({
        name: fixtureClient.name, preset, auth_method: method,
        ...(preset === "custom" ? { redirect_uris: [redirect] } : {}),
      }));
      clients.push(fixtureClient);
      return Promise.resolve(Response.json({ client: fixtureClient, client_secret: secret }));
    });
    vi.stubGlobal("fetch", fetch);
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });

    const { refresh } = mountMcpPanel(root, { admin: true });
    await refresh();
    expect(root.textContent).toContain("AI connectors");
    expect(root.textContent).toContain("No clients registered");
    expect(root.textContent).not.toContain(secret);
    const form = q<HTMLFormElement>(root, "form");
    q<HTMLInputElement>(form, "input").value = fixtureClient.name;
    const presetSelect = q<HTMLSelectElement>(form, "select");
    presetSelect.value = preset;
    presetSelect.dispatchEvent(new Event("change"));
    const uri = q<HTMLInputElement>(form, "input[type=url]");
    expect(uri.disabled).toBe(preset !== "custom");
    if (preset === "custom") {
      uri.value = redirect;
      nth<HTMLSelectElement>(form, "select", 1).value = method;
    }
    form.requestSubmit();
    await vi.waitFor(() => { expect(root.textContent).toContain(secret); });
    expect(root.textContent).toContain("won’t be shown again");
    expect(root.querySelector("fieldset")?.disabled).toBe(true);
    actions("Copy secret")[0]?.click();
    await vi.waitFor(() => { expect(writeText).toHaveBeenCalledExactlyOnceWith(secret); });
    actions("Done")[0]?.click();
    await vi.waitFor(() => { expect(root.textContent).toContain(fixtureClient.name); });
    expect(root.textContent).toContain(fixtureClient.client_id);
    expect(root.textContent).not.toContain(secret);
    expect(root.querySelector("fieldset")?.disabled).toBe(false);
  });

  it.each([
    { status: 400, message: "valid HTTPS redirect URI" },
    { status: 500, message: "Something went wrong" },
  ])("reports a $status create failure and re-enables the form", async ({ status, message }) => {
    const fetch = vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      if (init?.method === "POST") {
        return Promise.resolve(Response.json({ ok: false, error: "fixture_failure" }, { status }));
      }
      return Promise.resolve(Response.json(url.pathname === endpoint + "grants" ? { grants: [] } : { clients: [] }));
    });
    vi.stubGlobal("fetch", fetch);
    mountMcpPanel(root, { admin: true });
    const form = q<HTMLFormElement>(root, "form");
    q<HTMLInputElement>(form, "input").value = fixtureClient.name;
    form.requestSubmit();

    await vi.waitFor(() => { expect(q<HTMLElement>(form, "[role=status]").textContent).toContain(message); });
    expect(q<HTMLFieldSetElement>(form, "fieldset").disabled).toBe(false);
    expect(q<HTMLInputElement>(form, "input").value).toBe(fixtureClient.name);
    expect(root.querySelector(".mcp-secret")?.childElementCount ?? 0).toBe(0);
  });

  it("reports clipboard failure and clears the secret on pagehide", async () => {
    const secret = "fixture-one-time-secret";
    const fetch = vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      if (init?.method === "POST") {
        return Promise.resolve(Response.json({ client: fixtureClient, client_secret: secret }));
      }
      return Promise.resolve(Response.json(url.pathname === endpoint + "grants" ? { grants: [] } : { clients: [] }));
    });
    vi.stubGlobal("fetch", fetch);
    const writeText = vi.fn().mockRejectedValue(new Error("fixture clipboard blocked"));
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    mountMcpPanel(root, { admin: true });
    const form = q<HTMLFormElement>(root, "form");
    q<HTMLInputElement>(form, "input").value = fixtureClient.name;
    form.requestSubmit();
    const panel = q<HTMLElement>(root, ".mcp-secret");

    await vi.waitFor(() => { expect(panel.textContent).toContain(secret); });
    actions("Copy secret", panel)[0]?.click();
    await vi.waitFor(() => { expect(panel.textContent).toContain("Select and copy it manually"); });
    expect(writeText).toHaveBeenCalledExactlyOnceWith(secret);
    expect(panel.textContent).toContain(secret);

    window.dispatchEvent(new Event("pagehide"));
    expect(panel.childElementCount).toBe(0);
    expect(root.textContent).not.toContain(secret);
    expect(q<HTMLFieldSetElement>(form, "fieldset").disabled).toBe(false);
  });

  it("hides revoked clients by default and shows their count", async () => {
    stubClients([fixtureClient, revokedClient]);
    const { refresh } = mountMcpPanel(root, { admin: true });
    await refresh();

    expect(root.textContent).toContain(fixtureClient.name);
    expect(root.textContent).not.toContain(revokedClient.name);
    expect(actions("Show revoked (1)")).toHaveLength(1);
  });

  it("shows that no clients are registered when the client list is empty", async () => {
    stubClients([]);
    await mountMcpPanel(root, { admin: true }).refresh();

    expect(root.textContent).toContain("No clients registered.");
    expect(root.textContent).not.toContain("No active clients.");
    expect(root.querySelector(".mcp-revoked-toggle")).toBeNull();
  });

  it("shows that no clients are active while all revoked clients are hidden", async () => {
    stubClients([revokedClient]);
    await mountMcpPanel(root, { admin: true }).refresh();

    const toggle = q<HTMLButtonElement>(root, ".mcp-revoked-toggle");
    expect(toggle.textContent).toBe("Show revoked (1)");
    expect(root.textContent).toContain("No active clients.");
    expect(root.textContent).not.toContain("No clients registered.");

    toggle.click();
    expect(root.textContent).toContain(revokedClient.name);
    expect(root.textContent).not.toContain("No active clients.");
  });

  it("shows and hides revoked clients and updates aria-expanded", async () => {
    stubClients([fixtureClient, revokedClient]);
    const { refresh } = mountMcpPanel(root, { admin: true });
    await refresh();

    const toggle = q<HTMLButtonElement>(root, "button[aria-expanded]");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    toggle.click();
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(toggle.textContent).toBe("Hide revoked");
    const revokedRow = nth<HTMLElement>(root, ".mcp-list > li", 1);
    expect(revokedRow.textContent).toContain(revokedClient.name);
    expect(revokedRow.textContent).toContain("Revoked");
    expect(revokedRow.querySelector("button")).toBeNull();
    expect(revokedRow.closest("[aria-live]")?.getAttribute("aria-live")).toBe("polite");

    toggle.click();
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.textContent).toBe("Show revoked (1)");
    expect(root.textContent).not.toContain(revokedClient.name);
  });

  it("keeps revoked clients visible across refreshes and hides them on a new mount", async () => {
    stubClients([revokedClient]);
    const { refresh } = mountMcpPanel(root, { admin: true });
    await refresh();

    q<HTMLButtonElement>(root, "button[aria-expanded]").click();
    await refresh();
    expect(root.textContent).toContain(revokedClient.name);
    expect(q<HTMLButtonElement>(root, "button[aria-expanded]").getAttribute("aria-expanded")).toBe("true");

    await mountMcpPanel(root, { admin: true }).refresh();
    expect(root.textContent).not.toContain(revokedClient.name);
    expect(actions("Show revoked (1)")).toHaveLength(1);
  });

  it("omits the toggle when all clients are active", async () => {
    stubClients([fixtureClient]);
    const { refresh } = mountMcpPanel(root, { admin: true });
    await refresh();

    expect(root.textContent).toContain(fixtureClient.name);
    expect(root.querySelector("button[aria-expanded]")).toBeNull();
  });

  it("confirms client revocation, hides the row, and refreshes the count and connected apps", async () => {
    let revoked = false;
    const fetch = vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      switch (url.pathname) {
        case endpoint + "clients":
          return Promise.resolve(Response.json({
            clients: [{ ...fixtureClient, revoked_at: revoked ? 3 : null }, revokedClient],
          }));
        case endpoint + "grants":
          return Promise.resolve(Response.json({ grants: revoked ? [] : [fixtureGrant] }));
        default:
          expect(url.pathname).toBe(endpoint + "clients/revoke");
          expectMutation(init);
          expect(init?.body).toBe(JSON.stringify({ client_id: fixtureClient.client_id }));
          revoked = true;
          return Promise.resolve(Response.json({ ok: true }));
      }
    });
    vi.stubGlobal("fetch", fetch);
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    const { refresh } = mountMcpPanel(root, { admin: true });

    await refresh();
    expect(root.textContent).toContain(fixtureGrant.username);
    expect(actions("Revoke")).toHaveLength(2);
    expect(actions("Show revoked (1)")).toHaveLength(1);
    actions("Revoke")[0]?.click();
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining(fixtureClient.name));
    expect(fetch).toHaveBeenCalledTimes(2);
    actions("Revoke")[0]?.click();
    await vi.waitFor(() => { expect(actions("Show revoked (2)")).toHaveLength(1); });
    expect(root.textContent).not.toContain(fixtureClient.name);
    expect(root.textContent).toContain("No active clients.");
    expect(root.textContent).toContain("No active connections");
    expect(actions("Revoke")).toHaveLength(0);
  });

  it("lists and revokes only the signed-in member's own connections", async () => {
    let revoked = false;
    const otherGrant = { ...fixtureGrant, id: "fixture-grant-other", client_name: "Another synthetic app", username: "fixture-other" };
    const fetch = vi.fn((url: URL, init?: RequestInit): Promise<Response> => {
      if (url.pathname === endpoint + "grants") {
        return Promise.resolve(Response.json({ grants: revoked ? [otherGrant] : [fixtureGrant, otherGrant] }));
      }
      expect(url.pathname).toBe(endpoint + "grants/revoke");
      expectMutation(init);
      expect(init?.body).toBe(JSON.stringify({ grant_id: fixtureGrant.id }));
      revoked = true;
      return Promise.resolve(Response.json({ ok: true }));
    });
    vi.stubGlobal("fetch", fetch);
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const dialog = document.createElement("dialog");
    dialog.showModal = () => { dialog.open = true; };
    root.append(dialog);
    const apps = mountConnectedAiApps(dialog, fixtureGrant.username);

    expect(await apps.available).toBe(true);
    apps.open();
    expect(dialog.open).toBe(true);
    await vi.waitFor(() => { expect(fetch).toHaveBeenCalledTimes(2); });
    expect(dialog.textContent).toContain("Connected AI apps");
    expect(dialog.textContent).toContain(fixtureGrant.client_name);
    expect(dialog.textContent).not.toContain(otherGrant.client_name);
    expect(dialog.querySelector("form")).toBeNull();
    actions("Revoke", dialog)[0]?.click();
    await vi.waitFor(() => { expect(dialog.textContent).toContain("No active connections"); });
  });

  describe("for a member who may connect their own assistant", () => {
    const own: McpClient = { ...fixtureClient, owner: fixtureGrant.username };
    const dialog = (): HTMLDialogElement => {
      const element = document.createElement("dialog");
      element.close = () => { element.open = false; element.dispatchEvent(new Event("close")); };
      root.append(element);
      return element;
    };
    const mount = async (receipts: boolean, create: () => Response): Promise<{ apps: HTMLDialogElement; bodies: unknown[] }> => {
      const bodies: unknown[] = [];
      vi.stubGlobal("fetch", vi.fn((url: URL, init?: RequestInit) => {
        if (init?.method === "POST") {
          bodies.push(JSON.parse(init.body as string));
          return Promise.resolve(create());
        }
        if (url.pathname === endpoint + "grants") return Promise.resolve(Response.json({ grants: [fixtureGrant] }));
        expect(new Headers(init?.headers).get("X-Hestia-Contract-Version")).toBe("0.117.0");
        return Promise.resolve(Response.json({ clients: [own] }));
      }));
      const apps = dialog();
      expect(await mountConnectedAiApps(apps, fixtureGrant.username, { receipts }).available).toBe(true);
      return { apps, bodies };
    };
    const submit = (apps: HTMLDialogElement): void => {
      q<HTMLInputElement>(apps, 'input:not([type="checkbox"])').value = "Synthetic assistant";
      q<HTMLFormElement>(apps, "form").requestSubmit();
    };

    it.each([
      { receipts: true, boxes: ["Allow this app to add receipts as drafts"] },
      { receipts: false, boxes: [] },
    ])("offers Claude and ChatGPT only, and receipts if allowed ($receipts)", async ({ receipts, boxes }) => {
      const { apps, bodies } = await mount(receipts, () => Response.json({ client: own, client_secret: "fixture-secret" }));
      expect([...apps.querySelectorAll("h2, h3")].map((item) => item.textContent)).toEqual(["Connected AI apps", "Connect an AI app"]);
      expect(apps.textContent).toContain("MCP server URL");
      expect([...apps.querySelectorAll("option")].map((item) => item.value)).toEqual(["claude", "chatgpt"]);
      expect([...apps.querySelectorAll('input[type="url"]')]).toEqual([]);
      const labels = [...apps.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
      expect(labels.map((box) => box.parentElement?.textContent.trim())).toEqual(boxes);
      labels.forEach((box) => { box.checked = true; });
      submit(apps);
      await vi.waitFor(() => { expect(apps.textContent).toContain("fixture-secret"); });
      expect(bodies).toEqual([{ name: "Synthetic assistant", preset: "claude", auth_method: "client_secret_post",
        ...(receipts ? { allow_receipts: true } : {}) }]);
      // The secret doesn't stay behind the closed dialog, and the form can be used again.
      apps.close();
      expect(apps.textContent).not.toContain("fixture-secret");
      expect(q<HTMLFieldSetElement>(apps, "fieldset").disabled).toBe(false);
    });

    it.each([
      [409, "mcp_client_limit", "You can’t have more active clients. Revoke one first."],
      [429, "mcp_client_rate", "You’ve created too many clients today. Try again tomorrow."],
      [429, "slow_down", "Something went wrong"],
    ])("explains the refusal %s %s", async (status, error, text) => {
      const { apps } = await mount(false, () => Response.json({ error }, { status }));
      submit(apps);
      await vi.waitFor(() => { expect(q(apps, ".status").textContent).toContain(text); });
      expect(q<HTMLFieldSetElement>(apps, "fieldset").disabled).toBe(false);
    });

    it("lets the member end their own client", async () => {
      const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
      const { apps, bodies } = await mount(false, () => Response.json({ ok: true }));
      expect(apps.textContent).not.toContain("Only for");
      actions("Revoke", apps)[1]?.click();
      await vi.waitFor(() => { expect(bodies).toEqual([{ client_id: own.client_id }]); });
      expect(confirm).toHaveBeenCalledWith("Revoke the connection for Synthetic AI app?");
    });
  });

  it("shows what an active client may do, before anybody has connected with it", async () => {
    stubClients([{ ...fixtureClient, scopes: ["hestia.receipts.write", "hestia.automations.write"] }, revokedClient,
      { ...fixtureClient, client_id: "fixture-none", scopes: [] }]);
    await mountMcpPanel(root, { admin: true }).refresh();
    q<HTMLButtonElement>(root, ".mcp-revoked-toggle").click();
    expect([...root.querySelectorAll(".mcp-row")].map((row) => [...row.querySelectorAll("li")].map((item) => item.textContent)))
      .toEqual([[mcpScopeDescription("hestia.receipts.write"), mcpScopeDescription("hestia.automations.write")], [], []]);
    expect(root.textContent).toContain(t("mcp.scope.automationsWrite"));
  });

  it("tells an administrator whose private client it is", async () => {
    stubClients([fixtureClient, { ...fixtureClient, client_id: "fixture-own", owner: fixtureGrant.username }]);
    await mountMcpPanel(root, { admin: true }).refresh();
    expect([...root.querySelectorAll(".mcp-row")].map((row) => row.textContent.includes("Only for fixture-member"))).toEqual([false, true]);
  });

  it("shows a revoke failure and re-enables the button for a retry", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(Response.json({ grants: [fixtureGrant] }))
      .mockResolvedValueOnce(new Response(null, { status: 503 }));
    vi.stubGlobal("fetch", fetch);
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const { refresh } = mountMcpPanel(root, { admin: false, username: fixtureGrant.username, connect: null });

    expect(await refresh()).toBe(true);
    const revoke = actions("Revoke")[0];
    expect(revoke).toBeDefined();
    revoke?.click();
    expect(revoke?.disabled).toBe(true);
    await vi.waitFor(() => { expect(revoke?.disabled).toBe(false); });
    expect(root.textContent).toContain("Something went wrong");
    expect(root.textContent).toContain(fixtureGrant.client_name);
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("hides the surfaces when the connector is disabled", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 404 })));
    const admin = mountMcpPanel(root, { admin: true });
    expect(await admin.refresh()).toBe(false);
    expect(root.hidden).toBe(true);
    expect(await mountConnectedAiApps(document.createElement("dialog"), "fixture-member").available).toBe(false);
  });

  it.each([401, 403, 503])("requires a successful grants response to offer Connected AI apps (%s)", async (status) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status })));
    const apps = mountConnectedAiApps(document.createElement("dialog"), fixtureGrant.username);
    expect(await apps.available).toBe(false);
  });
});
