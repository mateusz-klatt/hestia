import type { Rule, RuleResult, Trigger } from "./api/types";
import { t as msg } from "./i18n"; // aliased: `trigSummary` already binds `t` to its Trigger argument
import { householdStateLabel } from "./ruleform";

/** One-line human summary of a rule's trigger (for the list). */
export function trigSummary(t: Trigger): string {
  switch (t.type) {
    case "scene":
      return msg("auto.trig.scene", { id: t.scene_id, node: t.node });
    case "state": {
      // global (node-less) field
      if (t.node === undefined) return msg("auto.trig.stateGlobal", { field: t.field, op: t.op, value: String(t.value) });
      const gang = t.endpoint !== undefined ? msg("auto.trig.gang", { ep: t.endpoint }) : ""; // one gang of a multi-gang switch
      return msg("auto.trig.state", { node: t.node, gang, field: t.field, op: t.op, value: String(t.value) });
    }
    case "time":
      // The server serialises an unscheduled-days trigger as `days: null` (not omitted), so guard with
      // Array.isArray — a bare `=== undefined` check let `null.join()` throw and killed the row loop.
      return msg("auto.trig.time", { time: t.at, days: Array.isArray(t.days) ? ` [${t.days.join(",")}]` : "" });
    case "sun": {
      // offset_min is always present in the contract (0 when unset), so no undefined guard needed.
      const off =
        t.offset_min !== 0 ? `${t.offset_min > 0 ? "+" : ""}${String(t.offset_min)}m` : "";
      return `${t.event}${off}${Array.isArray(t.days) ? ` [${t.days.join(",")}]` : ""}`;
    }
    case "presence":
      return `${t.mac} ${t.event}`;
    case "cron":
      return msg("auto.trig.cron", { expr: t.expr });
    case "household":
      return msg("auto.trig.household", { state: householdStateLabel(t.state) });
    default:
      // The rule is cast from JSON (server-validated, but defensively): an
      // unknown future trigger type shows its raw `type` rather than "undefined".
      return (t as { type: string }).type;
  }
}

/** Wiring a row's mutations needs the API + a reload + the JSON editor's load hook. */
export interface AutomationsDeps {
  reload: () => void;
  onEdit: (rule: Rule) => void;
  postRule: (payload: unknown) => Promise<RuleResult>;
  deleteRule: (id: string, version?: string) => Promise<RuleResult>;
  confirm: (message: string) => boolean;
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

function automationRow(rule: Rule, deps: AutomationsDeps): HTMLTableRowElement {
  const tr = document.createElement("tr");
  tr.dataset.id = rule.id;
  tr.appendChild(cell(rule.id, msg("auto.id")));

  const enTd = document.createElement("td");
  enTd.dataset.label = msg("auto.enabled");
  const en = document.createElement("input");
  en.type = "checkbox";
  en.className = "auto-en";
  en.setAttribute("aria-label", `${rule.id} — ${msg("auto.enabled")}`);
  en.checked = rule.enabled;
  enTd.appendChild(en);
  tr.appendChild(enTd);

  tr.appendChild(cell(trigSummary(rule.trigger), msg("auto.trigger")));
  tr.appendChild(cell(String(rule.conditions.length), msg("auto.conditions")));
  tr.appendChild(cell(rule.actions.map((a) => a.op).join(", "), msg("auto.actions")));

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

  return tr;
}

/** Replace the automations table body with one row per rule. */
export function renderAutomations(tbody: HTMLElement, rules: Rule[], deps: AutomationsDeps): void {
  tbody.replaceChildren();
  for (const rule of rules) tbody.appendChild(automationRow(rule, deps));
}
