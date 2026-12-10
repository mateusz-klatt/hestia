import { mcpApi, type McpResult } from "./api/mcp";
import { t } from "./i18n";
import type { MessageKey } from "./i18n/locales/en";
import { renderLogin } from "./login";

export function takeMcpRequest(): string | null {
  const fragment = location.hash.slice(1);
  if (fragment !== "") {
    history.replaceState(history.state, "", location.pathname + location.search);
  }
  const ids = new URLSearchParams(fragment).getAll("request");
  const id = ids[0] ?? "";
  return ids.length === 1 && /^[A-Za-z0-9._~-]{1,128}$/.test(id) ? id : null;
}

const scopeDescriptions = new Map<string, MessageKey>([
  ["hestia.budget.read", "mcp.scope.budget"],
  ["hestia.home.read", "mcp.scope.home"],
  ["offline_access", "mcp.scope.offline"],
]);

export function mcpScopeDescription(scope: string, fallback = scope): string {
  const key = scopeDescriptions.get(scope);
  return key === undefined ? fallback : t(key);
}

export function mountMcpConsent(
  container: HTMLElement,
  loginBox: HTMLElement,
  request: string | null,
  navigate = (url: string): void => { window.location.assign(url); },
): void {
  const card = document.createElement("div");
  card.className = "login-card mcp-consent-card";
  const title = document.createElement("h1");
  title.textContent = t("mcp.consent.title");
  const content = document.createElement("div");
  const status = document.createElement("p");
  status.setAttribute("role", "status");
  status.className = "status";
  card.append(title, content, status);
  container.replaceChildren(card);
  container.hidden = false;

  if (request === null) {
    status.textContent = t("mcp.consent.expired");
    return;
  }
  const id = request;

  function showError(result: Extract<McpResult<unknown>, { ok: false }>): void {
    if (result.status === 401) {
      content.replaceChildren();
      container.hidden = true;
      loginBox.hidden = false;
      renderLogin(loginBox, () => {
        loginBox.hidden = true;
        loginBox.replaceChildren();
        container.hidden = false;
        void load();
      });
      return;
    }
    if (result.error === "mcp_request_not_found") {
      content.replaceChildren();
      status.textContent = t("mcp.consent.expired");
    } else {
      status.textContent = t(result.status === 404 ? "mcp.unavailable" : "modal.error");
    }
  }

  async function load(): Promise<void> {
    content.replaceChildren();
    status.textContent = t("common.loading");
    const result = await mcpApi.consent(id);
    if (!result.ok) {
      showError(result);
      if (result.status !== 401 && result.status !== 404) {
        const retry = document.createElement("button");
        retry.type = "button";
        retry.textContent = t("users.refresh");
        retry.addEventListener("click", () => { void load(); });
        content.append(retry);
      }
      return;
    }
    status.textContent = "";
    const { client_name, redirect_host, scopes } = result.data;
    const prompt = document.createElement("p");
    prompt.textContent = t("mcp.consent.prompt", { client: `\u2068${client_name}\u2069` });
    const callback = document.createElement("p");
    callback.textContent = t("mcp.consent.returnTo", { host: `\u2068${redirect_host}\u2069` });
    const list = document.createElement("ul");
    for (const { scope, description } of scopes) {
      const item = document.createElement("li");
      item.textContent = mcpScopeDescription(scope, description);
      list.append(item);
    }
    const actions = document.createElement("div");
    actions.className = "mcp-actions";
    for (const decision of ["deny", "approve"] as const) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = t(decision === "approve" ? "mcp.consent.approve" : "mcp.consent.deny");
      button.addEventListener("click", () => { void decide(decision, actions); });
      actions.append(button);
    }
    content.append(prompt, list, callback, actions);
  }

  async function decide(decision: "approve" | "deny", actions: HTMLElement): Promise<void> {
    const buttons = actions.querySelectorAll("button");
    buttons.forEach((button) => { button.disabled = true; });
    status.textContent = t("common.loading");
    const result = await mcpApi.decide(id, decision);
    if (!result.ok) {
      showError(result);
      buttons.forEach((button) => { button.disabled = false; });
      return;
    }
    try {
      const target = new URL(result.data.redirect_to);
      if (target.protocol === "https:") {
        navigate(result.data.redirect_to);
        return;
      }
    } catch {
      // The decision has already been recorded, so leave submission disabled.
    }
    status.textContent = t("modal.error");
  }

  void load();
}
