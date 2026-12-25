import { apiUrl } from "./api/client";
import { mcpApi, type McpClient, type McpClientCreateRequest, type McpClientCreated, type McpGrant } from "./api/mcp";
import type { AssistantAccess } from "./budget/access";
import { t } from "./i18n";
import type { MessageKey } from "./i18n/locales/en";
import { mcpScopeDescription } from "./mcp-consent";

/** Without `connect` a member only sees and ends their connections. */
type PanelAccess = { admin: true } | { admin: false; username: string; connect: AssistantAccess | null };
type Preset = McpClientCreateRequest["preset"];
type AuthMethod = McpClientCreateRequest["auth_method"];

const presetMethods = {
  claude: "client_secret_post",
  chatgpt: "client_secret_basic",
} satisfies Record<Exclude<Preset, "custom">, AuthMethod>;

const createErrors = new Map<string | undefined, MessageKey>([
  ["mcp_client_limit", "mcp.clientLimit"],
  ["mcp_client_rate", "mcp.clientRate"],
]);

function paragraph(text: string): HTMLParagraphElement {
  const element = document.createElement("p");
  element.textContent = text;
  return element;
}

function code(value: string): HTMLElement {
  const element = document.createElement("code");
  element.dir = "ltr";
  element.textContent = value;
  return element;
}

function button(text: string, action: () => void): HTMLButtonElement {
  const element = document.createElement("button");
  element.type = "button";
  element.textContent = text;
  element.addEventListener("click", action);
  return element;
}

function field(label: string, control: HTMLInputElement | HTMLSelectElement): HTMLLabelElement {
  const element = document.createElement("label");
  element.append(label, control);
  return element;
}

function option(text: string): { box: HTMLInputElement; label: HTMLLabelElement } {
  const box = document.createElement("input");
  box.type = "checkbox";
  const label = document.createElement("label");
  label.append(box, " ", text);
  return { box, label };
}

function select(choices: readonly [string, string][]): HTMLSelectElement {
  const element = document.createElement("select");
  for (const [value, label] of choices) element.add(new Option(label, value));
  return element;
}

/** `member` is what a member may do. Administrators (null) also choose the callback and may allow automations and
 *  devices. */
function clientForm(
  secret: HTMLElement, refresh: () => Promise<boolean>, member: AssistantAccess | null,
): HTMLFormElement {
  const form = document.createElement("form");
  const fields = document.createElement("fieldset");
  fields.className = "mcp-fields";
  const name = document.createElement("input");
  name.required = true;
  name.maxLength = 80;
  const preset = select([["claude", "Claude"], ["chatgpt", "ChatGPT"]]);
  if (member === null) preset.add(new Option(t("mcp.custom"), "custom"));
  const redirect = document.createElement("input");
  redirect.type = "url";
  redirect.dir = "ltr";
  redirect.maxLength = 2048;
  const authMethod = select([
    ["client_secret_basic", "client_secret_basic"],
    ["client_secret_post", "client_secret_post"],
  ]);
  const custom = document.createElement("div");
  custom.className = "mcp-fields";
  custom.append(field(t("mcp.redirectUri"), redirect), field(t("mcp.authMethod"), authMethod));
  const updatePreset = (): void => {
    custom.hidden = preset.value !== "custom";
    redirect.disabled = custom.hidden;
    redirect.required = !custom.hidden;
    authMethod.disabled = custom.hidden;
  };
  preset.addEventListener("change", updatePreset);
  updatePreset();

  const receipts = option(t("mcp.allowReceipts"));
  const automations = option(t("mcp.allowAutomations"));
  const devices = option(t("mcp.allowDevices"));
  const devicesWithBudget = option(t("mcp.allowDevicesWithBudget"));
  // Separation stays the default: devices only share budget/receipts when an administrator explicitly opts in.
  const updateReceipts = (): void => {
    devicesWithBudget.label.hidden = !devices.box.checked;
    devicesWithBudget.box.disabled = !devices.box.checked;
    if (!devices.box.checked) devicesWithBudget.box.checked = false;
    const separated = devices.box.checked && !devicesWithBudget.box.checked;
    receipts.box.disabled = separated;
    if (separated) receipts.box.checked = false;
  };
  devices.box.addEventListener("change", updateReceipts);
  devicesWithBudget.box.addEventListener("change", updateReceipts);

  const submit = document.createElement("button");
  submit.type = "submit";
  submit.textContent = t("mcp.create");
  const status = paragraph("");
  status.className = "status";
  status.setAttribute("role", "status");
  fields.append(field(t("mcp.clientName"), name), field(t("mcp.preset"), preset));
  if (member === null) fields.append(custom, receipts.label, automations.label, devices.label, devicesWithBudget.label);
  else if (member.receipts) fields.append(receipts.label);
  updateReceipts();
  fields.append(submit);
  form.append(fields, status);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (fields.disabled || !form.reportValidity()) return;
    void (async () => {
      const selected = preset.value as Preset;
      const body: McpClientCreateRequest = {
        name: name.value.trim(),
        preset: selected,
        auth_method: selected === "custom" ? authMethod.value as AuthMethod : presetMethods[selected],
        ...(selected === "custom" ? { redirect_uris: [redirect.value.trim()] } : {}),
        ...(receipts.box.checked ? { allow_receipts: true } : {}),
        ...(automations.box.checked ? { allow_automations: true } : {}),
        ...(devices.box.checked ? { allow_devices: true } : {}),
        ...(devicesWithBudget.box.checked ? { allow_devices_with_budget: true } : {}),
      };
      fields.disabled = true;
      status.textContent = t("common.loading");
      const result = await mcpApi.createClient(body);
      if (!result.ok) {
        status.textContent = t(createErrors.get(result.error)
          ?? (result.status === 400 ? "mcp.invalidClient" : "common.error"));
        fields.disabled = false;
        return;
      }
      status.textContent = "";
      form.reset();
      updatePreset();
      updateReceipts();
      showSecret(secret, result.data, () => {
        fields.disabled = false;
        name.focus();
      });
      await refresh();
    })();
  });
  return form;
}

function showSecret(container: HTMLElement, created: McpClientCreated, dismissed: () => void): void {
  const title = document.createElement("h3");
  title.textContent = t("mcp.secret");
  const warning = paragraph(t("mcp.secretOnce"));
  const value = paragraph("");
  value.append(code(created.client_secret));
  const client = paragraph("");
  client.append(t("mcp.clientId"), " ", code(created.client.client_id));
  const status = paragraph("");
  status.setAttribute("role", "status");
  const actions = document.createElement("div");
  actions.className = "mcp-actions";
  const copy = button(t("mcp.copySecret"), () => {
    void (async () => {
      try {
        await navigator.clipboard.writeText(created.client_secret);
        status.textContent = t("mcp.copied");
      } catch {
        status.textContent = t("mcp.copyFailed");
      }
    })();
  });
  const dialog = container.closest("dialog");
  const clear = (): void => {
    window.removeEventListener("pagehide", clear);
    dialog?.removeEventListener("close", clear);
    container.replaceChildren();
    dismissed();
  };
  actions.append(copy, button(t("common.done"), clear));
  container.replaceChildren(title, warning, client, value, actions, status);
  window.addEventListener("pagehide", clear, { once: true });
  dialog?.addEventListener("close", clear, { once: true });
  copy.focus();
}

/** What an assistant may do: for a client what it can ask for, for a connection what the person allowed. */
function appendScopes(details: HTMLElement, scopes: readonly string[]): void {
  if (scopes.length === 0) return;
  const list = document.createElement("ul");
  for (const scope of scopes) {
    const item = document.createElement("li");
    item.textContent = mcpScopeDescription(scope);
    list.append(item);
  }
  details.append(list);
}

function clientRow(client: McpClient, admin: boolean, refresh: () => Promise<boolean>): HTMLElement {
  const details = document.createElement("div");
  details.append(paragraph(client.name), code(client.client_id));
  for (const uri of client.redirect_uris) {
    const redirect = paragraph("");
    redirect.append(code(uri));
    details.append(redirect);
  }
  const owner = client.owner ?? null;
  if (owner !== null && admin) details.append(paragraph(t("mcp.privateClient", { user: owner })));
  if (client.revoked_at === null) appendScopes(details, client.scopes);
  return listRow(
    details,
    t(owner === null ? "mcp.confirmClient" : "mcp.confirmGrant", { client: client.name }),
    client.revoked_at === null ? () => mcpApi.revokeClient(client.client_id) : null,
    refresh,
  );
}

function grantRow(grant: McpGrant, admin: boolean, refresh: () => Promise<boolean>): HTMLElement {
  const label = admin ? `${grant.client_name} · ${grant.username}` : grant.client_name;
  const details = document.createElement("div");
  details.append(paragraph(label));
  appendScopes(details, grant.scopes);
  return listRow(details, t("mcp.confirmGrant", { client: label }), () => mcpApi.revokeGrant(grant.id), refresh);
}

function listRow(
  details: HTMLElement,
  confirmation: string,
  revoke: (() => ReturnType<typeof mcpApi.revokeGrant>) | null,
  refresh: () => Promise<boolean>,
): HTMLElement {
  const row = document.createElement("li");
  row.className = "mcp-row";
  row.append(details);
  if (revoke === null) {
    row.append(paragraph(t("mcp.revoked")));
    return row;
  }

  const status = paragraph("");
  status.setAttribute("role", "status");
  const controls = document.createElement("div");
  const action = button(t("mcp.revoke"), () => {
    if (!window.confirm(confirmation)) return;
    action.disabled = true;
    void revoke().then(async (result) => {
      if (result.ok || result.status === 404) await refresh();
      else {
        status.textContent = t("common.error");
        action.disabled = false;
      }
    });
  });
  controls.append(action, status);
  row.append(controls);
  return row;
}

function renderList<T>(
  target: HTMLElement,
  items: T[] | undefined,
  empty: string,
  row: (item: T) => HTMLElement,
): void {
  if (items === undefined || items.length === 0) {
    target.replaceChildren(paragraph(items === undefined ? t("mcp.loadError") : empty));
    return;
  }
  const list = document.createElement("ul");
  list.className = "mcp-list";
  list.append(...items.map(row));
  target.replaceChildren(list);
}

export function mountMcpPanel(container: HTMLElement, access: PanelAccess): { refresh: () => Promise<boolean> } {
  const title = document.createElement("h2");
  title.textContent = t(access.admin ? "mcp.admin" : "mcp.connectedApps");
  const clients = document.createElement("div");
  const grants = document.createElement("div");
  clients.setAttribute("aria-live", "polite");
  grants.setAttribute("aria-live", "polite");

  let clientItems: McpClient[] | undefined;
  let showRevoked = false;
  const toggleRevoked = button("", () => {
    showRevoked = !showRevoked;
    renderClients();
  });
  toggleRevoked.className = "mcp-revoked-toggle";

  const renderClients = (): void => {
    const activeClients = clientItems?.filter((client) => client.revoked_at === null);
    const revokedCount = (clientItems?.length ?? 0) - (activeClients?.length ?? 0);
    const emptyMessage = t(!showRevoked && revokedCount > 0 ? "mcp.noActiveClients" : "mcp.noClients");
    renderList(clients, showRevoked ? clientItems : activeClients, emptyMessage,
      (client) => clientRow(client, access.admin, refresh));
    if (revokedCount === 0) {
      toggleRevoked.remove();
      return;
    }
    toggleRevoked.setAttribute("aria-expanded", String(showRevoked));
    toggleRevoked.textContent = showRevoked ? t("mcp.hideRevoked") : t("mcp.showRevoked", { count: revokedCount });
    if (toggleRevoked.parentElement === null) clients.after(toggleRevoked);
  };

  const member = access.admin ? null : access.connect;
  const managesClients = access.admin || member !== null;
  let revision = 0;
  const refresh = async (): Promise<boolean> => {
    const current = ++revision;
    const [clientResult, grantResult] = await Promise.all([managesClients ? mcpApi.clients() : null, mcpApi.grants()]);
    const available = clientResult === null || !access.admin ? grantResult.ok
      : (clientResult.ok || clientResult.status !== 404 || grantResult.ok || grantResult.status !== 404);
    if (current !== revision) return available;

    if (access.admin) container.hidden = !available;
    const items = grantResult.ok ? grantResult.data.grants : undefined;
    const visibleGrants = access.admin ? items : items?.filter((grant) => grant.username === access.username);
    renderList(grants, visibleGrants, t("mcp.noGrants"), (grant) => grantRow(grant, access.admin, refresh));
    if (clientResult !== null) {
      clientItems = clientResult.ok ? clientResult.data.clients : undefined;
      renderClients();
    }
    return available;
  };

  container.classList.add("mcp-panel");
  container.replaceChildren(title);
  const reload = button(t("common.refresh"), () => { void refresh(); });
  if (managesClients) {
    const endpoint = paragraph("");
    endpoint.append(t("mcp.serverUrl"), " ", code(apiUrl("mcp").href));
    const secret = document.createElement("section");
    secret.className = "mcp-secret";
    const subtitle = document.createElement("h3");
    subtitle.textContent = t(access.admin ? "mcp.connectedApps" : "mcp.consent.title");
    const registration = [endpoint, clients, clientForm(secret, refresh, member), secret];
    container.append(...(access.admin
      ? [...registration, subtitle, grants, reload] : [grants, reload, subtitle, ...registration]));
  } else {
    container.append(grants, reload);
  }
  return { refresh };
}

export function mountConnectedAiApps(dialog: HTMLDialogElement, username: string, connect: AssistantAccess | null = null): {
  open: () => void;
  available: Promise<boolean>;
} {
  const panel = document.createElement("section");
  const { refresh } = mountMcpPanel(panel, { admin: false, username, connect });
  dialog.className = "mcp-dialog";
  dialog.setAttribute("aria-label", t("mcp.connectedApps"));
  dialog.replaceChildren(panel, button(t("common.done"), () => { dialog.close(); }));
  return {
    open: () => {
      dialog.showModal();
      void refresh();
    },
    available: refresh(),
  };
}
