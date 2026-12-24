import { logout, whoami } from "./api/client";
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
  ["hestia.receipts.read", "mcp.scope.receiptsRead"],
  ["hestia.receipts.write", "mcp.scope.receipts"],
  ["hestia.devices.read", "mcp.scope.devicesRead"],
  ["hestia.devices.write", "mcp.scope.devicesWrite"],
  ["hestia.automations.read", "mcp.scope.automationsRead"],
  ["hestia.automations.write", "mcp.scope.automationsWrite"],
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
    status.textContent = t("mcp.consent.restart");
    return;
  }
  const id = request;

  function showLogin(): void {
    content.replaceChildren();
    container.hidden = true;
    loginBox.hidden = false;
    renderLogin(loginBox, () => {
      loginBox.hidden = true;
      loginBox.replaceChildren();
      container.hidden = false;
      void load();
    });
  }

  async function signOutAndShowLogin(controls: HTMLButtonElement[]): Promise<void> {
    controls.forEach((button) => { button.disabled = true; });
    status.textContent = t("common.loading");
    if (await logout()) {
      showLogin();
    } else {
      status.textContent = t("common.logoutFailed");
      controls.forEach((button) => { button.disabled = false; });
    }
  }

  function showError(result: Extract<McpResult<unknown>, { ok: false }>, retryLoad = false): void {
    if (result.error === "mcp_sign_in_again" || result.error === "mcp_client_owner_only") {
      const signInAgain = document.createElement("button");
      signInAgain.type = "button";
      signInAgain.textContent = t("mcp.consent.signInAgainAction");
      signInAgain.addEventListener("click", () => { void signOutAndShowLogin([signInAgain]); });
      content.replaceChildren(signInAgain);
      status.textContent = t(result.error === "mcp_sign_in_again" ? "mcp.consent.signInAgain" : "mcp.consent.ownerOnly");
    } else if (result.status === 401) {
      showLogin();
    } else if (result.error === "mcp_request_not_found") {
      content.replaceChildren();
      status.textContent = t("mcp.consent.expired");
    } else {
      status.textContent = t(result.status === 404 ? "mcp.unavailable" : "common.error");
      if (retryLoad && result.status !== 404) offerRetry();
    }
  }

  function offerRetry(): void {
    const retry = document.createElement("button");
    retry.type = "button";
    retry.textContent = t("common.refresh");
    retry.addEventListener("click", () => { void load(); });
    content.append(retry);
  }

  async function load(): Promise<void> {
    content.replaceChildren();
    status.textContent = t("common.loading");
    const result = await mcpApi.consent(id);
    if (!result.ok) {
      showError(result, true);
      return;
    }
    const session = await whoami();
    if (!session?.user) {
      status.textContent = t("common.error");
      offerRetry();
      return;
    }
    status.textContent = "";
    const { client_name, redirect_host, scopes } = result.data;
    // The consent API supplies a bare hostname, including unbracketed IPv6 literals.
    const authority = redirect_host.includes(":") ? `[${redirect_host}]` : redirect_host;
    let host: string;
    try {
      host = new URL(`https://${authority}`).hostname;
    } catch {
      status.textContent = t("common.error");
      return;
    }
    const identity = document.createElement("p");
    const signOut = document.createElement("button");
    signOut.type = "button";
    signOut.className = "mcp-sign-out";
    signOut.textContent = t("mcp.consent.signOut");
    identity.append(t("mcp.consent.signedInAs", { user: `\u2068${session.user}\u2069` }), " ", signOut);
    const controls = [signOut];
    signOut.addEventListener("click", () => { void signOutAndShowLogin(controls); });
    const prompt = document.createElement("p");
    prompt.textContent = t("mcp.consent.prompt", { client: `\u2068${client_name}\u2069` });
    const callback = document.createElement("p");
    callback.textContent = t("mcp.consent.returnTo", { host: `\u2068${host}\u2069` });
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
      button.addEventListener("click", () => { void decide(decision, controls); });
      controls.push(button);
      actions.append(button);
    }
    content.append(identity, prompt, list, callback, actions);
  }

  async function decide(decision: "approve" | "deny", controls: HTMLButtonElement[]): Promise<void> {
    controls.forEach((button) => { button.disabled = true; });
    status.textContent = t("common.loading");
    const result = await mcpApi.decide(id, decision);
    if (!result.ok) {
      showError(result);
      controls.forEach((button) => { button.disabled = false; });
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
    status.textContent = t("common.error");
  }

  void load();
}
