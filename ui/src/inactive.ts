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
  /** A new list has arrived, so `hiddenDevices` knows the names of what is hidden now. */
  onLoaded: () => void;
}

export interface InactivePanel {
  /** The active devices, and whether the air conditioning is active, from each discovery snapshot. */
  setDevices: (devices: Record<string, DeviceInfo>, klimaActive: boolean) => void;
  /** For the activity log, whose older entries name devices that are hidden now. */
  hiddenDevices: () => Record<string, DeviceInfo>;
  refresh: () => Promise<void>;
}

function deviceName(node: string, info: DeviceInfo): string {
  const name = info.name?.trim() ?? "";
  const label = name === "" ? `${typeLabel(info.type) || "?"} #${node}` : name;
  return info.room === undefined || info.room === "" ? label : `${label} · ${info.room}`;
}

/** Names for the devices, with the node number where two would look the same. */
export function labelsOf(devices: Record<string, DeviceInfo>): [string, string][] {
  const labels = Object.entries(devices).map(([node, info]): [string, string] => [node, deviceName(node, info)]);
  const count = (label: string): number => labels.filter(([, other]) => other === label).length;
  return labels.map(([node, label]) => [node, count(label) > 1 ? `${label} (#${node})` : label]);
}

/** Text from a person inside a translated sentence: one line, and its direction doesn't affect the rest. */
const isolated = (text: string): string => `\u2068${text.replace(/\s+/g, " ")}\u2069`;

const asciiLower = (text: string): string => text.replace(/[A-Z]/g, (ch) => ch.toLowerCase());

/** Normalize a Flipper Storage VFS / FatFs path (NUL truncation, separators, `.`/`..`,
 *  FatFs trailing spaces/dots, ASCII case folding, and `/any` -> `/ext`). */
function canonicalIrPath(path: string): string {
  const nul = path.indexOf("\0");
  const replaced = (nul === -1 ? path : path.slice(0, nul)).replace(/\\/g, "/");
  const absolute = replaced.startsWith("/");
  const parts: string[] = [];
  for (const segment of replaced.split("/")) {
    if (segment === "" || segment === ".") continue;
    if (segment === "..") {
      if (parts.length > 0 && parts.at(-1) !== "..") parts.pop();
      else if (!absolute) parts.push("..");
    } else {
      parts.push(asciiLower(segment.replace(/[ .]+$/, "")));
    }
  }
  const normalized = absolute ? `/${parts.join("/")}` : (parts.join("/") || ".");
  if (normalized === "/any" || normalized.startsWith("/any/")) return `/ext${normalized.slice(4)}`;
  return normalized;
}

/** The ids of the rules whose trigger, conditions or actions use the target. */
export function rulesUsing(
  rules: readonly Rule[],
  target: InactiveTarget,
  klimaFile: string | null,
  klimaAliases: readonly string[] = [],
): string[] {
  const targetKlimas = new Set(
    [klimaFile, ...klimaAliases]
      .filter((item): item is string => item !== null && item !== "")
      .map(canonicalIrPath),
  );
  const uses = (part: unknown): boolean => {
    const { node, file, channels } = part as { node?: unknown; file?: unknown; channels?: unknown };
    if (target !== "klima") {
      const several = Array.isArray(channels) ? (channels as unknown[]) : [];
      return node === target || several.some((channel) => Array.isArray(channel) && channel[0] === target);
    }
    return targetKlimas.size > 0 && typeof file === "string" && file !== ""
      && targetKlimas.has(canonicalIrPath(file));
  };
  return rules.filter((rule) => [rule.trigger, ...rule.conditions, ...rule.actions].some(uses)).map((rule) => rule.id);
}

/** The "Inactive devices" panel of the Advanced view: what is hidden, and what can be. */
export function renderInactive(container: HTMLElement, deps: InactiveDeps): InactivePanel {
  let devices: Record<string, DeviceInfo> = {};
  let hidden: InactiveDevices | null = null;
  let rules: Rule[] = [];
  let busy = false;
  let asking = false;
  let refreshNeeded = false;
  let shown: string | null = null;
  let choiceSkipped = false;
  let choiceGone = false; // until the person chooses again
  let marked = ""; // what this panel marks or marked last: the next entry may take its place
  let started = 0;
  let newest = 0; // the last complete load that is shown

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
    const used = rulesUsing(rules, target, hidden?.klima.file ?? null, hidden?.klima.aliases ?? []);
    return used.length === 0 ? "" : t("inactive.rules", { rules: used.map(isolated).join(", ") });
  };

  /** Replacing the options would close an open list, so a background update leaves a focused one alone. */
  function drawChoice(background: boolean): void {
    choiceSkipped = background && document.activeElement === select;
    if (choiceSkipped) {
      mark.disabled = busy || asking || select.selectedIndex < 0;
      return;
    }
    const chosen = select.value;
    const options = labelsOf(devices);
    options.sort((a, b) => a[1].localeCompare(b[1]));
    if (hidden?.klima.available === true && !hidden.klima.inactive) options.unshift(["klima", t("inactive.klima")]);
    select.replaceChildren(...options.map(([value, label]) => new Option(label, value)));
    if (options.some(([value]) => value === chosen)) select.value = chosen;
    else {
      // The chosen one is gone: the person chooses again, rather than confirm another one.
      choiceGone ||= chosen !== "" && chosen !== marked;
      if (choiceGone) select.selectedIndex = -1;
    }
    mark.disabled = busy || asking || select.selectedIndex < 0;
  }

  function hiddenRow(target: InactiveTarget, label: string): HTMLLIElement {
    const item = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = label;
    const activate = document.createElement("button");
    activate.type = "button";
    activate.textContent = t("inactive.activate");
    activate.setAttribute("aria-label", `${t("inactive.activate")}: ${label}`);
    activate.disabled = busy || asking;
    activate.addEventListener("click", () => { if (!busy && !asking) void change(target, false); });
    item.append(name, activate);
    const used = ruleText(target);
    if (used !== "") {
      const note = document.createElement("small");
      note.textContent = used;
      item.append(note);
    }
    return item;
  }

  function focusPick(): void {
    (mark.disabled ? select : mark).focus(); // a disabled button takes no focus
  }

  function draw(background = false): void {
    const inList = list.contains(document.activeElement);
    drawChoice(background);
    drawList();
    if (inList && background) focusPick(); // the focused button was replaced
  }

  function drawList(): void {
    if (hidden === null) {
      list.replaceChildren();
      return;
    }
    const rows = labelsOf(hidden.devices).map(([node, label]) => hiddenRow(Number(node), label));
    if (hidden.klima.inactive) rows.unshift(hiddenRow("klima", t("inactive.klima")));
    if (rows.length === 0) {
      const empty = document.createElement("li");
      empty.textContent = t("inactive.empty");
      rows.push(empty);
    }
    list.replaceChildren(...rows);
  }

  function say(text: string, kind: "ok" | "err" | "" = ""): void {
    status.className = kind === "" ? "status" : `status ${kind}`;
    status.textContent = text;
  }

  /** Returns false when the list or the rules could not be loaded; then the last known ones stay. */
  async function load(): Promise<boolean> {
    const mine = ++started;
    const [nextHidden, nextRules] = await Promise.all([deps.fetchInactive(), deps.fetchRules()]);
    const complete = nextHidden !== null && nextRules !== null;
    if (mine > newest) {
      hidden = nextHidden ?? hidden;
      rules = nextRules ?? rules;
      if (complete) newest = mine;
      else shown = null; // the next snapshot tries again
      draw(!busy);
      if (nextHidden !== null) deps.onLoaded();
    }
    return complete;
  }

  async function refresh(): Promise<void> {
    const failed = t("budget.devices.listError");
    const loaded = await load();
    if (busy || asking) return;
    if (!loaded) say(failed, "err");
    else if (status.textContent === failed) say("");
  }

  async function change(
    target: InactiveTarget,
    inactive: boolean,
    focused = container.contains(document.activeElement),
  ): Promise<void> {
    if (busy || asking) return;
    busy = true;
    draw();
    say("…");
    marked = inactive ? String(target) : ""; // a snapshot without it can come before the answer
    const outcome = await deps.setInactive(target, inactive);
    if (outcome === "ok") deps.onChanged();
    else marked = "";
    await load();
    busy = false;
    draw();
    if (outcome === "ok") say(t("wholeHome.saved"), "ok");
    else say(outcome === "alarm" ? t("inactive.alarm") : t("wholeHome.saveError"), "err");
    // The button that was used is disabled or gone.
    if (focused && (document.activeElement === document.body || container.contains(document.activeElement))) focusPick();
    if (refreshNeeded) {
      refreshNeeded = false;
      void refresh();
    }
  }

  async function ask(focused: boolean): Promise<void> {
    const target = select.value === "klima" ? "klima" : Number(select.value);
    const name = isolated(select.selectedOptions[0]?.textContent ?? "");
    // The rules may have changed since the panel was drawn, also on this page.
    if (!await load()) {
      say(t("budget.devices.listError"), "err");
      return;
    }
    const message = [t("inactive.confirm", { name }), ruleText(target)].filter((part) => part !== "").join("\n\n");
    if (deps.confirm(message)) {
      asking = false;
      await change(target, true, focused);
    }
  }

  select.addEventListener("blur", () => { if (choiceSkipped) drawChoice(false); });
  select.addEventListener("change", () => {
    choiceGone = false;
    marked = "";
    mark.disabled = busy || asking;
  });
  mark.addEventListener("click", () => {
    if (busy || asking) return;
    const focused = container.contains(document.activeElement);
    asking = true;
    draw();
    void ask(focused).finally(() => {
      if (asking) {
        asking = false;
        draw(true);
        if (focused && document.activeElement === document.body) focusPick();
      }
      if (refreshNeeded && !busy) {
        refreshNeeded = false;
        void refresh();
      }
    });
  });

  draw();
  return {
    setDevices: (next, klimaActive) => {
      devices = next;
      // Something became inactive or active, maybe in another browser.
      const now = [...Object.keys(next), klimaActive].join();
      if (now !== shown) {
        if (busy || asking) refreshNeeded = true;
        else void refresh();
      }
      shown = now;
      drawChoice(true);
    },
    hiddenDevices: () => hidden?.devices ?? {},
    refresh,
  };
}
