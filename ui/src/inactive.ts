import type { DeviceInfo, InactiveDevices, Rule } from "./api/types";
import { t } from "./i18n";
import { typeLabel } from "./render/format";

/** A node id, or the air conditioning: an infrared remote, so it has no node. */
export type InactiveTarget = number | "klima";
export type InactiveOutcome = "ok" | "alarm" | "failed";

export interface InactiveDeps {
  fetchInactive: () => Promise<InactiveDevices | null>;
  setInactive: (target: InactiveTarget, inactive: boolean) => Promise<InactiveOutcome>;
  fetchRules: () => Promise<Rule[] | null>;
  confirm: (message: string) => boolean;
  /** Refresh the rest of the page after a change. */
  onChanged: () => void;
}

export interface InactivePanel {
  setDevices: (devices: Record<string, DeviceInfo>) => void;
  refresh: () => Promise<void>;
}

function deviceName(node: string, info: DeviceInfo): string {
  const name = info.name?.trim() ?? "";
  const label = name === "" ? `${typeLabel(info.type) || "?"} #${node}` : name;
  return info.room === undefined || info.room === "" ? label : `${label} · ${info.room}`;
}

/** The ids of the rules whose trigger, conditions or actions use the target. */
export function rulesUsing(rules: readonly Rule[], target: InactiveTarget, klimaFile: string | null): string[] {
  const uses = (part: unknown): boolean => {
    const { node, file } = part as { node?: unknown; file?: unknown };
    return target === "klima" ? klimaFile !== null && file === klimaFile : node === target;
  };
  return rules.filter((rule) => [rule.trigger, ...rule.conditions, ...rule.actions].some(uses)).map((rule) => rule.id);
}

/** The "Inactive devices" panel of the Advanced view: what is hidden, and what can be. */
export function renderInactive(container: HTMLElement, deps: InactiveDeps): InactivePanel {
  let devices: Record<string, DeviceInfo> = {};
  let hidden: InactiveDevices | null = null;
  let rules: Rule[] = [];
  let busy = false;

  const heading = document.createElement("h2");
  heading.textContent = t("inactive.title");
  const description = document.createElement("p");
  description.className = "wholehome-desc";
  description.textContent = t("inactive.desc");
  const select = document.createElement("select");
  select.setAttribute("aria-label", t("inactive.pick"));
  const mark = document.createElement("button");
  mark.type = "button";
  mark.textContent = t("inactive.mark");
  const status = document.createElement("span");
  status.className = "status";
  status.setAttribute("role", "status");
  const list = document.createElement("ul");
  list.className = "inactive-list";
  const row = document.createElement("div");
  row.className = "inactive-pick";
  row.append(select, mark, status);
  container.replaceChildren(heading, description, row, list);

  const ruleText = (target: InactiveTarget): string => {
    const used = rulesUsing(rules, target, hidden?.klima.file ?? null);
    return used.length === 0 ? "" : t("inactive.rules", { rules: used.join(", ") });
  };

  function drawChoice(): void {
    const chosen = select.value;
    const options = Object.entries(devices).map(([node, info]): [string, string] => [node, deviceName(node, info)]);
    options.sort((a, b) => a[1].localeCompare(b[1]));
    if (hidden?.klima.available === true && !hidden.klima.inactive) options.unshift(["klima", t("inactive.klima")]);
    select.replaceChildren(...options.map(([value, label]) => new Option(label, value)));
    if (options.some(([value]) => value === chosen)) select.value = chosen;
    mark.disabled = busy || options.length === 0;
  }

  function hiddenRow(target: InactiveTarget, label: string): HTMLLIElement {
    const item = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = label;
    const activate = document.createElement("button");
    activate.type = "button";
    activate.textContent = t("inactive.activate");
    activate.setAttribute("aria-label", `${t("inactive.activate")}: ${label}`);
    activate.disabled = busy;
    activate.addEventListener("click", () => void change(target, false));
    item.append(name, activate);
    const used = ruleText(target);
    if (used !== "") {
      const note = document.createElement("small");
      note.textContent = used;
      item.append(note);
    }
    return item;
  }

  function draw(): void {
    drawChoice();
    if (hidden === null) {
      list.replaceChildren();
      return;
    }
    const rows = Object.entries(hidden.devices).map(([node, info]) => hiddenRow(Number(node), deviceName(node, info)));
    if (hidden.klima.inactive) rows.unshift(hiddenRow("klima", t("inactive.klima")));
    if (rows.length === 0) {
      const empty = document.createElement("li");
      empty.textContent = t("inactive.empty");
      rows.push(empty);
    }
    list.replaceChildren(...rows);
  }

  async function refresh(): Promise<void> {
    const [nextHidden, nextRules] = await Promise.all([deps.fetchInactive(), deps.fetchRules()]);
    hidden = nextHidden ?? hidden;
    rules = nextRules ?? rules;
    draw();
  }

  async function change(target: InactiveTarget, inactive: boolean): Promise<void> {
    busy = true;
    draw();
    status.className = "status";
    status.textContent = "…";
    const outcome = await deps.setInactive(target, inactive);
    busy = false;
    if (outcome === "ok") deps.onChanged();
    await refresh();
    status.className = outcome === "ok" ? "status ok" : "status err";
    if (outcome === "ok") status.textContent = t("wholeHome.saved");
    else status.textContent = outcome === "alarm" ? t("inactive.alarm") : t("wholeHome.saveError");
  }

  mark.addEventListener("click", () => {
    const target = select.value === "klima" ? "klima" : Number(select.value);
    const name = select.selectedOptions[0]?.textContent ?? "";
    const message = [t("inactive.confirm", { name }), ruleText(target)].filter((part) => part !== "").join("\n\n");
    if (deps.confirm(message)) void change(target, true);
  });

  draw();
  return {
    setDevices: (next) => {
      devices = next;
      // Not while the list is open: replacing the options would close it.
      if (document.activeElement !== select) drawChoice();
    },
    refresh,
  };
}
