import type { Rule, RuleResult } from "./api/types";
import { t as msg } from "./i18n";
import { actionsText, conditionsText, type Devices, triggerText } from "./rule-text";

/** Wiring a row's mutations needs the API + a reload + the JSON editor's load hook. */
export interface AutomationsDeps {
  reload: () => void;
  onEdit: (rule: Rule) => void;
  postRule: (payload: unknown) => Promise<RuleResult>;
  deleteRule: (id: string, version?: string) => Promise<RuleResult>;
  confirm: (message: string) => boolean;
  /** The devices known so far, for their names. */
  devices: () => Devices;
}

export interface AutomationsList {
  /** Shows the current device names; the rows, their buttons and messages stay. */
  refreshNames: () => void;
}

function ruleError(result: RuleResult): string {
  return result.body?.error ?? msg("auto.error", { status: result.status });
}

/** The rule as the server takes it: the version of a rule isn't part of it. */
export function savable(rule: Rule): Omit<Rule, "version"> {
  const copy: Omit<Rule, "version"> & { version?: string } = { ...rule };
  delete copy.version;
  return copy;
}

/** Say that somebody else has changed the rule, and offer the new version. */
export function showConflict(status: HTMLElement, load: () => void): void {
  const button = rowButton(msg("auto.loadNew"), "auto-load-new");
  button.style.marginLeft = "0.3rem";
  button.addEventListener("click", load);
  const text = document.createElement("span");
  text.setAttribute("role", "alert");
  status.className = "status err";
  status.replaceChildren(text, button);
  text.textContent = msg("auto.changed");
}

/** `label` → `data-label`, the cell's heading in the mobile card layout (thead hidden — see style.css). */
function cell(text: string, label?: string): HTMLTableCellElement {
  const td = document.createElement("td");
  td.textContent = text;
  if (label !== undefined) td.dataset.label = label;
  return td;
}

function rowButton(label: string, cls: string): HTMLButtonElement {
  const b = document.createElement("button");
  b.type = "button";
  b.textContent = label;
  b.className = cls;
  b.style.marginRight = "0.3rem";
  return b;
}

const ALL_MODES = ["proxy", "standalone"] as const;

function ruleNotes(rule: Rule): string[] {
  const notes: string[] = [];
  if (rule.debounce > 0) notes.push(`${msg("rule.debounce")}: ${String(rule.debounce)}`);
  const limited = !ALL_MODES.every((mode) => rule.modes.includes(mode));
  if (limited) notes.push(rule.modes.length === 0 ? "—" : rule.modes.join(", "));
  return notes;
}

function automationRow(rule: Rule, deps: AutomationsDeps): { row: HTMLTableRowElement; refreshNames: () => void } {
  const tr = document.createElement("tr");
  tr.dataset.id = rule.id;
  const idTd = cell(rule.id, msg("auto.id"));
  const notes = ruleNotes(rule);
  if (notes.length > 0) {
    const meta = document.createElement("span");
    meta.className = "auto-meta";
    meta.textContent = notes.join(" · ");
    idTd.appendChild(meta);
  }
  tr.appendChild(idTd);

  const enTd = document.createElement("td");
  enTd.dataset.label = msg("auto.enabled");
  const en = document.createElement("input");
  en.type = "checkbox";
  en.className = "auto-en";
  en.setAttribute("aria-label", `${rule.id} — ${msg("auto.enabled")}`);
  en.checked = rule.enabled;
  enTd.appendChild(en);
  tr.appendChild(enTd);

  const trigger = cell("", msg("auto.trigger"));
  const conditions = cell("", msg("auto.conditions"));
  const actions = cell("", msg("auto.actions"));
  const refreshNames = (): void => {
    const devices = deps.devices();
    trigger.textContent = triggerText(rule.trigger, devices);
    conditions.textContent = conditionsText(rule.conditions, devices);
    actions.textContent = actionsText(rule.actions, devices);
  };
  refreshNames();
  tr.append(trigger, conditions, actions);

  const actTd = document.createElement("td");
  const edit = rowButton(msg("auto.edit"), "auto-edit");
  const del = rowButton(msg("auto.delete"), "auto-del");
  for (const button of [edit, del]) button.setAttribute("aria-label", `${rule.id} — ${button.textContent}`);
  const status = document.createElement("span");
  status.className = "status";
  actTd.append(edit, del, status);
  tr.appendChild(actTd);

  const showError = (msg: string): void => {
    status.textContent = msg;
    status.className = "status err";
  };
  const showRefused = (res: RuleResult): void => {
    if (res.status === 409) showConflict(status, deps.reload);
    else showError(ruleError(res));
  };

  edit.addEventListener("click", () => {
    deps.onEdit(rule);
  });

  let deleting = false;
  del.addEventListener("click", () => {
    if (deleting || !deps.confirm(msg("auto.deleteConfirm", { id: rule.id }))) return;
    deleting = true;
    del.disabled = true;
    void (async () => {
      try {
        const res = await deps.deleteRule(rule.id, rule.version);
        if (res.ok) deps.reload(); // success rebuilds the list
        else showRefused(res);
      } catch {
        showError(msg("ctl.error"));
      } finally {
        // Always release — a no-op reload, an unexpected reject, etc. must never
        // leave the row permanently dead. (On success the row is replaced anyway.)
        deleting = false;
        del.disabled = false;
      }
    })();
  });

  // Enable/disable inline: re-save the whole rule with `enabled` flipped.
  let toggling = false;
  en.addEventListener("change", () => {
    if (toggling) return;
    toggling = true;
    en.disabled = true;
    const want = en.checked;
    void (async () => {
      try {
        const based = rule.version === undefined ? {} : { expected_version: rule.version };
        const res = await deps.postRule({ ...savable(rule), enabled: want, ...based });
        if (res.ok) deps.reload();
        else {
          en.checked = rule.enabled; // revert the box, surface the error
          showRefused(res);
        }
      } catch {
        en.checked = rule.enabled;
        showError(msg("ctl.error"));
      } finally {
        toggling = false;
        en.disabled = false;
      }
    })();
  });

  return { row: tr, refreshNames };
}

/** Replace the automations table body with one row per rule. */
export function renderAutomations(tbody: HTMLElement, rules: Rule[], deps: AutomationsDeps): AutomationsList {
  const rows = rules.map((rule) => automationRow(rule, deps));
  tbody.replaceChildren(...rows.map(({ row }) => row));
  return {
    refreshNames: () => {
      for (const { refreshNames } of rows) refreshNames();
    },
  };
}
